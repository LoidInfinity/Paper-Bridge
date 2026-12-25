"""Exercise public entry points from outside the checkout using only temporary data."""

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from acquisition.collector import HOME, sha, slug
from acquisition.sources import parse_input
from bridge.cli import configure
from bridge.core import Bridge
from bridge.key import decode_code, new_code
from bridge.wire import canonical
from tests.test_rc4_identity import BODY, document
from tools.pack import SOURCES
from updater.install import _allowed
from version import VERSION

ROOT = Path(__file__).resolve().parents[1]


class EntryPoints(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.work = Path(folder.name).resolve()

    def command(self, name, *args):
        result = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", str(ROOT / name), *args],
            cwd=self.work,
            env={**os.environ, "LOCALAPPDATA": str(self.work), "PYTHONIOENCODING": "utf-8"},
            text=True,
            encoding="utf-8",
            capture_output=True,
            timeout=45,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def test_paths_and_offline_example(self):
        self.assertEqual(ROOT, HOME)
        for name in ("link_cli.py", "paperbridge.py"):
            self.assertEqual(self.command(name, "--version"), VERSION)
        output = self.work / "sample library"
        self.command(
            "paperbridge.py", "--screen", str(ROOT / "samples/offline-demo.csv"), "-o", str(output)
        )
        (report,) = (output / "reviews").glob("*/review.json")
        self.assertEqual(len(json.loads(report.read_bytes())["fragments"]), 2)
        self.assertTrue(report.with_suffix(".html").is_file())

    def test_packaged_source_and_guide_links(self):
        self.assertEqual(len(SOURCES), len(set(SOURCES)))
        for name in SOURCES:
            self.assertTrue((ROOT / name).is_file(), name)
            self.assertTrue(_allowed("source/" + name, "PaperBridge"), name)
        for name in ("README.md", "docs/AGENT_GUIDE.md", "docs/DEVELOPMENT.md"):
            path = ROOT / name
            for target in re.findall(r"\]\(([^)]+)\)", path.read_text("utf-8")):
                if target.startswith("https://"):
                    continue
                link, _, anchor = target.partition("#")
                resolved = (path.parent / link).resolve() if link else path
                self.assertTrue(resolved.exists(), target)
                if resolved.is_file():
                    self.assertIn(resolved.relative_to(ROOT).as_posix(), SOURCES)
                if anchor:
                    self.assertIn(f'id="{anchor}"', resolved.read_text("utf-8"))
        readme = (ROOT / "README.md").read_text("utf-8")
        guide = (ROOT / "docs/AGENT_GUIDE.md").read_text("utf-8")
        (sample,) = re.findall(r"```text\n(.*?)\n```", guide, re.DOTALL)
        examples = sample.splitlines()
        self.assertGreaterEqual(len(set(examples)), 2)
        for example in examples:
            self.assertEqual(parse_input(example)[0], example)
            self.assertEqual(canonical(example), example)
        releases = "https://github.com/LoidInfinity/Paper-Bridge/releases"
        archive = f"PaperBridge-{VERSION}-Windows-x64.zip"
        for name in (archive, archive + ".sha256"):
            self.assertIn(f"]({releases}/download/{VERSION}/{name})", readme)
        self.assertIn(f"{releases}/tag/{VERSION}", readme)
        for anchor in ("desktop", "bridge"):
            self.assertIn(f"](docs/AGENT_GUIDE.md#{anchor})", readme)
            self.assertIn(f'id="{anchor}"', guide)

    @unittest.skipUnless(os.name == "nt", "Temporary Windows current-user profile")
    def test_default_client_receipt_vs_actual_pdf(self):
        exchange = self.work / "mail"
        exchange.mkdir()
        code = new_code()
        configure(
            self.work / "PaperBridgeLink",
            {
                "role": "client",
                "code": code,
                "exchange": str(exchange),
                "library": str(self.work / "inbox"),
                "share": False,
                "oa": False,
            },
        )
        campus = Bridge(
            "campus",
            exchange,
            self.work / "worker",
            self.work / "library",
            decode_code(code),
            log=lambda _: None,
        )
        doi = "10.1234/document-test"
        pdf = document([(20, 700, "doi: " + doi)], [(20, 700, BODY)])
        folder = campus.library / slug(doi)
        folder.mkdir()
        (folder / "main.pdf").write_bytes(pdf)
        paper = dict(
            doi=doi,
            folder=folder.name,
            state="done",
            main=dict(
                file="main.pdf",
                pages=2,
                sha256=sha(pdf),
                bytes=len(pdf),
                source="https://example.org/sample.pdf",
                method="citation_pdf_url",
            ),
        )
        for share in (False, True):
            campus.share = share
            (task,) = json.loads(self.command("link_cli.py", "send", doi))
            jid = task["id"]
            with patch("bridge.core.Collector.run", return_value=[paper]):
                campus.tick()
            (snapshot,) = json.loads(self.command("link_cli.py", "status", jid))
            self.assertEqual(snapshot["stage"], "sent")
            (result,) = json.loads(self.command("link_cli.py", "pull", jid, "--wait", "1"))
            self.assertEqual(result["stage"], "done")
            self.assertEqual(result["state"], "done")
            self.assertEqual(result["file_transfer"], share)
            self.assertEqual(result["files"][0]["file"], "main.pdf")
            path = Path(result["folder"]) / "main.pdf"
            self.assertEqual(path.exists(), share)
            if share:
                self.assertEqual(sha(path.read_bytes()), result["files"][0]["sha256"])
            campus.tick()
