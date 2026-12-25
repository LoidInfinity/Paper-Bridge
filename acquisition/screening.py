"""Offline, read-only review of spreadsheets. Never evaluate workbook code."""

import csv
import hashlib
import json
import math
import re
import zipfile
from collections import Counter
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from html import escape
from pathlib import Path

import openpyxl
from openpyxl.utils.cell import coordinate_to_tuple, get_column_letter

from safety import diagnostics, quarantine
from version import VERSION

FORM = re.compile(
    r"^=\$?([A-Z]{1,3})\$?(\d+)(?:([+*/-])([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:E[+-]?\d+)?))?$", re.I
)
AGG = re.compile(
    r"^=(?:_xlfn\.)?(AVERAGE|MEDIAN|SUM|STDEV[A-Z.]*|T\.?TEST|VAR[A-Z.]*|CORREL|COUNT[A-Z.]*|MIN|MAX|ROUND)\s*\(",
    re.I,
)
RANDOM = re.compile(r"\b(?:RAND|RANDBETWEEN|RANDARRAY)\s*\(", re.I)
TYPES = {".xlsx", ".csv", ".tsv"}
MIN = 5
MAXCELLS = 350000
CAP = 4000
WINDOW = 8
MAX_WINDOWS = 600000
MAX_EXTENSIONS = 3000000


def loc(r, c):
    return get_column_letter(c) + str(r)


def numeric(x):
    return type(x) in (int, float) and math.isfinite(x)


def decimals(x):
    return int((Decimal(str(x)) * 1000).to_integral_value(rounding=ROUND_HALF_UP))


def lines(path, stop):
    if path.stat().st_size > 70 * 1024**2:
        raise ValueError("超过 70 MiB")
    if path.suffix.lower() in (".csv", ".tsv"):
        with path.open(encoding="utf-8-sig", newline="") as f:
            data = {}
            for i, row in enumerate(
                csv.reader(f, delimiter="\t" if path.suffix.lower() == ".tsv" else ","), 1
            ):
                if stop():
                    raise InterruptedError()
                for j, x in enumerate(row, 1):
                    if not x.strip():
                        continue
                    if len(data) >= MAXCELLS or j > 16384 or i > 1048576:
                        raise ValueError("超过读取限制")
                    try:
                        v = float(x)
                    except ValueError:
                        v = x[:250]
                    if isinstance(v, float) and not numeric(v):
                        continue
                    data[i, j] = v
            yield "表格", data, {}, {}
        return
    if path.suffix.lower() != ".xlsx":
        raise ValueError("仅存档，未支持此格式")
    with zipfile.ZipFile(path) as z:
        if sum(i.file_size for i in z.infolist()) > 96 * 1024**2 or len(z.infolist()) > 4000:
            raise ValueError("解包大小或文件数超限")
    books = []
    try:
        for flag in (False, True):
            books.append(
                openpyxl.load_workbook(path, read_only=True, keep_links=False, data_only=flag)
            )
        total = 0
        for sheet in books[0]:
            data, forms, cache = {}, {}, {}
            if (sheet.max_row or 1) * (sheet.max_column or 1) > 3000000:
                raise ValueError("工作表区域过大，已停止读取")
            for i, row in enumerate(sheet.iter_rows(), 1):
                if stop():
                    raise InterruptedError()
                for j, x in enumerate(row, 1):
                    if x.value is None:
                        continue
                    total += 1
                    if total > MAXCELLS:
                        raise ValueError("工作簿超过 35 万个非空单元格")
                    if x.data_type == "f":
                        forms[i, j] = str(getattr(x.value, "text", x.value))
                    elif numeric(x.value):
                        data[i, j] = x.value
                    elif x.data_type in ("s", "inlineStr"):
                        data[i, j] = str(x.value)[:180]
            if forms:
                for i, row in enumerate(books[1][sheet.title].iter_rows(values_only=True), 1):
                    if stop():
                        raise InterruptedError()
                    for j, x in enumerate(row, 1):
                        if (i, j) in forms:
                            cache[i, j] = x if numeric(x) else None
            yield sheet.title, data, forms, cache
    finally:
        for w in books:
            w.close()


def label(data, r, c):
    row = next(
        (data[r, k] for k in range(c - 1, max(0, c - 12), -1) if isinstance(data.get((r, k)), str)),
        "",
    )
    col = next(
        (data[k, c] for k in range(r - 1, max(0, r - 12), -1) if isinstance(data.get((k, c)), str)),
        "",
    )
    return " / ".join(str(t)[:65] for t in [row, col] if t)


def inspect_formulas(data, forms, cache):
    counts = Counter()
    rows = []
    for (r, c), f in forms.items():
        kind = "其他公式"
        test = "未复算"
        ref = ""
        source = None
        k = FORM.fullmatch(re.sub(r"\s+", "", f))
        if RANDOM.search(f):
            kind = "随机函数"
        elif AGG.match(f):
            kind = "统计或汇总"
        elif k:
            ref = k[1].upper() + k[2]
            pos = coordinate_to_tuple(ref)
            source = cache.get(pos, data.get(pos))
            op = k[3] or "+"
            delta = float(k[4] or 0)
            adjacent = pos in [(r, c - 1), (r - 1, c)]
            if not k[3]:
                kind = "相邻沿用" if adjacent else "单格引用"
            elif op in ("+", "-"):
                kind = "相邻加减常数" if adjacent else "单格加减常数"
            else:
                kind = "相邻乘除常数" if adjacent else "单格乘除常数"
            if numeric(source) and numeric(cache.get((r, c))) and not (op == "/" and delta == 0):
                expected = {
                    "+": lambda: source + delta,
                    "-": lambda: source - delta,
                    "*": lambda: source * delta,
                    "/": lambda: source / delta,
                }[op]()
                test = (
                    "吻合"
                    if math.isclose(expected, cache[r, c], rel_tol=1e-11, abs_tol=1e-12)
                    else "缓存差异"
                )
        counts[kind] += 1
        if len(rows) < CAP:
            rows.append(
                dict(
                    cell=loc(r, c),
                    formula=f[:1000],
                    kind=kind,
                    reference=ref,
                    source=source if numeric(source) else None,
                    value=cache.get((r, c)),
                    check=test,
                    context=label(data, r, c),
                )
            )
    return rows, dict(counts)


def ramp(seq):
    step = seq[1] - seq[0]
    return all(math.isclose(b - a, step, rel_tol=1e-9, abs_tol=1e-11) for a, b in zip(seq, seq[1:]))


def stretches(data):
    # Keep gaps, labels, dates and formula cells as boundaries. Ignore simple ramps.
    for dr, dc in ((0, 1), (1, 0)):
        for (r, c), x in data.items():
            if not numeric(x) or numeric(data.get((r - dr, c - dc))):
                continue
            rr, cc = r, c
            seq = []
            while numeric(data.get((rr, cc))):
                seq.append(data[rr, cc])
                rr += dr
                cc += dc
            if len(seq) < MIN or len(set(seq)) < 4:
                continue
            if ramp(seq):
                continue
            yield loc(r, c) + ":" + loc(rr - dr, cc - dc), seq, label(data, r, c)


def signature(values):
    return hashlib.sha256(repr(values).encode()).digest()


def subrange(name, start, size):
    prefix, sep, area = name.rpartition("!")
    if not sep:
        return f"{name} [{start + 1}–{start + size}]"
    (r, c), (r2, c2) = map(coordinate_to_tuple, area.split(":"))

    def position(k):
        return loc(r + (r2 != r) * k, c + (c2 != c) * k)

    return prefix + "!" + position(start) + ":" + position(start + size - 1)


def pattern_hint(a, b, tails):
    if tails and ramp(tails):
        return "三位小数部分呈等差序列"
    for seq in (a, b):
        if seq.count(0) * 5 >= len(seq) * 2:
            return "零值占比至少 40%"
        typical = abs(seq[1] - seq[0])
        if (
            typical
            and sum(
                math.isclose(abs(y - x), typical, rel_tol=0.001, abs_tol=0)
                for x, y in zip(seq, seq[1:])
            )
            >= (len(seq) - 1) * 0.95
        ):
            return "步长近似固定，核对采样轴"
    if tails and tails.count(0) * 5 >= len(tails) * 2:
        return "小数部分 000 占比至少 40%"
    return ""


class Fragments:
    """Index the first occurrence of each window. Always verify values after a hash match."""

    def __init__(self):
        self.index = {}
        self.hits = []
        self.partial = False
        self.extensions = 0
        self.windows = 0

    def add(self, name, seq, context, frac, stop):
        if len(seq) < WINDOW or self.partial:
            return
        current = (name, seq, context, frac)
        for mode, rule in ((1, "片段数值相同"), (3, "片段三位小数部分相同")):
            values = current[mode]
            if mode == 3 and len(set(values)) < 4:
                continue
            covered = {}
            for i in range(len(seq) - WINDOW + 1):
                if i % 4096 == 0 and stop():
                    raise InterruptedError()
                if len(self.index) >= MAX_WINDOWS or len(self.hits) >= CAP:
                    self.partial = True
                    return
                self.windows += 1
                window = values[i : i + WINDOW]
                if len(set(window)) < 4:
                    continue  # Do not seed matches in long stretches of zeros or repeated codes.
                key = (mode, hash(tuple(window)))
                if key not in self.index:
                    self.index[key] = (current, i)
                    continue
                other, j = self.index[key]
                old = other[mode]
                alignment = (other[0], i - j)
                if i < covered.get(alignment, 0):
                    continue
                limit = min(len(old) - j, len(values) - i)
                if other is current:
                    limit = min(limit, i - j)
                if limit < WINDOW or window != old[j : j + WINDOW]:
                    continue
                n = WINDOW
                while n < limit and values[i + n] == old[j + n]:
                    self.extensions += 1
                    if self.extensions > MAX_EXTENSIONS:
                        self.partial = True
                        return
                    n += 1
                covered[alignment] = i + n - WINDOW + 1
                # Restore a less varied prefix that was skipped when selecting seeds.
                left = min(i, j)
                if other is current:
                    left = min(left, i - j - n)
                start = i
                while start > i - left and values[start - 1] == old[j - 1]:
                    self.extensions += 1
                    if self.extensions > MAX_EXTENSIONS:
                        self.partial = True
                        return
                    start -= 1
                    j -= 1
                    n += 1
                if n == len(values) == len(old):
                    continue  # Complete runs are reported by Match.
                a, b = other[1][j : j + n], seq[start : start + n]
                if mode == 3 and a == b:
                    continue
                if ramp(a) or ramp(b):
                    continue
                self.hits.append(
                    dict(
                        rule=rule,
                        a=subrange(other[0], j, n),
                        b=subrange(name, start, n),
                        context_a=other[2],
                        context_b=context,
                        n=n,
                        first_a=a[:6],
                        first_b=b[:6],
                        hint=pattern_hint(a, b, values[start : start + n] if mode == 3 else None),
                        tails=[f"{v:03d}" for v in values[start : start + 6]]
                        if mode == 3
                        else None,
                    )
                )


class Match:
    def __init__(self):
        self.fragments = Fragments()
        self.index = {}
        self.hits = []
        self.total = 0
        self.points = 0
        self.partial = False

    def add(self, name, seq, context, stop=lambda: False):
        self.points += len(seq)
        if self.points > 1500000 or len(self.index) > 180000:
            self.partial = True
            return
        rounded = [decimals(v) for v in seq]
        frac = [abs(v) % 1000 for v in rounded]
        self.fragments.add(name, seq, context, frac, stop)
        pivot = max(range(len(seq)), key=lambda i: abs(seq[i]))
        scaled = [round(v / seq[pivot], 9) for v in seq]
        checks = [("数值相同", [float(x) for x in seq])]
        if len(set(rounded)) >= 4:
            checks.append(("保留三位小数后相同", rounded))
        checks.append(("等比例", scaled))
        if len(set(frac)) >= 4:
            checks.append(("仅小数部分前三位相同", frac))
        compared = set()
        for rule, items in checks:
            key = (rule, len(seq), signature(items))
            if key not in self.index:
                self.index[key] = (name, seq, context)
                continue
            other, prev, ctx = self.index[key]
            if other in compared:
                continue
            factor = None
            residual = None
            if rule == "等比例":
                if not prev[pivot]:
                    continue
                factor = seq[pivot] / prev[pivot]
                if (
                    not math.isfinite(factor)
                    or math.isclose(factor, 1, rel_tol=1e-10)
                    or factor == 0
                ):
                    continue
                residual = max(abs(y - factor * x) for x, y in zip(prev, seq))
                if not math.isfinite(residual) or residual > 1e-9 * abs(seq[pivot]):
                    continue
            compared.add(other)
            self.total += 1
            if len(self.hits) < CAP:
                self.hits.append(
                    dict(
                        rule=rule,
                        a=other,
                        b=name,
                        context_a=ctx,
                        context_b=context,
                        n=len(seq),
                        ratio=factor,
                        max_error=residual,
                        first_a=prev[:6],
                        first_b=seq[:6],
                    )
                )


def scan(files, stop=lambda: False, log=lambda s: None):
    result = {"created": datetime.now().astimezone().isoformat(timespec="seconds"), "files": []}
    matcher = Match()
    seen = {}
    for p in dict.fromkeys(Path(x).resolve() for x in files):
        if stop():
            raise InterruptedError()
        log("只读筛查 " + p.name)
        entry = {"file": p.name, "parent": p.parent.name, "sheets": []}
        result["files"].append(entry)
        entry["id"] = "F" + str(len(result["files"]))
        try:
            with p.open("rb") as f:
                digest = hashlib.file_digest(f, "sha256").hexdigest()
            entry["sha256"] = digest
            info = p.parent / "metadata.json"
            if (
                info.is_file()
                and info.stat().st_size < 5 * 1024**2
                and p.name.startswith(("DATA-", "SI-"))
            ):
                try:
                    record = json.loads(info.read_text(encoding="utf-8"))
                    for s in record.get("supplements", []):
                        if s["file"] == p.name and s["sha256"] == digest:
                            entry.update(
                                doi=record.get("doi", ""),
                                source=s.get("source", ""),
                                label=s.get("label", ""),
                            )
                except (OSError, ValueError, KeyError, TypeError, AttributeError):
                    pass
            if digest in seen:
                entry["duplicate_of"] = seen[digest]
                continue
            seen[digest] = entry["id"]
            for title, data, forms, cache in lines(p, stop):
                rows, counts = inspect_formulas(data, forms, cache)
                item = {
                    "sheet": title,
                    "formulas": rows,
                    "counts": counts,
                    "n_formulas": len(forms),
                    "n_series": 0,
                }
                entry["sheets"].append(item)
                for rng, seq, ctx in stretches(data):
                    if stop():
                        raise InterruptedError()
                    matcher.add(entry["id"] + " / " + title + "!" + rng, seq, ctx, stop)
                    item["n_series"] += 1
        except InterruptedError:
            raise
        except Exception as exc:
            entry["error"] = type(exc).__name__ + " " + str(exc)[:160]
    fragments = matcher.fragments
    result.update(
        matches=matcher.hits,
        n_matches=matcher.total,
        partial=matcher.partial,
        fragments=sorted(fragments.hits, key=lambda x: -x["n"]),
        fragment_partial=matcher.partial or fragments.partial,
        window_count=fragments.windows,
    )
    return result


def html_report(result):
    def h(x):
        return escape(str(x if x is not None else "—"))

    def tbl(header, rows):
        return (
            "<table><thead><tr>"
            + "".join("<th>" + h(c) + "</th>" for c in header)
            + "</tr></thead><tbody>"
            + "".join(
                "<tr>" + "".join("<td>" + h(c) + "</td>" for c in row) + "</tr>" for row in rows
            )
            + "</tbody></table>"
        )

    html = [
        """<!doctype html><html lang="zh"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
    <title>PaperBridge 数据复核</title><style>
    body{margin:30px auto;padding:0 24px;max-width:1150px;background:#f4f7fa;font:15px/1.7 'Microsoft YaHei UI',sans-serif;color:#183445}
    h1{margin-bottom:0}h2{margin-top:32px}h3{color:#00665d}p,td,small{overflow-wrap:anywhere}
    table{border-collapse:collapse;width:100%;background:white;margin:12px 0;font-variant-numeric:tabular-nums}
    th,td{text-align:left;vertical-align:top;padding:7px 11px;border-bottom:1px solid #dce5ec;max-width:350px}
    th{background:#204153;color:white;position:sticky;top:0}tr:hover{background:#e2f4f0}
    aside{border-left:4px solid #bf8414;background:#fff6df;padding:12px 16px;margin:15px 0}
    summary{cursor:pointer;color:#00665d}small{color:#516575}details{margin-bottom:12px}
    </style><h1>数据复核记录</h1>""",
        f"<small>PaperBridge {VERSION}　{h(result['created'])}</small>",
        "<aside>以下记录描述文件中的计算关系，不能单独判定原始测量是否真实。请结合图注、方法、单位、样本编号和仪器导出记录，核查换算、归一化、共享对照及重复使用的说明。</aside>",
    ]
    html.append("<h2>文件与覆盖范围</h2>")
    html.append(
        tbl(
            ["编号", "目录及文件", "工作表", "公式数", "可比序列", "读取状态"],
            [
                (
                    e["id"],
                    e["parent"] + "/" + e["file"],
                    len(e["sheets"]),
                    sum(i["n_formulas"] for i in e["sheets"]),
                    sum(i["n_series"] for i in e["sheets"]),
                    e.get("error")
                    or ("同文件 " + e["duplicate_of"] if "duplicate_of" in e else "已读取"),
                )
                for e in result["files"]
            ],
        )
    )
    html.append(
        "<h2>公式与引用</h2><p>相邻加减及沿用值得对照记录表。常见的统计函数另列。缓存值来自文件，未运行公式或宏。简单单格运算仅用存储值按算术关系独立复核。</p>"
    )
    for file in result["files"]:
        if file.get("doi"):
            html.append("<p>" + h(file["id"] + "　" + file["doi"] + "　" + file["label"]) + "</p>")
        for sh in file["sheets"]:
            if not sh["n_formulas"]:
                continue
            html.append(
                "<h3>"
                + h(file["id"] + " / " + sh["sheet"])
                + "</h3><p>"
                + h("，".join(f"{k} {n} 个" for k, n in sh["counts"].items()))
                + "</p>"
            )
            if sh["n_formulas"] > CAP:
                html.append(f"<aside>只展示最先读到的 {CAP} 个公式。</aside>")
            for ordinary in (False, True):
                rows = [
                    (
                        x["cell"],
                        x["kind"],
                        x["formula"],
                        x["source"],
                        x["value"],
                        x["check"],
                        x["context"],
                    )
                    for x in sh["formulas"]
                    if (x["kind"] in ("统计或汇总", "其他公式")) == ordinary
                ]
                if not rows:
                    continue
                table = tbl(
                    ["位置", "类别", "公式", "引用存储值", "结果缓存", "复算", "邻近文字"], rows
                )
                html.append(
                    "<details><summary>统计及其他公式</summary>" + table + "</details>"
                    if ordinary
                    else table
                )
    html.append(
        f"<h2>局部重复　{len(result['fragments'])} 处</h2>"
        f"<p>检查了 {result['window_count']} 个数值或小数窗口。以连续 {WINDOW} 个数中至少有 4 种所比特征的窗口为起点，向两端扩展，过滤等差轴。允许起点不同。"
        "小数部分按绝对值四舍五入至三位后去掉整数。空白、文字和公式会截断序列。相同窗口只保留首个参照，可能遗漏其他配对。整段相同另列。</p>"
        "<p>请先核对是否为独立测量。仪器分辨率、舍入、样本配对、共享对照及比较次数都会影响重复出现的机会。本报告不计算造假概率。</p>"
    )
    if result["fragment_partial"]:
        html.append("<aside>局部比对达到上限，结果不完整。请缩小范围后重试。</aside>")
    regular = [x for x in result["fragments"] if x["hint"]]
    for group, fold in (
        ([x for x in result["fragments"] if not x["hint"]], False),
        (regular, True),
    ):
        if not group:
            continue
        table = tbl(
            ["规则", "点数", "范围 A", "范围 B", "前六项 A / B", "小数部分（前六项）", "核对提示"],
            [
                (
                    x["rule"],
                    x["n"],
                    x["a"] + " " + x["context_a"],
                    x["b"] + " " + x["context_b"],
                    str(x["first_a"]) + " / " + str(x["first_b"]),
                    " · ".join(x["tails"] or []) or None,
                    x["hint"] or None,
                )
                for x in group
            ],
        )
        if fold:
            html.append(
                f"<details><summary>展开核对采样轴、等差尾数或零值较多的片段 · {len(group)} 处</summary>"
                + table
                + "</details>"
            )
        else:
            html.append(table)
    html.append(
        f"<h2>整段序列线索　{result['n_matches']} 处</h2><p>仅比较无公式的连续整行段或整列段。至少 5 个数值、4 个不同值，过滤等差轴。空白、文字和公式截断序列。比较等长、同序数据，含跨表和跨文件。三位小数按四舍五入处理，尾数比较忽略符号与整数部分。等比例因子按 B = k × A 表示，相对最大残差不超过 10⁻⁹。每种特征与首个样本比较。短片段或乱序可能漏检。</p>"
    )
    if result["partial"] or result["n_matches"] > CAP:
        html.append("<aside>达到对比或展示上限。请分批复核，命中列表不完整。</aside>")
    if result["matches"]:
        html.append(
            tbl(
                ["规则", "范围 A", "范围 B", "点数", "因子 k", "最大绝对残差", "前六项 A / B"],
                [
                    (
                        x["rule"],
                        x["a"] + " " + x["context_a"],
                        x["b"] + " " + x["context_b"],
                        x["n"],
                        x["ratio"],
                        x["max_error"],
                        str(x["first_a"]) + " / " + str(x["first_b"]),
                    )
                    for x in result["matches"]
                ],
            )
        )
    html.append(
        "<h2>文件校验</h2>"
        + tbl(["编号", "SHA-256"], [(x["id"], x.get("sha256")) for x in result["files"]])
        + "</html>"
    )
    return "\n".join(html)


def batch_files(results, root):
    base = Path(root).resolve()
    files = []
    for row in results:
        if not row.get("folder") or row.get("security_warning"):
            continue
        folder = (base / row["folder"]).resolve()
        if folder.parent != base:
            continue
        for item in row.get("supplements", []):
            p = (folder / item["file"]).resolve()
            if p.parent == folder and p.is_file() and p.suffix.lower() in TYPES:
                files.append(p)
    return list(dict.fromkeys(files))


def publish(files, root, stop=lambda: False, log=lambda s: None):
    files = list(files)
    for path in map(Path, files):
        if stop():
            raise InterruptedError()
        if ".quarantine" in path.resolve().parts or path.suffix.lower() not in TYPES:
            raise ValueError("仅可筛查隔离区外的 XLSX、CSV 或 TSV 文件")
        if path.stat().st_size > 70 * 1024**2:
            raise ValueError("表格超过 70 MiB")
        try:
            quarantine.guard(root, path.read_bytes(), path.name)
        except quarantine.Quarantined as exc:
            diagnostics.emit(root, "local", "blocked", code=exc.reason, warning=True)
            raise ValueError(str(exc)) from None
    result = scan(files, stop, log)
    folder = Path(root) / "reviews" / datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    folder.mkdir(parents=True)
    html = folder / "review.html"
    html.write_text(html_report(result), encoding="utf-8")
    (folder / "review.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8"
    )
    return html
