"""Offline preferences, rate limiting and update controls with a hidden test window."""

import os
import tempfile
import time
import tkinter as tk
import unittest
from pathlib import Path
from unittest.mock import patch

from ui import update_ui as ui
from updater.updates import Release, UpdateError


class UpdateControls(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        env = patch.dict(os.environ, {"LOCALAPPDATA": temp.name})
        env.start()
        self.addCleanup(env.stop)
        self.win = tk.Tk()
        self.win.withdraw()
        self.addCleanup(self.destroy)
        self.busy = False
        self.found = Release("PaperBridge", "v1.2.3", "Test release", 500, 96)
        self.panel = ui.UpdatePanel(
            self.win, self.win, "PaperBridge", lambda: self.busy, automatic=False
        )

    def destroy(self):
        for handle in self.win.tk.call("after", "info"):
            self.win.after_cancel(handle)
        self.win.destroy()

    def drain(self):
        end = time.monotonic() + 3
        while self.panel.running and time.monotonic() < end:
            self.win.update()
            time.sleep(0.01)
        self.assertFalse(self.panel.running)

    def test_no_background_checks_when_disabled_or_recent(self):
        p = self.panel
        with patch("ui.update_ui.check_updates", return_value=None) as check:
            p.automatic.set(False)
            p.change_settings()
            p.scheduled_check()
            check.assert_not_called()
            self.assertFalse(ui.preferences(p.base)["automatic"])
            p.automatic.set(True)
            p.change_settings()
            p.scheduled_check()
            self.drain()
            p.scheduled_check()
            check.assert_called_once()
        self.assertGreater(ui.preferences(p.base)["last"], 0)

    def test_malformed_settings_and_separate_products(self):
        base = self.panel.base
        base.mkdir(parents=True)
        for contents in ("[", "null", '{"automatic":"false","channel":[],"last":true}'):
            (base / "preferences.json").write_text(contents)
            self.assertEqual(
                ui.preferences(base),
                dict(automatic=True, channel=ui.DEFAULT_CHANNEL, skipped="", last=0),
            )
        self.assertNotEqual(base, ui.state_dir("PaperBridge-Link"))

    def test_skipped_version_remains_available_manually_but_no_source_install(self):
        p = self.panel
        with patch("ui.update_ui.check_updates", return_value=self.found):
            p.open()
            self.drain()
            self.assertIn("Test release", p.notes.get("1.0", "end"))
            self.assertTrue(p.install.instate(["disabled"]))
            p.ignore()
            self.assertEqual(ui.preferences(p.base)["skipped"], "1.2.3")
            p.check(manual=False)
            self.drain()
            self.assertIsNone(p.release)
            p.open()
            self.drain()
            self.assertEqual(p.release, self.found)

    def test_channel_change_and_offline_error_leave_app_running(self):
        p = self.panel
        p.show()
        with patch("ui.update_ui.check_updates", side_effect=UpdateError("offline")) as check:
            p.channel.set("内测版")
            p.change_settings()
            self.drain()
            check.assert_called_once_with("PaperBridge", "alpha")
            self.assertEqual(p.status.get(), "offline")
            self.assertFalse(p.retry.instate(["disabled"]))
        self.assertEqual(ui.preferences(p.base)["channel"], "alpha")
        self.assertTrue(self.win.winfo_exists())

    def test_download_requires_idle_and_consent_and_cancellation_prevents_handoff(self):
        p = self.panel
        p.release = self.found
        with (
            patch("ui.update_ui.sys.frozen", True, create=True),
            patch("ui.update_ui.messagebox.askokcancel", return_value=False) as consent,
            patch("ui.update_ui.fetch_update") as fetch,
            patch("ui.update_ui.launch_helper") as launch,
        ):
            p.show()
            self.busy = True
            p.download()
            consent.assert_not_called()
            self.busy = False
            p.download()
            fetch.assert_not_called()
            consent.return_value = True
            fetch.side_effect = lambda release, work, **kwargs: (work / "fake.zip", "0" * 64)
            p.download()
            p.close()
            self.drain()
            launch.assert_not_called()
            self.assertTrue(self.win.winfo_exists())
            self.assertIn("取消", p.status.get())
            self.assertFalse(list(p.base.glob("work-*")))
