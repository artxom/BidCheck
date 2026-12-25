"""Unified Excel (.xlsx / .xlsm / .xls / .csv) & OLE2 embedded workbook parser.

Supports:
1. Standard OOXML workbooks (.xlsx / .xlsm) via openpyxl with merged-cell expansion & percentage formatting.
2. OLE2 Compound File containers (.bin / .xls) embedded inside Word (.docx) files via a zero-dependency
   pure-Python CFB reader:
   - Unwraps `Package` streams (embedded .xlsx inside OLE2)
   - Unwraps `\\x01Ole10Native` streams (Word "Insert Object -> From File" wrappers)
   - Parses `Workbook` / `Book` streams (classic Excel 97-2003 BIFF8 .xls)
3. CSV files with UTF-8-SIG / UTF-8 / GB18030 / GBK auto-decoding.
"""

from __future__ import annotations

import ast
import csv
import io
import math
import re
import struct
import unicodedata
import zipfile
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any

from openpyxl import load_workbook
from openpyxl.utils import column_index_from_string

from backend.parsers.models import (
    EmbeddedSpreadsheet,
    EmbeddedSpreadsheetSheet,
    EmptyCellAlert,
)

OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
ZIP_MAGIC = b"PK\x03\x04"

HEADER_HINT_TOKENS = (
    "序号",
    "编号",
    "名称",
    "项目",
    "指标",
    "分值",
    "分数",
    "评分",
    "权重",
    "标准",
    "细则",
    "单价",
    "总价",
    "合价",
    "报价",
    "金额",
    "数量",
    "单位",
    "规格",
    "型号",
    "品牌",
    "税率",
    "要求",
    "说明",
    "备注",
    "偏离",
    "满足",
    "响应",
    "类别",
    "模块",
    "功能",
    "人员",
    "级别",
)


def _sanitize_filename(raw_name: str, fallback: str = "embedded.xlsx") -> str:
    """Strip both POSIX (/) and Windows (\\) path components so local paths never leak."""
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", "", (raw_name or "").strip())
    if not cleaned:
        return fallback
    parts = [p for p in re.split(r"[\\/]+", cleaned) if p]
    base = parts[-1] if parts else ""
    return base[:160] if base else fallback


def _clean_cell_text(val: Any, number_format: str = "") -> str:
    if val is None:
        return ""
    if isinstance(val, bool):
        return "是" if val else "否"
    if isinstance(val, datetime):
        if val.hour == 0 and val.minute == 0 and val.second == 0:
            return val.strftime("%Y-%m-%d")
        return val.strftime("%Y-%m-%d %H:%M")
    if isinstance(val, date):
        return val.strftime("%Y-%m-%d")
    if isinstance(val, (int, float)):
        if "%" in (number_format or ""):
            pct = val * 100.0
            if abs(pct - round(pct)) < 1e-6:
                return f"{int(round(pct))}%"
            return f"{pct:.2f}".rstrip("0").rstrip(".") + "%"
        if isinstance(val, float):
            if abs(val - round(val)) < 1e-9:
                return str(int(round(val)))
            return f"{val:.4f}".rstrip("0").rstrip(".")
        return str(val)
    text = str(val).replace("\r\n", "\n").replace("\r", "\n")
    lines = [re.sub(r"[ \t\u3000]+", " ", ln).strip() for ln in text.split("\n")]
    lines = [ln for ln in lines if ln]
    return " / ".join(lines)


def _trim_grid(rows: list[list[str]], max_rows: int = 400, max_cols: int = 40) -> list[list[str]]:
    """Trim trailing empty rows and trailing empty columns while capping extreme sheets."""
    if not rows:
        return []
    clipped = [r[:max_cols] for r in rows[:max_rows]]
    # Drop completely empty leading/trailing rows
    while clipped and not any(c.strip() for c in clipped[-1]):
        clipped.pop()
    while clipped and not any(c.strip() for c in clipped[0]):
        clipped.pop(0)
    if not clipped:
        return []

    max_used_col = 0
    for r in clipped:
        for idx, c in enumerate(r):
            if c.strip():
                max_used_col = max(max_used_col, idx + 1)
    if max_used_col == 0:
        return []

    normalized: list[list[str]] = []
    for r in clipped:
        row = r[:max_used_col]
        if len(row) < max_used_col:
            row = row + [""] * (max_used_col - len(row))
        # Skip completely blank separator rows in the middle? Keep up to 1? Better drop fully empty rows.
        if any(c.strip() for c in row):
            normalized.append(row)
    return normalized


def _detect_header_row_idx(rows: list[list[str]]) -> int:
    """Detect the primary column header row index (skipping merged title banners)."""
    if not rows:
        return 0
    if len(rows) == 1:
        return 0

    best_idx = 0
    best_score = -1.0
    col_count = max(len(r) for r in rows)

    for idx, row in enumerate(rows[: min(8, len(rows))]):
        non_empty = [c.strip() for c in row if c.strip()]
        distinct = set(non_empty)
        if not non_empty:
            continue
        # Merged banner row (same value repeated across all columns, or 1 single cell on multi-col sheet)
        if col_count >= 3 and len(distinct) <= 1:
            continue
        # Banner/metadata line with long prose sentence
        avg_len = sum(len(c) for c in non_empty) / max(1, len(non_empty))
        hint_hits = sum(1 for c in distinct if any(tok in c for tok in HEADER_HINT_TOKENS))
        fill_ratio = len(non_empty) / max(1, col_count)
        numeric_only = sum(1 for c in non_empty if re.fullmatch(r"[\d.,%¥￥+-]+", c))

        score = (
            hint_hits * 3.0
            + fill_ratio * 2.5
            + (len(distinct) / max(1, col_count)) * 2.0
            - (numeric_only / max(1, len(non_empty))) * 4.0
            - (1.5 if avg_len > 28 else 0.0)
            - idx * 0.15
        )
        if score > best_score:
            best_score = score
            best_idx = idx

    return best_idx


SUMMARY_ROW_PREFIXES = ("合计", "总计", "小计", "总报价", "项目报价", "大写", "小写", "税后", "含税")
NOTE_ROW_RE = re.compile(r"^(?:注|备注|说明|填报说明|填表说明|特别说明|温馨提示)\s*\d*\s*[:：.．、]")
SECTION_HEADING_RE = re.compile(
    r"^(?:[一二三四五六七八九十]+[、.．]|[(（][一二三四五六七八九十]+[)）]|第[一二三四五六七八九十]+(?:部分|部|类))"
)


_ROW_SEQ_RE = re.compile(r"^[\d一二三四五六七八九十.\-/、()（）]+$")


def classify_summary_row(non_empty_cells: list[str]) -> tuple[bool, bool]:
    """Return `(is_summary_row, has_filled_value)` for a row's non-empty trimmed cells.

    Recognizes summary/total labels in either column 0 ('合计') or column 1 following a sequence
    marker ('2 | 合计'). Used identically by both `excel_parser` and `template_comparator`.
    """
    if not non_empty_cells:
        return False, False
    if any(non_empty_cells[0].startswith(pref) for pref in SUMMARY_ROW_PREFIXES):
        return True, len(non_empty_cells) >= 2
    if (
        len(non_empty_cells) >= 2
        and _ROW_SEQ_RE.fullmatch(non_empty_cells[0])
        and any(non_empty_cells[1].startswith(pref) for pref in SUMMARY_ROW_PREFIXES)
    ):
        return True, len(non_empty_cells) >= 3
    return False, False


def is_note_or_banner_row(row: list[str]) -> bool:
    """True for non-data rows that must never be reported as unfilled cells.

    Covers footnote rows ('注：报价含税' / '填报说明：...'), horizontally merged banner rows expanded
    across (almost) the whole row, and a lone section-heading cell ('一、硬件部分'). A plain item name
    with blank value cells is a genuinely unfilled data row and is NOT treated as a banner.
    """
    non_empty = [c.strip() for c in row if c.strip()]
    if not non_empty:
        return False
    if NOTE_ROW_RE.match(unicodedata.normalize("NFKC", non_empty[0])):
        return True
    if len(row) >= 3 and len(set(non_empty)) == 1:
        label = non_empty[0]
        if re.fullmatch(r"[\d.,%¥￥+-]+", label):
            return False
        if len(non_empty) >= len(row) - 1:
            return True
        return len(non_empty) == 1 and bool(SECTION_HEADING_RE.match(label))
    return False


def detect_effective_headers(rows: list[list[str]]) -> tuple[int, list[str]]:
    """Detect effective header row index and column headers, composing 2-tier merged group headers cleanly.

    Returns `(effective_header_row_idx, headers)` where data rows begin at `effective_header_row_idx + 1`.
    """
    if not rows:
        return 0, []
    h_idx = _detect_header_row_idx(rows)
    base_row = rows[h_idx] if h_idx < len(rows) else rows[0]
    col_count = len(base_row)

    # Check if h_idx + 1 is a 2-tier sub-header row beneath horizontally merged parent group headers
    if h_idx + 1 < len(rows) and col_count >= 3:
        sub_row = rows[h_idx + 1]
        has_horiz_group = any(
            base_row[c].strip() and base_row[c].strip() == base_row[c + 1].strip()
            for c in range(col_count - 1)
        )
        if has_horiz_group:
            # Verify sub-cells under horizontal parent groups have distinct short non-numeric header labels
            sub_non_empty = [c.strip() for c in sub_row if c.strip()]
            sub_numeric = sum(
                1 for c in sub_non_empty if re.fullmatch(r"[\d.,%¥￥+-]+", c)
            )
            sub_avg_len = sum(len(c) for c in sub_non_empty) / max(1, len(sub_non_empty))
            has_split_under_group = False
            for c in range(col_count - 1):
                if base_row[c].strip() and base_row[c].strip() == base_row[c + 1].strip():
                    sc0 = sub_row[c].strip() if c < len(sub_row) else ""
                    sc1 = sub_row[c + 1].strip() if c + 1 < len(sub_row) else ""
                    if sc0 and sc1 and sc0 != sc1:
                        has_split_under_group = True
                        break
            sub_hint_hits = sum(
                1 for c in set(sub_non_empty) if any(tok in c for tok in HEADER_HINT_TOKENS)
            )
            if (
                has_split_under_group
                and sub_numeric == 0
                and sub_avg_len <= 18
                and (sub_hint_hits >= 1 or len(set(sub_non_empty)) >= 2)
            ):
                composed: list[str] = []
                for c in range(col_count):
                    top = base_row[c].strip()
                    bot = sub_row[c].strip() if c < len(sub_row) else ""
                    if top and bot and top != bot:
                        composed.append(f"{top}-{bot}")
                    else:
                        composed.append(bot or top)
                return h_idx + 1, composed

    return h_idx, list(base_row)


def _build_sheet_model(
    sheet_name: str,
    raw_rows: list[list[str]],
    merged_ranges: list[str] | None = None,
) -> EmbeddedSpreadsheetSheet | None:
    rows = _trim_grid(raw_rows)
    if not rows:
        return None
    max_cols = max((len(r) for r in rows), default=0)
    header_row_idx, headers = detect_effective_headers(rows)

    # Detect empty cells below header row (skipping filled summary/total rows)
    empty_alerts: list[EmptyCellAlert] = []
    if len(rows) > header_row_idx + 1 and max_cols >= 2:
        for r_idx in range(header_row_idx + 1, len(rows)):
            r = rows[r_idx]
            non_empty_in_row = [c.strip() for c in r if c.strip()]
            if not non_empty_in_row:
                continue
            if is_note_or_banner_row(r):
                continue
            is_summary, summary_has_val = classify_summary_row(non_empty_in_row)
            if is_summary and summary_has_val:
                continue
            row_ctx = " | ".join(c for c in r[:2] if c.strip())[:60]
            for c_idx, val in enumerate(r):
                hdr = headers[c_idx] if c_idx < len(headers) else f"列{c_idx + 1}"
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

    # Render Markdown table (preserving banner titles above header as notes)
    md_lines: list[str] = []
    # Skip repeating the parent row of a composed 2-tier header as a redundant banner note
    top_banner_end = header_row_idx
    if header_row_idx >= 1 and any("-" in h for h in headers):
        prev_vals = set(c.strip() for c in rows[header_row_idx - 1] if c.strip())
        if prev_vals and all(any(pv in h for h in headers) for pv in prev_vals):
            top_banner_end = header_row_idx - 1

    for pre_idx in range(top_banner_end):
        pre_vals = list(dict.fromkeys(c.strip() for c in rows[pre_idx] if c.strip()))
        if pre_vals:
            md_lines.append(" ".join(pre_vals)[:240])

    def _fmt_row(cells: list[str]) -> str:
        escaped = [c.replace("|", "｜").replace("\n", " ")[:180] for c in cells]
        return "| " + " | ".join(escaped) + " |"

    md_lines.append(_fmt_row(headers))
    md_lines.append("| " + " | ".join(["---"] * max_cols) + " |")
    for r in rows[header_row_idx + 1 :]:
        md_lines.append(_fmt_row(r))

    return EmbeddedSpreadsheetSheet(
        sheet_name=sheet_name,
        row_count=len(rows),
        col_count=max_cols,
        header_row_idx=header_row_idx,
        headers=headers,
        rows=rows,
        merged_ranges=merged_ranges or [],
        markdown="\n".join(md_lines),
        empty_cells=empty_alerts,
    )


_CELL_REF_RE = re.compile(r"\$?([A-Za-z]{1,3})\$?(\d{1,5})")
_FUNC_RANGE_RE = re.compile(
    r"\b(SUM|AVERAGE|AVG|MIN|MAX|ROUND)\s*\(\s*([^()]+?)\s*\)",
    re.IGNORECASE,
)


def _safe_eval_arith(expr: str) -> float | None:
    """Safely evaluate basic arithmetic expressions via AST (no eval)."""
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError:
        return None

    def _visit(node: ast.AST) -> float:
        if isinstance(node, ast.Expression):
            return _visit(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return float(node.value)
        if isinstance(node, ast.UnaryOp):
            val = _visit(node.operand)
            if isinstance(node.op, ast.UAdd):
                return val
            if isinstance(node.op, ast.USub):
                return -val
            raise ValueError("unsupported unary op")
        if isinstance(node, ast.BinOp):
            left = _visit(node.left)
            right = _visit(node.right)
            if isinstance(node.op, ast.Add):
                return left + right
            if isinstance(node.op, ast.Sub):
                return left - right
            if isinstance(node.op, ast.Mult):
                return left * right
            if isinstance(node.op, ast.Div):
                if abs(right) < 1e-12:
                    raise ValueError("div by zero")
                return left / right
            raise ValueError("unsupported binop")
        raise ValueError("unsupported ast node")

    try:
        return _visit(tree)
    except Exception:
        return None


def _resolve_uncached_formulas(
    raw_bytes: bytes,
    sheet_title: str,
    numeric_cells: dict[tuple[int, int], float],
    grid: list[list[str]],
    num_formats: list[list[str]],
    max_r: int,
    max_c: int,
) -> None:
    """Evaluate simple uncached Excel formulas (SUM/AVERAGE/arithmetic) when data_only=True yields None."""
    try:
        wb_f = load_workbook(io.BytesIO(raw_bytes), data_only=False, read_only=False)
    except Exception:
        return

    try:
        if sheet_title not in wb_f.sheetnames:
            return
        ws_f = wb_f[sheet_title]
        formulas: dict[tuple[int, int], str] = {}
        for r_idx in range(1, max_r + 1):
            for c_idx in range(1, max_c + 1):
                if grid[r_idx - 1][c_idx - 1]:
                    continue
                val = ws_f.cell(row=r_idx, column=c_idx).value
                if isinstance(val, str) and val.startswith("="):
                    formulas[(r_idx, c_idx)] = val[1:].strip()

        if not formulas:
            return

        memo: dict[tuple[int, int], float | None] = {}

        def _get_cell_num(r: int, c: int, visiting: set[tuple[int, int]]) -> float | None:
            key = (r, c)
            if key in numeric_cells:
                return numeric_cells[key]
            if key in memo:
                return memo[key]
            if key in formulas and key not in visiting and len(visiting) < 10:
                visiting.add(key)
                res = _eval_formula(formulas[key], visiting)
                visiting.remove(key)
                memo[key] = res
                return res
            return None

        def _expand_arg_values(args_str: str, visiting: set[tuple[int, int]]) -> list[float]:
            vals: list[float] = []
            for part in args_str.split(","):
                p = part.strip()
                if not p:
                    continue
                if ":" in p:
                    sides = p.split(":", 1)
                    m1 = _CELL_REF_RE.fullmatch(sides[0].strip())
                    m2 = _CELL_REF_RE.fullmatch(sides[1].strip())
                    if m1 and m2:
                        c1, r1 = column_index_from_string(m1.group(1)), int(m1.group(2))
                        c2, r2 = column_index_from_string(m2.group(1)), int(m2.group(2))
                        for rr in range(min(r1, r2), min(max(r1, r2), max_r) + 1):
                            for cc in range(min(c1, c2), min(max(c1, c2), max_c) + 1):
                                nv = _get_cell_num(rr, cc, visiting)
                                if nv is not None:
                                    vals.append(nv)
                else:
                    ev = _eval_formula(p, visiting)
                    if ev is not None:
                        vals.append(ev)
            return vals

        def _eval_formula(expr: str, visiting: set[tuple[int, int]]) -> float | None:
            # Skip cross-sheet formulas (containing '!')
            if "!" in expr:
                return None
            work = expr

            # Iteratively resolve SUM / AVERAGE / MIN / MAX calls
            for _ in range(6):
                m = _FUNC_RANGE_RE.search(work)
                if not m:
                    break
                fn = m.group(1).upper()
                if fn == "ROUND":
                    r_parts = [p.strip() for p in m.group(2).split(",")]
                    if len(r_parts) != 2:
                        return None
                    r_val = _eval_formula(r_parts[0], visiting)
                    r_dig = _eval_formula(r_parts[1], visiting)
                    if r_val is None or r_dig is None or not (math.isfinite(r_val) and math.isfinite(r_dig)):
                        return None
                    digits = max(-12, min(12, int(round(r_dig))))
                    # Excel ROUND uses round-half-away-from-zero (not Python's banker's rounding)
                    try:
                        q = Decimal(f"1e{-digits}")
                        agg = float(Decimal(str(r_val)).quantize(q, rounding=ROUND_HALF_UP))
                    except (InvalidOperation, ValueError, OverflowError):
                        return None
                else:
                    vals = _expand_arg_values(m.group(2), visiting)
                    if not vals:
                        agg = 0.0
                    elif fn == "SUM":
                        agg = sum(vals)
                    elif fn in ("AVERAGE", "AVG"):
                        agg = sum(vals) / len(vals)
                    elif fn == "MIN":
                        agg = min(vals)
                    else:
                        agg = max(vals)
                work = work[: m.start()] + repr(agg) + work[m.end() :]

            # Replace percentage literals like 50% -> (50/100.0)
            work = re.sub(r"(\d+(?:\.\d+)?)%", r"(\1/100.0)", work)

            # Replace remaining cell references (e.g. B2, $C$3)
            missing_ref = False

            def _sub_ref(match: re.Match[str]) -> str:
                nonlocal missing_ref
                cc = column_index_from_string(match.group(1))
                rr = int(match.group(2))
                nv = _get_cell_num(rr, cc, visiting)
                if nv is None:
                    missing_ref = True
                    return "0.0"
                return repr(nv)

            work = _CELL_REF_RE.sub(_sub_ref, work)
            if missing_ref:
                return None
            return _safe_eval_arith(work)

        for (r_idx, c_idx), f_expr in formulas.items():
            val = _eval_formula(f_expr, {(r_idx, c_idx)})
            if val is not None:
                numeric_cells[(r_idx, c_idx)] = val
                grid[r_idx - 1][c_idx - 1] = _clean_cell_text(val, num_formats[r_idx - 1][c_idx - 1])
    finally:
        wb_f.close()


def _parse_xlsx_bytes(raw_bytes: bytes) -> list[EmbeddedSpreadsheetSheet]:
    wb = load_workbook(io.BytesIO(raw_bytes), data_only=True, read_only=False)
    sheets: list[EmbeddedSpreadsheetSheet] = []
    try:
        for ws in wb.worksheets:
            # Hidden sheets are typically data-validation lookup lists, not fill-in templates or rubrics
            if ws.sheet_state in ("hidden", "veryHidden"):
                continue
            max_r = min(ws.max_row or 0, 400)
            max_c = min(ws.max_column or 0, 40)
            if max_r == 0 or max_c == 0:
                continue

            grid: list[list[str]] = [[""] * max_c for _ in range(max_r)]
            num_formats: list[list[str]] = [[""] * max_c for _ in range(max_r)]
            numeric_cells: dict[tuple[int, int], float] = {}
            has_empty_cell = False
            for r_idx in range(1, max_r + 1):
                for c_idx in range(1, max_c + 1):
                    cell = ws.cell(row=r_idx, column=c_idx)
                    nfmt = str(cell.number_format or "")
                    num_formats[r_idx - 1][c_idx - 1] = nfmt
                    if isinstance(cell.value, (int, float)) and not isinstance(cell.value, bool):
                        numeric_cells[(r_idx, c_idx)] = float(cell.value)
                    cleaned = _clean_cell_text(cell.value, nfmt)
                    grid[r_idx - 1][c_idx - 1] = cleaned
                    if not cleaned:
                        has_empty_cell = True

            if has_empty_cell:
                _resolve_uncached_formulas(
                    raw_bytes, ws.title, numeric_cells, grid, num_formats, max_r, max_c
                )

            merged_ranges: list[str] = []
            for mrange in ws.merged_cells.ranges:
                merged_ranges.append(str(mrange))
                min_c, min_r, mr_max_c, mr_max_r = mrange.bounds
                if min_r > max_r or min_c > max_c:
                    continue
                top_val = grid[min_r - 1][min_c - 1]
                if not top_val:
                    continue
                for rr in range(min_r, min(mr_max_r, max_r) + 1):
                    for cc in range(min_c, min(mr_max_c, max_c) + 1):
                        if not grid[rr - 1][cc - 1]:
                            grid[rr - 1][cc - 1] = top_val

            sheet_model = _build_sheet_model(ws.title, grid, merged_ranges)
            if sheet_model is not None:
                sheets.append(sheet_model)
    finally:
        wb.close()
    return sheets


def _parse_csv_bytes(raw_bytes: bytes, sheet_name: str = "Sheet1") -> list[EmbeddedSpreadsheetSheet]:
    text: str | None = None
    for enc in ("utf-8-sig", "utf-8", "gb18030", "gbk", "latin-1"):
        try:
            text = raw_bytes.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if not text:
        return []

    # WPS / some exporters write tab- or semicolon-delimited ".csv"; sniff before falling back to comma
    delimiter = ","
    sample = "\n".join(text.splitlines()[:20])
    try:
        delimiter = csv.Sniffer().sniff(sample, delimiters=",\t;").delimiter
    except csv.Error:
        if sample.count("\t") > sample.count(",") and "\t" in sample:
            delimiter = "\t"
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    rows: list[list[str]] = []
    for row in reader:
        rows.append([_clean_cell_text(c) for c in row])
        if len(rows) >= 400:
            break
    sheet = _build_sheet_model(sheet_name, rows)
    return [sheet] if sheet else []


# ---------------------------------------------------------------------------
# Pure-Python OLE2 Compound Binary File (CFB) Reader & BIFF8 (.xls) Parser
# ---------------------------------------------------------------------------


def _extract_ole2_streams(data: bytes) -> dict[str, bytes]:
    """Minimal spec-compliant OLE2 Compound File (CFB) stream extractor."""
    if len(data) < 512 or data[:8] != OLE2_MAGIC:
        return {}

    sector_shift = struct.unpack_from("<H", data, 30)[0]
    mini_sector_shift = struct.unpack_from("<H", data, 32)[0]
    if sector_shift not in (9, 12) or mini_sector_shift > sector_shift:
        return {}
    sec_size = 1 << sector_shift
    mini_sec_size = 1 << mini_sector_shift

    first_dir_sector = struct.unpack_from("<I", data, 48)[0]
    mini_cutoff = struct.unpack_from("<I", data, 56)[0]
    first_minifat_sector = struct.unpack_from("<I", data, 60)[0]
    first_difat_sector = struct.unpack_from("<I", data, 68)[0]
    num_difat_sectors = struct.unpack_from("<I", data, 72)[0]

    ENDOFCHAIN = 0xFFFFFFFE
    FREESECT = 0xFFFFFFFF

    def _read_sector(sec_id: int) -> bytes:
        off = (sec_id + 1) * sec_size
        if off < 0 or off >= len(data):
            return b""
        return data[off : off + sec_size]

    # Collect FAT sector IDs from header DIFAT (109 entries) + chained DIFAT sectors
    fat_sectors: list[int] = []
    for i in range(109):
        sid = struct.unpack_from("<I", data, 76 + i * 4)[0]
        if sid not in (FREESECT, ENDOFCHAIN):
            fat_sectors.append(sid)

    difat_sid = first_difat_sector
    difat_steps = 0
    while difat_sid not in (FREESECT, ENDOFCHAIN) and difat_steps < max(1, num_difat_sectors + 4):
        difat_steps += 1
        buf = _read_sector(difat_sid)
        if len(buf) < sec_size:
            break
        entries_per_sec = sec_size // 4 - 1
        for i in range(entries_per_sec):
            sid = struct.unpack_from("<I", buf, i * 4)[0]
            if sid not in (FREESECT, ENDOFCHAIN):
                fat_sectors.append(sid)
        difat_sid = struct.unpack_from("<I", buf, entries_per_sec * 4)[0]

    # Build FAT table
    fat: list[int] = []
    for fsid in fat_sectors:
        buf = _read_sector(fsid)
        if not buf:
            continue
        cnt = len(buf) // 4
        fat.extend(struct.unpack_from(f"<{cnt}I", buf, 0))

    def _read_chain(start_sid: int, max_len: int | None = None) -> bytes:
        out = bytearray()
        sid = start_sid
        visited: set[int] = set()
        while sid < len(fat) and sid not in (ENDOFCHAIN, FREESECT) and sid not in visited:
            visited.add(sid)
            out.extend(_read_sector(sid))
            if max_len is not None and len(out) >= max_len:
                return bytes(out[:max_len])
            sid = fat[sid]
        return bytes(out[:max_len] if max_len is not None else out)

    # Read directory stream
    dir_bytes = _read_chain(first_dir_sector)
    if not dir_bytes:
        return {}

    entries: list[tuple[str, int, int, int]] = []
    for off in range(0, len(dir_bytes) - 127, 128):
        name_len = struct.unpack_from("<H", dir_bytes, off + 64)[0]
        obj_type = dir_bytes[off + 66]
        if obj_type == 0 or name_len < 2 or name_len > 64:
            continue
        raw_name = dir_bytes[off : off + name_len - 2]
        name = raw_name.decode("utf-16le", errors="ignore")
        start_sec = struct.unpack_from("<I", dir_bytes, off + 116)[0]
        stream_size = struct.unpack_from("<Q", dir_bytes, off + 120)[0]
        if sec_size == 512:
            stream_size &= 0xFFFFFFFF
        entries.append((name, obj_type, start_sec, stream_size))

    # Build MiniFAT & Root Mini-Stream
    minifat: list[int] = []
    if first_minifat_sector not in (ENDOFCHAIN, FREESECT):
        mf_bytes = _read_chain(first_minifat_sector)
        cnt = len(mf_bytes) // 4
        minifat = list(struct.unpack_from(f"<{cnt}I", mf_bytes, 0))

    root_mini_stream = b""
    for name, obj_type, start_sec, stream_size in entries:
        if obj_type == 5:  # Root Entry
            root_mini_stream = _read_chain(start_sec, stream_size)
            break

    def _read_mini_chain(start_sid: int, stream_size: int) -> bytes:
        out = bytearray()
        sid = start_sid
        visited: set[int] = set()
        while sid < len(minifat) and sid not in (ENDOFCHAIN, FREESECT) and sid not in visited:
            visited.add(sid)
            off = sid * mini_sec_size
            out.extend(root_mini_stream[off : off + mini_sec_size])
            if len(out) >= stream_size:
                break
            sid = minifat[sid]
        return bytes(out[:stream_size])

    streams: dict[str, bytes] = {}
    for name, obj_type, start_sec, stream_size in entries:
        if obj_type != 2 or stream_size == 0:  # Stream object only
            continue
        if stream_size < mini_cutoff and root_mini_stream and minifat:
            streams[name] = _read_mini_chain(start_sec, stream_size)
        else:
            streams[name] = _read_chain(start_sec, stream_size)
    return streams


def _is_valid_zip_bytes(raw_bytes: bytes) -> bool:
    if not raw_bytes.startswith(ZIP_MAGIC):
        return False
    try:
        with zipfile.ZipFile(io.BytesIO(raw_bytes), "r") as zf:
            infos = zf.infolist()
            return bool(infos) and min(info.header_offset for info in infos) == 0
    except Exception:
        return False


def _trim_zip_by_eocd(raw_bytes: bytes) -> bytes | None:
    """Trim trailing non-ZIP footer bytes after the ZIP End of Central Directory record."""
    pos = len(raw_bytes)
    while True:
        eocd = raw_bytes.rfind(b"PK\x05\x06", 0, pos)
        if eocd == -1:
            return None
        if eocd + 22 <= len(raw_bytes):
            comment_len = struct.unpack_from("<H", raw_bytes, eocd + 20)[0]
            end = eocd + 22 + comment_len
            if end <= len(raw_bytes):
                trimmed = raw_bytes[:end]
                if _is_valid_zip_bytes(trimmed):
                    return trimmed
        pos = eocd


_KNOWN_NON_SPREADSHEET_EXTS = {
    ".pdf",
    ".txt",
    ".rtf",
    ".doc",
    ".ppt",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".bmp",
    ".eml",
    ".msg",
}


def _unwrap_ole10_native(stream_bytes: bytes) -> tuple[str, bytes] | None:
    """Parse Microsoft \\x01Ole10Native embedded file wrapper -> (original_filename, payload_bytes).

    Validates extracted payload magic against the declared extension and tolerates header-offset
    variations (e.g. WPS Office or legacy Packager) by falling back to magic-byte scanning while
    preserving the sanitized original filename.
    """
    if len(stream_bytes) < 16:
        return None

    parsed_label = ""
    search_start = 4
    try:
        # Format: [4B total_size][2B flags=0x0002][ANSI label\0][ANSI org_path\0][4B flags2][4B temp_len][temp_path\0][4B data_len][data]
        pos = 4  # skip total_size
        flags = struct.unpack_from("<H", stream_bytes, pos)[0]
        if flags == 2:
            pos += 2

            def _read_cstr(start: int) -> tuple[str, int]:
                nul = stream_bytes.find(b"\x00", start)
                if nul == -1:
                    raise ValueError("unterminated string")
                raw = stream_bytes[start:nul]
                for enc in ("utf-8", "gb18030", "latin-1"):
                    try:
                        return raw.decode(enc), nul + 1
                    except UnicodeDecodeError:
                        continue
                return raw.decode("latin-1", errors="ignore"), nul + 1

            label, pos = _read_cstr(pos)
            parsed_label = _sanitize_filename(label, "")
            search_start = pos
            orig_path, pos = _read_cstr(pos)
            if not parsed_label and orig_path:
                parsed_label = _sanitize_filename(orig_path, "")
            search_start = pos

            pos += 4  # flags2
            if pos + 4 <= len(stream_bytes):
                temp_len = struct.unpack_from("<I", stream_bytes, pos)[0]
                pos += 4 + temp_len
                if pos + 4 <= len(stream_bytes):
                    data_len = struct.unpack_from("<I", stream_bytes, pos)[0]
                    pos += 4
                    if 0 < data_len <= len(stream_bytes) - pos:
                        payload = stream_bytes[pos : pos + data_len]
                        label_ext = Path(parsed_label).suffix.lower() if parsed_label else ""
                        is_ole2 = payload.startswith(OLE2_MAGIC) and len(payload) >= 512
                        if label_ext in (".xlsx", ".xlsm", ".docx", ".pptx", ".zip"):
                            magic_ok = _is_valid_zip_bytes(payload)
                        elif label_ext == ".xls":
                            magic_ok = is_ole2 or _is_valid_zip_bytes(payload)
                        elif label_ext == ".csv":
                            magic_ok = b"\x00" not in payload[:512]
                        elif label_ext in _KNOWN_NON_SPREADSHEET_EXTS:
                            magic_ok = True
                        else:
                            # Missing or arbitrary dotted suffix (e.g. "附件1.报价表" / "模板v1.2"): require real magic
                            magic_ok = _is_valid_zip_bytes(payload) or is_ole2

                        if magic_ok:
                            default_ext = ".xls" if is_ole2 else ".xlsx"
                            return _sanitize_filename(parsed_label, f"embedded{default_ext}"), payload
    except Exception:
        pass

    # Offset-tolerant fallback: scan for valid ZIP (.xlsx/.xlsm) or OLE2 (.xls) magic while preserving parsed_label
    label_ext = Path(parsed_label).suffix.lower() if parsed_label else ""
    magic_order = (
        ((OLE2_MAGIC, ".xls"), (ZIP_MAGIC, ".xlsx"))
        if label_ext == ".xls"
        else ((ZIP_MAGIC, ".xlsx"), (OLE2_MAGIC, ".xls"))
    )
    for magic, ext in magic_order:
        scan_ranges = [(search_start, len(stream_bytes))]
        if search_start > 4:
            scan_ranges.append((4, search_start))

        for range_start, range_end in scan_ranges:
            cursor = range_start
            while cursor < range_end:
                idx = stream_bytes.find(magic, cursor, range_end)
                if idx == -1:
                    break
                cursor = idx + 1

                resolved_payload: bytes | None = None
                if idx >= 4:
                    cand_len = struct.unpack_from("<I", stream_bytes, idx - 4)[0]
                    min_len = 512 if magic == OLE2_MAGIC else 32
                    if min_len <= cand_len <= len(stream_bytes) - idx:
                        cand_slice = stream_bytes[idx : idx + cand_len]
                        if magic == OLE2_MAGIC or _is_valid_zip_bytes(cand_slice):
                            resolved_payload = cand_slice

                if resolved_payload is None:
                    tail_slice = stream_bytes[idx:]
                    if magic == OLE2_MAGIC:
                        if len(tail_slice) >= 512:
                            resolved_payload = tail_slice
                    else:
                        if _is_valid_zip_bytes(tail_slice):
                            resolved_payload = tail_slice
                        else:
                            resolved_payload = _trim_zip_by_eocd(tail_slice)

                if resolved_payload is not None:
                    resolved_name = _sanitize_filename(parsed_label, f"embedded{ext}")
                    return resolved_name, resolved_payload
    return None


def _decode_rk(rk_val: int) -> float:
    is_div100 = bool(rk_val & 0x01)
    is_int = bool(rk_val & 0x02)
    if is_int:
        # Signed 30-bit integer (arithmetic right shift by 2)
        signed = struct.unpack("<i", struct.pack("<I", rk_val))[0]
        val: float = float(signed >> 2)
    else:
        raw_double = struct.pack("<II", 0, rk_val & 0xFFFFFFFC)
        val = struct.unpack("<d", raw_double)[0]
    return val / 100.0 if is_div100 else val


def _read_biff8_unicode_str(
    chunks: list[bytes], chunk_idx: int, offset: int, char_count_bytes: int = 2
) -> tuple[str, int, int]:
    """Read a BIFF8 XLUnicodeString potentially spanning CONTINUE chunks."""

    def _ensure(ci: int, off: int, needed: int) -> tuple[int, int]:
        while ci < len(chunks) and off >= len(chunks[ci]):
            off -= len(chunks[ci])
            ci += 1
        return ci, off

    chunk_idx, offset = _ensure(chunk_idx, offset, char_count_bytes)
    if chunk_idx >= len(chunks):
        return "", chunk_idx, offset

    buf = chunks[chunk_idx]
    if char_count_bytes == 1:
        cch = buf[offset]
        offset += 1
    else:
        if offset + 2 > len(buf):
            return "", len(chunks), 0
        cch = struct.unpack_from("<H", buf, offset)[0]
        offset += 2

    if offset >= len(buf):
        chunk_idx += 1
        offset = 0
        if chunk_idx >= len(chunks):
            return "", chunk_idx, offset
        buf = chunks[chunk_idx]

    flags = buf[offset]
    offset += 1
    is_utf16 = bool(flags & 0x01)
    has_ext = bool(flags & 0x04)
    has_rich = bool(flags & 0x08)

    rt_runs = 0
    if has_rich:
        rt_runs = struct.unpack_from("<H", buf, offset)[0]
        offset += 2
    ext_len = 0
    if has_ext:
        ext_len = struct.unpack_from("<I", buf, offset)[0]
        offset += 4

    chars_remaining = cch
    out_parts: list[str] = []
    while chars_remaining > 0 and chunk_idx < len(chunks):
        cur = chunks[chunk_idx]
        avail_bytes = len(cur) - offset
        if avail_bytes <= 0:
            chunk_idx += 1
            offset = 0
            if chunk_idx >= len(chunks):
                break
            cur = chunks[chunk_idx]
            # CONTINUE chunk begins with 1-byte encoding flag for split string
            is_utf16 = bool(cur[0] & 0x01)
            offset = 1
            avail_bytes = len(cur) - offset

        bpc = 2 if is_utf16 else 1
        take_chars = min(chars_remaining, avail_bytes // bpc)
        if take_chars <= 0:
            break
        raw_slice = cur[offset : offset + take_chars * bpc]
        offset += take_chars * bpc
        chars_remaining -= take_chars
        out_parts.append(
            raw_slice.decode("utf-16le", errors="ignore")
            if is_utf16
            else raw_slice.decode("latin-1", errors="ignore")
        )

    # Skip rich-text & phonetic tail bytes (can also span CONTINUE chunks)
    skip_bytes = rt_runs * 4 + ext_len
    while skip_bytes > 0 and chunk_idx < len(chunks):
        avail = len(chunks[chunk_idx]) - offset
        if skip_bytes <= avail:
            offset += skip_bytes
            skip_bytes = 0
        else:
            skip_bytes -= avail
            chunk_idx += 1
            offset = 0

    return "".join(out_parts), chunk_idx, offset


def _parse_xls_biff8(wb_stream: bytes) -> list[EmbeddedSpreadsheetSheet]:
    """Pure-Python BIFF8 Excel 97-2003 Workbook stream parser."""
    if len(wb_stream) < 16:
        return []

    # Parse all records sequentially as (offset, rec_id, payload)
    records: list[tuple[int, int, bytes]] = []
    pos = 0
    while pos + 4 <= len(wb_stream):
        rec_id, rec_len = struct.unpack_from("<HH", wb_stream, pos)
        payload = wb_stream[pos + 4 : pos + 4 + rec_len]
        records.append((pos, rec_id, payload))
        pos += 4 + rec_len
        if rec_id == 0x0000 and rec_len == 0:
            break

    # Pass 1 (Workbook Globals): collect BOUNDSHEET + SST + FORMAT + XF (for percentage formats)
    sheet_defs: list[tuple[int, str]] = []
    sst: list[str] = []
    # Built-in BIFF8 percent format IDs are 9 ("0%") and 10 ("0.00%")
    fmt_strings: dict[int, str] = {9: "0%", 10: "0.00%"}
    xf_num_fmts: list[int] = []

    idx = 0
    while idx < len(records):
        _off, rec_id, payload = records[idx]
        if rec_id == 0x000A:  # EOF of workbook globals
            break
        if rec_id == 0x0085 and len(payload) >= 8:  # BOUNDSHEET
            sheet_off = struct.unpack_from("<I", payload, 0)[0]
            sheet_state = payload[4] & 0x03  # 0=visible, 1=hidden, 2=veryHidden
            sheet_type = payload[5]
            if sheet_state == 0 and sheet_type == 0:  # Visible Worksheet
                name, _, _ = _read_biff8_unicode_str([payload], 0, 6, char_count_bytes=1)
                sheet_defs.append((sheet_off, name or f"Sheet{len(sheet_defs) + 1}"))
        elif rec_id == 0x041E and len(payload) >= 5:  # FORMAT
            fmt_id = struct.unpack_from("<H", payload, 0)[0]
            fmt_str, _, _ = _read_biff8_unicode_str([payload], 0, 2, char_count_bytes=2)
            fmt_strings[fmt_id] = fmt_str
        elif rec_id == 0x00E0 and len(payload) >= 4:  # XF
            fmt_id = struct.unpack_from("<H", payload, 2)[0]
            xf_num_fmts.append(fmt_id)
        elif rec_id == 0x00FC and len(payload) >= 8:  # SST
            unique_cnt = struct.unpack_from("<I", payload, 4)[0]
            chunks = [payload[8:]]
            j = idx + 1
            while j < len(records) and records[j][1] == 0x003C:  # CONTINUE
                chunks.append(records[j][2])
                j += 1
            ci, coff = 0, 0
            for _ in range(min(unique_cnt, 50000)):
                s_val, ci, coff = _read_biff8_unicode_str(chunks, ci, coff, char_count_bytes=2)
                sst.append(s_val)
            idx = j - 1
        idx += 1

    def _xf_format(xf_idx: int) -> str:
        if 0 <= xf_idx < len(xf_num_fmts):
            return fmt_strings.get(xf_num_fmts[xf_idx], "")
        return ""

    # Map offset -> record index for each sheet
    off_to_rec_idx = {off: i for i, (off, _, _) in enumerate(records)}
    sheets: list[EmbeddedSpreadsheetSheet] = []

    for s_off, s_name in sheet_defs:
        start_i = off_to_rec_idx.get(s_off)
        if start_i is None:
            continue
        cells: dict[tuple[int, int], str] = {}
        merged: list[tuple[int, int, int, int]] = []
        last_formula_coord: tuple[int, int] | None = None
        max_r, max_c = 0, 0

        for k in range(start_i, len(records)):
            _, rec_id, payload = records[k]
            if rec_id == 0x000A and k > start_i:  # EOF
                break
            if rec_id == 0x00FD and len(payload) >= 10:  # LABELSST
                r, c, _xf, sst_idx = struct.unpack_from("<HHHI", payload, 0)
                val = sst[sst_idx] if sst_idx < len(sst) else ""
                cells[(r, c)] = _clean_cell_text(val)
                max_r, max_c = max(max_r, r + 1), max(max_c, c + 1)
                last_formula_coord = None
            elif rec_id in (0x0204, 0x00D6) and len(payload) >= 9:  # LABEL / RSTRING
                r, c, _xf = struct.unpack_from("<HHH", payload, 0)
                val, _, _ = _read_biff8_unicode_str([payload], 0, 6, char_count_bytes=2)
                cells[(r, c)] = _clean_cell_text(val)
                max_r, max_c = max(max_r, r + 1), max(max_c, c + 1)
                last_formula_coord = None
            elif rec_id == 0x0203 and len(payload) >= 14:  # NUMBER
                r, c, xf_idx, num = struct.unpack_from("<HHHd", payload, 0)
                cells[(r, c)] = _clean_cell_text(num, _xf_format(xf_idx))
                max_r, max_c = max(max_r, r + 1), max(max_c, c + 1)
                last_formula_coord = None
            elif rec_id == 0x027E and len(payload) >= 10:  # RK
                r, c, xf_idx, rk = struct.unpack_from("<HHHI", payload, 0)
                cells[(r, c)] = _clean_cell_text(_decode_rk(rk), _xf_format(xf_idx))
                max_r, max_c = max(max_r, r + 1), max(max_c, c + 1)
                last_formula_coord = None
            elif rec_id == 0x00BD and len(payload) >= 6:  # MULRK
                r, c_first = struct.unpack_from("<HH", payload, 0)
                c_last = struct.unpack_from("<H", payload, len(payload) - 2)[0]
                off_rk = 4
                for c in range(c_first, c_last + 1):
                    if off_rk + 6 > len(payload) - 2:
                        break
                    xf_idx, rk = struct.unpack_from("<HI", payload, off_rk)
                    off_rk += 6
                    cells[(r, c)] = _clean_cell_text(_decode_rk(rk), _xf_format(xf_idx))
                    max_r, max_c = max(max_r, r + 1), max(max_c, c + 1)
                last_formula_coord = None
            elif rec_id == 0x0006 and len(payload) >= 20:  # FORMULA
                r, c, xf_idx = struct.unpack_from("<HHH", payload, 0)
                res_bytes = payload[6:14]
                if res_bytes[6] == 0xFF and res_bytes[7] == 0xFF:
                    if res_bytes[0] == 0x00:
                        last_formula_coord = (r, c)  # string value follows in STRING record
                    elif res_bytes[0] == 0x01:
                        cells[(r, c)] = "是" if res_bytes[2] else "否"
                        last_formula_coord = None
                    else:
                        last_formula_coord = None
                else:
                    num = struct.unpack("<d", res_bytes)[0]
                    cells[(r, c)] = _clean_cell_text(num, _xf_format(xf_idx))
                    last_formula_coord = None
                max_r, max_c = max(max_r, r + 1), max(max_c, c + 1)
            elif rec_id == 0x0207 and last_formula_coord is not None:  # STRING (cached formula text)
                val, _, _ = _read_biff8_unicode_str([payload], 0, 0, char_count_bytes=2)
                cells[last_formula_coord] = _clean_cell_text(val)
                last_formula_coord = None
            elif rec_id == 0x00E5 and len(payload) >= 10:  # MERGEDCELLS
                cnt = struct.unpack_from("<H", payload, 0)[0]
                for m_i in range(cnt):
                    m_off = 2 + m_i * 8
                    if m_off + 8 > len(payload):
                        break
                    r1, r2, c1, c2 = struct.unpack_from("<HHHH", payload, m_off)
                    merged.append((r1, r2, c1, c2))
            else:
                if rec_id != 0x003C:
                    last_formula_coord = None

        if max_r == 0 or max_c == 0:
            continue
        cap_r, cap_c = min(max_r, 400), min(max_c, 40)
        grid = [[cells.get((r, c), "") for c in range(cap_c)] for r in range(cap_r)]
        merged_labels: list[str] = []
        for r1, r2, c1, c2 in merged:
            merged_labels.append(f"R{r1+1}C{c1+1}:R{r2+1}C{c2+1}")
            if r1 < cap_r and c1 < cap_c:
                top_val = grid[r1][c1]
                if top_val:
                    for rr in range(r1, min(r2 + 1, cap_r)):
                        for cc in range(c1, min(c2 + 1, cap_c)):
                            if not grid[rr][cc]:
                                grid[rr][cc] = top_val

        sheet_model = _build_sheet_model(s_name, grid, merged_labels)
        if sheet_model is not None:
            sheets.append(sheet_model)

    return sheets


def _get_ole_stream(streams: dict[str, bytes], *names: str) -> bytes | None:
    """Case-insensitive lookup into OLE2 CFB streams per MS-CFB spec."""
    lower_map = {k.lower(): v for k, v in streams.items()}
    for nm in names:
        hit = lower_map.get(nm.lower())
        if hit is not None:
            return hit
    return None


def _is_ooxml_excel_zip(raw_bytes: bytes) -> bool:
    if not raw_bytes.startswith(ZIP_MAGIC):
        return False
    try:
        with zipfile.ZipFile(io.BytesIO(raw_bytes), "r") as zf:
            names = set(zf.namelist())
            return "xl/workbook.xml" in names or any(n.startswith("xl/worksheets/") for n in names)
    except Exception:
        return False


def is_likely_spreadsheet_bytes(raw_bytes: bytes, filename: str = "") -> bool:
    """Quickly determine if a binary blob (e.g. from word/embeddings/) is an Excel spreadsheet."""
    ext = Path(_sanitize_filename(filename, "")).suffix.lower() if filename else ""
    if ext in (".xlsx", ".xlsm", ".xls", ".csv"):
        if raw_bytes.startswith(ZIP_MAGIC) and ext in (".xlsx", ".xlsm"):
            return _is_ooxml_excel_zip(raw_bytes)
        return True
    if raw_bytes.startswith(ZIP_MAGIC):
        return _is_ooxml_excel_zip(raw_bytes)
    if raw_bytes.startswith(OLE2_MAGIC):
        streams = _extract_ole2_streams(raw_bytes)
        if _get_ole_stream(streams, "Workbook", "Book") is not None:
            return True
        pkg = _get_ole_stream(streams, "Package")
        if pkg is not None:
            # Inspect actual bytes (NEVER pass a fake .xlsx filename!)
            return is_likely_spreadsheet_bytes(pkg, "")
        ole10 = _get_ole_stream(streams, "\x01Ole10Native")
        if ole10 is not None:
            unwrapped = _unwrap_ole10_native(ole10)
            if unwrapped:
                uname, upayload = unwrapped
                return is_likely_spreadsheet_bytes(upayload, uname)
    return False


def parse_excel_bytes(
    raw_bytes: bytes,
    filename: str,
    attachment_id: str = "xls_0001",
    source_key: str = "",
    section_id: str = "",
    breadcrumb: str = "",
    page_hint: str = "",
    context_text: str = "",
) -> EmbeddedSpreadsheet:
    """Parse raw bytes of .xlsx, .xlsm, .xls, .csv, or OLE2 .bin into an EmbeddedSpreadsheet."""
    resolved_name = _sanitize_filename(filename, f"{attachment_id}.xlsx")
    ext = Path(resolved_name).suffix.lower() or ".xlsx"
    sheets: list[EmbeddedSpreadsheetSheet] = []
    parse_error = ""

    try:
        if raw_bytes.startswith(ZIP_MAGIC) and ext != ".csv":
            if not _is_ooxml_excel_zip(raw_bytes):
                raise ValueError("ZIP 附件并非 Excel 工作簿")
            sheets = _parse_xlsx_bytes(raw_bytes)
            if ext == ".bin":
                ext = ".xlsx"
        elif raw_bytes.startswith(OLE2_MAGIC):
            streams = _extract_ole2_streams(raw_bytes)
            pkg = _get_ole_stream(streams, "Package")
            ole10 = _get_ole_stream(streams, "\x01Ole10Native")
            wb_stream = _get_ole_stream(streams, "Workbook", "Book")

            if pkg is not None:
                if _is_ooxml_excel_zip(pkg):
                    sheets = _parse_xlsx_bytes(pkg)
                    ext = ".xlsx"
                elif pkg.startswith(OLE2_MAGIC):
                    inner_wb = _get_ole_stream(_extract_ole2_streams(pkg), "Workbook", "Book")
                    if not inner_wb:
                        raise ValueError("OLE Package 内嵌文件不含 Excel 工作簿流")
                    sheets = _parse_xls_biff8(inner_wb)
                    ext = ".xls"
                else:
                    raise ValueError("OLE Package 内嵌附件并非 Excel 工作簿")
            elif ole10 is not None:
                unwrapped = _unwrap_ole10_native(ole10)
                if not unwrapped:
                    raise ValueError("未能从 OLE10Native 容器解包内嵌文件")
                inner_name, inner_payload = unwrapped
                inner_name = _sanitize_filename(inner_name, "")
                if inner_name and not inner_name.startswith("embedded."):
                    resolved_name = inner_name
                inner_ext = Path(resolved_name).suffix.lower()
                if inner_payload.startswith(ZIP_MAGIC):
                    if not _is_ooxml_excel_zip(inner_payload):
                        raise ValueError(f"OLE 内嵌 ZIP 并非 Excel 工作簿: {resolved_name}")
                    sheets = _parse_xlsx_bytes(inner_payload)
                    ext = inner_ext if inner_ext in (".xlsx", ".xlsm") else ".xlsx"
                elif inner_payload.startswith(OLE2_MAGIC):
                    inner_streams = _extract_ole2_streams(inner_payload)
                    wb_data = _get_ole_stream(inner_streams, "Workbook", "Book")
                    if not wb_data:
                        raise ValueError("OLE 内嵌文件不包含 Excel Workbook 流")
                    sheets = _parse_xls_biff8(wb_data)
                    ext = ".xls"
                elif inner_ext == ".csv":
                    sheets = _parse_csv_bytes(inner_payload, Path(resolved_name).stem or "Sheet1")
                    ext = ".csv"
                else:
                    raise ValueError(f"OLE 内嵌对象不是受支持的 Excel 文件: {resolved_name}")
            elif wb_stream is not None:
                sheets = _parse_xls_biff8(wb_stream)
                ext = ".xls"
            else:
                raise ValueError("OLE2 附件不含 Excel 工作簿流")
        elif ext == ".csv":
            sheets = _parse_csv_bytes(raw_bytes, Path(resolved_name).stem or "Sheet1")
        else:
            raise ValueError(f"不支持的电子表格格式: {ext}")
    except Exception as exc:
        parse_error = str(exc)[:220]

    return EmbeddedSpreadsheet(
        attachment_id=attachment_id,
        filename=resolved_name,
        source_key=source_key,
        file_ext=ext,
        section_id=section_id,
        breadcrumb=breadcrumb,
        page_hint=page_hint,
        context_text=context_text[:160],
        sheets=sheets,
        parse_error=parse_error,
    )


def parse_excel_file(
    file_path: str | Path,
    attachment_id: str = "xls_0001",
) -> EmbeddedSpreadsheet:
    path = Path(file_path)
    return parse_excel_bytes(
        raw_bytes=path.read_bytes(),
        filename=path.name,
        attachment_id=attachment_id,
        source_key=str(path.resolve()),
    )
