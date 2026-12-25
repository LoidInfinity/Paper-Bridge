"""Offline integration tests for two independent PaperBridge Link endpoints."""

import os
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from acquisition.collector import record, sha, slug, write_json
from bridge.core import Bridge, job_of, lock_worker
from bridge.wire import MAX_AGE, canonical
from tests.test_rc4_identity import BODY, document

DOI = "10.1234/bridge-demo"
TARGET = "https://www.nature.com/articles/s43018-023-00671-3#MOESM33"
PDF = document([(20, 700, "Synthetic document for transport testing")], [(20, 700, BODY)])
CSV = b"group,value\nA,1\nB,3\n"


class BridgeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.exchange = self.root / "共享目录 test"
        self.exchange.mkdir()
        self.key = os.urandom(32)
        self.logs = []
        self.client = self.endpoint("client")
        self.campus = self.endpoint("campus", share=True)
        collector = patch("bridge.core.Collector")
        self.collector = collector.start()
        self.addCleanup(collector.stop)
        self.run_job = self.collector.return_value.run
        self.run_job.return_value = [{"state": "manual", "doi": DOI}]

    def endpoint(self, role, **kwargs):
        return Bridge(
            role,
            self.exchange,
            self.root / (role + "-private"),
            self.root / (role + "-library"),
            kwargs.pop("key", self.key),
            log=self.logs.append,
            **kwargs,
        )

    def prepare_files(self, manual=False):
        directory = self.campus.library / slug(DOI)
        directory.mkdir(exist_ok=True)
        main = dict(
            file="main.pdf",
            sha256=sha(PDF),
            bytes=len(PDF),
            pages=2,
            source="" if manual else "https://publisher.example/full.pdf",
            method="手动导入" if manual else "直接 PDF",
        )
        data = dict(
            file="DATA-" + sha(CSV)[:12] + ".csv",
            sha256=sha(CSV),
            bytes=len(CSV),
            label="本地导入 · private.csv" if manual else "Source Data",
            source="" if manual else "https://publisher.example/table.csv",
        )
        (directory / main["file"]).write_bytes(PDF)
        (directory / data["file"]).write_bytes(CSV)
        row = dict(state="done", folder=directory.name, doi=DOI, main=main, supplements=[data])
        write_json(directory / "metadata.json", row)
        self.run_job.return_value = [row]

    def client_record(self, jid):
        return record(self.client.path(jid))

    def destination(self, jid):
        row = self.client_record(jid)
        self.assertEqual(row["stage"], "done")
        self.assertTrue(row["dest"])
        return self.client.library / row["dest"]

    def test_ping_and_replay_after_restart(self):
        (jid,) = self.client.submit()
        self.campus.tick()
        self.client.tick()
        original = self.client_record(jid)
        self.assertEqual(original["rev"], 1)
        self.assertEqual(original["stage"], "done")
        self.assertFalse(original["dest"])
        self.endpoint("campus").tick()
        self.endpoint("client").tick()
        self.assertEqual(self.client_record(jid), original)
        self.assertNotIn(jid + ".r0002", self.client.mail.names())
        self.collector.assert_not_called()

    def test_incomplete_transfer_expires_and_can_still_finish_if_file_arrives(self):
        self.prepare_files()
        (jid,) = self.client.submit([DOI])
        self.campus.tick()
        part = self.client.mail.path(jid + ".r0001.000")
        pending = self.root / "pending"
        part.rename(pending)
        self.client.tick()
        self.assertEqual(self.client_record(jid)["stage"], "waiting")
        with patch("bridge.core.time.time", return_value=time.time() + MAX_AGE + 10):
            self.client.tick()
            self.assertEqual(self.client_record(jid)["stage"], "expired")
            pending.rename(part)
            self.client.tick()
            self.assertEqual(self.client_record(jid)["stage"], "done")

    def test_invalid_and_duplicate_submission(self):
        self.assertEqual(canonical("doi: 10.1234/Bridge-Demo"), DOI)
        self.assertEqual(canonical(TARGET), TARGET)
        for item in (
            "10.1234/../x",
            "10.1234/x%2f",
            "10.1234/x?token=secret",
            "http://127.0.0.1/",
            "https://www.nature.com.example/articles/xxx#MOESM33",
            TARGET + "&other=1",
            r"C:\Downloads\paper.pdf",
        ):
            with self.subTest(item=item), self.assertRaises(ValueError):
                self.client.submit([DOI, item])
        with self.assertRaises(ValueError):
            self.client.submit(["10.1234/test" + str(n) for n in range(26)])
        self.assertFalse(self.client.rows())
        (jid,) = self.client.submit([DOI, "# comment", "", "https://doi.org/" + DOI.upper()])
        self.assertEqual(self.endpoint("client").submit([DOI]), [jid])
        self.campus.tick()
        self.endpoint("campus").tick()
        self.run_job.assert_called_once_with([DOI])

    def test_malformed_signed_requests_are_ignored(self):
        now = int(time.time())
        for bad in (
            {"when": now + 600},
            {"when": now - MAX_AGE - 10},
            {"when": True},
            {"id": "0" * 32},
            {"item": ["not", "text"]},
            {"item": DOI.upper()},
            {"item": "https://example.org/data"},
            {"share": True},
            {"manual": "local.pdf"},
        ):
            jid = uuid.uuid4().hex
            self.client.mail.send(jid + ".ask", {"id": jid, "when": now, "item": DOI, **bad})
        for buf in (b"invalid json", b"[]", b"\xff", b"x" * 4097):
            self.client.mail.put(uuid.uuid4().hex + ".ask", buf)
        self.campus.tick()
        self.assertFalse(self.campus.rows())
        self.collector.assert_not_called()
        count = len(self.logs)
        self.assertGreater(count, 0)
        self.campus.tick()
        self.assertEqual(len(self.logs), count)
        (jid,) = self.client.submit()
        self.campus.tick()
        self.client.tick()
        self.assertEqual(self.client_record(jid)["stage"], "done")

    def test_wrong_pair_cannot_open_or_process(self):
        (jid,) = self.client.submit([DOI])
        wrong = self.endpoint("campus", key=os.urandom(32))
        name = jid + ".ask"
        self.assertNotEqual(wrong.mail.box, self.client.mail.box)
        self.assertNotIn(name, wrong.mail.names())
        wrong.mail.path(name).write_bytes(self.client.mail.path(name).read_bytes())
        with self.assertRaises(ValueError):
            wrong.mail.receive(name)
        wrong.tick()
        self.assertFalse(wrong.rows())
        self.collector.assert_not_called()

    def test_tampered_or_renamed_request(self):
        (jid,) = self.client.submit([DOI])
        ask = self.client.mail.path(jid + ".ask")
        original = ask.read_bytes()
        self.assertNotIn(DOI.encode(), original)
        ask.write_bytes(original[:-1] + bytes([original[-1] ^ 1]))
        self.client.mail.path(uuid.uuid4().hex + ".ask").write_bytes(original)
        self.campus.tick()
        self.collector.assert_not_called()
        ask.write_bytes(original)
        self.campus.tick()
        self.run_job.assert_called_once_with([DOI])

    def test_bad_seen_does_not_block_valid_result(self):
        (jid,) = self.client.submit()
        self.campus.tick()
        self.campus.mail.path(jid + ".seen").write_bytes(b"partial receipt")
        self.client.tick()
        self.assertEqual(self.client_record(jid)["stage"], "done")
        self.assertEqual(self.client_record(jid)["rev"], 1)
        self.collector.assert_not_called()

    def test_wrong_job_and_revision_cannot_replace_result(self):
        (jid,) = self.client.submit([DOI])
        self.campus.tick()
        base = jid + ".r0001"
        packet = self.campus.mail.receive(base)
        self.campus.mail.send(base, {**packet, "job": {**packet["job"], "item": "10.1234/other"}})
        self.client.tick()
        self.assertEqual(self.client_record(jid)["rev"], 0)
        self.campus.mail.send(base, {**packet, "rev": 2})
        self.client.tick()
        self.assertFalse(list(self.client.library.iterdir()))
        self.campus.mail.send(base, packet)
        self.client.tick()
        self.assertEqual(self.client_record(jid)["rev"], 1)
        dest = self.destination(jid)
        self.campus.mail.send(base, {**packet, "notice": "error", "result": None})
        self.client.tick()
        self.assertEqual(self.destination(jid), dest)

    def test_partial_sync_and_tampered_parts_never_publish(self):
        self.prepare_files()
        (jid,) = self.client.submit([DOI])
        self.campus.tick()
        part = self.campus.mail.path(jid + ".r0001.001")
        payload = part.read_bytes()
        self.assertNotIn(PDF, payload)
        hold = self.root / "not-yet-synced"
        part.rename(hold)
        self.client.tick()
        self.assertEqual(self.client_record(jid)["stage"], "waiting")
        self.assertFalse(list(self.client.library.iterdir()))
        part.write_bytes(payload[:-1] + bytes([payload[-1] ^ 1]))
        self.client.tick()
        self.assertEqual(self.client_record(jid)["rev"], 0)
        self.assertFalse(list(self.client.library.iterdir()))
        self.campus.mail.put(part.name, b"!" * len(PDF))
        self.client.tick()
        self.assertFalse(list(self.client.library.iterdir()))
        part.write_bytes(payload)
        self.endpoint("client").tick()
        dest = self.destination(jid)
        self.assertEqual((dest / "main.pdf").read_bytes(), PDF)
        self.assertEqual(next(dest.glob("DATA-*.csv")).read_bytes(), CSV)
        self.run_job.assert_called_once_with([DOI])

    def test_interrupted_send_reuses_local_result(self):
        self.prepare_files()
        (jid,) = self.client.submit([DOI])
        original = self.campus.mail.put

        def disconnect(name, data):
            if name.endswith(".001"):
                raise FileNotFoundError("simulated disconnected drive")
            original(name, data)

        with patch.object(self.campus.mail, "put", side_effect=disconnect):
            with self.assertRaises(OSError):
                self.campus.tick()
        self.client.tick()
        self.assertEqual(self.client_record(jid)["stage"], "seen")
        self.assertEqual(record(self.campus.path(jid))["stage"], "sending")
        self.endpoint("campus", share=True).tick()
        self.client.tick()
        self.assertEqual((self.destination(jid) / "main.pdf").read_bytes(), PDF)
        self.run_job.assert_called_once_with([DOI])

    def test_running_claim_not_redownloaded(self):
        (jid,) = self.client.submit([DOI])
        self.campus.store(job_of(self.client_record(jid)), "running", rev=0)
        self.endpoint("campus").tick()
        self.client.tick()
        self.assertEqual(self.client_record(jid)["stage"], "done")
        self.assertFalse(self.client_record(jid)["dest"])
        self.assertIn("中断", self.client_record(jid)["summary"])
        self.campus.tick()
        self.collector.assert_not_called()

    def test_manifest_only_and_later_explicit_file_release(self):
        self.prepare_files()
        (jid,) = self.client.submit([DOI])
        self.endpoint("campus").tick()
        self.client.tick()
        dest = self.destination(jid)
        self.assertEqual([p.name for p in dest.iterdir()], ["metadata.json"])
        meta = record(dest / "metadata.json")
        self.assertIs(meta["files"], False)
        self.assertEqual(meta["main"]["sha256"], sha(PDF))
        self.assertFalse(any(p.endswith(".000") for p in self.client.mail.names()))
        self.campus.resend(jid)
        self.client.tick()
        self.assertEqual(self.client_record(jid)["rev"], 2)
        self.assertEqual((self.destination(jid) / "main.pdf").read_bytes(), PDF)
        self.assertEqual([p.name for p in dest.iterdir()], ["metadata.json"])
        self.run_job.assert_called_once_with([DOI])

    def test_manual_supplement_requires_explicit_campus_resend(self):
        (jid,) = self.client.submit([DOI])
        self.campus.tick()
        self.client.tick()
        first = self.destination(jid)
        self.assertEqual(record(first / "metadata.json")["state"], "manual")
        self.prepare_files(manual=True)
        self.campus.resend(jid)
        self.client.tick()
        self.assertEqual([p.name for p in self.destination(jid).iterdir()], ["metadata.json"])
        self.campus.resend(jid, manual=True)
        self.client.tick()
        dest = self.destination(jid)
        self.assertEqual((dest / "main.pdf").read_bytes(), PDF)
        self.assertEqual(next(dest.glob("DATA-*.csv")).read_bytes(), CSV)
        self.assertNotIn("private.csv", (dest / "metadata.json").read_text(encoding="utf-8"))
        self.assertEqual(self.client_record(jid)["rev"], 3)
        self.assertTrue((first / "metadata.json").is_file())
        self.run_job.assert_called_once_with([DOI])

    def test_refuse_wrong_role_unsafe_paths_and_concurrent_worker(self):
        with self.assertRaises(ValueError):
            self.campus.submit([DOI])
        with self.assertRaises(ValueError):
            self.client.resend(uuid.uuid4().hex)
        with self.assertRaises(ValueError):
            self.client.mail.path("../metadata.json")
        with self.assertRaises(ValueError):
            Bridge(
                "client", self.exchange, self.exchange / "private", self.client.library, self.key
            )
        with self.assertRaises(RuntimeError), lock_worker(self.campus.library):
            self.campus.tick()
        self.collector.assert_not_called()
