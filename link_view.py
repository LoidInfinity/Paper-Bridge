"""Shared, read-only presentation of local and remote task history."""

import time
from datetime import datetime

from link_core import STAGES
from link_details import format_details
from version import VERSION


def quantity(n):
    if n >= 1024**2:
        return f"{n / 1024**2:.2f} MiB"
    if n >= 1024:
        return f"{n / 1024:.1f} KiB"
    return f"{n} B"


def elapsed(row, now=None):
    until = row.get("finished_at") if row["stage"] == "done" else (time.time() if now is None else now)
    if not until:
        return None
    return max(0, int(until - row["when"]))


def duration(sec):
    if sec is None:
        return "—"
    if sec < 60:
        return f"{sec} 秒"
    return f"{sec // 60} 分 {sec % 60:02d} 秒"


def phase(row, role):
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
    return "本机已收"


def tone(row):
    if row.get("issue") or row["stage"] in ("paused", "expired"):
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
    t = row.get("transfer")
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
        if row.get("summary"):
            lines.append(row["summary"])
    elif m:
        lines.append("结果  " + m["state"])
    if row.get("issue"):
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
    t = row.get("transfer")
    if t and t.get("total"):
        label = (
            ("发出" if role == "campus" else "收到")
            if row["stage"] == "done"
            else "交换目录已到齐的文件"
        )
        lines.append(
            f"{label}  {t['ready']}/{t['total']} 份 · {quantity(t['ready_bytes'])} / {quantity(t['bytes'])}"
        )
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
            lines += [f"{x['file']}    {quantity(x['bytes'])}    {prefix}", f"SHA-256    {x['sha256']}"]
    return "\n".join(lines)
