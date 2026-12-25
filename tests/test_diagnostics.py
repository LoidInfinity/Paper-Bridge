"""Private diagnostics tests. Each test only touches a fresh temporary directory."""

import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from safety import diagnostics as d
from version import VERSION


class Diagnostics(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.root = self.base / "private"
        self.folder = self.root / ".paperbridge-logs"
        self.log = self.folder / "events.jsonl"

    def test_all_known_risk_and_stage_codes_are_explicit(self):
        from acquisition.collector import STATUS
        from bridge.core import STAGES
        from bridge.details import _ISSUES
        from safety.inbound import _MESSAGES
        from safety.quarantine import REASONS

        for known in (_MESSAGES, STAGES, _ISSUES, STATUS, REASONS):
            self.assertFalse(set(known) - d._CODES.keys())

    def test_fields_are_allowlisted_on_disk_and_in_ui(self):
        self.assertEqual(d.recent(self.root), [])
        self.assertFalse(self.root.exists())
        secret = "PRIVATE https://invalid.test/secret\nforged row"
        self.assertTrue(
            d.emit(
                self.root,
                "campus",
                "paper",
                job="ABCDEF12" + "c" * 24,
                code=secret,
                warning=True,
                files=7,
                pages=0,
                rev=True,
                attempts=-1,
                ms=2.5,
                size=2**100,
                pending=secret,
                title=secret,
                path=secret,
                doi=secret,
                message=secret,
                version=secret,
                ts=secret,
            )
        )
        (row,) = d.recent(self.root)
        self.assertEqual(row["code"], "unknown")
        self.assertEqual(row["job"], "abcdef12")
        self.assertEqual(row["version"], VERSION)
        self.assertEqual((row["files"], row["pages"]), (7, 0))
        for key in ("rev", "attempts", "ms", "size", "pending", "title", "doi", "path", "message"):
            self.assertNotIn(key, row)
        self.assertNotIn("PRIVATE", self.log.read_text("utf-8") + d.format_entry(row))
        self.assertNotIn("c" * 24, self.log.read_text("utf-8"))
        self.assertTrue(d.emit(self.root, "client", "notice", code="OSError", job=secret))
        self.assertEqual(d.recent(self.root, 1)[0]["job"], "")
        self.assertFalse(d.emit(self.root, "client", secret))
        self.assertFalse(d.emit(self.root, secret, "paper"))
        self.assertEqual(len(d.recent(self.root)), 2)

    def test_warnings_newest_first_and_filter_before_limit(self):
        for event, code, flag in (
            ("blocked", "injection", False),
            ("invalid", "invalid_json", True),
            ("stage", "waiting", False),
            ("stage", "done", False),
        ):
            self.assertTrue(d.emit(self.root, "local", event, code=code, warning=flag))
        self.assertEqual([r["code"] for r in d.recent(self.root, 2)], ["done", "waiting"])
        warnings = d.recent(self.root, warnings_only=True)
        self.assertEqual([r["code"] for r in warnings], ["invalid_json", "injection"])
        self.assertEqual(d.recent(self.root, 1, warnings_only=True), warnings[:1])
        self.assertIn("警告", d.format_entry(warnings[-1]))
        self.assertIn("injection", d.format_entry(warnings[-1]))
        self.assertEqual(d.recent(self.root, -1), [])

    def test_truncation_tampered_records_and_recovery(self):
        self.assertTrue(d.emit(self.root, "client", "stage", code="new"))
        (row,) = d.recent(self.root)
        with self.log.open("ab") as stream:
            for changes in (
                {"code": "PRIVATE"},
                {"ts": "2025\nPRIVATE"},
                {"job": "PRIVATE"},
                {"version": "PRIVATE"},
                {"warning": 1},
                {"role": []},
                {"size": "PRIVATE"},
                {"extra": "PRIVATE"},
            ):
                corrupt = {**row, **changes}
                self.assertEqual(d.format_entry(corrupt), "无效日志记录")
                stream.write(json.dumps(corrupt).encode() + b"\n")
            stream.write(b"\xff\n" + b"{" * 1200 + b"\n" + b'{"ts":')
        self.assertTrue(d.emit(self.root, "client", "stage", code="seen"))
        self.assertEqual([r["code"] for r in d.recent(self.root)], ["seen", "new"])

    def test_rotation_keeps_only_a_bounded_sequence(self):
        with patch.object(d, "MAX_BYTES", 510):
            for i in range(25):
                self.assertTrue(d.emit(self.root, "client", "stage", rev=i, code="waiting"))
            files = list(self.folder.glob("*.jsonl"))
            self.assertEqual(len(files), d.KEEP)
            self.assertTrue(all(f.stat().st_size <= d.MAX_BYTES for f in files))
            rows = d.recent(self.root)
            self.assertLess(len(rows), 25)
            self.assertEqual([r["rev"] for r in rows], list(range(24, 24 - len(rows), -1)))

    def test_concurrent_writers(self):
        def log(i):
            return d.emit(self.root, "client", "stage", job=f"{i:032x}", rev=i)

        with ThreadPoolExecutor(max_workers=4) as executor:
            self.assertTrue(all(executor.map(log, range(36))))
        self.assertEqual(sorted(r["rev"] for r in d.recent(self.root)), list(range(36)))

    def test_hardlinked_logs_lock_and_archives_are_not_written(self):
        self.folder.mkdir(parents=True)
        outside = self.base / "outside"
        outside.write_bytes(b"PRIVATE")
        for path in (self.log, self.folder / ".lock", self.folder / "events.1.jsonl"):
            if path.exists():
                path.unlink()
            try:
                path.hardlink_to(outside)
            except OSError:
                self.skipTest("Hard links unavailable on this volume")
            with self.subTest(path=path.name), patch.object(d, "MAX_BYTES", 256):
                if path.name.endswith(".1.jsonl"):
                    self.log.write_bytes(b"x" * 255)
                self.assertFalse(d.emit(self.root, "client", "retry"))
                self.assertEqual(d.recent(self.root), [])
                self.assertEqual(outside.read_bytes(), b"PRIVATE")
                self.assertTrue(os.path.samefile(path, outside))
            path.unlink()

    def test_directory_aliases_fail_closed(self):
        self.root.mkdir()
        target = self.base / "elsewhere"
        target.mkdir()
        try:
            self.folder.symlink_to(target, target_is_directory=True)
        except OSError:
            self.skipTest("Directory symlinks unavailable on this system")
        self.assertFalse(d.emit(self.root, "client", "started"))
        self.assertEqual(d.recent(self.root), [])
        self.assertFalse(list(target.iterdir()))

    def test_io_failure_never_leaks_or_interrupts_work(self):
        self.root.write_bytes(b"PRIVATE")
        self.assertFalse(d.emit(self.root, "client", "stage"))
        self.assertEqual(d.recent(self.root), [])
        with patch.object(d.os, "write", side_effect=PermissionError("PRIVATE")):
            self.assertFalse(d.emit(self.base, "local", "stage"))
        self.assertTrue(d.emit(self.base, "local", "stage"))
        self.assertEqual(len(d.recent(self.base)), 1)
