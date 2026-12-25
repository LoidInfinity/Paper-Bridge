"""Offline regression tests for exports from an existing PaperBridge library."""

import json
import tempfile
import unittest
from pathlib import Path

from acquisition.collector import sha, slug
from acquisition.screening import scan
from acquisition.sources import LIMIT
from bridge.payload import check_result, export_result

DOI = "10.1038/s43018-023-00671-3"
TARGET = "https://www.nature.com/articles/s43018-023-00671-3#MOESM33"


class PayloadTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.directory = self.root / slug(DOI)
        self.directory.mkdir()
        self.main = self.sample(b"pdf-placeholder", main=True)
        self.data = self.sample(b"u,v\n1,2\n")
        self.row = {
            "doi": DOI,
            "folder": self.directory.name,
            "title": "A test",
            "state": "done",
            "main": self.main,
            "supplements": [self.data],
            "events": ["secret"],
            "input": "secret",
            "reason": "secret",
        }

    def sample(self, data, main=False, focus=33):
        digest = sha(data)
        name = "main.pdf" if main else f"DATA-{digest[:12]}.csv"
        (self.directory / name).write_bytes(data)
        item = {
            "file": name,
            "sha256": digest,
            "bytes": len(data),
            "original": "secret",
            "source": f"https://data.example/path_A_MOESM{focus}_ESM.csv?sig=secret",
        }
        if main:
            item.update(pages=40, method="直接 PDF")
        else:
            item.update(label="Fig. 9g https://example.test/?token=secret")
        return item

    def test_minimal_error(self):
        for state in ("manual", "missing", "network", "error", "review", "input"):
            summary, paths = export_result(
                self.root, DOI, {"state": state, "reason": "secret"}, files=True
            )
            self.assertEqual(summary["state"], state)
            self.assertNotIn("secret", str(summary))
            self.assertEqual(check_result(DOI, summary), {})
            self.assertEqual(paths, {})

    def test_full_and_screen(self):
        meta, paths = export_result(self.root, DOI, self.row, files=True)
        self.assertEqual(set(check_result(DOI, meta)), {"main.pdf", self.data["file"]})
        self.assertNotIn("secret", str(meta))
        self.assertEqual(set(paths), set(check_result(DOI, meta)))
        (self.directory / "metadata.json").write_text(json.dumps(meta), encoding="utf8")
        scanned = scan([paths[self.data["file"]]])["files"][0]
        self.assertEqual(scanned["doi"], DOI)
        self.assertTrue(scanned["label"].startswith("Fig. 9g"))

    def test_metadata_only(self):
        meta, paths = export_result(self.root, DOI, self.row, files=False)
        self.assertEqual(check_result(DOI, meta), {})
        self.assertEqual(paths, {})
        self.assertEqual(meta["supplements"][0]["bytes"], self.data["bytes"])
        with self.assertRaises(ValueError):
            check_result(DOI, {**meta, "files": 1})
        with self.assertRaises(ValueError):
            check_result(DOI, {**meta, "folder": ".."})

    def test_target_on_populated_cache(self):
        self.row["supplements"].extend(
            [
                self.sample(b"v,p\n1,2", focus=3),
                self.sample(b"v,p\n1,3", focus=330),
                {**self.data, "source": "https://example.org/_MOESM33_/file.tsv?x=_MOESM33_"},
                {**self.data, "source": "https://example.org/file.tsv#_MOESM33_"},
            ]
        )
        meta, paths = export_result(self.root, TARGET, self.row, files=True)
        self.assertNotIn("main", meta)
        self.assertEqual(list(paths), [self.data["file"]])
        self.assertEqual(meta["state"], "attachment")
        self.assertEqual(meta["supplements"][0]["source"], TARGET)
        with self.assertRaises(ValueError):
            check_result(TARGET.replace("33", "34"), meta)
        with self.assertRaises(ValueError):
            check_result(DOI, meta)
        absent, paths = export_result(self.root, TARGET.replace("33", "34"), self.row, files=True)
        self.assertEqual(absent["state"], "missing")
        self.assertEqual(paths, {})

    def test_manual_opt_in(self):
        self.main.update(source="", method="手动导入")
        self.data.update(source="", label="本地导入 · secret.csv")
        meta, paths = export_result(self.root, DOI, self.row, files=True)
        self.assertFalse(paths or meta["supplements"])
        self.assertNotIn("main", meta)
        meta, paths = export_result(self.root, DOI, self.row, files=True, allow_manual=True)
        self.assertEqual(len(paths), 2)
        self.assertNotIn("secret", str(meta))
        self.assertEqual(meta["main"]["method"], "手动导入")
        self.assertFalse(export_result(self.root, TARGET, self.row, files=True, allow_manual=True)[1])

    def test_check_rejects_malicious_input(self):
        meta, _ = export_result(self.root, DOI, self.row, files=True)
        data = meta["supplements"][0]
        for attack in (
            "../outside",
            r"..\escape",
            "x.exe",
            data["file"] + ":x",
            "A.csv",
            "DATA-000000000000.csv",
            data["file"].replace(".csv", ".exe"),
        ):
            with self.subTest(attack=attack), self.assertRaises(ValueError):
                check_result(DOI, {**meta, "supplements": [{**data, "file": attack}]})
        for bad in (
            {"state": []},
            {"supplements": None},
            {"title": "x\ny"},
            {"doi": DOI + "1"},
            {"supplements": [data] * 2},
            {"supplements": [data] * 25},
            {"main": None},
        ):
            with self.assertRaises(ValueError):
                check_result(DOI, {**meta, **bad})
        for bad in (
            {"bytes": 0},
            {"bytes": True},
            {"bytes": LIMIT + 1},
            {"bytes": 4.0},
            {"sha256": None},
            {"sha256": "!" * 64},
            {"file": "../main.pdf"},
            {"source": "file:///x"},
        ):
            with self.assertRaises(ValueError):
                check_result(DOI, {**meta, "main": {**meta["main"], **bad}})
        entries = []
        for index in range(4):
            digest = sha(bytes([index]))
            entries.append({**data, "file": f"SI-{digest[:12]}.zip", "sha256": digest, "bytes": LIMIT})
        with self.assertRaises(ValueError):
            check_result(DOI, {**meta, "supplements": entries})

    def test_export_rejects_mismatch_and_corruption(self):
        for bad in (
            {"doi": DOI + "x"},
            {"folder": ".."},
            {"main": {**self.main, "file": "../paper.pdf"}},
        ):
            with self.assertRaises(ValueError):
                export_result(self.root, DOI, {**self.row, **bad}, files=True)
        (self.directory / "main.pdf").write_bytes(b"x" * self.main["bytes"])
        for files in (True, False):
            with self.assertRaises(ValueError):
                export_result(self.root, DOI, self.row, files=files)

    def test_hard_link_is_rejected(self):
        try:
            (self.root / "second.pdf").hardlink_to(self.directory / "main.pdf")
        except OSError:
            self.skipTest("Hard links not available")
        with self.assertRaises(ValueError):
            export_result(self.root, DOI, self.row, files=True)
