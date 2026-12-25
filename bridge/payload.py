"""Minimal PaperBridge Link publication manifest, independent of the local cache layout."""

import hashlib
import os
import re
import stat
from pathlib import Path
from urllib.parse import urlsplit

from acquisition.attachments import CAP, KNOWN, MAX_FILES
from acquisition.collector import STATUS, slug
from acquisition.sources import LIMIT, doi_url, parse_input
from bridge.wire import canonical
from safety.inbound import InboundError, validate_text

DIGEST = re.compile(r"[0-9a-f]{64}")
SUPPLEMENT = re.compile(r"(?:DATA|SI)-([0-9a-f]{12})\.([a-z0-9]{2,6})")
FIELDS = {"state", "reason", "title", "doi", "files", "supplements"}
BASE = {"file", "bytes", "sha256", "source"}
PRIVATE = re.compile(
    r"(?:https?://|file:|[a-z]:[\\/]|\\\\|(?<!\S)\S+@|(?:token|sig|key)=)\S*", re.IGNORECASE
)


def _scope(request):
    if canonical(request) != request:
        raise InboundError("invalid_item")
    doi, url, _ = parse_input(request)
    focus = urlsplit(url).fragment
    if not doi or (request.startswith("https:") and not focus):
        raise InboundError("invalid_item")
    return doi, focus, request if focus else doi_url(doi)


def _text(value, limit):
    if not isinstance(value, str):
        return ""
    # Check before redacting private fields, collapsing whitespace or truncating.
    validate_text(value, multiline=True)
    value = "".join(c for c in value if c.isprintable() or c.isspace())
    text = PRIVATE.sub("…", " ".join(value.split()))
    return text[:limit].strip()


def _expect(ok):
    if not ok:
        raise InboundError("invalid_manifest")


def _wire_text(value, limit):
    _expect(isinstance(value, str) and len(value) <= limit)
    validate_text(value)
    _expect(value == _text(value, limit))


def _reason(state, main, count, focus):
    if main:
        return f"正文 {main['pages']} 页，附件 {count} 份"
    if focus and count:
        return f"仅指定附件 {focus}"
    return STATUS[state] + (f"，附件 {count} 份" if count else "")


def _size(item, source, main):
    fields = BASE | ({"method", "pages"} if main else {"label"})
    _expect(isinstance(item, dict) and set(item) == fields)
    if item["source"] != source:
        validate_text(item["source"])
        raise InboundError("invalid_manifest")
    name, digest, size = item["file"], item["sha256"], item["bytes"]
    _expect(type(size) is int and 0 < size <= LIMIT)
    _expect(isinstance(name, str) and isinstance(digest, str) and DIGEST.fullmatch(digest))
    validate_text(name)
    if re.search(r"[/\\:]|^\.", name) or re.search(
        r"\.(?:exe|com|scr|cmd|bat|ps1|vbs|js|lnk|url|msi|hta)$", name, re.I
    ):
        raise InboundError("unsafe_path")
    if main:
        _expect(name == "main.pdf" and type(item["pages"]) is int and 0 < item["pages"] <= 100000)
        _expect(item["method"] in ("网站获取", "手动导入"))
    else:
        match = SUPPLEMENT.fullmatch(name)
        _expect(match and match[1] == digest[:12] and match[2] in KNOWN)
        _wire_text(item["label"], 160)
    return size


def check_result(request: str, manifest: dict) -> dict[str, dict]:
    """Validate even metadata-only responses. Return just the expected binary parts."""
    doi, focus, source = _scope(request)
    _expect(isinstance(manifest, dict) and set(manifest) in (FIELDS, FIELDS | {"main"}))
    _expect(manifest["doi"] == doi and type(manifest["files"]) is bool)
    state = manifest["state"]
    _expect(isinstance(state, str) and state in STATUS and state != "quarantine")
    _wire_text(manifest["title"], 512)
    _wire_text(manifest["reason"], 200)
    supplements = manifest["supplements"]
    _expect(isinstance(supplements, list) and len(supplements) <= (1 if focus else MAX_FILES))
    _expect((state == "done") == ("main" in manifest))
    _expect(
        (state == "attachment") == (bool(supplements) and "main" not in manifest and bool(focus))
    )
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
    # Reasons appear directly in task summaries. Never let a remote sender
    # substitute a command or claim a different transfer status in this field.
    reason = _reason(state, manifest.get("main"), len(supplements), focus)
    _expect(manifest["reason"] in ("", STATUS[state], reason, reason + "，未包含本地导入"))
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
    _expect(isinstance(state, str) and state in STATUS and state != "quarantine")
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
            _expect(
                parsed.scheme in ("https", "http") and parsed.hostname and parsed.username is None
            )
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
    elif focus and count:
        state = "attachment"
    elif state in ("done", "attachment"):
        state = "missing"
    reason = _reason(state, out.get("main"), count, focus)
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
