"""Generated PDFs only. No article content, network or installed fonts are required."""

import unittest

from acquisition.collector import Problem, inspect_pdf
from acquisition.sources import article_info


def document(lines, end, embedded=""):
    """Write two small valid pages, preserving the supplied text-object order."""
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R 4 0 R] /Count 2 >>",
    ]
    for stream in (6, 7):
        objects.append(
            (
                f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 610 800] "
                f"/Resources << /Font << /F1 5 0 R >> >> /Contents {stream} 0 R >>"
            ).encode()
        )
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    for rows in (lines, end):
        content = "".join(f"BT /F1 10 Tf {x} {y} Td ({s}) Tj ET\n" for x, y, s in rows).encode()
        objects.append(f"<< /Length {len(content)} >>\nstream\n".encode() + content + b"endstream")
    objects.append(f"<< /Title ({embedded}) >>".encode())
    data = bytearray(b"%PDF-1.4\n")
    table = ["0000000000 65535 f \n"]
    for i, obj in enumerate(objects, 1):
        table.append(f"{len(data):010} 00000 n \n")
        data.extend(f"{i} 0 obj\n".encode() + obj + b"\nendobj\n")
    offset = len(data)
    data.extend(("xref\n0 9\n" + "".join(table)).encode())
    data.extend(
        f"trailer\n<< /Size 9 /Root 1 0 R /Info 8 0 R >>\nstartxref\n{offset}\n%%EOF\n".encode()
    )
    return bytes(data)


BODY = "A second page with sufficient text to perform an integrity check."
DOI = "10.1038/example-article"
TITLE = "An online headline about sample text"
LEAD = "An example about the different titles found on paper and online. "
URL = "https://www.nature.com/articles/example-article"


def paper_info(url=URL):
    html = f"""
    <meta name="citation_doi" content="{DOI}">
    <meta name="citation_title" content="{TITLE}">
    <meta name="citation_firstpage" content="24">
    <meta name="citation_lastpage" content="25">
    <meta name="citation_volume" content="300">
    <meta name="citation_journal_title" content="Nature">
    <meta name="citation_author" content="Sample, Robin">
    <meta name="citation_author" content="Taylor, Lee">
    <meta name="dc.description" content="{LEAD * 2} Additional text.">
    """
    return article_info(html.encode(), url)["identity"]


def printed(heading="Paper edition headline", byline="Robin Sample & Lee Taylor", last=25):
    return document(
        [
            (20, 705, heading),
            (20, 650, byline),
            (20, 630, LEAD),
            (20, 615, LEAD),
            (20, 20, "24 | Nature | Vol 300 | 1 July 2025"),
        ],
        [(20, 710, BODY), (20, 20, f"Nature | Vol 300 | 1 July 2025 | {last}")],
    )


class Identity(unittest.TestCase):
    def test_print_headline_requires_independent_evidence(self):
        data = printed()
        evidence = paper_info()
        self.assertNotIn(LEAD, str(evidence))
        result = inspect_pdf(data, DOI, TITLE, 2, identity=evidence)
        self.assertEqual(result["verified"], "作者 + 导语 + 卷页")
        for changed in (
            None,
            {},
            {**evidence, "doi": DOI + "x"},
            {**evidence, "volume": "301"},
            {**evidence, "lead_sha256": "a" * 64},
            {**evidence, "first": "24"},
            {**evidence, "title": "wrong"},
        ):
            with self.subTest(identity=changed), self.assertRaisesRegex(Problem, "首页未匹配"):
                inspect_pdf(data, DOI, TITLE, 2, identity=changed)

    def test_unrelated_origin_or_article(self):
        for other in (
            URL + "-other",
            URL.replace(".com/", ".com.example/"),
            URL.replace("https:", "http:"),
        ):
            self.assertIsNone(paper_info(other))

    def test_wrong_author_folio_preview_or_doi(self):
        for data, reason in [
            (printed(byline="Robin Sample"), "首页未匹配"),
            (printed(last=26), "首页未匹配"),
            (printed("Supplementary information"), "疑似附件"),
            (printed("Article preview"), "疑似附件"),
            (printed("DOI: https://doi.org/10.1234/different"), "其他 DOI"),
        ]:
            with self.subTest(reason=reason), self.assertRaisesRegex(Problem, reason):
                inspect_pdf(data, DOI, TITLE, 2, identity=paper_info())

    def test_reading_order_needs_both_title_sources(self):
        title = "Reading a document with multiple text objects"
        lines = [
            (30, 720, "Reading a document"),
            (30, 700, "multiple text objects"),
            (170, 720, "with"),
        ]
        end = [(30, 700, BODY)]
        data = document(lines, end, title)
        info = inspect_pdf(data, DOI, title, 2)
        self.assertIn("版面题名", info["verified"])
        with self.assertRaisesRegex(Problem, "少于期刊"):
            inspect_pdf(data, DOI, title, 3)
        for bad in [document(lines, end), document([(30, 700, "Different title")], end, title)]:
            with self.assertRaisesRegex(Problem, "首页未匹配"):
                inspect_pdf(bad, DOI, title, 2)
        with self.assertRaisesRegex(Problem, "末页"):
            inspect_pdf(document(lines, [(30, 700, "5")], title), DOI, title, 2)

    def test_title_on_second_page_after_ocr_cover(self):
        title = "Scanning a cover with an OCR error"
        lines = [
            (30, 720, "Scanning a cover with an OCR eror"),
            (30, 700, "Master thesis cover"),
        ]
        end = [(30, 700, title), (30, 680, BODY)]
        info = inspect_pdf(document(lines, end), "", title, 0)
        self.assertIn("题名", info["verified"])
