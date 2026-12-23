"""Shared GitHub update panel. Tk access stays on the main thread."""

import json
import os
import queue
import shutil
import sys
import tempfile
import threading
import time
import tkinter as tk
import webbrowser
from pathlib import Path
from tkinter import messagebox, ttk

from update_install import cleanup, launch_helper, log, state_dir
from updates import (
    CHANNEL_LABELS,
    RELEASES_URL,
    UpdateCancelled,
    UpdateError,
    check_updates,
    fetch_update,
)
from version import VERSION

INTERVAL = 12 * 3600
DEFAULT_CHANNEL = "beta" if "-" in VERSION else "stable"
LABELS = {label: key for key, label in CHANNEL_LABELS.items()}


def preferences(base):
    defaults = dict(channel=DEFAULT_CHANNEL, automatic=True, skipped="", last=0)
    try:
        file = base / "preferences.json"
        if file.stat().st_size > 4096:
            return defaults
        saved = json.loads(file.read_text(encoding="utf-8"))
        if not isinstance(saved, dict):
            return defaults
        if isinstance(saved.get("channel"), str) and saved["channel"] in CHANNEL_LABELS:
            defaults["channel"] = saved["channel"]
        if type(saved.get("automatic")) is bool:
            defaults["automatic"] = saved["automatic"]
        if isinstance(saved.get("skipped"), str):
            defaults["skipped"] = saved["skipped"][:96]
        if type(saved.get("last")) is int:
            defaults["last"] = saved["last"]
    except (OSError, ValueError, RecursionError):
        pass
    return defaults


def save_preferences(base, data):
    base.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=base, delete=False) as temp:
        json.dump(data, temp)
    try:
        os.replace(temp.name, base / "preferences.json")
    finally:
        Path(temp.name).unlink(missing_ok=True)


class UpdatePanel:
    def __init__(self, root, head, product, busy, *, automatic=True):
        self.root, self.product, self.busy = root, product, busy
        self.base = state_dir(product)
        self.config = preferences(self.base)
        self.channel = tk.StringVar(root, CHANNEL_LABELS[self.config["channel"]])
        self.automatic = tk.BooleanVar(root, self.config["automatic"])
        self.status = tk.StringVar(root, "点击检查，查看可用版本。")
        self.heading = tk.StringVar(root, f"当前版本  {VERSION}")
        self.button = ttk.Button(head, text="检查更新", command=self.open)
        self.button.pack(side="right", padx=(12, 0))
        self.panel = self.release = None
        self.events = queue.Queue()
        self.cancel = threading.Event()
        self.running = ""
        self.manual = False
        self.percent = tk.IntVar(root, 0)
        self.result = os.environ.pop("PAPERBRIDGE_UPDATE_RESULT", "")
        if automatic:
            root.after(1800, self.startup)
        root.after(150, self.poll)

    def startup(self):
        try:
            cleanup(self.product)
        except OSError:
            pass
        if self.result:
            messagebox.showinfo(f"{self.product}  {VERSION}", self.result, parent=self.root)
            self.result = ""
        self.scheduled_check()

    def scheduled_check(self):
        age = time.time() - self.config["last"]
        if self.automatic.get() and not self.running and not self.panel and not 0 <= age < INTERVAL:
            self.check(manual=False)
        self.root.after(15 * 60 * 1000, self.scheduled_check)

    def persist(self):
        try:
            save_preferences(self.base, self.config)
        except OSError:
            self.status.set("无法保存更新设置，请检查当前用户目录权限。")
            return False
        return True

    def change_settings(self, event=None):
        old = self.config["channel"]
        self.config.update(channel=LABELS[self.channel.get()], automatic=self.automatic.get())
        if old != self.config["channel"]:
            self.config.update(last=0, skipped="")
            self.release = None
            self.button.configure(text="检查更新")
        if self.persist() and old != self.config["channel"]:
            self.check()

    def open(self):
        if self.panel:
            self.panel.lift()
            return
        self.show()
        if self.running == "check":
            self.manual = True
        elif not self.release:
            self.check()

    def show(self):
        p = self.panel = tk.Toplevel(self.root)
        p.title(self.product + "   /   软件更新")
        p.transient(self.root)
        p.geometry("580x450")
        p.minsize(540, 430)
        p.protocol("WM_DELETE_WINDOW", self.close)
        box = ttk.Frame(p, padding=20)
        box.pack(fill="both", expand=True)
        ttk.Label(box, textvariable=self.heading, font=("Microsoft YaHei UI", 13, "bold")).pack(
            anchor="w"
        )
        bar = ttk.Frame(box)
        bar.pack(fill="x", pady=(14, 5))
        ttk.Label(bar, text="更新渠道  ").pack(side="left")
        self.combo = ttk.Combobox(
            bar, state="readonly", textvariable=self.channel, values=list(LABELS), width=9
        )
        self.combo.pack(side="left")
        self.combo.bind("<<ComboboxSelected>>", self.change_settings)
        self.auto = ttk.Checkbutton(
            bar, text="自动检查更新", variable=self.automatic, command=self.change_settings
        )
        self.auto.pack(side="left", padx=12)
        self.retry = ttk.Button(bar, text="立即检查", command=self.check)
        self.retry.pack(side="right")
        ttk.Label(
            box,
            text="公测版包含 beta 和 rc，内测版还包含 alpha。自动检查间隔为 12 小时。",
            foreground="#526878",
        ).pack(anchor="w", pady=4)
        ttk.Label(box, textvariable=self.status, wraplength=492, foreground="#00695F").pack(
            anchor="w", pady=5
        )
        ttk.Progressbar(box, maximum=100, variable=self.percent).pack(fill="x", pady=(0, 8))
        bottom = ttk.Frame(box)
        bottom.pack(side="bottom", fill="x", pady=(14, 0))
        ttk.Button(bottom, text="发布页", command=self.website).pack(side="left")
        self.exit = ttk.Button(bottom, text="关闭", command=self.close)
        self.exit.pack(side="right")
        self.install = ttk.Button(bottom, text="下载并更新", style="Run.TButton", command=self.download)
        self.install.pack(side="right", padx=6)
        self.skip = ttk.Button(bottom, text="跳过此版本", command=self.ignore)
        self.skip.pack(side="right")
        self.notes = tk.Text(box, relief="flat", wrap="word", padx=12, pady=10, height=6)
        scroll = ttk.Scrollbar(box, command=self.notes.yview)
        scroll.pack(side="right", fill="y")
        self.notes.configure(yscrollcommand=scroll.set)
        self.notes.pack(fill="both", expand=True)
        self.render()

    def render(self):
        if not self.panel:
            return
        enabled = bool(self.release) and not self.running
        frozen = getattr(sys, "frozen", False)
        self.combo.configure(state="disabled" if self.running else "readonly")
        self.auto.configure(state="disabled" if self.running == "download" else "normal")
        self.retry.configure(state="disabled" if self.running else "normal")
        self.install.configure(state="normal" if enabled and frozen else "disabled")
        self.skip.configure(state="normal" if enabled else "disabled")
        self.exit.configure(text="取消下载" if self.running == "download" else "关闭")
        text = "更新来自 LoidInfinity/Paper-Bridge 的 GitHub Releases。\n\n仅在确认后下载对应程序的 Windows x64 便携包。校验通过后自动退出、更新和重启。"
        if self.release:
            text = self.release.notes or "本次发布没有附加说明。"
        if not frozen:
            text = "当前为源码运行，请通过 Git 或发布页手动更新。\n\n" + text
        self.notes.configure(state="normal")
        self.notes.delete("1.0", "end")
        self.notes.insert("1.0", text)
        self.notes.configure(state="disabled")

    def website(self):
        webbrowser.open(self.release.url if self.release else RELEASES_URL)

    def close(self):
        if self.running == "download":
            self.cancel.set()
            self.status.set("正在取消下载…")
            return
        if self.panel:
            self.panel.destroy()
            self.panel = None
        self.manual = False

    def ignore(self):
        if self.release and not self.running:
            self.config["skipped"] = self.release.version
            if self.persist():
                log(self.product, "跳过 " + self.config["skipped"])
                self.release = None
                self.button.configure(text="检查更新")
                self.close()

    def check(self, manual=True):
        if self.running:
            return
        self.manual = manual
        channel = self.config["channel"]
        self.config["last"] = int(time.time())
        self.persist()
        self.running = "check"
        self.release = None
        self.percent.set(0)
        self.heading.set(f"当前版本  {VERSION}")
        self.status.set("正在检查 GitHub 发布记录…")
        log(self.product, f"检查更新  {channel}")
        self.render()
        self.background("check", lambda: check_updates(self.product, channel))

    def background(self, kind, action):
        def run():
            try:
                self.events.put((kind, action()))
            except UpdateCancelled:
                self.events.put(("error", "已取消下载，未更改程序。"))
            except UpdateError as exc:
                self.events.put(("error", str(exc)))
            except Exception as exc:
                self.events.put(
                    ("error", f"更新失败，请检查网络、磁盘和目录权限（{type(exc).__name__}）。")
                )

        threading.Thread(target=run, daemon=True).start()

    def download(self):
        release = self.release
        if not release or self.running or not getattr(sys, "frozen", False):
            return
        if self.busy():
            self.status.set(
                "请先停止文献桥并等它完全停止，再安装更新。"
                if self.product == "PaperBridge-Link"
                else "请等待当前任务或浏览器接管结束后再更新。"
            )
            return
        if not messagebox.askokcancel(
            "安装更新",
            f"更新 {self.product} 到 {release.version}？\n\n校验成功后程序会自动退出并重启。请先保存未提交的输入。"
            + ("\n重启后需手动启动通道。" if self.product == "PaperBridge-Link" else ""),
            parent=self.panel,
        ):
            return
        self.cancel.clear()
        self.running = "download"
        self.panel.grab_set()
        self.percent.set(0)
        self.status.set("正在核对发布文件…")
        log(self.product, f"下载 {release.version}  {self.config['channel']}")
        self.render()

        def fetch():
            self.base.mkdir(parents=True, exist_ok=True)
            work = Path(tempfile.mkdtemp(prefix="work-", dir=self.base))
            try:

                def progress(done, total):
                    self.events.put(("progress", (done, total)))

                return fetch_update(release, work, progress=progress, cancelled=self.cancel.is_set)
            except Exception:
                shutil.rmtree(work, ignore_errors=True)
                raise

        self.background("download", fetch)

    def received(self, found):
        if not found:
            self.status.set("此渠道目前没有更高版本。")
            self.button.configure(text="检查更新")
            log(self.product, "没有可用更新")
            return
        if not self.manual and (not self.automatic.get() or found.version == self.config["skipped"]):
            return
        self.release = found
        self.heading.set(f"{self.product}   {VERSION}  →  {found.version}")
        self.button.configure(text="发现新版")
        self.status.set(
            f"可用更新   {self.channel.get()}   ·   Windows x64   ·   {found.size / 1048576:.1f} MiB"
        )
        log(self.product, f"发现更新 {found.version}")
        if (
            not self.panel
            and not self.busy()
            and self.root.state() == "normal"
            and not self.root.grab_current()
        ):
            self.show()

    def poll(self):
        while not self.events.empty():
            kind, data = self.events.get()
            if kind == "progress":
                done, total = data
                self.percent.set(100 * done // total)
                self.status.set(
                    f"已下载 {done / 1048576:.1f} / {total / 1048576:.1f} MiB  ·  {self.percent.get()}%"
                )
                continue
            if self.running == "download" and self.panel:
                self.panel.grab_release()
            self.running = ""
            if kind == "check":
                self.received(data)
            elif kind == "error":
                self.status.set(data)
                log(self.product, data)
                self.percent.set(0)
            elif kind == "download":
                archive, digest = data
                try:
                    if self.cancel.is_set() or self.busy():
                        raise UpdateError("已取消或有任务正在运行，未安装更新。")
                    log(self.product, "下载校验通过，正在启动更新助手")
                    launch_helper(self.product, self.release.version, archive, digest)
                except Exception as exc:
                    shutil.rmtree(archive.parent, ignore_errors=True)
                    reason = (
                        str(exc)
                        if isinstance(exc, UpdateError)
                        else "无法启动更新，请检查文件和目录权限。"
                    )
                    self.status.set(reason)
                    log(self.product, reason)
                else:
                    self.root.destroy()
                    return
            self.render()
        self.root.after(150, self.poll)
