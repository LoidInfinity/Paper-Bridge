"""PaperBridge Link · two-role Windows desktop."""

import os
import queue
import sys
import tempfile
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from acquisition.collector import save, sha
from bridge.cli import configure, connect, settings
from bridge.core import folder_of
from bridge.key import new_code
from bridge.sync import Service, exchange_for, identity
from bridge.view import (
    detail_text,
    duration,
    elapsed,
    file_count,
    phase,
    summary_text,
    tone,
    transfer_label,
)
from bridge.wire import broken_link
from safety import diagnostics
from version import VERSION

NAVY = "#173448"
TEAL = "#00695F"
PAPER = "#F3F7F9"
MUTED = "#496475"


class SignalBars(tk.Canvas):
    """Four-bar link indicator; quality is a StringVar formatted as bars|label|detail."""

    INACTIVE = "#4A6475"
    ACTIVE = {4: "#68D8B7", 3: "#AFD977", 2: "#E7C65D", 1: "#E99B59"}

    def __init__(self, parent, quality, **kwargs):
        super().__init__(
            parent, width=34, height=21, highlightthickness=0, bd=0, **kwargs
        )
        self._quality = quality
        self._tip = None
        self._tip_text = ""
        self.level = 0
        self.label = ""
        self.detail = ""
        self._bars = []
        for index in range(4):
            left = 3 + index * 7
            height = 5 + index * 3
            self._bars.append(
                self.create_rectangle(
                    left,
                    18 - height,
                    left + 4,
                    18,
                    fill=self.INACTIVE,
                    width=0,
                )
            )
        self._trace = self._quality.trace_add("write", self._refresh)
        self.bind("<Enter>", self._show_tip, add="+")
        self.bind("<Leave>", self._hide_tip, add="+")
        self.bind("<Destroy>", self._destroy, add="+")
        self._refresh()

    def _parse(self):
        parts = self._quality.get().split("|", 2)
        try:
            level = max(0, min(4, int(parts[0])))
        except (IndexError, ValueError):
            level = 0
        label = parts[1] if len(parts) > 1 else "未知"
        detail = parts[2] if len(parts) > 2 else ""
        return level, label, detail

    def _refresh(self, *_):
        self.level, self.label, self.detail = self._parse()
        color = self.ACTIVE.get(self.level, self.INACTIVE)
        for index, item in enumerate(self._bars):
            self.itemconfigure(
                item, fill=color if index < self.level else self.INACTIVE
            )
        self._tip_text = "链路：" + self.label
        if self.detail:
            self._tip_text += " · " + self.detail

    def _show_tip(self, _event=None):
        self._hide_tip()
        if not self._tip_text:
            return
        self._tip = tk.Toplevel(self)
        self._tip.wm_overrideredirect(True)
        self._tip.wm_attributes("-topmost", True)
        x = self.winfo_rootx() + 4
        y = self.winfo_rooty() + self.winfo_height() + 5
        self._tip.wm_geometry(f"+{x}+{y}")
        tk.Label(
            self._tip,
            text=self._tip_text,
            bg=PAPER,
            fg=NAVY,
            relief="solid",
            borderwidth=1,
            padx=6,
            pady=3,
        ).pack()

    def _hide_tip(self, _event=None):
        if self._tip is not None:
            try:
                self._tip.destroy()
            except tk.TclError:
                pass
            self._tip = None

    def _destroy(self, event=None):
        if event is not None and event.widget is not self:
            return
        self._hide_tip()
        try:
            self._quality.trace_remove("write", self._trace)
        except (tk.TclError, ValueError):
            pass


class Window:
    def __init__(self, w, home, *, workspace=None):
        self.workspace = workspace
        self.w = w
        self.home = home
        self.worker = None
        self.stop = threading.Event()
        self.mail = queue.Queue()
        self.tasks = queue.Queue()
        self.closing = False
        self.after_id = None
        self.rows = {}
        self.last_detail = ""
        self.search = tk.StringVar()
        self.mode = tk.StringVar(value="全部任务")
        self.count = tk.StringVar()
        self.role = tk.StringVar(value="client")
        self.box = tk.StringVar()
        self.path = tk.StringVar()
        self.code = tk.StringVar()
        self.share = tk.BooleanVar(value=True)
        self.peer = ""
        self.oa = tk.BooleanVar()
        self.status = tk.StringVar(value="未启动")
        self.quality = tk.StringVar(value="0|离线|等待启动")
        self.activity = tk.StringVar(
            value="没有共享盘时，两台电脑分别点击“双机配对”。已有私有共享盘时可直接选交换目录。"
        )
        self.local = {}
        try:
            cfg = settings(home)
            if cfg:
                self.role.set(cfg["role"])
                self.peer = cfg.get("peer", "")
                self.box.set(cfg["exchange"])
                self.local[cfg["role"]] = cfg["library"]
                self.code.set(cfg["code"])
                if cfg["role"] == "campus":
                    self.share.set(cfg["share"])
                self.oa.set(cfg["oa"])
        except (OSError, ValueError, RuntimeError, KeyError):
            self.activity.set("本机未能读取原配对信息，请重新填写并保存。")
        if workspace is None:
            w.title(f"PaperBridge Link {VERSION}   /   校内文献桥")
            w.geometry("1090x790")
            w.minsize(900, 675)
            w.configure(bg=PAPER)
            w.option_add("*Font", ("Microsoft YaHei UI", 10))
            style = ttk.Style()
            style.theme_use("clam")
            style.configure(".", background=PAPER, foreground=NAVY, font=("Microsoft YaHei UI", 10))
            style.configure("TButton", background="#FFFFFF", padding=(10, 5))
            style.configure("Run.TButton", background=TEAL, foreground="white")
            style.map("Run.TButton", background=[("disabled", "#ADBFBC"), ("active", "#005A51")])
            style.configure("Treeview", background="white", fieldbackground="white", rowheight=32)
            style.configure("Treeview.Heading", background="#E1EBEF", padding=6)
            style.map(
                "Treeview", background=[("selected", "#CDEBE4")], foreground=[("selected", NAVY)]
            )
            head = tk.Frame(w, bg=NAVY, padx=22, pady=12)
            head.pack(fill="x")
            tk.Label(
                head,
                text="PaperBridge   /   Link",
                font=("Segoe UI", 18, "bold"),
                bg=NAVY,
                fg="white",
            ).pack(side="left")
            tk.Label(head, text="   " + VERSION, bg=NAVY, fg="#BFD5DF", font=("Segoe UI", 10)).pack(
                side="left"
            )
            self.signal = SignalBars(head, self.quality, bg=NAVY)
            self.signal.pack(side="right", padx=(8, 0))
            tk.Label(head, textvariable=self.status, bg=NAVY, fg="#AFEADC").pack(side="right")
        body = ttk.Frame(w, padding=(22, 12))
        body.pack(fill="both", expand=True)
        body.columnconfigure(0, weight=1)
        body.rowconfigure(4, weight=1)

        def row(i):
            f = ttk.Frame(body)
            f.grid(row=i, column=0, sticky="ew", pady=4)
            return f

        bar = row(0)
        ttk.Label(bar, text="本机角色  ", font=("Microsoft YaHei UI", 11, "bold")).pack(side="left")
        self.control = []
        for label, code in [
            ("发起端  ·  提交与收件", "client"),
            ("校内端  ·  获取与回传", "campus"),
        ]:
            b = ttk.Radiobutton(
                bar, text=label, variable=self.role, value=code, command=self.switch
            )
            b.pack(side="left", padx=9)
            self.control.append(b)
        self.toggle = ttk.Button(bar, text="保存并启动", style="Run.TButton", command=self.start)
        self.toggle.pack(side="right")
        self.save = ttk.Button(bar, text="保存配置", command=self.save_settings)
        self.save.pack(side="right", padx=8)
        self.control.append(self.save)
        self.pair = ttk.Button(bar, text="双机配对", command=self.pair_dialog)
        self.pair.pack(side="right", padx=8)
        self.control.append(self.pair)
        if workspace:
            self.elsewhere = ttk.Button(
                bar, text="向其他校内端重试", command=self.retry_elsewhere
            )
            self.elsewhere.pack(side="right", padx=8)
        self.panel_toggle = ttk.Button(bar, text="收起配置", command=self.toggle_panel)
        self.panel_toggle.pack(side="right", padx=(4, 0))
        self.collapsed = False
        self.panel = row(1)
        self.panel.columnconfigure(1, weight=1)
        self.local_label = ttk.Label(self.panel)
        for n, (label, var) in enumerate(
            [("交换目录", self.box), ("", self.path), ("配对码", self.code)]
        ):
            tag = ttk.Label(self.panel, text=label) if label else self.local_label
            tag.grid(row=n, column=0, sticky="w", padx=(0, 15), pady=5)
            e = ttk.Entry(self.panel, textvariable=var, show="*" if n == 2 else "")
            e.grid(row=n, column=1, sticky="ew", ipady=3, pady=3)
            self.control.append(e)
            if n == 0:
                self.exchange_entry = e
            if n != 2:
                b = ttk.Button(self.panel, text="浏览…", command=lambda v=var: self.choose(v))
                if n == 0:
                    self.exchange_button = b
                b.grid(row=n, column=2, columnspan=2, sticky="ew", padx=(8, 0))
                self.control.append(b)
            else:
                self.entry = e
                self.generate = ttk.Button(self.panel, text="生成", command=self.generate_code)
                self.generate.grid(row=n, column=2, padx=6)
                self.control.append(self.generate)
                self.reveal = ttk.Button(self.panel, text="显示", command=self.show_code)
                self.reveal.grid(row=n, column=3)
        self.note = ttk.Label(self.panel, foreground=MUTED, wraplength=805)
        self.note.grid(row=3, column=0, columnspan=4, sticky="w", pady=4)
        self.client = row(2)
        self.client.columnconfigure(0, weight=1)
        self.input = tk.Text(
            self.client,
            height=2,
            relief="flat",
            font=("Consolas", 11),
            padx=8,
            pady=6,
            highlightthickness=1,
            highlightbackground="#C9D8DD",
        )
        self.input.grid(row=0, column=0, rowspan=2, sticky="nsew")
        self.ping = ttk.Button(self.client, text="测试连通", command=lambda: self.enqueue("ping"))
        self.ping.grid(row=0, column=1, sticky="ew", padx=(10, 0), pady=(0, 5))
        self.send = ttk.Button(
            self.client, text="提交任务", style="Run.TButton", command=lambda: self.enqueue("send")
        )
        self.send.grid(row=1, column=1, sticky="ew", padx=(10, 0))
        if workspace:
            self.screen_received = ttk.Button(
                self.client, text="筛查所选收件", command=workspace.scan_receipt
            )
            self.screen_received.grid(row=0, column=2, rowspan=2, padx=(8, 0), sticky="nsew")
        self.campus = row(2)
        for text, flag in [
            ("允许回传已授权的 PDF、附件和源数据", self.share),
            ("同时查询开放版本", self.oa),
        ]:
            c = ttk.Checkbutton(self.campus, text=text, variable=flag)
            c.pack(side="left", padx=(0, 16))
            self.control.append(c)
        self.again = ttk.Button(
            self.campus, text="补发所选结果", command=lambda: self.enqueue("again")
        )
        self.again.pack(side="right")
        if workspace:
            ttk.Button(self.campus, text="本地处理所选", command=workspace.handle_campus).pack(
                side="right", padx=5
            )
            self.article_button = ttk.Button(
                self.campus, text="打开原文网页", command=workspace.open_campus_article
            )
            self.article_button.pack(side="right")
        tools = row(3)
        ttk.Label(tools, textvariable=self.count, font=("Microsoft YaHei UI", 10, "bold")).pack(
            side="left"
        )
        self.filter = ttk.Combobox(
            tools,
            textvariable=self.mode,
            state="readonly",
            values=("全部任务", "进行中", "需处理", "安全拦截", "已取得", "连通测试"),
            width=10,
        )
        self.filter.pack(side="left", padx=8)
        ttk.Label(tools, text="检索").pack(side="left")
        ttk.Entry(tools, textvariable=self.search, width=18).pack(side="left", padx=5, ipady=3)
        self.refresh = ttk.Button(tools, text="立即检查", command=lambda: self.enqueue("tick"))
        self.refresh.pack(side="right")
        ttk.Button(tools, text="打开目录", command=self.open_folder).pack(side="right", padx=5)
        ttk.Button(tools, text="复制诊断", command=self.copy_diagnostic).pack(side="right")
        paned = ttk.Panedwindow(body, orient="vertical")
        paned.grid(row=4, column=0, sticky="nsew", pady=4)
        grid = ttk.Frame(paned)
        paned.add(grid, weight=3)
        self.table = ttk.Treeview(
            grid,
            columns=("time", "item", "phase", "transfer", "duration", "result"),
            show="headings",
            height=5,
            selectmode="browse",
        )
        for k, t, n in [
            ("time", "提交时间", 110),
            ("item", "论文 / 指定附件", 245),
            ("phase", "传输状态", 110),
            ("transfer", "文件进度", 149),
            ("duration", "耗时", 96),
            ("result", "获取结果", 265),
        ]:
            self.table.heading(k, text=t, anchor="w")
            self.table.column(k, width=n, stretch=k in ("item", "result"), minwidth=82)
        for tag, color in (("ok", TEAL), ("attention", "#9A4816"), ("active", "#1A548A")):
            self.table.tag_configure(tag, foreground=color)
        v = ttk.Scrollbar(grid, orient="vertical", command=self.table.yview)
        h = ttk.Scrollbar(grid, orient="horizontal", command=self.table.xview)
        v.pack(side="right", fill="y")
        h.pack(side="bottom", fill="x")
        self.table.configure(yscrollcommand=v.set, xscrollcommand=h.set)
        self.table.pack(side="left", expand=True, fill="both")
        self.table.bind("<Double-1>", self.open_folder)
        self.table.bind("<<TreeviewSelect>>", self.detail)
        area = ttk.Frame(paned)
        paned.add(area, weight=2)
        ttk.Label(
            area, text="任务详情    /    正文来源、待处理原因及文件校验", foreground=MUTED
        ).pack(anchor="w", pady=(4, 3))
        self.details = tk.Text(
            area,
            wrap="word",
            height=5,
            bg="#FFFFFF",
            fg=NAVY,
            relief="flat",
            spacing3=3,
            padx=12,
            pady=7,
            state="disabled",
        )
        v2 = ttk.Scrollbar(area, orient="vertical", command=self.details.yview)
        v2.pack(side="right", fill="y")
        self.details.configure(yscrollcommand=v2.set)
        self.details.pack(fill="both", expand=True)
        ttk.Label(body, textvariable=self.activity, foreground=TEAL, wraplength=850).grid(
            row=5, column=0, sticky="w", pady=5
        )
        self.mode.trace_add("write", lambda *_: self.redraw())
        self.search.trace_add("write", lambda *_: self.redraw())
        self.previous = ""
        if workspace:
            self.local.setdefault("campus", str(workspace.local.root))
        self.switch()
        self.active(False)
        if workspace is None:
            w.protocol("WM_DELETE_WINDOW", self.close)
        self.after_id = w.after(180, self.poll)

    def toggle_panel(self):
        self.collapsed = not self.collapsed
        if self.collapsed:
            self.panel.grid_remove()
        else:
            self.panel.grid()
        self.panel_toggle.configure(text="展开配置" if self.collapsed else "收起配置")

    def switch(self):
        if self.previous:
            self.local[self.previous] = self.path.get()
        self.previous = self.role.get()
        client = self.previous == "client"
        self.path.set(self.local.get(self.previous, str(self.home / "received") if client else ""))
        self.local_label.configure(text="本地收件" if client else "校内文献库")
        self.client.grid_remove()
        self.campus.grid_remove()
        (self.client if client else self.campus).grid()
        self.note.configure(
            text=(
                "先在发起端生成一次配对码，通过单独的私密渠道给校内端。启动后先测试连通，再输入 DOI 或 Nature 指定附件链接，每行一条。"
                if client
                else "选择校内端的本地文献库，填入发起端配对码。取消文件回传后仅发清单。在同一库中手动导入前，请先停止文献桥。"
            )
        )
        self.table.delete(*self.table.get_children())
        self.populate([])
        self.generate.configure(state="normal" if client else "disabled")
        if hasattr(self, "elsewhere"):
            self.elsewhere.configure(
                state="normal" if client and self.worker is not None else "disabled"
            )

    def pair_dialog(self):
        try:
            own = identity(self.home)
        except Exception as exc:
            return messagebox.showerror("设备身份", str(exc))
        d = tk.Toplevel(self.w)
        d.title("双机配对  /  Syncthing")
        d.transient(self.w.winfo_toplevel())
        d.configure(bg=PAPER)
        d.resizable(False, False)
        body = ttk.Frame(d, padding=22)
        body.pack()
        ttk.Label(
            body, text="1    在另一台电脑中填入本机设备 ID", font=("Microsoft YaHei UI", 11, "bold")
        ).pack(anchor="w")
        own_var = tk.StringVar(value=own)
        first = ttk.Entry(
            body, textvariable=own_var, font=("Consolas", 11), width=67, state="readonly"
        )
        first.pack(fill="x", pady=8)

        def copy_id():
            d.clipboard_clear()
            d.clipboard_append(own)
            copy_button.configure(text="已复制设备 ID")

        copy_button = ttk.Button(body, text="复制本机 ID", command=copy_id)
        copy_button.pack(anchor="e")
        ttk.Label(body, text="2    粘贴对方设备 ID", font=("Microsoft YaHei UI", 11, "bold")).pack(
            anchor="w", pady=(10, 2)
        )
        remote = ttk.Entry(body, font=("Consolas", 11), width=67)
        remote.pack(fill="x", pady=6)
        remote.insert(0, self.peer)
        ttk.Label(
            body,
            wraplength=525,
            foreground=MUTED,
            text="两端互填，核对完整 ID。配对码在主界面由发起端生成，双方使用同一个。点击主界面的“保存并启动”后才会启动同步。",
        ).pack(anchor="w", pady=7)
        ttk.Label(
            body,
            wraplength=525,
            foreground=MUTED,
            text="仅同步专用加密目录。将使用 Syncthing 公共发现服务，直连失败时可经公共中继传输。请先确认学校允许使用。",
        ).pack(anchor="w", pady=7)

        def use():
            peer = remote.get().strip().upper()
            try:
                path = exchange_for(self.home, peer)
            except (OSError, ValueError) as exc:
                return messagebox.showerror("设备 ID", str(exc), parent=d)
            self.peer = peer
            self.box.set(str(path))
            self.active(False)
            self.activity.set("已选择双机同步。检查配对码和本地目录后点击“保存并启动”。")
            d.destroy()

        def reset():
            self.peer = ""
            self.box.set("")
            self.active(False)
            self.activity.set("请选择两端已经能访问的私有交换目录。")
            d.destroy()

        foot = ttk.Frame(body)
        foot.pack(fill="x", pady=(10, 0))
        ttk.Button(foot, text="改用已有共享盘", command=reset).pack(side="left")
        ttk.Button(foot, text="使用双机同步", command=use, style="Run.TButton").pack(side="right")
        d.grab_set()
        remote.focus_set()

    def choose(self, var):
        path = filedialog.askdirectory(mustexist=True)
        if path:
            var.set(path)

    def show_code(self):
        reveal = bool(self.entry.cget("show"))
        self.entry.configure(show="" if reveal else "*")
        self.reveal.configure(text="隐藏" if reveal else "显示")
        if reveal:
            self.entry.focus_set()
            self.entry.selection_range(0, "end")

    def generate_code(self):
        if self.code.get() and not messagebox.askyesno(
            "更换配对码", "换码后将切换到新通道，旧任务保留在原通道。继续吗？"
        ):
            return
        self.code.set(new_code())
        if self.entry.cget("show"):
            self.show_code()
        self.activity.set("请将完整 PB1 配对码安全交给校内端。不要放入交换目录或发在聊天里。")

    def active(self, on):
        for b in self.control:
            b.configure(state="disabled" if on else "normal")
        if self.role.get() == "campus":
            self.generate.configure(state="disabled")
        self.pair.configure(text="双机配对" if not self.peer else "配对设置")
        if self.peer:
            self.exchange_entry.configure(state="readonly")
            self.exchange_button.configure(state="disabled")
        for b in [self.ping, self.send, self.again, self.refresh]:
            b.configure(state="normal" if on else "disabled")
        self.toggle.configure(
            state="normal",
            text="停止" if on else "保存并启动",
            command=self.halt if on else self.start,
        )
        if hasattr(self, "elsewhere"):
            self.elsewhere.configure(
                state="normal" if on and self.role.get() == "client" else "disabled"
            )

    def start(self):
        cfg = self.config()
        if self.worker or (
            self.workspace and not self.workspace.allow_bridge(cfg, window=self)
        ):
            return
        if cfg["share"] and not messagebox.askyesno(
            "文件回传",
            "将自动回传本通道所请求论文的已核验正文和附件。请确认两端均由本人控制且许可允许传输。继续吗？",
        ):
            return
        if not self.entry.cget("show"):
            self.show_code()
        self.tasks = queue.Queue()
        self.stop.clear()
        # A new pairing may not share any of the previous channel's local task history.
        self.populate([])
        self.active(True)
        self.status.set("正在检查配置…")
        self.worker = threading.Thread(target=self.loop, args=(cfg,), daemon=True)
        self.worker.start()

    def config(self):
        return dict(
            role=self.role.get(),
            exchange=self.box.get().strip(),
            library=self.path.get().strip(),
            code=self.code.get().strip(),
            share=self.role.get() == "campus" and self.share.get(),
            oa=self.role.get() == "campus" and self.oa.get(),
            peer=self.peer,
        )

    def save_settings(self):
        cfg = self.config()
        if not cfg["exchange"] or not cfg["library"]:
            return messagebox.showinfo("保存配置", "请先选择交换目录和本地目录。", parent=self.w)
        try:
            self.home.mkdir(parents=True, exist_ok=True)
            configure(self.home, cfg)
        except (OSError, ValueError, RuntimeError) as exc:
            return messagebox.showerror("保存配置", str(exc), parent=self.w)
        if self.workspace:
            self.workspace.connection_saved(self, cfg)
        self.status.set("已保存配置")
        self.activity.set(
            "配置和密钥已保存；连接尚未启动。发起端可在稍后上线，校内端只需保留该密钥。"
        )
        return True

    def halt(self):
        self.stop.set()
        self.tasks.put(("stop", None))
        self.toggle.configure(state="disabled")
        self.status.set("正在停止…")

    def enqueue(self, kind):
        arg = None
        if kind == "send":
            arg = self.input.get("1.0", "end").splitlines()
        if kind == "again":
            jid = self.table.focus()
            if not jid or self.rows[jid]["item"] == "ping" or self.rows[jid]["stage"] != "done":
                return messagebox.showinfo("补发", "请选择一条已处理的论文。")
            if not messagebox.askokcancel(
                "补发所选结果",
                "只读取该论文的本地存档，不重新联网。若已勾选允许回传，将包含该论文手动导入的正文与附件。定向任务仍只取指定附件。确认补发吗？",
            ):
                return
            arg = jid
        self.tasks.put((kind, arg))
        self.activity.set("操作已排队，正在等待处理…")

    def retry_elsewhere(self):
        if self.workspace:
            self.workspace.retry_elsewhere(self)

    def submit_external(self, items):
        if self.worker is None:
            return False
        self.tasks.put(("send", items))
        self.activity.set("已排队：向本校内端查询同一文献。")
        return True

    def loop(self, cfg):
        log = lambda msg: self.mail.put(("log", msg))
        service = None
        role = cfg["role"]
        try:
            bridge = connect(
                self.home,
                cfg,
                stop=self.stop.is_set,
                log=log,
                changed=lambda row: self.mail.put(("update", row)),
            )
            if cfg.get("peer"):
                pending = Service(self.home, bridge.mail, cfg["peer"])
                pending.start()
                service = pending
            configure(self.home, cfg)
            diagnostics.emit(self.home, role, "started", code="sync")
            self.mail.put(
                ("started", bridge.mail.tag + (" · 正在连接" if service else " · 共享目录"))
            )
            if service:
                self.mail.put(("signal", {"bars": 0, "label": "离线", "detail": "正在连接"}))
            else:
                self.mail.put(("signal", {"bars": 0, "label": "无连接", "detail": "共享目录模式"}))
            kind, arg = "tick", None
            log("已启动。两端短编号应相同，收到“双向连通”才表明实际传输成功。")
            while not self.stop.is_set():
                if service:
                    state = service.overview()
                    self.mail.put(("connection", bridge.mail.tag + "   ·   " + state))
                    try:
                        quality = service.quality()
                    except RuntimeError:
                        quality = {"bars": 0, "label": "离线", "detail": "同步程序未运行"}
                    self.mail.put(("signal", quality))
                try:
                    if kind in ("ping", "send"):
                        ids = bridge.submit(arg)
                        log("任务已登记或已在队列中 · " + str(len(ids)) + " 项")
                    elif kind == "again":
                        bridge.resend(arg, manual=cfg["share"])
                    else:
                        self.mail.put(("rows", bridge.rows()))
                        bridge.tick()
                    self.mail.put(("rows", bridge.rows()))
                except (ValueError, RuntimeError, OSError) as exc:
                    diagnostics.emit(
                        self.home,
                        role,
                        "failed",
                        code=getattr(exc, "code", type(exc).__name__),
                        warning=True,
                    )
                    log("警告 · " + str(exc)[:180])
                try:
                    kind, arg = self.tasks.get(timeout=5)
                except queue.Empty:
                    kind, arg = "tick", None
        except Exception as exc:
            diagnostics.emit(self.home, role, "failed", code=type(exc).__name__, warning=True)
            self.mail.put(("error", str(exc)[:220]))
        finally:
            if service:
                try:
                    service.stop()
                except Exception:
                    log("未确认独立同步实例已停止，请检查任务管理器。")
            diagnostics.emit(self.home, role, "stopped", code="sync")
            self.mail.put(("stopped", None))

    def poll(self):
        changed = False
        while not self.mail.empty():
            kind, arg = self.mail.get()
            if kind in ("started", "connection"):
                if kind == "started" and not self.collapsed:
                    self.toggle_panel()
                self.status.set(
                    ("发起端" if self.role.get() == "client" else "校内端") + "运行中   /   " + arg
                )
            elif kind == "signal":
                if isinstance(arg, dict):
                    try:
                        bars = max(0, min(4, int(arg.get("bars", 0))))
                    except (TypeError, ValueError):
                        bars = 0
                    label = str(arg.get("label") or "未知")[:20]
                    detail = str(arg.get("detail") or "")[:80]
                    self.quality.set(f"{bars}|{label}|{detail}")
                else:
                    self.quality.set("0|离线|等待连接")
            elif kind == "log":
                self.activity.set(arg)
                if self.workspace and arg.startswith(("安全警告", "警告")):
                    self.workspace.mark_warning()
            elif kind == "update":
                self.rows[arg["id"]] = arg
                changed = True
            elif kind == "rows":
                self.rows = {j["id"]: j for j in arg}
                changed = True
            elif kind == "error":
                self.activity.set("未能运行 · " + arg)
                self.quality.set("0|离线|连接异常")
                if self.workspace:
                    self.workspace.mark_warning()
            elif kind == "stopped":
                self.worker = None
                self.active(False)
                self.status.set("已停止")
                self.quality.set("0|离线|已停止")
        if changed:
            self.refresh_tables()
        if self.closing and self.worker is None:
            self.w.destroy()
        else:
            self.after_id = self.w.after(180, self.poll)

    def dispose(self):
        self.closing = True
        if self.worker is not None:
            raise ValueError("请先停止这个连接")
        if self.after_id is not None:
            try:
                self.w.after_cancel(self.after_id)
            except tk.TclError:
                pass
            self.after_id = None
        try:
            self.w.destroy()
        except tk.TclError:
            pass

    def populate(self, rows):
        self.rows = {j["id"]: j for j in rows}
        self.refresh_tables()

    def refresh_tables(self):
        # Project the current channel, never the filtered table or raw mailbox files.
        if self.workspace and self.workspace.is_active_bridge(self):
            self.workspace.local.sync_campus(
                self.rows.values() if self.role.get() == "campus" else ()
            )
        self.redraw()

    def redraw(self):
        matches = []
        q = self.search.get().strip().casefold()
        mode = self.mode.get()
        for j in self.rows.values():
            manifest = j.get("result") or {}
            if (
                q
                and q
                not in " ".join(
                    [
                        j["id"],
                        j["item"],
                        manifest.get("title", ""),
                        summary_text(j),
                        transfer_label(j),
                    ]
                ).casefold()
            ):
                continue
            if mode == "已取得" and not file_count(j):
                continue
            if mode == "安全拦截" and j["stage"] != "quarantined" and not j.get("excluded"):
                continue
            if mode == "连通测试" and j["item"] != "ping":
                continue
            if mode == "进行中" and tone(j) != "active":
                continue
            if mode == "需处理" and tone(j) != "attention":
                continue
            matches.append(j)
        matches.sort(key=lambda j: (j["when"], j["id"]), reverse=True)
        self.count.set(f"任务 {len(matches)}/{len(self.rows)}")
        ids = {j["id"] for j in matches}
        for iid in self.table.get_children():
            if iid not in ids:
                self.table.delete(iid)
        for pos, j in enumerate(matches):
            title = (j.get("result") or {}).get("title") or j["item"]
            vals = (
                time.strftime("%m-%d %H:%M", time.localtime(j["when"])),
                "连通测试" if j["item"] == "ping" else title,
                phase(j, self.role.get()),
                transfer_label(j),
                duration(elapsed(j)),
                j.get("issue") or summary_text(j),
            )
            iid = j["id"]
            if self.table.exists(iid):
                self.table.item(iid, values=vals, tags=(tone(j),))
                if self.table.index(iid) != pos:
                    self.table.move(iid, "", pos)
            else:
                self.table.insert("", pos, iid=iid, values=vals, tags=(tone(j),))
        if matches and self.table.focus() not in ids:
            self.table.focus(matches[0]["id"])
            self.table.selection_set(matches[0]["id"])
        self.detail()

    def detail(self, event=None):
        row = self.rows.get(self.table.focus())
        text = (
            detail_text(row, self.role.get())
            if row
            else "选择一项任务查看详情。双击可打开本地目录。"
        )
        if text != self.last_detail:
            at = (
                self.details.yview()[0]
                if row and row["id"] == getattr(self, "last_id", None)
                else 0
            )
            self.details.configure(state="normal")
            self.details.delete("1.0", "end")
            self.details.insert("end", text)
            self.details.yview_moveto(at)
            self.details.configure(state="disabled")
            self.last_detail = text
            self.last_id = row["id"] if row else None

    def copy_diagnostic(self):
        row = self.rows.get(self.table.focus())
        if not row:
            self.activity.set("请先选中一项任务。")
            return
        self.w.clipboard_clear()
        self.w.clipboard_append(detail_text(row, self.role.get(), limited=True))
        self.activity.set("已复制诊断信息，省略了题名、DOI、配对标识、文件名和本机路径。")

    def open_folder(self, event=None):
        row = self.rows.get(self.table.focus())
        if row and (row.get("stage") == "quarantined" or row.get("risk") or row.get("issue")):
            self.activity.set("此任务未通过检查，已禁用打开目录。请查看警告与日志。")
            return
        try:
            base = Path((row or {}).get("local_root", self.path.get())).resolve(strict=True)
            if not self.path.get() or not base.is_dir():
                raise ValueError("请先选择目录")
            p = base
            if row and row["item"] != "ping":
                name = row.get("dest") if self.role.get() == "client" else folder_of(row["item"])
                if name and (base / name).is_dir():
                    p = base / name
                    if p.resolve().parent != base or broken_link(p):
                        raise ValueError("不允许打开此目录")
            os.startfile(p)
        except (OSError, ValueError) as e:
            self.activity.set(str(e))

    def close(self):
        self.closing = True
        if self.worker:
            self.halt()


def selftest(w):
    """Use separate local replicas and a synthetic attachment. No account or network requests."""
    import shutil
    from unittest.mock import patch

    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        # Exercise the bundled helper in offline "generate" mode. Do not start a network process.
        if identity(root / "offline-a") == identity(root / "offline-b"):
            raise RuntimeError("identity")
        a, b = root / "left", root / "right"
        a.mkdir()
        b.mkdir()
        code = new_code()
        common = dict(
            code=code,
            oa=False,
            share=False,
            role="client",
            exchange=str(a),
            library=str(root / "received"),
        )
        configure(root / "c", common)
        client = connect(root / "c", settings(root / "c"))
        campus = connect(
            root / "w",
            dict(common, role="campus", exchange=str(b), share=True, library=str(root / "lib")),
        )
        ui = Window(w, root / "c")
        ui.role.set("campus")
        ui.switch()
        ui.role.set("client")
        ui.switch()

        def roundtrip():
            shutil.copytree(a, b, dirs_exist_ok=True)
            campus.tick()
            shutil.copytree(b, a, dirs_exist_ok=True)
            client.tick()
            ui.populate(client.rows())
            w.update()

        client.submit()
        roundtrip()
        if client.rows()[0].get("summary") != "双向连通":
            raise RuntimeError("ping")
        item = "10.1234/demo"
        folder = folder_of(item)
        buf = b"example,synthetic\nA,5\nB,2\n"
        digest = sha(buf)
        name = "DATA-" + digest[:12] + ".csv"
        save(campus.library / folder / name, buf)
        row = dict(
            doi=item,
            folder=folder,
            state="manual",
            supplements=[
                dict(
                    file=name, bytes=len(buf), sha256=digest, source="https://example.org/data.csv"
                )
            ],
        )
        client.submit([item])
        with patch("bridge.core.Collector.run", return_value=[row]):
            roundtrip()
        received = next(j for j in client.rows() if j["item"] == item)
        if (client.library / received["dest"] / name).read_bytes() != buf or len(
            ui.table.get_children()
        ) != 2:
            raise RuntimeError("content")
        shutil.copytree(a, b, dirs_exist_ok=True)
        campus.tick()
        if not all(j.get("confirmed_at") for j in campus.rows()):
            raise RuntimeError("acknowledgement")
        ui.search.set("DEMO")
        ui.mode.set("已取得")
        w.update()
        if ui.table.get_children() != (received["id"],) or name not in ui.last_detail:
            raise RuntimeError("filtered task details")
        if item in detail_text(received, "client", limited=True):
            raise RuntimeError("diagnostic privacy")
        ui.mode.set("连通测试")
        w.update()
        if ui.table.get_children() or name in ui.last_detail:
            raise RuntimeError("stale detail")


if __name__ == "__main__":
    if sys.argv[1:] == ["--self-test"]:
        window = tk.Tk()
        window.withdraw()
        try:
            selftest(window)
        finally:
            window.destroy()
    else:
        from ui.desktop import main

        main(initial="bridge")
