"""One desktop, with independent local collection and paired transfer queues."""

import sys
import time
import tkinter as tk
import webbrowser
from pathlib import Path
from tkinter import messagebox, ttk

from acquisition.collector import LIB, STATUS, write_json
from acquisition.collector import record as read_record
from acquisition.sources import parse_input
from bridge.cli import app_folder
from bridge.connections import MAX_ACTIVE, ConnectionStore, connection_limit_reached
from bridge.core import folder_of
from bridge.wire import broken_link
from ui.handoff import bridge_inputs, campus_url, overlap, received_tables
from ui.link_desktop import SignalBars, Window, selftest
from ui.log_panel import LogPanel
from ui.update_ui import UpdatePanel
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
        self.saved = read_record(self.profile) if not broken_link(self.profile) else {}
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
        self.frames = {k: tk.Frame(root, bg=PAPER) for k in ("local", "bridge", "links")}
        for panel in self.frames.values():
            panel.grid(row=1, column=0, sticky="nsew")
        self.local = desk(self.frames["local"], self.explicit_library or library, workspace=self)
        self.connection_store = ConnectionStore(self.home)
        self.connection_records = self.connection_store.list()
        self.bridge_windows = {}
        self.bridge_frames = {}
        self.window_records = {}
        self.bridge = None
        self._bridge_traces = []
        self.bridge_status = tk.StringVar(value="未启动")
        self.bridge_quality = tk.StringVar(value="0|离线|等待启动")
        bar = tk.Frame(self.frames["bridge"], bg=PAPER)
        bar.pack(fill="x", padx=18, pady=(10, 0))
        tk.Label(
            bar,
            text="当前连接",
            bg=PAPER,
            fg=NAVY,
            font=("Microsoft YaHei UI", 10, "bold"),
        ).pack(side="left")
        self.bridge_choice = tk.StringVar()
        self.bridge_selector = ttk.Combobox(
            bar, textvariable=self.bridge_choice, state="readonly", width=32
        )
        self.bridge_selector.pack(side="left", padx=8)
        self.bridge_selector.bind("<<ComboboxSelected>>", self._bridge_selected)
        ttk.Button(bar, text="连接管理", command=lambda: self.show("links")).pack(
            side="left", padx=4
        )
        self.bridge_container = tk.Frame(self.frames["bridge"], bg=PAPER)
        self.bridge_container.pack(fill="both", expand=True)
        self.bridge_container.grid_columnconfigure(0, weight=1)
        self.bridge_container.grid_rowconfigure(0, weight=1)
        for item in self.connection_records:
            self._create_bridge_window(item)
        wanted = self.saved.get("connection")
        chosen = next((item for item in self.connection_records if item.key == wanted), None)
        self._set_active_bridge((chosen or self.connection_records[0]).key, remember=False)
        # A returning campus user can inspect the same library without reconfiguring the bridge.
        if not self.explicit_library and self.bridge.role.get() == "campus":
            campus = _clean_path(self.bridge.path.get())
            if campus and self.allowed_path(campus):
                self.local.root = campus
                self.local.update_path()
        self._build_connections_page()
        tk.Label(head, text="PaperBridge", font=("Segoe UI", 17, "bold"), fg="white", bg=NAVY).pack(
            side="left"
        )
        tk.Label(head, text=VERSION, fg="#B2CDD3", bg=NAVY, font=("Segoe UI", 10)).pack(
            side="left", padx=(8, 22)
        )
        self.nav = {}
        for k, label in [("local", "本地获取"), ("bridge", "文献桥"), ("links", "连接管理")]:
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
            ("文献桥", self.bridge_status, "#91E2CF"),
        ]:
            line = tk.Frame(signals, bg=NAVY)
            line.pack(fill="x")
            if label == "文献桥":
                self.bridge_signal = SignalBars(line, self.bridge_quality, bg=NAVY)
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
        self.show(first if first in self.frames else "local", save=False)
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.bind("<Control-Return>", self.shortcut)
        root.bind("<Control-Key-1>", lambda _: self.show("local"))
        root.bind("<Control-Key-2>", lambda _: self.show("bridge"))
        root.bind("<Control-Key-3>", lambda _: self.show("links"))
        root.bind("<Control-l>", lambda _: self.show_logs())

    def _create_bridge_window(self, record):
        frame = tk.Frame(self.bridge_container, bg=PAPER)
        frame.grid(row=0, column=0, sticky="nsew")
        window = Window(frame, record.home, workspace=self)
        window.record_key = record.key
        self.bridge_windows[record.key] = window
        self.bridge_frames[record.key] = frame
        self.window_records[window] = record
        if (
            not record.legacy
            and not (record.home / "settings.json").exists()
        ):
            role = record.role if record.role in MAX_ACTIVE else "client"
            window.role.set(role)
            window.switch()
            window.local[role] = str(self.local.root)
            window.path.set(str(self.local.root))
        return window

    def _refresh_bridge_selector(self):
        labels = [record.label for record in self.connection_records]
        self.bridge_selector.configure(values=labels)
        for index, record in enumerate(self.connection_records):
            if record.key == getattr(self, "active_connection_key", ""):
                self.bridge_selector.current(index)
                self.bridge_choice.set(labels[index])
                break

    def _bridge_selected(self, _event=None):
        index = self.bridge_selector.current()
        if 0 <= index < len(self.connection_records):
            self._set_active_bridge(self.connection_records[index].key)
            self.show("bridge")

    def _set_active_bridge(self, key, *, remember=True):
        window = self.bridge_windows.get(key)
        if window is None:
            return
        for var, trace in self._bridge_traces:
            try:
                var.trace_remove("write", trace)
            except tk.TclError:
                pass
        self._bridge_traces = []
        self.bridge = window
        self.active_connection_key = key
        self.bridge_status.set(window.status.get())
        self.bridge_quality.set(window.quality.get())

        def mirror(*_):
            self.bridge_status.set(window.status.get())
            self.bridge_quality.set(window.quality.get())

        self._bridge_traces = [
            (window.status, window.status.trace_add("write", mirror)),
            (window.quality, window.quality.trace_add("write", mirror)),
        ]
        window.w.tkraise()
        self._refresh_bridge_selector()
        self.local.sync_campus(
            window.rows.values() if window.role.get() == "campus" else ()
        )
        if remember:
            self.remember()

    def is_active_bridge(self, window):
        return getattr(self, "bridge", None) is window

    def connection_saved(self, window, config):
        record = self.window_records.get(window)
        if record is not None:
            self.connection_store.update_role(record, config["role"])
        self._refresh_connections(schedule=False)

    def retry_elsewhere(self, source):
        if self.closing or source.role.get() != "client":
            return
        row = source.rows.get(source.table.focus())
        if not row or row.get("item") == "ping":
            source.activity.set("请先选择一条论文任务，再尝试其他校内端。")
            return
        item = row["item"]
        candidates = []
        for record in self.connection_records:
            window = self.bridge_windows.get(record.key)
            if (
                window is not None
                and window is not source
                and window.role.get() == "client"
                and window.worker is not None
            ):
                candidates.append((record, window))
        if not candidates:
            messagebox.showinfo(
                "向其他校内端重试",
                "当前没有其他运行中的校内端连接。请先在“连接管理”启动另一个发起端连接。",
                parent=self.root,
            )
            return
        dialog = tk.Toplevel(self.root)
        dialog.title("向其他校内端重试")
        dialog.transient(self.root)
        dialog.resizable(False, False)
        dialog.configure(bg=PAPER)
        body = ttk.Frame(dialog, padding=20)
        body.pack()
        source_record = self.window_records.get(source)
        source_label = source_record.label if source_record is not None else "当前连接"
        ttk.Label(
            body,
            text="把这条论文提交到另一个已运行的校内端，原任务不会取消。",
            font=("Microsoft YaHei UI", 10, "bold"),
        ).pack(anchor="w")
        ttk.Label(body, text=item, foreground="#526878", wraplength=520).pack(
            anchor="w", pady=(6, 10)
        )
        target = tk.StringVar(value=candidates[0][0].key)
        for record, window in candidates:
            ttk.Radiobutton(
                body,
                text=record.label,
                variable=target,
                value=record.key,
            ).pack(anchor="w", pady=2)
        ttk.Label(
            body,
            text=(
                "A 校（"
                + source_label
                + "）只负责原来的任务；B 校是否订阅、能否取得全文，要看它的本机环境和资源权限。"
            ),
            foreground="#526878",
            wraplength=520,
        ).pack(anchor="w", pady=(8, 0))

        def query():
            chosen_key = target.get()
            chosen = next(
                (
                    (record, window)
                    for record, window in candidates
                    if record.key == chosen_key
                ),
                None,
            )
            if chosen is None or chosen[1].worker is None:
                messagebox.showinfo(
                    "向其他校内端重试",
                    "这个连接当前没有运行，请先在“连接管理”启动它。",
                    parent=dialog,
                )
                return
            if not chosen[1].submit_external([item]):
                messagebox.showinfo(
                    "向其他校内端重试",
                    "这个连接当前没有运行，请先在“连接管理”启动它。",
                    parent=dialog,
                )
                return
            dialog.destroy()
            self._set_active_bridge(chosen_key)
            self.show("bridge")

        foot = ttk.Frame(body)
        foot.pack(fill="x", pady=(14, 0))
        ttk.Button(foot, text="取消", command=dialog.destroy).pack(side="right")
        ttk.Button(foot, text="提交到所选校内端", style="Run.TButton", command=query).pack(
            side="right", padx=(0, 8)
        )
        dialog.grab_set()

    def _build_connections_page(self):
        page = self.frames["links"]
        page.columnconfigure(0, weight=1)
        page.rowconfigure(1, weight=1)
        top = tk.Frame(page, bg=PAPER)
        top.grid(row=0, column=0, sticky="ew", padx=22, pady=(18, 8))
        tk.Label(
            top,
            text="连接管理",
            bg=PAPER,
            fg=NAVY,
            font=("Microsoft YaHei UI", 15, "bold"),
        ).pack(side="left")
        self.connection_summary = tk.StringVar()
        tk.Label(
            top,
            textvariable=self.connection_summary,
            bg=PAPER,
            fg=TEAL,
            font=("Microsoft YaHei UI", 10, "bold"),
        ).pack(side="right")
        body = ttk.Frame(page, padding=(22, 0, 22, 14))
        body.grid(row=1, column=0, sticky="nsew")
        body.columnconfigure(0, weight=1)
        body.rowconfigure(0, weight=1)
        self.connection_table = ttk.Treeview(
            body,
            columns=("name", "role", "key", "state", "link", "tasks"),
            show="headings",
            selectmode="browse",
            height=8,
        )
        for key, title, width in [
            ("name", "连接名称", 190),
            ("role", "本机角色", 105),
            ("key", "密钥", 90),
            ("state", "状态", 110),
            ("link", "链路", 190),
            ("tasks", "任务", 70),
        ]:
            self.connection_table.heading(key, text=title, anchor="w")
            self.connection_table.column(
                key,
                width=width,
                stretch=key in ("name", "link"),
                minwidth=60,
            )
        self.connection_table.tag_configure("current", background="#E1F0ED")
        scroll = ttk.Scrollbar(
            body, orient="vertical", command=self.connection_table.yview
        )
        self.connection_table.configure(yscrollcommand=scroll.set)
        self.connection_table.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")
        self.connection_table.bind(
            "<Double-1>", lambda _event: self.open_selected_connection()
        )
        buttons = ttk.Frame(body)
        buttons.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(10, 0))
        ttk.Button(buttons, text="添加连接", command=self.add_connection).pack(
            side="left"
        )
        ttk.Button(
            buttons, text="打开连接", command=self.open_selected_connection
        ).pack(side="left", padx=(6, 0))
        ttk.Button(
            buttons, text="启动所选", command=self.start_selected_connection
        ).pack(side="left", padx=(6, 0))
        ttk.Button(
            buttons, text="停止所选", command=self.stop_selected_connection
        ).pack(side="left", padx=(6, 0))
        ttk.Button(
            buttons, text="移除连接", command=self.remove_selected_connection
        ).pack(side="left", padx=(6, 0))
        ttk.Label(
            body,
            text=(
                "每个连接使用独立的本机同步身份与密钥。校内端可保存多个发起端密钥，"
                "但同时最多运行 10 个连接；发起端最多同时连接 5 个校内端。"
                "停止一个连接不会删除它的密钥。"
            ),
            foreground="#526878",
            wraplength=850,
        ).grid(row=2, column=0, columnspan=2, sticky="w", pady=(10, 0))
        self.root.after(300, self._refresh_connections)

    def _running_counts(self):
        counts = {"client": 0, "campus": 0}
        for window in self.bridge_windows.values():
            if window.worker is not None:
                role = window.role.get()
                if role in counts:
                    counts[role] += 1
        return counts

    def _refresh_connections(self, schedule=True):
        if not hasattr(self, "connection_table"):
            return
        counts = self._running_counts()
        self.connection_summary.set(
            "同时运行：发起端 "
            + str(counts["client"])
            + "/"
            + str(MAX_ACTIVE["client"])
            + "  ·  校内端 "
            + str(counts["campus"])
            + "/"
            + str(MAX_ACTIVE["campus"])
        )
        keys = {record.key for record in self.connection_records}
        for iid in list(self.connection_table.get_children()):
            if iid not in keys:
                self.connection_table.delete(iid)
        for record in self.connection_records:
            window = self.bridge_windows.get(record.key)
            if window is None:
                continue
            quality = window.quality.get().split("|", 2)
            visible_quality = " · ".join(quality[1:]) if len(quality) == 3 else ""
            values = (
                record.label,
                "发起端" if window.role.get() == "client" else "校内端",
                "已预置" if window.code.get().strip() else "未设置",
                "运行中" if window.worker is not None else window.status.get(),
                visible_quality,
                str(len(window.rows)),
            )
            tags = ("current",) if record.key == self.active_connection_key else ()
            if self.connection_table.exists(record.key):
                self.connection_table.item(record.key, values=values, tags=tags)
            else:
                self.connection_table.insert(
                    "", "end", iid=record.key, values=values, tags=tags
                )
        if schedule:
            self.root.after(700, self._refresh_connections)

    def _selected_connection(self):
        selection = self.connection_table.selection()
        if not selection:
            messagebox.showinfo("连接管理", "请先选择一个连接。", parent=self.root)
            return None
        key = selection[0]
        record = next(
            (item for item in self.connection_records if item.key == key), None
        )
        window = self.bridge_windows.get(key)
        if record is None or window is None:
            messagebox.showinfo("连接管理", "这个连接已不存在。", parent=self.root)
            return None
        return record, window

    def add_connection(self):
        dialog = tk.Toplevel(self.root)
        dialog.title("添加连接")
        dialog.transient(self.root)
        dialog.resizable(False, False)
        dialog.configure(bg=PAPER)
        body = ttk.Frame(dialog, padding=20)
        body.pack()
        ttk.Label(body, text="连接名称", font=("Microsoft YaHei UI", 10, "bold")).grid(
            row=0, column=0, sticky="w"
        )
        name = tk.StringVar(value="新连接")
        entry = ttk.Entry(body, textvariable=name, width=36)
        entry.grid(row=0, column=1, sticky="ew", padx=(10, 0), pady=4)
        ttk.Label(body, text="本机角色", font=("Microsoft YaHei UI", 10, "bold")).grid(
            row=1, column=0, sticky="w"
        )
        role = tk.StringVar(
            value=self.bridge.role.get() if self.bridge is not None else "client"
        )
        role_box = ttk.Frame(body)
        role_box.grid(row=1, column=1, sticky="w", padx=(10, 0), pady=4)
        ttk.Radiobutton(
            role_box,
            text="发起端",
            variable=role,
            value="client",
        ).pack(side="left")
        ttk.Radiobutton(
            role_box,
            text="校内端",
            variable=role,
            value="campus",
        ).pack(side="left", padx=(14, 0))
        ttk.Label(
            body,
            text="新连接先保存为独立的连接档案；打开后填写密钥和对方设备 ID，再保存配置。",
            foreground="#526878",
            wraplength=420,
        ).grid(row=2, column=0, columnspan=2, sticky="w", pady=(10, 0))

        def create():
            label = name.get().strip()
            if not label:
                messagebox.showinfo("添加连接", "请输入连接名称。", parent=dialog)
                return
            try:
                record = self.connection_store.add(label, role.get())
            except (OSError, ValueError, RuntimeError) as exc:
                messagebox.showerror("添加连接", str(exc), parent=dialog)
                return
            self.connection_records.append(record)
            try:
                self._create_bridge_window(record)
            except Exception as exc:  # noqa: BLE001 - show the failure before losing the record
                self.connection_records.remove(record)
                try:
                    self.connection_store.remove(record)
                except (OSError, ValueError, RuntimeError):
                    pass
                messagebox.showerror("添加连接", str(exc), parent=dialog)
                return
            self._refresh_bridge_selector()
            self._refresh_connections(schedule=False)
            self._set_active_bridge(record.key)
            dialog.destroy()
            self.show("bridge")

        foot = ttk.Frame(body)
        foot.grid(row=3, column=0, columnspan=2, sticky="e", pady=(16, 0))
        ttk.Button(foot, text="取消", command=dialog.destroy).pack(side="right")
        ttk.Button(foot, text="创建", style="Run.TButton", command=create).pack(
            side="right", padx=(0, 8)
        )
        dialog.grab_set()
        entry.focus_set()

    def open_selected_connection(self):
        chosen = self._selected_connection()
        if chosen is None:
            return
        record, _window = chosen
        self._set_active_bridge(record.key)
        self.show("bridge")

    def start_selected_connection(self):
        chosen = self._selected_connection()
        if chosen is None:
            return
        _record, window = chosen
        if window.worker is None:
            window.start()

    def stop_selected_connection(self):
        chosen = self._selected_connection()
        if chosen is None:
            return
        _record, window = chosen
        if window.worker is not None:
            window.halt()

    def remove_selected_connection(self):
        chosen = self._selected_connection()
        if chosen is None:
            return
        record, window = chosen
        if record.legacy:
            messagebox.showinfo(
                "移除连接", "默认连接保留现有配对，不能移除。", parent=self.root
            )
            return
        if window.worker is not None:
            messagebox.showinfo(
                "移除连接", "请先停止这个连接，再移除。", parent=self.root
            )
            return
        if not messagebox.askyesno(
            "移除连接",
            "将删除这个连接的密钥和本机同步配置。交换目录和文献数据不会自动删除。继续吗？",
            parent=self.root,
        ):
            return
        try:
            self.connection_store.remove(record)
        except (OSError, ValueError, RuntimeError) as exc:
            messagebox.showerror("移除连接", str(exc), parent=self.root)
            return
        if record.key == self.active_connection_key:
            self._set_active_bridge("default")
        window.dispose()
        self.bridge_windows.pop(record.key, None)
        self.bridge_frames.pop(record.key, None)
        self.window_records.pop(window, None)
        self.connection_records = [
            item for item in self.connection_records if item.key != record.key
        ]
        self._refresh_bridge_selector()
        self._refresh_connections(schedule=False)

    def mark_warning(self):
        self.log_button.configure(text="⚠ 警告与日志", bg="#92440F", fg="white")

    def show_logs(self):
        def roots():
            yield self.home
            yield self.local.root
            for window in self.bridge_windows.values():
                yield window.home
                path = _clean_path(window.path.get())
                if path and window.role.get() == "campus" and window.worker:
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
            or any(window.worker is not None for window in self.bridge_windows.values())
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
        elif page == "links":
            if hasattr(self, "connection_table"):
                self.connection_table.focus_set()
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
        if getattr(self, "active_connection_key", "default") != "default":
            settings["connection"] = self.active_connection_key
        if settings != self.saved:
            try:
                write_json(self.profile, settings)
                self.saved = settings
            except OSError:
                self.local.say("未能保存当前页面与本地文献库路径。")

    def allowed_path(self, library):
        exchanges = [
            window.box.get().strip() for window in self.bridge_windows.values()
        ]
        return not (
            overlap(library, self.home)
            or any(exchange and overlap(library, Path(exchange)) for exchange in exchanges)
        )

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
        for window in self.bridge_windows.values():
            if (
                window.worker is not None
                and window.path.get()
                and overlap(self.local.root, Path(window.path.get()))
            ):
                messagebox.showinfo(
                    "目录正在使用",
                    "文献桥正在使用同一目录。请先停止文献桥，或为本地获取选择独立目录。",
                    parent=self.root,
                )
                return False
        return True

    def allow_bridge(self, config, window=None):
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
            if window is not None:
                role = config.get("role")
                if connection_limit_reached(
                    self.bridge_windows.values(), role, window
                ):
                    message = (
                        "发起端最多同时连接 5 个校内端。"
                        if role == "client"
                        else "校内端最多同时接受 10 个发起端连接。"
                    )
                    messagebox.showinfo(
                        "连接数已达上限",
                        message + "请先停止一个连接。",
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
            saved = read_record(path / "metadata.json")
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
        for window in self.bridge_windows.values():
            if window.worker is not None:
                window.halt()
        self.finish()

    def finish(self):
        if self.local.busy or any(
            window.worker is not None for window in self.bridge_windows.values()
        ):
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
