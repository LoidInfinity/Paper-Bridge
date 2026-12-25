"""Read-only redacted local history. No action opens a quarantined object."""

import tkinter as tk
from tkinter import ttk

from safety import diagnostics


class LogPanel:
    def __init__(self, root, roots):
        self.roots = roots
        w = self.window = tk.Toplevel(root)
        w.title("PaperBridge · 警告与日志")
        w.transient(root)
        w.geometry("870x510")
        w.minsize(650, 380)
        w.columnconfigure(0, weight=1)
        w.rowconfigure(2, weight=1)
        self.filter = tk.StringVar(w)
        self.warnings = tk.BooleanVar(w)
        self.summary = tk.StringVar(w)
        self.display = ""
        tools = ttk.Frame(w, padding=(14, 12))
        tools.grid(row=0, column=0, sticky="ew")
        tools.columnconfigure(1, weight=1)
        ttk.Label(tools, text="筛选").grid(row=0, column=0, padx=(0, 6))
        ttk.Entry(tools, textvariable=self.filter).grid(row=0, column=1, sticky="ew")
        ttk.Checkbutton(tools, text="仅警告", variable=self.warnings, command=self.refresh).grid(
            row=0, column=2, padx=10
        )
        ttk.Button(tools, text="刷新", command=self.refresh).grid(row=0, column=3)
        ttk.Button(tools, text="复制筛选结果", command=self.copy).grid(row=0, column=4, padx=(8, 0))
        ttk.Label(
            w,
            text="可按任务短编号、风险码或状态搜索。隔离文件仅保存在本机，请勿改名、打开或转发。",
            foreground="#81501a",
            padding=(14, 2),
            wraplength=610,
        ).grid(row=1, column=0, sticky="w")
        body = ttk.Frame(w, padding=(14, 10))
        body.grid(row=2, column=0, sticky="nsew")
        body.columnconfigure(0, weight=1)
        body.rowconfigure(0, weight=1)
        self.text = tk.Text(
            body,
            wrap="word",
            relief="flat",
            padx=10,
            pady=8,
            spacing3=7,
            font=("Microsoft YaHei UI", 10),
            foreground="#173844",
            background="white",
            height=10,
            width=60,
        )
        self.text.grid(row=0, column=0, sticky="nsew")
        self.text.tag_configure("warn", foreground="#9A3617", background="#FFF2E8")
        bar = ttk.Scrollbar(body, orient="vertical", command=self.text.yview)
        bar.grid(row=0, column=1, sticky="ns")
        self.text.configure(yscrollcommand=bar.set)
        ttk.Label(w, textvariable=self.summary, padding=(14, 0, 14, 10)).grid(
            row=3, column=0, sticky="w"
        )
        self.filter.trace_add("write", lambda *_: self.draw())
        w.bind("<Escape>", lambda e: w.destroy())
        self.refresh()

    def refresh(self):
        rows = []
        for path in dict.fromkeys(self.roots()):
            rows.extend(diagnostics.recent(path, limit=300, warnings_only=self.warnings.get()))
        rows.sort(key=lambda r: r["ts"], reverse=True)
        self.lines = [(diagnostics.format_entry(r), r["warning"]) for r in rows[:300]]
        self.draw()

    def draw(self):
        q = self.filter.get().strip().casefold()
        self.text.configure(state="normal")
        self.text.delete("1.0", "end")
        shown = []
        for line, warning in self.lines:
            if q in line.casefold():
                shown.append(line)
                self.text.insert("end", line + "\n", ("warn",) if warning else ())
        if not shown:
            self.text.insert("end", "暂无符合条件的日志。")
        self.text.configure(state="disabled")
        self.display = "\n".join(shown)
        self.summary.set(
            f"显示 {len(shown)} 条 · 最多显示最近 300 条 · 已省略题名、路径、配对码和原文"
        )

    def copy(self):
        if self.display:
            self.window.clipboard_clear()
            self.window.clipboard_append(self.display)
            self.summary.set("已复制筛选后的脱敏记录。")
