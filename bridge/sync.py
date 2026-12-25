"""Optional, private Syncthing profile with a fixed exchange folder and a single paired device."""

import contextlib
import copy
import hashlib
import http.client
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import time
from pathlib import Path
from xml.etree import ElementTree as ET

from acquisition.collector import save
from bridge.wire import broken_link, safe_sub

BIN_SHA = "e844a794eb7698dd2b9e315117cb3bdf90f79bdd8126badb77d6dd0e1a047ce8"
DEVICE = re.compile(r"[A-Z2-7]{7}(?:-[A-Z2-7]{7}){7}")


def binary():
    if getattr(sys, "frozen", False):
        # Both executable names carry the same pinned tool in the PyInstaller bundle.
        root = Path(sys._MEIPASS).resolve()
        tool = root / "sync" / "syncthing.exe"
    else:
        root = Path(__file__).resolve().parents[1]
        tool = root / "vendor" / "syncthing-windows-amd64-v2.2.0" / "syncthing.exe"
        if not tool.exists():
            tool = root.parent / "sync" / "syncthing.exe"
    if not tool.is_file() or broken_link(tool) or broken_link(tool.parent):
        raise ValueError("缺少同步组件，请重新解压 PaperBridge。源码运行时请先执行 tools\\fetch-sync.ps1。")
    with tool.open("rb") as f:
        if hashlib.file_digest(f, "sha256").hexdigest() != BIN_SHA:
            raise ValueError("同步程序校验失败，请重新解压")
    return tool


def options(profile):
    return dict(
        cwd=profile,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        env={k: v for k, v in os.environ.items() if not k.upper().startswith("ST")},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def identity(home):
    home.mkdir(parents=True, exist_ok=True)
    profile = safe_sub(home, "sync-v1")
    template = profile / "initial.xml"
    if not template.exists():
        if (profile / "config.xml").exists():
            raise ValueError("专用同步配置不完整，请使用新的本地配置目录")
        tool = binary()
        result = subprocess.run(
            [
                str(tool),
                "generate",
                "--home=" + str(profile),
                "--no-port-probing",
                "--gui-user=pblink",
                "--gui-password=-",
            ],
            input=(secrets.token_urlsafe(32) + "\n").encode(),
            timeout=20,
            **options(profile),
        )
        if result.returncode:
            raise RuntimeError("生成专用同步配置失败")
        save(template, (profile / "config.xml").read_bytes())
    root = ET.parse(template).getroot()
    own = root.find("device").get("id", "")
    if not DEVICE.fullmatch(own) or not root.findtext("gui/password") or not root.findtext("gui/apikey"):
        raise ValueError("无法验证独立同步配置")
    return own


def exchange_for(home, peer):
    own = identity(home)
    if not DEVICE.fullmatch(peer) or peer == own:
        raise ValueError("请粘贴另一台设备的完整 ID，共 8 组，不能使用本机 ID")
    root = safe_sub(home.parent, home.name + "-Exchange")
    return safe_sub(root, hashlib.sha256(peer.encode()).hexdigest()[:16])


def loopback_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def signal_quality(peer):
    """Map Syncthing's peer transport to a small four-bar quality value."""
    if not isinstance(peer, dict) or not peer.get("connected"):
        return {"bars": 0, "label": "离线", "detail": "等待对方上线"}
    kind = str(peer.get("type") or "").partition("-")[0].lower()
    if kind == "quic":
        return {"bars": 4, "label": "强", "detail": "QUIC 直连"}
    if kind == "tcp":
        return {"bars": 3, "label": "良好", "detail": "TCP 直连"}
    if kind == "relay":
        return {"bars": 1, "label": "弱", "detail": "中继连接"}
    return {"bars": 2, "label": "一般", "detail": "已连接"}


def configure_xml(home, mail, peer, *, test_ports=None):
    own = identity(home)
    exchange = exchange_for(home, peer)
    if (
        mail.box != exchange / ("PBLink-" + mail.tag)
        or broken_link(mail.box)
        or mail.box.resolve() != mail.box
    ):
        raise ValueError("仅允许同步文献桥的独立交换目录")
    profile = home / "sync-v1"
    root = ET.parse(profile / "initial.xml").getroot()
    device = root.find("device")
    device.set("name", "PaperBridge")
    if len(root.findall("device")) != 1 or root.findall("folder"):
        raise ValueError("专用同步配置中含有其他设备或目录")
    remote = copy.deepcopy(device)
    remote.set("id", peer)
    remote.set("name", "PaperBridge Peer")
    remote.set("introducer", "false")
    remote.find("autoAcceptFolders").text = "false"
    remote.find("address").text = f"tcp://127.0.0.1:{test_ports[1]}" if test_ports else "dynamic"
    root.append(remote)
    folder = copy.deepcopy(root.find("defaults/folder"))
    folder.attrib.update(
        id="pbl-" + mail.tag,
        label="PaperBridge",
        path=str(mail.box),
        type="sendreceive",
        fsWatcherEnabled="true",
        fsWatcherDelayS="1",
        rescanIntervalS="30",
        ignorePerms="true",
    )
    for d in folder.findall("device"):
        folder.remove(d)
    for did in (own, peer):
        ET.SubElement(folder, "device", id=did)
    root.insert(0, folder)
    port = loopback_port()
    root.find("gui/address").text = f"127.0.0.1:{port}"
    opts = root.find("options")
    for k, v in {
        "natEnabled": "false",
        "localAnnounceEnabled": "false",
        "announceLANAddresses": "false",
        "startBrowser": "false",
        "urAccepted": "-1",
        "crashReportingEnabled": "false",
        "autoUpgradeIntervalH": "0",
        "globalAnnounceEnabled": str(not test_ports).lower(),
        "relaysEnabled": str(not test_ports).lower(),
        "reconnectionIntervalS": "10",
    }.items():
        node = opts.find(k)
        if node is not None:
            node.text = v
    opts.find("listenAddress").text = f"tcp://127.0.0.1:{test_ports[0]}" if test_ports else "default"
    if test_ports:
        opts.find("stunKeepaliveStartS").text = "0"
    save(profile / "config.xml", ET.tostring(root, encoding="utf-8"))
    return port, root.findtext("gui/apikey")


class Service:
    """Only start after an explicit user action. Control the child via a dedicated local GUI and key."""

    def __init__(self, home, mail, peer, *, test_ports=None):
        self.home = home
        self.mail = mail
        self.peer = peer
        self.test_ports = test_ports
        self.process = None
        self.lock = None

    def api(self, action):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=1.5)
        try:
            route = (
                "/rest/db/status?folder=pbl-" + self.mail.tag
                if action == "folder"
                else "/rest/system/" + action
            )
            conn.request(
                "POST" if action == "shutdown" else "GET",
                route,
                headers={"X-API-Key": self.api_key},
            )
            res = conn.getresponse()
            body = res.read(1024 * 1024)
            if res.status != 200:
                raise OSError("本地同步接口不可用")
            return json.loads(body) if action != "shutdown" else None
        finally:
            conn.close()

    def start(self):
        from bridge.core import lock_worker

        profile = self.home / "sync-v1"
        identity(self.home)
        self.lock = lock_worker(profile)
        self.lock.__enter__()
        try:
            tool = binary()
            self.port, self.api_key = configure_xml(
                self.home, self.mail, self.peer, test_ports=self.test_ports
            )
            self.process = subprocess.Popen(
                [
                    str(tool),
                    "serve",
                    "--home=" + str(profile),
                    "--no-restart",
                    "--no-browser",
                    "--no-upgrade",
                    "--log-level=WARN",
                    "--log-file=-",
                ],
                stdin=subprocess.DEVNULL,
                **options(profile),
            )
            for _ in range(80):
                if self.process.poll() is not None:
                    break
                try:
                    if self.api("ping").get("ping") == "pong":
                        return
                except (ValueError, OSError, http.client.HTTPException):
                    pass
                time.sleep(0.15)
            raise RuntimeError("同步程序未就绪，请核对对方 ID、端口权限和运行实例")
        except BaseException:
            self.stop()
            raise

    def connection(self):
        if self.process.poll() is not None:
            raise RuntimeError("同步程序已退出，请停止后重新启动")
        try:
            return self.api("connections")["connections"].get(self.peer, {})
        except (ValueError, KeyError, OSError, http.client.HTTPException):
            return {}

    def connected(self):
        return bool(self.connection().get("connected"))

    def quality(self):
        try:
            peer = self.connection()
        except RuntimeError:
            return {"bars": 0, "label": "离线", "detail": "同步程序未运行"}
        return signal_quality(peer)

    def overview(self):
        peer = self.connection()
        if not peer.get("connected"):
            return "等待对方上线"
        kind = peer.get("type", "").partition("-")[0]
        status = {"quic": "QUIC 直连", "tcp": "TCP 直连", "relay": "中继连接"}.get(kind, "已连接")
        try:
            folder = self.api("folder")
            pending = folder.get("needBytes", 0)
            if folder.get("pullErrors"):
                return status + " · 同步异常，请检查本机磁盘与网络"
            if pending > 0:
                from bridge.view import quantity

                now = time.monotonic()
                # Keep-alive traffic alone does not constitute file progress.
                marker = (pending, folder.get("needTotalItems"))
                if marker != getattr(self, "marker", None):
                    self.marker, self.last_change = marker, now
                stalled = " · 两分钟无进展" if now - self.last_change >= 120 else ""
                return status + " · 本机待同步 " + quantity(pending) + stalled
            self.marker = None
        except (ValueError, KeyError, TypeError, OSError, http.client.HTTPException):
            return status + " · 进度暂不可用"
        return status

    def stop(self):
        try:
            if self.process is not None and self.process.poll() is None:
                with contextlib.suppress(OSError, http.client.HTTPException):
                    self.api("shutdown")
                try:
                    self.process.wait(timeout=7)
                except subprocess.TimeoutExpired:
                    # Only the child tree we launched. Never target other Syncthing installations.
                    import subprocess as sp

                    taskkill = Path(os.environ["SystemRoot"]) / "System32" / "taskkill.exe"
                    sp.run(
                        [str(taskkill), "/PID", str(self.process.pid), "/T", "/F"],
                        timeout=10,
                        **options(self.home),
                    )
                    self.process.wait(timeout=5)
        finally:
            if self.lock:
                self.lock.__exit__(None, None, None)
                self.lock = None
