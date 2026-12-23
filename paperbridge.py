"""PaperBridge: sequential local PDF collection and verification."""

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

import pypdfium2 as pdfium

import attachments
from sources import (
    LIMIT,
    Problem,
    Web,
    article_info,
    clean_url,
    crossref_title,
    doi_url,
    host,
    norm,
    open_locations,
    parse_input,
    pmc_files,
    publisher_pdf,
    site_key,
)
from version import VERSION

HOME = Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve().parent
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


def inspect_pdf(data, doi="", title="", expected=0, si=False):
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

            sample = {i: extract(i) for i in sorted({0, min(1, n - 1), n // 2, n - 1})}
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
    if si:
        info["verified"] = "来源页附件链接及 PDF 结构"
        return info
    front = sample[0][:6500]
    # Preserve the boundary after a DOI even if the next line starts with text.
    pattern = r"\s*".join(re.escape(ch) for ch in doi.casefold())
    by_doi = bool(
        doi and re.search(pattern + r"(?![0-9a-z_-]|\.[0-9a-z])", front.casefold().replace("\xad", ""))
    )
    by_title = len(norm(title)) >= 10 and norm(title) in norm(front)
    reasons = []
    if n < 2:
        reasons.append("单页文件")
    if expected and n < expected:
        reasons.append(f"少于期刊页码范围 {expected} 页")
    if not (by_doi or by_title):
        reasons.append("首页未匹配 DOI 或完整题名")
    explicit = re.search(r"(?:\bdoi\s*:?\s*|doi\.org/)(10\.\d{4,9}/[-._a-z0-9/()]+)", front[:1500], re.I)
    if explicit and doi and not by_doi and explicit[1].lower().rstrip(".)") != doi.rstrip(")"):
        reasons.append("首页标注了其他 DOI")
    if len(sample[n // 2].strip()) < 45 or not sample[n - 1].strip():
        reasons.append("中页或末页文字不足")
    if re.search(
        r"^\s*\(?(?:supporting (?:information|material)|supplement(?:ary|al)? (?:information|material|data)|electronic supplementary|article preview|preview only)",
        front.strip()[:360],
        re.I | re.M,
    ):
        reasons.append("疑似附件或预览")
    if reasons:
        raise Problem("review", "，".join(reasons))
    info["verified"] = " + ".join(s for s, b in [("DOI", by_doi), ("题名", by_title)] if b)
    return info


def cached(folder, info):
    if not info:
        return False
    name = info.get("file", "")
    if not re.fullmatch(r"main\.pdf|(?:SI|DATA)-[0-9a-f]{12}\.[a-z0-9]{2,6}", name):
        return False
    p = folder / name
    return p.is_file() and p.stat().st_size == info["bytes"] and sha(p.read_bytes()) == info["sha256"]


def record(path):
    try:
        r = json.loads(path.read_text(encoding="utf-8"))
        return r if isinstance(r, dict) else {}
    except (OSError, ValueError):
        return {}


class Collector:
    def __init__(
        self, root=LIB, si=True, oa=True, log=print, stop=lambda: False, video=False, refresh=False
    ):
        self.root = Path(root).expanduser().resolve()
        self.si = si
        self.oa = oa
        self.log = log
        self.stop = stop
        self.video = video
        self.refresh = refresh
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
            except (Problem, OSError, ValueError) as exc:
                errors.append(file.name + " " + str(exc))
        r["updated"] = stamp()
        attachments.report(folder, r, save)
        if r.get("main"):
            r["reason"] = str(r["main"]["pages"]) + " 页 · 附件 " + str(len(r["supplements"])) + " 份"
        r["events"].append(
            dict(
                code="local",
                message="本地附件导入 · " + r["attachment_summary"] + " " + " / ".join(errors),
            )
        )
        write_json(path, r)
        return r, errors

    def one(self, item, manual=None):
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
        prev = record(path)
        if (
            focus
            and not self.refresh
            and any(
                focused(x.get("source", "")) and cached(folder, x) for x in prev.get("supplements", [])
            )
        ):
            self.log("复用指定附件 " + focus)
            return prev
        if (
            not focus
            and not self.refresh
            and cached(folder, prev.get("main"))
            and (
                manual
                or not self.si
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
        }
        if prev.get("expected_pages"):
            r["expected_pages"] = prev["expected_pages"]
        if prev.get("pmc"):
            r["pmc"] = prev["pmc"]
        codes = []

        def note(code, desc, src=""):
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
            write_json(path, r)
            return r

        def try_main(data, src, kind):
            try:
                info = inspect_pdf(data, r["doi"], r["title"], r.get("expected_pages", 0))
            except Problem as e:
                error(e, src)
                if e.code == "review":
                    name = "review-" + sha(data)[:12] + ".pdf"
                    save(folder / name, data)
                    r["candidates"].append(name)
                return False
            full = folder / "main.pdf"
            if full.exists() and sha(full.read_bytes()) != info["sha256"]:
                # Preserve any previously downloaded or externally placed file.
                backup = full.read_bytes()
                save(folder / ("previous-" + sha(backup)[:12] + ".pdf"), backup)
            save(full, data)
            r["main"] = dict(info, file="main.pdf", source=clean_url(src) if src else "", method=kind)
            note("verified", f"正文 {info['pages']} 页，已匹配 " + info["verified"], src)
            return True

        if manual:
            if not r["doi"] and not r["title"]:
                raise Problem("input", "导入时请提供 DOI，或先查询文章链接")
            if manual.stat().st_size > LIMIT:
                raise Problem("size", "文件超过 70 MiB")
            r["expected_pages"] = prev.get("expected_pages", 0)
            r["article"] = prev.get("article") or r["article"]
            r["supplements"] = [s for s in prev.get("supplements", []) if cached(folder, s)]
            r["links"] = prev.get("links", [])
            r["attachment_tasks"] = prev.get("attachment_tasks", [])
            attached = manual.read_bytes()
            if any(sha(attached) == s.get("sha256") for s in r["supplements"]):
                note("review", "导入文件与已收录附件相同")
            else:
                try_main(attached, "", "手动导入")
            return finalize()

        if cached(folder, prev.get("main")):
            r["main"] = prev["main"]
        main, si = {}, {}
        for x in prev.get("attachment_tasks", []):
            if x.get("url") and x["url"] != prev.get("article") and "/gp/authors/" not in x["url"]:
                si[x["url"]] = x["label"]
        seen = set()
        got_html = False
        try:
            note("landing", "读取文章页", url)
            data, at = self.web.get(url)
            if data.startswith(b"%PDF-"):
                seen.add(clean_url(at))
                if not r["doi"] and not r["title"]:
                    note("review", "直接 PDF 链接缺少题名或 DOI，请用 DOI 核对")
                if not r.get("main"):
                    try_main(data, at, "直接 PDF")
            else:
                page = article_info(data, at)
                if r["doi"] and page["doi"] and r["doi"] != page["doi"]:
                    note("mismatch", "文章页 DOI 不一致，忽略该页面", at)
                else:
                    got_html = bool(page["doi"] or page["title"] or page["main"] or page["si"])
                    r["article"] = clean_url(at)
                    r["title"] = page["title"] or r["title"]
                    r["doi"] = r["doi"] or page["doi"]
                    r["expected_pages"] = page["pages"]
                    main.update(page["main"])
                    si.update(page["si"])
                    si.update(page["other"])
                    r["availability"] = page["availability"] or r["availability"]
                    r["data_refs"] = [dict(label=v, url=clean_url(k)) for k, v in page["refs"].items()]
                    r["links"] = [
                        {"label": label, "url": clean_url(link)} for link, label in page["other"].items()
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
        except Problem as exc:
            error(exc, url)
        doi = r["doi"]
        fallback = publisher_pdf(doi)
        if fallback:
            main.setdefault(fallback, "出版商 PDF")

        def attempt(candidates):
            count = 0
            for link, kind in candidates.items():
                if r.get("main") or count >= 4:
                    break
                if not link or clean_url(link) in seen or site_key(link) in self.web.blocked:
                    continue
                seen.add(clean_url(link))
                count += 1
                note("candidate", "尝试 " + kind, link)
                try:
                    data, _ = self.web.get(link)
                    try_main(data, link, kind)
                except Problem as exc:
                    error(exc, link)

        if not focus:
            attempt(main)
        if (
            not focus
            and doi
            and self.oa
            and (not r.get("main") or (self.si and (not got_html or (self.refresh and not si))))
        ):
            note("index", "查询 OpenAlex 的公开版本")
            try:
                alt, links, pmcid = open_locations(self.web, doi)
                r["title"] = r["title"] or alt
                if pmcid:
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
                    except Problem as exc:
                        error(exc, "https://pmc-oa-opendata.s3.amazonaws.com/")
                attempt(links)
            except Problem as exc:
                error(exc, "https://api.openalex.org/")
        if self.si:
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
            try:
                attachments.collect(self.web, folder, r, si, note, save, inspect_pdf, self.video)
            except InterruptedError:
                note("stopped", "已暂停，已下载的附件保留在目录中。")
                finalize()
                raise
            if focus:
                r["attachment_tasks"] += [
                    dict(label=label, url=clean_url(u), status="仅链接", reason="本次仅获取 " + focus)
                    for u, label in all_links.items()
                    if u not in si and not any(i.get("source") == clean_url(u) for i in r["supplements"])
                ]
            r["si_checked"] = (
                not focus and got_html and all(t["status"] != "待补取" for t in r["attachment_tasks"])
            )
        else:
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
                name = item.split("?")[0][:220]
                self.log(f"[{pos}/{len(batch)}] " + name)
                try:
                    r = self.one(item, manual)
                except InterruptedError:
                    break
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
    p.add_argument("--attach", type=Path, help="为一个指定 DOI 核验并导入本地 PDF")
    p.add_argument("--video", action="store_true", help="也下载媒体附件")
    p.add_argument("--refresh", action="store_true", help="重新检查附件入口，保留已核验文件及站点冷却")
    p.add_argument(
        "--screen", nargs="+", type=Path, help="离线筛查指定 XLSX/CSV/TSV 文件，可传入多个文件"
    )
    p.add_argument("--review", action="store_true", help="获取之后筛查本批表格")
    opt = p.parse_args()
    if opt.screen:
        from screening import publish

        print(publish(opt.screen, opt.output, log=print))
        return 0
    items = opt.items + (opt.input.read_text(encoding="utf-8-sig").splitlines() if opt.input else [])
    if not items or (opt.attach and len(items) != 1):
        p.error("请提供条目，导入 PDF 时仅接受一个条目")
    results = Collector(
        opt.output, not opt.no_si, not opt.no_oa, video=opt.video, refresh=opt.refresh
    ).run(items, manual=opt.attach)
    print(
        f"正文通过 {sum(i['state'] == 'done' for i in results)}，仅取附件 {sum(i['state'] == 'attachment' for i in results)}，共 {len(results)} 项 · {opt.output}"
    )
    if opt.review:
        from screening import batch_files, publish

        files = batch_files(results, opt.output)
        if files:
            print(publish(files, opt.output, log=print))
        else:
            print("批次中没有支持的表格")
    return 0 if results and all(r["state"] in ("done", "attachment") for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(cli())
