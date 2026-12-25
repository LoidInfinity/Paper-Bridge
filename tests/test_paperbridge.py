"""Offline tests. The live-file tests run only if the corresponding samples exist."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from acquisition import collector as pb
from acquisition import sources as src

LIVE = pb.HOME / "checks" / "verified"
SPRINGER = "10.1007/s10994-006-6226-1"
NATURE = "10.1038/s41467-018-07625-9"


def saved(doi):
    return LIVE / pb.slug(doi) / "main.pdf"


class Discovery(unittest.TestCase):
    def test_doi_routes(self):
        for s in [
            SPRINGER.upper(),
            "doi: " + SPRINGER,
            "https://doi.org/" + SPRINGER,
            "https://link.springer.com/article/" + SPRINGER,
            "https://link.springer.com/content/pdf/" + SPRINGER + ".pdf",
        ]:
            self.assertEqual(src.parse_input(s)[0], SPRINGER)
        self.assertEqual(
            src.parse_input("https://www.nature.com/articles/s41467-018-07625-9")[0], NATURE
        )

    def test_cnki_resolution_links(self):
        doi = "10.27241/d.cnki.gnjgu.2022.001132"
        landing = "https://www.chndoi.org/Resolution/Handler?doi=" + doi
        domestic = "https://link.cnki.net/doi/" + doi
        overseas = "https://link.oversea.cnki.net/doi/" + doi
        both = (
            f'<a href="{overseas}">境外</a><a href="{domestic}">境内</a>'
        ).encode()
        self.assertEqual(src.cnki_resolution_target(both, landing, doi), domestic)
        self.assertEqual(
            src.cnki_resolution_target(f'<a href="{overseas}">境外</a>'.encode(), landing, ""),
            overseas,
        )
        self.assertEqual(src.cnki_resolution_target(both, landing, "10.9999/other"), "")
        self.assertEqual(src.cnki_resolution_target(both, "https://example.org/", doi), "")
        self.assertTrue(src.is_cnki("https://kns.cnki.net/kcms2/article/abstract?v=x"))
        self.assertEqual(src.cnki_doi_url(doi), domestic)

    def test_pdf_tags(self):
        html = b"""<meta name=citation_title content="A useful paper">
          <meta name=citation_doi content="10.1007/abc">
          <meta name=citation_pdf_url content="/main.pdf">
          <meta name=citation_firstpage content="3"><meta name=citation_lastpage content="42">
          <iframe src="/main.pdf"></iframe>
          <iframe src="/reader?file=%2Finframe.pdf"></iframe>
          <object data="obj.pdf"></object><embed src="/em.pdf">
          <a href="/links/pdf">Download PDF</a>
          <a href="a.pdf">Supplementary information</a>
          <a href="b.mov">Supplementary Movie</a>
          <a href="/c.pdf">unrelated paper</a>
          <p>This is a preview of subscription content.</p>"""
        result = src.article_info(html, "https://example.org/landing")
        self.assertTrue(result["preview"])
        self.assertEqual(result["pages"], 40)
        self.assertEqual(
            [s.split(".org/")[-1] for s in result["main"]],
            ["main.pdf", "inframe.pdf", "obj.pdf", "em.pdf", "links/pdf"],
        )
        self.assertEqual(list(result["si"]), ["https://example.org/a.pdf"])
        self.assertIn("https://example.org/b.mov", result["other"])

    def test_challenges_and_access(self):
        for status, body, code in [
            (200, b"<title>Just a moment...</title>", "challenge"),
            (403, b"", "access"),
            (429, b"", "rate"),
        ]:
            with self.assertRaises(src.Problem) as caught:
                src.check_response(status, body, {})
            self.assertEqual(caught.exception.code, code)

    def test_private_addresses(self):
        for url in [
            "http://127.0.0.1/",
            "file:///test",
            "https://user:pass@example.org/",
            "https://[::1]/",
            "http://192.168.100.2/",
        ]:
            with self.assertRaises(src.Problem):
                src.check_url(url)
        self.assertEqual(
            src.clean_url("https://example.org/file?token=secret&code=tmp&id=14#p"),
            "https://example.org/file?id=14",
        )

    def test_ambiguous_title(self):
        web = Mock()
        items = [dict(DOI="10.1234/one", title=["Paper title"])]
        web.json.return_value = {"message": {"items": items}}
        self.assertEqual(src.crossref_title(web, "Paper title"), "10.1234/one")
        items.append(dict(DOI="10.1234/two", title=["Paper title"]))
        with self.assertRaises(src.Problem):
            src.crossref_title(web, "Paper title")

    def test_pmc_ids(self):
        web = Mock()
        for url in [
            "https://www.ncbi.nlm.nih.gov/pmc/articles/123",
            "https://pmc.ncbi.nlm.nih.gov/articles/PMC123/",
        ]:
            web.json.return_value = {
                "doi": "https://doi.org/" + NATURE,
                "locations": [dict(landing_page_url=url, is_oa=True)],
            }
            self.assertEqual(src.open_locations(web, NATURE)[2], "PMC123")

    def test_pmc_rejects_mismatch(self):
        web = Mock()
        web.get.return_value = (
            b"<ListBucketResult><Key>PMC8.2/PMC8.2.json</Key><Key>PMC8.2/PMC8.2.pdf</Key></ListBucketResult>",
            "",
        )
        web.json.return_value = dict(
            doi=SPRINGER, is_pmc_openaccess=True, pdf_url="s3://pmc-oa-opendata/PMC8.2/PMC8.2.pdf"
        )
        with self.assertRaises(src.Problem):
            src.pmc_files(web, "PMC8", NATURE)
        self.assertTrue(src.pmc_files(web, "PMC8", SPRINGER)["pdf"].endswith("PMC8.2.pdf"))

    def test_bad_pdf(self):
        for data in [b"<html>PDF viewer</html>", b"%PDF-1.4 truncated", b"%PDF-invalid%%EOF"]:
            with self.assertRaises(src.Problem):
                pb.inspect_pdf(data, SPRINGER)

    def test_failed_batch_continues(self):
        with tempfile.TemporaryDirectory() as root:
            job = pb.Collector(root, oa=False, log=lambda s: None)
            job.web.get = Mock(side_effect=src.Problem("challenge", "验证"))
            rows = job.run(["10.invalid", SPRINGER, SPRINGER, "# hello", NATURE])
            self.assertEqual([r["state"] for r in rows], ["input", "manual", "manual"])
            self.assertFalse(list(Path(root).rglob("*.pdf")))

    def test_collector_follows_cnki_resolution(self):
        doi = "10.27241/d.cnki.gnjgu.2022.001132"
        landing = "https://www.chndoi.org/Resolution/Handler?doi=" + doi
        article = "https://kns.cnki.net/kcms2/article/abstract?v=test-token"
        chooser = (
            f'<a href="https://link.cnki.net/doi/{doi}">境内</a>'
        ).encode()
        with tempfile.TemporaryDirectory() as root:
            job = pb.Collector(root, si=False, oa=False, browser=True, log=lambda _: None)
            job.web.get = Mock(
                side_effect=[
                    (chooser, landing),
                    (b"<html><body>CNKI</body></html>", article),
                ]
            )
            seen = {}

            def fake_fetch(url, folder, **kwargs):
                seen["url"] = url
                return {
                    "ok": False,
                    "reason": "测试",
                    "screenshot": "",
                    "report": "",
                    "url": url,
                    "title": "",
                    "pdf": b"",
                    "source": "",
                    "info": {},
                }

            with patch.object(pb.browser_fallback, "fetch", side_effect=fake_fetch):
                row = job.run([doi])[0]
            self.assertEqual(seen["url"], article)
            self.assertEqual(row["article"], "https://link.cnki.net/doi/" + doi)
            self.assertEqual(row["state"], "missing")
            self.assertTrue(any(e["code"] == "cnki" for e in row["events"]))
            self.assertTrue(any(e["code"] == "browser_fail" for e in row["events"]))

    def test_redirect_rechecked(self):
        client = src.Web()
        with (
            patch.object(client.session, "get") as fn,
            patch.object(
                src.socket,
                "getaddrinfo",
                side_effect=[[(0, 0, 0, 0, ("8.8.8.8", 443))], [(0, 0, 0, 0, ("127.0.0.1", 443))]],
            ),
        ):
            resp = fn.return_value.__enter__.return_value
            resp.is_redirect = True
            resp.headers = {"location": "https://localhost/hidden"}
            with self.assertRaises(src.Problem):
                client.get("https://example.org")
            fn.assert_called_once()
        client.close()


@unittest.skipUnless(
    saved(SPRINGER).exists() and saved(NATURE).exists(), "requires local sample downloads"
)
class ActualFiles(unittest.TestCase):
    def test_article(self):
        pdf = saved(SPRINGER).read_bytes()
        self.assertEqual(pb.inspect_pdf(pdf, SPRINGER)["pages"], 40)
        with self.assertRaises(src.Problem):
            pb.inspect_pdf(pdf, NATURE)
        with self.assertRaises(src.Problem):
            pb.inspect_pdf(pdf, NATURE, "Extremely randomized trees")
        with self.assertRaises(src.Problem):
            pb.inspect_pdf(pdf, SPRINGER, expected=45)

    def test_attachment_is_not_main(self):
        title = pb.record(saved(NATURE).parent / "metadata.json")["title"]
        attachments = list(saved(NATURE).parent.glob("SI-*.pdf"))
        self.assertEqual(len(attachments), 2)
        for f in attachments:
            with self.assertRaises(src.Problem):
                pb.inspect_pdf(f.read_bytes(), NATURE, title)

    def test_cache_upload_and_damage(self):
        with tempfile.TemporaryDirectory() as root:

            def call(file=None):
                job = pb.Collector(root, si=False, oa=False, log=lambda s: None)
                job.web.get = Mock(side_effect=AssertionError("unexpected network"))
                r = job.run([SPRINGER], manual=file)[0]
                job.web.get.assert_not_called()
                return r

            self.assertEqual(call(saved(NATURE))["state"], "review")
            self.assertEqual(call(saved(SPRINGER))["state"], "done")
            r = call()
            self.assertEqual(r["main"]["pages"], 40)
            target = Path(root) / r["folder"]
            (target / "main.pdf").write_bytes(b"damaged")
            self.assertFalse(pb.cached(target, r["main"]))
            self.assertEqual(call(saved(SPRINGER))["state"], "done")
            self.assertEqual(len(list(target.glob("previous*"))), 1)

    def test_iframe_only(self):
        with tempfile.TemporaryDirectory() as root:
            job = pb.Collector(root, oa=False, log=lambda s: None)
            job.web.get = Mock(
                side_effect=[
                    (b'<iframe src="/full.pdf"></iframe>', "https://example.org/paper"),
                    (saved(SPRINGER).read_bytes(), "https://example.org/full.pdf"),
                ]
            )
            r = job.run([SPRINGER])[0]
            self.assertEqual(r["main"]["method"], "iframe")


if __name__ == "__main__":
    unittest.main()
