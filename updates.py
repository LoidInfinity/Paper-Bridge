"""Check the project's GitHub Releases and download a verified Windows portable build."""

import hashlib
import http.client
import io
import json
import re
import tempfile
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, urlsplit

from version import VERSION

REPOSITORY = "LoidInfinity/Paper-Bridge"
RELEASES_URL = f"https://github.com/{REPOSITORY}/releases"
_API = f"https://api.github.com/repos/{REPOSITORY}/releases?per_page=100"
_ASSET_HOSTS = {"release-assets.githubusercontent.com", "objects.githubusercontent.com"}
_PRODUCTS = ("PaperBridge", "PaperBridge-Link")
CHANNEL_LABELS = {"stable": "稳定版", "beta": "公测版", "alpha": "内测版"}
_MAX_ARCHIVE = 256 * 1024**2
_MAX_CHECKSUM = 512
_IDENTIFIERS = r"[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)*"
_SEMVER = re.compile(
    r"v?(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    rf"(?:-({_IDENTIFIERS}))?(?:\+{_IDENTIFIERS})?"
)


class UpdateError(RuntimeError):
    """An update failure suitable for display without URLs or local paths."""


class UpdateCancelled(Exception):
    pass


def version_key(text):
    match = _SEMVER.fullmatch(text) if isinstance(text, str) and len(text) <= 96 else None
    if not match:
        raise ValueError("版本号格式无效")
    major, minor, patch, pre = match.groups()
    suffix = []
    for part in pre.split(".") if pre else ():
        if part.isdigit() and len(part) > 1 and part.startswith("0"):
            raise ValueError("预发行版编号不能有前导零")
        suffix.append((0, int(part)) if part.isdigit() else (1, part))
    return int(major), int(minor), int(patch), pre is None, tuple(suffix)


def _asset_url(tag, filename):
    return f"{RELEASES_URL}/download/{quote(tag, safe='')}/{quote(filename, safe='')}"


@dataclass(frozen=True)
class Release:
    product: str
    tag: str
    notes: str
    size: int
    checksum_size: int
    digest: str | None = None
    checksum_digest: str | None = None

    @property
    def version(self):
        return self.tag.removeprefix("v")

    @property
    def url(self):
        return f"{RELEASES_URL}/tag/{quote(self.tag, safe='')}"

    @property
    def filename(self):
        return f"{self.product}-{self.version}-Windows-x64.zip"


def _asset(assets, tag, filename, limit):
    matches = [a for a in assets if isinstance(a, dict) and a.get("name") == filename]
    if len(matches) != 1 or matches[0].get("state") != "uploaded":
        raise UpdateError(f"发布文件缺失、重复或尚未上传完成，请稍后重试。需要 {filename}")
    asset = matches[0]
    size = asset.get("size")
    if type(size) is not int or not 0 < size <= limit:
        raise UpdateError("发布文件大小无效或超过限制。")
    url = _asset_url(tag, filename)
    if asset.get("browser_download_url") not in (url, url.replace("%2B", "+")):
        raise UpdateError("发布文件地址与官方仓库不匹配。")
    digest = asset.get("digest")
    if digest is not None:
        if not isinstance(digest, str) or not re.fullmatch("sha256:[0-9a-fA-F]{64}", digest):
            raise UpdateError("GitHub 提供的文件摘要无效。")
        digest = digest[7:].lower()
    return size, digest


def select_release(releases, product, channel, current=VERSION):
    """Choose the highest newer version before inspecting its assets. Never silently fall back."""
    if product not in _PRODUCTS or not isinstance(channel, str) or channel not in CHANNEL_LABELS:
        raise UpdateError("程序名称或更新渠道无效。")
    if not isinstance(releases, list):
        raise UpdateError("GitHub 版本列表格式无效。")
    try:
        best = version_key(current)
    except ValueError:
        raise UpdateError("无法识别当前程序版本。") from None
    chosen = None
    for row in releases:
        if not isinstance(row, dict) or row.get("draft"):
            continue
        try:
            key = version_key(row.get("tag_name"))
        except ValueError:
            continue
        if key <= best:
            continue
        if not key[3] or row.get("prerelease"):
            if channel == "stable":
                continue
            if channel == "beta" and (not key[4] or key[4][0][1] not in ("beta", "rc")):
                continue
        best, chosen = key, row
    if chosen is None:
        return None
    assets = chosen.get("assets")
    if not isinstance(assets, list):
        raise UpdateError("新版缺少发布文件清单。")
    tag = chosen["tag_name"]
    name = f"{product}-{tag.removeprefix('v')}-Windows-x64.zip"
    size, digest = _asset(assets, tag, name, _MAX_ARCHIVE)
    checksum_size, checksum_digest = _asset(assets, tag, name + ".sha256", _MAX_CHECKSUM)
    body = chosen.get("body")
    notes = ""
    if isinstance(body, str):
        notes = "".join(c for c in body[:4096] if c.isprintable() or c in "\n\t").strip()
    return Release(product, tag, notes, size, checksum_size, digest, checksum_digest)


def _check_cancel(cancelled):
    if cancelled():
        raise UpdateCancelled()


def _read(url, output, limit, *, exact=False, progress=None, cancelled=lambda: False):
    """No browser session, netrc, cookies or authorization headers. Validate each redirect first."""
    api = url == _API
    headers = {
        "User-Agent": f"PaperBridge/{VERSION}",
        "Accept": "application/vnd.github+json" if api else "application/octet-stream",
    }
    deadline = time.monotonic() + (45 if api else 600)
    try:
        for hop in range(4):
            _check_cancel(cancelled)
            parts = urlsplit(url)
            allowed = _ASSET_HOSTS if hop else ({"api.github.com"} if api else {"github.com"})
            if (
                parts.scheme != "https"
                or parts.netloc not in allowed
                or parts.fragment
                or not parts.path.startswith("/")
            ):
                raise UpdateError("更新下载地址未通过检查。")
            target = parts.path + ("?" + parts.query if parts.query else "")
            with closing(http.client.HTTPSConnection(parts.netloc, timeout=15)) as conn:
                conn.request("GET", target, headers=headers)
                with conn.getresponse() as response:
                    if not api and response.status in (301, 302, 303, 307, 308):
                        url = response.getheader("Location", "")
                        continue
                    if response.status in (403, 429):
                        raise UpdateError("GitHub 暂时限制访问，请稍后重试。")
                    if response.status != 200:
                        raise UpdateError(f"GitHub 请求失败（HTTP {response.status}）。")
                    length = response.getheader("Content-Length")
                    if length is not None and (
                        not length.isdecimal() or int(length) > limit or (exact and int(length) != limit)
                    ):
                        raise UpdateError("下载大小与发布信息不一致或超过限制。")
                    digest = hashlib.sha256()
                    total = 0
                    while True:
                        _check_cancel(cancelled)
                        if time.monotonic() > deadline:
                            raise UpdateError("更新请求超时，请稍后重试。")
                        chunk = response.read1(min(limit - total + 1, 128 * 1024))
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > limit:
                            raise UpdateError("下载内容超过大小限制。")
                        output.write(chunk)
                        digest.update(chunk)
                        if progress:
                            progress(total, limit)
                    if (exact and total != limit) or (length is not None and total != int(length)):
                        raise UpdateError("下载不完整，请重新下载。")
                    return digest.hexdigest()
    except (http.client.HTTPException, ValueError, OSError):
        _check_cancel(cancelled)
        raise UpdateError("无法读取更新，请检查网络和磁盘空间后重试。") from None
    raise UpdateError("下载重定向次数过多。")


def check_updates(product, channel, current=VERSION):
    data = io.BytesIO()
    _read(_API, data, 8 * 1024**2)
    try:
        releases = json.loads(data.getvalue())
    except (ValueError, RecursionError):
        raise UpdateError("无法解析 GitHub 更新信息。") from None
    return select_release(releases, product, channel, current)


def fetch_update(release, workdir: Path, progress=lambda done, total: None, cancelled=lambda: False):
    """Only expose the final ZIP after the two assets and all available digests agree."""
    _check_cancel(cancelled)
    try:
        version_key(release.tag)
    except ValueError:
        raise UpdateError("待下载版本无效。") from None
    if (
        release.product not in _PRODUCTS
        or type(release.size) is not int
        or not 0 < release.size <= _MAX_ARCHIVE
        or type(release.checksum_size) is not int
        or not 0 < release.checksum_size <= _MAX_CHECKSUM
    ):
        raise UpdateError("待下载文件信息无效。")
    url = _asset_url(release.tag, release.filename)
    checksum = io.BytesIO()
    sidecar_hash = _read(
        url + ".sha256", checksum, release.checksum_size, exact=True, cancelled=cancelled
    )
    if release.checksum_digest and sidecar_hash != release.checksum_digest:
        raise UpdateError("校验文件与 GitHub 的 SHA-256 摘要不符。")
    match = re.fullmatch(
        rb"([a-fA-F0-9]{64})  " + re.escape(release.filename.encode("ascii")) + rb"(?:\r?\n)?",
        checksum.getvalue(),
    )
    if not match:
        raise UpdateError("校验文件格式或目标文件名不匹配。")
    expected = match[1].decode("ascii").lower()
    if release.digest and expected != release.digest:
        raise UpdateError("更新包校验值与 GitHub 的 SHA-256 摘要不符。")
    destination = Path(workdir) / release.filename
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=destination.parent) as temp:
            pending = Path(temp) / "download.part"
            with pending.open("xb") as output:
                actual = _read(
                    url, output, release.size, exact=True, progress=progress, cancelled=cancelled
                )
            _check_cancel(cancelled)
            if actual != expected:
                raise UpdateError("更新包 SHA-256 校验失败，已取消更新。")
            if destination.exists() or destination.is_symlink():
                raise UpdateError("更新文件已存在，请重试。")
            pending.rename(destination)
            return destination, actual
    except OSError:
        raise UpdateError("无法保存更新包，请检查磁盘空间和目录权限。") from None
