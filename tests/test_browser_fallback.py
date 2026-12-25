"""Offline tests for the real-browser fallback, without launching a browser."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from acquisition import attachments
from acquisition import browser_fallback as bf
from acquisition import collector as pb
from acquisition import sources as src

DOI = "10.1007/s10994-006-6226-1"


class BrowserStates(unittest.TestCase):
    def test_localized_challenges(self):
        self.assertTrue(bf.is_challenge("Just a moment...", "", False))
        self.assertTrue(bf.is_challenge("请稍候…", "pubs.acs.org 正在进行安全验证", False))
        self.assertTrue(bf.is_challenge("Please wait", "", False, True))
        self.assertFalse(bf.is_challenge("A real paper", "Just a moment...", True))
        self.assertFalse(
            bf.is_challenge("Energy filtering in Ni3Ge | Science Advances", "", True, True)
        )
        self.assertFalse(bf.is_challenge("A real paper", "This is an abstract", False))

    def test_interactive_frame(self):
        self.assertTrue(
            bf._interactive({"frames": ["https://challenges.cloudflare.com/cdn-cgi/challenge-platform"]})
        )
        self.assertFalse(bf._interactive({"frames": ["about:blank"]}))

    def test_cnki_helpers(self):
        self.assertFalse(
            bf._login_page({"password": False, "text": "华南理工大学 个人登录"})
        )
        self.assertTrue(bf._login_page({"password": True, "text": ""}))
        self.assertEqual(bf._cnki_title("基于ADMM的分布式分类方法研究 - 中国知网"), "基于ADMM的分布式分类方法研究")
        self.assertEqual(bf._cnki_title("A paper"), "A paper")

    def test_cnki_pdf_click_downloads(self):
        class FakeCDP:
            def __init__(self):
                self.download_dir = None

            def evaluate(self, expression, timeout=30):
                return {"x": 100, "y": 50, "href": "https://bar.cnki.net/bar/download/order?id=x"}

            def call(self, method, params=None, timeout=60):
                if method == "Browser.setDownloadBehavior":
                    self.download_dir = Path(params["downloadPath"])
                if (
                    method == "Input.dispatchMouseEvent"
                    and params.get("type") == "mouseReleased"
                ):
                    (self.download_dir / "paper.pdf").write_bytes(b"%PDF-1.4\n")
                return {}

        with patch.object(bf, "_pause"):
            data, reason = bf._cnki_pdf(FakeCDP(), lambda: False)
        self.assertEqual(reason, "")
        self.assertTrue(data.startswith(b"%PDF-"))

    def test_cnki_pdf_missing_button_is_reported(self):
        class FakeCDP:
            def evaluate(self, expression, timeout=30):
                return None

            def call(self, method, params=None, timeout=60):
                return {}

        with patch.object(bf, "_pause"):
            data, reason = bf._cnki_pdf(FakeCDP(), lambda: False)
        self.assertEqual(data, b"")
        self.assertIn("PDF", reason)

    def test_operation_pause_is_random_and_over_one_second(self):
        self.assertGreater(bf.PAUSE_MIN, 1.0)
        self.assertLessEqual(bf.PAUSE_MAX, 2.0)
        with (
            patch.object(bf.random, "uniform", return_value=1.5) as uniform,
            patch.object(bf.time, "monotonic", side_effect=[0.0, 0.5, 1.6]),
            patch.object(bf.time, "sleep") as sleep,
        ):
            bf._pause(lambda: False)
        uniform.assert_called_once_with(bf.PAUSE_MIN, bf.PAUSE_MAX)
        sleep.assert_called_once()

    def test_feed_links_are_not_attachments(self):
        info = src.article_info(
            b'<meta name="citation_title" content="A paper">'
            b'<a href="/rss/site.xml">RSS</a>'
            b'<a href="/suppl/source-data.csv">Dataset</a>',
            "https://example.org/article",
        )
        self.assertNotIn("https://example.org/rss/site.xml", info["other"])
        self.assertIn("https://example.org/suppl/source-data.csv", info["other"])

    def test_failure_archive_is_private_and_safe(self):
        with tempfile.TemporaryDirectory() as root:
            shot, report = bf._archive(
                root,
                "需要人工点击",
                "https://example.org/paper?token=secret#part",
                "A title\nsecond line",
                b"PNG",
            )
            self.assertTrue(shot.startswith("browser/failure-"))
            self.assertTrue((Path(root) / shot).is_file())
            payload = json.loads((Path(root) / report).read_text("utf-8"))
            self.assertEqual(payload["url"], "https://example.org/paper")
            self.assertNotIn("secret", (Path(root) / report).read_text("utf-8"))
            self.assertEqual(payload["screenshot"], shot)

    def test_missing_browser_is_reported(self):
        with tempfile.TemporaryDirectory() as root, patch.object(bf, "browser_path", return_value=""):
            result = bf.fetch("https://example.org/paper", root, log=lambda _: None)
        self.assertFalse(result["ok"])
        self.assertIn("Edge", result["reason"])
        self.assertEqual(result["screenshot"], "")

    def test_collector_records_failure_and_screenshot(self):
        with tempfile.TemporaryDirectory() as root:
            job = pb.Collector(root, si=False, oa=False, browser=True, log=lambda _: None)
            job.web.get = Mock(side_effect=src.Problem("challenge", "验证"))

            def fake(url, folder, **kwargs):
                base = Path(folder) / "browser"
                base.mkdir(parents=True, exist_ok=True)
                (base / "failure-test.png").write_bytes(b"PNG")
                return {
                    "ok": False,
                    "reason": "需要人工点击",
                    "screenshot": "browser/failure-test.png",
                    "report": "",
                    "url": url,
                    "title": "",
                    "pdf": b"",
                    "source": "",
                    "info": {},
                }

            with patch.object(pb.browser_fallback, "fetch", side_effect=fake) as fetch:
                row = job.run([DOI])[0]
            fetch.assert_called_once()
            self.assertEqual(row["state"], "manual")
            self.assertEqual(row["browser_failure"]["reason"], "需要人工点击")
            self.assertIn("浏览器自动化失败", row["reason"])
            self.assertTrue((Path(root) / row["folder"] / "browser" / "failure-test.png").is_file())
            self.assertTrue(any(e["code"] == "browser_fail" for e in row["events"]))

    def test_extensionless_supplement_urls(self):
        self.assertEqual(
            attachments.url_suffix(
                "https://pubs.acs.org/acsodf/article-supplement/343174/pdf/ao3c01236_si_001/"
            ),
            "pdf",
        )
        self.assertEqual(
            attachments.url_suffix(
                "https://pubs.acs.org/acsodf/article-supplement/343174/mov/ao3c01236_si_002/"
            ),
            "mov",
        )
        self.assertEqual(attachments.url_suffix("https://example.org/data/source.csv"), "csv")

    def test_mdpi_supplement_is_discovered(self):
        info = src.article_info(
            b'<a href="#Supplementary_Materials_a6">Supplementary Materials</a>',
            "https://www.mdpi.com/2313-0105/5/2/48",
        )
        self.assertIn("https://www.mdpi.com/2313-0105/5/2/48/s1", info["si"])

    def test_iop_data_landing_is_expanded(self):
        class FakeWeb:
            def get(self, url, limit=None):
                return (
                    b'<meta name="citation_title" content="A paper">'
                    b'<a href="https://example.org/supp.pdf">Supplementary data.</a>',
                    url,
                )

        landing = "https://iopscience.iop.org/article/10.1149/1945-7111/ab9bfd/data"
        links = attachments.discover(
            FakeWeb(),
            "https://iopscience.iop.org/article/10.1149/1945-7111/ab9bfd",
            {landing: "Supplementary data"},
        )
        self.assertNotIn(landing, links)
        self.assertIn("https://example.org/supp.pdf", links)

    def test_frontiers_supplement_api_is_discovered(self):
        class FakeWeb:
            def get(self, url, limit=None):
                return (
                    json.dumps(
                        [
                            {
                                "name": "Data Sheet 1.PDF",
                                "downloadUrl": "https://example.org/Data_Sheet_1.PDF",
                            }
                        ]
                    ).encode(),
                    url,
                )

        links = attachments.discover(
            FakeWeb(),
            "https://www.frontiersin.org/journals/energy-research/articles/10.3389/fenrg.2021.806929/full",
            {},
        )
        self.assertEqual(links, {"https://example.org/Data_Sheet_1.PDF": "Data Sheet 1.PDF"})

    def test_sciencedirect_current_pdf_is_not_shadowed_by_references(self):
        info = src.article_info(
            b'<meta name="citation_title" content="A paper">'
            b'<a href="/science/article/pii/S254243512030088X/pdfft?md5=current&pid=current-main.pdf" '
            b'aria-label="View PDF. Opens in a new window.">View PDF</a>'
            b'<a href="/science/article/pii/S254243512030088X/pdfft?md5=current2&pid=current-main.pdf">View PDF</a>'
            b'<div class="ReferenceLinks">'
            b'<a href="/science/article/pii/S2542435118301399/pdfft?md5=ref&pid=ref-main.pdf">View PDF</a>'
            b"</div>"
            b'<a href="/science/article/pii/S2542435118301399/pdfft?md5=ref2&pid=ref-main.pdf">View PDF</a>',
            "https://www.sciencedirect.com/science/article/pii/S254243512030088X",
        )
        main = list(info["main"])
        self.assertIn(
            "https://www.sciencedirect.com/science/article/pii/S254243512030088X/pdfft?md5=current&pid=current-main.pdf",
            main,
        )
        self.assertNotIn(
            "https://www.sciencedirect.com/science/article/pii/S2542435118301399/pdfft?md5=ref&pid=ref-main.pdf",
            main,
        )
        self.assertIn(
            "https://www.sciencedirect.com/science/article/pii/S254243512030088X/pdfft?md5=current2&pid=current-main.pdf",
            main,
        )
        self.assertNotIn(
            "https://www.sciencedirect.com/science/article/pii/S2542435118301399/pdfft?md5=ref2&pid=ref-main.pdf",
            main,
        )

    def test_elsevier_mmc_supplement_is_recognized(self):
        info = src.article_info(
            b'<meta name="citation_title" content="A paper">'
            b'<a href="https://ars.els-cdn.com/content/image/1-s2.0-S0360544221019009-mmc1.pdf" '
            b'title="Download Acrobat PDF file (429KB)">'
            b"Download: Download Acrobat PDF file (429KB)</a>",
            "https://www.sciencedirect.com/science/article/pii/S0360544221019009",
        )
        self.assertIn(
            "https://ars.els-cdn.com/content/image/1-s2.0-S0360544221019009-mmc1.pdf",
            info["si"],
        )

    def test_science_direct_pdf_challenge_detection(self):
        self.assertTrue(
            bf._science_direct_pdf_tab(
                "https://www.sciencedirect.com/science/article/pii/S0360544221019009/pdfft?md5=x"
            )
        )
        self.assertFalse(
            bf._science_direct_pdf_tab(
                "https://www.sciencedirect.com/science/article/pii/S0360544221019009"
            )
        )
        self.assertTrue(
            bf._pdf_asset_url(
                "https://pdf.sciencedirectassets.com/271090/1-s2.0-S0360544221019009/main.pdf?x=1"
            )
        )

    def test_verification_browser_uses_persistent_profile(self):
        with tempfile.TemporaryDirectory() as root:
            with (
                patch.object(bf, "browser_path", return_value="msedge.exe"),
                patch.object(bf, "_profile_dir", return_value=Path(root)),
                patch.object(bf.subprocess, "Popen") as popen,
            ):
                self.assertTrue(
                    bf.open_verification_browser("https://example.org/start")
                )
        arguments = popen.call_args.args[0]
        self.assertIn("--user-data-dir=" + root, arguments)
        self.assertEqual(arguments[-1], "https://example.org/start")

    def test_extensionless_data_is_collected(self):
        class FakeWeb:
            headers = {
                "Content-Type": "text/csv",
                "Content-Disposition": "attachment; filename=table-s1.csv",
            }

            def get(self, url, limit):
                return b"a,b\n1,2\n", url

        with tempfile.TemporaryDirectory() as root:
            folder = Path(root) / "paper"
            row = {
                "input": "10.example/test",
                "supplements": [],
                "main": {},
                "article": "https://example.org/article",
            }
            links = {
                "https://example.org/article-supplement/1/csv/source-data/": "Table S1",
            }
            attachments.collect(
                FakeWeb(),
                folder,
                row,
                links,
                lambda *args: None,
                pb.save,
                pb.inspect_pdf,
                False,
            )
            task = row["attachment_tasks"][0]
            self.assertEqual(task["status"], "已保存")
            self.assertEqual(row["supplements"][0]["category"], "数据文件")
            self.assertTrue((folder / task["file"]).is_file())

    def test_collector_collects_page_attachments_in_browser(self):
        import pypdfium2 as pdfium

        with tempfile.TemporaryDirectory() as root:
            source = Path(root) / "blank.pdf"
            document = pdfium.PdfDocument.new()
            document.new_page(595, 842)
            document.save(str(source))
            document.close()
            pdf = source.read_bytes()
            job = pb.Collector(root, si=True, oa=False, browser=True, log=lambda _: None)
            job.web.get = Mock(side_effect=src.Problem("challenge", "验证"))
            info = {
                "title": "A test paper",
                "doi": DOI,
                "pages": 1,
                "identity": None,
                "main": {},
                "si": {
                    "https://example.org/article-supplement/1/csv/source-data/": "Table S1"
                },
                "other": {},
                "refs": {},
                "availability": "",
                "preview": False,
            }

            class FakeWeb:
                headers = {
                    "Content-Type": "text/csv",
                    "Content-Disposition": "attachment; filename=table-s1.csv",
                }

                def get(self, url, limit):
                    return b"a,b\n1,2\n", url

            def fake_fetch(url, folder, **kwargs):
                during = kwargs.get("during")
                if during is not None:
                    during(info, FakeWeb(), pdf, "https://example.org/main.pdf")
                return {
                    "ok": True,
                    "reason": "",
                    "screenshot": "",
                    "report": "",
                    "url": "https://example.org/article",
                    "title": "A test paper",
                    "pdf": pdf,
                    "source": "https://example.org/main.pdf",
                    "info": info,
                }

            with patch.object(pb.browser_fallback, "fetch", side_effect=fake_fetch):
                row = job.run([DOI])[0]
            self.assertEqual(row["attachment_tasks"][0]["status"], "已保存")
            self.assertEqual(row["supplements"][0]["category"], "数据文件")
            self.assertTrue((Path(root) / row["folder"] / row["supplements"][0]["file"]).is_file())


if __name__ == "__main__":
    unittest.main()
