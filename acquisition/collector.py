"""PaperBridge: sequential local PDF collection and verification."""

import argparse
import hashlib
import json
import os
import re
import stat
import sys
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

import pypdfium2 as pdfium

from acquisition import attachments, browser_fallback
from acquisition import paper_versions as editions
from acquisition.pdf_identity import layout_title, numbered_body, print_match
from acquisition.sources import (
    LIMIT,
    Problem,
    Web,
    article_info,
    clean_url,
    cnki_doi_url,
    cnki_resolution_target,
    crossref_title,
    doi_url,
    host,
    is_cnki,
    norm,
    open_locations,
    parse_input,
    pmc_files,
    publisher_pdf,
    site_key,
)
from safety import diagnostics, quarantine
from safety.inbound import InboundError, validate_text
from version import VERSION

HOME = (
    Path(sys.executable).resolve().parent
    if getattr(sys, "frozen", False)
    else Path(__file__).resolve().parents[1]
)
LIB = HOME / "library"
STATUS = {
    "attachment": "仅取附件",
    "done": "已核验",
    "manual": "需浏览器处理",
    "review": "待核对",
    "missing": "未取得全文",
    "error": "处理失败",
    "ambiguous": "需指定 DOI",
    "input": "输入有误",
    "stopped": "已停止",
    "network": "连接异常",
    "quarantine": "安全拦截",
}


def stamp():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def sha(data):
    return hashlib.sha256(data).hexdigest()


def slug(value):
    text = re.sub(r"[^a-zA-Z0-9._-]+", "_", value).strip("_.")[:74]
    return (text or "paper") + "-" + sha(value.encode())[:10]


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, suffix=".part") as f:
        temp = Path(f.name)
        try:
            f.write(data)
        except BaseException:
            f.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def write_json(path, value):
    save(path, json.dumps(value, ensure_ascii=False, indent=2).encode("utf-8"))


_PDF_LOCK = threading.Lock()


def inspect_pdf(data, doi="", title="", expected=0, si=False, *, identity=None, author=""):
    # PDFium is process-global. Local and bridge workers may run concurrently.
    if b"%PDF-" in data[:32]:
        risk = quarantine.scan(data, "article.pdf")
        if risk:
            raise quarantine.Quarantined(risk, False)
    with _PDF_LOCK:
        return _inspect_pdf(data, doi, title, expected, si, identity, author)


def _inspect_pdf(data, doi, title, expected, si, identity, author):
    if b"%PDF-" not in data[:32]:
        raise Problem("notpdf", "服务器未返回 PDF 文档")
    if b"%%EOF" not in data[-4096:]:
        raise Problem("corrupt", "下载文件不完整，缺少 PDF 结束标记")
    try:
        doc = pdfium.PdfDocument(data)
        try:
            n = len(doc)
            if not 0 < n <= 3000:
                raise Problem("corrupt", "异常页数")

            def extract(index):
                page = doc[index]
                try:
                    tp = page.get_textpage()
                    try:
                        return tp.get_text_bounded()[:18000]
                    finally:
                        tp.close()
                finally:
                    page.close()

            if pdfium.raw.FPDFDoc_GetJavaScriptActionCount(doc) > 0:
                raise quarantine.Quarantined("pdf_action", False)
            # Scan ordinary papers page by page. Bound work on long supplements,
            # retaining the identity pages and covering the rest at even intervals.
            sample = {}
            scanned = {}
            identity_pages = {0, min(1, n - 1), n // 2, n - 1}
            indices = set(range(n)) if n <= 64 else {i * (n - 1) // 63 for i in range(64)}
            previous = ""
            for i in sorted(indices | identity_pages):
                content = extract(i)
                risk = quarantine.text_risk(previous + "\n" + content)
                if risk:
                    raise quarantine.Quarantined(risk, False)
                previous = content[-160:] if i + 1 in indices else ""
                if not si or doi:
                    scanned[i] = content
                if i in identity_pages:
                    sample[i] = content
            front = sample[0][:6500]
            title_pages = [front]
            if n > 1:
                # A scanned cover can contain OCR errors while the thesis title
                # page immediately after it still carries the exact title.
                title_pages.append(sample[1][:6500])
            by_title = (
                not si
                and len(norm(title)) >= 10
                and any(norm(title) in norm(part) for part in title_pages)
            )
            by_layout = not si and not by_title and layout_title(doc, title)
            numbered = False
            if by_title and not sample[n - 1].strip() and 2 <= expected < n:

                def graphics(index):
                    page = doc[index]
                    try:
                        # Paths, images and form objects. Blank pages are not evidence.
                        return (
                            next(page.get_objects(filter=(2, 3, 5), max_depth=1), None) is not None
                        )
                    finally:
                        page.close()

                def body_text(index):
                    if index not in sample:
                        sample[index] = extract(index)
                        if quarantine.text_risk(sample[index]):
                            raise quarantine.Quarantined("instruction", False)
                    return sample[index]

                numbered = numbered_body(doi, expected, n, body_text, graphics)
        finally:
            doc.close()
    except Problem:
        raise
    except Exception as exc:
        raise Problem("corrupt", "PDF 损坏、加密或无法解析") from exc
    info = {
        "pages": n,
        "bytes": len(data),
        "sha256": sha(data),
        "sample_chars": {str(i + 1): len(t.strip()) for i, t in sample.items()},
    }
    # Preserve the boundary after a DOI even if the next line starts with text.
    pattern = r"\s*".join(re.escape(ch) for ch in doi.casefold())
    by_doi = bool(
        doi
        and re.search(pattern + r"(?![0-9a-z_-]|\.[0-9a-z])", front.casefold().replace("\xad", ""))
    )
    if scanned:
        info["signals"] = editions.signals(scanned, n, by_doi, doi)
        if author:
            info["signals"]["author_match"] = bool(
                re.search(r"(?<!\w)" + re.escape(author) + r"(?![a-z])", front, re.I)
            )
    if si:
        info["verified"] = "来源页附件链接及 PDF 结构"
        return info
    by_print = not (by_doi or by_title or by_layout) and print_match(
        identity, doi, title, expected, n, sample[0], sample[n - 1]
    )
    fallback = not (by_title or by_doi) and (by_layout or by_print)
    reasons = []
    if n < 2:
        reasons.append("单页文件")
    if expected and n < expected:
        reasons.append(f"少于期刊页码范围 {expected} 页")
    if not (by_doi or by_title or fallback):
        reasons.append("首页未匹配 DOI 或完整题名")
    explicit = re.search(
        r"(?:\bdoi\s*:?\s*(?:https?://doi\.org/)?|doi\.org/)(10\.\d{4,9}/[-._a-z0-9/()]+)",
        sample[0] if fallback else front[:1500],
        re.I,
    )
    if explicit and doi and not by_doi and explicit[1].lower().rstrip(".)") != doi.rstrip(")"):
        reasons.append("首页标注了其他 DOI")
    if not numbered and (len(sample[n // 2].strip()) < 45 or not sample[n - 1].strip()):
        reasons.append("中页或末页文字不足")
    if re.search(
        r"^\s*\(?(?:supporting (?:information|material)|supplement(?:ary|al)? (?:information|material|data)|electronic supplementary|article preview|preview only)",
        sample[0] if fallback else front.strip()[:360],
        re.I | re.M,
    ):
        reasons.append("疑似附件或预览")
    if reasons:
        raise Problem("review", "，".join(reasons))
    if fallback:
        info["verified"] = "版面题名 + 内嵌题名" if by_layout else "作者 + 导语 + 卷页"
    else:
        info["verified"] = " + ".join(s for s, b in [("DOI", by_doi), ("题名", by_title)] if b)
    if numbered:
        info["verified"] += " + 正文连续页码"
        info.update(article_pages=expected, appended_pages=n - expected)
    return info


def cached(folder, info, *, doi="", expected=0):
    if not info:
        return False
    name = info.get("file", "")
    if not re.fullmatch(r"main\.pdf|(?:SI|DATA)-[0-9a-f]{12}\.[a-z0-9]{2,6}", name):
        return False
    p = folder / name
    if not (
        p.is_file()
        and p.resolve() == p
        and p.stat().st_nlink == 1
        and 0 < p.stat().st_size == info["bytes"] <= LIMIT
    ):
        return False
    data = p.read_bytes()
    if sha(data) != info["sha256"]:
        return False
    quarantine.guard(folder.parent, data, name)
    if name.endswith(".pdf") and data.startswith(b"%PDF-"):
        try:
            migrate = doi and name == "main.pdf" and not info.get("publication")
            checked = inspect_pdf(data, doi if migrate else "", si=True)
            if migrate:
                info["publication"] = editions.classify(
                    checked.get("signals", {}),
                    info.get("source", ""),
                    info.get("method", ""),
                    expected,
                )
        except quarantine.Quarantined as exc:
            quarantine.isolate(folder.parent, data, exc.reason)
        except Problem:
            return False
    return True


def _archive_pdf(folder, data):
    """Never overwrite an archive, follow a link, or reuse a mismatched file."""
    digest = sha(data)
    path = folder / f"previous-{digest}.pdf"
    if path.resolve() != path or path.is_symlink():
        raise InboundError("unsafe_path")
    try:
        with path.open("xb") as f:
            f.write(data)
    except FileExistsError:
        if (
            not path.is_file()
            or path.stat().st_nlink != 1
            or path.stat().st_size != len(data)
            or sha(path.read_bytes()) != digest
        ):
            raise InboundError("unsafe_path")
    return path.name


def _select_main(folder, row, data, candidate):
    """Preserve all distinct verified editions. Length is never a priority signal."""
    full = folder / "main.pdf"
    current = row.get("main")
    if full.resolve() != full or full.is_symlink():
        raise InboundError("unsafe_path")
    if full.exists() and (
        not full.is_file() or full.stat().st_nlink != 1 or full.stat().st_size > LIMIT
    ):
        raise InboundError("unsafe_path")
    same = current and current["sha256"] == candidate["sha256"]
    if current and (
        editions.rank(candidate) <= editions.rank(current)
        or candidate["publication"].get("doi_conflict")
    ):
        if same:
            return False
        archived, content = candidate, data
    else:
        archived = current
        content = full.read_bytes() if full.exists() and not same else None
        if current and not same and (content is None or sha(content) != current["sha256"]):
            raise Problem("review", "原正文在核对期间发生变化，已停止替换")
    if content is not None and (archived or sha(content) != candidate["sha256"]):
        name = _archive_pdf(folder, content)
        if archived:
            row["versions"].setdefault(archived["sha256"], dict(archived, file=name))
    if archived is candidate:
        return False
    if same:
        # A second observation must not silently declassify a personal import.
        current["publication"] = candidate["publication"]
    else:
        save(full, data)
        row["main"] = candidate
    row["versions"].pop(candidate["sha256"], None)
    return True


def record(path):
    try:
        r = json.loads(path.read_text(encoding="utf-8"))
        return r if isinstance(r, dict) else {}
    except (OSError, ValueError):
        return {}


def _website_reviews(row):
    """Recover only download attempts whose provenance is tied to a saved candidate."""
    names = row.get("candidates")
    if not isinstance(names, list) or not names or len(names) > 32:
        return
    refs = row.get("candidate_sources")
    legacy = "candidate_sources" not in row
    if legacy:
        # Through rc.3, try_main appended one name for each review event (including
        # repeats). Never infer the source from the article URL or a loose PDF.
        events = row.get("events")
        if not isinstance(events, list) or not all(isinstance(e, dict) for e in events):
            return
        indices = [i for i, e in enumerate(events) if e.get("code") == "review"]
        if len(indices) != len(names):
            return
        refs = {}
        for name, i in zip(names, indices):
            if not i or not isinstance(name, str):
                return
            attempt, review = events[i - 1], events[i]
            src = review.get("url")
            if attempt.get("code") != "candidate" or not src or attempt.get("url") != src:
                return
            kind = str(attempt.get("message", "")).removeprefix("尝试 ")
            refs.setdefault(name, dict(source=src, method=kind or "网站获取"))
    if not isinstance(refs, dict):
        return
    seen = set()
    for name in names:
        if not isinstance(name, str) or not re.fullmatch(r"review-[0-9a-f]{12}\.pdf", name):
            continue
        ref = refs.get(name)
        if name in seen or not isinstance(ref, dict):
            continue
        seen.add(name)
        src, method = ref.get("source"), ref.get("method")
        if not isinstance(method, str) or not method or method == "手动导入":
            continue
        try:
            if not isinstance(src, str) or not src or clean_url(src) != src:
                continue
        except ValueError:
            continue
        digest = ref.get("sha256")
        if not legacy and not isinstance(digest, str):
            continue
        yield name, src, method, digest


def _review_data(path, digest, supplements):
    """Read a bounded regular file from the DOI folder, with no link traversal."""
    try:
        before = path.lstat()
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_nlink != 1
            or getattr(before, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or not 0 < before.st_size <= LIMIT
            or path.resolve(strict=True) != path
        ):
            return
        with path.open("rb") as stream:
            if not os.path.samestat(before, os.fstat(stream.fileno())):
                return
            data = stream.read(before.st_size + 1)
    except (OSError, RuntimeError):
        return
    actual = sha(data)
    if len(data) != before.st_size or (digest is not None and actual != digest):
        return
    if path.name == f"review-{actual[:12]}.pdf" and not any(
        actual == s.get("sha256") for s in supplements
    ):
        return data


class Collector:
    def __init__(
        self,
        root=LIB,
        si=True,
        oa=True,
        log=print,
        stop=lambda: False,
        video=False,
        refresh=False,
        browser=False,
    ):
        self.root = Path(root).expanduser().resolve()
        self.si = si
        self.oa = oa
        self.log = log
        self.stop = stop
        self.video = video
        self.refresh = refresh
        self.browser = browser
        self.web = Web(stop, self.root)

    def add_local(self, folder_name, files):
        """Add selected supplements to an existing record. Never send these files online."""
        if not re.fullmatch(r"[\w.-]+-[a-f0-9]{10}", folder_name):
            raise Problem("input", "请选择有本地记录的任务")
        folder = self.root / folder_name
        if folder.resolve().parent != self.root:
            raise Problem("input", "无效的论文路径")
        path = folder / "metadata.json"
        r = record(path)
        if not r or r.get("folder") != folder_name:
            raise Problem("input", "本地记录缺失")
        r["supplements"] = [s for s in r.get("supplements", []) if cached(folder, s)]
        errors = []
        for file in files:
            if self.stop():
                break
            try:
                if ".quarantine" in file.resolve().parts or file.suffix.casefold() == ".blocked":
                    raise InboundError("unsafe_path")
                if file.stat().st_size > LIMIT:
                    raise Problem("size", "超过 70 MiB")
                item = attachments.archive_file(
                    folder,
                    r,
                    file.read_bytes(),
                    file.name,
                    "本地导入 · " + file.name,
                    "",
                    {},
                    save,
                    inspect_pdf,
                )
                self.log("附件已归档 " + item["file"])
            except (quarantine.Quarantined, InboundError) as exc:
                diagnostics.emit(
                    self.root,
                    "local",
                    "blocked",
                    job=sha(folder.name.encode()),
                    code=getattr(exc, "reason", exc.code),
                    warning=True,
                )
                errors.append("安全拦截 · " + str(exc))
            except (Problem, OSError, ValueError) as exc:
                errors.append(file.name + " " + str(exc))
        r["updated"] = stamp()
        attachments.report(folder, r, save)
        if r.get("main"):
            r["reason"] = (
                str(r["main"]["pages"]) + " 页 · 附件 " + str(len(r["supplements"])) + " 份"
            )
        r["events"].append(
            dict(
                code="local",
                message="本地附件导入 · " + r["attachment_summary"] + " " + " / ".join(errors),
            )
        )
        write_json(path, r)
        return r, errors

    def one(self, item, manual=None):
        validate_text(item)
        doi, url, title = parse_input(item)
        focus = urlsplit(url).fragment.upper()
        if not (
            self.si
            and not manual
            and host(url).endswith(".nature.com")
            and re.fullmatch(r"MOESM\d+", focus)
        ):
            focus = ""

        def focused(link):
            return bool(re.search(r"[_/]" + focus + r"[_./]", urlsplit(link).path.upper()))

        if title and not url:
            self.log("按完整题名查询 Crossref")
            doi = crossref_title(self.web, title)
            url = doi_url(doi)
        ident = doi or url
        folder = self.root / slug(ident)
        path = folder / "metadata.json"
        if folder.resolve() != folder or path.resolve() != path:
            raise InboundError("unsafe_path")
        prev = record(path)
        if prev:
            validate_text(prev.get("title", ""), multiline=True)
        if prev.get("excluded"):
            prev["si_checked"] = False
        if (
            focus
            and not self.refresh
            and any(
                focused(x.get("source", "")) and cached(folder, x)
                for x in prev.get("supplements", [])
            )
        ):
            self.log("复用指定附件 " + focus)
            return prev
        same_paper = prev.get("folder") == folder.name and (
            prev.get("doi") == doi if doi else prev.get("input") == clean_url(url)
        )
        reusable = same_paper and cached(
            folder,
            prev.get("main"),
            doi=prev.get("doi", ""),
            expected=prev.get("expected_pages", 0),
        )
        # A legacy repository copy gets one publisher check on resubmission.
        # Ordinary cache hits remain offline. A user can explicitly request a recheck.
        upgrade = (
            reusable
            and not editions.published(prev["main"])
            and (
                self.refresh
                or (
                    prev.get("version") != VERSION
                    and prev["main"].get("source")
                    and prev["main"].get("method") != "手动导入"
                )
            )
        )
        if (
            not focus
            and not manual
            and not self.refresh
            and not upgrade
            and reusable
            and (
                not self.si
                or (
                    prev.get("version") == VERSION
                    and (not self.video or prev.get("video"))
                    and prev.get("si_checked")
                    and all(cached(folder, i) for i in prev.get("supplements", []))
                )
            )
        ):
            self.log("复用已核验文件")
            return prev
        r = {
            "input": clean_url(url) if item.lower().startswith("http") else item,
            "doi": doi or prev.get("doi", ""),
            "title": title or prev.get("title", ""),
            "article": clean_url(url),
            "folder": folder.name,
            "state": "missing",
            "updated": stamp(),
            "events": [],
            "supplements": [x for x in prev.get("supplements", []) if cached(folder, x)],
            "version": VERSION,
            "video": self.video,
            "availability": prev.get("availability", ""),
            "data_refs": prev.get("data_refs", []),
            "links": [],
            "si_checked": False,
            "candidates": [],
            "candidate_sources": {},
            "versions": {},
        }
        if reusable:
            r["main"] = prev["main"]
        if same_paper and isinstance(prev.get("versions"), dict):
            for digest, entry in prev["versions"].items():
                if (
                    isinstance(entry, dict)
                    and re.fullmatch("[a-f0-9]{64}", digest)
                    and entry.get("sha256") == digest
                    and entry.get("file") == f"previous-{digest}.pdf"
                ):
                    r["versions"][digest] = entry
        if same_paper and isinstance(prev.get("identity"), dict):
            r["identity"] = prev["identity"]
        if prev.get("expected_pages"):
            r["expected_pages"] = prev["expected_pages"]
        if prev.get("pmc"):
            r["pmc"] = prev["pmc"]
        codes = []
        author = ""

        def note(code, desc, src=""):
            if code == "quarantine":
                codes.append(code)
                r["security_warning"] = desc
            if code in (
                "challenge",
                "access",
                "rate",
                "network",
                "busy",
                "review",
                "corrupt",
                "notpdf",
                "preview",
            ):
                codes.append(code)
            e = {"code": code, "message": desc}
            if src:
                e["url"] = clean_url(src)
            r["events"].append(e)
            self.log("  " + desc + (" · " + host(src) if src else ""))

        def error(exc, src):
            note(exc.code, str(exc), getattr(exc, "site_url", src))

        def finalize():
            if r.get("main"):
                r["state"] = "done"
                r["reason"] = (
                    str(r["main"]["pages"]) + " 页 · 附件 " + str(len(r["supplements"])) + " 份"
                )
            elif focus and any(focused(x.get("source", "")) for x in r["supplements"]):
                r["state"] = "attachment"
                r["reason"] = focus + " 已存档，未请求正文"
            elif "quarantine" in codes and not r["supplements"]:
                r["state"] = "quarantine"
                r["reason"] = r["security_warning"]
                r["risk"] = r.get("excluded", "unsafe")
            elif "review" in codes:
                r["state"] = "review"
            elif set(codes) & {"access", "challenge", "rate", "preview"}:
                r["state"] = "manual"
            elif "network" in codes or "busy" in codes:
                r["state"] = "network"
            if "reason" not in r:
                priority = [
                    "review",
                    "challenge",
                    "rate",
                    "access",
                    "preview",
                    "network",
                    "busy",
                    "corrupt",
                    "notpdf",
                ]
                r["reason"] = next(
                    (e["message"] for k in priority for e in r["events"] if e["code"] == k),
                    "未发现可核验的 PDF，请打开原文查看",
                )
            r["updated"] = stamp()
            if r["doi"] and not r["article"]:
                r["article"] = doi_url(r["doi"])
            attachments.report(folder, r, save)
            if r.get("main"):
                r["reason"] = str(r["main"]["pages"]) + " 页 · 附件 " + r["attachment_summary"]
            if r.get("excluded") and r["state"] != "quarantine":
                r["excluded_warning"] = r.pop("security_warning", "")
            write_json(path, r)
            return r

        def try_main(data, src, kind, *, rechecking=False):
            try:
                if b"%PDF-" not in data[:32] and (
                    not src or not data[:1024].lstrip().lower().startswith((b"<", b"\xef\xbb\xbf<"))
                ):
                    quarantine.guard(self.root, data, "main.pdf")
                info = inspect_pdf(
                    data,
                    r["doi"],
                    r["title"],
                    r.get("expected_pages", 0),
                    identity=r.get("identity"),
                    **({"author": author} if author else {}),
                )
            except quarantine.Quarantined as e:
                if e.saved:
                    raise
                quarantine.isolate(self.root, data, e.reason)
            except Problem as e:
                error(e, src)
                if e.code == "review":
                    digest = sha(data)
                    name = "review-" + digest[:12] + ".pdf"
                    if not rechecking:
                        save(folder / name, data)
                    if name not in r["candidates"]:
                        r["candidates"].append(name)
                    if src:
                        r["candidate_sources"][name] = dict(
                            source=clean_url(src), method=kind, sha256=digest
                        )
                return False
            candidate = dict(
                info, file="main.pdf", source=clean_url(src) if src else "", method=kind
            )
            candidate["publication"] = editions.classify(
                candidate.pop("signals", {}), src, kind, r.get("expected_pages", 0)
            )
            chosen = _select_main(folder, r, data, candidate)
            name = "review-" + info["sha256"][:12] + ".pdf"
            if name in r["candidates"]:
                r["candidates"].remove(name)
                r["candidate_sources"].pop(name, None)
            action = "正文" if chosen else "已保留此版本，主文件不变"
            note(
                "verified",
                f"{action} · {editions.label(candidate)} · {info['pages']} 页，已匹配 "
                + info["verified"],
                src,
            )
            return True

        if manual:
            if not r["doi"] and not r["title"]:
                raise Problem("input", "导入时请提供 DOI，或先查询文章链接")
            if manual.suffix.casefold() == ".blocked" or ".quarantine" in manual.resolve().parts:
                raise InboundError("unsafe_path")
            if manual.stat().st_size > LIMIT:
                raise Problem("size", "文件超过 70 MiB")
            r["expected_pages"] = prev.get("expected_pages", 0)
            r["article"] = prev.get("article") or r["article"]
            r["si_checked"] = bool(
                prev.get("si_checked") and len(r["supplements"]) == len(prev.get("supplements", []))
            )
            r["links"] = prev.get("links", [])
            r["attachment_tasks"] = prev.get("attachment_tasks", [])
            attached = manual.read_bytes()
            if any(sha(attached) == s.get("sha256") for s in r["supplements"]):
                note("review", "导入文件与已收录附件相同")
            else:
                try_main(attached, "", "手动导入")
            return finalize()

        def recheck(row):
            if focus or r.get("main") or not r["doi"]:
                return
            for name, src, kind, digest in _website_reviews(row):
                if self.stop():
                    raise InterruptedError("已停止")
                data = _review_data(folder / name, digest, prev.get("supplements", []))
                if not data:
                    continue
                note("recheck", "复核本地候选 PDF", src)
                if try_main(data, src, kind, rechecking=True):
                    return True

        def check_page_text(page):
            try:
                for value in (
                    page.get("title", ""),
                    page.get("availability", ""),
                    *dict(page.get("refs") or {}).values(),
                    *dict(page.get("si") or {}).values(),
                    *dict(page.get("other") or {}).values(),
                ):
                    if isinstance(value, str):
                        validate_text(value, multiline=True)
            except InboundError:
                # The surrounding HTML can include a session or a signed URL.
                snippet = value[:8192] if isinstance(value, str) else ""
                quarantine.isolate(self.root, snippet.encode("utf-8", "replace"), "metadata")

        promoted = same_paper and recheck(prev)
        if promoted and not self.refresh:
            complete = (
                prev.get("si_checked")
                and (not self.video or prev.get("video"))
                and len(r["supplements"]) == len(prev.get("supplements", []))
            )
            if not self.si or complete:
                r["article"] = prev.get("article") or r["article"]
                r["links"] = prev.get("links", [])
                r["attachment_tasks"] = prev.get("attachment_tasks", [])
                r["si_checked"] = bool(complete)
                self.log("复用已核验文件 · 本地候选复核通过")
                return finalize()

        main, si = {}, {}
        for x in prev.get("attachment_tasks", []):
            if x.get("url") and x["url"] != prev.get("article") and "/gp/authors/" not in x["url"]:
                si[x["url"]] = x["label"]
        seen = set()
        got_html = False
        browser_attachments_done = False
        browser_target = url if is_cnki(url) else ""

        def want_main():
            return not focus and (
                not r.get("main") or (upgrade and not editions.published(r["main"]))
            )

        if upgrade and not focus:
            note("upgrade", "保留已核验正文，检查是否可取得正式版")
        try:
            note("landing", "读取文章页", url)
            data, at = self.web.get(url)
            if is_cnki(at):
                browser_target = at
            if not data.startswith(b"%PDF-"):
                link = cnki_resolution_target(data, at, r.get("doi", ""))
                if link:
                    note("cnki", "跟随知网多重解析地址", link)
                    url = link
                    r["article"] = clean_url(link)
                    browser_target = link
                    data, at = self.web.get(url)
                    if is_cnki(at):
                        browser_target = at
            if data.startswith(b"%PDF-"):
                seen.add(clean_url(at))
                if not r["doi"] and not r["title"]:
                    note("review", "直接 PDF 链接缺少题名或 DOI，请用 DOI 核对")
                if want_main():
                    try_main(data, at, "直接 PDF")
            else:
                page = article_info(data, at)
                check_page_text(page)
                if r["doi"] and page["doi"] and r["doi"] != page["doi"]:
                    note("mismatch", "文章页 DOI 不一致，忽略该页面", at)
                else:
                    got_html = bool(page["doi"] or page["title"] or page["main"] or page["si"])
                    r["article"] = (
                        cnki_doi_url(r["doi"]) if r["doi"] and is_cnki(at) else clean_url(at)
                    )
                    before = (r["title"], r.get("identity"), r.get("expected_pages", 0))
                    r["title"] = page["title"] or r["title"]
                    r["doi"] = r["doi"] or page["doi"]
                    r["expected_pages"] = page["pages"] or r.get("expected_pages", 0)
                    if page["doi"] and page["doi"] == r["doi"]:
                        author = page.get("author", "")
                    if page["doi"] and page["doi"] == r["doi"] and page.get("identity"):
                        r["identity"] = page["identity"]
                    if before != (r["title"], r.get("identity"), r["expected_pages"]):
                        recheck(r)
                    main.update(page["main"])
                    si.update(page["si"])
                    si.update(page["other"])
                    r["availability"] = page["availability"] or r["availability"]
                    r["data_refs"] = [
                        dict(label=v, url=clean_url(k)) for k, v in page["refs"].items()
                    ]
                    r["links"] = [
                        {"label": label, "url": clean_url(link)}
                        for link, label in page["other"].items()
                    ][:40]
                    note("html", f"发现 {len(main)} 个正文入口，{len(si)} 个候选附件")
                    if page["preview"]:
                        note(
                            "preview",
                            "网页显示订阅预览，仅检查指定附件"
                            if focus
                            else "网页显示订阅预览，单独检查 PDF",
                            at,
                        )
        except quarantine.Quarantined:
            raise
        except Problem as exc:
            error(exc, url)
        doi = r["doi"]
        fallback = publisher_pdf(doi)
        if fallback:
            main.setdefault(fallback, "出版商 PDF")

        def attempt(candidates, limit=4):
            count = 0
            for link, kind in candidates.items():
                if not want_main() or count >= limit:
                    break
                if not link or clean_url(link) in seen or site_key(link) in self.web.blocked:
                    continue
                seen.add(clean_url(link))
                count += 1
                note("candidate", "尝试 " + kind, link)
                try:
                    data, final_url = self.web.get(link)
                    seen.add(clean_url(final_url))
                    if try_main(data, final_url, kind):
                        break
                except quarantine.Quarantined:
                    raise
                except Problem as exc:
                    error(exc, link)
            return count

        # Keep the journal's own reader or explicit PDF above a guessed URL.
        preferred = {
            k: v for k, v in main.items() if editions.publisher(k) or host(k) == host(r["article"])
        }
        used = attempt(preferred)
        if (
            not focus
            and want_main()
            and not r.get("main")
            and self.browser
            and (
                set(codes) & {"challenge", "access", "preview", "network"}
                or not got_html
                or "elsevier" in host(r.get("article") or "")
                or "sciencedirect" in host(r.get("article") or "")
            )
        ):
            target = browser_target or r.get("article") or url

            def browser_during(page, web, data, source):
                nonlocal browser_attachments_done
                if not self.si:
                    return
                browser_attachments_done = True
                if not isinstance(page, dict):
                    page = {}
                check_page_text(page)
                for x in prev.get("links", []):
                    u = x.get("url", "")
                    if (
                        u
                        and u != r["article"]
                        and u != prev.get("article")
                        and (
                            attachments.suffix(urlsplit(u).path) in attachments.KNOWN
                            or "type=supplementary" in u
                        )
                    ):
                        si.setdefault(u, x.get("label", "旧版附件"))
                for key in ("si", "other"):
                    values = page.get(key)
                    if isinstance(values, dict):
                        si.update(values)
                expanded = attachments.discover(
                    web, getattr(web, "page_url", r["article"]), si
                )
                si.clear()
                si.update(expanded)
                try:
                    attachments.collect(web, folder, r, si, note, save, inspect_pdf, self.video)
                except InterruptedError:
                    note("stopped", "已暂停，已下载的附件保留在目录中。")
                    raise
                except Exception as exc:
                    note(
                        "attachment_error",
                        "浏览器附件收集失败：" + type(exc).__name__,
                        source,
                    )
                    r["si_checked"] = False
                else:
                    r["si_checked"] = (
                        bool(
                            page.get("doi")
                            or page.get("title")
                            or page.get("main")
                            or page.get("si")
                        )
                        and not r.get("excluded")
                        and all(t["status"] != "待补取" for t in r.get("attachment_tasks", []))
                    )

            result = browser_fallback.fetch(
                target,
                folder,
                log=self.log,
                stop=self.stop,
                extra=tuple(preferred),
                during=browser_during,
            )
            info = result.get("info") or {}
            if not isinstance(info, dict):
                info = {}
            if result.get("ok") and result.get("pdf"):
                check_page_text(info)
                if info.get("title") and not r.get("title"):
                    try:
                        validate_text(info["title"], multiline=True)
                    except InboundError:
                        pass
                    else:
                        r["title"] = info["title"]
                if info.get("doi") and not r.get("doi"):
                    r["doi"] = info["doi"]
                if info.get("doi") and info.get("doi") == r.get("doi"):
                    author = info.get("author", "")
                if info.get("pages") and not r.get("expected_pages"):
                    r["expected_pages"] = info["pages"]
                if info.get("identity") and (not r.get("doi") or info.get("doi") == r.get("doi")):
                    r["identity"] = info["identity"]
                final = clean_url(result.get("url") or "")
                if final:
                    r["article"] = (
                        cnki_doi_url(r["doi"]) if r["doi"] and is_cnki(final) else final
                    )
                if info.get("availability"):
                    r["availability"] = info["availability"]
                if isinstance(info.get("refs"), dict):
                    r["data_refs"] = [
                        dict(label=v, url=clean_url(k)) for k, v in info["refs"].items()
                    ]
                if isinstance(info.get("other"), dict):
                    r["links"] = [
                        {"label": label, "url": clean_url(link)}
                        for link, label in info["other"].items()
                    ][:40]
                source = result.get("source") or target
                if r.get("doi") and is_cnki(final):
                    source = r["article"] or cnki_doi_url(r["doi"])
                note("browser", "浏览器自动化取得正文", source)
                try:
                    try_main(result["pdf"], source, "浏览器自动化")
                except quarantine.Quarantined:
                    raise
                except Problem as exc:
                    error(exc, source)
            else:
                reason = str(result.get("reason") or "未完成")
                screenshot = str(result.get("screenshot") or "")
                report = str(result.get("report") or "")
                r["browser_failure"] = {
                    "reason": reason,
                    "screenshot": screenshot,
                    "report": report,
                    "url": result.get("url") or "",
                    "at": stamp(),
                }
                message = "浏览器自动化失败：" + reason
                if screenshot:
                    message += "；截图 " + screenshot
                note("browser_fail", message, target)
                r["reason"] = message
        attempt({k: v for k, v in main.items() if k not in preferred}, limit=4 - used)
        doi = r["doi"]
        if (
            not focus
            and doi
            and self.oa
            and (
                want_main()
                or (
                    self.si
                    and not browser_attachments_done
                    and (not got_html or (self.refresh and not si))
                )
            )
        ):
            note("index", "查询 OpenAlex 的公开版本")
            try:
                alt, links, pmcid = open_locations(self.web, doi)
                if alt and not r["title"]:
                    validate_text(alt, multiline=True)
                    r["title"] = alt
                    recheck(r)
                published = {k: v for k, v in links.items() if v == "OpenAlex · publishedVersion"}
                checked = attempt(published)
                if pmcid and (want_main() or (self.si and not browser_attachments_done)):
                    note("pmc", "核对 PMC 开放数据集 " + pmcid)
                    try:
                        files = pmc_files(self.web, pmcid, doi)
                        r["pmc"] = files
                        attempt(
                            {
                                files["pdf"]: "PMC 开放数据集"
                                + (" · 作者手稿" if files["manuscript"] else "")
                            }
                        )
                        got_html = not files.get("truncated", False)
                        si.update(dict.fromkeys(files["si"], "PMC 附件 PDF"))
                        si.update(dict.fromkeys(files["other"], "PMC 附件"))
                        r["links"] += [dict(label="PMC 其他附件", url=x) for x in files["other"]]
                    except quarantine.Quarantined:
                        raise
                    except Problem as exc:
                        error(exc, "https://pmc-oa-opendata.s3.amazonaws.com/")
                remaining = [(k, v) for k, v in links.items() if k not in published]
                attempt(
                    dict(
                        sorted(remaining, key=lambda item: item[1] != "OpenAlex · acceptedVersion")
                    ),
                    limit=4 - checked,
                )
            except quarantine.Quarantined:
                raise
            except Problem as exc:
                error(exc, "https://api.openalex.org/")
        if self.si and not browser_attachments_done:
            for x in prev.get("links", []):
                u = x.get("url", "")
                if (
                    u
                    and u != r["article"]
                    and u != prev.get("article")
                    and (
                        attachments.suffix(urlsplit(u).path) in attachments.KNOWN
                        or "type=supplementary" in u
                    )
                ):
                    si.setdefault(u, x.get("label", "旧版附件"))
            if focus:
                r["target"] = focus
                all_links = si
                si = {u: label for u, label in si.items() if focused(u)}
                if not si:
                    note("target", "未定位指定附件 " + focus)
            si = attachments.discover(self.web, r["article"], si)
            try:
                attachments.collect(self.web, folder, r, si, note, save, inspect_pdf, self.video)
            except InterruptedError:
                note("stopped", "已暂停，已下载的附件保留在目录中。")
                finalize()
                raise
            if focus:
                r["attachment_tasks"] += [
                    dict(
                        label=label, url=clean_url(u), status="仅链接", reason="本次仅获取 " + focus
                    )
                    for u, label in all_links.items()
                    if u not in si
                    and not any(i.get("source") == clean_url(u) for i in r["supplements"])
                ]
            r["si_checked"] = (
                not focus
                and got_html
                and not r.get("excluded")
                and all(t["status"] != "待补取" for t in r["attachment_tasks"])
            )
        elif not self.si:
            r["attachment_tasks"] = [
                dict(label=label, url=clean_url(u), status="仅链接", reason="未启用附件")
                for u, label in si.items()
            ]
        return finalize()

    def run(self, items, callback=lambda r: None, manual=None):
        results = []
        batch = list(
            dict.fromkeys(t.strip() for t in items if t.strip() and not t.strip().startswith("#"))
        )
        self.root.mkdir(parents=True, exist_ok=True)
        runfile = self.root / ("batch-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f") + ".json")
        try:
            for pos, item in enumerate(batch, 1):
                if self.stop():
                    break
                start = time.monotonic()
                token = sha(item.encode("utf-8", "replace"))[:8]
                name = item.split("?")[0][:220]
                self.log(f"[{pos}/{len(batch)}] 任务 {token}")
                try:
                    r = self.one(item, manual)
                except InterruptedError:
                    break
                except (InboundError, quarantine.Quarantined) as e:
                    if isinstance(e, InboundError):
                        try:
                            quarantine.isolate(
                                self.root, item.encode("utf-8", "replace"), "metadata"
                            )
                        except quarantine.Quarantined as blocked:
                            e = blocked
                    r = dict(
                        input="已拦截的内容",
                        state="quarantine",
                        reason=str(e),
                        security_warning=str(e),
                        risk=e.reason,
                    )
                except Exception as e:
                    code = e.code if isinstance(e, Problem) else "error"
                    r = {
                        "input": name,
                        "state": code if code in STATUS else "error",
                        "reason": str(e) if isinstance(e, Problem) else type(e).__name__,
                    }
                # A single paper folder may be reused for several different attachment requests.
                # Preserve the scope of this batch row, not the most recent cached attachment.
                fragment = item.partition("#")[2].upper()
                target = fragment if re.fullmatch("MOESM[1-9][0-9]{0,3}", fragment) else None
                r = dict(r, requested_target=target if "#" in item else "")
                r["trace"] = token
                counts = len(r.get("supplements", [])) + int(bool(r.get("main")))
                warning = bool(r.get("security_warning") or r.get("excluded"))
                detail = next(
                    (
                        x["code"]
                        for x in reversed(r.get("events", []))
                        if x["code"]
                        in (
                            "network",
                            "access",
                            "challenge",
                            "rate",
                            "busy",
                            "corrupt",
                            "notpdf",
                            "review",
                            "mismatch",
                        )
                    ),
                    "",
                )
                diagnostics.emit(
                    self.root,
                    "local",
                    "blocked" if warning else "paper",
                    job=token,
                    code=(r.get("risk") or r.get("excluded") or "quarantine")
                    if warning
                    else (r["state"] if r.get("main") else detail or r["state"]),
                    ms=int(1000 * (time.monotonic() - start)),
                    files=counts,
                    pages=r.get("main", {}).get("pages", 0),
                    warning=warning,
                )
                results.append(r)
                write_json(runfile, results)
                callback(r)
                self.log(STATUS[r["state"]] + " · " + r["reason"])
        finally:
            self.web.close()
        return results


def cli():
    p = argparse.ArgumentParser(description="PaperBridge 本地论文获取")
    p.add_argument("--version", action="version", version=VERSION)
    p.add_argument("items", nargs="*", help="DOI、URL 或用引号包围的完整标题")
    p.add_argument("-i", "--input", type=Path, help="UTF-8 文本文件，每行一项")
    p.add_argument("-o", "--output", type=Path, default=LIB)
    p.add_argument("--no-si", action="store_true", help="不下载附件和数据")
    p.add_argument("--no-oa", action="store_true", help="不向 OpenAlex 查询公开版本")
    p.add_argument("--no-browser", action="store_true", help="遇到网站验证时不启动浏览器自动化")
    p.add_argument("--attach", type=Path, help="为一个指定 DOI 核验并导入本地 PDF")
    p.add_argument("--video", action="store_true", help="也下载媒体附件")
    p.add_argument(
        "--refresh", action="store_true", help="重新检查附件入口，保留已核验文件及站点冷却"
    )
    p.add_argument(
        "--screen", nargs="+", type=Path, help="离线筛查指定 XLSX/CSV/TSV 文件，可传入多个文件"
    )
    p.add_argument("--review", action="store_true", help="获取之后筛查本批表格")
    opt = p.parse_args()
    if opt.screen:
        from acquisition.screening import publish

        print(publish(opt.screen, opt.output, log=print))
        return 0
    items = opt.items + (
        opt.input.read_text(encoding="utf-8-sig").splitlines() if opt.input else []
    )
    if not items or (opt.attach and len(items) != 1):
        p.error("请提供条目，导入 PDF 时仅接受一个条目")
    results = Collector(
        opt.output,
        not opt.no_si,
        not opt.no_oa,
        video=opt.video,
        refresh=opt.refresh,
        browser=not opt.no_browser,
    ).run(items, manual=opt.attach)
    print(
        f"正文通过 {sum(i['state'] == 'done' for i in results)}，仅取附件 {sum(i['state'] == 'attachment' for i in results)}，共 {len(results)} 项 · {opt.output}"
    )
    if opt.review:
        from acquisition.screening import batch_files, publish

        files = batch_files(results, opt.output)
        if files:
            print(publish(files, opt.output, log=print))
        else:
            print("批次中没有支持的表格")
    return 0 if results and all(r["state"] in ("done", "attachment") for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(cli())
