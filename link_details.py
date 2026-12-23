"""Optional, non-identifying diagnostics for a PaperBridge Link receipt.

The wire object contains only enumerated tokens, flags and bounded counts.
Do not copy text, URLs, file names or response headers into this schema.
"""

import re
from urllib.parse import urlsplit

# Exact host names only. Do not reveal institution-specific proxy subdomains.
_PUBLISHERS = frozenset(
    {
        "www.nature.com",
        "nature.com",
        "link.springer.com",
        "static-content.springer.com",
        "www.sciencedirect.com",
        "linkinghub.elsevier.com",
        "pubs.acs.org",
        "pubs.rsc.org",
        "www.science.org",
        "onlinelibrary.wiley.com",
        "iopscience.iop.org",
        "journals.plos.org",
        "www.tandfonline.com",
        "dl.acm.org",
        "pubs.aip.org",
        "academic.oup.com",
    }
)
_PMC = frozenset({"pmc.ncbi.nlm.nih.gov", "pmc-oa-opendata.s3.amazonaws.com"})
_DOMAINS = _PUBLISHERS | _PMC | {"other", "unknown"}
_SOURCES = {
    "publisher": "出版商网站",
    "web": "其他网站",
    "openalex": "通过 OpenAlex 找到的开放版本",
    "pmc": "PMC 开放数据集",
    "manual": "校内手动导入",
    "unknown": "未确认",
}
# Insertion order sets priority when a session has many candidate failures.
_ISSUES = {
    "mismatch": "文章页 DOI 不一致",
    "other_doi": "候选首页标注了其他 DOI",
    "identity": "首页未匹配 DOI 或完整题名",
    "short": "页数少于期刊页码范围",
    "single": "单页候选文件",
    "sparse": "中页或末页文字不足",
    "preview_pdf": "疑似附件或预览文件",
    "review": "需人工核对",
    "rate": "网站限流",
    "challenge": "网站要求验证",
    "access": "网站拒绝访问",
    "preview": "网页显示订阅预览",
    "busy": "网站暂不可用",
    "network": "连接异常或请求超时",
    "corrupt": "PDF 不完整、加密或无法解析",
    "notpdf": "未返回 PDF",
    "size": "文件或附件数量超限",
    "format": "附件格式校验失败",
    "attachment_error": "附件处理失败",
    "target": "未找到指定附件",
    "no_link": "未识别到正文下载入口",
    "missing": "未取得可核验正文",
    "browser": "需在浏览器检查访问状态",
    "api": "开放数据查询未取得可用结果",
    "http": "服务器响应异常",
    "invalid": "链接未通过地址检查",
    "error": "处理失败",
}
_REVIEW = {
    "首页标注了其他 DOI": "other_doi",
    "首页未匹配 DOI 或完整题名": "identity",
    "少于期刊页码范围": "short",
    "单页文件": "single",
    "中页或末页文字不足": "sparse",
    "疑似附件或预览": "preview_pdf",
}
_FIELDS = frozenset(
    {
        "v",
        "source",
        "domain",
        "oa_enabled",
        "oa_queried",
        "cache",
        "manual",
        "targeted",
        "pending",
        "links",
        "expected_pages",
        "issues",
    }
)
_MAX_ISSUES = 8
_MAX_COUNT = 100000


def _expect(valid):
    if not valid:
        raise ValueError("文献详情不符合传输格式")


def validate_details(details: dict) -> dict:
    """Check incoming data before rendering or persisting. Reject extra fields."""
    d = details
    _expect(type(d) is dict and len(d) == len(_FIELDS) and set(d) == _FIELDS)
    _expect(type(d["v"]) is int and d["v"] == 1)
    _expect(type(d["source"]) is str and d["source"] in _SOURCES)
    _expect(type(d["domain"]) is str and d["domain"] in _DOMAINS)
    _expect(all(type(d[k]) is bool for k in ("oa_enabled", "oa_queried", "manual", "targeted")))
    _expect(d["cache"] is None or type(d["cache"]) is bool)
    _expect(all(type(d[k]) is int and 0 <= d[k] <= _MAX_COUNT for k in ("pending", "links")))
    pages = d["expected_pages"]
    _expect(pages is None or (type(pages) is int and 1 <= pages <= _MAX_COUNT))
    issues = d["issues"]
    _expect(type(issues) is list and len(issues) <= _MAX_ISSUES)
    _expect(all(type(x) is str and x in _ISSUES for x in issues))
    _expect(len(set(issues)) == len(issues))
    if d["source"] == "publisher":
        _expect(d["domain"] in _PUBLISHERS)
    if d["source"] == "manual":
        _expect(d["domain"] == "unknown")
    if d["oa_queried"]:
        _expect(d["oa_enabled"] and not (d["cache"] or d["targeted"] or d["manual"]))
    if d["targeted"]:
        _expect(pages is None and d["source"] in ("publisher", "web", "unknown"))
        _expect(d["pending"] + d["links"] <= 1)
    return {**d, "issues": list(issues)}


def _url(value):
    if type(value) is str and len(value) <= 8192 and "\\" not in value and value.isascii():
        try:
            p = urlsplit(value)
            if (
                p.scheme in ("https", "http")
                and p.hostname
                and p.username is None
                and p.port in (None, 80, 443)
            ):
                return p
        except ValueError:
            pass
    return None


def _domain(value):
    p = _url(value)
    if not p:
        return "unknown"
    return p.hostname if p.hostname in _PUBLISHERS or p.hostname in _PMC else "other"


def _objects(items):
    if type(items) is list:
        yield from (i for i in items if type(i) is dict)


def _matches(url, focus):
    p = _url(url)
    if not p:
        return False
    name = p.path.rsplit("/", 1)[-1].upper()
    return re.findall(r"(?:^|_)(MOESM[0-9]+)(?=[_.]|$)", name) == [focus]


def _focus_event(code, src, focus, doi):
    """Only the requested file and a failed visit to its own article page are relevant."""
    if _matches(src, focus):
        return True
    if code == "target":
        return not src
    if code not in ("network", "challenge", "rate", "access", "busy"):
        return False
    p = _url(src)
    return bool(
        p
        and p.hostname in ("nature.com", "www.nature.com")
        and type(doi) is str
        and doi.startswith("10.1038/")
        and p.path.rstrip("/").lower() == "/articles/" + doi.split("/", 1)[1]
    )


def _focus(row, manifest, request):
    if request:
        target = request.partition("#")[2]
    else:
        target = row.get("target", "")
        for item in _objects(manifest.get("supplements")):
            p = _url(item.get("source"))
            if p and p.fragment:
                target = p.fragment
                break
    _expect(type(target) is str and (not target or re.fullmatch(r"MOESM[1-9][0-9]{0,3}", target)))
    _expect(target or manifest.get("state") != "attachment")
    return target


def _origin(row, manifest, focus):
    if focus:
        # A cache hit may contain the entire paper. Only use the selected binary.
        hashes = {
            i.get("sha256")
            for i in _objects(manifest.get("supplements"))
            if type(i.get("sha256")) is str
        }
        for item in _objects(row.get("supplements")):
            src = item.get("source")
            if type(item.get("sha256")) is str and item["sha256"] in hashes and _matches(src, focus):
                host = _domain(src)
                return ("publisher" if host in _PUBLISHERS else "web"), host
        return "unknown", "unknown"
    if "main" not in manifest:
        return "unknown", _domain(row.get("article"))
    main = row.get("main") or {}
    method = main.get("method")
    if manifest["main"].get("method") == "手动导入" or method == "手动导入":
        return "manual", "unknown"
    host = _domain(main.get("source"))
    if method in ("PMC 开放数据集", "PMC 开放数据集 · 作者手稿") or host in _PMC:
        return "pmc", host
    if type(method) is str and method.startswith("OpenAlex · "):
        return "openalex", host
    if host in _PUBLISHERS:
        return "publisher", host
    return ("web" if host == "other" else "unknown"), host


def _issues(events, tasks, manifest, focus):
    found = set()
    ready = "main" in manifest or (focus and manifest.get("state") == "attachment")
    pending_urls = {
        t.get("url") for t in tasks if t.get("status") == "待补取" and type(t.get("url")) is str
    }
    for t in tasks:
        if t.get("status") == "待补取" and t.get("reason") == "本次附件数量或容量达到上限":
            found.add("size")
    for e in events:
        code, src = e.get("code"), e.get("url")
        if ready and (type(src) is not str or src not in pending_urls):
            continue
        if type(code) is not str or (focus and not _focus_event(code, src, focus, manifest.get("doi"))):
            continue
        if code == "review":
            message = e.get("message")
            matches = {
                token for part, token in _REVIEW.items() if type(message) is str and part in message
            }
            found.update(matches or {"review"})
        elif code in _ISSUES:
            found.add(code)
    if not found and not ready:
        if focus:
            found.add("target")
        elif (
            manifest.get("state") == "missing"
            and any(
                e.get("code") == "html" and str(e.get("message", "")).startswith("发现 0 个正文入口")
                for e in events
            )
            and not any(e.get("code") == "candidate" for e in events)
        ):
            found.add("no_link")
        else:
            code = manifest.get("state")
            found.add(
                {
                    "manual": "browser",
                    "review": "review",
                    "missing": "missing",
                    "network": "network",
                }.get(code, "error")
            )
    return [key for key in _ISSUES if key in found][:_MAX_ISSUES]


def make_details(
    row: dict, manifest: dict, *, oa: bool, cache: bool | None, manual: bool = False, request: str = ""
) -> dict:
    """Derive a receipt sidecar after manifest filtering. Never augment the original objects."""
    _expect(type(row) is dict and type(manifest) is dict and type(request) is str)
    focus = _focus(row, manifest, request)
    source, domain = _origin(row, manifest, focus)
    tasks = [
        t for t in _objects(row.get("attachment_tasks")) if not focus or _matches(t.get("url"), focus)
    ]
    if focus:
        tasks = [] if manifest.get("state") == "attachment" else tasks[:1]
    events = list(_objects(row.get("events")))
    if cache or manual:
        # The PDF inspection still explains a pending archived result. Never
        # present an earlier network failure as a new request on a resend.
        events = (
            [e for e in events if e.get("code") == "review"]
            if manifest.get("state") == "review" and not focus
            else []
        )
    pages = row.get("expected_pages")
    queried = oa and not focus and any(e.get("code") in ("index", "pmc") for e in events)
    return validate_details(
        dict(
            v=1,
            source=source,
            domain=domain,
            oa_enabled=oa,
            oa_queried=queried,
            cache=cache,
            manual=manual,
            targeted=bool(focus),
            pending=min(_MAX_COUNT, sum(t.get("status") == "待补取" for t in tasks)),
            links=min(_MAX_COUNT, sum(t.get("status") == "仅链接" for t in tasks)),
            expected_pages=pages
            if not focus and type(pages) is int and 0 < pages <= _MAX_COUNT
            else None,
            issues=_issues(events, tasks, manifest, focus),
        )
    )


def has_pdf_candidate(details):
    """Only the specific PDF inspection codes indicate a parsed candidate."""
    return bool(
        details
        and not details.get("targeted")
        and set(details.get("issues", ())).intersection(_REVIEW.values())
    )


def _advice(d):
    issues = set(d["issues"])
    if issues & {"rate", "busy"}:
        return "等待站点冷却结束，避免反复提交。"
    if issues & {"review", "mismatch", *_REVIEW.values()}:
        return "在校内核对原文的 DOI、标题和页码，确认正确后导入并补发。"
    if issues & {"challenge", "access", "browser", "preview"}:
        return "在校内浏览器打开原文，检查访问权限，按需完成验证后导入并补发。"
    if "target" in issues:
        return "核对指定附件编号及论文页的下载链接。"
    if "network" in issues:
        return "检查校内联网状态，恢复后再提交。"
    if issues or d["pending"] or d["links"]:
        return "在校内查看原文和附件清单，按需补齐后补发。"
    return ""


def format_details(d: dict) -> list[str]:
    d = validate_details(d)
    source = _SOURCES[d["source"]]
    domain = d["domain"]
    label = "指定附件来源" if d["targeted"] else "正文来源"
    if domain != "unknown":
        host = "其他域名" if domain == "other" else domain
        if d["source"] == "unknown":
            label = "文章入口"
            source = host
        elif d["source"] != "web":
            source += "（" + host + "）"
    process = (
        "从存档补发"
        if d["manual"]
        else {True: "复用校内存档", False: "执行获取流程", None: "缓存状态未知"}[d["cache"]]
    )
    oa = (
        ("已启用" if d["oa_enabled"] else "未启用")
        + " · "
        + ("本次已查询" if d["oa_queried"] else "本次未查询")
    )
    lines = [f"{label}  {source} · {process}", "开放版本  " + oa]
    if d["expected_pages"]:
        lines.append(f"期刊页码范围  {d['expected_pages']} 页")
    if d["pending"] or d["links"]:
        lines.append(f"附件记录  待补取 {d['pending']} 份 · 仅链接 {d['links']} 项")
    if d["issues"]:
        lines.append("核对提示  " + "、".join(_ISSUES[k] for k in d["issues"]))
    advice = _advice(d)
    if advice:
        lines.append("建议  " + advice)
    return lines
