"""Minimal PaperBridge Link publication manifest, independent of the local cache layout."""

import hashlib
import os
import re
import stat
from pathlib import Path
from urllib.parse import urlsplit

from attachments import CAP, KNOWN, MAX_FILES
from link_wire import canonical
from paperbridge import STATUS, slug
from sources import LIMIT, doi_url, parse_input

DIGEST = re.compile(r"[0-9a-f]{64}")
SUPPLEMENT = re.compile(r"(?:DATA|SI)-([0-9a-f]{12})\.([a-z0-9]{2,6})")
FIELDS = {"state", "reason", "title", "doi", "files", "supplements"}
BASE = {"file", "bytes", "sha256", "source"}
PRIVATE = re.compile(
    r"(?:https?://|file:|[a-z]:[\\/]|\\\\|(?<!\S)\S+@|(?:token|sig|key)=)\S*", re.IGNORECASE
)


def _scope(request):
    if canonical(request) != request:
        raise ValueError("任务未规范化")
    doi, url, _ = parse_input(request)
    focus = urlsplit(url).fragment
    if not doi or (request.startswith("https:") and not focus):
        raise ValueError("无法确认目标论文")
    return doi, focus, request if focus else doi_url(doi)


def _text(value, limit):
    if not isinstance(value, str):
        return ""
    value = "".join(c for c in value if c.isprintable() or c.isspace())
    text = PRIVATE.sub("…", " ".join(value.split()))
    return text[:limit].strip()


def _expect(ok):
    if not ok:
        raise ValueError("文献清单内容或范围不符")


def _size(item, source, main):
    fields = BASE | ({"method", "pages"} if main else {"label"})
    _expect(isinstance(item, dict) and set(item) == fields and item["source"] == source)
    name, digest, size = item["file"], item["sha256"], item["bytes"]
    _expect(type(size) is int and 0 < size <= LIMIT)
    _expect(isinstance(name, str) and isinstance(digest, str) and DIGEST.fullmatch(digest))
    if main:
        _expect(name == "main.pdf" and type(item["pages"]) is int and 0 < item["pages"] <= 100000)
        _expect(item["method"] in ("网站获取", "手动导入"))
    else:
        match = SUPPLEMENT.fullmatch(name)
        _expect(match and match[1] == digest[:12] and match[2] in KNOWN)
        _expect(item["label"] == _text(item["label"], 160))
    return size


def check_result(request: str, manifest: dict) -> dict[str, dict]:
    """Validate even metadata-only responses. Return just the expected binary parts."""
    doi, focus, source = _scope(request)
    _expect(isinstance(manifest, dict) and set(manifest) in (FIELDS, FIELDS | {"main"}))
    _expect(manifest["doi"] == doi and type(manifest["files"]) is bool)
    state = manifest["state"]
    _expect(isinstance(state, str) and state in STATUS)
    for key, n in (("title", 512), ("reason", 200)):
        _expect(manifest[key] == _text(manifest[key], n))
    supplements = manifest["supplements"]
    _expect(isinstance(supplements, list) and len(supplements) <= (1 if focus else MAX_FILES))
    _expect((state == "done") == ("main" in manifest))
    _expect((state == "attachment") == (bool(supplements) and "main" not in manifest and bool(focus)))
    found = {}
    digests = set()
    if "main" in manifest:
        _expect(not focus)
        main = manifest["main"]
        _size(main, source, True)
        found["main.pdf"] = main
        digests.add(main["sha256"])
    total = 0
    for item in supplements:
        total += _size(item, source, False)
        _expect(total <= CAP and item["file"] not in found and item["sha256"] not in digests)
        found[item["file"]] = item
        digests.add(item["sha256"])
    return found if manifest["files"] else {}


def _ordinary(info):
    if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError("拒绝重解析点")
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("只可发送独立的普通文件")


def _verify(path, item):
    before = path.lstat()
    _ordinary(before)
    if before.st_size != item["bytes"] or path.resolve(strict=True) != path:
        raise ValueError("本地文件大小或路径异常")
    with path.open("rb") as stream:
        current = os.fstat(stream.fileno())
        _ordinary(current)
        if not os.path.samestat(before, current):
            raise ValueError("本地文件已变化")
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if digest != item["sha256"]:
        raise ValueError("本地文件校验失败")


def _matches_focus(source, focus):
    # Match the file component, not a directory name, query parameter or another MOESM number.
    filename = urlsplit(source).path.rsplit("/", 1)[-1].upper()
    return re.findall(r"(?:^|_)(MOESM[0-9]+)(?=[_.]|$)", filename) == [focus]


def export_result(
    library: Path, request: str, row: dict, *, files: bool, allow_manual: bool = False
) -> tuple[dict, dict[str, Path]]:
    """Allow only request-bound verified files. Never mirror the library or raw Collector logs."""
    doi, focus, source = _scope(request)
    _expect(isinstance(row, dict) and type(files) is bool and type(allow_manual) is bool)
    _expect(row.get("doi", doi) == doi and row.get("folder", slug(doi)) == slug(doi))
    state = row.get("state", "error")
    _expect(isinstance(state, str) and state in STATUS)
    out = {"doi": doi, "title": _text(row.get("title"), 512), "files": files, "supplements": []}
    listed = []
    main = row.get("main")
    if main and not focus:
        listed.append((True, main))
    supplements = row.get("supplements", [])
    _expect(isinstance(supplements, list))
    listed.extend((False, x) for x in supplements)
    withheld = False
    for is_main, item in listed:
        _expect(isinstance(item, dict))
        url = item.get("source", "")
        _expect(isinstance(url, str))
        if focus and not _matches_focus(url, focus):
            continue
        imported = (
            not url
            or item.get("method") == "手动导入"
            or str(item.get("label", "")).startswith("本地导入")
        )
        if imported and (not allow_manual or focus):
            withheld = True
            continue
        if not imported:
            parsed = urlsplit(url)
            _expect(parsed.scheme in ("https", "http") and parsed.hostname and parsed.username is None)
        clean = {k: item.get(k) for k in ("file", "bytes", "sha256")}
        clean["source"] = source
        if is_main:
            clean.update(pages=item.get("pages"), method="手动导入" if imported else "网站获取")
            out["main"] = clean
        else:
            clean["label"] = "手动导入" if imported else _text(item.get("label"), 160)
            out["supplements"].append(clean)
    count = len(out["supplements"])
    if "main" in out:
        state = "done"
        reason = f"正文 {out['main']['pages']} 页，附件 {count} 份"
    elif focus and count:
        state = "attachment"
        reason = f"仅指定附件 {focus}"
    else:
        if state in ("done", "attachment"):
            state = "missing"
        reason = STATUS[state] + (f"，附件 {count} 份" if count else "")
    if withheld:
        reason += "，未包含本地导入"
    out.update(state=state, reason=reason)
    # Validate names, size budgets and counts before any metadata-derived path is opened.
    entries = check_result(request, {**out, "files": True})
    paths = {}
    if entries:
        _expect(row.get("folder") == slug(doi) and row.get("doi") == doi)
        root = Path(library).resolve(strict=True)
        folder = root / slug(doi)
        if not folder.is_dir() or folder.resolve(strict=True) != folder:
            raise ValueError("文献目录不能是链接")
        if getattr(folder.lstat(), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("文献目录不能是重解析点")
        for name, entry in entries.items():
            path = folder / name
            _verify(path, entry)
            if files:
                paths[name] = path
    return out, paths
