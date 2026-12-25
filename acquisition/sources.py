"""DOI, HTML and open repository discovery. All web content is untrusted."""

import hashlib
import ipaddress
import re
import socket
import time
import unicodedata
from html import unescape
from urllib.parse import (
    parse_qsl,
    quote,
    unquote,
    urlencode,
    urljoin,
    urlsplit,
    urlunsplit,
)

import requests
from bs4 import BeautifulSoup

from acquisition.pacing import COOLDOWNS, Gate
from version import VERSION

DOI = re.compile(r'10\.\d{4,9}/[^\s"<>?#]+', re.I)
LIMIT = 70 * 1024 * 1024
OA = "https://api.openalex.org/works/https://doi.org/"
CR = "https://api.crossref.org/works"
UA = f"PaperBridge/{VERSION} (interactive academic document retrieval)"
PUBLIC_PARAMS = {"id", "doi", "articleid", "type", "file", "download", "pii", "render"}
BLOCKED = set(COOLDOWNS)


class Problem(Exception):
    def __init__(self, code, msg):
        self.code = code
        super().__init__(msg)


def norm(text):
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", text).casefold())


def host(url):
    return (urlsplit(url).hostname or "").lower()


def site_key(url):
    value = host(url).rstrip(".")
    for domain in (
        "wiley.com",
        "nature.com",
        "springer.com",
        "sciencedirect.com",
        "acs.org",
        "rsc.org",
        "science.org",
        "tandfonline.com",
        "iop.org",
        "aip.org",
        "plos.org",
        "cnki.net",
    ):
        if value == domain or value.endswith("." + domain):
            return domain
    return value


def clean_url(url):
    u = urlsplit(url)
    if u.scheme not in ("http", "https") or not u.hostname or u.username is not None:
        return ""
    public = [(k, v) for k, v in parse_qsl(u.query) if k.lower() in PUBLIC_PARAMS]
    return urlunsplit(("https", u.netloc, u.path, urlencode(public, safe="/:"), ""))


def doi_url(doi):
    return "https://doi.org/" + quote(doi, safe="/:()")


def cnki_doi_url(doi):
    """Stable CNKI article link used by the browser and the verification UI."""
    return "https://link.cnki.net/doi/" + quote(doi, safe="/:()")


def is_cnki(url):
    return site_key(url) == "cnki.net"


def cnki_resolution_target(data, at, doi=""):
    """Follow chndoi.org's multi-address choice to the domestic CNKI link.

    CNKI DOIs can resolve to a small selection page with both a mainland and an
    overseas address.  The generic browser fallback understands article pages,
    not this chooser, so the collector resolves it while it already has the HTML.
    """
    parts = urlsplit(at)
    if not (parts.hostname or "").lower().endswith("chndoi.org"):
        return ""
    if parts.path.casefold().rstrip("/") != "/resolution/handler":
        return ""
    wanted = (doi or dict(parse_qsl(parts.query)).get("doi", "")).strip()
    try:
        text = (
            data.decode("utf-8", "replace")
            if isinstance(data, (bytes, bytearray))
            else str(data)
        )
    except (TypeError, ValueError):
        return ""
    links = []
    for raw in re.findall(r'https://link(?:\.oversea)?\.cnki\.net/doi/[^\s"\'<>]+', text):
        value = unescape(raw)
        target = urlsplit(value)
        if target.hostname not in ("link.cnki.net", "link.oversea.cnki.net"):
            continue
        if not target.path.startswith("/doi/") or target.query or target.fragment:
            continue
        if wanted and unquote(target.path[5:]).casefold() != wanted.casefold():
            continue
        if value not in links:
            links.append(value)
    if not links:
        return ""
    return next(
        (value for value in links if urlsplit(value).hostname == "link.cnki.net"),
        links[0],
    )


def parse_input(item):
    item = item.strip()
    if not item or len(item) > 2048 or any(ord(c) < 32 for c in item):
        raise Problem("input", "输入为空、过长或含控制字符")
    item = re.sub(r"^(?:doi:\s*|(?:https?://)?(?:dx\.)?doi\.org/)", "", item, flags=re.I)
    if item.startswith("10."):
        val = unquote(item.split("#")[0].split("?")[0])
        if not DOI.fullmatch(val):
            raise Problem("input", "DOI 格式错误")
        return val.lower(), doi_url(val), ""
    if item.lower().startswith(("https://", "http://")):
        if not clean_url(item):
            raise Problem("input", "网址格式错误")
        u = urlsplit(item)
        path = unquote(u.path)
        # Only take a DOI from familiar article routes, not arbitrary download IDs.
        m = re.search(
            r"/(?:article|doi(?:/(?:abs|full|pdf|epdf))?|content/pdf|articlehtml)/(10\.\d{4,9}/.+)$",
            path,
            re.I,
        )
        doi = re.sub(r"(?:\.pdf|/pdf|/full|/meta)$", "", m[1], flags=re.I).lower() if m else ""
        if not doi and host(item).endswith(".nature.com") and "/articles/" in path:
            doi = (
                "10.1038/" + path.split("/articles/")[1].split("/")[0].removesuffix(".pdf").lower()
            )
        if not doi and "plos.org" in host(item):
            doi = dict(parse_qsl(u.query)).get("id", "").lower()
        return doi if DOI.fullmatch(doi) else "", item, ""
    if "://" in item or len(norm(item)) < 5:
        raise Problem("input", "请填写 DOI、完整 HTTPS 链接或论文全名")
    return "", "", item


def check_url(url):
    p = urlsplit(url)
    if (
        p.scheme not in ("https", "http")
        or not p.hostname
        or p.username is not None
        or p.port not in (None, 80, 443)
        or "\\" in url
        or "%" in p.netloc
        or len(url) > 8192
    ):
        raise Problem("invalid", "只接受普通公网 HTTPS 链接")
    try:
        ips = socket.getaddrinfo(p.hostname, 443, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise Problem("network", "域名解析失败") from exc
    if not ips or any(not ipaddress.ip_address(row[4][0]).is_global for row in ips):
        raise Problem("invalid", "拒绝访问非公网地址")
    return urlunsplit(("https", p.hostname, p.path, p.query, ""))


def check_response(status, data, headers):
    start = data[:16384].lower()
    if any(k.lower() == "cf-mitigated" and v.lower() == "challenge" for k, v in headers.items()):
        raise Problem("challenge", "Cloudflare 验证页，可能自动通过，请在浏览器等待")
    if status == 429:
        raise Problem("rate", "请求受限，稍后再试")
    if not start.startswith(b"%pdf-") and any(
        x in start
        for x in (
            b"<title>just a moment",
            b"window._cf_chl_opt",
            b"cf-challenge-running",
            b"<title>attention required! | cloudflare",
            b"verify you are human",
            "请验证您是真人".encode(),
            b"verify you're human",
            b"verify that you're not a robot",
            b"recaptcha challenge",
            b"<title>checking your browser",
        )
    ):
        raise Problem("challenge", "网站需要浏览器验证，请先等待页面自行加载")
    if status in (401, 403, 451):
        raise Problem("access", f"网站拒绝当前请求 (HTTP {status})")
    if status == 503:
        raise Problem("busy", "服务暂不可用 (HTTP 503)")
    if status != 200:
        raise Problem("http", f"HTTP {status}")


class Web:
    def __init__(self, stop=lambda: False, root=None):
        self.stop = stop
        self.session = requests.Session()
        # Respect configured networks and CA bundles but don't import .netrc secrets.
        self.session.auth = lambda request: request
        self.session.headers.update({"User-Agent": UA})
        self.blocked = {}
        self.gate = Gate(root)
        self.headers = {}

    def close(self):
        self.session.close()

    def get(self, url, limit=LIMIT):
        chain = {}
        self.headers = {}
        try:
            for _ in range(10):
                if self.stop():
                    raise InterruptedError("已停止")
                url = check_url(url)
                site = site_key(url)
                # Some institution redirects return once to the same article after SSO.
                chain[url] = chain.get(url, 0) + 1
                if chain[url] > 2:
                    raise Problem("network", "重复重定向，停止请求")
                if site in self.blocked:
                    code, reason = self.blocked[site]
                    exc = Problem(code, reason)
                    exc.site_url = url
                    raise exc
                hold = self.gate.enter(site, self.stop)
                if hold:
                    end, code = hold
                    reason = "暂停此站自动请求至 " + time.strftime(
                        "%Y-%m-%d %H:%M:%S", time.localtime(end)
                    )
                    self.blocked[site] = (code, reason)
                    exc = Problem(code, reason)
                    exc.site_url = url
                    raise exc
                start = time.monotonic()
                with self.session.get(
                    url, stream=True, allow_redirects=False, timeout=(8, 28)
                ) as r:
                    if r.is_redirect:
                        url = urljoin(url, r.headers["location"])
                        continue
                    buf = bytearray()
                    for chunk in r.iter_content(65536):
                        if self.stop():
                            raise InterruptedError("已停止")
                        buf.extend(chunk)
                        if len(buf) > limit:
                            raise Problem("size", "超过文件大小上限")
                        if time.monotonic() - start > 65:
                            raise Problem("network", "下载超时")
                        if r.status_code != 200:
                            break
                    try:
                        check_response(r.status_code, buf, r.headers)
                    except Problem as exc:
                        if exc.code in BLOCKED:
                            exc.site_url = url
                            end = self.gate.defer(site, exc.code, r.headers.get("Retry-After"))
                            exc.args = (
                                str(exc)
                                + "，暂停至 "
                                + time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(end)),
                            )
                            self.blocked[site] = (exc.code, str(exc))
                        raise
                    self.headers = r.headers.copy()
                    return bytes(buf), url
            raise Problem("network", "重定向次数过多")
        except requests.RequestException as exc:
            raise Problem("network", "连接失败或超时 (" + type(exc).__name__ + ")") from exc

    def json(self, url):
        import json

        data, _ = self.get(url, 5 * 1024 * 1024)
        try:
            return json.loads(data)
        except ValueError as e:
            raise Problem("api", "服务未返回有效 JSON") from e


def crossref_title(web, title):
    results = web.json(
        CR + "?" + urlencode({"query.title": title, "rows": 5, "select": "DOI,title"})
    )
    items = results["message"]["items"]
    title_of = lambda x: BeautifulSoup((x.get("title") or [""])[0], "html.parser").get_text()
    exact = {i["DOI"].lower() for i in items if norm(title_of(i)) == norm(title)}
    if len(exact) != 1:
        options = "  ".join(i["DOI"] + " " + title_of(i)[:60] for i in items[:3])
        raise Problem("ambiguous", "未找到唯一的同名论文，请改用 DOI。候选 " + options)
    return exact.pop()


DATA_LABEL = re.compile(
    r"\b(?:source|raw|underlying|original|research|experimental|supporting)[\s_-]*data\b|\bdataset|\bdata\s+s\d|源数据|原始数据",
    re.I,
)
DATA_PATH = re.compile(
    r"\.(?:xlsx?|csv|tsv|zip|ods|dat|json|txt|hdf5?|h5|mat|cif|npy|npz|opju?|gz|tar|7z|xml|sav|dta|docx?|pptx?)(?:$|[?#])",
    re.I,
)
REPOSITORY = re.compile(
    r"(?:zenodo\.org|figshare\.com|datadryad\.org|osf\.io|data\.mendeley\.com|dataverse\.|github\.com|10\.(?:5281|6084|5061|17632|7910)/)",
    re.I,
)


def data_section(soup, url):
    text = []
    refs = {}
    for heading in soup.select("h2,h3,h4,h5,strong"):
        if not re.match(
            r"^(?:availability of data|data (?:and code |and materials )?availability|data access|数据可用性)",
            heading.get_text(" ", strip=True),
            re.I,
        ):
            continue
        section = heading.find_parent(["section", "p"]) or heading.parent
        if section.name in ("body", "html") or len(section.get_text()) > 6000:
            section = heading.find_next_sibling()
        if section is None:
            continue
        s = " ".join(section.get_text(" ", strip=True).split())[:3000]
        if s and s not in text:
            text.append(s)
        for a in section.select("a[href]"):
            if a["href"].startswith("#"):
                continue
            link = urljoin(url, a["href"])
            if link.startswith(("https://", "http://")) and clean_url(link) != clean_url(url):
                refs[link] = a.get_text(" ", strip=True)[:100] or "数据声明链接"
    return "\n".join(text)[:5000], refs


LEAD_LENGTH = 96


def _print_identity(soup, meta, url, doi, title, first, last, pages):
    """Bind a print edition to an exact publisher record without storing its abstract."""
    if not (
        host(url) in ("nature.com", "www.nature.com")
        and urlsplit(url).scheme == "https"
        and doi.startswith("10.1038/")
        and urlsplit(url).path.rstrip("/").casefold() == "/articles/" + doi.split("/", 1)[1]
        and meta("citation_journal_title") == "Nature"
        and 2 <= pages <= 3000
        and int(first) > 0
        and len(norm(title)) >= 10
    ):
        return None
    volume = meta("citation_volume")
    lead = norm(meta("dc.description", "citation_abstract")[:1024])[:LEAD_LENGTH]
    if not re.fullmatch(r"[1-9]\d{0,4}", volume) or len(lead) != LEAD_LENGTH:
        return None
    authors = soup.find_all("meta", attrs={"name": re.compile("^citation_author$", re.I)}, limit=5)
    if not 1 <= len(authors) <= 4:
        return None
    names = []
    for author in authors:
        fields = author.get("content", "").strip().split(",")
        if len(fields) > 2 or len(norm("".join(fields))) < 5 or len("".join(fields)) > 120:
            return None
        names.append(norm(" ".join(reversed(fields))))
    return dict(
        doi=doi,
        title=norm(title),
        byline="".join(names),
        lead_sha256=hashlib.sha256(lead.encode()).hexdigest(),
        volume=volume,
        first=int(first),
        last=int(last),
    )


def article_info(data, url):
    # Only inspect metadata and supported document links. Never run scripts.
    soup = BeautifulSoup(data, "html.parser")
    host = (urlsplit(url).hostname or "").lower()

    def meta(*keys):
        for key in keys:
            t = soup.find(
                "meta", attrs={"name": re.compile("^" + re.escape(key) + "$", re.I)}
            ) or soup.find("meta", property=key)
            if t and t.get("content"):
                return t["content"].strip()
        return ""

    title = meta("citation_title", "dc.title", "og:title")
    title = re.sub("[\u200b\u200e\u200f\ufeff]", "", title)
    doi = meta("citation_doi", "dc.identifier", "prism.doi")
    match = DOI.search(doi)
    doi = match[0].lower() if match else ""
    first, last = meta("citation_firstpage"), meta("citation_lastpage")
    # A positive surname match is a hint only. Ignore ambiguous name order.
    surname, comma, _ = meta("citation_author").partition(",")
    author = (
        surname.strip() if comma and re.fullmatch(r"[A-Za-zÀ-ž' -]{3,48}", surname.strip()) else ""
    )
    pages = (
        int(last) - int(first) + 1
        if first.isdigit() and last.isdigit() and len(last) <= 6 and len(first) <= 6
        else 0
    )
    main, supp, other = {}, {}, {}
    availability, refs = data_section(soup, url)
    availability = re.sub("[\u200b\u200e\u200f\ufeff]", "", availability)

    def add(dest, href, kind):
        kind = re.sub("[\u200b\u200e\u200f\ufeff]", "", kind)
        try:
            absolute = urljoin(url, href).split("#")[0]
        except ValueError:
            return
        if href and not href.startswith("#") and absolute.startswith(("http://", "https://")):
            dest.setdefault(absolute, kind)

    add(main, meta("citation_pdf_url", "bepress_citation_pdf_url"), "citation_pdf_url")
    for a in soup.select(
        'link[type="application/pdf"][href],iframe[src],object[data],embed[src],a[href]'
    ):
        href = (a.get("href") or a.get("src") or a.get("data") or "").strip()
        if not href or href.startswith(("#", "javascript:", "mailto:")):
            continue
        if a.find_parent(["footer", "nav"]) or "/gp/authors/" in href or "/about/" in href:
            continue
        label = " ".join(
            [a.get_text(" ", strip=True), a.get("title", ""), a.get("aria-label", "")]
        ).strip()
        match_label = a.get_text(" ", strip=True) or label
        short = unquote(href).lower()
        pdf = bool(
            re.search(
                r"\.pdf(?:$|[?#])|/(?:e?pdf|pdfdirect|pdfft)(?:[/?#]|$)|type=printable|/articlepdf/|article-pdf/",
                short,
            )
            or a.get("type") == "application/pdf"
        )
        if (
            short.startswith(("https://scholar.google.", "http://scholar.google."))
            or "/s/supporting-information" in short
        ):
            continue
        if re.search(
            r"facebook\.com/|linkedin\.com/|twitter\.com/|/plos-thesaurus/|/share\?|/sharing/",
            short,
        ):
            continue
        if a.find_parent(
            ["li", "div", "section"],
            class_=re.compile(
                "reference-item|ref-list|c-article-references|references__item|"
                "ReferenceLinks|references|bibliography|recommended",
                re.I,
            ),
        ):
            continue
        direct = short.split("#")[0]
        if not direct or clean_url(urljoin(url, href)) == clean_url(url):
            continue
        if re.search(r"/(?:rss|atom|feed)(?:/|$)|\.(?:rss|atom)(?:$|[?#])", direct):
            continue
        if REPOSITORY.search(direct) and not DATA_PATH.search(direct):
            add(refs, href, label[:100] or "数据仓库")
            continue
        if (
            DATA_LABEL.search(direct + " " + label)
            or DATA_PATH.search(direct)
            or re.search(
                r"moesm|/suppl|/doi/suppl|/attachment|/bin/|supplement|mmc\d|/supinfo|supporting information|additional file|补充材料|附件|[._-]s\d+\.pdf",
                short.split("#")[0] + " " + label.lower(),
            )
        ):
            if pdf:
                add(supp, href, label[:120] or "SI")
            else:
                add(other, href, " ".join(label.split())[:100] or "补充材料链接")
        elif a.name in ("iframe", "object", "embed", "link") and pdf:
            nested = dict(parse_qsl(urlsplit(href).query)).get("file", "")
            add(main, nested if ".pdf" in nested.lower() else href, a.name)
        elif (
            a.name == "a"
            and (pdf or a.has_attr("data-article-pdf"))
            and re.fullmatch(
                r"(?:download |view |full text |open |get |read |下载|查看)?pdf(?:\s*\(.*?\)|\s*full text|全文)?|下载全文",
                match_label.strip(),
                re.I,
            )
        ):
            add(main, href, "download")
    for link in supp:
        main.pop(link, None)
    if host.endswith("sciencedirect.com"):
        page_pii = re.search(r"/science/article/pii/([A-Za-z0-9]+)", urlsplit(url).path)
        if page_pii:
            for link in list(main):
                parts = urlsplit(link)
                if (
                    "/science/article/pii/" in parts.path.lower()
                    and page_pii.group(1).lower() not in parts.path.lower()
                ):
                    main.pop(link, None)
    txt = soup.get_text(" ", strip=True).lower()
    preview = any(
        s in txt
        for s in (
            "preview of subscription content",
            "buy article pdf",
            "access options to continue",
            "purchase this article",
            "log in to access",
        )
    )
    if host == "www.mdpi.com" or host.endswith(".mdpi.com"):
        if soup.find(
            "a", href=re.compile(r"Supplementary_Materials", re.I)
        ) or soup.find(id=re.compile(r"Supplementary_Materials", re.I)):
            path = urlsplit(url).path.rstrip("/")
            if path and not path.endswith("/s1"):
                supp.setdefault("https://www.mdpi.com" + path + "/s1", "Supplementary Materials")
    return dict(
        title=title,
        doi=doi,
        identity=_print_identity(soup, meta, url, doi, title, first, last, pages),
        author=author,
        pages=pages if pages > 1 else 0,
        main=main,
        si=supp,
        other=other,
        availability=availability,
        refs=refs,
        preview=preview,
    )


def publisher_pdf(doi):
    """Known publisher document endpoints. No credentials or session replay."""
    if not doi:
        return ""
    d = quote(doi, safe="/:()")
    prefix, suffix = d.split("/", 1)
    if prefix == "10.1039" and len(suffix) >= 9:
        return "https://pubs.rsc.org/en/content/articlepdf/doi/" + d
    templates = {
        "10.1007": "https://link.springer.com/content/pdf/{}.pdf",
        "10.1038": "https://www.nature.com/articles/" + suffix + ".pdf",
        "10.1021": "https://pubs.acs.org/doi/pdf/{}",
        "10.1080": "https://www.tandfonline.com/doi/pdf/{}",
        "10.1088": "https://iopscience.iop.org/article/{}/pdf",
        "10.1126": "https://www.science.org/doi/pdf/{}",
        "10.1145": "https://dl.acm.org/doi/pdf/{}",
        "10.1371": "https://journals.plos.org/"
        + ("plosone" if suffix.startswith("journal.pone.") else "")
        + "/article/file?id={}&type=printable"
        if suffix.startswith("journal.pone.")
        else "",
        "10.1002": "https://onlinelibrary.wiley.com/doi/pdf/{}",
        "10.1111": "https://onlinelibrary.wiley.com/doi/pdf/{}",
        "10.1155": "https://onlinelibrary.wiley.com/doi/pdf/{}",
    }
    return templates.get(prefix, "").format(d)


def open_locations(web, doi):
    result = web.json(OA + quote(doi, safe="/:()"))
    if (result.get("doi") or "").lower().split("doi.org/")[-1] != doi.lower():
        raise Problem("api", "开放索引的 DOI 不一致")
    links = {}
    pmcid = ""
    for loc in result.get("locations") or []:
        if not loc.get("is_oa"):
            continue
        pm = re.match(
            r"https?://(?:pmc|www)\.ncbi\.nlm\.nih\.gov/(?:pmc/)?articles/(?:PMC)?(\d+)",
            loc.get("landing_page_url") or "",
            re.I,
        )
        if pm:
            pmcid = "PMC" + pm[1]
        elif loc.get("pdf_url"):
            links[loc["pdf_url"]] = "OpenAlex · " + (loc.get("version") or "版本未注明")
    return result.get("title") or "", links, pmcid


def pmc_files(web, pmcid, doi):
    """Use the PMC article datasets service, not the interactive PMC reader."""
    import xml.etree.ElementTree as ET

    base = "https://pmc-oa-opendata.s3.amazonaws.com/"
    if not re.fullmatch(r"PMC\d+", pmcid):
        raise Problem("api", "PMC 编号错误")
    listing, _ = web.get(base + "?list-type=2&prefix=" + pmcid + ".&max-keys=200", 1024 * 1024)
    try:
        objects = [k.text or "" for k in ET.fromstring(listing).findall(".//{*}Key")]
    except ET.ParseError as exc:
        raise Problem("api", "无法读取 PMC 清单") from exc
    keys = [k for k in objects if re.fullmatch(r"(" + pmcid + r"\.\d+)/\1\.json", k)]
    for key in sorted(keys, key=lambda k: int(k.split("/")[0].split(".")[1]), reverse=True)[:2]:
        rec = web.json(base + key)
        if (
            (rec.get("doi") or "").lower() != doi.lower()
            or not rec.get("is_pmc_openaccess")
            or rec.get("is_retracted")
        ):
            continue

        def public(s):
            k = unquote(urlsplit(s).path.lstrip("/"))
            return base + quote(k) if k in objects else ""

        main = public(rec.get("pdf_url") or "")
        if not main:
            continue
        files = [public(x) for x in rec.get("media_urls") or []]
        return dict(
            pdf=main,
            si=[x for x in files if x.lower().endswith(".pdf")],
            other=[
                x
                for x in files
                if x and (DATA_PATH.search(x) or re.search(r"\.(?:mov|mp4|avi|webm|rar)$", x, re.I))
            ],
            truncated=bool(ET.fromstring(listing).findtext("{*}IsTruncated", "false") == "true"),
            license=rec.get("license_code"),
            metadata=base + key,
            manuscript=rec.get("is_manuscript"),
        )
    raise Problem("api", "PMC 公开数据集中未找到匹配的 PDF")
