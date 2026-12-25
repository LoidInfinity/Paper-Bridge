"""Exercise the real combined Tk pages without accessing a user profile or starting network services."""

import queue
import tempfile
import time
import tkinter as tk
import unittest
from pathlib import Path
from tkinter import ttk
from unittest.mock import patch

from acquisition.collector import Collector, record, sha, write_json
from acquisition.sources import doi_url
from bridge.core import folder_of
from bridge.key import new_code
from tools.release_check import check_tag
from ui.desktop import Desk
from ui.unified import Workspace, product_name
from version import VERSION


class LayoutTests(unittest.TestCase):
    def test_release_format_and_updater_identity(self):
        check_tag(VERSION)
        with self.assertRaises(ValueError):
            check_tag("v" + VERSION)
        for product in ["PaperBridge", "PaperBridge-Link"]:
            for name in [product + ".exe", product + "/work-abcdefgh/update.exe"]:
                with patch("sys.executable", name):
                    self.assertEqual(product_name(), product)


class IntegratedApp(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.win = tk.Tk()
        self.win.withdraw()
        self.addCleanup(self.stop)
        self.home = self.base / "profile"
        self.app = Workspace(
            self.win, Desk, home=self.home, library=self.base / "library", updates=False
        )
        self.local = self.app.local
        self.bridge = self.app.bridge
        self.win.update()

    def stop(self):
        for handle in self.win.tk.call("after", "info"):
            # Each panel owns its Tcl callback. Leave disposal to that panel's destroy().
            self.win.tk.call("after", "cancel", handle)
        self.win.destroy()

    def test_transfer_never_sends_or_loses_edits(self):
        first = "https://www.nature.com/articles/s43018-023-00671-3#MOESM33"
        self.local.input.insert("end", first)
        self.bridge.input.insert("end", "10.1234/sample")
        self.local.to_bridge.invoke()
        self.assertEqual(self.app.page, "bridge")
        self.assertEqual(self.bridge.input.get("1.0", "end-1c"), "10.1234/sample\n" + first)
        self.app.stage_input()
        self.assertEqual(self.bridge.input.get("1.0", "end-1c").count(first), 1)
        self.assertTrue(self.bridge.tasks.empty())
        with patch.object(self.local, "launch") as start:
            self.app.shortcut()
            start.assert_not_called()
            self.app.show("local")
            self.app.shortcut()
            start.assert_called_once()
        self.assertEqual(self.local.input.get("1.0", "end-1c"), first)
        self.assertFalse(self.app.busy())

    def test_initial_verification_button_opens_software_profile(self):
        self.assertEqual(self.local.verify_button.cget("text"), "初次验证")
        with (
            patch.object(self.local, "current", return_value=None),
            patch.object(self.local, "writable", return_value=True),
            patch(
                "acquisition.browser_fallback.open_verification_browser", return_value=True
            ) as opened,
        ):
            self.local.verify()
        opened.assert_called_once_with("https://www.sciencedirect.com/")

    def test_bridge_signal_tracks_quality(self):
        self.assertEqual(self.app.bridge_signal.level, 0)
        self.app.bridge.quality.set("4|强|QUIC 直连")
        self.assertEqual(self.app.bridge_signal.level, 4)
        self.app.bridge.quality.set("1|弱|中继连接")
        self.assertEqual(self.app.bridge_signal.level, 1)

    def _new_connection(self, label, role):
        record = self.app.connection_store.add(label, role)
        self.app.connection_records.append(record)
        window = self.app._create_bridge_window(record)
        self.app._refresh_bridge_selector()
        self.app._refresh_connections(schedule=False)
        return record, window

    def test_new_connection_gets_own_profile_and_switches(self):
        record, window = self._new_connection("B 学校", "campus")
        self.assertNotEqual(window.home, self.app.home)
        self.assertEqual(window.role.get(), "campus")
        self.assertEqual(window.path.get(), str(self.app.local.root))
        self.app._set_active_bridge(record.key)
        self.assertIs(self.app.bridge, window)
        self.assertEqual(self.app.bridge_selector.get(), "B 学校")
        self.assertTrue(self.app.connection_table.exists(record.key))

    def test_campus_preloads_key_without_starting(self):
        record, window = self._new_connection("预置发起端", "campus")
        window.code.set(new_code())
        window.box.set(str(self.base / "exchange"))
        window.path.set(str(self.app.local.root))
        self.assertTrue(window.save_settings())
        self.assertTrue((record.home / "settings.json").is_file())
        self.assertEqual(window.worker, None)
        self.app._refresh_connections(schedule=False)
        values = self.app.connection_table.item(record.key, "values")
        self.assertEqual(values[2], "已预置")

    def test_start_limit_counts_running_client_connections(self):
        windows = []
        for index in range(5):
            _record, window = self._new_connection(f"校内端 {index}", "client")
            windows.append(window)
        target = windows[-1]
        running = [self.app.bridge_windows["default"], *windows[:-1]]
        for window in running:
            window.worker = object()
        config = {"role": "client", "library": str(self.base / "other")}
        with patch("ui.unified.messagebox.showinfo") as info:
            self.assertFalse(self.app.allow_bridge(config, window=target))
        info.assert_called_once()
        running[0].worker = None
        self.assertTrue(self.app.allow_bridge(config, window=target))

    def test_external_submission_queues_the_same_item(self):
        b = self.bridge
        b.worker = object()
        b.tasks = queue.Queue()
        b.submit_external(["10.1234/elsewhere"])
        self.assertEqual(
            b.tasks.get_nowait(), ("send", ["10.1234/elsewhere"])
        )
        b.worker = None

    def test_retry_elsewhere_submits_to_another_running_campus(self):
        source = self.bridge
        record, target = self._new_connection("B 学校", "client")
        target.worker = object()
        rid = "c" * 32
        source.table.insert("", "end", iid=rid)
        source.table.focus(rid)
        source.rows[rid] = {"id": rid, "item": "10.1234/not-subscribed"}
        self.app.retry_elsewhere(source)

        def find(widget):
            if (
                isinstance(widget, ttk.Button)
                and widget.cget("text") == "提交到所选校内端"
            ):
                return widget
            for child in widget.winfo_children():
                found = find(child)
                if found is not None:
                    return found
            return None

        dialogs = [
            child for child in self.win.winfo_children() if isinstance(child, tk.Toplevel)
        ]
        button = next(
            (candidate for dialog in dialogs if (candidate := find(dialog)) is not None),
            None,
        )
        self.assertIsNotNone(button)
        button.invoke()
        self.assertEqual(
            target.tasks.get_nowait(),
            ("send", ["10.1234/not-subscribed"]),
        )
        self.assertIs(self.app.bridge, target)
        target.worker = None

    def test_selected_row_and_invalid_batch(self):
        self.local.add(
            {"state": "manual", "input": "Example article", "doi": "10.1234/test", "reason": "test"}
        )
        self.local.summary()
        self.local.transfer.invoke()
        self.assertEqual(self.bridge.input.get("1.0", "end-1c"), "10.1234/test")
        with patch("ui.unified.messagebox.showwarning") as warn:
            self.app.stage(["10.1234/new", "bad title"])
            warn.assert_called_once()
        self.assertEqual(self.bridge.input.get("1.0", "end-1c"), "10.1234/test")
        self.assertTrue(self.bridge.tasks.empty())

    def test_cached_paper_keeps_requested_attachment_when_restored(self):
        doi = "10.1038/s43018-023-00671-3"
        url = "https://www.nature.com/articles/s43018-023-00671-3"
        cached = dict(
            state="attachment", input=url, doi=doi, folder=folder_of(doi), target="MOESM1", reason="test"
        )
        write_json(self.local.root / cached["folder"] / "metadata.json", cached)
        with patch.object(Collector, "one", return_value=cached):
            Collector(self.local.root, log=lambda _: None).run([url + "?session=private#MOESM33"])
        self.local.restore()
        self.local.transfer.invoke()
        self.assertEqual(self.bridge.input.get("1.0", "end-1c"), url + "#MOESM33")
        self.assertTrue(self.bridge.tasks.empty())

    def test_busy_and_shared_folder_protection_both_directions(self):
        b = self.bridge
        b.path.set(str(self.local.root / "subfolder"))
        b.worker = object()
        self.assertTrue(self.app.busy())
        with patch("ui.unified.messagebox.showinfo"), patch("ui.unified.messagebox.showwarning"):
            self.assertFalse(self.local.writable())
            b.path.set(str(self.base / "received"))
            self.assertTrue(self.local.writable())
            b.worker = None
            self.local.busy = True
            self.assertFalse(self.app.allow_bridge({"library": str(self.local.root)}))
            self.assertTrue(self.app.allow_bridge({"library": str(self.base / "other")}))
            self.local.busy = False
            b.box.set(str(self.local.root.parent))
            self.assertFalse(self.app.allow_local())
        self.assertFalse(self.app.busy())

    def test_prefs_do_not_copy_pairing_material(self):
        b = self.bridge
        b.code.set("private-here")
        b.show_code()
        self.app.show("bridge")
        self.local.root = self.base / "custom"
        self.app.show("local")
        self.assertTrue(b.entry.cget("show"))
        self.assertEqual(
            record(self.home / "workspace.json"), {"page": "local", "library": str(self.local.root)}
        )
        self.assertFalse((self.home / "settings.json").exists())

    def test_campus_archive_is_opened_locally_without_refetch(self):
        b = self.bridge
        b.role.set("campus")
        b.switch()
        item = "10.1234/local"
        folder = folder_of(item)
        root = self.base / "campus"
        write_json(
            root / folder / "metadata.json",
            dict(input=item, folder=folder, doi=item, state="manual", reason="review"),
        )
        job = dict(
            id="a" * 32, rev=1, item=item, stage="done", local_root=str(root), when=int(time.time())
        )
        b.populate([job])
        self.app.show("bridge")
        b.worker = object()
        self.app.handle_campus()
        self.assertEqual(self.app.page, "bridge")
        b.worker = None
        with patch("ui.desktop.Collector") as collector:
            self.app.handle_campus()
            collector.assert_not_called()
        self.assertEqual(self.app.page, "local")
        self.assertEqual(self.local.root, root)
        self.assertEqual(self.local.selected()["input"], item)
        self.assertFalse(self.bridge.worker)
        self.assertTrue(self.bridge.tasks.empty())

    def test_receipt_routes_to_real_offline_screening(self):
        b = self.bridge
        item = "10.1234/receive"
        jobid = "b" * 32
        name = folder_of(item) + "-" + jobid + ".r0001"
        receipt = self.base / "received" / name
        receipt.mkdir(parents=True)
        data = b"x,y\n1,2\n2,3\n"
        digest = sha(data)
        filename = "DATA-" + digest[:12] + ".csv"
        (receipt / filename).write_bytes(data)
        manifest = dict(
            doi=item,
            state="manual",
            title="Sample",
            reason="",
            files=True,
            supplements=[
                dict(file=filename, bytes=len(data), sha256=digest, label="Data", source=doi_url(item))
            ],
        )
        write_json(receipt / "metadata.json", manifest)
        job = dict(
            id=jobid,
            rev=1,
            item=item,
            stage="done",
            local_root=str(receipt.parent),
            when=int(time.time()),
            result=manifest,
            dest=name,
        )
        b.populate([job])
        self.app.show("bridge")
        before = (receipt / "metadata.json").read_bytes()
        with (
            patch("ui.desktop.messagebox.askyesno", return_value=False),
            patch("ui.desktop.messagebox.showerror") as err,
        ):
            b.screen_received.invoke()
            until = time.monotonic() + 8
            while self.local.busy and time.monotonic() < until:
                self.win.update()
                time.sleep(0.02)
            err.assert_not_called()
        self.assertFalse(self.app.busy())
        self.assertEqual(self.app.page, "local")
        self.assertTrue(list((self.local.root / "reviews").rglob("review.json")))
        self.assertEqual((receipt / "metadata.json").read_bytes(), before)
        self.assertEqual((receipt / filename).read_bytes(), data)
