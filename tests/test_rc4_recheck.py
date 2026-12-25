"""Offline collector tests. All papers, web responses, and verification results are synthetic."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from acquisition import collector as pb
from bridge.payload import export_result

DOI = "10.1234/example"
TITLE = "An example article"
ARTICLE = "https://example.org/article"
URL = "https://example.org/article.pdf"
DATA = b"%PDF-1.4 simulated document %%EOF"
DIGEST = pb.sha(DATA)
NAME = f"review-{DIGEST[:12]}.pdf"
IDENTITY = {"doi": DOI, "test": True}


def verified():
    return dict(pages=3, bytes=len(DATA), sha256=DIGEST, verified="题名")


class Recheck(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.folder = self.root / pb.slug(DOI)
        self.folder.mkdir()
        self.file = self.folder / NAME
        self.file.write_bytes(DATA)
        self.path = self.folder / "metadata.json"
        self.old = dict(
            doi=DOI,
            title=TITLE,
            article=ARTICLE,
            expected_pages=3,
            folder=self.folder.name,
            si_checked=True,
            state="review",
            candidates=[NAME],
            events=[
                dict(code="candidate", message="尝试 citation_pdf_url", url=URL),
                dict(code="review", message="首页未匹配 DOI 或完整题名", url=URL),
            ],
        )
        self.job = pb.Collector(self.root, log=lambda _: None, oa=False)
        self.addCleanup(self.job.web.close)
        self.job.web.get = Mock(side_effect=AssertionError("unexpected download"))
        patched = patch.object(pb, "inspect_pdf", return_value=verified())
        self.check = patched.start()
        self.addCleanup(patched.stop)

    def collect(self, **overrides):
        pb.write_json(self.path, {**self.old, **overrides})
        return self.job.one(DOI)

    def test_duplicate_legacy_downloads_promoted_offline(self):
        row = self.collect(candidates=[NAME, NAME], events=self.old["events"] * 2)
        self.check.assert_called_once_with(DATA, DOI, TITLE, 3, identity=None)
        self.job.web.get.assert_not_called()
        self.assertEqual(row["state"], "done")
        self.assertEqual(row["main"]["source"], URL)
        self.assertEqual(self.file.read_bytes(), DATA)
        self.assertEqual(row["candidates"], [])
        manifest, paths = export_result(self.root, DOI, row, files=True)
        self.assertEqual(manifest["main"]["method"], "网站获取")
        self.assertEqual(paths["main.pdf"].read_bytes(), DATA)

    def test_new_page_identity_rechecks_before_pdf_and_discovers_data(self):
        def inspect(data, doi="", title="", expected=0, *, identity=None, si=False):
            if si:
                return verified()
            if identity != IDENTITY:
                raise pb.Problem("review", "首页未匹配 DOI 或完整题名")
            return verified()

        self.check.side_effect = inspect
        page = pb.article_info(b'<a href="/table.csv">Source data</a>', ARTICLE)
        page.update(doi=DOI, identity=IDENTITY, main={URL: "download"})
        table = "https://example.org/table.csv"
        self.job.web.get.side_effect = [(b"html", ARTICLE), (b"x,y\n1,2\n", table)]
        with patch.object(pb, "article_info", return_value=page):
            row = self.collect()
        calls = [c.args[0] for c in self.job.web.get.call_args_list]
        self.assertEqual(calls, [pb.doi_url(DOI), table])
        self.assertEqual(self.check.call_count, 2)
        self.assertEqual(row["identity"], IDENTITY)
        self.assertEqual(row["expected_pages"], 3)
        self.assertEqual(row["state"], "done")
        self.assertEqual(len(row["supplements"]), 1)
        self.assertEqual(row["candidates"], [])
        self.assertEqual(self.job.one(DOI), row)

    def test_manual_import_can_use_identity_but_requires_explicit_sharing(self):
        pb.write_json(self.path, {**self.old, "identity": IDENTITY})
        row = self.job.one(DOI, manual=self.file)
        self.check.assert_called_once_with(DATA, DOI, TITLE, 3, identity=IDENTITY)
        self.assertEqual(row["main"]["method"], "手动导入")
        self.assertEqual(export_result(self.root, DOI, row, files=True)[1], {})
        _, paths = export_result(self.root, DOI, row, files=True, allow_manual=True)
        self.assertIn("main.pdf", paths)

    def test_unrelated_landing_page_cannot_supply_identity(self):
        self.check.side_effect = pb.Problem("review", "首页未匹配 DOI 或完整题名")
        page = pb.article_info(b"<html></html>", ARTICLE)
        page.update(doi="10.1234/other", identity=IDENTITY)
        self.job.web.get.side_effect = [(b"html", ARTICLE)]
        with patch.object(pb, "article_info", return_value=page):
            row = self.collect()
        self.assertNotIn("identity", row)
        self.check.assert_called_once_with(DATA, DOI, TITLE, 3, identity=None)
        self.assertEqual(row["state"], "review")

    def test_openalex_title_retries_same_batch_without_downloading_twice(self):
        self.job.oa = True
        self.job.web.get.side_effect = [
            (b'<iframe src="/article.pdf"></iframe>', ARTICLE),
            (DATA, URL),
        ]
        self.check.side_effect = [pb.Problem("review", "首页未匹配 DOI 或完整题名"), verified()]
        with patch.object(pb, "open_locations", return_value=(TITLE, {URL: "OpenAlex"}, "")):
            row = self.job.one(DOI)
        self.assertEqual(row["state"], "done")
        self.assertEqual(self.check.call_args.args[2], TITLE)
        self.assertEqual(row["main"]["method"], "iframe")
        self.assertEqual(self.job.web.get.call_count, 2)

    def test_still_unverified_is_saved_and_never_exported(self):
        self.check.side_effect = pb.Problem("review", "首页未匹配 DOI 或完整题名")
        self.job.web.get.side_effect = pb.Problem("network", "offline")
        row = self.collect(candidates=[NAME, NAME], events=self.old["events"] * 2)
        self.check.assert_called_once()
        self.assertEqual(row["state"], "review")
        self.assertEqual(row["candidates"], [NAME])
        self.assertEqual(row["candidate_sources"][NAME]["sha256"], DIGEST)
        self.assertEqual(export_result(self.root, DOI, row, files=True)[1], {})
        self.check.side_effect = None
        self.job.si = False
        self.job.web.get.reset_mock()
        self.assertEqual(self.job.one(DOI)["state"], "done")
        self.job.web.get.assert_not_called()

    def test_unknown_manual_mismatched_or_unsafe_sources_not_promoted(self):
        self.job.web.get.side_effect = pb.Problem("network", "offline")
        other = "10.1234/other"
        cases = [
            dict(events=[]),
            dict(events=[dict(code="review")]),
            dict(events=[self.old["events"][0], dict(code="review", url=ARTICLE)]),
            dict(doi=other),
            dict(folder=pb.slug(other)),
            dict(candidates=["../" + NAME]),
            dict(candidate_sources={NAME: dict(source=URL, method="手动导入", sha256=DIGEST)}),
            dict(candidate_sources={NAME: dict(source=URL, method="download", sha256="0" * 64)}),
            dict(
                candidate_sources={
                    NAME: dict(source="file:///example.pdf", method="download", sha256=DIGEST)
                }
            ),
            dict(supplements=[dict(sha256=DIGEST)]),
        ]
        (self.root / NAME).write_bytes(DATA)
        for override in cases:
            with self.subTest(override=override):
                self.assertNotIn("main", self.collect(**override))
                self.check.assert_not_called()

    def test_modified_or_hardlinked_candidate_not_promoted(self):
        self.job.web.get.side_effect = pb.Problem("network", "offline")
        self.file.write_bytes(b"changed")
        self.assertNotIn("main", self.collect())
        self.file.write_bytes(DATA)
        (self.root / "alias.pdf").hardlink_to(self.file)
        self.assertNotIn("main", self.collect())
        self.check.assert_not_called()

    def test_refresh_does_not_replace_verified_file_with_a_candidate(self):
        data = b"previously verified"
        (self.folder / "main.pdf").write_bytes(data)
        main = dict(file="main.pdf", pages=2, sha256=pb.sha(data), bytes=len(data))
        self.job.refresh = True
        self.job.web.get.side_effect = pb.Problem("network", "offline")
        row = self.collect(main=main)
        self.assertEqual(row["main"], main)
        self.assertEqual((self.folder / "main.pdf").read_bytes(), data)
        self.check.assert_not_called()


if __name__ == "__main__":
    unittest.main()
