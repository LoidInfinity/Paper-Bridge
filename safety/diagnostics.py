"""Bounded, private diagnostics. Never record caller messages or raw exceptions."""

import json
import os
import re
import stat
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from safety.inbound import _MESSAGES
from version import VERSION

MAX_BYTES = 256 * 1024
KEEP = 4
_FOLDER = ".paperbridge-logs"
_LOCK = threading.Lock()
_ROLES = {"client": "发起端", "campus": "校内端", "local": "本地获取"}
_EVENTS = {
    "stage": "任务进度",
    "received": "收到任务或回执",
    "blocked": "已拦截",
    "invalid": "校验未通过",
    "failed": "操作失败",
    "started": "已启动",
    "stopped": "已停止",
    "retry": "重试",
    "paper": "文献处理",
    "notice": "状态提示",
    "connection": "连接状态",
    "scan": "安全检查",
}
# Keep the importing modules out of this dependency graph. Unrecognised codes
# become a single placeholder even if their contents look like an identifier.
_CODES = {
    "": "",
    "unknown": "其他",
    "new": "待发出",
    "sent": "已发出",
    "seen": "已接收",
    "running": "正在获取",
    "sending": "正在回传",
    "waiting": "文件同步中",
    "done": "已完成",
    "paused": "已中断",
    "expired": "任务过期",
    "quarantined": "已隔离",
    "quarantine": "安全隔离",
    "attachment": "仅取附件",
    "manual": "需浏览器处理",
    "review": "待核对",
    "missing": "未取得全文",
    "error": "处理失败",
    "ambiguous": "需指定 DOI",
    "input": "输入有误",
    "stopped": "已停止",
    "network": "连接异常",
    "mismatch": "文章页 DOI 不一致",
    "other_doi": "首页含其他 DOI",
    "identity": "首页未匹配题名或 DOI",
    "short": "页数不足",
    "single": "单页文件",
    "sparse": "正文文字不足",
    "preview_pdf": "疑似附件或预览",
    "rate": "网站限流",
    "challenge": "网站要求验证",
    "access": "访问被拒绝",
    "preview": "订阅预览",
    "busy": "服务繁忙",
    "corrupt": "文件损坏",
    "notpdf": "未返回 PDF",
    "size": "文件超限",
    "format": "格式有误",
    "attachment_error": "附件处理失败",
    "target": "未找到指定附件",
    "no_link": "未找到正文入口",
    "browser": "浏览器自动化",
    "browser_fail": "浏览器自动化失败",
    "api": "索引查询失败",
    "http": "网站响应异常",
    "invalid": "地址校验失败",
    "executable": "可执行文件或脚本",
    "markup": "伪装的网页或活动标记",
    "pdf_action": "PDF 含主动动作",
    "pdf_invalid": "PDF 结构异常",
    "file_type": "文件类型与声明不符",
    "macro": "文档含宏或外部控件",
    "formula": "表格可能调用外部服务",
    "instruction": "疑似不可信指令",
    "archive_path": "压缩包路径异常",
    "archive_limit": "压缩包超限",
    "archive_opaque": "压缩包无法安全检查",
    "unsafe": "内容有风险",
    "transfer": "文件传输",
    "auth": "配对或认证",
    "stage": "进度更新",
    "startup": "启动",
    "sync": "同步",
    "send": "发送",
    "again": "补发",
    "tick": "检查通道",
    "stop": "停止",
    "ping": "连通测试",
    "pong": "双向连通",
    "metadata": "题录或清单内容",
    "packet": "请求或回执包",
    "connected": "已连接",
    "disconnected": "未连接",
    "relay": "中继",
    "direct": "直连",
    "timeout": "请求超时",
    "verified": "已核验",
    "cache": "复用存档",
    "recheck": "复核候选",
    **_MESSAGES,
}
_EXCEPTIONS = frozenset(
    "Exception OSError IOError FileNotFoundError PermissionError FileExistsError IsADirectoryError "
    "NotADirectoryError ValueError TypeError KeyError IndexError RuntimeError InterruptedError "
    "ConnectionError TimeoutError ConnectionResetError ConnectionRefusedError "
    "ConnectionAbortedError BrokenPipeError SSLError HTTPError HTTPException RequestException "
    "URLError Timeout ReadTimeout ConnectTimeout OperationalError DatabaseError JSONDecodeError "
    "UnicodeError UnicodeDecodeError UnicodeEncodeError InvalidTag Problem Quarantined "
    "InboundError BadZipFile PdfiumError TclError CalledProcessError TimeoutExpired".split()
)
_CODES.update({name: name for name in _EXCEPTIONS})
_NUMBERS = {
    "rev": "回执",
    "ms": "耗时(ms)",
    "files": "文件数",
    "size": "字节数",
    "pages": "页数",
    "attempts": "尝试次数",
    "pending": "待处理",
}
_BASE = {"ts", "version", "role", "event", "job", "code", "warning"}
_TIME = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}[+-][0-9]{2}:[0-9]{2}"
)
_VERSION = re.compile(
    r"[0-9]{1,8}(?:\.[0-9]{1,8}){2}(?:-(?:alpha|beta|rc)\.[0-9]{1,8}(?:\.dev\.[0-9]{1,8})?)?"
)
_ERRORS = (OSError, RuntimeError, ValueError, TypeError, OverflowError)


def _number(value):
    return type(value) is int and 0 <= value < 2**63


def _valid(row):
    if not isinstance(row, dict) or set(row) - _NUMBERS.keys() != _BASE:
        return False
    if not all(type(row[key]) is str for key in _BASE - {"warning"}):
        return False
    return (
        row["role"] in _ROLES
        and row["event"] in _EVENTS
        and row["code"] in _CODES
        and type(row["warning"]) is bool
        and _TIME.fullmatch(row["ts"])
        and _VERSION.fullmatch(row["version"])
        and re.fullmatch(r"(?:[a-f0-9]{8})?", row["job"])
        and all(_number(row[key]) for key in row.keys() & _NUMBERS.keys())
    )


def _check(path, *, directory=False, missing=False):
    try:
        info = path.lstat()
    except FileNotFoundError:
        if missing:
            return None
        raise
    regular = stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    allowed = stat.S_ISDIR(info.st_mode) if directory else regular
    if not allowed or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError("不安全的日志路径")
    return info


def _open(path, flags, create=False):
    before = _check(path, missing=create)
    flags |= getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    if before is None:
        try:
            fd = os.open(path, flags | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            # Another process may have just created the lock.
            return _open(path, flags)
    else:
        fd = os.open(path, flags)
    try:
        current = os.fstat(fd)
        if (
            current.st_nlink != 1
            or not stat.S_ISREG(current.st_mode)
            or not os.path.samestat(current, _check(path))
            or (before is not None and not os.path.samestat(before, current))
            or path.resolve(strict=True) != path
        ):
            raise ValueError("日志文件已变化")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _directory(root, write):
    if not root:
        raise ValueError("缺少日志目录")
    root = Path(root).absolute()
    folder = root / _FOLDER
    if os.name == "nt" and str(root).startswith("\\\\"):
        raise ValueError("日志目录已重定向")
    if _check(root, directory=True, missing=write) is None:
        if root.parent.resolve() != root.parent:
            raise ValueError("日志目录已重定向")
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        _check(root, directory=True)
    if root.resolve(strict=True) != root:
        raise ValueError("日志目录已重定向")
    if write:
        folder.mkdir(mode=0o700, exist_ok=True)
    _check(folder, directory=True)
    if folder.resolve(strict=True) != folder:
        raise ValueError("日志目录已重定向")
    return folder


@contextmanager
def _locked(root, *, write):
    # No unbounded lock waits on a UI thread. OS locks are released after a crash.
    if not _LOCK.acquire(timeout=0.2):
        raise TimeoutError
    try:
        folder = _directory(root, write)
        fd = _open(folder / ".lock", os.O_RDWR, create=write)
        try:
            if os.name == "nt":
                import msvcrt
            else:
                import fcntl
            deadline = time.monotonic() + 0.1
            while True:
                try:
                    if os.name == "nt":
                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    else:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.005)
            yield [
                folder / ("events.jsonl" if n == 0 else f"events.{n}.jsonl") for n in range(KEEP)
            ]
        finally:
            os.close(fd)
    finally:
        _LOCK.release()


def emit(root, role, event, *, job="", code="", warning=False, **fields) -> bool:
    """Append one redacted event. Failure must never interrupt collection or receipt."""
    try:
        if role not in _ROLES or event not in _EVENTS:
            return False
        job_ok = type(job) is str and re.fullmatch("[0-9a-fA-F]{8,64}", job)
        row = {
            "role": role,
            "event": event,
            "code": code if type(code) is str and code in _CODES else "unknown",
            "job": job[:8].lower() if job_ok else "",
            "warning": warning is True or event == "blocked",
            "version": VERSION,
            **{key: fields[key] for key in _NUMBERS if _number(fields.get(key))},
        }
        with _locked(root, write=True) as paths:
            row["ts"] = datetime.now().astimezone().isoformat(timespec="milliseconds")
            if not _valid(row):
                return False
            line = json.dumps(row, separators=(",", ":")).encode("ascii") + b"\n"
            current = _check(paths[0], missing=True)
            if current and current.st_size + len(line) + 1 > MAX_BYTES:
                existing = [_check(p, missing=True) for p in paths]
                for n in range(len(paths) - 1, 0, -1):
                    if existing[n - 1] is not None:
                        paths[n - 1].replace(paths[n])
            fd = _open(paths[0], os.O_RDWR | os.O_APPEND, create=True)
            try:
                # A crash can leave a truncated final line. Keep the next row parseable.
                if os.fstat(fd).st_size:
                    os.lseek(fd, -1, os.SEEK_END)
                    if os.read(fd, 1) != b"\n":
                        line = b"\n" + line
                return os.write(fd, line) == len(line)
            finally:
                os.close(fd)
    except _ERRORS:
        return False


def recent(root, limit=300, *, warnings_only=False):
    """Return validated records newest first. Ignore malformed lines, never echo them."""
    if type(limit) is not int or limit < 1:
        return []
    result = []
    try:
        with _locked(root, write=False) as paths:
            chunks = []
            for path in paths:
                info = _check(path, missing=True)
                if info and 0 < info.st_size <= MAX_BYTES:
                    with os.fdopen(_open(path, os.O_RDONLY), "rb") as stream:
                        chunks.append(stream.read(MAX_BYTES))
        for chunk in chunks:
            for line in reversed(chunk.split(b"\n")):
                if not line or len(line) > 1024:
                    continue
                try:
                    row = json.loads(line.decode("ascii"))
                except (ValueError, RecursionError):
                    continue
                if _valid(row) and (not warnings_only or row["warning"]):
                    result.append(row)
                    if len(result) >= limit:
                        return result
    except _ERRORS:
        pass
    return result


def format_entry(row) -> str:
    """Plain text only. Revalidate even if a caller did not use recent()."""
    if not _valid(row):
        return "无效日志记录"
    parts = [row["ts"].replace("T", " "), _ROLES[row["role"]]]
    if row["warning"]:
        parts.append("警告")
    parts.append(_EVENTS[row["event"]])
    if row["code"]:
        label = _CODES[row["code"]]
        parts.append(label if label == row["code"] else f"{label} ({row['code']})")
    if row["job"]:
        parts.append("任务 " + row["job"])
    parts.extend(f"{label} {row[k]}" for k, label in _NUMBERS.items() if k in row)
    parts.append(row["version"])
    return " · ".join(parts)
