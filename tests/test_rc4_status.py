"""Offline checks for review candidates, actual transfers and older receipts."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from acquisition.collector import slug, write_json
from bridge.core import Bridge, describe
from bridge.details import make_details
from bridge.view import detail_text, file_count, phase, summary_text, tone, transfer_label
from ui.desktop import local_status, task_details

DOI = "10.1234/review"
IDENTITY = "首页未匹配 DOI 或完整题名"
LEGACY = dict(
    stage="done",
    id="a" * 32,
    when=1700000000,
    rev=1,
    item=DOI,
    dest="old-receipt",
    summary="待核对 · 仅清单 · 待核对",
)


class ReviewStatusTest(unittest.TestCase):
    def test_local_candidate_and_legacy_duplicates(self):
        row = dict(state="review", reason=IDENTITY, candidates=["review-123456abcdef.pdf"] * 2)
        self.assertEqual(local_status(row), "已下载待核验")
        self.assertEqual(task_details(row).count("review-123456abcdef.pdf"), 1)
        self.assertEqual(local_status(dict(row, candidates=[])), "待核对")

    def test_candidate_and_reason_but_no_pdf_transfer(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            exchange = root / "exchange"
            exchange.mkdir()
            key = os.urandom(32)
            client = Bridge("client", exchange, root / "client", root / "received", key)
            campus = Bridge("campus", exchange, root / "campus", root / "library", key, share=True)
            folder = campus.library / slug(DOI)
            folder.mkdir()
            candidate = "review-123456abcdef.pdf"
            (folder / candidate).write_bytes(b"synthetic candidate")
            recording = dict(
                doi=DOI,
                title="Private title",
                state="review",
                folder=folder.name,
                candidates=[candidate],
                events=[
                    {"code": "review", "message": IDENTITY + " SECRET"},
                    {"code": "network"},
                ],
            )
            write_json(folder / "metadata.json", recording)
            (jid,) = client.submit([DOI])
            with patch("bridge.core.Collector.run", return_value=[recording]):
                campus.tick()
            for rev in (1, 2):
                if rev == 2:
                    campus.resend(jid)
                client.tick()
                (row,) = client.rows()
                self.assertEqual(row["rev"], rev)
                self.assertEqual(row["summary"], campus.rows()[0]["summary"])
                self.assertIn("候选 PDF 待核验", row["summary"])
                self.assertIn("未回传正文", row["summary"])
                self.assertEqual(phase(row, "client"), "回执已收")
                self.assertEqual(transfer_label(row), "仅清单")
                self.assertEqual(file_count(row), 0)
                self.assertEqual(tone(row), "attention")
                received = client.library / row["dest"]
                self.assertEqual([p.name for p in received.iterdir()], ["metadata.json"])
                self.assertNotIn(candidate, str(row))
                self.assertNotIn("SECRET", str(row))
                for limited in (False, True):
                    text = detail_text(row, "client", limited=limited)
                    self.assertIn(IDENTITY, text)
                    self.assertIn("本次仅收到清单", text)
                    if limited:
                        self.assertNotIn(DOI, text)
                        self.assertNotIn("Private title", text)
                if rev == 2:
                    self.assertEqual(row["details"]["issues"], ["identity"])

    def test_existing_structured_receipt_and_partial_success(self):
        manifest = dict(state="review", files=True, reason="待核对")
        details = make_details(
            {"events": [{"code": "review", "message": "单页文件"}]},
            manifest,
            oa=False,
            cache=False,
        )
        row = dict(LEGACY, result=manifest, summary="待核对", details=details)
        self.assertIn("候选 PDF 待核验", summary_text(row))
        self.assertNotIn("候选 PDF", describe(manifest, 0, dict(details, issues=["review"])))
        self.assertNotIn("候选 PDF", describe(manifest, 0, dict(details, targeted=True)))
        row["transfer"] = dict(total=2, ready=2, bytes=72, ready_bytes=72)
        self.assertIn("仅回传 2 份附件", summary_text(row))
        self.assertEqual(file_count(row), 2)
        self.assertIsNone(file_count(dict(row, stage="waiting")))
        self.assertIsNone(file_count(dict(row, issue="error")))

    def test_old_receipts_do_not_imply_candidate_or_transferred_main(self):
        self.assertEqual(summary_text(LEGACY), "校内待核对 · 未回传正文")
        self.assertNotIn("候选", detail_text(LEGACY, "client"))
        self.assertEqual(transfer_label(LEGACY), "仅清单")
        old = dict(LEGACY, summary="已核验 · 2 个文件 · 正文 6 页，附件 1 份")
        self.assertEqual(file_count(old), 2)
        self.assertEqual(transfer_label(old), "2 份（旧回执）")
        self.assertIsNone(file_count(dict(old, summary="已核验")))
        self.assertEqual(file_count(dict(old, summary="已核验 · 仅清单 · 正文 6 页")), 0)
        self.assertEqual(file_count(dict(old, result={"files": False, "main": {"pages": 6}})), 0)
        self.assertIsNone(file_count(dict(old, item="ping")))
