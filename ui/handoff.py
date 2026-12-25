"""Offline transfers between the local library and the paired-device views."""

import json
import re
import stat
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlsplit

from acquisition.collector import STATUS
from acquisition.sources import Problem, doi_url, parse_input
from bridge.core import folder_of
from bridge.payload import _verify, check_result
from bridge.wire import ID, MAX_JSON, broken_link, canonical, read_limited


def overlap(a: Path, b: Path) -> bool:
    """Compare both directions after resolving relative paths and Windows aliases."""
    left, right = Path(a).expanduser().resolve(), Path(b).expanduser().resolve()
    return left.is_relative_to(right) or right.is_relative_to(left)


def campus_url(row):
    """Revalidate a claimed campus request. Never follow a URL from a result or PDF."""
    if (
        not isinstance(row, dict)
        or row.get("role", "campus") != "campus"
        or row.get("stage") not in ("running", "sending", "done")
        or row.get("issue")
        or row.get("risk")
        or row.get("security_warning")
        or not isinstance(row.get("id"), str)
        or not ID.fullmatch(row["id"])
        or type(row.get("when")) is not int
        or type(row.get("rev")) is not int
        or not 0 <= row["rev"] <= 9999
    ):
        return ""
    item = row.get("item")
    try:
        if item == "ping" or canonical(item) != item:
            return ""
        packet = row.get("outbox", {})
        if not isinstance(packet, dict) or packet.get("alert"):
            return ""
        for manifest in (row.get("result"), packet.get("result")):
            if manifest is not None:
                check_result(item, manifest)
                if manifest["state"] == "quarantine":
                    return ""
        # canonical only accepts DOI strings and exact public Nature MOESM permalinks.
        return item if item.startswith("https://www.nature.com/articles/") else doi_url(item)
    except (ValueError, TypeError, KeyError, Problem):
        return ""


def campus_preview(row):
    """A display-only projection, intentionally missing local paths and executable actions."""
    if not campus_url(row):
        return None
    result = row.get("result") or {}
    doi, _, _ = parse_input(row["item"])
    target = row["item"].partition("#")[2]
    status = {"running": "正在获取", "sending": "正在回传", "done": "查看回执"}[row["stage"]]
    return (
        STATUS.get(result.get("state"), status),
        result.get("title") or "—",
        doi + ("#" + target if target else ""),
        result.get("main", {}).get("pages", "—"),
        len(result["supplements"]) if result else "—",
    )


def _bridge_item(line):
    # parse_input intentionally drops DOI fragments. Never call it on an attachment request.
    if len(line) > 2048 or any(ord(c) < 32 for c in line):
        raise ValueError("条目过长或含控制字符。")
    try:
        return canonical(line)
    except ValueError:
        pass
    try:
        url = urlsplit(line)
    except ValueError:
        raise ValueError("网址格式有误，请改用 DOI。") from None
    path = unquote(url.path)
    host = (url.hostname or "").lower()
    params = parse_qsl(url.query, keep_blank_values=True)
    if "#" in path or any(
        re.search("file|attach|supplement|moesm", key, re.IGNORECASE) or "moesm" in value.lower()
        for key, value in params
    ):
        raise ValueError("指定附件请使用带 #MOESM 编号的 Nature 文章链接。")
    if "#" in line:
        try:
            return canonical(url._replace(query="").geturl()) if url.fragment else canonical(line)
        except ValueError:
            raise ValueError(
                "无法保留此定位标记，请核对 Nature #MOESM 编号或明确填写 DOI。"
            ) from None
    if (
        host.endswith(".nature.com")
        and "/articles/" in path
        and not re.fullmatch(r"/articles/[a-zA-Z0-9.-]+/?", path)
    ):
        raise ValueError("请使用 Nature 文章入口或指定附件链接。")
    if "plos.org" in host and (
        not (host == "plos.org" or host.endswith(".plos.org"))
        or not path.rstrip("/").endswith("/article")
        or sum(k == "id" for k, _ in params) != 1
    ):
        raise ValueError("请使用包含唯一 DOI 的 PLOS 文章入口。")
    doi, _, _ = parse_input(line)
    if not doi:
        raise ValueError("未识别到 DOI，请先在本地核对题名或网址。")
    return canonical(doi)


def bridge_inputs(lines: list[str]) -> list[str]:
    """Convert an entire batch or report the first error. Never submit a partial selection."""
    items = {}
    for number, raw in enumerate(lines, 1):
        if not isinstance(raw, str):
            raise ValueError(f"第 {number} 行不是文本。")  # noqa: TRY004
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        try:
            item = _bridge_item(line)
        except (Problem, ValueError) as exc:
            raise ValueError(f"第 {number} 行无法转交。{exc}") from None
        items[item] = None
        if len(items) > 25:
            raise ValueError(f"第 {number} 行超过每批 25 项的上限，请分批转交。")
    if not items:
        raise ValueError("请先填写 DOI、文章入口或指定 Nature 附件链接。")
    return list(items)


def _check_path(path):
    info = path.lstat()
    if (
        broken_link(path)
        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        or path.resolve(strict=True) != path
    ):
        raise ValueError("收件路径已重定向，请核对原收件目录。")
    return info


def _receipt(row):
    item, jid, rev = row.get("item"), row.get("id"), row.get("rev")
    if (
        not isinstance(jid, str)
        or not ID.fullmatch(jid)
        or type(rev) is not int
        or not 1 <= rev <= 9999
        or canonical(item) != item
    ):
        raise ValueError("任务标识或版本无效。")
    name = f"{folder_of(item)}-{jid}.r{rev:04d}"
    root = Path(row.get("local_root") or "")
    if row.get("dest") != name or not root.is_absolute():
        raise ValueError("收件目录与任务不匹配。")
    dest = root / name
    _check_path(root)
    _check_path(dest)
    metadata = dest / "metadata.json"
    info = _check_path(metadata)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("收件清单不是独立文件。")
    saved = json.loads(read_limited(metadata, MAX_JSON).decode("utf-8"))
    # Older clients kept the manifest only in the receipt directory.
    result = row.get("result", saved)
    entries = check_result(item, result)
    if result is not saved:
        check_result(item, saved)
        if saved != result:
            raise ValueError("收件清单与任务回执不一致。")
    if not result["files"]:
        raise ValueError("本次仅回传清单，未收到附件文件。")
    return dest, entries


def received_tables(row: dict) -> list[Path]:
    """Return only verified tables for this client's exact accepted revision."""
    if (
        not isinstance(row, dict)
        or row.get("role", "client") != "client"
        or row.get("stage") != "done"
        or row.get("issue")
        or row.get("item") == "ping"
    ):
        raise ValueError("请在发起端选择一条已验收的文献任务。")
    try:
        dest, entries = _receipt(row)
        paths = []
        for name, entry in entries.items():
            if name.endswith((".xlsx", ".csv", ".tsv")):
                path = dest / name
                try:
                    _verify(path, entry)
                except ValueError:
                    raise ValueError(
                        "表格路径、大小或 SHA-256 校验失败，请重新核对收件。"
                    ) from None
                paths.append(path)
    except (OSError, TypeError, RuntimeError, Problem, UnicodeError, json.JSONDecodeError):
        raise ValueError("无法读取原收件清单或表格，请检查文件是否完整。") from None
    if not paths:
        raise ValueError("本次回传没有可筛查的 XLSX、CSV 或 TSV 表格。")
    return paths
