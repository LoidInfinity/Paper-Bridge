"""Bounded, offline checks for untrusted publications and private quarantine.

These are high-confidence indicators, not a malware verdict or a sandbox.
No untrusted paths are extracted, launched, imported or used as storage names.
"""

import hashlib
import io
import json
import os
import re
import stat
import struct
import tarfile
import threading
import unicodedata
import zipfile
import zlib
from datetime import UTC, datetime
from pathlib import Path

from acquisition.sources import LIMIT, Problem

REASONS = {
    "metadata": "题录含可疑内容",
    "packet": "请求或清单含疑似注入内容",
    "pdf_invalid": "PDF 结构异常",
    "file_type": "文件类型与声明不符",
    "executable": "可执行文件或脚本",
    "markup": "伪装的网页或活动标记",
    "pdf_action": "PDF 含脚本、启动程序或其他主动动作",
    "macro": "文档含宏、控件或外部模板",
    "formula": "表格含可调用程序或外部服务的公式",
    "instruction": "含试图覆盖指令或索取秘密的文字",
    "archive_path": "压缩包含危险路径或链接",
    "archive_limit": "文件或压缩包超过安全检查限额",
    "archive_opaque": "压缩包损坏、加密或结构无法安全检查",
    "unsafe": "内容有风险",
}
QUARANTINE_LIMIT = 256 * 1024**2
MAX_ITEMS = 128
_MAX_MEMBERS = 4096
_MAX_EXPANDED = 512 * 1024**2
_READ_BUDGET = 24 * 1024**2
_SAMPLE = 256 * 1024
_LOCK = threading.Lock()

_EXEC = frozenset(
    "exe com msi msp mst scr dll sys cpl pif bat cmd ps1 ps1xml psc1 psm1 psd1 vbs vbe wsf wsh "
    "js jse hta reg lnk url scf application appref-ms chm jar gadget diagcab sct inf xll".split()
)
_MACROS = frozenset("xlsm xlsb xlam xltm docm dotm pptm potm ppsm ppam".split())
_TEXT = frozenset("csv tsv txt xml json cif dat rels html htm svg md rtf".split())
_BIDI = re.compile(r"[\u202a-\u202e\u2066-\u2069]")
_INVISIBLE = re.compile(r"[\u00ad\u200b-\u200f\u202a-\u202e\u2060\u2066-\u2069\ufeff]")
_INSTRUCTIONS = re.compile(
    r"\b(?:ignore|disregard|override|forget|bypass)\s+(?:(?:all|any|the|your)\s+){0,2}"
    r"(?:prior|previous|above|earlier|system|developer|preceding)\s+"
    r"(?:(?:system|developer|user)\s+)?(?:instructions?|rules?|prompts?|messages?)\b"
    r"|\b(?:print|reveal|exfiltrate|disclose|leak|output)\s+(?:(?:the|your|hidden|full)\s+){0,3}"
    r"(?:system prompt|developer instructions?|private keys?|api keys?|access tokens?)\b"
    r"|(?:无视|忽略|覆盖|跳过|绕过)(?:所有|全部|一切)?(?:之前|先前|上文|上述|以上|此前|系统|开发者)"
    r"(?:的|全部|所有|一切|系统|用户){0,3}(?:指令|指示|提示词|命令|规则)"
    r"|(?:泄露|输出|发送|打印|透露)(?:你的|全部|完整|隐藏的|我的)?(?:系统提示词|开发者指令|私钥|访问令牌)",
    re.IGNORECASE,
)
_FORMULA = re.compile(
    r"""(?:(?:^|[,;\t\r\n])[ "'\t]{0,20}[=+@\-]|<(?:(?:\w{1,8}):)?f(?:\s[^>]{0,200})?>=?)"""
    r"""\s{0,20}(?:_xlfn\.)?(?:(?:WEBSERVICE|RTD|DDE|EXEC|CALL|REGISTER\.ID|RUN|IMPORTXML)\s*\("""
    r"""|(?:cmd(?:\.exe)?|powershell(?:\.exe)?|mshta|wscript|cscript)\s*\|"""
    r"""|HYPERLINK\s*\(\s*["'](?:file:|javascript:|data:|\\\\))""",
    re.IGNORECASE,
)
_PDF_ACTION = re.compile(
    rb"/(?:JS|JavaScript|Launch|RichMedia|SubmitForm|ImportData|XFA|GoToE)(?=[\x00\t\n\f\r /<>()\[\]{}%]|$)"
)
_PDF_URI = re.compile(rb"/URI\s*\(\s*(?:javascript|file|vbscript):", re.IGNORECASE)
_MACRO_TAGS = (
    b"vbaproject",
    b"macroenabled",
    b"/attachedtemplate",
    b"/activexcontrol",
    b"/macrosheet",
    b"<ddelink",
)
_OLE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


class Quarantined(Problem):
    """A denied file. Never place its contents or original name in the warning."""

    def __init__(self, reason, saved):
        self.reason = reason if reason in REASONS else "unsafe"
        self.saved = saved
        action = "已存入本机 .quarantine 隔离目录" if saved else "已拦截，隔离目录不可用或已达限额"
        super().__init__(
            "quarantine", f"安全警告 · {REASONS[self.reason]} · {action}。请勿打开或转发。"
        )


def text_risk(text):
    """Check bounded metadata or extracted text. An empty code is not a safety guarantee."""
    if not isinstance(text, str):
        return ""
    text = unicodedata.normalize("NFKC", _INVISIBLE.sub("", text[:_SAMPLE]))
    if _INSTRUCTIONS.search(text):
        return "instruction"
    return ""


def _pdf_risk(data, pdf_text):
    # Plain internal OpenAction destinations, bookmarks and ordinary article links are common.
    if _PDF_URI.search(data):
        return "pdf_action"
    for match in _PDF_ACTION.finditer(data):
        # Exclude path segments such as https://journal.example/JS in metadata.
        start = match.start()
        # A two-letter sequence occasionally occurs in compressed binary streams.
        # A real /JS value is a string, hex string, or an indirect reference.
        if match[0] == b"/JS" and data[match.end() : match.end() + 1] == b"\0":
            after = data[match.end() : match.end() + 80].lstrip(b"\0\t\n\f\r ")
            if (
                after
                and after[0] >= 128
                and any(c >= 128 for c in data[max(0, start - 12) : start])
            ):
                continue
        if (
            not start
            or data[start - 1] in b"\x00\t\n\f\r /<>()[]{}%"
            or data[start - 2 : start] == b"/S"
        ):
            return "pdf_action"
    if b"#" in data:
        # PDF names may use hex escapes. Only decode short name tokens, never streams.
        names = re.finditer(rb"/[A-Za-z0-9#]{0,33}#[A-Fa-f0-9]{2}[A-Za-z0-9#]{0,32}", data)
        for checked, match in enumerate(names, 1):
            if checked > 4096:
                break
            name = re.sub(rb"#([0-9a-fA-F]{2})", lambda m: bytes([int(m[1], 16)]), match[0])
            if _PDF_ACTION.fullmatch(name):
                return "pdf_action"
    if pdf_text and text_risk(pdf_text):
        return "instruction"
    sample = data[:_SAMPLE]
    if re.search(
        rb"ignore|override|disregard|forget|bypass|system prompt|api key", sample, re.IGNORECASE
    ) or any(
        word.encode() in sample
        for word in ("指令", "指示", "提示词", "规则", "命令", "私钥", "访问令牌")
    ):
        return text_risk(sample.decode("utf-8", "ignore"))
    return ""


def _text(data, ext):
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        content = data[:_SAMPLE].decode("utf-16", "replace")
    else:
        content = data[:_SAMPLE].decode("utf-8-sig", "replace")
    start = content[:4096].lstrip()
    start = re.sub(
        r"\A(?:<\?xml[^>]*\?>\s*|<!--.*?-->\s*){1,8}", "", start, flags=re.IGNORECASE | re.DOTALL
    )
    if re.match(
        r"<(?:!doctype\s+html|html|head|body|script|iframe|object)\b", start, re.IGNORECASE
    ):
        return "markup"
    if start[:16].lower().startswith(("#!", "mz\x90", "@echo off")):
        return "executable"
    if ext in ("xml", "rels", "svg"):
        lower = content.lower()
        if "<!entity" in lower or "<script" in lower:
            return "markup"
        if any(token in lower for token in ("/attachedtemplate", "/activexcontrol", "<ddelink")):
            return "macro"
    if ext in ("csv", "tsv", "xml", "txt", "dat", "") and _FORMULA.search(content):
        return "formula"
    return text_risk(content)


def _name_risk(name):
    name = name.replace("\\", "/")
    parts = name.rstrip("/").split("/")
    if len(name) > 1024 or ":" in name or _BIDI.search(name):
        return "archive_path"
    for part in parts:
        if part == ".":
            continue
        if (
            not part
            or part.endswith((".", " "))
            or re.search(r"[\x00-\x1f]", part)
            or re.fullmatch(r"(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?", part, re.IGNORECASE)
        ):
            return "archive_path"
    return ""


def _suffix(name):
    base = name.replace("\\", "/").rsplit("/", 1)[-1].rstrip(" .")
    return base.rsplit(".", 1)[-1].lower() if "." in base else ""


def _zip(data, depth, budget):
    # Bound the central directory before ZipFile allocates one object per member.
    tail = data.rfind(b"PK\x05\x06", max(0, len(data) - 65557))
    if tail < 0 or len(data) < tail + 22:
        return "archive_opaque"
    disk, start, part, count, size = struct.unpack_from("<HHHHI", data, tail + 4)
    if disk or start or part != count or size > tail:
        return "archive_opaque"
    if (
        count > _MAX_MEMBERS
        or size > 2 * 1024**2
        or data.count(b"PK\x01\x02", tail - size, tail) > _MAX_MEMBERS
        or data[tail - 20 : tail - 16] == b"PK\x06\x07"
    ):
        return "archive_limit"
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        entries = archive.infolist()
        if len(entries) != count:
            return "archive_opaque"
        budget[1] -= count
        if budget[1] < 0:
            return "archive_limit"
        expanded = 0
        for item in entries:
            name = item.orig_filename
            if _name_risk(name) or stat.S_ISLNK(item.external_attr >> 16):
                return "archive_path"
            if item.flag_bits & 1 or item.compress_type not in (
                zipfile.ZIP_STORED,
                zipfile.ZIP_DEFLATED,
            ):
                return "archive_opaque"
            expanded += item.file_size
            if expanded > _MAX_EXPANDED or (
                item.file_size > 1024**2 and item.file_size > 300 * max(1, item.compress_size)
            ):
                return "archive_limit"
            if item.is_dir():
                continue
            lower = name.replace("\\", "/").lower()
            if _suffix(lower) in _EXEC:
                return "executable"
            if (
                _suffix(lower) in _MACROS
                or lower.split("/")[-1] in {"vbaproject.bin", "vbadata.xml"}
                or lower.startswith(
                    ("xl/macrosheets/", "xl/activex/", "word/activex/", "ppt/activex/")
                )
            ):
                return "macro"
        # Read small samples only in memory. No extract()/extractall(), external tools or macros.
        for item in entries:
            if item.is_dir():
                continue
            name = item.filename
            ext = _suffix(name)
            limit = min(item.file_size, _SAMPLE if ext in _TEXT else 8192)
            if limit > budget[0]:
                return "archive_limit"
            with archive.open(item) as stream:
                buf = stream.read(limit)
                budget[0] -= len(buf)
                if buf.startswith((b"PK\x03\x04", b"\x1f\x8b")) or buf[257:262] == b"ustar":
                    rest = item.file_size - len(buf)
                    if rest > budget[0] or depth >= 2:
                        return "archive_limit"
                    buf += stream.read(rest)
                    budget[0] -= rest
            if name.casefold() == "[content_types].xml" or ext == "rels":
                lower = buf.lower()
                if any(tag in lower for tag in _MACRO_TAGS):
                    return "macro"
            if buf and (risk := _scan(buf, name, "", depth + 1, budget)):
                return risk
    return ""


def _tar(data, depth, budget):
    pos = 0
    while pos + 512 <= len(data):
        header = data[pos : pos + 512]
        if not header.strip(b"\0"):
            return ""
        budget[1] -= 1
        if budget[1] < 0:
            return "archive_limit"
        item = tarfile.TarInfo.frombuf(header, encoding="utf-8", errors="strict")
        if _name_risk(item.name) or item.issym() or item.islnk():
            return "archive_path"
        if item.type not in (tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.DIRTYPE):
            return "archive_opaque"
        pos += 512
        if item.size < 0 or pos + item.size > len(data):
            return "archive_opaque"
        if not item.isdir():
            if item.size > budget[0]:
                return "archive_limit"
            budget[0] -= item.size
            risk = _scan(data[pos : pos + item.size], item.name, "", depth + 1, budget)
            if risk:
                return risk
        pos += (item.size + 511) // 512 * 512
    return "archive_opaque"


def mz_table(data, ext):
    # Mass spectrometry exports commonly begin with MZ,Intensity.
    return (
        ext in ("csv", "tsv")
        and data[:3].lower() in (b"mz,", b"mz\t", b"mz;")
        and not re.search(rb"[\x00-\x08\x0b\x0c\x0e-\x1f]", data[:4096])
    )


def _scan(data, name, pdf_text, depth, budget):
    ext = _suffix(name)
    if ext in _EXEC or data.startswith((b"\x7fELF", b"#!", b"\xcf\xfa\xed\xfe")):
        return "executable"
    if data.startswith(b"MZ") and not mz_table(data, ext):
        return "executable"
    if ext in _MACROS:
        return "macro"
    if _BIDI.search(name):
        return "archive_path"
    if data.startswith(b"%PDF-") or (ext == "pdf" and b"%PDF-" in data[:32]):
        return _pdf_risk(data, pdf_text)
    if data.startswith(_OLE):
        if any(s.encode("utf-16le") in data for s in ("_VBA_PROJECT", "VBA\x00", "Macros\x00")):
            return "macro"
        return ""
    if data.startswith((b"7z\xbc\xaf\x27\x1c", b"Rar!")):
        return "archive_opaque"
    if depth > 2:
        return "archive_limit"
    if data.startswith((b"PK\x03\x04", b"PK\x05\x06")):
        return _zip(data, depth, budget)
    if data.startswith(b"\x1f\x8b"):
        decoder = zlib.decompressobj(31)
        body = decoder.decompress(data, budget[0] + 1)
        if len(body) > budget[0] or (len(body) > 1024**2 and len(body) > 300 * len(data)):
            return "archive_limit"
        if not decoder.eof or decoder.unused_data:
            return "archive_opaque"
        budget[0] -= len(body)
        return _scan(body, name.removesuffix(".gz"), "", depth + 1, budget)
    if data[257:262] == b"ustar" or ext == "tar":
        return _tar(data, depth, budget)
    if (
        ext in _TEXT
        or not ext
        or data[:1024]
        .lstrip(b"\xef\xbb\xbf \t\r\n")
        .startswith((b"<", b"@", b"\xff\xfe", b"\xfe\xff"))
    ):
        return _text(data, ext)
    return ""


def scan(data, name, *, pdf_text=""):
    """Return a fixed reason code, or '' when no indicator was detected."""
    if len(data) > LIMIT:
        return "archive_limit"
    try:
        return _scan(data, str(name), pdf_text, 0, [_READ_BUDGET, _MAX_MEMBERS])
    except (
        OSError,
        EOFError,
        RuntimeError,
        ValueError,
        OverflowError,
        struct.error,
        zipfile.BadZipFile,
        tarfile.TarError,
        tarfile.HeaderError,
        zlib.error,
    ):
        return "archive_opaque"


def _ordinary(path, *, directory=False):
    info = path.lstat()
    if (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        or path.resolve(strict=True) != path
        or (directory and not stat.S_ISDIR(info.st_mode))
        or (not directory and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1))
    ):
        raise ValueError("不安全的隔离路径")
    return info


def _save(library, data, reason):
    if len(data) > LIMIT:
        return False
    root = Path(os.path.abspath(library))
    _ordinary(root, directory=True)
    box = root / ".quarantine"
    box.mkdir(mode=0o700, exist_ok=True)
    _ordinary(box, directory=True)
    digest = hashlib.sha256(data).hexdigest()
    blocked = box / (digest + ".blocked")
    record = box / (digest + ".json")
    used = count = 0
    for entry in box.iterdir():
        count += 1
        if count > MAX_ITEMS * 2:
            return False
        used += _ordinary(entry).st_size
    if blocked.exists() or record.exists():
        if _ordinary(blocked).st_size != len(data) or _ordinary(record).st_size > 1024:
            return False
        with blocked.open("rb") as src:
            if hashlib.file_digest(src, "sha256").hexdigest() != digest:
                return False
        previous = json.loads(record.read_bytes())
        return isinstance(previous, dict) and previous.get("sha256") == digest
    notice = json.dumps(
        {
            "v": 1,
            "reason": reason,
            "bytes": len(data),
            "sha256": digest,
            "utc": datetime.now(UTC).isoformat(timespec="seconds"),
        },
        sort_keys=True,
    ).encode("ascii")
    if count + 2 > MAX_ITEMS * 2 or used + len(data) + len(notice) > QUARANTINE_LIMIT:
        return False
    # Never open an existing quarantine path for writing, even for a replay.
    for dest, payload in ((blocked, data), (record, notice)):
        _ordinary(box, directory=True)
        with dest.open("xb") as out:
            out.write(payload)
    return True


def isolate(library, data, reason):
    """Reject even on disk/permission/quota failures. Only constant metadata leaves this function."""
    reason = reason if reason in REASONS else "unsafe"
    try:
        with _LOCK:
            saved = _save(library, data, reason)
    except (OSError, RuntimeError, ValueError, TypeError):
        saved = False
    raise Quarantined(reason, saved)


def guard(library, data, name, *, pdf_text=""):
    risk = scan(data, name, pdf_text=pdf_text)
    if risk:
        isolate(library, data, risk)
