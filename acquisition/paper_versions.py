"""Conservative edition and pagination hints. Never substitute for identity checks."""

import re
from urllib.parse import urlsplit

# Exact host names only. Do not reveal institution-specific proxy subdomains.
PUBLISHERS = frozenset(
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

LABELS = {
    "published": "正式版",
    "accepted": "作者接受稿",
    "submitted": "投稿版本",
    "preprint": "预印本",
    "unknown": "版本待核对",
}
_RANK = {"published": 3, "accepted": 2, "unknown": 1, "submitted": 1, "preprint": 1}
_ACCEPTED = re.compile(
    r"\b(?:author['’]s\s+)?accepted (?:author )?manuscript\b|"
    r"\b(?:author accepted version|author['’]s accepted version|accepted for publication in)\b|"
    r"\bBNL-\d+-\d{4}-JAAM\b",
    re.I,
)
_PREPRINT = re.compile(
    r"(?im)(?:^|\n)\s*(?:arxiv:\d{4}\.\d{4,5}|(?:bio|med)rxiv preprint|"
    r"(?:this (?:is a )?)?preprint\b|preprint submitted to\b)"
)
_EXTENDED = re.compile(
    r"^(?:articles?\s+)?extended data (fig(?:ure)?\.?|table)\s*(\d{1,3})\s*[|:]", re.I
)
_CAPTION = re.compile(r"(?im)^\s*(fig(?:ure)?\.?|table)\s*(\d{1,3})\s*[|:]")


def publisher(url):
    try:
        parsed = urlsplit(url)
        return parsed.scheme == "https" and parsed.hostname in PUBLISHERS
    except (ValueError, TypeError):
        return False


def _folio(text):
    """Only read a number at the margin of a recognizable journal imprint."""
    lines = text.strip().splitlines()
    for line in lines[:2] + lines[-2:]:
        line = line.strip()
        if len(line) > 230:
            continue
        if re.search(r"\bnature\b.*\|\s*vol\s*\d+", line, re.I):
            match = re.search(r"www\.nature\.com/[\w-]+\s+(\d{1,6})$", line, re.I)
            if match:
                return int(match[1])
        elif "royal society of chemistry" not in line.casefold():
            continue
        match = re.search(r"^(\d{1,6})\s*\||\|\s*(\d{1,6})$", line)
        if match:
            return int(match[1] or match[2])
    return None


def _imprint(sample, count, doi, facts):
    """Check recurring mastheads and covers, never treating a citation as an imprint."""
    front = sample[0]
    second = sample.get(1, "")
    if not doi or not second:
        return
    headers = []
    for i, text in sample.items():
        if not i:
            continue
        header = re.search(r"\bdoi:\s*(10\.\d{4,9}/[-._a-z0-9/()]+)", text.strip()[:160], re.I)
        if header:
            headers.append(header[1].casefold().rstrip(".)"))
    if (
        facts["doi"]
        and len(headers) >= 2
        and len(set(headers)) == 1
        and headers[0] != doi.casefold().rstrip(")")
    ):
        facts["doi_conflict"] = True
    if (
        doi.startswith(("10.1088/", "10.1149/"))
        and len(front) < 1800
        and "To cite this article:" in front
        and "View the article online" in front
    ):
        ref = re.search(r"To cite this article:[^\r\n]*\s(\d{5,7}|[A-Z]\d{2,6})\b", front)
        if doi in second[:300].casefold() or (
            ref and re.search(r"\b" + ref[1] + r"\b", second[:150] + "\n" + second[-160:])
        ):
            facts["cover"] = True
    if facts["doi"] and doi.startswith("10.1051/") and doi in second[-220:].casefold():
        if all("Web of Conferences" in t[-600:] for t in (front, second)):
            facts["imprint"] = True
    if facts["doi"] and doi.startswith("10.3389/"):
        if all(
            re.search(r"(?im)^Frontiers in [^\n]{1,100}\bfrontiersin\.org\b", t)
            for t in (front, second)
        ):
            facts["imprint"] = True
    if facts["doi"] and doi.startswith("10.3390/") and "www.mdpi.com/journal/" in front:
        if re.search(r"\b2 of \d+\b", second[:200]):
            facts["imprint"] = True
        page_range = re.search(r"(\d{1,6})[–-](\d{1,6})\. https://doi\.org/", front[-240:])
        if (
            page_range
            and int(page_range[2]) - int(page_range[1]) + 1 == count
            and len(sample) == count
        ):
            first = int(page_range[1])
            if all(
                sample[i].strip().split("\n")[0].rstrip().endswith(f" {first + i}")
                for i in range(1, count)
            ):
                facts.update(imprint=True, journal_pages=count, first=first, last=first + count - 1)
    if (
        doi.startswith("10.1126/sciadv.")
        and "Sci. Adv." in front[:140]
        and doi in sample[count - 1].casefold()
    ):
        if (
            len(sample) == count
            and count >= 3
            and all(f"{i + 1} of {count - 1}" in sample[i][:220] for i in range(count - 1))
        ):
            facts.update(
                imprint=True, journal_pages=count - 1, first=1, last=count - 1, extra_pages=1
            )


def signals(sample, count, doi_match=False, doi=""):
    """Consume the existing safety scan, retaining no document text."""
    front = sample[0][:4000]
    facts = {"doi": doi_match}
    _imprint(sample, count, doi, facts)
    if _ACCEPTED.search(" ".join(front.split())):
        facts["marker"] = "accepted"
    elif _PREPRINT.search(front):
        facts["marker"] = "preprint"
    if len(sample) != count:
        return facts
    captions = set()
    ext = {}
    folios = []
    for i in range(count):
        text = sample[i]
        folios.append(_folio(text))
        for m in _CAPTION.finditer(text):
            captions.add((m[1][0].lower(), int(m[2])))
        m = _EXTENDED.match(" ".join(text[:180].split()))
        if m:
            ext[i] = (m[1][0].lower(), int(m[2]))
    if captions:
        facts["figures"] = sum(k == "f" for k, _ in captions)
        facts["tables"] = len(captions) - facts["figures"]
    # A reference such as "Extended Data Fig. 2a compares ..." is not a caption.
    if ext:
        facts["extended_pages"] = len(ext)
        facts["extended_figures"] = len({n for k, n in ext.values() if k == "f"})
        facts["extended_tables"] = len({n for k, n in ext.values() if k == "t"})
    if not folios[0]:
        return facts
    end = next((i for i, f in enumerate(folios) if not f), count)
    if any(folios[end:]) or any(f != folios[0] + i for i, f in enumerate(folios[:end])):
        facts["folio_gap"] = True
    elif end >= 2:
        facts.update(first=folios[0], last=folios[end - 1], journal_pages=end)
        if end < count:
            facts["extra_pages"] = count - end
            start = min(ext, default=count)
            if start >= end and re.match(r"^(?:articles?\s+)?methods\b", sample[end].strip(), re.I):
                facts["methods_start"] = end + 1
                if start < count and len(ext) == count - start:
                    facts["extended_start"] = start + 1
    return facts


def classify(facts, source="", method="", expected=0):
    """Document markers take priority over host and discovery service hints."""
    facts = dict(facts)
    doi = facts.pop("doi", False)
    marker = facts.pop("marker", None)
    try:
        domain = urlsplit(source).hostname
    except (ValueError, TypeError):
        domain = None
    if facts.get("doi_conflict"):
        code, proof = "unknown", "首页 DOI 与后续多页的页眉 DOI 不同，请核对"
    elif marker:
        code, proof = marker, "PDF 首页稿件标记"
    elif domain in {
        "arxiv.org",
        "www.arxiv.org",
        "export.arxiv.org",
        "www.biorxiv.org",
        "www.medrxiv.org",
    }:
        code, proof = "preprint", "预印本平台"
    elif method in (
        "PMC 开放数据集 · 作者手稿",
        "OpenAlex · acceptedVersion",
        "OpenAlex · authorAcceptedManuscript",
    ):
        code, proof = "accepted", "来源标注的作者稿"
    elif method == "OpenAlex · submittedVersion":
        code, proof = "submitted", "开放索引标注，是否已接受待核对"
    elif facts.get("cover") and domain == "iopscience.iop.org":
        code, proof = "published", "出版商来源及封面与正文题录"
    elif facts.get("imprint"):
        code, proof = "published", "文内 DOI 及期刊版式"
    elif facts.get("journal_pages") and (doi or publisher(source)):
        code, proof = "published", "连续期刊页码及 DOI 或出版商来源"
    elif publisher(source) and doi:
        code, proof = "published", "出版商来源及首页 DOI"
    elif method == "OpenAlex · publishedVersion" and doi:
        code, proof = "published", "开放索引标注及首页 DOI"
    else:
        code, proof = "unknown", "缺少明确版本依据"
    if expected and facts.get("journal_pages") and expected != facts["journal_pages"]:
        facts["range_mismatch"] = True
    return dict(facts, edition=code, basis=proof)


def rank(main):
    return _RANK.get(main.get("publication", {}).get("edition"), 1)


def published(main):
    return main.get("publication", {}).get("edition") == "published"


def label(main):
    return LABELS.get(main.get("publication", {}).get("edition"), LABELS["unknown"])


def describe(p):
    if not p:
        return []
    lines = [f"版本判断  {LABELS.get(p.get('edition'), LABELS['unknown'])} · {p['basis']}"]
    if "author_match" in p:
        lines.append(
            "第一作者姓氏  " + ("首页已匹配" if p["author_match"] else "首页未匹配，建议核对")
        )
    if p.get("cover"):
        lines.append("PDF 第 1 页为题录封面，已计入文件总页数")
    if p.get("journal_pages"):
        line = f"期刊页码  {p['first']}–{p['last']}（{p['journal_pages']} 页）"
        if p.get("extra_pages"):
            line += f" · 同一 PDF 另有 {p['extra_pages']} 页"
        lines.append(line)
    if p.get("methods_start"):
        start = p["methods_start"]
        if p.get("extended_start"):
            lines.append(f"PDF 第 {start}–{p['extended_start'] - 1} 页为方法等内容")
        else:
            lines.append(f"方法从 PDF 第 {start} 页开始")
    if p.get("extended_pages"):
        lines.append(
            f"内嵌扩展数据  {p['extended_pages']} 页 · 扩展图 {p['extended_figures']} 幅 · 扩展表 {p['extended_tables']} 张"
        )
    if "figures" in p:
        lines.append(f"识别到的图表标题  图 {p['figures']} 幅 · 表 {p['tables']} 张（仅供核对）")
    if p.get("folio_gap") or p.get("range_mismatch"):
        lines.append("请核对期刊页码，检测到跳号、识别不全或与网页页数不符。")
    return lines
