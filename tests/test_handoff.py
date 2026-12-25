"""Offline checks for the unified app's handoff actions."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from acquisition.collector import sha, write_json
from acquisition.sources import doi_url
from bridge.core import folder_of
from ui.handoff import bridge_inputs, overlap, received_tables

DOI = "10.1038/s43018-023-00671-3"
ARTICLE = "https://www.nature.com/articles/s43018-023-00671-3"
TARGET = ARTICLE + "#MOESM33"


class Inputs(unittest.TestCase):
    @patch("socket.getaddrinfo", side_effect=AssertionError("unexpected network"))
    def test_public_routes_preserve_order_and_target(self, dns):
        lines = [
            " # ignore",
            " ",
            ARTICLE + "?utm_source=test",
            TARGET.lower(),
            "https://link.springer.com/article/10.1007/ABC",
            "https://link.springer.com/content/pdf/10.1007/abc.pdf",
            "https://journals.plos.org/plosone/article?id=10.1371%2Fjournal.pone.0000001",
            "doi: " + DOI.upper(),
            "https://doi.org/" + DOI,
            ARTICLE + "?utm_source=test#MOESM33",
        ]
        self.assertEqual(
            bridge_inputs(lines), [DOI, TARGET, "10.1007/abc", "10.1371/journal.pone.0000001"]
        )
        dns.assert_not_called()

    def test_cannot_turn_invalid_target_into_full_paper(self):
        for invalid in (
            ARTICLE + "#MOESM0",
            ARTICLE + "#Figure-1",
            ARTICLE + "/supplementary/file.xlsx",
            ARTICLE + "?file=source.xlsx",
            ARTICLE + "#",
            "https://doi.org/" + DOI + "#MOESM33",
            DOI + "%23MOESM33",
            "https://journals.plos.org/plosone/article/file?id=10.1000/a",
            "https://journals.plos.org/plosone/article?id=10.1000/a&id=10.1000/b",
            "Title requiring a network search",
            "https://example.org/paper",
        ):
            with self.subTest(item=invalid), self.assertRaisesRegex(ValueError, "第 3 行"):
                bridge_inputs([DOI, "# note", invalid])

    def test_unique_limit_and_empty_batch(self):
        with self.assertRaises(ValueError):
            bridge_inputs(["", " # empty"])
        full = [f"10.1007/test{n}" for n in range(25)]
        self.assertEqual(bridge_inputs(full * 2), full)
        with self.assertRaisesRegex(ValueError, "第 27 行"):
            bridge_inputs(full + ["", DOI])

    def test_overlap(self):
        root = Path.cwd()
        self.assertTrue(overlap(root, root / "abc" / ".."))
        self.assertTrue(overlap(root / "library", root / "library" / "sub"))
        self.assertTrue(overlap(root / "library" / "sub", root / "library"))
        self.assertFalse(overlap(root / "library", root / "library-copy"))
        if root.drive:
            self.assertTrue(overlap(root / "library", root / "LIBRARY"))


class Receipts(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        jid = "b" * 32
        self.dest = root / f"{folder_of(DOI)}-{jid}.r0002"
        self.dest.mkdir()
        self.metadata = self.dest / "metadata.json"
        data = b"x,y\n1,2\n"
        digest = sha(data)
        self.file = self.dest / f"DATA-{digest[:12]}.csv"
        self.file.write_bytes(data)
        entry = {
            "file": self.file.name,
            "bytes": len(data),
            "sha256": digest,
            "label": "Data",
            "source": doi_url(DOI),
        }
        self.manifest = {
            "doi": DOI,
            "state": "manual",
            "reason": "",
            "title": "Example",
            "files": True,
            "supplements": [entry],
        }
        write_json(self.metadata, self.manifest)
        self.row = {
            "id": jid,
            "rev": 2,
            "item": DOI,
            "stage": "done",
            "dest": self.dest.name,
            "local_root": str(root),
            "result": self.manifest,
        }

    def test_only_manifest_tables_and_legacy_receipt(self):
        (self.dest / "unrelated.xlsx").write_bytes(b"unrelated")
        self.assertEqual(received_tables(self.row), [self.file])
        del self.row["result"]
        self.assertEqual(received_tables(self.row), [self.file])

    def test_only_manifest_tables_for_this_attachment(self):
        entry = {**self.manifest["supplements"][0], "source": TARGET}
        scoped = {**self.manifest, "state": "attachment", "supplements": [entry]}
        write_json(self.metadata, scoped)
        row = {**self.row, "item": TARGET, "result": scoped}
        self.assertEqual(received_tables(row), [self.file])
        with self.assertRaises(ValueError):
            received_tables({**row, "item": TARGET[:-1] + "4"})

    def test_missing_or_altered_file_and_manifest(self):
        write_json(self.metadata, {**self.manifest, "title": "Mismatch"})
        with self.assertRaises(ValueError):
            received_tables(self.row)
        self.metadata.write_bytes(b"not json")
        with self.assertRaises(ValueError):
            received_tables(self.row)
        write_json(self.metadata, self.manifest)
        for change in (b"y,x\n1,2\n", b"more content", None):
            if change is None:
                self.file.unlink()
            else:
                self.file.write_bytes(change)
            with self.assertRaises(ValueError):
                received_tables(self.row)

    def test_rejects_wrong_folder_and_job(self):
        for field, value in (
            ("role", "campus"),
            ("stage", "seen"),
            ("issue", "failed"),
            ("rev", True),
            ("rev", 1),
            ("id", "0" * 32),
            ("dest", "../" + self.dest.name),
            ("item", "ping"),
            ("item", "10.1007/different"),
            ("local_root", ""),
        ):
            with self.subTest(field=field), self.assertRaises(ValueError):
                received_tables({**self.row, field: value})

    def test_metadata_only_and_no_tables(self):
        for change, message in (({"files": False}, "仅回传清单"), ({"supplements": []}, "没有可筛查")):
            result = {**self.manifest, **change}
            write_json(self.metadata, result)
            with self.assertRaisesRegex(ValueError, message):
                received_tables({**self.row, "result": result})

    def test_no_hard_links(self):
        for path in (self.file, self.metadata):
            another = self.dest.parent / path.name
            try:
                another.hardlink_to(path)
            except OSError:
                self.skipTest("Hard links unavailable")
            with self.assertRaises(ValueError):
                received_tables(self.row)
            another.unlink()
