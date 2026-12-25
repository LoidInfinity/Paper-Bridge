"""Syncthing tests. Set PBL_LOOPBACK_TEST=1 to run the optional two-process test on localhost."""

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree as ET

from acquisition.collector import save, sha
from bridge.core import Bridge, folder_of
from bridge.sync import (
    Service,
    binary,
    configure_xml,
    exchange_for,
    identity,
    loopback_port,
    signal_quality,
)


class PairTests(unittest.TestCase):
    def test_signal_quality_mapping(self):
        self.assertEqual(signal_quality({})["bars"], 0)
        self.assertEqual(
            signal_quality({"connected": True, "type": "quic-client"})["bars"], 4
        )
        self.assertEqual(
            signal_quality({"connected": True, "type": "tcp-client"})["bars"], 3
        )
        relay = signal_quality({"connected": True, "type": "relay-client"})
        self.assertEqual((relay["bars"], relay["label"]), (1, "弱"))
        unknown = signal_quality({"connected": True})
        self.assertEqual((unknown["bars"], unknown["label"]), (2, "一般"))

    def test_frozen_binary_uses_the_bundle_and_checks_its_contents(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            bundled = root / "bundle" / "sync" / "syncthing.exe"
            external = root / "sync" / "syncthing.exe"
            data = b"synthetic sync tool"
            save(bundled, data)
            save(external, data)
            with (
                patch.object(sys, "frozen", True, create=True),
                patch.object(sys, "_MEIPASS", str(bundled.parent.parent), create=True),
                patch.object(sys, "executable", str(root / "PaperBridge-Link.exe")),
                patch("bridge.sync.BIN_SHA", sha(data)),
            ):
                self.assertEqual(binary(), bundled)
                bundled.write_bytes(b"corrupt")
                with self.assertRaises(ValueError):
                    binary()
                bundled.unlink()
                with self.assertRaises(ValueError):
                    binary()

    def test_pinned_executable(self):
        root = Path(__file__).resolve().parent.parent
        if not any(
            (root / d / "syncthing.exe").exists()
            for d in ("vendor/syncthing-windows-amd64-v2.2.0", "../sync")
        ):
            self.skipTest("Run tools\\fetch-sync.ps1 to verify the pinned component")
        self.assertEqual(binary().name, "syncthing.exe")

    @unittest.skipUnless(
        os.environ.get("PBL_LOOPBACK_TEST") == "1", "local Windows Syncthing integration"
    )
    def test_two_private_devices(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp).resolve()
            left = base / "桌面 client"
            right = base / "校园 worker"
            a, b = identity(left), identity(right)
            self.assertNotEqual(a, b)
            with self.assertRaises(ValueError):
                exchange_for(left, a)
            key = os.urandom(32)
            client = Bridge("client", exchange_for(left, b), left, base / "received", key)
            campus = Bridge("campus", exchange_for(right, a), right, base / "library", key, share=True)
            configure_xml(left, client.mail, b)
            profile = ET.parse(left / "sync-v1" / "config.xml")
            self.assertEqual([x.get("path") for x in profile.findall("folder")], [str(client.mail.box)])
            self.assertEqual({x.get("id") for x in profile.findall("device")}, {a, b})
            self.assertEqual(profile.findtext("options/natEnabled"), "false")
            ports = (loopback_port(), loopback_port())
            s1 = Service(left, client.mail, b, test_ports=ports)
            s2 = Service(right, campus.mail, a, test_ports=ports[::-1])
            item = "10.1234/bridge"
            f = folder_of(item)
            data = os.urandom(1024 * 1024 + 55)
            digest = sha(data)
            name = "DATA-" + digest[:12] + ".dat"
            save(campus.library / f / name, data)
            row = dict(
                doi=item,
                folder=f,
                state="manual",
                supplements=[
                    dict(
                        file=name, bytes=len(data), sha256=digest, source="https://example.org/data.dat"
                    )
                ],
            )
            client.submit()
            client.submit([item])
            try:
                s1.start()
                s2.start()
                with patch("bridge.core.Collector.run", return_value=[row]) as run:
                    until = time.time() + 75
                    while time.time() < until:
                        campus.tick()
                        client.tick()
                        if (
                            all(x["stage"] == "done" for x in client.rows())
                            and len(campus.rows()) == 2
                            and all(x.get("confirmed_at") for x in campus.rows())
                        ):
                            break
                        time.sleep(0.4)
                    self.assertTrue(s1.connected() and s2.connected())
                    self.assertEqual(sum(bool(x.get("confirmed_at")) for x in campus.rows()), 2)
                    self.assertIn("直连", s1.overview())
                    self.assertNotIn("暂不可用", s2.overview())
                    self.assertEqual(run.call_count, 1)
                    self.assertEqual(
                        next(r for r in client.rows() if r["item"] == "ping").get("summary"), "双向连通"
                    )
                    dest = next(r for r in client.rows() if r["item"] == item)["dest"]
                    self.assertEqual((client.library / dest / name).read_bytes(), data)
            finally:
                try:
                    s1.stop()
                finally:
                    s2.stop()
            self.assertFalse(any(p.name == "config.xml" for p in client.mail.box.rglob("*")))
