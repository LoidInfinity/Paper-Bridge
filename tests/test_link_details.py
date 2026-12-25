"""Regression tests for the encrypted diagnostic sidecar. No files or network."""

import copy
import json
import unittest

from bridge.details import format_details, make_details, validate_details

DOI = "10.1038/example"
ARTICLE = "https://www.nature.com/articles/example"
TARGET = ARTICLE + "#MOESM33"
URL = "https://static-content.springer.com/media/paper_MOESM33_ESM.xlsx"
OTHER = "https://internal-secret.example/paper_MOESM3_ESM.xlsx"


class DetailTest(unittest.TestCase):
    def test_publisher_and_privacy(self):
        row = {
            "main": {
                "method": "citation_pdf_url",
                "source": "https://www.nature.com/SECRET?token=SECRET",
            },
            "events": [{"code": "preview", "message": "SECRET"}, {"code": "verified", "url": "SECRET"}],
            "title": "SECRET",
            "input": "SECRET",
            "expected_pages": 11,
            "attachment_tasks": [
                {"status": "待补取", "label": "SECRET"},
                {"status": "仅链接", "url": "SECRET"},
            ],
        }
        manifest = {"main": {"method": "网站获取"}, "state": "done"}
        before = copy.deepcopy((row, manifest))
        d = make_details(row, manifest, oa=True, cache=False)
        self.assertEqual((row, manifest), before)
        self.assertEqual((d["source"], d["domain"]), ("publisher", "www.nature.com"))
        self.assertFalse(d["oa_queried"])
        self.assertEqual((d["pending"], d["links"], d["expected_pages"]), (1, 1, 11))
        self.assertEqual(d["issues"], [])
        self.assertNotIn("SECRET", json.dumps([d, format_details(d)]))
        self.assertLess(len(json.dumps(d)), 1024)

    def test_origin_and_cache(self):
        for method, domain, origin in [
            ("OpenAlex · authorAcceptedManuscript", "internal-secret.example", "openalex"),
            ("OpenAlex · publishedVersion", "www.nature.com", "openalex"),
            ("PMC 开放数据集 · 作者手稿", "pmc-oa-opendata.s3.amazonaws.com", "pmc"),
            ("直接 PDF", "other.private.example", "web"),
            ("手动导入", "", "manual"),
        ]:
            row = {
                "main": {"source": "https://" + domain if domain else "", "method": method},
                "events": [{"code": "index"}, {"code": "challenge"}],
            }
            for cache, manual in [(False, False), (True, False), (None, True)]:
                d = make_details(row, {"main": {}, "state": "done"}, oa=True, cache=cache, manual=manual)
                self.assertEqual(d["source"], origin)
                self.assertEqual(d["oa_queried"], not cache and not manual)
                self.assertFalse(d["issues"])
                self.assertNotIn("private.example", json.dumps(d))

    def test_non_target_hidden(self):
        row = {
            "main": {"method": "PMC 开放数据集", "source": "https://pmc.ncbi.nlm.nih.gov/x"},
            "events": [{"code": "index"}, {"code": "preview"}, {"code": "challenge", "url": OTHER}],
            "expected_pages": 33,
            "attachment_tasks": [{"status": "待补取", "url": OTHER}, {"status": "仅链接", "url": OTHER}],
            "supplements": [{"source": OTHER, "sha256": "old"}, {"source": URL, "sha256": "ok"}],
        }
        m = {"state": "attachment", "supplements": [{"sha256": "ok", "source": TARGET}]}
        d = make_details(row, m, oa=True, cache=True, request=TARGET)
        self.assertTrue(d["targeted"])
        self.assertEqual(d["domain"], "static-content.springer.com")
        self.assertEqual(d["source"], "publisher")
        self.assertEqual(d["issues"], [])
        self.assertEqual(
            (d["pending"], d["links"], d["expected_pages"], d["oa_queried"]), (0, 0, None, False)
        )
        self.assertNotIn("internal-secret", json.dumps(d))

    def test_missing_focus(self):
        row = {
            "events": [
                {"code": "preview"},
                {"code": "challenge", "url": OTHER},
                {"code": "rate", "url": URL},
                {"code": "review", "message": "单页文件"},
            ],
            "attachment_tasks": [{"status": "待补取", "url": URL}, {"status": "待补取", "url": OTHER}],
        }
        d = make_details(row, {"state": "manual"}, oa=True, cache=False, request=TARGET)
        self.assertEqual(d["issues"], ["rate"])
        self.assertEqual(d["pending"], 1)
        self.assertIn("冷却", format_details(d)[-1])

    def test_only_article_or_target_diagnostics_are_forwarded(self):
        row = {
            "events": [
                {"code": "challenge", "url": ARTICLE},
                {"code": "rate", "url": ARTICLE + "2"},
                {"code": "access", "url": "https://internal.example/SECRET"},
            ]
        }
        m = {"state": "manual", "doi": DOI}
        d = make_details(row, m, oa=True, cache=False, request=TARGET)
        self.assertEqual(d["issues"], ["challenge"])
        self.assertNotIn("SECRET", json.dumps(d))

    def test_verified_main_with_pending_attachment(self):
        row = {
            "events": [
                {"code": "notpdf", "url": ARTICLE},
                {"code": "challenge", "url": URL},
                {"code": "index"},
            ],
            "attachment_tasks": [{"url": URL, "status": "待补取"}],
        }
        m = {"state": "done", "main": {"method": "网站获取"}}
        d = make_details(row, m, oa=True, cache=False)
        self.assertEqual(d["issues"], ["challenge"])
        self.assertEqual(d["pending"], 1)
        self.assertTrue(d["oa_queried"])
        resent = make_details(row, m, oa=True, cache=None, manual=True)
        self.assertFalse(resent["oa_queried"])
        self.assertEqual(resent["issues"], [])

    def test_review(self):
        event = {
            "code": "review",
            "message": r"C:\SECRET\abc.pdf，首页未匹配 DOI 或完整题名，少于期刊页码范围 9 页，https://secret.example/",
        }
        row = {"article": ARTICLE, "events": [event, event], "expected_pages": 9}
        d = make_details(row, {"state": "review"}, oa=False, cache=False)
        self.assertEqual(d["issues"], ["identity", "short"])
        self.assertIn("9 页", "\n".join(format_details(d)))
        self.assertNotIn("secret", json.dumps(d).lower())

    def test_no_entry_and_safe_reason(self):
        for code, message, token in [
            ("challenge", "SECRET", "challenge"),
            ("access", "HTTP 403", "access"),
            ("preview", "SECRET", "preview"),
            ("rate", "SECRET", "rate"),
            ("html", "发现 0 个正文入口，1 个候选附件", "no_link"),
            ("SECRET", "SECRET", "missing"),
        ]:
            d = make_details(
                {"events": [dict(code=code, message=message)]},
                {"state": "missing"},
                oa=False,
                cache=False,
            )
            self.assertIn(token, d["issues"])
            self.assertNotIn("SECRET", json.dumps(d))
            self.assertTrue(format_details(d)[-1].startswith("建议"))

    def test_untrusted_domain(self):
        for url in [
            "https://www.nature.com.example/SECRET",
            "https://www.nature.com@evil.test",
            "https://SECRET@www.nature.com/a",
            "https://SECRET.www.nature.com/",
            "https://[",
            "file:///C:/SECRET/",
            "https://www.nature.com:8999",
        ]:
            d = make_details(
                {"main": {"source": url}}, {"main": {}, "state": "done"}, oa=False, cache=False
            )
            self.assertIn(d["domain"], ("unknown", "other"))
            self.assertNotEqual(d["source"], "publisher")
            self.assertNotIn("SECRET", json.dumps(d))

    def test_strict_validation(self):
        d = make_details({}, {"state": "error"}, oa=False, cache=None)
        self.assertEqual(validate_details(json.loads(json.dumps(d))), d)
        for bad in [
            None,
            [],
            {},
            {"extra": 1},
            {"domain": "user@www.nature.com"},
            {"v": True},
            {"oa_enabled": 1},
            {"cache": 1},
            {"oa_queried": True},
            {"links": -1},
            {"expected_pages": True},
            {"issues": [{}]},
            {"issues": ["challenge", "challenge"]},
            {"issues": "error"},
            {"issues": ["error"] * 100},
            {"issues": ["https://example"]},
            {"source": "other"},
            {"pending": False},
            {"pending": 100001},
            {"pending": 3.0},
            {"targeted": 1},
        ]:
            value = {**d, **bad} if isinstance(bad, dict) and bad else bad
            with self.subTest(value=bad), self.assertRaises(ValueError):
                validate_details(value)
            with self.assertRaises(ValueError):
                format_details(value)
