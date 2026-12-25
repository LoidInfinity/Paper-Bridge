"""Campus event mirroring, without user configuration, publisher requests or browser windows."""

import os
import tempfile
import tkinter as tk
import unittest
from pathlib import Path
from unittest.mock import patch

from bridge.core import Bridge
from safety import diagnostics
from ui.desktop import Desk
from ui.handoff import campus_preview, campus_url
from ui.unified import Workspace

DOI = "10.1234/local.mirror"
TARGET = "https://www.nature.com/articles/test-sample#MOESM33"


def job(index=1, item=DOI, **changes):
    return {
        "id": f"{index:032x}",
        "stage": "running",
        "when": 1700000000 + index,
        "rev": 0,
        "item": item,
        **changes,
    }


class SafeProjection(unittest.TestCase):
    def test_reject_noncanonical_quarantined_and_unbound_rows(self):
        self.assertEqual(campus_url(job()), "https://doi.org/" + DOI)
        self.assertEqual(campus_url(job(item=TARGET)), TARGET)
        blocked = dict(doi=DOI, title="", state="quarantine", reason="", files=True, supplements=[])
        for row in [
            job(item="ping"),
            job(item="file:///example.invalid"),
            job(item="https://www.nature.com.example/articles/abc#MOESM1"),
            job(item=TARGET + "?extra=1"),
            job(item=DOI + "\n"),
            job(item=DOI + "\u202e"),
            job(item=DOI + "/../a"),
            job(item="https://doi.org/" + DOI),
            job(item=DOI, role="client"),
            job(id="invalid"),
            job(rev=-1),
            job(issue="waiting for validation"),
            job(stage="quarantined"),
            job(risk="unsafe"),
            job(security_warning=True),
            job(stage="sending", outbox={"alert": "unsafe"}),
            job(stage="done", result=blocked),
            job(stage="sending", outbox={"result": blocked}),
            job(stage="sent"),
            job(result={"doi": DOI + ".other"}),
        ]:
            with self.subTest(row=row):
                self.assertIsNone(campus_preview(row))
                self.assertFalse(campus_url(row))


class CampusMirror(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.win = tk.Tk()
        self.win.withdraw()
        self.addCleanup(self.destroy)
        self.app = Workspace(
            self.win, Desk, home=self.root / "profile", library=self.root / "local", updates=False
        )
        self.local = self.app.local
        self.bridge = self.app.bridge
        self.bridge.role.set("campus")
        self.bridge.switch()
        self.win.update()

    def destroy(self):
        for handle in self.win.tk.call("after", "info"):
            self.win.tk.call("after", "cancel", handle)
        self.win.destroy()

    def drain(self):
        with patch.object(self.bridge.w, "after"):
            self.bridge.poll()

    @patch.object(tk.Misc, "clipboard_clear")
    @patch.object(tk.Misc, "clipboard_append")
    def test_warning_panel_merges_filters_and_preserves_records(self, append, clear):
        self.assertTrue(
            diagnostics.emit(
                self.app.home,
                "campus",
                "blocked",
                code="instruction",
                job="abcdef01" * 4,
                title="PRIVATE-TITLE",
            )
        )
        self.assertTrue(
            diagnostics.emit(
                self.local.root, "local", "paper", code="done", job="12345678", pages=6
            )
        )
        before = {p: p.read_bytes() for p in self.root.rglob("*.jsonl")}
        self.assertEqual(len(before), 2)
        self.bridge.mail.put(("log", "安全警告 · 已拦截可疑内容"))
        self.drain()
        self.assertIn("⚠", self.app.log_button.cget("text"))
        self.app.log_button.invoke()
        panel = self.app.logs
        panel.window.withdraw()
        self.assertNotIn("⚠", self.app.log_button.cget("text"))
        self.assertIn("任务 abcdef01", panel.display)
        self.assertIn("任务 12345678", panel.display)
        self.assertIn("页数 6", panel.display)
        self.assertNotIn("PRIVATE-TITLE", panel.display)
        self.assertNotIn("abcdef01" * 4, panel.display)
        self.assertNotIn(str(self.root), panel.display)
        self.assertTrue(panel.text.tag_ranges("warn"))
        self.assertEqual(panel.text.cget("state"), "disabled")
        text = panel.text.get("1.0", "end-1c")
        panel.text.insert("1.0", "edit")
        self.assertEqual(panel.text.get("1.0", "end-1c"), text)
        panel.warnings.set(True)
        panel.refresh()
        self.assertIn("instruction", panel.display)
        self.assertNotIn("12345678", panel.display)
        panel.filter.set("12345678")
        self.assertEqual(panel.display, "")
        self.assertIn("暂无符合条件", panel.text.get("1.0", "end"))
        panel.copy()
        clear.assert_not_called()
        append.assert_not_called()
        panel.filter.set("  ABCDEF01  ")
        self.assertIn("显示 1 条", panel.summary.get())
        panel.copy()
        clear.assert_called_once_with()
        append.assert_called_once_with(panel.display)
        self.assertEqual(panel.text.cget("state"), "disabled")
        self.assertEqual(before, {p: p.read_bytes() for p in self.root.rglob("*.jsonl")})

    @patch("ui.unified.webbrowser.open", return_value=True)
    def test_real_pair_claim_before_collection_then_restart(self, browser):
        exchange = self.root / "exchange"
        exchange.mkdir()
        key = os.urandom(32)
        client = Bridge("client", exchange, self.root / "client", self.root / "inbox", key)
        library = self.root / "library"
        home = self.root / "campus"
        campus = Bridge(
            "campus",
            exchange,
            home,
            library,
            key,
            changed=lambda row: self.bridge.mail.put(("update", row)),
        )
        (jid,) = client.submit([DOI])

        def collect(items):
            self.assertEqual(items, [DOI])
            self.drain()
            self.assertTrue(self.local.campus_visible)
            self.assertEqual(self.local.campus_table.set(jid, "state"), "正在获取")
            self.assertEqual(self.local.campus_table.set(jid, "item"), DOI)
            self.assertFalse(self.local.results)
            browser.assert_not_called()
            return [{"doi": DOI, "title": "Campus example", "state": "manual"}]

        with patch("bridge.core.Collector.run", side_effect=collect) as run:
            campus.tick()
            self.drain()
            self.assertEqual(self.local.campus_table.set(jid, "title"), "Campus example")
            self.assertEqual(self.local.campus_table.set(jid, "state"), "需浏览器处理")
            self.bridge.populate([])
            self.assertFalse(self.local.campus_visible)
            again = Bridge("campus", exchange, home, library, key)
            self.bridge.populate(again.rows())
            self.bridge.populate(again.rows())
            self.assertEqual(self.local.campus_table.get_children(), (jid,))
            run.assert_called_once()
            browser.assert_not_called()
            self.local.campus_open.invoke()
            self.bridge.article_button.invoke()
            browser.assert_called_once_with("https://doi.org/" + DOI)
        self.assertFalse(self.local.root.exists())
        self.assertTrue(self.bridge.tasks.empty())

    @patch("ui.unified.webbrowser.open", return_value=True)
    def test_live_url_ignores_paths_and_rechecks_selected_record(self, browser):
        row = job(item=TARGET, article="https://example.invalid/private")
        self.bridge.worker = object()
        self.bridge.populate([row])
        self.bridge.article_button.invoke()
        browser.assert_called_once_with(TARGET)
        self.assertFalse(self.local.waiting)
        self.assertIn("#MOESM33", self.local.campus_table.set(row["id"], "item"))
        self.local.opened.clear()
        self.bridge.rows[row["id"]] = dict(row, stage="quarantined")
        self.local.campus_open.invoke()
        self.bridge.article_button.invoke()
        browser.assert_called_once()
        self.bridge.worker = None

    @patch("ui.unified.webbrowser.open", return_value=False)
    def test_failed_browser_launch_is_not_a_success_or_permanent_block(self, browser):
        self.bridge.populate([job()])
        self.bridge.article_button.invoke()
        self.assertIn("未能打开", self.bridge.activity.get())
        self.assertFalse(self.local.opened)
        browser.return_value = True
        self.local.campus_open.invoke()
        self.assertEqual(browser.call_count, 2)
        self.assertIn("https://doi.org/" + DOI, self.local.opened)

    @patch("ui.unified.webbrowser.open", return_value=True)
    def test_burst_of_100_does_not_mutate_existing_local_work(self, browser):
        self.app.show("bridge")
        self.local.input.insert("1.0", "unsent edit")
        self.local.add({"state": "missing", "input": "local title", "reason": "test"})
        self.local.summary()
        self.local.lock(True)
        before = self.local.selected()
        batch = [job(i, f"10.1234/test{i}") for i in range(100)]
        self.bridge.search.set("non-matching filter")
        for row in batch:
            self.bridge.mail.put(("update", row))
        with patch.object(self.bridge, "refresh_tables", wraps=self.bridge.refresh_tables) as flush:
            self.drain()
            flush.assert_called_once()
        self.assertFalse(self.bridge.table.get_children())
        self.assertEqual(len(self.local.campus_table.get_children()), 100)
        self.assertFalse(self.local.campus_visible)
        self.assertEqual(self.app.page, "bridge")
        self.assertEqual(self.local.root, self.root / "local")
        self.local.campus_toggle.invoke()
        self.assertTrue(self.local.campus_visible)
        chosen = batch[15]
        self.local.campus_table.focus(chosen["id"])
        self.local.campus_table.selection_set(chosen["id"])
        self.bridge.populate(batch + [dict(chosen, stage="sending")])
        self.assertEqual(self.local.campus_table.set(chosen["id"], "state"), "正在回传")
        self.assertEqual(self.local.campus_table.selection(), (chosen["id"],))
        self.assertEqual(len(self.local.campus_table.get_children()), 100)
        browser.assert_not_called()
        self.local.campus_open.invoke()
        browser.assert_called_once_with("https://doi.org/" + chosen["item"])
        self.bridge.role.set("client")
        self.bridge.switch()
        self.assertFalse(self.local.campus_table.get_children())
        self.assertFalse(self.local.campus_visible)
        self.bridge.populate(batch)
        self.assertFalse(self.local.campus_table.get_children())
        self.assertEqual(self.local.input.get("1.0", "end-1c"), "unsent edit")
        self.assertEqual(self.local.selected(), before)
        self.assertTrue(self.local.busy)
        self.assertTrue(self.bridge.tasks.empty())
        self.local.lock(False)
