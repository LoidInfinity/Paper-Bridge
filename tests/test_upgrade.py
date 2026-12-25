import io
import tempfile
import unittest
import zipfile
from email.utils import formatdate
from pathlib import Path
from unittest.mock import patch

from acquisition import attachments as at
from acquisition import collector as pb
from acquisition import pacing, sources


def zdata(names):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for n in names:
            z.writestr(n, "test")
    return out.getvalue()


class Upgrade(unittest.TestCase):
    def test_cf_header(self):
        with self.assertRaises(sources.Problem) as e:
            sources.check_response(200, b"anything", {"CF-Mitigated": "challenge"})
        self.assertEqual(e.exception.code, "challenge")
        sources.check_response(200, b"<body>normal page challenge-platform/h/ </body>", {})

    def test_stop_challenge_across_sessions(self):
        with (
            tempfile.TemporaryDirectory() as root,
            patch.object(sources, "check_url", side_effect=lambda u: u),
        ):
            client = pb.Web(root=root)
            with patch.object(client.session, "get") as call:
                resp = call.return_value.__enter__.return_value
                resp.headers = {"cf-mitigated": "challenge"}
                resp.is_redirect = False
                resp.iter_content.return_value = [b"<!DOCTYPE html>"]
                resp.status_code = 403
                for u in [
                    "https://advanced.onlinelibrary.wiley.com/a",
                    "https://onlinelibrary.wiley.com/b",
                ]:
                    with self.assertRaises(sources.Problem) as e:
                        client.get(u)
                    self.assertEqual(e.exception.code, "challenge")
                call.assert_called_once()
            client.close()
            client = pb.Web(root=root)
            with patch.object(client.session, "get") as call:
                with self.assertRaises(sources.Problem) as e:
                    client.get("https://onlinelibrary.wiley.com/b")
                self.assertEqual(e.exception.code, "challenge")
                call.assert_not_called()
            client.close()

    def test_retry_after(self):
        self.assertEqual(pacing.delay("rate", "2200", 100), 2200)
        self.assertEqual(pacing.delay("busy", formatdate(2000, usegmt=True), 1000), 1000)
        self.assertEqual(pacing.delay("rate", "invalid", 100), 900)

    def test_gap(self):
        t = [50.0]
        g = pacing.Gate()

        def tick(sec):
            t[0] += sec

        with (
            patch("acquisition.pacing.time.time", side_effect=lambda: t[0]),
            patch("acquisition.pacing.time.sleep", side_effect=tick),
        ):
            g.enter("a", lambda: False)
            g.enter("b", lambda: False)
            self.assertEqual(t[0], 50.0)
            g.enter("a", lambda: False)
            self.assertGreaterEqual(t[0], 54.0)
            with self.assertRaises(InterruptedError):
                g.enter("a", lambda: True)

    def test_source_data_links(self):
        p = sources.article_info(
            b"""<section><h2>Data availability</h2><p>Source data are provided
        <a href="/article/example#Data">Source data</a> <a href="/data.xlsx">Source Data 1</a>
        <a href="https://doi.org/10.5281/zenodo.123">Data</a></p></section>
        <a href="/gp/authors/research-data">Research data</a>
        <a href="/folder/dataset.zip">Supporting file</a>""",
            "https://example.org/article/example",
        )
        self.assertEqual(len(p["other"]), 2)
        self.assertIn("Source data are", p["availability"])
        self.assertIn("https://doi.org/10.5281/zenodo.123", p["refs"])

    def test_format(self):
        x = at.inspect_file(
            zdata(["xl/workbook.xml", "xl/worksheets/sheet1.xml"]), "example.xlsx", {}, pb.inspect_pdf
        )
        self.assertEqual(x["sheets"], 1)
        z = at.inspect_file(zdata(["../../bad.exe", "Data/table.csv"]), "source.zip", {}, pb.inspect_pdf)
        self.assertEqual(z["data_files"], ["Data/table.csv"])
        for b in [b"<html>access denied</html>", b"MZ\x00", b"PKabc", b"not an Excel document"]:
            with self.assertRaises(sources.Problem):
                at.inspect_file(b, "data.xlsx", {}, pb.inspect_pdf)
        self.assertEqual(
            at.filename(
                "https://example.org/article/file",
                {"Content-Disposition": 'attachment; filename="source.xls"'},
            ),
            "source.xls",
        )

    def test_separate_downloads(self):
        with tempfile.TemporaryDirectory() as root:
            job = pb.Collector(root, oa=False, log=lambda x: None)

            def get(url, *args):
                if url.endswith("data.csv"):
                    return b"row,val\n0,5\n", url
                if url.endswith("error.xlsx"):
                    return b"<html>no</html>", url
                return (
                    b'<a href="/data.csv">Source data</a><a href="/error.xlsx">Table</a>',
                    "https://example.org/article/abc",
                )

            job.web.get = get
            result = job.run(["https://example.org/article/abc"])[0]
            self.assertEqual(result["state"], "missing")
            self.assertEqual(len(result["supplements"]), 1)
            self.assertIn("待补 1", result["attachment_summary"])
            self.assertTrue((Path(root) / result["folder"] / "attachments.txt").is_file())
            p = Path(root) / "source.csv"
            p.write_bytes(b"x,y\n1,2\n")
            result, errors = job.add_local(result["folder"], [p, p])
            self.assertFalse(errors)
            self.assertEqual(len(result["supplements"]), 2)

    def test_browser_local_wait(self):
        import time
        from unittest.mock import Mock

        from ui.desktop import Desk

        app = Mock()
        app.item_id = Desk.item_id
        with tempfile.TemporaryDirectory() as d:
            inbox = Path(d)
            app.waiting = (inbox, {"input": "10.1234/abc"}, "k", set(), {}, time.monotonic() + 120)
            with patch("webbrowser.open") as launch:
                Desk.watch_inbox(app)
                f = inbox / "test.pdf"
                f.write_bytes(b"partial")
                Desk.watch_inbox(app)
                f.write_bytes(b"complete")
                Desk.watch_inbox(app)
                app.launch.assert_not_called()
                Desk.watch_inbox(app)
                app.launch.assert_called_once_with((["10.1234/abc"], f, "k"))
                launch.assert_not_called()
