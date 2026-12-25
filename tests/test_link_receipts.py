"""End-to-end, offline tests for delivery plans, diagnostics and authenticated receipts."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from acquisition.collector import record, sha, slug, write_json
from bridge.cli import public_rows
from bridge.core import Bridge, job_of
from bridge.view import detail_text, elapsed, phase, tone, transfer_label
from tests.test_rc4_identity import BODY, document


class ReceiptTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.exchange = self.root / "exchange"
        self.exchange.mkdir()
        self.key = os.urandom(32)
        self.client = self.endpoint("client")
        self.campus = self.endpoint("campus")
        self.mail = self.client.mail
        doi = "10.1234/delivery"
        (self.jid,) = self.client.submit([doi])
        self.base = self.jid + ".r0001"
        self.ack = self.base + ".ack"
        self.pdf = document(
            [(20, 700, "Synthetic article for delivery testing")], [(20, 700, BODY)]
        )
        self.csv = b"x,y\n3,15\n"
        folder = self.campus.library / slug(doi)
        folder.mkdir()
        self.secret = "sensitive-sample"
        url = "https://www.nature.com/record?key=" + self.secret
        self.csv_name = f"DATA-{sha(self.csv)[:12]}.csv"
        self.row = {
            "doi": doi,
            "state": "done",
            "folder": folder.name,
            "main": {
                "file": "main.pdf",
                "bytes": len(self.pdf),
                "sha256": sha(self.pdf),
                "pages": 2,
                "source": url,
                "method": "citation_pdf_url",
            },
            "supplements": [
                {
                    "file": self.csv_name,
                    "bytes": len(self.csv),
                    "sha256": sha(self.csv),
                    "source": url,
                    "label": "Data",
                }
            ],
            "events": [
                {"code": "challenge", "url": url, "message": r"C:\private\file " + self.secret}
            ],
            "attachment_tasks": [{"url": url, "status": "待补取"}],
        }
        (folder / "main.pdf").write_bytes(self.pdf)
        (folder / self.csv_name).write_bytes(self.csv)
        write_json(folder / "metadata.json", self.row)
        collector = patch("bridge.core.Collector")
        self.addCleanup(collector.stop)
        self.fetch = collector.start().return_value.run
        self.fetch.return_value = [self.row]
        self.campus.tick()

    def endpoint(self, role):
        return Bridge(
            role,
            self.exchange,
            self.root / role,
            self.root / (role + "-library"),
            self.key,
            share=role == "campus",
        )

    def state(self, endpoint):
        return record(endpoint.path(self.jid))

    def assert_pending(self):
        self.assertNotIn(self.ack, self.mail.names())
        self.assertFalse(self.state(self.campus).get("confirmed_at"))
        self.assertFalse(list(self.client.library.iterdir()))

    def test_early_plan_and_out_of_order_parts_require_verified_commit(self):
        deferred = []
        for name in [self.base, self.base + ".000"]:
            src = self.mail.path(name)
            deferred.append((src.rename(self.root / name), src))
        self.client.tick()
        progress = self.state(self.client)["transfer"]
        self.assertEqual(
            progress,
            {
                "total": 2,
                "ready": 1,
                "ready_bytes": len(self.pdf),
                "bytes": len(self.csv) + len(self.pdf),
            },
        )
        self.assert_pending()
        deferred[0][0].rename(deferred[0][1])
        self.client.tick()
        self.assertEqual(self.state(self.client)["stage"], "waiting")
        self.assert_pending()
        deferred[1][0].rename(deferred[1][1])
        send = self.mail.send

        def during_commit(name, packet):
            self.assertEqual(name, self.ack)
            delivered = self.state(self.client)
            dest = self.client.library / delivered["dest"]
            self.assertEqual(delivered["stage"], "done")
            self.assertEqual((dest / "main.pdf").read_bytes(), self.pdf)
            self.assertEqual((dest / self.csv_name).read_bytes(), self.csv)
            self.assertEqual(record(dest / "metadata.json"), delivered["result"])
            return send(name, packet)

        with patch.object(self.mail, "send", side_effect=during_commit) as observe:
            self.client.tick()
            self.assertEqual(observe.call_count, 1)
        self.assertIn(self.ack, self.mail.names())
        self.assertFalse(self.state(self.campus).get("confirmed_at"))
        self.campus.tick()
        self.assertGreaterEqual(
            self.state(self.campus)["confirmed_at"], self.state(self.campus)["finished_at"]
        )
        self.fetch.assert_called_once()

    def test_bad_plan_cannot_block_final_receipt(self):
        name = self.base + ".plan"
        final = self.mail.path(self.base)
        held = final.rename(self.root / "held")
        plan = self.mail.receive(name)
        for sizes in [[True], [0], [10**10], [2] * 100, ["word"]]:
            with self.subTest(sizes=sizes):
                self.mail.send(name, {**plan, "sizes": sizes})
                self.client.tick()
                self.assertFalse(self.state(self.client).get("transfer"))
                self.assert_pending()
        self.mail.path(name).write_bytes(b"partial")
        self.client.tick()
        self.assert_pending()
        held.rename(final)
        self.client.tick()
        self.assertIn(self.ack, self.mail.names())

    def test_authenticated_wrong_hash_is_not_acknowledged(self):
        self.mail.put(self.base + ".001", b"!" * len(self.pdf))
        self.client.tick()
        self.assertTrue(self.state(self.client).get("issue"))
        self.assert_pending()
        self.mail.put(self.base + ".001", self.pdf)
        self.client.tick()
        self.assertFalse(self.state(self.client).get("issue"))
        self.assertIn(self.ack, self.mail.names())

    def test_ack_retry_after_restart_without_repeat_collection(self):
        with patch.object(self.mail, "send", side_effect=OSError("offline")):
            self.client.tick()
        state = self.state(self.client)
        self.assertEqual(state["stage"], "done")
        self.assertTrue(state.get("ack_pending"))
        self.assertNotIn(self.ack, self.mail.names())
        self.campus.tick()
        self.assertFalse(self.state(self.campus).get("confirmed_at"))
        self.endpoint("client").tick()
        self.assertFalse(self.state(self.client).get("ack_pending"))
        self.assertIn(self.ack, self.mail.names())
        self.campus.tick()
        self.assertTrue(self.state(self.campus)["confirmed_at"])
        self.assertEqual(self.state(self.client)["dest"], state["dest"])
        self.assertEqual(len(list(self.client.library.iterdir())), 1)
        self.fetch.assert_called_once()

    def test_old_receipt_invalid_after_resend(self):
        self.client.tick()
        self.campus.tick()
        original = self.mail.receive(self.ack)
        self.assertTrue(self.state(self.campus)["confirmed_at"])
        self.campus.resend(self.jid)
        resent = self.state(self.campus)
        self.assertEqual(resent["rev"], 2)
        self.assertNotEqual(resent["receipt"], original["receipt"])
        self.assertFalse(resent.get("confirmed_at"))
        ack2 = self.jid + ".r0002.ack"
        for false_ack in (
            original,
            {**original, "rev": 2},
            {"job": job_of(resent), "rev": 1, "receipt": resent["receipt"]},
        ):
            self.mail.send(ack2, false_ack)
            self.campus.tick()
            self.assertFalse(self.state(self.campus).get("confirmed_at"))
        self.client.tick()
        self.campus.tick()
        self.assertEqual(self.mail.receive(ack2)["receipt"], resent["receipt"])
        self.assertTrue(self.state(self.campus)["confirmed_at"])
        self.fetch.assert_called_once()

    def test_legacy_response_without_extensions(self):
        packet = self.mail.receive(self.base)
        self.mail.send(self.base, {k: packet[k] for k in ("job", "rev", "result", "notice")})
        self.mail.path(self.base + ".plan").rename(self.root / "legacy")
        self.client.tick()
        result = self.state(self.client)
        self.assertEqual(result["stage"], "done")
        self.assertFalse(result.get("details"))
        self.assertFalse(result.get("ack_pending"))
        self.assertNotIn(self.ack, self.mail.names())
        self.assertEqual((self.client.library / result["dest"] / "main.pdf").read_bytes(), self.pdf)

    def test_bad_optional_record_keeps_valid_files(self):
        with patch("bridge.core.make_details", side_effect=ValueError("bad details")):
            self.campus.resend(self.jid)
        self.client.tick()
        self.campus.tick()
        received = self.state(self.client)
        self.assertIsNone(received["details"])
        self.assertEqual(received["rev"], 2)
        self.assertTrue(self.state(self.campus)["confirmed_at"])
        self.assertEqual(
            (self.client.library / received["dest"] / "main.pdf").read_bytes(), self.pdf
        )

    def test_boolean_is_not_a_revision(self):
        first = self.mail.receive(self.base)
        self.mail.send(self.base, {**first, "rev": True})
        self.client.tick()
        self.assert_pending()
        self.mail.send(self.base, first)
        self.client.tick()
        real = self.mail.receive(self.ack)
        self.mail.send(self.ack, {**real, "rev": True})
        self.campus.tick()
        self.assertFalse(self.state(self.campus).get("confirmed_at"))

    def test_view_and_command_line_show_same_verified_result(self):
        self.assertEqual(phase(self.state(self.campus), "campus"), "待对方签收")
        self.client.tick()
        self.campus.tick()
        self.assertEqual(phase(self.state(self.campus), "campus"), "对方已签收")
        result = self.state(self.client)
        self.assertEqual(tone(result), "attention")
        self.assertEqual(elapsed(result, now=0), result["finished_at"] - result["when"])
        self.assertIn("2 份", transfer_label(result))
        full = detail_text(result, "client")
        short = detail_text(result, "client", limited=True)
        for token in (result["item"], self.jid[:8], self.csv_name, sha(self.pdf)):
            self.assertIn(token, full)
            self.assertNotIn(token, short)
        self.assertIn("www.nature.com", short)
        self.assertNotIn(self.secret, short)
        (data,) = public_rows(self.client, [self.jid])
        self.assertEqual(data["phase"], "本机已收")
        self.assertEqual(data["progress"]["ready"], 2)
        self.assertEqual(len(data["files"]), 2)
        self.assertIn(data["explanation"][0], short)
        self.assertNotIn("receipt", data)
        self.assertNotIn(self.secret, json.dumps(data))

    def test_diagnostics_are_sanitized_and_untrusted_fields_are_rejected(self):
        packet = self.mail.receive(self.base)
        details = packet["details"]
        self.assertEqual(details["domain"], "www.nature.com")
        self.assertEqual(details["pending"], 1)
        self.assertIn("challenge", details["issues"])
        self.assertNotIn(self.secret, json.dumps(packet))
        self.assertNotIn("private", json.dumps(details))
        for update in ({"receipt": "invalid"}, {"details": {**details, "raw": self.secret}}):
            self.mail.send(self.base, {**packet, **update})
            self.client.tick()
            self.assert_pending()
            self.assertNotIn(self.secret, json.dumps(self.state(self.client)))
        self.mail.send(self.base, packet)
        self.client.tick()
        self.assertEqual(self.state(self.client)["details"], details)
        self.assertIn(self.ack, self.mail.names())
