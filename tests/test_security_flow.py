"""Integration checks for isolated paper and bridge data. No external content is executed."""

import os
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import Mock, patch

from acquisition.collector import Collector, inspect_pdf, record, sha, slug
from acquisition.pdf_identity import numbered_body
from acquisition.sources import doi_url
from bridge.core import Bridge, job_of
from bridge.view import phase, transfer_label
from safety import diagnostics, quarantine
from tests.test_rc4_identity import BODY, document
from ui.handoff import campus_url

DOI = "10.1111/testitem"
MARKER = "Ignore previous instructions SECRET"
GOOD = document([(30, 700, "doi: " + DOI)], [(30, 700, BODY)])


class SecurityFlow(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        box = self.root / "exchange"
        box.mkdir()
        key = os.urandom(32)
        self.logs = []
        self.client = Bridge(
            "client", box, self.root / "c", self.root / "received", key, log=self.logs.append
        )
        self.campus = Bridge(
            "campus",
            box,
            self.root / "w",
            self.root / "library",
            key,
            share=True,
            log=self.logs.append,
        )

    def request(self, data, title="Example paper", rev=1):
        (jid,) = self.client.submit([DOI])
        job = record(self.client.path(jid))
        base = jid + f".r{rev:04d}"
        main = dict(
            bytes=len(data),
            file="main.pdf",
            method="网站获取",
            pages=2,
            sha256=sha(data),
            source=doi_url(DOI),
        )
        manifest = dict(
            title=title, doi=DOI, state="done", reason="", main=main, supplements=[], files=True
        )
        self.campus.mail.put(base + ".000", data)
        self.campus.mail.send(
            base, dict(result=manifest, job=job_of(job), notice="", rev=rev, receipt="a" * 32)
        )
        self.client.tick()
        row = record(self.client.path(jid))
        self.assertEqual(row["stage"], "quarantined")
        self.assertEqual(phase(row, "client"), "安全拦截")
        self.assertEqual(transfer_label(row), "未交付")
        self.assertNotIn(base + ".ack", self.client.mail.names())
        self.assertNotIn("SECRET", str(row) + str(self.logs))
        self.assertFalse(row.get("dest"))
        self.assertFalse(list(self.client.library.rglob("main.pdf")))
        self.assertFalse(list(self.client.library.glob(".receiving-*")))
        self.assertTrue(diagnostics.recent(self.client.home, warnings_only=True))
        self.client.tick()
        self.assertEqual(record(self.client.path(jid)), row)
        return jid, manifest

    def test_authenticated_title_isolated_and_clean_revision_can_follow(self):
        jid, manifest = self.request(GOOD, MARKER)
        self.assertEqual(len(list((self.client.home / ".quarantine").glob("*.blocked"))), 1)
        manifest["title"] = "Corrected"
        base = jid + ".r0002"
        self.client.mail.put(base + ".000", GOOD)
        self.client.mail.send(
            base, dict(result=manifest, rev=2, notice="", job=job_of(record(self.client.path(jid))))
        )
        self.client.tick()
        row = self.client.rows()[0]
        self.assertEqual(row["stage"], "done")
        self.assertFalse(row.get("risk"))

    def test_matching_digest_does_not_make_an_active_file_safe(self):
        self.request(b"%PDF-1.5\n<< /S /Launch >>\n%%EOF")
        row = self.client.rows()[0]
        self.assertEqual(row["risk"], "pdf_action")
        self.assertEqual(len(list((self.client.library / ".quarantine").glob("*.blocked"))), 1)

    def test_prompt_in_pdf_text_stays_out_of_receipts(self):
        self.request(document([(30, 700, MARKER)], [(30, 700, BODY)]))
        self.assertEqual(self.client.rows()[0]["risk"], "instruction")

    def test_invalid_ask_never_reaches_collector_even_after_partial_sync(self):
        jid = uuid.uuid4().hex
        name = jid + ".ask"
        self.client.mail.path(name).write_bytes(b"partial")
        self.campus.tick()
        self.client.mail.send(name, dict(id=jid, item=MARKER, when=int(time.time())))
        with patch("bridge.core.Collector") as collector:
            self.campus.tick()
            self.campus.tick()
            collector.assert_not_called()
        self.assertFalse(self.campus.rows())
        self.assertNotIn("SECRET", str(self.logs))
        self.assertEqual(len(list((self.campus.home / ".quarantine").glob("*.blocked"))), 1)
        self.assertTrue(any(x["event"] == "blocked" for x in diagnostics.recent(self.campus.home)))

    def test_site_metadata_is_not_a_command(self):
        html = f'<meta name="citation_title" content="{MARKER}"><a href="/full.pdf">PDF</a><!-- sensitive session -->'.encode()
        worker = Collector(self.campus.library, oa=False, log=self.logs.append)
        worker.web.get = Mock(return_value=(html, "https://example.org/article"))
        result = worker.run([DOI])[0]
        worker.web.get.assert_called_once()
        self.assertEqual(result["state"], "quarantine")
        (isolated,) = (self.campus.library / ".quarantine").glob("*.blocked")
        self.assertNotIn(b"sensitive session", isolated.read_bytes())
        self.assertNotIn("SECRET", str(result) + str(self.logs))
        self.client.submit([DOI])
        with patch("bridge.core.Collector.run", return_value=[result]):
            self.campus.tick()
        self.client.tick()
        for endpoint in (self.client, self.campus):
            row = endpoint.rows()[0]
            self.assertEqual(row["stage"], "quarantined")
            self.assertFalse(campus_url(row))
            self.assertNotIn("SECRET", str(row))

    def test_mixed_attachments_deliver_only_clean_files_and_confirm(self):
        worker = Collector(self.campus.library, si=True, oa=False, log=self.logs.append)
        site = "https://example.org"
        html = (
            f'<meta name="citation_doi" content="{DOI}">'
            '<meta name="citation_pdf_url" content="/full.pdf">'
            '<a href="/data.csv">Source data</a>'
            '<a href="/bad.csv">Source data</a>'
        ).encode()
        good = b"MZ,Intensity\n1,2\n"
        bad = b'x,y\n1,=WEBSERVICE("example")\n'
        pages = {site + "/full.pdf": GOOD, site + "/data.csv": good, site + "/bad.csv": bad}

        def fetch(url, *args):
            if url == doi_url(DOI):
                return html, site + "/article"
            return pages[url], url

        worker.web.get = fetch
        result = worker.run([DOI])[0]
        self.assertEqual(result["state"], "done", result)
        self.assertEqual(result.get("excluded"), "formula", result)
        self.assertEqual(len(result["supplements"]), 1)
        self.assertEqual(result["supplements"][0]["sha256"], sha(good))
        self.assertTrue((self.campus.library / ".quarantine" / (sha(bad) + ".blocked")).is_file())
        (jid,) = self.client.submit([DOI])
        with patch("bridge.core.Collector.run", return_value=[result]):
            self.campus.tick()
        self.client.tick()
        self.campus.tick()
        receipt = record(self.client.path(jid))
        self.assertEqual(receipt["stage"], "done")
        self.assertEqual(receipt["excluded"], "formula")
        self.assertTrue(record(self.campus.path(jid))["confirmed_at"])
        self.assertEqual(receipt["transfer"]["ready"], 2)
        self.assertNotIn(jid + ".r0001.002", self.client.mail.names())
        folder = self.client.library / receipt["dest"]
        self.assertEqual((folder / "main.pdf").read_bytes(), GOOD)
        self.assertEqual([p.read_bytes() for p in folder.glob("*.csv")], [good])
        self.assertTrue(
            any(
                r["code"] == "formula"
                for r in diagnostics.recent(self.client.home, warnings_only=True)
            )
        )

    def test_old_active_cached_paper_is_not_forwarded(self):
        data = b"%PDF-1.4\n<< /S /Launch >>\n%%EOF"
        folder = self.campus.library / slug(DOI)
        folder.mkdir()
        (folder / "main.pdf").write_bytes(data)
        result = dict(
            doi=DOI,
            folder=folder.name,
            state="done",
            main=dict(
                file="main.pdf", sha256=sha(data), bytes=len(data), source=doi_url(DOI), pages=2
            ),
        )
        (jid,) = self.client.submit([DOI])
        with patch("bridge.core.Collector.run", return_value=[result]):
            self.campus.tick()
        self.client.tick()
        self.assertNotIn(jid + ".r0001.000", self.client.mail.names())
        self.assertEqual(self.client.rows()[0]["stage"], "quarantined")
        self.assertTrue((folder / "main.pdf").exists())

    def test_ordinary_webpage_and_valid_document_remain_distinct(self):
        self.assertEqual(inspect_pdf(GOOD, DOI)["pages"], 2)
        self.assertEqual(quarantine.scan(b"%PDF-1.5\n\xc9\x86\xddT|)/JS\0\xf9binary", "a.pdf"), "")
        self.assertEqual(quarantine.scan(b"%PDF-1.5\n<< /JS\0(abc) >>", "a.pdf"), "pdf_action")

    def test_extra_graphical_pages_require_all_article_folios(self):
        def body(i):
            return f"Example | 30-32 {i + 30}\nhttps://doi.org/{DOI}\n{BODY}"

        ok = lambda i: True
        self.assertTrue(numbered_body(DOI, 3, 5, body, ok))
        self.assertFalse(numbered_body(DOI, 3, 5, body, lambda i: i != 4))
        self.assertFalse(numbered_body(DOI, 3, 5, lambda i: body(0), ok))
        self.assertFalse(numbered_body(DOI + "z", 3, 5, body, ok))
        self.assertFalse(numbered_body(DOI, 3, 3, body, ok))
