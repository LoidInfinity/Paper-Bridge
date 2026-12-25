"""Real-browser fallback for pages that only load after a site verification.

A normal browser can complete the JavaScript challenge that ``requests`` cannot.
The browser is started with its own temporary profile, driven over the local
DevTools protocol, maximized, and closed again after one document.  If the
page asks for a click, a login or anything else that is not automatic, the
current screen and a small safe report are archived under ``browser/`` in the
task directory and the caller receives a normal failure result.
"""

import base64
import json
import os
import random
import re
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote, urlsplit

from acquisition.sources import (
    LIMIT,
    Problem,
    article_info,
    check_response,
    check_url,
    clean_url,
    is_cnki,
)

try:  # Optional: the rest of PaperBridge remains usable without this package.
    import websocket
except ImportError:  # pragma: no cover - exercised only on installations without the extra
    websocket = None

PROFILE_PREFIX = "PaperBridgeBrowser-"
DEFAULT_TIMEOUT = 60
INTERACTIVE_GRACE = 20
PAUSE_MIN = 1.1
PAUSE_MAX = 2.0
CHALLENGE_TITLE = (
    "just a moment",
    "请稍候",
    "請稍候",
    "checking your browser",
    "attention required",
    "security check",
    "安全验证",
    "安全驗證",
)
CHALLENGE_TEXT = (
    "just a moment",
    "checking your browser",
    "verify you are human",
    "verify you're human",
    "verify that you're not a robot",
    "verify you are not a robot",
    "请验证您是真人",
    "正在进行安全验证",
    "正在進行安全驗證",
    "請驗證您是真人",
    "安全驗證",
    "cf-challenge-running",
    "challenge-platform",
    "enable javascript and cookies to continue",
)
LOGIN_TEXT = (
    "sign in to access",
    "log in to access",
    "access through your institution",
    "purchase this article",
    "buy article pdf",
    "preview of subscription content",
    "请登录",
    "机构登录",
    "订阅以访问",
)
CAPTCHA_FRAME = re.compile(r"challenges\.cloudflare\.com|recaptcha|hcaptcha|turnstile", re.I)
URL_OPEN = urllib.request.build_opener(urllib.request.ProxyHandler({}))

_STATE_JS = r"""(() => {
  const visible = (e) => {
    if (!e) return false;
    const r = e.getBoundingClientRect();
    const s = getComputedStyle(e);
    return s.display !== 'none' && s.visibility !== 'hidden' && r.width > 0 && r.height > 0;
  };
  const frames = Array.from(document.querySelectorAll('iframe'))
    .filter(visible).map((f) => f.src || '').filter(Boolean);
  const pdf = Array.from(document.querySelectorAll('a[href]')).slice(0, 500)
    .some((a) => /\.pdf(?:$|[?#])|\/(?:e?pdf|pdfdirect)(?:[/?#]|$)|articlepdf|article-pdf/i
      .test(a.getAttribute('href') || ''));
  return {
    title: document.title || '',
    text: (document.body ? document.body.innerText : '').replace(/\s+/g, ' ').slice(0, 4000),
    url: location.href,
    meta: !!document.querySelector(
      'meta[name="citation_title"], meta[name="citation_pdf_url"], meta[name="citation_doi"]'),
    pdf,
    password: Array.from(document.querySelectorAll('input[type="password"]')).some(visible),
    frames,
    cf: typeof window._cf_chl_opt === 'object'
      || !!document.querySelector('script[src*="challenge-platform"]'),
    ready: document.readyState
  };
})()"""

_CNKI_PDF_JS = r"""(() => {
  const visible = (e) => {
    const r = e.getBoundingClientRect();
    const s = getComputedStyle(e);
    return s.display !== 'none' && s.visibility !== 'hidden' && r.width > 0 && r.height > 0;
  };
  const link = Array.from(document.querySelectorAll('a[href]')).find((a) => {
    const text = (a.innerText || a.textContent || '').replace(/\s+/g, ' ').trim();
    return visible(a) && /^PDF\s*(?:下载|下載|download)/i.test(text);
  });
  if (!link) return null;
  link.scrollIntoView({block: 'center'});
  const r = link.getBoundingClientRect();
  return {x: r.left + r.width / 2, y: r.top + r.height / 2, href: link.href};
})()"""


def _cnki_title(title):
    cleaned = re.sub(
        r"\s*[-–—|]\s*(?:中国知网|CNKI)\s*$", "", (title or "").strip(), flags=re.I
    )
    return cleaned or (title or "").strip()


def browser_path():
    """Return a locally installed Chromium browser, preferring Microsoft Edge."""
    override = os.environ.get("PAPERBRIDGE_BROWSER", "").strip()
    candidates = [Path(override)] if override else []
    for env_name in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        base = os.environ.get(env_name)
        if not base:
            continue
        candidates.extend(
            (
                Path(base) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
                Path(base) / "Google" / "Chrome" / "Application" / "chrome.exe",
            )
        )
    for path in candidates:
        if path.is_file():
            return str(path)
    for name in ("msedge", "chrome"):
        found = shutil.which(name)
        if found:
            return found
    return ""


def is_challenge(title, text, article_meta=False, challenge_flag=False):
    """Recognise the localized Cloudflare interstitial without a fixed language."""
    title = (title or "").casefold()
    if any(marker in title for marker in CHALLENGE_TITLE):
        return True
    if article_meta:
        return False
    if challenge_flag:
        return True
    text = (text or "").casefold()
    return any(marker in text for marker in CHALLENGE_TEXT)


def _login_page(state):
    text = (state.get("text") or "").casefold()
    return bool(state.get("password")) or any(marker in text for marker in LOGIN_TEXT)


def _interactive(state):
    return any(CAPTCHA_FRAME.search(src) for src in state.get("frames") or [])


def _free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _pause(stop=lambda: False):
    """Pause between browser operations without blocking the stop button."""
    until = time.monotonic() + random.uniform(PAUSE_MIN, PAUSE_MAX)
    while True:
        if stop():
            raise InterruptedError("已停止")
        remaining = until - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(0.2, remaining))


def _profile_dir():
    base = os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()
    return Path(base) / "PaperBridgeBrowser" / "profile"


def open_verification_browser(url):
    """Open a manual browser window using the same persistent profile."""
    executable = browser_path()
    if not executable:
        return False
    try:
        profile = _profile_dir()
        profile.mkdir(parents=True, exist_ok=True)
    except OSError:
        return False
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        subprocess.Popen(
            [
                executable,
                f"--user-data-dir={profile}",
                "--start-maximized",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-session-crashed-bubble",
                "--new-window",
                url,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
        )
    except OSError:
        return False
    return True


def _stop_process(process):
    if process is None:
        return
    try:
        if process.poll() is None:
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                timeout=15,
            )
        process.wait(timeout=3)
    except Exception:
        pass


def _debug_pages(port):
    url = f"http://127.0.0.1:{port}/json/list"
    with URL_OPEN.open(url, timeout=2) as response:
        return json.loads(response.read().decode("utf-8"))


def _wait_page(port, process, stop, timeout=30):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if stop():
            raise InterruptedError("已停止")
        if process.poll() is not None:
            raise RuntimeError("浏览器提前退出")
        try:
            pages = _debug_pages(port)
        except (OSError, ValueError):
            pages = []
        for page in pages:
            if page.get("type") == "page" and page.get("webSocketDebuggerUrl"):
                return page
        time.sleep(0.25)
    raise RuntimeError("浏览器调试端口未就绪")


def _launch_browser(executable, profile, stop):
    port = _free_port()
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    process = subprocess.Popen(
        [
            executable,
            f"--remote-debugging-port={port}",
            "--remote-allow-origins=*",
            f"--user-data-dir={profile}",
            "--start-maximized",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-session-crashed-bubble",
            "--disable-background-timer-throttling",
            "--disable-renderer-backgrounding",
            "--disable-backgrounding-occluded-windows",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=flags,
    )
    try:
        return process, _wait_page(port, process, stop)
    except BaseException:
        _stop_process(process)
        raise


class _CDP:
    def __init__(self, url):
        if websocket is None:
            raise RuntimeError("未安装浏览器自动化组件")
        self._socket = websocket.create_connection(
            url,
            timeout=15,
            suppress_origin=True,
            http_no_proxy=["127.0.0.1", "localhost"],
        )
        self._id = 0

    def call(self, method, params=None, timeout=60):
        self._id += 1
        wanted = self._id
        self._socket.settimeout(timeout)
        self._socket.send(
            json.dumps({"id": wanted, "method": method, "params": params or {}}, ensure_ascii=False)
        )
        while True:
            raw = self._socket.recv()
            if raw in (None, b""):
                raise ConnectionError("浏览器连接已关闭")
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8")
            message = json.loads(raw)
            if message.get("id") != wanted:
                continue
            if "error" in message:
                raise RuntimeError(str(message["error"].get("message", "浏览器调试命令失败")))
            return message.get("result", {})

    def evaluate(self, expression, *, await_promise=False, timeout=30):
        result = self.call(
            "Runtime.evaluate",
            {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": await_promise,
            },
            timeout=timeout,
        )
        if "exceptionDetails" in result:
            raise RuntimeError("页面脚本执行失败")
        value = result.get("result", {})
        if value.get("subtype") == "error":
            raise RuntimeError("页面脚本返回错误")
        return value.get("value")

    def close(self):
        try:
            self._socket.close()
        except Exception:
            pass


def _screen_bytes(cdp):
    try:
        encoded = cdp.call("Page.captureScreenshot", {"format": "png"}, timeout=30).get("data")
        return base64.b64decode(encoded) if encoded else b""
    except Exception:
        return b""


def _archive(folder, reason, url, title, png):
    """Store a screenshot plus a minimal, query-free report beside the paper."""
    base = Path(folder) / "browser"
    try:
        base.mkdir(parents=True, exist_ok=True)
    except OSError:
        return "", ""
    when = datetime.now().astimezone()
    stem = "failure-" + when.strftime("%Y%m%d-%H%M%S-%f")
    screenshot = report = ""
    if png:
        try:
            (base / (stem + ".png")).write_bytes(png)
            screenshot = "browser/" + stem + ".png"
        except OSError:
            pass
    try:
        safe_title = re.sub(r"[\x00-\x1f\x7f]+", " ", str(title or ""))[:300]
        payload = {
            "when": when.isoformat(timespec="seconds"),
            "reason": str(reason)[:500],
            "url": clean_url(str(url or "")),
            "title": safe_title,
            "screenshot": screenshot,
        }
        (base / (stem + ".json")).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        report = "browser/" + stem + ".json"
    except (OSError, ValueError):
        pass
    return screenshot, report


def _header_map(raw):
    """Keep the header spelling used by attachments.inspect_file/filename."""
    return {str(key).title(): value for key, value in (raw or {}).items() if isinstance(key, str)}


def _load_resource(cdp, frame_id, url, limit):
    """Read a resource through the browser network stack, without page CORS."""
    try:
        loaded = cdp.call(
            "Network.loadNetworkResource",
            {
                "frameId": frame_id,
                "url": url,
                "options": {"disableCache": False, "includeCredentials": True},
            },
            timeout=120,
        )
    except Exception:
        return b"", {}, 0, "network"
    resource = loaded.get("resource") or {}
    headers = _header_map(resource.get("headers"))
    try:
        status = int(resource.get("httpStatusCode") or 0)
    except (TypeError, ValueError):
        status = 0
    stream = resource.get("stream")
    if not stream:
        return b"", headers, status, None if resource.get("success") else "network"
    try:
        declared = int(headers.get("Content-Length") or 0)
    except (TypeError, ValueError):
        declared = 0
    data = bytearray()
    error = "size" if declared > limit else ""
    if not error:
        try:
            while True:
                chunk = cdp.call("IO.read", {"handle": stream, "size": 1024 * 1024}, timeout=180)
                raw = chunk.get("data") or ""
                if chunk.get("base64Encoded"):
                    data.extend(base64.b64decode(raw))
                else:
                    data.extend(raw.encode("utf-8"))
                if len(data) > limit:
                    error = "size"
                    break
                if chunk.get("eof"):
                    break
        except Exception:
            error = "network"
    try:
        cdp.call("IO.close", {"handle": stream}, timeout=10)
    except Exception:
        pass
    if error:
        return b"", headers, status, error
    return bytes(data), headers, status, None


class _BrowserWeb:
    """Web-compatible reader used to collect attachments in the open browser."""

    def __init__(self, cdp, frame_id, page_url, stop=lambda: False):
        self._cdp = cdp
        self._frame_id = frame_id
        self._stop = stop
        self.page_url = page_url
        self.headers = {}

    def get(self, url, limit=LIMIT):
        safe = check_url(url)
        last = None
        for attempt in range(3):
            _pause(self._stop)
            data, headers, status, error = _load_resource(
                self._cdp, self._frame_id, safe, limit
            )
            self.headers = headers
            if error == "size":
                raise Problem("size", "超过 70 MiB")
            if error:
                try:
                    check_response(status, b"", headers)
                    last = Problem("network", "浏览器下载失败")
                except Problem as exc:
                    last = exc
            else:
                try:
                    check_response(status, data, headers)
                    return data, safe
                except Problem as exc:
                    last = exc
                    if exc.code not in ("challenge", "access", "rate", "busy", "network"):
                        raise
        raise last or Problem("network", "浏览器下载失败")


def _science_direct_pdf_tab(url):
    parts = urlsplit(url)
    return (parts.hostname or "").lower().endswith("sciencedirect.com") and "/pdfft" in parts.path.lower()


def _pdf_asset_url(url):
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    return host.endswith("pdf.sciencedirectassets.com") or parts.path.lower().endswith(".pdf")


def _pdf_from_page(cdp):
    expression = r"""(async () => {
      try {
        const response = await fetch(location.href, {credentials: 'include'});
        const contentType = response.headers.get('content-type') || '';
        const buffer = await response.arrayBuffer();
        if (!/pdf/i.test(contentType) || buffer.byteLength > __LIMIT__) {
          return {status: response.status, type: contentType, len: buffer.byteLength};
        }
        const blob = new Blob([buffer], {type: contentType});
        const encoded = await new Promise((resolve, reject) => {
          const reader = new FileReader();
          reader.onload = () => resolve(reader.result);
          reader.onerror = () => reject(reader.error || new Error('read failed'));
          reader.readAsDataURL(blob);
        });
        return {
          status: response.status,
          type: contentType,
          len: buffer.byteLength,
          data: String(encoded).slice(String(encoded).indexOf(',') + 1)
        };
      } catch (error) {
        return {error: String(error)};
      }
    })()""".replace("__LIMIT__", str(LIMIT))
    try:
        result = cdp.evaluate(expression, await_promise=True, timeout=180)
    except Exception:
        return b""
    if not isinstance(result, dict) or result.get("error"):
        return b""
    if "pdf" not in str(result.get("type") or "").lower():
        return b""
    try:
        data = base64.b64decode(result.get("data") or "")
    except Exception:
        return b""
    return data if data.startswith(b"%PDF-") else b""


def _pdf_via_tab(cdp, url, stop, timeout=60):
    if stop():
        raise InterruptedError("已停止")
    navigation = cdp.call("Page.navigate", {"url": url}, timeout=30)
    if navigation.get("errorText"):
        return b"", ""
    deadline = time.monotonic() + timeout
    final = ""
    while time.monotonic() < deadline:
        if stop():
            raise InterruptedError("已停止")
        try:
            state = cdp.evaluate(_STATE_JS, timeout=10)
        except Exception:
            state = None
        if isinstance(state, dict):
            final = state.get("url") or final
            if _pdf_asset_url(final) and state.get("ready") == "complete":
                time.sleep(2)
                data = _pdf_from_page(cdp)
                if data:
                    return data, final
        time.sleep(1.5)
    return b"", final


def _cnki_pdf(cdp, stop, timeout=45):
    """Click CNKI's in-page PDF download control and capture the browser download.

    The link points at a one-use download order page, not at a .pdf asset.  A
    synthetic JavaScript click is not treated as a user gesture by this site, so
    the button is pressed through DevTools input events.  The browser profile's
    own institution/personal session supplies the entitlement; no login or
    verification is bypassed here.
    """
    download_dir = Path(tempfile.mkdtemp(prefix="PaperBridgeCNKI-"))
    try:
        _pause(stop)
        try:
            link = cdp.evaluate(_CNKI_PDF_JS, timeout=15)
        except Exception:
            return b"", "知网 PDF 下载入口读取失败"
        if not isinstance(link, dict):
            return b"", "知网页面未提供 PDF 下载入口（可能仅有 CAJ 版本）"
        x, y = link.get("x"), link.get("y")
        if not isinstance(x, (int, float)) or not isinstance(y, (int, float)):
            return b"", "知网 PDF 下载入口异常"
        configured = False
        for method in ("Browser.setDownloadBehavior", "Page.setDownloadBehavior"):
            try:
                cdp.call(
                    method,
                    {"behavior": "allow", "downloadPath": str(download_dir)},
                    timeout=15,
                )
                configured = True
                break
            except Exception:
                continue
        if not configured:
            return b"", "知网下载目录设置失败"
        try:
            cdp.call("Page.bringToFront", timeout=15)
        except Exception:
            pass
        try:
            for kind in ("mouseMoved", "mousePressed", "mouseReleased"):
                cdp.call(
                    "Input.dispatchMouseEvent",
                    {
                        "type": kind,
                        "x": x,
                        "y": y,
                        "button": "left",
                        "buttons": 0 if kind == "mouseReleased" else 1,
                        "clickCount": 1,
                    },
                    timeout=15,
                )
                time.sleep(0.1)
        except Exception:
            return b"", "知网 PDF 下载点击失败"
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if stop():
                raise InterruptedError("已停止")
            files = [path for path in download_dir.rglob("*") if path.is_file()]
            partial = any(
                path.suffix.lower() in (".crdownload", ".part", ".tmp") for path in files
            )
            pdfs = sorted(
                (
                    path
                    for path in files
                    if path.suffix.lower() == ".pdf" and path.stat().st_size > 0
                ),
                key=lambda path: path.stat().st_mtime,
                reverse=True,
            )
            if pdfs and not partial:
                for path in pdfs:
                    try:
                        data = path.read_bytes()
                    except OSError:
                        continue
                    if data.startswith(b"%PDF-"):
                        return data, ""
            time.sleep(0.5)
        return b"", "知网 PDF 下载未完成，可能需要登录或订阅"
    finally:
        shutil.rmtree(download_dir, ignore_errors=True)


def fetch(
    url,
    folder,
    *,
    log=print,
    stop=lambda: False,
    timeout=DEFAULT_TIMEOUT,
    extra=(),
    during=None,
):
    """Open ``url`` in a real, maximized browser and download the article PDF.

    The browser uses a dedicated persistent profile so a completed site
    verification can be reused.  If that profile is busy, a temporary one is
    used instead.  When the main PDF is ready, ``during(info, web, pdf, url)``
    may collect page attachments while the verified session is still open.
    The tab is explicitly closed before this function returns.  Failure is a
    value, not an exception: the result carries a stable reason and archived
    screenshot.
    """
    folder = Path(folder)
    process = cdp = None
    profile = ""
    temporary_profile = False
    state = None
    final = title = ""
    started = None

    def fail(reason, *, shot=True):
        png = _screen_bytes(cdp) if shot and cdp is not None else b""
        screenshot, report = _archive(folder, reason, final or url, title, png)
        return {
            "ok": False,
            "reason": reason,
            "screenshot": screenshot,
            "report": report,
            "url": clean_url(final or url) or "",
            "title": title[:300],
            "pdf": b"",
            "source": "",
            "info": {},
        }

    try:
        if websocket is None:
            return fail("未安装浏览器自动化组件（websocket-client）", shot=False)
        if stop():
            raise InterruptedError("已停止")
        executable = browser_path()
        if not executable:
            return fail("未找到 Microsoft Edge 或 Google Chrome", shot=False)
        _pause(stop)
        persistent = _profile_dir()
        try:
            persistent.mkdir(parents=True, exist_ok=True)
        except OSError:
            persistent = None
        for candidate in (persistent, None):
            if candidate is None:
                profile = tempfile.mkdtemp(prefix=PROFILE_PREFIX)
                temporary_profile = True
                log("  持久化浏览器配置不可用，本次使用临时配置")
            else:
                profile = str(candidate)
                temporary_profile = False
            try:
                process, page = _launch_browser(executable, profile, stop)
                break
            except InterruptedError:
                raise
            except Exception:
                _stop_process(process)
                process = None
                if temporary_profile:
                    shutil.rmtree(profile, ignore_errors=True)
                    profile = ""
                if candidate is None:
                    raise
        if process is None:
            raise RuntimeError("浏览器启动失败")
        cdp = _CDP(page["webSocketDebuggerUrl"])
        try:
            window = cdp.call("Browser.getWindowForTarget", {"targetId": page["id"]}, timeout=15)
            cdp.call(
                "Browser.setWindowBounds",
                {"windowId": window["windowId"], "bounds": {"windowState": "maximized"}},
                timeout=15,
            )
        except Exception:
            # The launch flag already asked for a maximized window.
            pass
        cdp.call("Page.enable", timeout=15)
        try:
            cdp.call("Page.bringToFront", timeout=15)
        except Exception:
            pass
        navigation = cdp.call("Page.navigate", {"url": url}, timeout=30)
        if navigation.get("errorText"):
            return fail("页面打开失败")
        log("  浏览器已打开，等待网站验证")
        started = time.monotonic()
        deadline = started + timeout
        cleared = None
        article_since = None
        ready = False
        while time.monotonic() < deadline:
            if stop():
                raise InterruptedError("已停止")
            try:
                state = cdp.evaluate(_STATE_JS, timeout=10)
            except Exception:
                state = None
            if isinstance(state, dict):
                final = state.get("url") or final
                title = state.get("title") or title
                challenge = is_challenge(
                    title,
                    state.get("text"),
                    bool(state.get("meta") or state.get("pdf")),
                    bool(state.get("cf")),
                )
                if challenge:
                    elapsed = time.monotonic() - started
                    if elapsed >= INTERACTIVE_GRACE and _interactive(state):
                        return fail("网站验证需要人工点击操作")
                    cleared = None
                    article_since = None
                elif state.get("meta") or state.get("pdf"):
                    visible = len((state.get("text") or "").strip()) > 20
                    if state.get("ready") == "complete" and visible:
                        ready = True
                        break
                    if article_since is None:
                        article_since = time.monotonic()
                    elif time.monotonic() - article_since >= 4 and visible:
                        ready = True
                        break
                    cleared = None
                elif state.get("ready") == "complete" and len(
                    (state.get("text") or "").strip()
                ) > 20:
                    if cleared is None:
                        cleared = time.monotonic()
                    elif time.monotonic() - cleared >= 2.5:
                        ready = True
                        break
                    article_since = None
                else:
                    cleared = None
                    article_since = None
            time.sleep(1.5)
        if not ready:
            if isinstance(state, dict) and _interactive(state):
                return fail("网站验证需要人工点击操作")
            if isinstance(state, dict) and not is_challenge(
                state.get("title"),
                state.get("text"),
                bool(state.get("meta") or state.get("pdf")),
                bool(state.get("cf")),
            ):
                if _login_page(state):
                    return fail("页面需要登录或订阅")
                return fail("页面加载超时，未能自动进入文章页")
            return fail("网站验证未自动通过（等待超时）")

        host = (urlsplit(final or url).hostname or "").lower()
        log("  浏览器已进入文章页")
        if host.endswith("sciencedirect.com"):
            time.sleep(4)
            try:
                refreshed = cdp.evaluate(_STATE_JS, timeout=10)
            except Exception:
                refreshed = None
            if isinstance(refreshed, dict):
                final = refreshed.get("url") or final
                title = refreshed.get("title") or title
                state = refreshed
        html = cdp.evaluate(
            "document.documentElement ? document.documentElement.outerHTML : ''", timeout=30
        )
        if not isinstance(html, str):
            return fail("无法读取文章页内容")
        try:
            info = article_info(html.encode("utf-8", "replace"), final or url)
        except Exception:
            return fail("无法解析文章页内容")
        try:
            tree = cdp.call("Page.getFrameTree", timeout=15)
            frame_id = tree["frameTree"]["frame"]["id"]
        except Exception:
            return fail("无法读取文章页框架")
        web = _BrowserWeb(cdp, frame_id, final or url, stop)

        def success(data, source):
            if during is not None:
                try:
                    during(info, web, data, source)
                except InterruptedError:
                    raise
                except Exception as exc:
                    log("  浏览器附件收集异常 · " + type(exc).__name__)
            return {
                "ok": True,
                "reason": "",
                "screenshot": "",
                "report": "",
                "url": clean_url(final or url) or "",
                "title": title[:300],
                "pdf": data,
                "source": source,
                "info": info,
            }

        if is_cnki(final or url):
            cleaned = _cnki_title(title)
            if cleaned:
                title = cleaned
            if not info.get("title"):
                info["title"] = cleaned
            if _login_page(state):
                return fail("页面需要登录或订阅")
            log("  知网页面，尝试 PDF 下载")
            data, reason = _cnki_pdf(cdp, stop)
            if data:
                return success(data, "中国知网")
            return fail(reason)

        candidates = []
        for candidate in list(info.get("main", {})) + list(extra):
            if candidate and candidate not in candidates:
                candidates.append(candidate)
        doi = info.get("doi") or ""
        if not doi:
            match = re.search(r"(10\.\d{4,9}/[^?#]+)", urlsplit(final or url).path)
            if match:
                doi = unquote(match.group(1))
        if host.endswith("wiley.com") and doi:
            for base in (
                f"https://{host}",
                "https://advanced.onlinelibrary.wiley.com",
                "https://onlinelibrary.wiley.com",
            ):
                variant = f"{base}/doi/pdfdirect/{doi}"
                if variant not in candidates:
                    candidates.append(variant)
        if not candidates:
            if _login_page(state):
                return fail("页面需要登录或订阅")
            if info.get("preview"):
                return fail("页面只显示订阅预览，未提供可下载正文")
            return fail("文章页未找到可下载的正文 PDF")
        failed = ""
        for candidate in candidates[:6]:
            if stop():
                raise InterruptedError("已停止")
            try:
                safe = check_url(candidate)
            except Problem:
                failed = "正文地址未通过安全校验"
                continue
            log("  浏览器下载正文 · " + urlsplit(safe).hostname)
            if _science_direct_pdf_tab(safe):
                log("  浏览器处理 PDF 下载验证 · " + urlsplit(safe).hostname)
                data, _ = _pdf_via_tab(cdp, safe, stop)
                if data:
                    return success(data, safe)
                failed = "PDF 下载验证页未返回 PDF 文档"
                continue
            for attempt in range(3):
                _pause(stop)
                data, headers, status, error = _load_resource(
                    cdp, frame_id, safe, LIMIT
                )
                if error == "size":
                    failed = "正文超过 70 MiB 上限"
                    break
                if error:
                    try:
                        check_response(status, b"", headers)
                        failed = "浏览器无法下载该正文地址"
                    except Problem as exc:
                        failed = str(exc)
                    if attempt < 2:
                        continue
                    break
                if data.startswith(b"%PDF-"):
                    return success(data, safe)
                try:
                    check_response(status, data, headers)
                    failed = "服务器未返回 PDF 文档"
                    break
                except Problem as exc:
                    failed = str(exc)
                    if attempt < 2 and exc.code in ("challenge", "access", "rate", "busy"):
                        continue
                    break
        return fail(failed or "未找到可下载的正文 PDF")
    except InterruptedError:
        raise
    except Exception as exc:
        return fail("浏览器自动化异常（" + type(exc).__name__ + "）")
    finally:
        if cdp is not None:
            try:
                cdp.call("Page.close", timeout=5)
            except Exception:
                pass
            cdp.close()
        if process is not None:
            _stop_process(process)
        if profile and temporary_profile:
            shutil.rmtree(profile, ignore_errors=True)
