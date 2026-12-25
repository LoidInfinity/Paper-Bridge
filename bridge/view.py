"""Shared, read-only presentation of local and remote task history."""

import re
import time
from datetime import datetime

from acquisition.paper_versions import describe as edition_details
from bridge.core import STAGES, describe
from bridge.details import format_details
from version import VERSION


def quantity(n):
    if n >= 1024**2:
        return f"{n / 1024**2:.2f} MiB"
    if n >= 1024:
        return f"{n / 1024:.1f} KiB"
    return f"{n} B"


def elapsed(row, now=None):
    until = (
        row.get("finished_at")
        if row["stage"] in ("done", "quarantined")
        else (time.time() if now is None else now)
    )
    if not until:
        return None
    return max(0, int(until - row["when"]))


def duration(sec):
    if sec is None:
        return "—"
    if sec < 60:
        return f"{sec} 秒"
    return f"{sec // 60} 分 {sec % 60:02d} 秒"


def file_count(row):
    """Files in this completed transfer, not current disk contents. None means unknown."""
    if row["stage"] != "done" or row.get("issue") or row.get("item") == "ping":
        return None
    m = row.get("result")
    t = row.get("transfer")
    if t:
        if t["ready"] != t["total"] or (not t["total"] and not m):
            return None
        return t["total"]
    if m:
        return len(items(m)) if m["files"] else 0
    # Older receipts stored only "state · count · reason". Never infer a
    # transfer from a destination directory or from the article state alone.
    parts = row.get("summary", "").split(" · ", 2)
    if len(parts) >= 2:
        if parts[1] == "仅清单":
            return 0
        match = re.fullmatch(r"([1-9][0-9]{0,3}) 个文件", parts[1])
        if match:
            return int(match[1])
    return None


def summary_text(row):
    text = row.get("summary", "")
    if row.get("excluded"):
        return "风险附件未回传 · " + text
    count = file_count(row)
    if count is None:
        return text
    m = row.get("result")
    if m and m["state"] == "review":
        return describe(m, count, row.get("details"))
    if not m and count == 0:
        state, _, reason = text.partition(" · 仅清单")
        if state == "待核对" and "#" not in row.get("item", ""):
            return "校内待核对 · 未回传正文"
        return state if reason == " · " + state else state + reason
    return text


def phase(row, role):
    if row["stage"] == "quarantined":
        return "安全拦截"
    if row.get("issue"):
        return "待检查"
    if row["stage"] == "seen" and row.get("transfer"):
        return "文件同步中"
    if row["stage"] != "done":
        return STAGES[row["stage"]]
    if role == "campus":
        if row.get("confirmed_at"):
            return "对方已签收"
        if row.get("receipt"):
            return "待对方签收"
        return "已发出"
    if row.get("ack_pending"):
        return "签收待发送"
    if row.get("item") != "ping" and not file_count(row):
        return "回执已收"
    return "本机已收"


def tone(row):
    if (
        row.get("issue")
        or row.get("excluded")
        or row["stage"] in ("paused", "expired", "quarantined")
    ):
        return "attention"
    if row["stage"] != "done" or row.get("ack_pending"):
        return "active"
    result = row.get("result") or {}
    d = row.get("details") or {}
    if d.get("issues") or d.get("pending"):
        return "attention"
    if result.get("state") in ("done", "attachment") or row.get("summary") == "双向连通":
        return "ok"
    if not result and row.get("summary", "").startswith(("已核验", "仅取附件")):
        return "ok"
    return "attention"


def transfer_label(row):
    if row["stage"] == "quarantined":
        return "未交付"
    count = file_count(row)
    if count == 0:
        return "仅清单"
    t = row.get("transfer")
    if count and not t:
        return f"{count} 份（旧回执）"
    if not t or not t.get("total"):
        return "—"
    if t["ready"] == t["total"] and row["stage"] == "done":
        return f"{t['total']} 份 · {quantity(t['bytes'])}"
    return f"{t['ready']}/{t['total']} · {quantity(t['ready_bytes'])}"


def items(m):
    return ([m["main"]] if m.get("main") else []) + m.get("supplements", [])


def detail_text(row, role, *, limited=False):
    """Do not include titles, file labels, raw server messages or paths in copied diagnostics."""
    title = "双向连通测试" if row["item"] == "ping" else row["item"]
    m = row.get("result") or {}
    info = row.get("details")
    lines = [
        f"PaperBridge Link {VERSION}    {'校内端' if role == 'campus' else '发起端'}    {phase(row, role)}    {duration(elapsed(row))}"
    ]
    if not limited:
        lines += [
            title
            + "    "
            + datetime.fromtimestamp(row["when"]).strftime("%Y-%m-%d %H:%M:%S")
            + f"    任务 {row['id'][:8]} · 第 {row['rev']} 次回执"
        ]
        if m.get("title"):
            lines.append(m["title"])
        summary = summary_text(row)
        if summary:
            lines.append(summary)
    elif m:
        lines.append("结果  " + m["state"])
    if row.get("excluded"):
        lines.append("安全警告 · 风险附件已排除，清单仅列出通过检查的文件。")
    if row["stage"] == "quarantined":
        lines.append("安全警告 · 可疑内容被阻止，未发布到收件目录。请查看“警告与日志”。")
    elif row.get("issue"):
        lines.append("文件校验或回执格式异常，等待同步后复核。")
    if info:
        lines.extend(format_details(info))
    elif (
        row["stage"] == "done"
        and row["item"] != "ping"
        and not row.get("receipt")
        and not row.get("details")
    ):
        if not m or "main" in m or m.get("state") in ("manual", "review", "missing", "network"):
            lines.append("未收到详细来源或原因。旧记录不会自动补齐，双方更新后可由校内端补发。")
    if m and not limited:
        if m.get("main"):
            lines.extend(edition_details(row.get("publication")))
        if row.get("supplement_pages"):
            lines.append(f"外置附件 PDF 合计 {row['supplement_pages']} 页，单独计数")
    t = row.get("transfer")
    count = file_count(row)
    if t and t.get("total"):
        label = (
            ("发出" if role == "campus" else "收到")
            if row["stage"] == "done"
            else "交换目录已到齐的文件"
        )
        lines.append(
            f"{label}  {t['ready']}/{t['total']} 份 · {quantity(t['ready_bytes'])} / {quantity(t['bytes'])}"
        )
    elif count == 0:
        lines.append("本次仅发出清单。" if role == "campus" else "本次仅收到清单。")
    elif count:
        lines.append(f"旧回执记录  {count} 份文件")
    if row.get("confirmed_at"):
        lines.append("发起端已保存并确认本次回执。")
    elif row.get("receipt") and role == "campus":
        lines.append("尚未收到签收确认。旧版发起端不会签收。")
    if row.get("ack_pending"):
        lines.append("本机已验收，签收消息将在下一次检查时重试。")
    if m and not m["files"]:
        lines.append("校内端仅授权回传清单，清单所列文件留在校内。")
    if m and not limited:
        for x in items(m):
            prefix = f"{x['pages']} 页正文" if x["file"] == "main.pdf" else x.get("label", "附件")
            lines += [
                f"{x['file']}    {quantity(x['bytes'])}    {prefix}",
                f"SHA-256    {x['sha256']}",
            ]
    return "\n".join(lines)
