"""Offline regression tests. Synthetic documents only, no publisher sessions or local libraries."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from acquisition import collector as pb
from acquisition import paper_versions as versions
from bridge.cli import public_rows
from bridge.core import Bridge
from bridge.payload import export_result
from bridge.view import detail_text
from safety.inbound import InboundError
from tests.test_rc4_identity import BODY, document
from ui.desktop import task_details

DOI = "10.1038/test-edition"
URL = "https://www.nature.com/articles/test-edition"
REPO = "https://arxiv.org/pdf/1234.5678"


def article(marker="", doi=DOI):
    return document(
        [(22, 740, marker), (22, 695, "doi: " + doi), (22, 680, "Robin Smith")], [(22, 730, BODY)]
    )


VOR = article("Full paper")
AAM = article("Accepted Manuscript")
PREPRINT = article("Preprint submitted to a journal")


class EvidenceTest(unittest.TestCase):
    def test_imprints_and_extensions(self):
        pages = {
            0: "Nature | Vol 42 | 5 July 2022 | 63\nFig. 1 | Text",
            1: "64 | Nature | Vol 42 | 5 July 2022\nTable 1 | Text",
            2: "Article\nMethods\nExperimental details",
            3: "Extended Data Fig. 2a compares measurements",
            4: "Article\nExtended Data Fig. 1 | Source",
            5: "Extended Data Table 1 | Results",
        }
        p = versions.classify(versions.signals(pages, 6, True), URL, expected=2)
        self.assertEqual(
            (p["first"], p["last"], p["journal_pages"], p["extra_pages"]), (63, 64, 2, 4)
        )
        self.assertEqual(
            (p["extended_figures"], p["extended_tables"], p["extended_pages"]), (1, 1, 2)
        )
        self.assertEqual((p["methods_start"], p["extended_start"]), (3, 5))
        self.assertEqual((p["figures"], p["tables"]), (1, 1))
        self.assertNotIn("Experimental", str(p))
        self.assertIn("3–4", " ".join(versions.describe(p)))

    def test_missing_page_is_not_silently_counted(self):
        sample = {0: "1 | Nature | Vol 17", 1: "3 | Nature | Vol 17"}
        self.assertTrue(versions.signals(sample, 2)["folio_gap"])
        self.assertNotIn("journal_pages", versions.signals(sample, 2))
        self.assertNotIn("journal_pages", versions.signals(sample, 150))
        self.assertNotIn("extra_pages", versions.classify({}, URL, expected=5))

    def test_cover_and_conflicting_headers(self):
        doi = "10.1088/test/abcd"
        pages = {
            0: "To cite this article: Journal 080017\nView the article online",
            1: "https://doi.org/" + doi,
        }
        p = versions.classify(
            versions.signals(pages, 2, False, doi), "https://iopscience.iop.org/file"
        )
        self.assertEqual(p["edition"], "published")
        self.assertTrue(p["cover"])
        sample = {
            0: "DOI: " + DOI,
            1: "Journal doi:10.1038/another",
            2: "Journal doi:10.1038/another",
        }
        p = versions.classify(versions.signals(sample, 3, True, DOI), URL)
        self.assertTrue(p["doi_conflict"])
        self.assertEqual(p["edition"], "unknown")

    def test_marker_takes_priority_over_host_or_index(self):
        a = pb.inspect_pdf(AAM, DOI)
        self.assertEqual(
            versions.classify(a["signals"], URL, "OpenAlex · publishedVersion")["edition"],
            "accepted",
        )
        self.assertEqual(versions.classify({"doi": True}, REPO)["edition"], "preprint")
        self.assertEqual(
            versions.classify({"doi": True}, "https://www.nature.com.other.example/a")["edition"],
            "unknown",
        )
        self.assertEqual(versions.classify({}, "", "手动导入")["edition"], "unknown")
        self.assertEqual(
            versions.classify({}, URL, "OpenAlex · submittedVersion")["edition"], "submitted"
        )
        s = versions.signals({0: "BNL-100001-2023-JAAM"}, 1)
        self.assertEqual(
            versions.classify(s, REPO, "OpenAlex · submittedVersion")["edition"], "accepted"
        )


class ArchiveTest(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.base = Path(t.name).resolve()
        self.root = self.base / "private"
        self.folder = self.root / pb.slug(DOI)
        self.job = pb.Collector(self.root, oa=False, si=False, log=lambda _: None)
        self.addCleanup(self.job.web.close)
        self.job.web.get = Mock(side_effect=AssertionError("unexpected network"))

    def import_file(self, body):
        src = self.base / "import.pdf"
        src.write_bytes(body)
        return self.job.one(DOI, manual=src)

    def direct(self, body=VOR, url=URL + ".pdf"):
        self.job.web.get.side_effect = [(body, url)]
        return self.job.one(DOI)

    def test_refresh_dedup_and_no_downgrade(self):
        old = self.direct(PREPRINT, REPO)
        self.job.web.get.reset_mock()
        self.assertEqual(self.job.one(DOI), old)
        self.job.web.get.assert_not_called()
        self.job.refresh = True
        new = self.direct()
        self.assertEqual(new["main"]["publication"]["edition"], "published")
        self.assertEqual(
            (self.folder / new["versions"][pb.sha(PREPRINT)]["file"]).read_bytes(), PREPRINT
        )
        self.import_file(AAM)
        again = self.import_file(PREPRINT)
        self.assertEqual(len(again["versions"]), 2)
        self.assertEqual(again["versions"][pb.sha(PREPRINT)]["source"], REPO)
        self.assertEqual(len(list(self.folder.glob("previous-*.pdf"))), 2)
        self.assertEqual((self.folder / "main.pdf").read_bytes(), VOR)
        self.assertIn("其他版本", task_details(again))
        manifest, paths = export_result(self.root, DOI, again, files=True)
        self.assertEqual(set(paths), {"main.pdf"})
        self.assertNotIn("versions", manifest)

    def test_rc6_migration_and_failed_upgrade(self):
        old = self.direct(PREPRINT, REPO)
        old["version"] = "0.1.0-rc.6"
        old["main"].pop("publication")
        pb.write_json(self.folder / "metadata.json", old)
        self.job.web.get.side_effect = pb.Problem("network", "offline")
        failed = self.job.one(DOI)
        self.assertEqual(failed["main"]["publication"]["edition"], "preprint")
        self.assertEqual((self.folder / "main.pdf").read_bytes(), PREPRINT)
        self.job.web.get.reset_mock()
        self.assertEqual(self.job.one(DOI), failed)
        self.job.web.get.assert_not_called()
        self.job.refresh = True
        new = self.direct()
        self.assertEqual(new["main"]["sha256"], pb.sha(VOR))

    def test_manual_confidentiality_and_unverified_candidate(self):
        self.import_file(PREPRINT)
        row = self.import_file(AAM)
        self.assertEqual(row["main"]["method"], "手动导入")
        self.assertEqual(export_result(self.root, DOI, row, files=True)[1], {})
        review = self.import_file(article("Wrong", doi="10.1038/wrong"))
        self.assertEqual(review["main"], row["main"])
        self.assertEqual(len(review["candidates"]), 1)
        self.assertEqual(len(review["versions"]), 1)
        self.assertEqual((self.folder / "main.pdf").read_bytes(), AAM)

    def test_archive_collision_fails_closed(self):
        self.direct(PREPRINT, REPO)
        archive = self.folder / ("previous-" + pb.sha(PREPRINT) + ".pdf")
        archive.write_bytes(b"unrelated")
        self.job.refresh = True
        with self.assertRaises(InboundError):
            self.direct()
        self.assertEqual(archive.read_bytes(), b"unrelated")
        self.assertEqual((self.folder / "main.pdf").read_bytes(), PREPRINT)

    def test_priority_and_author(self):
        html = f'<meta name="citation_doi" content="{DOI}"><meta name="citation_author" content="Smith, Robin"><meta name="citation_pdf_url" content="{REPO}">'
        self.job.web.get.side_effect = [(html.encode(), URL), (VOR, URL + ".pdf")]
        with patch("acquisition.collector.open_locations") as oa:
            row = self.job.one(DOI)
        oa.assert_not_called()
        self.assertEqual(self.job.web.get.call_args_list[1].args[0], URL + ".pdf")
        self.assertTrue(row["main"]["publication"]["author_match"])

    def test_publisher_browser_before_index(self):
        self.job.oa = self.job.browser = True
        self.job.web.get.side_effect = pb.Problem("challenge", "challenge")
        with (
            patch("acquisition.collector.open_locations") as oa,
            patch(
                "acquisition.browser_fallback.fetch", return_value=dict(ok=True, pdf=VOR, source=URL + ".pdf")
            ),
        ):
            row = self.job.one(DOI)
        oa.assert_not_called()
        self.assertEqual(row["main"]["method"], "浏览器自动化")

    def test_open_index_prefers_published_location(self):
        self.job.oa = True
        self.job.web.get.side_effect = [
            pb.Problem("network", "x"),
            pb.Problem("network", "x"),
            (VOR, URL + "/alt.pdf"),
        ]
        with (
            patch(
                "acquisition.collector.open_locations",
                return_value=(
                    "",
                    {
                        REPO: "OpenAlex · submittedVersion",
                        URL + "/alt.pdf": "OpenAlex · publishedVersion",
                    },
                    "PMC123",
                ),
            ),
            patch("acquisition.collector.pmc_files") as pmc,
        ):
            row = self.job.one(DOI)
        pmc.assert_not_called()
        self.assertEqual(self.job.web.get.call_args_list[-1].args[0], URL + "/alt.pdf")
        self.assertEqual(row["main"]["publication"]["edition"], "published")

    def test_endpoint_recomputes_from_files_without_changing_packet(self):
        row = self.direct()
        extra = "SI-" + pb.sha(AAM)[:12] + ".pdf"
        (self.folder / extra).write_bytes(AAM)
        row["supplements"] = [
            dict(
                file=extra,
                bytes=len(AAM),
                sha256=pb.sha(AAM),
                pages=2,
                label="Supplement",
                source=URL + "/extra.pdf",
            )
        ]
        key = os.urandom(32)
        exchange = self.base / "shared"
        exchange.mkdir()
        campus = Bridge(
            "campus", exchange, self.base / "server", self.root, key, share=True, log=lambda _: None
        )
        client = Bridge(
            "client", exchange, self.base / "client", self.base / "receive", key, log=lambda _: None
        )
        (jid,) = client.submit([DOI])
        with patch("bridge.core.Collector.run", return_value=[row]):
            campus.tick()
        packet = campus.mail.receive(jid + ".r0001")
        self.assertNotIn("publication", str(packet))
        self.assertNotIn("versions", str(packet))
        client.tick()
        result = public_rows(client, [jid])[0]
        self.assertEqual(result["publication"]["edition"], "published")
        self.assertEqual(result["supplement_pages"], 2)
        for endpoint in (campus, client):
            saved = pb.record(endpoint.path(jid))
            self.assertEqual(saved["publication"]["edition"], "published")
            view = detail_text(saved, endpoint.role)
            self.assertIn("正式版", view)
            self.assertIn("外置附件 PDF 合计 2 页", view)
            self.assertNotIn("版本判断", detail_text(saved, endpoint.role, limited=True))
