"""Windows desktop front end. All network and PDF processing is serialized."""

import os
import queue
import sys
import threading
import time
import tkinter as tk
import webbrowser
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from urllib.parse import urlsplit

from acquisition import browser_fallback
from acquisition import paper_versions as editions
from acquisition.collector import LIB, STATUS, VERSION, Collector, record
from acquisition.screening import batch_files, publish
from acquisition.sources import clean_url, doi_url
from safety.inbound import validate_text
from ui.handoff import campus_preview
from ui.unified import Workspace, product_name, smoke_test
from updater.install import run_helper

NAVY = "#152E40"
TEAL = "#006D64"
PAPER = "#F1F5F7"
MUTED = "#526878"
FONT = "Microsoft YaHei UI"

EVENT_NAMES = {
    "challenge": "网站验证",
    "rate": "访问限流",
    "busy": "站点繁忙",
    "access": "访问被拒",
    "network": "网络异常",
    "preview": "订阅预览",
    "review": "候选文档待核对",
    "corrupt": "文档解析失败",
    "notpdf": "返回内容不是 PDF",
    "mismatch": "文章 DOI 不符",
    "size": "文件超限",
    "attachment_error": "附件处理异常",
    "browser": "浏览器自动化",
    "browser_fail": "浏览器自动化失败",
}


def attachment_counts(row):
    tasks = row.get("attachment_tasks", [])
    return (
        len(row.get("supplements", [])),
        sum(t.get("status") == "待补取" for t in tasks),
        sum(t.get("status") == "仅链接" for t in tasks),
    )


def main_source(main):
    method = main.get("method", "")
    if method.startswith("OpenAlex"):
        return "OpenAlex 开放版本"
    if method.startswith("PMC "):
        return "PMC 作者手稿" if "作者手稿" in method else "PMC 开放数据集"
    if method in ("iframe", "object", "embed"):
        return "内嵌阅读器"
    return {
        "citation_pdf_url": "文章页元数据",
        "link": "网页 PDF 链接",
        "download": "下载按钮",
        "直接 PDF": "直接 PDF",
        "手动导入": "手动导入",
        "浏览器自动化": "浏览器获取",
        "出版商 PDF": "出版商 PDF",
    }.get(method, "来源未确认")


def diagnostic(row):
    """Clipboard payload uses only known labels and counts, never raw record values."""
    codes = {e.get("code") for e in row.get("events", [])}
    saved, pending, links = attachment_counts(row)
    events = "、".join(name for key, name in EVENT_NAMES.items() if key in codes)
    return "\n".join(
        [
            f"PaperBridge {VERSION}",
            "任务状态  " + STATUS.get(row.get("state"), "未知"),
            "正文来源  " + (main_source(row["main"]) if row.get("main") else "未核验正文"),
            "处理记录  " + (events or "无已分类异常"),
            f"附件  已保存 {saved}  待补取 {pending}  仅链接 {links}",
        ]
    )


def local_status(row):
    if row.get("security_warning"):
        return "安全拦截"
    if row.get("state") == "review" and row.get("candidates"):
        return "已下载待核验"
    return STATUS.get(row.get("state"), "未知")


def next_step(row):
    saved, pending, links = attachment_counts(row)
    state = row.get("state")
    if row.get("security_warning") or state == "quarantine":
        return "请查看“警告与日志”。勿打开、改名或转发隔离文件。"
    if state == "review":
        return "打开论文目录核对候选 PDF。升级后可重新获取原 DOI，优先复核来源可确认的候选。"
    if state == "manual":
        failure = row.get("browser_failure")
        if isinstance(failure, dict):
            shot = failure.get("screenshot") or ""
            return (
                "自动浏览器未完成："
                + str(failure.get("reason") or "未完成")
                + ("。失败截图 " + shot if shot else "")
                + "；也可使用“浏览器接管”手动处理。"
            )
        return "可点击“初次验证”在软件专用浏览器中完成一次验证；也可使用“浏览器接管”手动处理。"
    if state in ("input", "ambiguous"):
        return "核对下方输入或候选项，使用准确的 DOI 重新提交。"
    if state == "network":
        return "查看处理记录中的连接或限流提示，待网络或站点恢复后重试。"
    if state not in ("attachment", "done"):
        return "检查输入和处理记录。可在浏览器确认原文，获得授权的 PDF 后导入正文。"
    if pending or links or row.get("data_refs"):
        return "打开“附件清单”核对待补取项或仓库链接，可用“导入附件”补充文件。"
    if saved:
        return "双击任务打开论文目录。可用“筛查本批”复核已保存的表格。"
    return "双击任务查看正文。如需进一步查找附件，请启用“补充材料及源数据”和“复查版本和附件”。"


def task_details(row):
    main = row.get("main", {})
    saved, pending, links = attachment_counts(row)
    lines = [row.get("title") or row.get("input") or "未命名任务"]
    if row.get("doi"):
        lines.append("DOI  " + row["doi"])
    if row.get("trace"):
        lines.append("日志编号  " + row["trace"])
    if row.get("security_warning"):
        lines.append(row["security_warning"])
    if row.get("excluded_warning"):
        lines.append(row["excluded_warning"])
    failure = row.get("browser_failure")
    if isinstance(failure, dict):
        if failure.get("reason"):
            lines.append("浏览器自动化失败  " + str(failure["reason"]))
        if failure.get("screenshot"):
            lines.append("失败截图  " + str(failure["screenshot"]))
        if failure.get("report"):
            lines.append("失败记录  " + str(failure["report"]))
    if main:
        try:
            domain = urlsplit(main.get("source", "")).hostname
        except ValueError:
            domain = None
        source = main_source(main)
        if domain:
            source += " · " + domain
        lines.append(
            f"正文  {main.get('pages', '—')} 页 · {source} · {main.get('verified', '已核验')}"
        )
        lines.extend(editions.describe(main.get("publication")))
    else:
        lines.append(local_status(row) + "  " + row.get("reason", ""))
    lines.extend(
        [
            f"附件  已保存 {saved}  待补取 {pending}  仅链接 {links}",
            "下一步  " + next_step(row),
        ]
    )
    pdf_pages = [
        s.get("pages") for s in row.get("supplements", []) if s.get("file", "").endswith(".pdf")
    ]
    if pdf_pages and all(type(n) is int for n in pdf_pages):
        lines.append(f"外置附件 PDF 合计 {sum(pdf_pages)} 页，单独计数")
    if row.get("folder"):
        lines.extend(["", "存档  " + row["folder"], "记录  metadata.json  ·  attachments.txt"])
    if main:
        lines.append("正文文件  " + main.get("file", "main.pdf"))
        if main.get("sha256"):
            lines.append("SHA-256  " + main["sha256"])
    for version in row.get("versions", {}).values():
        lines.append(
            f"其他版本  {editions.label(version)} · {version['pages']} 页 · {version['file']}"
        )
    for f in dict.fromkeys(row.get("candidates", [])):
        lines.append("候选 PDF  " + f)
    for f in row.get("supplements", []):
        lines.append(f"{f.get('file', '')}  {f.get('label', '')}")
    if row.get("availability"):
        lines.extend(["", "数据可用性声明", row["availability"]])
    if row.get("events"):
        lines.extend(["", "处理记录  " + row.get("updated", "")])
        lines.extend(f"{i}. {event.get('message', '')}" for i, event in enumerate(row["events"], 1))
    return "\n".join(lines)


class Desk:
    def __init__(self, w, root=LIB, *, workspace=None):
        self.workspace = workspace
        self.w = w
        self.root = root
        self.results = {}
        self.busy = False
        self.waiting = None
        self.opened = {}
        self.stop = threading.Event()
        self.mail = queue.Queue()
        if workspace is None:
            w.title(f"PaperBridge {VERSION}   /   本地论文库")
            w.geometry("1020x750")
            w.minsize(850, 660)
        w.configure(bg=PAPER)
        w.option_add("*Font", (FONT, 10))
        st = ttk.Style()
        st.theme_use("clam")
        st.configure(".", font=(FONT, 10), background=PAPER, foreground=NAVY)
        st.configure(
            "TButton",
            background="#FFFFFF",
            padding=(10, 6),
            bordercolor="#C9D6DD",
            lightcolor="white",
            darkcolor="white",
        )
        st.map("TButton", background=[("active", "#E3ECEE")])
        st.configure(
            "Run.TButton",
            background=TEAL,
            foreground="white",
            font=(FONT, 10, "bold"),
            borderwidth=0,
            padding=(17, 8),
        )
        st.map(
            "Run.TButton",
            background=[("disabled", "#B7C7CF"), ("active", "#00574F")],
            foreground=[("disabled", NAVY)],
        )
        st.configure(
            "Treeview", rowheight=34, fieldbackground="white", background="white", borderwidth=0
        )
        st.configure(
            "Treeview.Heading",
            font=(FONT, 9, "bold"),
            background="#DFEAEE",
            padding=(6, 7),
            relief="flat",
        )
        st.map("Treeview", background=[("selected", "#D7EEEC")], foreground=[("selected", NAVY)])
        st.configure("TProgressbar", background=TEAL, troughcolor="#DCE7EB", borderwidth=0)
        self.count = tk.StringVar(value="就绪")
        if workspace is None:
            head = tk.Frame(w, bg=NAVY, padx=24, pady=13)
            head.pack(fill="x")
            tk.Label(
                head, text="PaperBridge", font=("Segoe UI", 18, "bold"), fg="white", bg=NAVY
            ).pack(side="left")
            tk.Label(head, text="   /   本地文献获取    " + VERSION, fg="#ABCFD4", bg=NAVY).pack(
                side="left", pady=6
            )
            tk.Label(head, textvariable=self.count, fg="white", bg=NAVY).pack(side="right")
        body = ttk.Frame(w, padding=(22, 15, 22, 14))
        body.pack(fill="both", expand=True)
        body.columnconfigure(0, weight=1)
        body.rowconfigure(5, weight=1)

        def row(i, py=0):
            f = ttk.Frame(body)
            f.grid(row=i, column=0, sticky="ew", pady=py)
            return f

        top = row(0, (0, 7))
        ttk.Label(top, text="待获取论文", font=(FONT, 12, "bold")).pack(side="left")
        ttk.Label(top, text="    每行一个 DOI、文章链接或完整题名", foreground=MUTED).pack(
            side="left"
        )
        if workspace:
            self.to_bridge = ttk.Button(top, text="转到文献桥", command=workspace.stage_input)
            self.to_bridge.pack(side="right", padx=(7, 0))
        ttk.Button(top, text="导入 TXT", command=self.load).pack(side="right")
        ttk.Button(top, text="清空输入", command=lambda: self.input.delete("1.0", "end")).pack(
            side="right", padx=6
        )
        self.input = tk.Text(
            body,
            height=4,
            font=("Consolas", 11),
            wrap="none",
            undo=True,
            padx=10,
            pady=7,
            relief="flat",
            highlightthickness=1,
            highlightbackground="#C6D4DB",
            highlightcolor=TEAL,
        )
        self.input.grid(row=1, column=0, sticky="ew")
        self.input.focus()
        opts = row(2, 9)
        self.si = tk.BooleanVar(value=True)
        self.oa = tk.BooleanVar(value=True)
        ttk.Checkbutton(opts, text="补充材料及源数据", variable=self.si).pack(side="left")
        ttk.Checkbutton(opts, text="查询开放版本", variable=self.oa).pack(side="left", padx=18)
        self.video = tk.BooleanVar(value=False)
        ttk.Checkbutton(opts, text="含视频", variable=self.video).pack(side="left")
        self.refresh = tk.BooleanVar(value=False)
        ttk.Checkbutton(opts, text="复查版本和附件", variable=self.refresh).pack(
            side="left", padx=12
        )
        self.start = ttk.Button(opts, text="开始获取", style="Run.TButton", command=self.launch)
        self.start.pack(side="right")
        self.cancel = ttk.Button(opts, text="停止", state="disabled", command=self.cancel_task)
        self.cancel.pack(side="right", padx=7)
        self.progress = ttk.Progressbar(body, length=100)
        self.progress.grid(row=3, column=0, sticky="ew")
        mid = row(4, (12, 6))
        self.task_title = ttk.Label(mid, text="任务结果", font=(FONT, 12, "bold"))
        self.task_title.pack(side="left")
        self.campus_visible = False
        self.campus_rows = {}
        if workspace:
            self.campus_toggle = ttk.Button(
                mid, command=lambda: self.show_campus(not self.campus_visible)
            )
            self.campus_open = ttk.Button(
                mid, text="打开原文网页", command=self.open_campus_selected
            )
        self.local_actions = ttk.Frame(mid)
        self.local_actions.pack(side="right", fill="x", expand=True)
        mid = self.local_actions
        ttk.Label(mid, text="    双击打开目录", foreground=MUTED).pack(side="left")
        self.history = ttk.Button(mid, text="上次结果", command=self.restore)
        self.history.pack(side="right")
        self.review = ttk.Button(mid, text="筛查本批", command=lambda: self.screen(True))
        self.review.pack(side="right", padx=5)
        self.pick = ttk.Button(mid, text="筛查本地表格", command=lambda: self.screen(False))
        self.pick.pack(side="right")
        self.copy = ttk.Button(
            mid, text="复制脱敏诊断", command=self.copy_diagnostic, state="disabled"
        )
        self.copy.pack(side="right", padx=5)
        split = ttk.Panedwindow(body, orient="vertical")
        self.local_split = split
        split.grid(row=5, column=0, sticky="nsew")
        grid = ttk.Frame(split)
        split.add(grid, weight=3)
        self.table = ttk.Treeview(
            grid,
            show="headings",
            selectmode="browse",
            columns=("status", "name", "pages", "si", "source"),
            height=3,
        )
        for key, title, width in [
            ("status", "任务状态", 126),
            ("name", "论文 / DOI", 320),
            ("pages", "页数", 60),
            ("si", "数据与附件", 152),
            ("source", "版本 / 来源 / 处理提示", 204),
        ]:
            self.table.heading(key, text=title, anchor="w")
            self.table.column(
                key,
                width=width,
                minwidth=160 if key in ("name", "source") else width,
                stretch=key in ("name", "source"),
                anchor="w",
            )
        self.table.tag_configure("done", foreground=TEAL)
        self.table.tag_configure("attachment", foreground="#275F95")
        self.table.tag_configure("error", foreground="#9C3442")
        self.table.tag_configure("pending", foreground="#8A4A0F")
        bar = ttk.Scrollbar(grid, orient="vertical", command=self.table.yview)
        horizontal = ttk.Scrollbar(grid, orient="horizontal", command=self.table.xview)
        self.table.configure(yscrollcommand=bar.set, xscrollcommand=horizontal.set)
        horizontal.pack(side="bottom", fill="x")
        bar.pack(side="right", fill="y")
        self.table.pack(fill="both", expand=True)
        self.table.bind("<<TreeviewSelect>>", self.detail)
        self.table.bind("<Double-Button-1>", self.open_dir)
        ops = row(6, (9, 8))
        self.local_ops = ops
        self.verify_button = ttk.Button(ops, text="初次验证", command=self.verify)
        self.verify_button.pack(side="left")
        self.takeover = ttk.Button(ops, text="浏览器接管", command=self.browser)
        self.takeover.pack(side="left", padx=(6, 0))
        self.attach = ttk.Button(ops, text="导入正文", command=self.import_pdf)
        self.attach.pack(side="left", padx=6)
        self.extra = ttk.Button(ops, text="导入附件", command=self.import_extra)
        self.extra.pack(side="left")
        ttk.Button(ops, text="附件清单", command=self.manifest).pack(side="left", padx=5)
        ttk.Button(ops, text="打开论文目录", command=self.open_dir).pack(side="left")
        if workspace:
            self.transfer = ttk.Button(ops, text="转交所选", command=workspace.stage_selected)
            self.transfer.pack(side="left", padx=5)
        self.location = ttk.Button(ops, text="保存位置", command=self.choose)
        self.location.pack(side="right")
        ttk.Button(ops, text="打开文献库", command=lambda: self.show(self.root)).pack(
            side="right", padx=6
        )
        self.tabs = ttk.Notebook(split)
        split.add(self.tabs, weight=2)

        def text_tab(title):
            panel = ttk.Frame(self.tabs)
            self.tabs.add(panel, text=title)
            text = tk.Text(
                panel,
                height=4,
                width=1,
                wrap="char",
                font=(FONT, 10),
                fg=NAVY,
                bg="white",
                relief="flat",
                padx=10,
                pady=6,
                spacing3=2,
                state="disabled",
            )
            scroll = ttk.Scrollbar(panel, orient="vertical", command=text.yview)
            text.configure(yscrollcommand=scroll.set)
            scroll.pack(side="right", fill="y")
            text.pack(fill="both", expand=True)
            return text

        self.logs = text_tab("  运行日志  ")
        self.details = text_tab("  任务详情  ")
        self.tabs.tab(1, state="disabled")
        if workspace:
            self.campus_panel = ttk.Frame(body)
            self.campus_table = ttk.Treeview(
                self.campus_panel,
                columns=("state", "title", "item", "pages", "attachments"),
                show="headings",
                selectmode="browse",
                height=4,
            )
            for key, title, width in (
                ("state", "任务状态", 124),
                ("title", "论文题名", 300),
                ("item", "DOI / 指定附件", 280),
                ("pages", "正文页数", 90),
                ("attachments", "附件数", 78),
            ):
                self.campus_table.heading(key, text=title, anchor="w")
                self.campus_table.column(
                    key, width=width, minwidth=min(width, 145), stretch=key in ("item", "title")
                )
            scroll = ttk.Scrollbar(self.campus_panel, command=self.campus_table.yview)
            self.campus_table.configure(yscrollcommand=scroll.set)
            scroll.pack(side="right", fill="y")
            self.campus_table.pack(fill="both", expand=True)
            self.campus_table.bind("<Double-1>", self.open_campus_selected)
            self.campus_table.bind("<Return>", self.open_campus_selected)
            self.campus_table.bind("<<TreeviewSelect>>", self.campus_detail)
            self.campus_note = tk.StringVar()
            self.campus_info = ttk.Label(
                body, textvariable=self.campus_note, foreground=MUTED, wraplength=850
            )
        self.dest = tk.StringVar()
        self.location_row = row(8, (6, 0))
        ttk.Label(self.location_row, textvariable=self.dest, foreground=MUTED, font=(FONT, 9)).pack(
            side="left"
        )
        self.update_path()
        self.say(
            "同一主机请求间隔至少 4 秒。遇到验证可点击“初次验证”，在软件专用浏览器中完成一次；完成后关闭该窗口。"
        )
        w.after(100, self.poll)
        if workspace is None:
            w.protocol("WM_DELETE_WINDOW", self.close)
            w.bind("<Control-Return>", lambda e: self.launch())

    def sync_campus(self, jobs):
        """Read-only bridge mirror. No collector, disk scan, batch selection or path changes."""
        rows = {}
        for job in jobs:
            values = campus_preview(job)
            if values:
                rows[job["id"]] = (job["when"], values)
        previous = self.campus_rows
        if rows == previous:
            return
        self.campus_rows = rows
        table = self.campus_table
        for jid in previous.keys() - rows.keys():
            table.delete(jid)
        if not rows:
            self.show_campus(False)
            self.campus_toggle.pack_forget()
            self.campus_note.set("")
            return
        order = sorted(rows, key=lambda jid: (rows[jid][0], jid), reverse=True)
        for jid in order:
            if jid not in previous:
                table.insert("", "end", iid=jid, values=rows[jid][1])
            elif previous[jid] != rows[jid]:
                table.item(jid, values=rows[jid][1])
        if previous.keys() != rows.keys():
            table.set_children("", *order)
        if table.focus() not in rows:
            table.focus(order[0])
            table.selection_set(order[0])
            table.see(order[0])
        if not previous:
            self.campus_toggle.pack(side="left", after=self.task_title, padx=10)
            if not self.busy and not self.results and not self.input.get("1.0", "end-1c").strip():
                self.show_campus(True)
        self.campus_labels()
        self.campus_detail()

    def campus_labels(self):
        title = f"校内任务 · {len(self.campus_rows)}"
        self.task_title.configure(text=title if self.campus_visible else "任务结果")
        self.campus_toggle.configure(text="返回本地结果" if self.campus_visible else title)

    def show_campus(self, on):
        if not self.workspace or on == self.campus_visible or (on and not self.campus_rows):
            return
        self.campus_visible = on
        self.campus_labels()
        if on:
            self.local_actions.pack_forget()
            self.local_split.grid_remove()
            self.local_ops.grid_remove()
            self.location_row.grid_remove()
            self.campus_panel.grid(row=5, column=0, sticky="nsew")
            self.campus_info.grid(row=6, column=0, sticky="w", pady=8)
            self.campus_open.pack(side="right")
            self.campus_detail()
        else:
            self.campus_open.pack_forget()
            self.campus_panel.grid_remove()
            self.campus_info.grid_remove()
            self.local_actions.pack(side="right", fill="x", expand=True)
            self.local_split.grid()
            self.local_ops.grid()
            self.location_row.grid()

    def campus_detail(self, event=None):
        row = self.campus_rows.get(self.campus_table.focus())
        if row:
            _, (_, title, item, _, _) = row
            self.campus_note.set(
                f"{item}    {title[:100]}\n校内任务由文献桥处理。双击打开原文，不会重复获取。"
            )

    def open_campus_selected(self, event=None):
        if not self.campus_visible:
            return
        jid = self.campus_table.focus()
        if event and event.type == tk.EventType.ButtonPress:
            jid = self.campus_table.identify_row(event.y)
        if jid in self.campus_rows:
            self.workspace.open_campus_article(jid)
        return "break"

    def update_path(self):
        self.dest.set("保存到  " + str(self.root))

    def say(self, text, clear=False):
        self.logs.configure(state="normal")
        if clear:
            self.logs.delete("1.0", "end")
        self.logs.insert("end", text + "\n")
        self.logs.see("end")
        self.logs.configure(state="disabled")
        if clear or not self.busy or self.waiting:
            self.tabs.select(0)

    def load(self):
        path = filedialog.askopenfilename(filetypes=[("文本文件", "*.txt")])
        if path:
            try:
                self.input.insert(
                    "end", "\n" + Path(path).read_text(encoding="utf-8-sig").strip() + "\n"
                )
                self.input.see("end")
            except (OSError, UnicodeError) as e:
                messagebox.showerror("请检查文件和 UTF-8 编码", str(e))

    def show(self, folder):
        try:
            folder.mkdir(exist_ok=True, parents=True)
            os.startfile(folder)
        except OSError as e:
            messagebox.showerror("无法打开文件夹", str(e))

    def selected(self):
        key = self.table.focus()
        return self.results.get(key, {})

    def current(self):
        r = self.selected()
        if r.get("security_warning") or r.get("state") == "quarantine":
            messagebox.showwarning("安全警告", "此条记录涉及可疑内容。请查看警告与日志。")
            return {}
        if not r:
            messagebox.showinfo("选择论文", "请先在结果中选中一行。")
        return r

    def open_dir(self, event=None):
        r = self.current()
        if (
            r
            and r.get("folder")
            and Path(r["folder"]).name == r["folder"]
            and r["folder"] not in (".", "..")
        ):
            self.show(self.root / r["folder"])

    def writable(self):
        return not self.busy and (self.workspace is None or self.workspace.allow_local())

    def verify(self):
        """Open the software's own browser profile for a one-time site check."""
        if not self.writable():
            return
        r = self.current()
        raw = ""
        if r:
            try:
                raw = r.get("article") or (doi_url(r["doi"]) if r.get("doi") else "")
                url = clean_url(validate_text(raw))
                parts = urlsplit(url)
                if "\\" in raw or "%" in parts.netloc or parts.port not in (None, 80, 443):
                    url = ""
            except (TypeError, ValueError):
                url = ""
        else:
            url = ""
        if not url:
            url = "https://www.sciencedirect.com/"
        if not browser_fallback.open_verification_browser(url):
            messagebox.showinfo(
                "无法打开",
                "未找到可用的 Microsoft Edge 或 Google Chrome，无法打开验证窗口。",
            )
            return
        self.say(
            "已打开初次验证窗口（软件专用浏览器配置）。"
            "请完成验证后关闭整个窗口，之后自动任务会复用该会话。"
        )

    def browser(self):
        if not self.writable():
            return
        r = self.current()
        if not r:
            return
        try:
            raw = r.get("article") or (doi_url(r["doi"]) if r.get("doi") else "")
            url = clean_url(validate_text(raw))
            parts = urlsplit(url)
            if "\\" in raw or "%" in parts.netloc or parts.port not in (None, 80, 443):
                url = ""
        except (TypeError, ValueError):
            url = ""
        if url:
            now = time.monotonic()
            if now - self.opened.get(url, -100) < 60:
                self.say("刚打开过此页面，请在已有浏览器标签页中继续。")
                return
            if r.get("main") or not r.get("folder"):
                self.opened[url] = now
                webbrowser.open(url)
                self.say("如已另存源数据，可点击“导入附件”将其加入选定论文。")
                return
            inbox = self.folder(r) / "inbox"
            inbox.mkdir(parents=True, exist_ok=True)
            if not messagebox.askokcancel(
                "浏览器接管",
                f"程序将打开一次文章页并复制收件目录路径。\n\n转圈时请等待页面自行通过，无需刷新。只有页面明确要求点击时才需要手动操作。将正文 PDF 另存到下方目录，程序会自动核验新增文件。附件请另外使用“导入附件”。\n\n{inbox}\n\n仅检查此目录，最多等 30 分钟。可按停止取消。",
            ):
                return
            self.w.clipboard_clear()
            self.w.clipboard_append(str(inbox))
            self.opened[url] = now
            self.waiting = (
                inbox,
                r,
                self.table.focus(),
                set(inbox.glob("*.pdf")),
                {},
                time.monotonic() + 1800,
            )
            self.lock(True)
            self.count.set("等待页面加载及正文下载")
            self.say("收件目录已复制。请另存新的正文 PDF 至 " + str(inbox))
            webbrowser.open(url)
            self.w.after(1800, self.watch_inbox)
        else:
            messagebox.showinfo("暂无网址", "请检查输入或使用候选 DOI 重新查询。")

    def folder(self, r):
        p = (self.root / r["folder"]).resolve()
        if p.parent != self.root.resolve():
            raise ValueError("目录无效")
        return p

    def watch_inbox(self):
        if not self.waiting:
            return
        inbox, r, key, before, observed, deadline = self.waiting
        if time.monotonic() >= deadline:
            if messagebox.askyesno(
                "继续等待", "还需要等待页面或文件下载吗？选择继续将仅延长本地等待，不会刷新网页。"
            ):
                self.waiting = (*self.waiting[:-1], time.monotonic() + 1800)
                self.w.after(1800, self.watch_inbox)
            else:
                self.cancel_task()
            return
        try:
            files = [
                f
                for f in inbox.glob("*.pdf")
                if f not in before and f.is_file() and not f.is_symlink()
            ]
            if len(files) > 1:
                self.cancel_task()
                self.say("检测到多个文件，请通过“导入正文”明确选择。")
                return
            if files:
                f = files[0]
                st = f.stat()
                signature = (st.st_size, st.st_mtime_ns)
                if st.st_size and observed.get(f) == signature:
                    self.waiting = None
                    self.lock(False)
                    self.launch(([self.item_id(r)], f, key))
                    return
                observed[f] = signature
        except OSError:
            self.say("文件仍在写入或目录暂不可用。")
        self.w.after(1800, self.watch_inbox)

    @staticmethod
    def item_id(r):
        item = r["input"]
        return r["doi"] if not item.lower().startswith("http") and r.get("doi") else item

    def manifest(self):
        r = self.current()
        if not r or not r.get("folder"):
            return
        text = self.folder(r) / "attachments.txt"
        if text.is_file():
            os.startfile(text)
        else:
            self.say("旧记录暂无清单。勾选“复查版本和附件”并再次提交该条目。")

    def screen(self, batch):
        if not self.writable():
            return
        if batch:
            paths = batch_files(self.results.values(), self.root)
            if not paths:
                messagebox.showinfo(
                    "暂无可筛查表格", "本批记录内没有 XLSX、CSV 或 TSV 附件，可选择“筛查本地表格”。"
                )
                return
        else:
            paths = filedialog.askopenfilenames(
                title="选择表格进行本地只读筛查，可多选",
                filetypes=[("数据表", "*.xlsx *.csv *.tsv")],
            )
            if not paths:
                return
        self.scan(lambda: paths)

    def scan(self, resolve_paths):
        """Validate the selected receipt off the UI thread before opening its tables."""
        if not self.writable():
            return
        self.lock(True)
        self.stop.clear()
        self.count.set("只读筛查中")
        self.say("仅检查数据关系。报告保存在文献库的 reviews 文件夹。", True)

        def work():
            try:
                paths = resolve_paths()
                path = publish(
                    paths, self.root, self.stop.is_set, lambda s: self.mail.put(("log", s))
                )
                self.mail.put(("report", path))
            except InterruptedError:
                pass
            except Exception as exc:
                self.mail.put(("error", str(exc)))
            finally:
                self.mail.put(("end", None))

        threading.Thread(target=work, daemon=True).start()

    def import_extra(self):
        if not self.writable():
            return
        r = self.current()
        if not r or not r.get("folder"):
            return
        files = filedialog.askopenfilenames(title="选择该论文的附件或数据文件，可多选")
        if not files:
            return
        key = self.table.focus()
        self.lock(True)
        self.stop.clear()
        job = Collector(self.root, log=lambda s: self.mail.put(("log", s)), stop=self.stop.is_set)

        def work():
            try:
                row, errors = job.add_local(r["folder"], [Path(f) for f in files])
                self.mail.put(("local", (row, key)))
                if errors:
                    self.mail.put(("error", "\n".join(errors)))
            except Exception as exc:
                self.mail.put(("error", str(exc)))
            finally:
                job.web.close()
                self.mail.put(("end", None))

        threading.Thread(target=work, daemon=True).start()

    def import_pdf(self):
        r = self.current()
        if not r or not self.writable():
            return
        f = filedialog.askopenfilename(filetypes=[("PDF", "*.pdf")])
        if f:
            self.launch(([self.item_id(r)], Path(f), self.table.focus()))

    def choose(self):
        f = filedialog.askdirectory()
        if f:
            if self.workspace and not self.workspace.allow_library(Path(f)):
                return
            self.root = Path(f)
            self.reset()
            self.update_path()
            if self.workspace:
                self.workspace.remember()

    def reset(self):
        self.show_campus(False)
        self.results.clear()
        self.table.delete(*self.table.get_children())
        self.tabs.select(0)
        self.tabs.tab(1, state="disabled")
        self.copy.configure(state="disabled", text="复制脱敏诊断")
        self.progress["value"] = 0
        self.count.set("就绪")

    def restore(self):
        files = sorted(self.root.glob("batch-*.json"))
        if not files:
            messagebox.showinfo("暂无记录", "当前目录还没有批次记录。")
            return
        import json

        try:
            rows = json.loads(files[-1].read_text(encoding="utf-8"))
            self.reset()
            for r in rows:
                if r.get("folder"):
                    scope = r.get("requested_target", r.get("target", ""))
                    r = dict(record(self.folder(r) / "metadata.json") or r, requested_target=scope)
                self.add(r)
            self.summary()
        except (ValueError, OSError, TypeError, KeyError):
            messagebox.showerror("读取失败", "批次记录无效。")

    def detail(self, event=None):
        r = self.selected()
        if not r:
            return
        self.tabs.tab(1, state="normal")
        self.tabs.select(1)
        self.details.configure(state="normal")
        self.details.delete("1.0", "end")
        self.details.insert("1.0", task_details(r))
        self.details.yview_moveto(0)
        self.details.configure(state="disabled")
        self.copy.configure(state="normal", text="复制脱敏诊断")

    def copy_diagnostic(self):
        row = self.current()
        if not row:
            return
        self.w.clipboard_clear()
        self.w.clipboard_append(diagnostic(row))
        self.copy.configure(text="已复制诊断")

    def add(self, r, key=None):
        if key and key in self.results and "requested_target" in self.results[key]:
            r = dict(r, requested_target=self.results[key]["requested_target"])
        m = r.get("main", {})
        vals = (
            local_status(r),
            r.get("title") or r["input"],
            m.get("pages", "—"),
            r.get("attachment_summary", str(len(r.get("supplements", [])))),
            (editions.label(m) + " · " + main_source(m)) if m else r["reason"],
        )
        state = r["state"]
        tag = state if state in ("done", "attachment", "error") else "pending"
        if state in ("network", "input", "missing"):
            tag = "error"
        if r.get("security_warning"):
            tag = "error"
        tags = (tag,)
        if key:
            self.table.item(key, values=vals, tags=tags)
        else:
            key = self.table.insert("", "end", values=vals, tags=tags)
        self.results[key] = r
        if self.table.focus() == key:
            self.detail()
        elif not self.table.selection():
            self.table.see(key)

    def lock(self, busy):
        self.busy = busy
        for b in [
            self.pick,
            self.review,
            self.attach,
            self.extra,
            self.takeover,
            self.verify_button,
            self.start,
            self.history,
            self.location,
        ]:
            b.configure(state="disabled" if busy else "normal")
        self.cancel.configure(state="normal" if busy else "disabled")

    def cancel_task(self):
        if self.waiting:
            self.waiting = None
            self.lock(False)
            self.say("已结束本地等待，未重新加载网页。")
            self.summary()
            return
        self.stop.set()
        self.count.set("等待当前请求结束…")

    def launch(self, manual=None):
        if not self.writable():
            return
        if manual:
            items, file, key = manual
        else:
            file = key = None
            items = list(
                dict.fromkeys(
                    x.strip()
                    for x in self.input.get("1.0", "end").splitlines()
                    if x.strip() and not x.strip().startswith("#")
                )
            )
            if not items:
                messagebox.showinfo("缺少输入", "请先粘贴 DOI、文章网址或完整标题。")
                return
            self.reset()
        self.lock(True)
        self.stop.clear()
        self.progress.configure(maximum=len(items), value=0)
        self.count.set("处理中   0 / " + str(len(items)))
        self.say("正在核对本地文件…" if file else "正在准备任务…", True)
        collector = Collector(
            self.root,
            self.si.get(),
            self.oa.get(),
            lambda s: self.mail.put(("log", s)),
            self.stop.is_set,
            video=self.video.get(),
            refresh=self.refresh.get() and not manual,
            browser=True,
        )

        def work():
            try:
                collector.run(items, lambda r: self.mail.put(("row", (r, key))), file)
            except Exception as e:
                self.mail.put(("error", str(e)))
            finally:
                self.mail.put(("end", None))

        threading.Thread(target=work, daemon=True).start()

    def summary(self):
        n = sum(r["state"] == "done" for r in self.results.values())
        attached = sum(r["state"] == "attachment" for r in self.results.values())
        self.count.set(
            ("已停止   " if self.stop.is_set() else "")
            + f"正文 {n}   /   仅附件 {attached}   /   待处理 {len(self.results) - n - attached}"
        )
        if self.results and not self.table.selection():
            key = next(iter(self.results))
            self.table.focus(key)
            self.table.selection_set(key)
            self.table.see(key)

    def poll(self):
        while not self.mail.empty():
            kind, v = self.mail.get()
            if kind == "log":
                self.say(v)
            if kind == "local":
                self.add(*v)
            if kind == "row":
                self.add(*v)
                if self.workspace and (v[0].get("security_warning") or v[0].get("excluded")):
                    self.workspace.mark_warning()
                if v[0].get("state") == "manual":
                    self.say("此条需要浏览器处理。批次结束后可选中该行并点击“浏览器接管”。")
                self.progress["value"] = float(self.progress["value"]) + 1
                self.count.set(
                    f"处理中   {int(self.progress['value'])} / {int(self.progress['maximum'])}"
                )
            if kind == "end":
                self.lock(False)
                self.summary()
            if kind == "report":
                self.say("已保存 " + str(v))
                if messagebox.askyesno("数据复核", "已生成本地 HTML 和 JSON。现在打开复核报告吗？"):
                    webbrowser.open(v.resolve().as_uri())
            if kind == "error":
                if self.workspace:
                    self.workspace.mark_warning()
                messagebox.showerror("运行失败", v)
        self.w.after(100, self.poll)

    def close(self):
        if self.busy:
            self.cancel_task()
            self.w.after(350, self.close)
        else:
            self.w.destroy()


def main(initial=None):
    product = product_name()
    if sys.argv[1:] == ["--apply-update"]:
        sys.exit(run_helper(product))
    if (
        sys.argv[1:] == ["--self-test"]
        and os.getenv("PAPERBRIDGE_EXPECT_VERSION", VERSION) != VERSION
    ):
        sys.exit(10)

    win = tk.Tk()
    if sys.argv[1:] in (["--self-test"], ["--check-springer"]):
        # Hidden local smoke check, including a real UI queue event and PDFium library.
        import json
        import tempfile
        import time

        import openpyxl
        import pypdfium2 as pdfium

        win.withdraw()
        with tempfile.TemporaryDirectory() as location:
            app = Desk(win, Path(location))
            online = sys.argv[1] == "--check-springer"
            app.input.insert("1.0", "10.1007/s10994-006-6226-1" if online else "10.invalid")
            app.launch()
            deadline = time.monotonic() + (165 if online else 8)
            while app.busy and time.monotonic() < deadline:
                win.update()
                time.sleep(0.03)
            first = next(iter(app.results.values()), {})
            if not online:
                private = "https://example.invalid/test?token=private"
                demo = {
                    "state": "manual",
                    "input": private,
                    "reason": private,
                    "events": [{"code": "challenge", "message": private}],
                    "attachment_tasks": [{"status": "待补取", "url": private}],
                }
                result = diagnostic(demo)
                if private in result or "网站验证" not in result or "待补取 1" not in result:
                    sys.exit(8)
                if (
                    "下一步" not in app.details.get("1.0", "end")
                    or not app.logs.get("1.0", "end").strip()
                ):
                    sys.exit(9)
                fixture = Path(location) / "sample.csv"
                fixture.write_text("1,6,2,9,4\n2,12,4,18,8\n", encoding="utf8")
                workbook = Path(location) / "test.xlsx"
                book = openpyxl.Workbook()
                values = [1.127, 5.034, 3.268, 4.849, 8.502, 2.003, 6.398, 1.551]
                book.active.append([91] + values)
                book.active.append(values + [":", 1, "=J2+0.1"])
                book.active.append([x + 5 for x in values] + [93])
                book.save(workbook)
                book.close()
                html = publish([fixture, workbook], location)
                report = json.loads(html.with_suffix(".json").read_text(encoding="utf8"))
                if not any(x["ratio"] == 2 for x in report["matches"]):
                    sys.exit(4)
                if report["files"][1]["sheets"][0]["counts"] != {"相邻加减常数": 1}:
                    sys.exit(5)
                if {x["rule"] for x in report["fragments"]} != {
                    "片段数值相同",
                    "片段三位小数部分相同",
                }:
                    sys.exit(6)
                if "B1:I1" not in html.read_text(encoding="utf8"):
                    sys.exit(7)
            if online:
                if first.get("main", {}).get("pages") != 40:
                    sys.exit(2)
            elif first.get("state") != "input":
                sys.exit(3)
            doc = pdfium.PdfDocument.new()
            page = doc.new_page(210, 297)
            page.close()
            doc.save(str(Path(location) / "test.pdf"))
            doc.close()
            doc = pdfium.PdfDocument(str(Path(location) / "test.pdf"))
            assert len(doc) == 1
            doc.close()
            if not online:
                smoke_test(win, Desk, Path(location))
            win.destroy()
    else:
        Workspace(win, Desk, product=product, initial=initial)
        win.mainloop()


if __name__ == "__main__":
    main()
