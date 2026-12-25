"""High-performance native OOXML (.docx) parser with TOC PAGEREF page anchoring and lazy media extraction.

Accuracy notes (v4 AST):
- Paragraph text is extracted run-aware (tabs/breaks become spaces, tracked deletions, ``mc:Fallback``
  duplicates, tab-stop definitions and field instructions are skipped).
- Automatic list numbering (``w:numPr`` from paragraphs or styles, resolved via ``word/numbering.xml``) is
  rendered back into the text, so clause labels such as ``六、`` / ``1.2`` / ``（3）`` survive parsing.
- Content wrapped in block-level ``w:sdt`` / ``w:customXml`` (including table rows/cells) is no longer dropped.
- Page numbers: TOC ``PAGEREF``/``HYPERLINK`` bookmarks and (manual) TOC titles act as calibration anchors;
  pages between anchors are interpolated with a lightweight layout model (explicit page/section breaks,
  ``pageBreakBefore``, text length, image heights). Paragraphs, tables and images carry their own page hints.
"""

from __future__ import annotations

import bisect
import io
import math
import os
import re
import zipfile
from pathlib import Path
from typing import Any, Callable

from lxml import etree
from PIL import Image

from backend.config import MEDIA_CACHE_DIR, ensure_data_dirs
from backend.parsers.excel_parser import is_likely_spreadsheet_bytes, parse_excel_bytes
from backend.parsers.models import (
    CURRENT_AST_VERSION,
    DocumentAST,
    EmbeddedSpreadsheet,
    EmptyCellAlert,
    MediaRef,
    SectionNode,
    TableBlock,
)

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
WP_NS = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"
REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"

MC_NS = "http://schemas.openxmlformats.org/markup-compatibility/2006"
V_NS = "urn:schemas-microsoft-com:vml"

NS = {"w": W_NS, "r": R_NS, "a": A_NS, "wp": WP_NS}
W_VAL = f"{{{W_NS}}}val"
W_ID = f"{{{W_NS}}}id"
W_NAME = f"{{{W_NS}}}name"
W_TYPE = f"{{{W_NS}}}type"
R_EMBED = f"{{{R_NS}}}embed"
R_ID = f"{{{R_NS}}}id"

EMU_PER_PX = 9525  # 914400 EMU/inch @ 96 DPI

_W_P = f"{{{W_NS}}}p"
_W_T = f"{{{W_NS}}}t"
_W_TAB = f"{{{W_NS}}}tab"
_W_BR = f"{{{W_NS}}}br"
_W_CR = f"{{{W_NS}}}cr"
_W_NBH = f"{{{W_NS}}}noBreakHyphen"
_W_TBL = f"{{{W_NS}}}tbl"
_W_TR = f"{{{W_NS}}}tr"
_W_TC = f"{{{W_NS}}}tc"
_W_SDT = f"{{{W_NS}}}sdt"
_W_SDT_CONTENT = f"{{{W_NS}}}sdtContent"
_W_CUSTOM_XML = f"{{{W_NS}}}customXml"
_W_BOOKMARK_START = f"{{{W_NS}}}bookmarkStart"
# Subtrees that never contribute visible text to the final (accepted) document view
_TEXT_SKIP_TAGS = {
    f"{{{W_NS}}}pPr",
    f"{{{W_NS}}}rPr",
    f"{{{W_NS}}}sdtPr",
    f"{{{W_NS}}}instrText",
    f"{{{W_NS}}}delText",
    f"{{{W_NS}}}del",
    f"{{{W_NS}}}moveFrom",
    f"{{{MC_NS}}}Fallback",
}
_FALSE_VALS = {"0", "false", "off"}

# Heuristic Chinese heading patterns for unstyled paragraphs (especially in tender docs)
CN_CHAPTER_RE = re.compile(r"^第[一二三四五六七八九十百0-9]+[章节篇部分][\s：:、.]*\S*")
CN_APPENDIX_RE = re.compile(r"^附件\s*[0-9一二三四五六七八九十]+[\s：:、.]+\S*")
CN_H2_RE = re.compile(r"^([一二三四五六七八九十]{1,3}[、.．])\s*\S+")
CN_LOT_RE = re.compile(r"^([A-Z0-9]+\s*[标分][段包号]|[标分][段包号]\s*[A-Z0-9]+)\s*[：:、—-]?\s*\S*")
CN_DECIMAL_HEAD_RE = re.compile(r"^(\d+(?:\.\d+){1,3})[\s、.．]+[\u4e00-\u9fa5A-Za-z]")
HF_PAGE_ONLY_RE = re.compile(r"^(?:第\s*\d+\s*页(?:\s*共\s*\d+\s*页)?|[-—–\s]*\d+[-—–\s]*|\d+\s*/\s*\d+)$")
PAGEREF_RE = re.compile(r"PAGEREF\s+([^\s\\]+)")
HYPERLINK_ANCHOR_RE = re.compile(r"HYPERLINK\s+\\l\s+\"?([^\s\"\\]+)")
TRAILING_PAGE_RE = re.compile(r"(\d{1,4})\s*$")
# Manually typed TOC line: "第一章 采购需求……22" / "1.2 技术方案\t15" / "资格证明文件 ........ 8"
MANUAL_TOC_LINE_RE = re.compile(r"^(?P<title>\S.{0,90}?)(?:\s*[.…·．_\-—]{2,}\s*|\t+\s*)(?P<page>\d{1,4})\s*$")


def _clean_text(text: str) -> str:
    return re.sub(r"[ \t\u3000\xa0]+", " ", text).strip()


def _is_on(el: etree._Element | None) -> bool | None:
    """Interpret an OOXML on/off toggle element (absent -> None)."""
    if el is None:
        return None
    return (el.get(W_VAL) or "true").strip().lower() not in _FALSE_VALS


def _raw_text(el: etree._Element) -> str:
    """Run-aware visible text of a paragraph-like element (tabs kept as \\t, breaks as spaces)."""
    out: list[str] = []

    def _walk(node: etree._Element) -> None:
        for ch in node:
            tag = ch.tag
            if not isinstance(tag, str):
                continue
            if tag == _W_T:
                out.append(ch.text or "")
            elif tag == _W_TAB:
                out.append("\t")
            elif tag in (_W_BR, _W_CR):
                out.append(" ")
            elif tag == _W_NBH:
                out.append("-")
            elif tag in _TEXT_SKIP_TAGS:
                continue
            elif tag == _W_P:
                # Nested paragraph (text box content) — keep words apart
                out.append(" ")
                _walk(ch)
                out.append(" ")
            else:
                _walk(ch)

    _walk(el)
    return "".join(out)


def _para_text(el: etree._Element) -> str:
    return _clean_text(_raw_text(el))


def _has_ancestor_paragraph(el: etree._Element, stop: etree._Element) -> bool:
    anc = el.getparent()
    while anc is not None and anc is not stop:
        if anc.tag == _W_P:
            return True
        anc = anc.getparent()
    return False


def _iter_block_children(parent: etree._Element) -> Any:
    """Yield body-level blocks (w:p / w:tbl / w:bookmarkStart), unwrapping w:sdt and w:customXml containers."""
    for ch in parent:
        tag = ch.tag
        if not isinstance(tag, str):
            continue
        if tag in (_W_P, _W_TBL, _W_BOOKMARK_START):
            yield ch
        elif tag == _W_SDT:
            content = ch.find(_W_SDT_CONTENT)
            if content is not None:
                yield from _iter_block_children(content)
        elif tag == _W_CUSTOM_XML:
            yield from _iter_block_children(ch)


def _iter_wrapped(parent: etree._Element, wanted: str) -> Any:
    """Yield direct ``wanted`` children (w:tr / w:tc), unwrapping w:sdt and w:customXml wrappers."""
    for ch in parent:
        tag = ch.tag
        if tag == wanted:
            yield ch
        elif tag == _W_SDT:
            content = ch.find(_W_SDT_CONTENT)
            if content is not None:
                yield from _iter_wrapped(content, wanted)
        elif tag == _W_CUSTOM_XML:
            yield from _iter_wrapped(ch, wanted)


# ---------------------------------------------------------------------------
# Automatic list numbering (word/numbering.xml)
# ---------------------------------------------------------------------------
_CN_DIGITS = "零一二三四五六七八九"
_CN_LEGAL_DIGITS = "零壹贰叁肆伍陆柒捌玖"
_HEAVENLY_STEMS = "甲乙丙丁戊己庚辛壬癸"
_EARTHLY_BRANCHES = "子丑寅卯辰巳午未申酉戌亥"


def _to_chinese_number(n: int, legal: bool = False) -> str:
    digits = _CN_LEGAL_DIGITS if legal else _CN_DIGITS
    ten, hundred = ("拾", "佰") if legal else ("十", "百")
    if n <= 0:
        return digits[0]
    if n < 10:
        return digits[n]
    if n < 20:
        return ten + (digits[n - 10] if n > 10 else "")
    if n < 100:
        return digits[n // 10] + ten + (digits[n % 10] if n % 10 else "")
    if n < 1000:
        head = digits[n // 100] + hundred
        rest = n % 100
        if rest == 0:
            return head
        if rest < 10:
            return head + digits[0] + digits[rest]
        if rest < 20:
            return head + digits[1] + _to_chinese_number(rest, legal)
        return head + _to_chinese_number(rest, legal)
    return str(n)


def _to_letters(n: int, upper: bool) -> str:
    if n <= 0:
        return ""
    # Word repeats the letter: A..Z, AA..ZZ, AAA..
    letter = chr(ord("A") + (n - 1) % 26) * ((n - 1) // 26 + 1)
    return letter if upper else letter.lower()


def _to_roman(n: int, upper: bool) -> str:
    if n <= 0 or n >= 4000:
        return str(n)
    vals = [(1000, "M"), (900, "CM"), (500, "D"), (400, "CD"), (100, "C"), (90, "XC"), (50, "L"),
            (40, "XL"), (10, "X"), (9, "IX"), (5, "V"), (4, "IV"), (1, "I")]
    out = ""
    for v, sym in vals:
        while n >= v:
            out += sym
            n -= v
    return out if upper else out.lower()


def _format_number(n: int, fmt: str) -> str:
    f = (fmt or "decimal").strip()
    if f in ("decimal", "ordinal", "cardinalText", "ordinalText", "arabicAbjad", "hindiNumbers"):
        return str(n)
    if f == "decimalZero":
        return f"{n:02d}"
    if f in ("decimalFullWidth", "decimalFullWidth2"):
        return "".join(chr(ord(c) + 0xFEE0) for c in str(n))
    if f == "upperLetter":
        return _to_letters(n, True)
    if f == "lowerLetter":
        return _to_letters(n, False)
    if f == "upperRoman":
        return _to_roman(n, True)
    if f == "lowerRoman":
        return _to_roman(n, False)
    if f in ("chineseCounting", "chineseCountingThousand", "ideographDigital", "japaneseCounting",
             "taiwaneseCounting", "taiwaneseCountingThousand", "koreanCounting"):
        return _to_chinese_number(n)
    if f in ("chineseLegalSimplified", "ideographLegalTraditional", "japaneseLegal"):
        return _to_chinese_number(n, legal=True)
    if f in ("ideographTraditional",):
        return _HEAVENLY_STEMS[(n - 1) % 10]
    if f in ("ideographZodiac", "ideographZodiacTraditional"):
        return _EARTHLY_BRANCHES[(n - 1) % 12]
    if f in ("decimalEnclosedCircle", "decimalEnclosedCircleChinese", "ideographEnclosedCircle"):
        return chr(0x2460 + n - 1) if 1 <= n <= 20 else str(n)
    if f == "decimalEnclosedParen":
        return chr(0x2474 + n - 1) if 1 <= n <= 20 else f"({n})"
    if f == "decimalEnclosedFullstop":
        return chr(0x2488 + n - 1) if 1 <= n <= 20 else f"{n}."
    return str(n)


class _NumberingResolver:
    """Renders Word automatic numbering labels (e.g. '六、', '1.2', '（3）') in document order."""

    def __init__(
        self,
        abstract_levels: dict[str, dict[int, dict[str, Any]]],
        num_to_abstract: dict[str, str],
        num_start_overrides: dict[str, dict[int, int]],
        style_numbering: dict[str, tuple[str | None, int | None]],
    ) -> None:
        self.abstract_levels = abstract_levels
        self.num_to_abstract = num_to_abstract
        self.num_start_overrides = num_start_overrides
        self.style_numbering = style_numbering
        self.counters: dict[str, list[int | None]] = {}
        self.applied_overrides: set[str] = set()

    @classmethod
    def from_zip(
        cls, zf: zipfile.ZipFile, style_numbering: dict[str, tuple[str | None, int | None]]
    ) -> "_NumberingResolver":
        abstract_levels: dict[str, dict[int, dict[str, Any]]] = {}
        num_to_abstract: dict[str, str] = {}
        overrides: dict[str, dict[int, int]] = {}
        if "word/numbering.xml" in zf.namelist():
            try:
                root = etree.fromstring(zf.read("word/numbering.xml"), etree.XMLParser(recover=True, huge_tree=True))
            except Exception:
                root = None
            if root is not None:
                for absn in root.findall(f"{{{W_NS}}}abstractNum"):
                    aid = absn.get(f"{{{W_NS}}}abstractNumId", "")
                    levels: dict[int, dict[str, Any]] = {}
                    for lvl in absn.findall(f"{{{W_NS}}}lvl"):
                        ilvl_raw = lvl.get(f"{{{W_NS}}}ilvl", "0")
                        if not ilvl_raw.isdigit():
                            continue
                        start_el = lvl.find(f"{{{W_NS}}}start")
                        fmt_el = lvl.find(f"{{{W_NS}}}numFmt")
                        text_el = lvl.find(f"{{{W_NS}}}lvlText")
                        suff_el = lvl.find(f"{{{W_NS}}}suff")
                        pstyle_el = lvl.find(f"{{{W_NS}}}pStyle")
                        start_val = start_el.get(W_VAL, "1") if start_el is not None else "1"
                        levels[int(ilvl_raw)] = {
                            "start": int(start_val) if start_val.lstrip("-").isdigit() else 1,
                            "fmt": fmt_el.get(W_VAL, "decimal") if fmt_el is not None else "decimal",
                            "text": text_el.get(W_VAL, "") if text_el is not None else "",
                            "suff": suff_el.get(W_VAL, "tab") if suff_el is not None else "tab",
                            "is_lgl": lvl.find(f"{{{W_NS}}}isLgl") is not None,
                            "pstyle": pstyle_el.get(W_VAL) if pstyle_el is not None else None,
                        }
                    abstract_levels[aid] = levels
                for num in root.findall(f"{{{W_NS}}}num"):
                    nid = num.get(f"{{{W_NS}}}numId", "")
                    a_el = num.find(f"{{{W_NS}}}abstractNumId")
                    if not nid or a_el is None:
                        continue
                    num_to_abstract[nid] = a_el.get(W_VAL, "")
                    for ov in num.findall(f"{{{W_NS}}}lvlOverride"):
                        ilvl_raw = ov.get(f"{{{W_NS}}}ilvl", "0")
                        so = ov.find(f"{{{W_NS}}}startOverride")
                        if so is not None and ilvl_raw.isdigit() and so.get(W_VAL, "").lstrip("-").isdigit():
                            overrides.setdefault(nid, {})[int(ilvl_raw)] = int(so.get(W_VAL))
        return cls(abstract_levels, num_to_abstract, overrides, style_numbering)

    def label_for(self, p_pr: etree._Element | None, style_id: str | None) -> str:
        """Advance counters for a paragraph and return its rendered label ('' if unnumbered / bullet)."""
        if not self.num_to_abstract:
            return ""
        num_id: str | None = None
        ilvl: int | None = None
        if p_pr is not None:
            num_pr = p_pr.find(f"{{{W_NS}}}numPr")
            if num_pr is not None:
                nid_el = num_pr.find(f"{{{W_NS}}}numId")
                ilvl_el = num_pr.find(f"{{{W_NS}}}ilvl")
                if nid_el is not None:
                    num_id = nid_el.get(W_VAL)
                if ilvl_el is not None and (ilvl_el.get(W_VAL) or "").isdigit():
                    ilvl = int(ilvl_el.get(W_VAL))
        style_num = self.style_numbering.get(style_id or "")
        if num_id is None and style_num is not None:
            num_id = style_num[0]
        if ilvl is None and style_num is not None:
            ilvl = style_num[1]
        if not num_id or num_id == "0":
            return ""
        abs_id = self.num_to_abstract.get(num_id)
        if abs_id is None or abs_id not in self.abstract_levels:
            return ""
        levels = self.abstract_levels[abs_id]
        if ilvl is None:
            ilvl = next((lv for lv, spec in levels.items() if style_id and spec.get("pstyle") == style_id), 0)
        spec = levels.get(ilvl)
        if spec is None:
            return ""

        counters = self.counters.setdefault(abs_id, [None] * 10)
        if num_id not in self.applied_overrides:
            self.applied_overrides.add(num_id)
            for lv, start in self.num_start_overrides.get(num_id, {}).items():
                if 0 <= lv < 10:
                    counters[lv] = start - 1
                    for deeper in range(lv + 1, 10):
                        counters[deeper] = None
        cur = counters[ilvl]
        counters[ilvl] = spec["start"] if cur is None else cur + 1
        for deeper in range(ilvl + 1, 10):
            counters[deeper] = None

        if spec["fmt"] == "bullet":
            return ""
        lvl_text: str = spec["text"]
        if not lvl_text:
            return ""

        def _sub(m: re.Match[str]) -> str:
            k = int(m.group(1)) - 1
            ref = levels.get(k)
            if ref is None:
                return ""
            val = counters[k] if counters[k] is not None else ref["start"]
            fmt = "decimal" if (spec["is_lgl"] and k < ilvl) else ref["fmt"]
            return _format_number(int(val), fmt)

        label = re.sub(r"%([1-9])", _sub, lvl_text).strip()
        # Drop symbol-font glyphs (private use area) that only render as bullets
        if not label or any(0xE000 <= ord(c) <= 0xF8FF for c in label):
            return ""
        return label

    @staticmethod
    def join(label: str, text: str) -> str:
        if not label or not text:
            return text
        if text.startswith(label):
            return text
        if label[-1] in "、）)：:．":
            return f"{label}{text}"
        return f"{label} {text}"


def _parse_style_para_props(
    zf: zipfile.ZipFile,
) -> tuple[dict[str, bool], dict[str, tuple[str | None, int | None]]]:
    """Return (styleId -> pageBreakBefore, styleId -> (numId, ilvl)) with basedOn inheritance resolved."""
    pbb_raw: dict[str, bool | None] = {}
    num_raw: dict[str, tuple[str | None, int | None]] = {}
    based: dict[str, str | None] = {}
    if "word/styles.xml" not in zf.namelist():
        return {}, {}
    try:
        root = etree.fromstring(zf.read("word/styles.xml"), etree.XMLParser(recover=True))
    except Exception:
        return {}, {}
    for st in root.findall(f"{{{W_NS}}}style"):
        sid = st.get(f"{{{W_NS}}}styleId")
        if not sid:
            continue
        based_el = st.find(f"{{{W_NS}}}basedOn")
        based[sid] = based_el.get(W_VAL) if based_el is not None else None
        ppr = st.find(f"{{{W_NS}}}pPr")
        pbb_raw[sid] = _is_on(ppr.find(f"{{{W_NS}}}pageBreakBefore")) if ppr is not None else None
        num_id: str | None = None
        ilvl: int | None = None
        if ppr is not None:
            num_pr = ppr.find(f"{{{W_NS}}}numPr")
            if num_pr is not None:
                nid_el = num_pr.find(f"{{{W_NS}}}numId")
                ilvl_el = num_pr.find(f"{{{W_NS}}}ilvl")
                num_id = nid_el.get(W_VAL) if nid_el is not None else None
                if ilvl_el is not None and (ilvl_el.get(W_VAL) or "").isdigit():
                    ilvl = int(ilvl_el.get(W_VAL))
        num_raw[sid] = (num_id, ilvl)

    pbb: dict[str, bool] = {}
    nums: dict[str, tuple[str | None, int | None]] = {}
    for sid in based:
        cur, visited = sid, set()
        p_val: bool | None = None
        n_id: str | None = None
        n_lvl: int | None = None
        while cur and cur not in visited and cur in based:
            visited.add(cur)
            if p_val is None:
                p_val = pbb_raw.get(cur)
            c_id, c_lvl = num_raw.get(cur, (None, None))
            if n_id is None and c_id is not None:
                n_id = c_id
            if n_lvl is None and c_lvl is not None:
                n_lvl = c_lvl
            cur = based.get(cur)
        pbb[sid] = bool(p_val)
        if n_id is not None:
            nums[sid] = (n_id, n_lvl)
    return pbb, nums


# ---------------------------------------------------------------------------
# Lightweight pagination model (used when Word did not persist rendered page breaks)
# ---------------------------------------------------------------------------
class _PageLayout:
    """Accumulates per-block positions measured in (fractional) raw pages."""

    CHARS_PER_LINE = 36
    LINES_PER_PAGE = 40.0
    PX_PER_LINE = 23.0

    def __init__(self, rendered: bool) -> None:
        self.rendered = rendered
        self.page = 0  # 0-based raw page index
        self.used = 0.0
        self.starts: list[float] = []
        self.ends: list[float] = []

    def _new_page(self) -> None:
        self.page += 1
        self.used = 0.0

    def add(
        self,
        lines: float,
        break_before: bool = False,
        breaks_after: int = 0,
        rendered_breaks: int = 0,
    ) -> int:
        idx = len(self.starts)
        if self.rendered:
            self.page += rendered_breaks
            self.starts.append(float(self.page))
            self.ends.append(float(self.page))
            return idx
        if break_before and self.used > 0:
            self._new_page()
        if self.used > 0 and self.used + min(lines, 1.0) > self.LINES_PER_PAGE:
            self._new_page()
        self.starts.append(self.page + self.used / self.LINES_PER_PAGE)
        self.used += lines
        while self.used > self.LINES_PER_PAGE:
            self.page += 1
            self.used -= self.LINES_PER_PAGE
        self.ends.append(self.page + self.used / self.LINES_PER_PAGE)
        for _ in range(breaks_after):
            self._new_page()
        return idx

    def add_rendered_span(self, rendered_breaks_inside: int) -> int:
        """Rendered mode helper for tables: start before the internal breaks, end after them."""
        idx = len(self.starts)
        self.starts.append(float(self.page))
        self.page += rendered_breaks_inside
        self.ends.append(float(self.page))
        return idx

    @property
    def end_pos(self) -> float:
        return self.ends[-1] if self.ends else 0.0

    @classmethod
    def text_lines(cls, text_len: int, width_chars: float | None = None) -> float:
        width = max(4.0, width_chars or cls.CHARS_PER_LINE)
        return max(1.0, math.ceil(text_len / width))


def _block_image_height_px(el: etree._Element) -> int:
    total = 0
    for ext in el.iter(f"{{{WP_NS}}}extent"):
        try:
            cy = int(ext.get("cy", "0"))
        except ValueError:
            cy = 0
        if cy > 0:
            total += cy // EMU_PER_PX
    return total


def _longest_monotonic_anchors(anchors: list[tuple[float, int]]) -> list[tuple[float, int]]:
    """Keep the longest subsequence whose positions and pages are both non-decreasing."""
    pts = sorted(anchors, key=lambda a: (a[0], a[1]))
    n = len(pts)
    if n <= 1:
        return pts
    best = [1] * n
    prev = [-1] * n
    for i in range(n):
        for j in range(i):
            if pts[j][1] <= pts[i][1] and best[j] + 1 > best[i]:
                best[i] = best[j] + 1
                prev[i] = j
    k = max(range(n), key=lambda i: best[i])
    chain: list[tuple[float, int]] = []
    while k != -1:
        chain.append(pts[k])
        k = prev[k]
    chain.reverse()
    return chain


def _build_page_mapper(
    anchors: list[tuple[float, int]], end_pos: float, total_pages_hint: int
) -> Callable[[float], int]:
    """Map a raw layout position to a (printed) page number using monotone anchor interpolation."""
    chain = _longest_monotonic_anchors(anchors)
    # Collapse duplicate positions (keep the first page seen at a position)
    dedup: list[tuple[float, int]] = []
    for pos, page in chain:
        if dedup and abs(dedup[-1][0] - pos) < 1e-9:
            continue
        dedup.append((pos, page))
    chain = dedup
    hint = max(0, total_pages_hint)

    if not chain:
        scale = 1.0
        if hint > 1 and end_pos > 0:
            scale = hint / max(end_pos + 1e-6, 1.0) if end_pos >= 1.0 else 1.0
            scale = min(max(scale, 0.25), 4.0)

        def _no_anchor(pos: float) -> int:
            page = int(math.floor(pos * scale + 1e-6)) + 1
            return max(1, min(page, hint) if hint else page)

        return _no_anchor

    positions = [p for p, _ in chain]
    last_pos, last_page = chain[-1]
    tail_slope = 1.0
    if hint > last_page and end_pos > last_pos + 1e-6:
        tail_slope = min(max((hint - last_page) / (end_pos - last_pos), 0.25), 4.0)
    upper = max(hint, last_page)

    def _mapper(pos: float) -> int:
        i = bisect.bisect_right(positions, pos) - 1
        if i < 0:
            first_pos, first_page = chain[0]
            est = first_page - (first_pos - pos)
        elif i >= len(chain) - 1:
            est = last_page + (pos - last_pos) * tail_slope
        else:
            (p0, g0), (p1, g1) = chain[i], chain[i + 1]
            est = g0 + (pos - p0) * (g1 - g0) / (p1 - p0) if p1 > p0 else g0
        page = int(math.floor(est + 1e-6))
        return max(1, min(page, upper))

    return _mapper


def _bookmark_matches_text(toc_title: str, para_text: str) -> bool:
    """Guard against stale TOC bookmarks left on the wrong paragraph after the document was edited."""
    if not toc_title:
        return bool(para_text)
    a, b = _norm_toc_title(toc_title), _norm_toc_title(para_text)
    if not a or not b:
        return False
    if a == b:
        return True
    shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
    return len(shorter) >= 4 and shorter in longer


def _norm_toc_title(title: str) -> str:
    t = re.sub(r"[\s\u3000\xa0]+", "", title)
    t = re.sub(r"^(?:[（(]?[一二三四五六七八九十百]+[)）、.．]|[\d.．、]+|[（(]\d+[)）])", "", t)
    return t.rstrip(".…·．_-—")


def _parse_styles(zf: zipfile.ZipFile) -> dict[str, tuple[str, int | None]]:
    """Return styleId -> (styleName, outlineLvl 0-based or None)."""
    styles_map: dict[str, tuple[str, int | None]] = {}
    if "word/styles.xml" not in zf.namelist():
        return styles_map
    root = etree.fromstring(zf.read("word/styles.xml"))
    raw_styles: dict[str, tuple[str, int | None, str | None]] = {}
    for st in root.findall(f"{{{W_NS}}}style"):
        sid = st.get(f"{{{W_NS}}}styleId")
        if not sid:
            continue
        name_el = st.find(f"{{{W_NS}}}name")
        sname = name_el.get(W_VAL, sid) if name_el is not None else sid
        based_el = st.find(f"{{{W_NS}}}basedOn")
        based_on = based_el.get(W_VAL) if based_el is not None else None
        olvl: int | None = None
        ppr = st.find(f"{{{W_NS}}}pPr")
        if ppr is not None:
            ol_el = ppr.find(f"{{{W_NS}}}outlineLvl")
            if ol_el is not None and ol_el.get(W_VAL, "").isdigit():
                val = int(ol_el.get(W_VAL))
                if 0 <= val <= 8:
                    olvl = val
        if olvl is None:
            m = re.match(r"^heading\s*(\d)$", sname.strip(), re.IGNORECASE)
            if m:
                olvl = int(m.group(1)) - 1
        raw_styles[sid] = (sname, olvl, based_on)

    # Resolve single-hop/multi-hop inheritance for outlineLvl
    for sid, (sname, olvl, based_on) in raw_styles.items():
        cur_olvl = olvl
        visited = {sid}
        parent = based_on
        while cur_olvl is None and parent and parent not in visited and parent in raw_styles:
            visited.add(parent)
            _, p_olvl, parent = raw_styles[parent]
            cur_olvl = p_olvl
        styles_map[sid] = (sname, cur_olvl)
    return styles_map


def _parse_rels(zf: zipfile.ZipFile, rels_path: str = "word/_rels/document.xml.rels") -> dict[str, str]:
    """Return rId -> normalized zip path (e.g. 'word/media/image1.png') for standard images."""
    rels_map: dict[str, str] = {}
    if rels_path not in zf.namelist():
        return rels_map
    root = etree.fromstring(zf.read(rels_path))
    for rel in root.findall(f"{{{REL_NS}}}Relationship"):
        rid = rel.get("Id", "")
        rtype = rel.get("Type", "")
        target = rel.get("Target", "")
        if not rid or not target:
            continue
        # Only track primary image relationships (skipping Office 2010 hdphoto .wdp effect duplicates)
        if rtype.endswith("/image"):
            norm = target.lstrip("/")
            if not norm.startswith("word/"):
                norm = os.path.normpath(os.path.join("word", norm)).replace("\\", "/")
            rels_map[rid] = norm
    return rels_map


def _parse_embedded_rels(
    zf: zipfile.ZipFile, rels_path: str = "word/_rels/document.xml.rels"
) -> dict[str, str]:
    """Return rId -> normalized zip path for embedded OLE objects / Excel packages."""
    emb_map: dict[str, str] = {}
    if rels_path not in zf.namelist():
        return emb_map
    root = etree.fromstring(zf.read(rels_path))
    for rel in root.findall(f"{{{REL_NS}}}Relationship"):
        rid = rel.get("Id", "")
        rtype = rel.get("Type", "")
        target = rel.get("Target", "")
        target_mode = (rel.get("TargetMode") or "").lower()
        if not rid or not target or target_mode == "external":
            continue
        t_low = target.lower()
        if (
            rtype.endswith("/package")
            or rtype.endswith("/oleObject")
            or "embeddings/" in t_low
            or t_low.endswith((".xlsx", ".xlsm", ".xls", ".csv"))
        ):
            norm = target.lstrip("/")
            if not norm.startswith("word/"):
                norm = os.path.normpath(os.path.join("word", norm)).replace("\\", "/")
            emb_map[rid] = norm
    return emb_map


def _read_embedded_blobs(zf: zipfile.ZipFile, embedded_rels: dict[str, str]) -> dict[str, bytes]:
    """Read raw bytes of candidate embedded Excel/OLE files from the .docx ZIP archive."""
    blobs: dict[str, bytes] = {}
    candidate_names = set(embedded_rels.values())
    for name in zf.namelist():
        n_low = name.lower()
        if n_low.startswith("word/embeddings/") or n_low.endswith((".xlsx", ".xlsm", ".xls")):
            candidate_names.add(name)
    names_set = set(zf.namelist())
    for cname in sorted(candidate_names):
        if cname in names_set:
            try:
                blobs[cname] = zf.read(cname)
            except Exception:
                continue
    return blobs


def _extract_embedded_spreadsheets_from_element(
    el: etree._Element,
    embedded_rels: dict[str, str],
    embedded_blobs: dict[str, bytes],
    seen_source_keys: set[str],
    spreadsheets: list[EmbeddedSpreadsheet],
    xls_counter: list[int],
    section_id: str,
    breadcrumb: str,
    context_text: str,
) -> list[str]:
    """Detect any embedded Excel attachment referenced within an XML paragraph or table element."""
    if not embedded_rels or not embedded_blobs:
        return []
    found_ids: list[str] = []
    for node in el.iter():
        rid = node.get(R_ID) or node.get(R_EMBED) or ""
        if not rid or rid not in embedded_rels:
            continue
        zip_target = embedded_rels[rid]
        if zip_target in seen_source_keys or zip_target not in embedded_blobs:
            continue
        raw_bytes = embedded_blobs[zip_target]
        if not is_likely_spreadsheet_bytes(raw_bytes, zip_target):
            continue
        seen_source_keys.add(zip_target)
        xls_counter[0] += 1
        att_id = f"xls_{xls_counter[0]:04d}"
        parsed = parse_excel_bytes(
            raw_bytes=raw_bytes,
            filename=Path(zip_target).name,
            attachment_id=att_id,
            source_key=zip_target,
            section_id=section_id,
            breadcrumb=breadcrumb,
            context_text=context_text,
        )
        spreadsheets.append(parsed)
        found_ids.append(att_id)
    return found_ids


def _parse_app_pages(zf: zipfile.ZipFile) -> int:
    if "docProps/app.xml" not in zf.namelist():
        return 0
    try:
        root = etree.fromstring(zf.read("docProps/app.xml"))
        for el in root:
            if el.tag.endswith("Pages") and el.text and el.text.strip().isdigit():
                return int(el.text.strip())
    except Exception:
        pass
    return 0


def _extract_headers_footers(zf: zipfile.ZipFile) -> list[str]:
    texts: list[str] = []
    seen: set[str] = set()
    for name in sorted(zf.namelist()):
        if re.match(r"^word/(header|footer)\d*\.xml$", name):
            try:
                root = etree.fromstring(zf.read(name))
                for p in root.iter(f"{{{W_NS}}}p"):
                    if _has_ancestor_paragraph(p, root):
                        continue
                    line = _para_text(p)
                    if line and line not in seen and not line.isdigit() and not HF_PAGE_ONLY_RE.match(line):
                        seen.add(line)
                        texts.append(line)
            except Exception:
                continue
    return texts


def _in_mc_fallback(node: etree._Element, stop: etree._Element) -> bool:
    anc = node.getparent()
    while anc is not None and anc is not stop:
        if anc.tag == f"{{{MC_NS}}}Fallback":
            return True
        anc = anc.getparent()
    return False


def _skip_blip_inside_drawing(blip: etree._Element, drawing: etree._Element) -> bool:
    """Return True if blip is a fallback, HDPhoto/SVG layer duplicate, or owned by a nested w:drawing."""
    anc = blip.getparent()
    while anc is not None and anc is not drawing:
        tag = anc.tag
        if tag in (f"{{{MC_NS}}}Fallback", f"{{{W_NS}}}drawing"):
            return True
        if isinstance(tag, str):
            local = tag.rsplit("}", 1)[-1]
            if local in ("imgLayer", "extLst", "blip"):
                return True
        anc = anc.getparent()
    return False


def _extent_for_blip(blip: etree._Element, drawing: etree._Element) -> tuple[int, int]:
    """Resolve pixel (width, height) for a specific blip, preferring its owning shape/pic container."""
    anc = blip.getparent()
    extent: etree._Element | None = None
    while anc is not None and anc is not drawing:
        tag = anc.tag
        if isinstance(tag, str) and tag.rsplit("}", 1)[-1] in ("pic", "wsp"):
            extent = anc.find(f".//{{{A_NS}}}ext")
            if extent is not None:
                break
        anc = anc.getparent()
    if extent is None:
        extent = drawing.find(f".//{{{WP_NS}}}extent")
    if extent is None:
        extent = drawing.find(f".//{{{A_NS}}}ext")
    if extent is None:
        return 0, 0
    try:
        cx = int(extent.get("cx", "0"))
        cy = int(extent.get("cy", "0"))
        w = max(1, cx // EMU_PER_PX) if cx > 0 else 0
        h = max(1, cy // EMU_PER_PX) if cy > 0 else 0
        return w, h
    except ValueError:
        return 0, 0


def _extract_drawings_from_element(
    el: etree._Element,
    rels_map: dict[str, str],
    media_index: dict[str, MediaRef],
    media_counter: list[int],
    section_id: str,
    breadcrumb: str,
    context_text: str,
) -> list[str]:
    found_ids: list[str] = []
    for drawing in el.findall(f".//{{{W_NS}}}drawing"):
        if _in_mc_fallback(drawing, el):
            continue
        # Iterate all primary image blips (supports grouped shapes while skipping mc:Fallback / a14:imgLayer duplicates)
        for blip in drawing.findall(f".//{{{A_NS}}}blip"):
            if _skip_blip_inside_drawing(blip, drawing):
                continue
            rid = blip.get(R_EMBED, "")
            if not rid or rid not in rels_map:
                continue
            zip_target = rels_map[rid]
            ext = os.path.splitext(zip_target)[1].lower() or ".png"
            width_px, height_px = _extent_for_blip(blip, drawing)

            media_counter[0] += 1
            mid = f"img_{media_counter[0]:04d}"
            media_index[mid] = MediaRef(
                media_id=mid,
                rel_id=rid,
                source_key=zip_target,
                ext=ext,
                width_px=width_px,
                height_px=height_px,
                section_id=section_id,
                breadcrumb=breadcrumb,
                context_text=context_text[:120],
            )
            found_ids.append(mid)

    # Legacy VML pictures (w:pict/v:imagedata, common in WPS / older Word files). Skip OLE object previews
    # (w:object icons) and mc:Fallback duplicates of DrawingML content.
    for imgdata in el.iter(f"{{{V_NS}}}imagedata"):
        rid = imgdata.get(R_ID) or imgdata.get(f"{{{R_NS}}}pict") or ""
        if not rid or rid not in rels_map:
            continue
        skip = False
        anc = imgdata.getparent()
        while anc is not None and anc is not el:
            if anc.tag in (f"{{{W_NS}}}object", f"{{{MC_NS}}}Fallback"):
                skip = True
                break
            anc = anc.getparent()
        if skip:
            continue
        zip_target = rels_map[rid]
        ext = os.path.splitext(zip_target)[1].lower() or ".png"
        width_px, height_px = 0, 0
        shape = imgdata.getparent()
        style = shape.get("style", "") if shape is not None else ""
        m_w = re.search(r"width:\s*([\d.]+)pt", style)
        m_h = re.search(r"height:\s*([\d.]+)pt", style)
        if m_w:
            width_px = int(float(m_w.group(1)) * 96 / 72)
        if m_h:
            height_px = int(float(m_h.group(1)) * 96 / 72)
        media_counter[0] += 1
        mid = f"img_{media_counter[0]:04d}"
        media_index[mid] = MediaRef(
            media_id=mid,
            rel_id=rid,
            source_key=zip_target,
            ext=ext,
            width_px=width_px,
            height_px=height_px,
            section_id=section_id,
            breadcrumb=breadcrumb,
            context_text=context_text[:120],
        )
        found_ids.append(mid)
    return found_ids


def _extract_cell_text(
    tc: etree._Element,
    numbering: _NumberingResolver | None = None,
) -> str:
    """Extract cell text preserving row boundaries of any nested tables inside ``tc``."""
    parts: list[str] = []

    def _p_line(p: etree._Element) -> str:
        ptxt = _para_text(p)
        if numbering is not None:
            p_pr = p.find(f"{{{W_NS}}}pPr")
            p_style = None
            if p_pr is not None:
                ps_el = p_pr.find(f"{{{W_NS}}}pStyle")
                p_style = ps_el.get(W_VAL) if ps_el is not None else None
            label = numbering.label_for(p_pr, p_style)
            ptxt = _NumberingResolver.join(label, ptxt)
        return ptxt

    def _walk(container: etree._Element) -> None:
        for ch in container:
            tag = ch.tag
            if tag == _W_P:
                line = _p_line(ch)
                if line:
                    parts.append(line)
            elif tag == _W_TBL:
                nested_rows: list[str] = []
                for ntr in _iter_wrapped(ch, _W_TR):
                    ncells: list[str] = []
                    for ntc in _iter_wrapped(ntr, _W_TC):
                        ntxt = _extract_cell_text(ntc, numbering)
                        if ntxt:
                            ncells.append(ntxt)
                    if ncells:
                        nested_rows.append(" | ".join(ncells))
                if nested_rows:
                    parts.append("；".join(nested_rows))
            elif tag == _W_SDT:
                content = ch.find(_W_SDT_CONTENT)
                if content is not None:
                    _walk(content)
            elif tag == _W_CUSTOM_XML:
                _walk(ch)

    _walk(tc)
    return " / ".join(parts)


def _parse_table(
    tbl_el: etree._Element,
    table_id: str,
    section_id: str,
    breadcrumb: str,
    rels_map: dict[str, str],
    media_index: dict[str, MediaRef],
    media_counter: list[int],
    numbering: _NumberingResolver | None = None,
) -> TableBlock:
    rows_grid: list[list[str]] = []
    md_rows: list[list[tuple[str, int]]] = []  # (text, span_width) for compact non-repeating markdown
    table_media_ids: list[str] = []
    vmerge_memory: dict[int, str] = {}

    for tr in _iter_wrapped(tbl_el, _W_TR):
        row_cells: list[str] = []
        md_cells: list[tuple[str, int]] = []
        col_cursor = 0
        tr_pr = tr.find(f"{{{W_NS}}}trPr")
        grid_before = 0
        if tr_pr is not None:
            gb = tr_pr.find(f"{{{W_NS}}}gridBefore")
            if gb is not None and (gb.get(W_VAL) or "").isdigit():
                grid_before = int(gb.get(W_VAL))
        for _ in range(grid_before):
            row_cells.append("")
            md_cells.append(("", 1))
            col_cursor += 1
        for tc in _iter_wrapped(tr, _W_TC):
            tc_pr = tc.find(f"{{{W_NS}}}tcPr")
            span = 1
            vmerge_state: str | None = None  # None | 'restart' | 'continue'
            if tc_pr is not None:
                gs = tc_pr.find(f"{{{W_NS}}}gridSpan")
                if gs is not None and gs.get(W_VAL, "").isdigit():
                    span = max(1, int(gs.get(W_VAL)))
                vm = tc_pr.find(f"{{{W_NS}}}vMerge")
                if vm is not None:
                    vmerge_state = vm.get(W_VAL, "continue")

            cell_text = _extract_cell_text(tc, numbering)

            # Check images inside cell
            cell_imgs = _extract_drawings_from_element(
                tc,
                rels_map,
                media_index,
                media_counter,
                section_id,
                breadcrumb,
                context_text=cell_text or f"表格 {table_id}",
            )
            if cell_imgs:
                table_media_ids.extend(cell_imgs)
                img_tag = f"[内嵌图片×{len(cell_imgs)}: {','.join(cell_imgs)}]"
                cell_text = f"{cell_text} {img_tag}".strip()

            if vmerge_state == "continue" and not cell_text:
                cell_text = vmerge_memory.get(col_cursor, "")
            else:
                for s_idx in range(span):
                    vmerge_memory[col_cursor + s_idx] = cell_text

            for s_idx in range(span):
                row_cells.append(cell_text)
                md_cells.append((cell_text, span) if s_idx == 0 else ("", 0))
                col_cursor += 1

        if row_cells:
            rows_grid.append(row_cells)
            md_rows.append(md_cells)

    max_cols = max((len(r) for r in rows_grid), default=0)
    for r, mr in zip(rows_grid, md_rows):
        if len(r) < max_cols:
            pad = max_cols - len(r)
            r.extend([""] * pad)
            mr.extend([("", 1)] * pad)

    headers = rows_grid[0] if rows_grid else []
    empty_alerts: list[EmptyCellAlert] = []

    # Detect empty cells in structured tables (skipping tiny 1-row tables, pure layout tables, or filled summary/total rows)
    _summary_prefixes = ("合计", "总计", "小计", "总报价", "项目报价", "大写", "小写")
    if len(rows_grid) >= 2 and max_cols >= 2:
        for r_idx, r in enumerate(rows_grid[1:], start=1):
            non_empty_in_row = [c.strip() for c in r if c.strip()]
            if not non_empty_in_row:
                continue
            if any(non_empty_in_row[0].startswith(p) for p in _summary_prefixes) and len(non_empty_in_row) >= 2:
                continue
            row_ctx = " | ".join(c for c in r[:2] if c)[:60]
            for c_idx, val in enumerate(r):
                hdr = headers[c_idx] if c_idx < len(headers) else f"列{c_idx+1}"
                if not val.strip() and hdr and not any(skip in hdr for skip in ("备注", "说明")):
                    if len(empty_alerts) < 25:
                        empty_alerts.append(
                            EmptyCellAlert(
                                row_idx=r_idx + 1,
                                col_idx=c_idx + 1,
                                col_header=hdr[:30],
                                row_context=row_ctx,
                            )
                        )

    # Render compact Markdown table (avoid duplicating horizontally merged spans; allow wider cap on wide spans)
    md_lines: list[str] = []
    if md_rows and max_cols > 0:
        def _fmt_md_row(cells: list[tuple[str, int]]) -> str:
            escaped: list[str] = []
            for text, sp in cells:
                cap = min(640, 220 * max(1, sp)) if sp >= 2 else 220
                escaped.append(text.replace("|", "｜").replace("\n", " ")[:cap])
            return "| " + " | ".join(escaped) + " |"

        md_lines.append(_fmt_md_row(md_rows[0]))
        md_lines.append("| " + " | ".join(["---"] * max_cols) + " |")
        for mr in md_rows[1:]:
            md_lines.append(_fmt_md_row(mr))

    return TableBlock(
        table_id=table_id,
        section_id=section_id,
        row_count=len(rows_grid),
        col_count=max_cols,
        headers=headers,
        rows=rows_grid,
        markdown="\n".join(md_lines),
        media_ids=table_media_ids,
        empty_cells=empty_alerts,
    )


def _toc_entry_from_paragraph(p: etree._Element) -> tuple[str, str, int] | None:
    """Return (bookmark, title, page) for a field-based TOC line, else None."""
    instr_texts = "".join(it.text or "" for it in p.iter(f"{{{W_NS}}}instrText"))
    for fs in p.iter(f"{{{W_NS}}}fldSimple"):
        instr_texts += " " + (fs.get(f"{{{W_NS}}}instr") or "")
    bm_target = ""
    m_pr = PAGEREF_RE.search(instr_texts)
    if m_pr:
        bm_target = m_pr.group(1)
    else:
        m_hl_field = HYPERLINK_ANCHOR_RE.search(instr_texts)
        if m_hl_field and m_hl_field.group(1).startswith("_Toc"):
            bm_target = m_hl_field.group(1)
        else:
            hl = p.find(f".//{{{W_NS}}}hyperlink")
            hl_anchor = hl.get(f"{{{W_NS}}}anchor", "") if hl is not None else ""
            if hl_anchor.startswith("_Toc"):
                bm_target = hl_anchor
    if not bm_target:
        return None

    raw_joined = _raw_text(p).strip()
    if "\t" in raw_joined:
        head_part, tail_part = raw_joined.rsplit("\t", 1)
    else:
        # Fallback: inspect only final non-empty w:t element
        t_nodes = [t.text.strip() for t in p.iter(_W_T) if t.text and t.text.strip()]
        tail_part = t_nodes[-1] if t_nodes else ""
        head_part = "".join(t_nodes[:-1]) if len(t_nodes) > 1 else ""

    m_page = re.match(r"^(\d{1,4})$", tail_part.strip())
    if not m_page:
        m_page = TRAILING_PAGE_RE.search(tail_part.strip())
        if m_page and not head_part:
            head_part = tail_part.strip()[: m_page.start()]
    if not m_page:
        return None
    page_num = int(m_page.group(1))
    if not 1 <= page_num <= 5000:
        return None
    title_part = _clean_text(head_part).rstrip(".… \t·")
    return bm_target, title_part, page_num


def parse_docx(file_path: str | Path, doc_role: str, doc_id: str) -> DocumentAST:
    """Stream-parse a .docx file into a hierarchical DocumentAST with page anchors."""
    path = Path(file_path)
    file_size = path.stat().st_size

    with zipfile.ZipFile(path, "r") as zf:
        styles_map = _parse_styles(zf)
        style_pbb, style_numbering = _parse_style_para_props(zf)
        numbering = _NumberingResolver.from_zip(zf, style_numbering)
        rels_map = _parse_rels(zf)
        embedded_rels = _parse_embedded_rels(zf)
        embedded_blobs = _read_embedded_blobs(zf, embedded_rels)
        app_pages = _parse_app_pages(zf)
        headers_footers = _extract_headers_footers(zf)

        doc_xml_bytes = zf.read("word/document.xml")
        parser = etree.XMLParser(huge_tree=True, recover=True)
        root = etree.fromstring(doc_xml_bytes, parser=parser)

    body = root.find(f"{{{W_NS}}}body")
    if body is None:
        raise ValueError(f"Invalid .docx file (missing w:body): {path.name}")

    # Pass 1: Extract TOC PAGEREF / HYPERLINK bookmark -> cached page number mapping
    # and check whether the document uses native Word heading outline styles.
    bookmark_to_page: dict[str, int] = {}
    bookmark_title: dict[str, str] = {}
    toc_entries: list[dict[str, Any]] = []
    has_rendered_pb = False
    styled_heading_count = 0

    for p in body.iter(_W_P):
        if not has_rendered_pb and p.find(f".//{{{W_NS}}}lastRenderedPageBreak") is not None:
            has_rendered_pb = True
        entry = _toc_entry_from_paragraph(p)
        if entry:
            bm_target, title_part, page_num = entry
            bookmark_to_page[bm_target] = page_num
            bookmark_title[bm_target] = title_part
            if title_part:
                toc_entries.append({"title": title_part, "page": page_num, "bookmark": bm_target})
        elif styled_heading_count < 2:
            p_pr = p.find(f"{{{W_NS}}}pPr")
            if p_pr is not None:
                ps = p_pr.find(f"{{{W_NS}}}pStyle")
                sid_chk = ps.get(W_VAL) if ps is not None else ""
                sname_chk, s_olvl = styles_map.get(sid_chk or "", ("", None))
                ol_chk = p_pr.find(f"{{{W_NS}}}outlineLvl")
                d_olvl = int(ol_chk.get(W_VAL)) if (ol_chk is not None and (ol_chk.get(W_VAL) or "").isdigit()) else None
                eff = d_olvl if d_olvl is not None else s_olvl
                if eff is not None and eff <= 5 and "toc" not in sname_chk.lower() and not sname_chk.startswith("目录"):
                    styled_heading_count += 1

    has_styled_headings = styled_heading_count >= 2

    # Section-break types in document order (the type of section k+1 decides the break after section k)
    sect_types: list[str] = []
    for sp in body.iter(f"{{{W_NS}}}sectPr"):
        t_el = sp.find(f"{{{W_NS}}}type")
        sect_types.append((t_el.get(W_VAL) if t_el is not None else "nextPage") or "nextPage")
    sect_seen = 0

    # Pass 2: Walk body blocks to construct hierarchical SectionNodes
    sections: list[SectionNode] = []
    media_index: dict[str, MediaRef] = {}
    media_counter = [0]
    embedded_spreadsheets: list[EmbeddedSpreadsheet] = []
    seen_embedded_keys: set[str] = set()
    xls_counter = [0]
    table_counter = 0
    sec_counter = 0

    layout = _PageLayout(rendered=has_rendered_pb)
    anchors: list[tuple[int, int]] = []  # (block_idx, page)
    sec_heading_block: dict[str, int] = {}
    sec_anchor_page: dict[str, int] = {}
    sec_anchor_bm: dict[str, str] = {}
    sec_last_block: dict[str, int] = {}
    sec_para_blocks: dict[str, list[int]] = {}
    table_blocks: dict[str, int] = {}
    media_blocks: dict[str, int] = {}
    xls_blocks: dict[str, int] = {}
    pending_bookmarks: list[str] = []

    # Stack of (level, section_id, title)
    heading_stack: list[tuple[int, str, str]] = []
    cover_lines: list[str] = []

    current_section = SectionNode(
        section_id="sec_0000",
        order_index=0,
        level=0,
        title="封面与前导页",
        breadcrumb="封面与前导页",
        page_start=1,
    )
    sections.append(current_section)
    sec_para_blocks["sec_0000"] = []

    in_toc_zone = False
    toc_zone_hits = 0
    toc_zone_misses = 0
    has_seen_chapter = False

    def _note_media(ids: list[str], block_idx: int) -> None:
        for mid in ids:
            media_blocks[mid] = block_idx

    def _note_xls(ids: list[str], block_idx: int) -> None:
        for xid in ids:
            xls_blocks[xid] = block_idx

    for block in _iter_block_children(body):
        btag = block.tag

        if btag == _W_BOOKMARK_START:
            pending_bookmarks.append(block.get(W_NAME, ""))
            continue

        if btag == _W_P:
            p_pr = block.find(f"{{{W_NS}}}pPr")
            sid: str | None = None
            direct_olvl: int | None = None
            direct_pbb: bool | None = None
            has_sect_break = False
            if p_pr is not None:
                ps = p_pr.find(f"{{{W_NS}}}pStyle")
                if ps is not None:
                    sid = ps.get(W_VAL)
                ol = p_pr.find(f"{{{W_NS}}}outlineLvl")
                if ol is not None and ol.get(W_VAL, "").isdigit():
                    val = int(ol.get(W_VAL))
                    if 0 <= val <= 8:
                        direct_olvl = val
                direct_pbb = _is_on(p_pr.find(f"{{{W_NS}}}pageBreakBefore"))
                has_sect_break = p_pr.find(f"{{{W_NS}}}sectPr") is not None

            raw_txt = _raw_text(block)
            base_txt = _clean_text(raw_txt)
            label = numbering.label_for(p_pr, sid)
            numbered_txt = _NumberingResolver.join(label, base_txt) if (label and base_txt) else base_txt
            txt = numbered_txt

            # --- layout bookkeeping (every paragraph occupies space, even skipped TOC lines) ---
            break_before = bool(direct_pbb if direct_pbb is not None else style_pbb.get(sid or "", False))
            breaks_after = 0
            hard_breaks = block.findall(f".//{{{W_NS}}}br[@{{{W_NS}}}type='page']")
            if hard_breaks:
                first_text = block.find(f".//{{{W_NS}}}t")
                # A hard break placed before any text pushes the whole paragraph to the next page
                if first_text is None or _precedes(hard_breaks[0], first_text, block):
                    break_before = True
                    breaks_after = max(0, len(hard_breaks) - 1)
                else:
                    breaks_after = len(hard_breaks)
            if has_sect_break:
                sect_seen += 1
                next_type = sect_types[sect_seen] if sect_seen < len(sect_types) else "nextPage"
                if next_type != "continuous":
                    breaks_after += 1
            rendered_breaks = 0
            if has_rendered_pb:
                rendered_breaks = len(block.findall(f".//{{{W_NS}}}lastRenderedPageBreak")) + len(hard_breaks)
            img_px = _block_image_height_px(block)
            lines = _PageLayout.text_lines(len(txt)) + img_px / _PageLayout.PX_PER_LINE
            block_idx = layout.add(lines, break_before, breaks_after, rendered_breaks)

            # Bookmark anchors (TOC targets) -> calibration anchors
            bm_names = pending_bookmarks + [bm.get(W_NAME, "") for bm in block.iter(_W_BOOKMARK_START)]
            pending_bookmarks = []
            anchored_page: int | None = None
            anchored_bm = ""
            for bname in bm_names:
                if bname in bookmark_to_page and _bookmark_matches_text(bookmark_title.get(bname, ""), txt):
                    anchored_page = bookmark_to_page[bname]
                    anchored_bm = bname
                    break
            if anchored_page is not None:
                anchors.append((block_idx, anchored_page))

            sname, style_olvl = styles_map.get(sid or "", (sid or "", None))
            eff_olvl = direct_olvl if direct_olvl is not None else style_olvl

            # Skip genuine TOC listing lines from becoming fake body paragraphs.
            # Guard: Word authors frequently leave a TOC/目录 style on ordinary body paragraphs or
            # pasted image paragraphs — never drop paragraphs that contain drawings/embedded objects,
            # and only treat style-only TOC paragraphs as TOC lines when they actually look like TOC rows.
            instr = "".join(it.text or "" for it in block.iter(f"{{{W_NS}}}instrText"))
            for fs in block.iter(f"{{{W_NS}}}fldSimple"):
                instr += " " + (fs.get(f"{{{W_NS}}}instr") or "")
            hl_el = block.find(f".//{{{W_NS}}}hyperlink")
            has_toc_hyperlink = bool(hl_el is not None and (hl_el.get(f"{{{W_NS}}}anchor") or "").startswith("_Toc"))
            m_hl_instr = HYPERLINK_ANCHOR_RE.search(instr)
            has_toc_field = (
                "PAGEREF" in instr
                or "TOC " in instr
                or has_toc_hyperlink
                or bool(m_hl_instr and m_hl_instr.group(1).startswith("_Toc"))
            )
            has_media_or_obj = (
                block.find(f".//{{{W_NS}}}drawing") is not None
                or block.find(f".//{{{V_NS}}}imagedata") is not None
                or block.find(f".//{{{W_NS}}}object") is not None
            )
            has_toc_style = bool(sname and ("toc" in sname.lower() or sname.startswith("目录")))
            looks_like_toc_row = (
                not txt
                or bool(MANUAL_TOC_LINE_RE.match(raw_txt.strip()))
                or bool(re.search(r"(?:\t|[.…·]{2,})\s*\d{1,4}\s*$", raw_txt))
            )
            is_toc_line = not has_media_or_obj and (
                has_toc_field
                or (has_toc_style and (in_toc_zone or looks_like_toc_row))
            )

            if txt.replace(" ", "") == "目录":
                in_toc_zone = True
                toc_zone_hits = 0
                toc_zone_misses = 0
                continue
            if is_toc_line:
                continue
            if in_toc_zone:
                m_manual = MANUAL_TOC_LINE_RE.match(raw_txt.strip()) or MANUAL_TOC_LINE_RE.match(txt)
                if m_manual and eff_olvl is None:
                    toc_zone_hits += 1
                    page_val = int(m_manual.group("page"))
                    title_val = _clean_text(m_manual.group("title")).rstrip(".…·．_-— ")
                    if title_val and 1 <= page_val <= 5000:
                        toc_entries.append({"title": title_val, "page": page_val, "bookmark": ""})
                    continue
                if txt:
                    toc_zone_misses += 1
                if eff_olvl is not None or toc_zone_misses >= (1 if toc_zone_hits else 2):
                    in_toc_zone = False

            # Fallback heuristic heading detection for unstyled tender/response headings
            heuristic_lvl: int | None = None
            if eff_olvl is None and txt and len(txt) <= 72:
                if CN_CHAPTER_RE.match(txt) and not txt.endswith(("。", "；", "：", ":")):
                    heuristic_lvl = 0
                elif CN_H2_RE.match(txt) and (doc_role == "tender" or not has_styled_headings) and not txt.endswith(("。", "；")):
                    heuristic_lvl = 1
                elif not txt.endswith(("。", "；", "：", ":")):
                    if CN_APPENDIX_RE.match(txt) or CN_LOT_RE.match(txt):
                        heuristic_lvl = 1
                    elif not has_styled_headings and len(txt) <= 50:
                        m_dec = CN_DECIMAL_HEAD_RE.match(txt)
                        if m_dec and not txt.endswith(("。", "；", "，", "！", "？")):
                            depth = m_dec.group(1).count(".") + 1
                            heuristic_lvl = min(4, depth)

            final_olvl = eff_olvl if eff_olvl is not None else heuristic_lvl

            # Treat levels 0..5 (H1..H6) with non-empty text as SectionNode boundaries
            if final_olvl is not None and final_olvl <= 5 and txt:
                in_toc_zone = False
                lvl = final_olvl + 1  # 1..6
                # Preserve clean literal title on natively styled headings (keeping auto-number in number_label
                # for backward compatibility), while keeping resolved numbering on unstyled heuristic headings.
                heading_title = base_txt if eff_olvl is not None else numbered_txt

                is_chapter_heading = bool(CN_CHAPTER_RE.match(numbered_txt)) and len(numbered_txt) <= 72
                if is_chapter_heading:
                    has_seen_chapter = True
                    lvl = 1
                elif has_seen_chapter:
                    lvl = max(2, lvl)
                    if doc_role == "tender":
                        if CN_H2_RE.match(numbered_txt):
                            lvl = 2
                        elif CN_LOT_RE.match(numbered_txt):
                            lvl = 3

                while heading_stack and heading_stack[-1][0] >= lvl:
                    heading_stack.pop()
                parent_id = heading_stack[-1][1] if heading_stack else None
                sec_counter += 1
                new_sec_id = f"sec_{sec_counter:04d}"
                heading_stack.append((lvl, new_sec_id, heading_title))
                breadcrumb = " > ".join(item[2] for item in heading_stack)

                current_section = SectionNode(
                    section_id=new_sec_id,
                    order_index=sec_counter,
                    level=lvl,
                    title=heading_title,
                    number_label=label,
                    breadcrumb=breadcrumb,
                    parent_id=parent_id,
                    page_start=None,
                )
                sections.append(current_section)
                sec_heading_block[new_sec_id] = block_idx
                sec_last_block[new_sec_id] = block_idx
                sec_para_blocks[new_sec_id] = []
                if anchored_page is not None:
                    sec_anchor_page[new_sec_id] = anchored_page
                    sec_anchor_bm[new_sec_id] = anchored_bm

                # Heading itself might also contain an inline image/stamp
                imgs = _extract_drawings_from_element(
                    block,
                    rels_map,
                    media_index,
                    media_counter,
                    current_section.section_id,
                    current_section.breadcrumb,
                    context_text=txt,
                )
                if imgs:
                    current_section.media_ids.extend(imgs)
                    _note_media(imgs, block_idx)
                xls_ids = _extract_embedded_spreadsheets_from_element(
                    block,
                    embedded_rels,
                    embedded_blobs,
                    seen_embedded_keys,
                    embedded_spreadsheets,
                    xls_counter,
                    current_section.section_id,
                    current_section.breadcrumb,
                    context_text=txt,
                )
                if xls_ids:
                    current_section.embedded_spreadsheets.extend(xls_ids)
                    _note_xls(xls_ids, block_idx)
                continue

            # Regular body paragraph
            sec_last_block[current_section.section_id] = block_idx
            imgs = _extract_drawings_from_element(
                block,
                rels_map,
                media_index,
                media_counter,
                current_section.section_id,
                current_section.breadcrumb,
                context_text=txt or current_section.title,
            )
            if imgs:
                current_section.media_ids.extend(imgs)
                _note_media(imgs, block_idx)

            prev_para = current_section.paragraphs[-1][:90] if current_section.paragraphs else ""
            xls_ctx = txt or (f"{prev_para} | {current_section.title}" if prev_para else current_section.title)
            xls_ids = _extract_embedded_spreadsheets_from_element(
                block,
                embedded_rels,
                embedded_blobs,
                seen_embedded_keys,
                embedded_spreadsheets,
                xls_counter,
                current_section.section_id,
                current_section.breadcrumb,
                context_text=xls_ctx,
            )
            if xls_ids:
                current_section.embedded_spreadsheets.extend(xls_ids)
                _note_xls(xls_ids, block_idx)

            if txt:
                if current_section.level == 0 and len(cover_lines) < 35:
                    cover_lines.append(txt)
                current_section.paragraphs.append(txt)
                sec_para_blocks[current_section.section_id].append(block_idx)
                current_section.char_count += len(txt)

        elif btag == _W_TBL:
            pending_bookmarks = []
            table_counter += 1
            tid = f"tbl_{table_counter:04d}"
            tbl_block = _parse_table(
                block,
                tid,
                current_section.section_id,
                current_section.breadcrumb,
                rels_map,
                media_index,
                media_counter,
                numbering=numbering,
            )
            if has_rendered_pb:
                row_breaks = 0
                for tr in _iter_wrapped(block, _W_TR):
                    per_cell = [
                        len(tc.findall(f".//{{{W_NS}}}lastRenderedPageBreak"))
                        + len(tc.findall(f".//{{{W_NS}}}br[@{{{W_NS}}}type='page']"))
                        for tc in _iter_wrapped(tr, _W_TC)
                    ]
                    row_breaks += max(per_cell, default=0)
                block_idx = layout.add_rendered_span(row_breaks)
            else:
                tbl_lines = 1.0
                for row in tbl_block.rows:
                    ncols = max(1, len(row))
                    width = _PageLayout.CHARS_PER_LINE / ncols
                    tbl_lines += max((_PageLayout.text_lines(len(c), width) for c in row), default=1.0)
                tbl_lines += _block_image_height_px(block) / _PageLayout.PX_PER_LINE
                block_idx = layout.add(tbl_lines)
            table_blocks[tid] = block_idx
            _note_media(tbl_block.media_ids, block_idx)
            sec_last_block[current_section.section_id] = block_idx
            current_section.tables.append(tbl_block)
            current_section.char_count += len(tbl_block.markdown)

            prev_para_tbl = current_section.paragraphs[-1][:90] if current_section.paragraphs else ""
            tbl_xls_ctx = (
                f"{prev_para_tbl} | {current_section.title}" if prev_para_tbl else current_section.title
            )
            xls_ids = _extract_embedded_spreadsheets_from_element(
                block,
                embedded_rels,
                embedded_blobs,
                seen_embedded_keys,
                embedded_spreadsheets,
                xls_counter,
                current_section.section_id,
                current_section.breadcrumb,
                context_text=tbl_xls_ctx,
            )
            if xls_ids:
                current_section.embedded_spreadsheets.extend(xls_ids)
                _note_xls(xls_ids, block_idx)

    # Sweep any unreferenced embedded Excel files in word/embeddings/ so none are missed
    for zip_target, raw_bytes in sorted(embedded_blobs.items()):
        if zip_target in seen_embedded_keys:
            continue
        if not is_likely_spreadsheet_bytes(raw_bytes, zip_target):
            continue
        seen_embedded_keys.add(zip_target)
        xls_counter[0] += 1
        att_id = f"xls_{xls_counter[0]:04d}"
        anchor_sec = sections[0]
        parsed = parse_excel_bytes(
            raw_bytes=raw_bytes,
            filename=Path(zip_target).name,
            attachment_id=att_id,
            source_key=zip_target,
            section_id=anchor_sec.section_id,
            breadcrumb=anchor_sec.breadcrumb,
            context_text=f"文档内嵌表格附件 ({Path(zip_target).name})",
        )
        embedded_spreadsheets.append(parsed)
        anchor_sec.embedded_spreadsheets.append(att_id)

    # Pass 3: TOC title -> section fallback anchors (bookmark names renamed on save, or manual TOC).
    # Matching walks TOC entries in document order so that repeated titles (e.g. several "社保缴纳证明")
    # can never pull a later section back to an earlier page.
    if toc_entries:
        toc_norm = [_norm_toc_title(e["title"]) for e in toc_entries]
        toc_idx_by_bm = {e["bookmark"]: i for i, e in enumerate(toc_entries) if e.get("bookmark")}
        pointer = 0
        for sec in sections[1:]:
            bm_name = sec_anchor_bm.get(sec.section_id)
            if bm_name is not None:
                j = toc_idx_by_bm.get(bm_name, -1)
                if j >= pointer:
                    pointer = j + 1
                continue
            norm_s = _norm_toc_title(sec.title)
            if not norm_s:
                continue
            for j in range(pointer, min(len(toc_entries), pointer + 60)):
                if toc_norm[j] == norm_s:
                    sec_anchor_page[sec.section_id] = toc_entries[j]["page"]
                    anchors.append((sec_heading_block[sec.section_id], toc_entries[j]["page"]))
                    pointer = j + 1
                    break

    # Pass 4: Page calibration — interpolate every block between monotone anchors
    max_toc_page = max((e["page"] for e in toc_entries), default=0)
    total_pages = max(app_pages, (layout.page + 1) if has_rendered_pb else 0, max_toc_page, 1)
    pos_anchors = [(layout.starts[b], pg) for b, pg in anchors if 0 <= b < len(layout.starts)]
    if has_rendered_pb and not pos_anchors:
        to_page: Callable[[float], int] = lambda pos: int(pos) + 1  # noqa: E731
    else:
        to_page = _build_page_mapper(pos_anchors, layout.end_pos, total_pages)

    def _block_page(idx: int | None, end: bool = False) -> int | None:
        if idx is None or not (0 <= idx < len(layout.starts)):
            return None
        return to_page(layout.ends[idx] if end else layout.starts[idx])

    for i, sec in enumerate(sections):
        if i == 0:
            sec.page_start = 1
        elif sec.section_id in sec_anchor_page:
            sec.page_start = sec_anchor_page[sec.section_id]
        else:
            sec.page_start = _block_page(sec_heading_block.get(sec.section_id)) or 1
            sec.page_estimated = not has_rendered_pb
        sec.paragraph_pages = [
            _block_page(b) or sec.page_start for b in sec_para_blocks.get(sec.section_id, [])
        ]

    # Enforce monotonic section starts (a later heading can never start before an earlier one)
    running = 1
    for sec in sections:
        if (sec.page_start or 1) < running:
            sec.page_start = running
            sec.page_estimated = True
        running = sec.page_start or running
        sec.paragraph_pages = [max(p, sec.page_start or 1) for p in sec.paragraph_pages]

    xls_by_id = {x.attachment_id: x for x in embedded_spreadsheets}
    for i, sec in enumerate(sections):
        next_start: int | None = None
        for j in range(i + 1, len(sections)):
            cand = sections[j].page_start
            if cand is not None and cand >= (sec.page_start or 1):
                next_start = cand
                break
        if next_start is None:
            sec.page_end = max(sec.page_start or 1, total_pages)
        else:
            est_end = _block_page(sec_last_block.get(sec.section_id), end=True) or (sec.page_start or 1)
            sec.page_end = max(sec.page_start or 1, min(est_end, next_start))
        sec.paragraph_pages = [min(p, sec.page_end) for p in sec.paragraph_pages]

        lo, hi = sec.page_start or 1, sec.page_end or (sec.page_start or 1)

        def _clamp(pg: int | None) -> int:
            return max(lo, min(hi, pg or lo))

        for tbl in sec.tables:
            b = table_blocks.get(tbl.table_id)
            t_start, t_end = _clamp(_block_page(b)), _clamp(_block_page(b, end=True))
            tbl.page_hint = f"P{t_start}" if t_start == t_end else f"P{t_start}-P{t_end}"
            for mid in tbl.media_ids:
                if mid in media_index:
                    media_index[mid].page_hint = f"P{t_start}"
        for mid in sec.media_ids:
            if mid in media_index:
                media_index[mid].page_hint = f"P{_clamp(_block_page(media_blocks.get(mid)))}"
        for xid in sec.embedded_spreadsheets:
            if xid in xls_by_id:
                b = xls_blocks.get(xid)
                xls_by_id[xid].page_hint = f"P{_clamp(_block_page(b))}" if b is not None else sec.page_label

    total_chars = sum(s.char_count for s in sections)
    return DocumentAST(
        ast_version=CURRENT_AST_VERSION,
        doc_id=doc_id,
        filename=path.name,
        source_path=str(path.resolve()),
        file_type="docx",
        doc_role=doc_role,  # type: ignore[arg-type]
        file_size_bytes=file_size,
        total_pages=total_pages,
        total_chars=total_chars,
        total_tables=table_counter,
        total_images=len(media_index),
        total_embedded_spreadsheets=len(embedded_spreadsheets),
        cover_lines=cover_lines,
        headers_footers=headers_footers,
        toc_entries=toc_entries,
        sections=sections,
        media_index=media_index,
        embedded_spreadsheets=embedded_spreadsheets,
    )


def _precedes(a: etree._Element, b: etree._Element, scope: etree._Element) -> bool:
    """True if element ``a`` occurs before ``b`` in document order within ``scope``."""
    for el in scope.iter():
        if el is a:
            return True
        if el is b:
            return False
    return False


def extract_docx_media_jpeg(
    docx_path: str | Path,
    doc_id: str,
    media_ref: MediaRef,
    max_side: int = 1280,
    quality: int = 80,
) -> Path | None:
    """Lazily extract a single image from .docx, convert (.png/.tiff/.jpeg) to compressed RGB JPEG, and cache it."""
    ensure_data_dirs()
    out_dir = MEDIA_CACHE_DIR / doc_id
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{media_ref.media_id}_{max_side}.jpg"
    if out_path.exists() and out_path.stat().st_size > 0:
        return out_path

    try:
        with zipfile.ZipFile(docx_path, "r") as zf:
            if media_ref.source_key not in zf.namelist():
                return None
            raw_bytes = zf.read(media_ref.source_key)

        with Image.open(io.BytesIO(raw_bytes)) as im:
            if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
                bg = Image.new("RGB", im.size, (255, 255, 255))
                alpha = im.convert("RGBA")
                bg.paste(alpha, mask=alpha.split()[3])
                rgb = bg
            else:
                rgb = im.convert("RGB")

            w, h = rgb.size
            if max(w, h) > max_side:
                scale = max_side / float(max(w, h))
                rgb = rgb.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.Resampling.LANCZOS)

            rgb.save(out_path, format="JPEG", quality=quality, optimize=True)
        return out_path
    except Exception:
        return None
