"""One desktop, with independent local collection and paired transfer queues."""

import sys
import time
import tkinter as tk
import webbrowser
from pathlib import Path
from tkinter import messagebox

from handoff import bridge_inputs, campus_url, overlap, received_tables
from link_cli import app_folder
from link_core import folder_of
from link_desktop import SignalBars, Window, selftest
from link_wire import broken_link
from log_panel import LogPanel
from paperbridge import LIB, STATUS, record, write_json
from sources import parse_input
from update_ui import UpdatePanel
from version import VERSION

NAVY = "#152E40"
TEAL = "#00756C"
PAPER = "#F1F5F7"


def product_name():
    """Both update layouts run the same program. Preserve the rc.2 installer identity."""
    path = Path(sys.executable)
    name = path.name.casefold()
    if name == "paperbridge-link.exe" or (
        name == "update.exe" and path.parent.parent.name == "PaperBridge-Link"
    ):
        return "PaperBridge-Link"
    return "PaperBridge"


def _clean_path(value):
    if isinstance(value, str) and value and Path(value).is_absolute():
        return Path(value)
    return None


class Workspace:
    def __init__(
        self,
        root,
        desk,
        *,
        home=None,
        library=LIB,
        product="PaperBridge",
        initial=None,
        updates=True,
    ):
        self.root = root
        self.home = home if home is not None else app_folder()
        self.closing = False
        self.page = ""
        self.profile = self.home / "workspace.json"
        self.saved = record(self.profile) if not broken_link(self.profile) else {}
        if not isinstance(self.saved, dict):
            self.saved = {}
        self.default_library = library
        self.explicit_library = _clean_path(self.saved.get("library"))
        root.title(f"PaperBridge  {VERSION}    /    文献获取与双机同步")
        root.configure(bg=PAPER)
        root.minsize(960, 690)
        width = min(1130, root.winfo_screenwidth() - 40)
        height = min(815, root.winfo_screenheight() - 85)
        root.geometry(f"{max(960, width)}x{max(690, height)}")
        root.columnconfigure(0, weight=1)
        root.rowconfigure(1, weight=1)
        head = tk.Frame(root, bg=NAVY, padx=20, pady=10)
        head.grid(row=0, column=0, sticky="ew")
        self.frames = {k: tk.Frame(root, bg=PAPER) for k in ("local", "bridge")}
        for panel in self.frames.values():
            panel.grid(row=1, column=0, sticky="nsew")
        self.local = desk(self.frames["local"], self.explicit_library or library, workspace=self)
        self.bridge = Window(self.frames["bridge"], self.home, workspace=self)
        # A returning campus user can inspect the same library without reconfiguring the bridge.
        if not self.explicit_library and self.bridge.role.get() == "campus":
            campus = _clean_path(self.bridge.path.get())
            if campus and self.allowed_path(campus):
                self.local.root = campus
                self.local.update_path()
        tk.Label(head, text="PaperBridge", font=("Segoe UI", 17, "bold"), fg="white", bg=NAVY).pack(
            side="left"
        )
        tk.Label(head, text=VERSION, fg="#B2CDD3", bg=NAVY, font=("Segoe UI", 10)).pack(
            side="left", padx=(8, 22)
        )
        self.nav = {}
        for k, label in [("local", "本地获取"), ("bridge", "文献桥")]:
            b = tk.Button(
                head,
                text=label,
                command=lambda p=k: self.show(p),
                font=("Microsoft YaHei UI", 11, "bold"),
                relief="flat",
                borderwidth=0,
                activebackground="#216B72",
                activeforeground="white",
                cursor="hand2",
                padx=17,
                pady=6,
                highlightthickness=0,
            )
            b.pack(side="left", padx=2)
            self.nav[k] = b
        self.updates = UpdatePanel(root, head, product, self.busy) if updates else None
        self.logs = None
        self.log_button = tk.Button(
            head,
            text="警告与日志",
            command=self.show_logs,
            relief="flat",
            borderwidth=0,
            font=("Microsoft YaHei UI", 10),
            padx=10,
            pady=6,
            cursor="hand2",
            bg="#25455A",
            fg="white",
            activebackground="#216B72",
            activeforeground="white",
        )
        self.log_button.pack(side="right", padx=6)
        signals = tk.Frame(head, bg=NAVY)
        signals.pack(side="right", fill="x", expand=True)
        for label, var, color in [
            ("本地", self.local.count, "#E2ECF1"),
            ("文献桥", self.bridge.status, "#91E2CF"),
        ]:
            line = tk.Frame(signals, bg=NAVY)
            line.pack(fill="x")
            if label == "文献桥":
                self.bridge_signal = SignalBars(line, self.bridge.quality, bg=NAVY)
                self.bridge_signal.pack(side="right", padx=(8, 0))
            tk.Label(
                line,
                textvariable=var,
                anchor="e",
                font=("Microsoft YaHei UI", 9),
                fg=color,
                bg=NAVY,
            ).pack(side="right")
            tk.Label(
                line, text=label + "  ", font=("Microsoft YaHei UI", 9), fg="#B2CDD3", bg=NAVY
            ).pack(side="right")
        first = (
            initial
            or self.saved.get("page")
            or ("bridge" if product == "PaperBridge-Link" else "local")
        )
        self.show("bridge" if first == "bridge" else "local", save=False)
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.bind("<Control-Return>", self.shortcut)
        root.bind("<Control-Key-1>", lambda _: self.show("local"))
        root.bind("<Control-Key-2>", lambda _: self.show("bridge"))
        root.bind("<Control-l>", lambda _: self.show_logs())

    def mark_warning(self):
        self.log_button.configure(text="⚠ 警告与日志", bg="#92440F", fg="white")

    def show_logs(self):
        def roots():
            yield self.home
            yield self.local.root
            path = _clean_path(self.bridge.path.get())
            if path and self.bridge.role.get() == "campus" and self.bridge.worker:
                yield path

        if self.logs is None or not self.logs.window.winfo_exists():
            self.logs = LogPanel(self.root, roots)
        else:
            self.logs.refresh()
            self.logs.window.deiconify()
            self.logs.window.lift()
        self.log_button.configure(text="警告与日志", bg="#25455A")

    def busy(self):
        return (
            self.closing
            or self.local.busy
            or bool(self.local.waiting)
            or self.bridge.worker is not None
        )

    def shortcut(self, event=None):
        if self.page == "local" and not self.closing:
            self.local.launch()
        return "break"

    def show(self, page, save=True):
        self.page = page
        self.frames[page].tkraise()
        for key, b in self.nav.items():
            b.configure(
                bg=TEAL if key == page else "#25455A", fg="white" if key == page else "#CEE0E8"
            )
        if self.bridge.entry.cget("show") == "" and page == "local":
            self.bridge.show_code()
        if page == "local":
            self.local.input.focus_set()
        elif self.bridge.role.get() == "client":
            self.bridge.input.focus_set()
        else:
            self.bridge.table.focus_set()
        if save:
            self.remember()

    def remember(self):
        if self.closing or broken_link(self.profile):
            return
        settings = {"page": self.page}
        if self.local.root != self.default_library:
            settings["library"] = str(self.local.root.resolve())
        if settings != self.saved:
            try:
                write_json(self.profile, settings)
                self.saved = settings
            except OSError:
                self.local.say("未能保存当前页面与本地文献库路径。")

    def allowed_path(self, library):
        exchange = self.bridge.box.get().strip()
        return not (overlap(library, self.home) or (exchange and overlap(library, Path(exchange))))

    def allow_library(self, library):
        try:
            if not self.allowed_path(library):
                raise ValueError("本地文献库不能与配对配置或交换目录相互包含。")
            return True
        except (OSError, ValueError, RuntimeError) as e:
            messagebox.showwarning("检查文献库位置", str(e), parent=self.root)
            return False

    def allow_local(self):
        if self.closing or not self.allow_library(self.local.root):
            return False
        b = self.bridge
        if b.worker is not None and b.path.get() and overlap(self.local.root, Path(b.path.get())):
            messagebox.showinfo(
                "目录正在使用",
                "文献桥正在使用同一目录。请先停止文献桥，或为本地获取选择独立目录。",
                parent=self.root,
            )
            return False
        return True

    def allow_bridge(self, config):
        if self.closing:
            return False
        try:
            if not self.allow_library(self.local.root):
                return False
            if (
                config["library"]
                and self.local.busy
                and overlap(self.local.root, Path(config["library"]))
            ):
                messagebox.showinfo(
                    "目录正在使用",
                    "本地任务还在使用这个目录。请等待当前任务完成后再启动文献桥。",
                    parent=self.root,
                )
                return False
            return True
        except (OSError, ValueError, RuntimeError) as e:
            messagebox.showwarning("检查目录", str(e), parent=self.root)
            return False

    def stage_input(self):
        self.stage(self.local.input.get("1.0", "end").splitlines())

    def stage_selected(self):
        row = self.local.current()
        if row:
            item = row.get("input", "")
            target = row.get("requested_target", row.get("target", ""))
            if target is None:
                messagebox.showwarning(
                    "核对指定附件",
                    "无法还原原始定位标记，请在输入框确认原链接后转交。",
                    parent=self.root,
                )
                return
            if target:
                doi = row.get("doi", "")
                article = (
                    "https://www.nature.com/articles/" + doi[8:]
                    if doi.startswith("10.1038/")
                    else item.partition("#")[0]
                )
                item = article + "#" + target
            elif not item.lower().startswith(("http://", "https://")):
                item = row.get("doi") or item
            self.stage([item])

    def stage(self, lines):
        b = self.bridge
        if b.role.get() != "client":
            messagebox.showinfo(
                "校内端", "请在文献桥的发起端转交。当前角色和输入保持不变。", parent=self.root
            )
            return
        try:
            request = bridge_inputs(lines)
            before = b.input.get("1.0", "end-1c").strip()
            merged = bridge_inputs(before.splitlines() + request)
        except ValueError as e:
            messagebox.showwarning("检查转交内容", str(e), parent=self.root)
            return
        b.input.delete("1.0", "end")
        b.input.insert("1.0", "\n".join(merged))
        self.show("bridge")
        b.activity.set(f"待提交 {len(merged)} 项。尚未发送，请核对内容，启动通道后点“提交任务”。")

    def scan_receipt(self):
        b = self.bridge
        row = b.rows.get(b.table.focus())
        if (
            b.role.get() != "client"
            or not row
            or row.get("stage") != "done"
            or row.get("issue")
            or row.get("risk")
            or row.get("item") == "ping"
        ):
            b.activity.set("请选中一条已收取表格的文献任务。")
            return
        if self.local.busy:
            b.activity.set("本地获取或筛查仍在运行，请等当前任务完成。")
            return
        task = dict(row)
        self.show("local")
        self.local.scan(lambda: received_tables(task))

    def open_campus_article(self, jid=None):
        """Only a button or explicit row activation opens a freshly validated permalink."""
        b, d = self.bridge, self.local
        if self.closing or b.role.get() != "campus":
            return
        row = b.rows.get(b.table.focus() if jid is None else jid)
        url = campus_url(row)
        if not url:
            message = "请选择一条有效的校内文献任务。"
        elif time.monotonic() - d.opened.get(url, -100) < 60:
            message = "刚打开过此页面，请在已有浏览器标签页中继续。"
        else:
            try:
                opened = webbrowser.open(url)
            except (OSError, webbrowser.Error):
                opened = False
            if opened:
                d.opened[url] = time.monotonic()
                message = "已打开原文网页。文献桥继续处理，无需重复提交。"
            else:
                message = "未能打开默认浏览器，请检查系统浏览器设置。"
        b.activity.set(message)
        d.campus_note.set(message)

    def handle_campus(self):
        b = self.bridge
        row = b.rows.get(b.table.focus())
        if b.role.get() != "campus" or not campus_url(row) or row.get("stage") != "done":
            b.activity.set("请先选择一条已处理的校内文献任务。")
            return
        if b.worker is not None or self.local.busy:
            b.activity.set("请先停止文献桥并等待本地任务结束，再手动导入或补充附件。")
            return
        try:
            item = row["item"]
            base = Path(row.get("local_root") or b.path.get()).resolve(strict=True)
            if not self.allow_library(base):
                return
            folder = folder_of(item)
            path = base / folder
            if (
                broken_link(path)
                or broken_link(path / "metadata.json")
                or path.resolve().parent != base
            ):
                raise ValueError("校内存档路径无效。")
            saved = record(path / "metadata.json")
            if (
                not isinstance(saved, dict)
                or saved.get("folder") != folder
                or saved.get("state") not in STATUS
                or saved.get("doi") != parse_input(item)[0]
            ):
                raise ValueError("原文献库缺少有效存档。请先在本地获取中核对该 DOI。")
            if self.local.results and self.local.root.resolve() != base:
                if not messagebox.askokcancel(
                    "切换文献库",
                    "将显示所选校内文献库，当前结果仍保存在原目录。继续吗？",
                    parent=self.root,
                ):
                    return
            d = self.local
            if d.root.resolve() != base:
                d.root = base
                d.reset()
                d.update_path()
            saved["input"] = item
            saved["article"] = campus_url(row)
            saved["requested_target"] = item.partition("#")[2]
            saved.setdefault("reason", "")
            key = next(
                (
                    k
                    for k, r in d.results.items()
                    if r.get("folder") == folder
                    and r.get("requested_target", r.get("target", "")) == saved["requested_target"]
                ),
                None,
            )
            d.show_campus(False)
            d.add(saved, key=key)
            key = key or d.table.get_children()[-1]
            d.table.focus(key)
            d.table.selection_set(key)
            d.table.see(key)
            d.detail()
            self.show("local")
            b.activity.set("处理完成后请重新启动，再选择原任务补发。")
        except (OSError, ValueError, TypeError, KeyError) as exc:
            messagebox.showerror("无法打开校内存档", str(exc), parent=self.root)

    def close(self):
        if self.closing:
            return
        if self.updates and self.updates.running == "download":
            self.updates.close()
            return
        self.remember()
        self.closing = True
        if self.local.busy:
            self.local.cancel_task()
        if self.bridge.worker is not None:
            self.bridge.halt()
        self.finish()

    def finish(self):
        if self.local.busy or self.bridge.worker is not None:
            self.root.after(120, self.finish)
        else:
            self.root.destroy()


def smoke_test(root, desk, base):
    """Exercise both views and a file round trip without reading a real profile."""
    helper = tk.Toplevel(root)
    helper.withdraw()
    selftest(helper)
    win = tk.Toplevel(root)
    win.withdraw()
    app = Workspace(win, desk, home=base / "profile", library=base / "library", updates=False)
    app.local.input.insert("1.0", "10.1234/example")
    app.stage_input()
    win.update()
    if (
        app.page != "bridge"
        or app.bridge.input.get("1.0", "end-1c") != "10.1234/example"
        or not app.bridge.tasks.empty()
    ):
        raise RuntimeError("transfer preview")
    app.show("local")
    if app.local.input.get("1.0", "end-1c") != "10.1234/example":
        raise RuntimeError("local view")
