"""Classify and store research attachments. Never execute or unpack downloads."""

import hashlib
import io
import json
import re
import zipfile
from email.message import Message
from pathlib import Path
from urllib.parse import unquote, urlsplit

from acquisition.sources import DATA_LABEL, LIMIT, Problem, article_info, clean_url
from safety import quarantine
from safety.inbound import InboundError, validate_text

TABLES = {
    "xlsx",
    "xls",
    "tsv",
    "csv",
    "ods",
    "dat",
    "json",
    "txt",
    "mat",
    "h5",
    "hdf5",
    "cif",
    "npz",
    "npy",
    "sav",
    "dta",
    "opj",
    "opju",
    "xml",
}
OFFICE = {
    "xlsx": "xl/workbook.xml",
    "docx": "word/document.xml",
    "pptx": "ppt/presentation.xml",
    "ods": "content.xml",
}
ARCHIVES = {"zip", "gz", "7z", "tar", "rar"}
VIDEO = {"mov", "mp4", "webm", "avi"}
KNOWN = TABLES | ARCHIVES | VIDEO | {"doc", "docx", "ppt", "pptx", "pdf"}
TYPES = {
    "application/pdf": "pdf",
    "application/zip": "zip",
    "application/msword": "doc",
    "application/vnd.ms-excel": "xls",
    "text/csv": "csv",
    "text/tab-separated-values": "tsv",
    "text/plain": "txt",
}
CAP = 250 * 1024 * 1024
MAX_FILES = 24
PATH_SUFFIX = re.compile(
    r"/(pdf|mov|mp4|webm|avi|xlsx?|csv|tsv|zip|docx?|pptx?|dat|json|txt|mat|h5|hdf5|"
    r"cif|npz|npy|sav|dta|opj|opju|xml)/",
    re.I,
)


def suffix(path):
    return Path(path).suffix.lower().lstrip(".")


def url_suffix(url):
    """Some publishers expose files as ``.../pdf/id/`` without an extension."""
    path = urlsplit(url).path
    ext = suffix(path)
    if ext:
        return ext
    match = PATH_SUFFIX.search(path)
    return match.group(1).lower() if match else ""


def _supplementary_landing(url):
    parts = urlsplit(url)
    return (
        (parts.hostname or "").lower() == "iopscience.iop.org"
        and parts.path.rstrip("/").lower().endswith("/data")
    )


def _mdpi_supplement(url):
    parts = urlsplit(url)
    return (parts.hostname or "").lower() == "www.mdpi.com" and bool(
        re.search(r"/s\d+$", parts.path, re.I)
    )


def _frontiers_supplements(web, article_url):
    parts = urlsplit(article_url)
    if not (parts.hostname or "").lower().endswith("frontiersin.org"):
        return {}
    match = re.search(r"/articles/(10\.3389/[^/]+)", parts.path)
    if not match:
        return {}
    article_id = unquote(match.group(1)).rsplit(".", 1)[-1]
    if not article_id.isdigit():
        return {}
    api = "https://www.frontiersin.org/api/v4/articles/" + article_id + "/supplemental-data"
    try:
        data, _ = web.get(api, 2 * 1024 * 1024)
        items = json.loads(data.decode("utf-8"))
    except (Problem, OSError, ValueError, UnicodeError):
        return {}
    links = {}
    if isinstance(items, list):
        for item in items:
            if not isinstance(item, dict):
                continue
            url = item.get("downloadUrl")
            name = item.get("name")
            if isinstance(url, str) and url.startswith(("http://", "https://")):
                links[url] = str(name or "Supplementary material")[:120]
    return links


def discover(web, article_url, links):
    """Expand supplementary landing pages and publisher APIs into file URLs."""
    result = {}
    for url, label in links.items():
        if _supplementary_landing(url):
            try:
                data, at = web.get(url)
                page = article_info(data, at)
            except (Problem, OSError, ValueError, UnicodeError):
                page = {}
            files = {}
            for source in (page.get("si", {}), page.get("other", {})):
                for link, file_label in source.items():
                    if url_suffix(link) in KNOWN:
                        files[link] = file_label
            if files:
                result.update(files)
                continue
        result[url] = label
    for url, label in _frontiers_supplements(web, article_url).items():
        result.setdefault(url, label)
    return result


def filename(url, headers):
    msg = Message()
    msg["Content-Disposition"] = headers.get("Content-Disposition", "")
    name = msg.get_filename() or unquote(urlsplit(url).path.rsplit("/", 1)[-1])
    return re.sub(r"[^\w.()+ -]", "_", name)[:220]


def category(ext, label):
    if DATA_LABEL.search(label):
        return "源数据候选"
    if ext in TABLES:
        return "数据文件"
    if ext in ARCHIVES:
        return "压缩包"
    if ext in VIDEO:
        return "媒体"
    return "补充材料"


def priority(pair):
    url, label = pair
    ext = url_suffix(url)
    if DATA_LABEL.search(label + " " + url):
        return 0
    if ext in TABLES | ARCHIVES:
        return 1
    if ext in VIDEO:
        return 4
    return 2


def inspect_file(buf, name, headers, pdf_reader):
    start = buf[:1024].lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    mime = headers.get("Content-Type", "").split(";")[0].strip().lower()
    if (
        not start
        or start.startswith(
            (b"<!doctype html", b"<html", b"<head", b"<body", b"<script", b"\x7felf")
        )
        or (start.startswith(b"mz") and not quarantine.mz_table(start, suffix(name)))
        or mime in ("text/html", "application/xhtml+xml")
    ):
        raise Problem("format", "附件为网页、空文件或不允许的格式")
    ext = suffix(name)
    if ext not in KNOWN:
        ext = TYPES.get(mime, "")
    details = {}
    if buf.startswith(b"%PDF-"):
        if ext and ext != "pdf":
            raise Problem("format", "附件扩展名和 PDF 内容不符")
        ext = "pdf"
        details = pdf_reader(buf, si=True)
    elif buf.startswith(b"PK"):
        if ext not in (set(OFFICE) | {"zip", "npz", ""}):
            raise Problem("format", "文件名与压缩格式不一致")
        try:
            with zipfile.ZipFile(io.BytesIO(buf)) as archive:
                names = archive.namelist()
                if not ext:
                    ext = next((k for k, v in OFFICE.items() if v in names), "zip")
                if ext in OFFICE and OFFICE[ext] not in names:
                    raise Problem("format", "Office 文件目录结构不正确")
                if ext == "xlsx":
                    details["sheets"] = sum(
                        bool(re.fullmatch(r"xl/worksheets/sheet\d+\.xml", x)) for x in names
                    )
                    if not details["sheets"]:
                        raise Problem("format", "工作簿没有可识别工作表")
                if ext == "zip":
                    details["entries"] = len(names)
                    details["data_files"] = [x[:160] for x in names if suffix(x) in TABLES][:80]
                if ext in OFFICE:
                    details["data_files"] = [x[:160] for x in names if "/embeddings/" in x][:80]
                details["verified"] = "ZIP 目录结构，未解压"
        except (ValueError, zipfile.BadZipFile, NotImplementedError, UnicodeError) as e:
            raise Problem("format", "ZIP 或 Office 包损坏") from e
    elif buf.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1") and ext in ("doc", "xls", "ppt"):
        details["verified"] = "复合文档标记"
    elif ext in TABLES - {"xls", "xlsx", "ods", "npz"}:
        if (
            ext in ("csv", "tsv", "txt", "json", "cif", "xml")
            and b"\0" in buf[:1024]
            and not buf.startswith((b"\xff\xfe", b"\xfe\xff"))
        ):
            raise Problem("format", "文本附件疑似为二进制文件")
        if ext in ("csv", "tsv") and not any(
            delim in buf[:8192] for delim in [b",", b"\t", b";", b"\n"]
        ):
            raise Problem("format", "数据文件缺少行或字段分隔符")
        if ext == "json":
            try:
                obj = json.loads(buf)
                if isinstance(obj, dict) and ("error" in obj or "errors" in obj):
                    raise Problem("format", "接口返回错误信息")
            except (ValueError, RecursionError) as exc:
                raise Problem("format", "JSON 格式不正确") from exc
        details["verified"] = "文件类型及基本内容筛查"
    elif ext in VIDEO:
        if not (
            buf[4:8] in (b"ftyp", b"moov", b"mdat", b"wide", b"free")
            or buf[:4] in (b"RIFF", b"\x1aE\xdf\xa3")
        ):
            raise Problem("format", "媒体文件头不匹配")
        details["verified"] = "媒体文件标记"
    elif ext in {"gz", "7z", "rar", "tar"}:
        if not (
            buf.startswith((b"\x1f\x8b", b"7z\xbc\xaf\x27\x1c", b"Rar!"))
            or buf[257:262] == b"ustar"
        ):
            raise Problem("format", "未识别压缩文件头")
        details["verified"] = "压缩标记，未解压"
    else:
        raise Problem("format", "未识别的附件格式或文件头不符")
    details.update(ext=ext, bytes=len(buf), sha256=hashlib.sha256(buf).hexdigest(), original=name)
    return details


def archive_file(folder, r, buf, name, label, url, headers, save, pdf_reader):
    try:
        validate_text(name)
        validate_text(label, multiline=True)
    except InboundError:
        quarantine.isolate(folder.parent, buf, "metadata")
    if name.casefold().endswith(".blocked"):
        raise InboundError("unsafe_path")
    if url and buf[:1024].lstrip(b"\xef\xbb\xbf \t\r\n").lower().startswith(
        (b"<!doctype html", b"<html", b"<head", b"<body")
    ):
        # Do not archive a site's login/error page (which may contain session data).
        raise Problem("format", "服务器返回网页，未获得附件")
    if not buf.startswith(b"%PDF-"):
        quarantine.guard(folder.parent, buf, name)
    try:
        details = inspect_file(buf, name, headers, pdf_reader)
    except quarantine.Quarantined as exc:
        quarantine.isolate(folder.parent, buf, exc.reason)
    digest = details["sha256"]
    if digest == r.get("main", {}).get("sha256"):
        raise Problem("format", "与正文重复")
    for item in r["supplements"]:
        if digest == item["sha256"]:
            return item
    ext = details["ext"]
    group = category(ext, label + " " + name)
    prefix = "DATA" if group in ("源数据候选", "数据文件") and ext != "pdf" else "SI"
    dest = prefix + "-" + digest[:12] + "." + ext
    details.update(file=dest, category=group, source=clean_url(url) if url else "", label=label)
    save(folder / dest, buf)
    r["supplements"].append(details)
    return details


def collect(web, folder, r, links, note, save, pdf_reader, video=False):
    entries = []
    r["attachment_tasks"] = entries
    attempts = 0
    used = 0
    processed = set()
    for url, label in sorted(links.items(), key=priority):
        ext = url_suffix(url)
        source = clean_url(url)
        if not source or source in processed or source == r.get("article"):
            continue
        processed.add(source)
        item = dict(url=source, label=label, status="待检查")
        entries.append(item)
        old = next((x for x in r["supplements"] if x.get("source") == source), None)
        if old:
            item.update(status="已缓存", file=old["file"])
            continue
        if ext in VIDEO and not video:
            item.update(status="仅链接", reason="未启用媒体")
            continue
        if (
            ext not in KNOWN
            and "type=supplementary" not in url.lower()
            and not re.search(r"/(?:files?|download|suppl_file)(?:/|\?|$)|\bmmc\d", url, re.I)
            and not _mdpi_supplement(url)
        ):
            item.update(status="仅链接", reason="需在浏览器查看")
            continue
        if attempts >= MAX_FILES or used >= CAP:
            item.update(status="待补取", reason="本次附件数量或容量达到上限")
            continue
        attempts += 1
        try:
            note("attachment", "查找附件 " + label[:60], url)
            buf, final = web.get(url, min(LIMIT, CAP - used))
            used += len(buf)
            headers = web.headers
            original = filename(final, headers)
            if suffix(original) not in KNOWN and ext in KNOWN:
                original = filename(url, {})
            saved = archive_file(folder, r, buf, original, label, url, headers, save, pdf_reader)
            item.update(status="已保存", file=saved["file"])
            note("supplement", saved["category"] + " · " + saved["file"], url)
        except quarantine.Quarantined as exc:
            item.update(status="已隔离" if exc.saved else "已拦截", reason=str(exc))
            r["excluded"] = exc.reason
            note("quarantine", str(exc))
        except Problem as exc:
            item.update(status="待补取", reason=str(exc))
            note(exc.code, str(exc), getattr(exc, "site_url", url))
        except (ValueError, UnicodeError, OSError) as exc:
            item.update(status="待补取", reason=type(exc).__name__)
            note("attachment_error", type(exc).__name__, url)


def report(folder, r, save):
    tasks = r.get("attachment_tasks", [])
    pending = sum(i["status"] == "待补取" for i in tasks)
    count = len(r.get("supplements", []))
    manual = sum(i["status"] == "仅链接" for i in tasks)
    r["attachment_summary"] = (
        f"{count} 份"
        + (
            f" · 安全拦截 {blocked} 份"
            if (blocked := sum(i["status"] in ("已隔离", "已拦截") for i in tasks))
            else ""
        )
        + (f" · 待补 {pending}" if pending else "")
        + (f" · 链接 {manual}" if manual else "")
    )
    lines = [
        r.get("title") or r["input"],
        r.get("doi", ""),
        "",
        r["attachment_summary"],
        "",
        "数据可用性声明（原文节选）",
        r.get("availability") or "未从页面提取到声明，建议查看原文。",
        "",
        "已保存附件",
    ]
    for i in r.get("supplements", []):
        lines.extend(
            [
                f"{i['file']}  {i.get('category', '补充材料')}  {i.get('original', '')}  {i['bytes']} B",
                i.get("label", ""),
                i.get("source", "") or "本地导入",
                "SHA-256 " + i["sha256"],
            ]
        )
        if i.get("sheets"):
            lines.append("工作表数量 " + str(i["sheets"]))
        if i.get("data_files"):
            lines.extend(["文件内嵌对象或数据候选（最多 80 项）", *i["data_files"]])
        lines.append("")
    lines.append("待处理及外部链接")
    for i in tasks:
        if i["status"] in ("已隔离", "已拦截"):
            lines.append(i["status"] + "  " + i["reason"])
        elif i["status"] in ("仅链接", "待补取"):
            lines.extend([i["status"] + "  " + i["label"] + "  " + i.get("reason", ""), i["url"]])
    for i in r.get("data_refs", []):
        lines.extend([i["label"], i["url"]])
    lines.extend(["", "文件分类依据链接、标签及文件格式。源数据内容及附件完整性需对照论文核实。"])
    save(folder / "attachments.txt", "\n".join(lines).encode("utf-8-sig"))
