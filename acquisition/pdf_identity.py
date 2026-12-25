"""Conservative, offline alternatives when the first-page text order or title differs."""

import hashlib
import re

import pypdfium2 as pdfium

from acquisition.sources import LEAD_LENGTH, norm


def _ordered_text(textpage):
    # Bound work on dense pages. PDFium uses bottom-left origins and page points.
    chars = []
    for i in range(min(textpage.count_chars(), 1800)):
        char = chr(pdfium.raw.FPDFText_GetUnicode(textpage, i))
        if not char.isprintable() or char.isspace():
            continue
        left, bottom, _, top = textpage.get_charbox(i, loose=True)
        chars.append((-(bottom + top) / 2, left, i, char))
    rows = []
    for y, x, i, char in sorted(chars):
        if not rows or y - rows[-1][0] > 3:
            rows.append((y, []))
        rows[-1][1].append((x, i, char))
    return "\n".join("".join(c for _, _, c in sorted(row)) for _, row in rows)


def numbered_body(doi, expected, count, extract, has_graphics):
    """Prove the entire numbered article precedes appended graphical reporting forms."""
    if not doi or not 2 <= expected <= 80 or not expected < count <= expected + 16:
        return False
    folios = re.compile(r"\b(\d{1,6})\s*[-–—]\s*(\d{1,6})\s+(\d{1,6})\b")
    first = None
    for index in range(expected):
        text = extract(index)
        head = text[:580].lower()
        match = folios.search(head)
        if (
            not match
            or len(text.strip()) < 80
            or not re.search(r"doi\.org/" + re.escape(doi.lower()) + r"(?![\w./-])", head)
        ):
            return False
        start, end, current = map(int, match.groups())
        if first is None:
            first = start
        if start != first or end != first + expected - 1 or current != first + index:
            return False
    return all(has_graphics(i) for i in range(expected, count))


def layout_title(doc, title):
    """Require *both* an exact embedded title and matching text at first-page coordinates."""
    target = norm(title)
    if not 20 <= len(target) <= 512:
        return False
    try:
        if target != norm(doc.get_metadata_dict().get("Title", "")):
            return False
        page = doc[0]
        try:
            textpage = page.get_textpage()
            try:
                return target in norm(_ordered_text(textpage))
            finally:
                textpage.close()
        finally:
            page.close()
    except (
        ValueError,
        TypeError,
        OSError,
        OverflowError,
        RuntimeError,
        IndexError,
        AttributeError,
    ):
        # A broken optional tag or unavailable coordinates must never promote a candidate.
        return False


def _footer(text, page, volume):
    # Odd/even print pages have the folio at opposite ends of the same footer.
    middle = rf"Nature\s*\|\s*Vol\s+{volume}\s*\|"
    for line in text.splitlines()[-8:]:
        if re.fullmatch(
            rf"(?:{page}\s*\|\s*{middle}.+|{middle}.+\|\s*{page})", line.strip(), re.IGNORECASE
        ):
            return True
    return False


def print_match(identity, doi, title, expected, count, front, end):
    """A different print headline needs independent evidence, never fuzzy title similarity."""
    if not isinstance(identity, dict) or not doi.startswith("10.1038/"):
        return False
    first, last = identity.get("first"), identity.get("last")
    volume, names = identity.get("volume"), identity.get("byline")
    if not (
        identity.get("doi") == doi
        and identity.get("title") == norm(title)
        and len(norm(title)) >= 10
        and type(first) is int
        and type(last) is int
        and 0 < first < last <= 999999
        and count == expected == last - first + 1
        and isinstance(volume, str)
        and re.fullmatch(r"[1-9]\d{0,4}", volume)
        and isinstance(names, str)
        and 5 <= len(names) <= 480
        and _footer(front, first, volume)
        and _footer(end, last, volume)
    ):
        return False
    text = norm(front)
    start = text.find(names)
    if start < 0:
        return False
    start += len(names)
    lead = text[start : start + LEAD_LENGTH]
    return len(lead) == LEAD_LENGTH and hashlib.sha256(lead.encode()).hexdigest() == identity.get(
        "lead_sha256"
    )
