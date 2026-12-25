"""Multi-agent scoring engine: 3-tier scoring rubric acquisition, divided worker scoring, and weighted aggregation."""

from __future__ import annotations

import asyncio
from decimal import Decimal, ROUND_HALF_UP
import re
import time
import unicodedata
from pathlib import Path
from typing import Any, Literal

from backend.db import update_scoring_criterion
from backend.llm.gateway import EVENT_BUS, LLM_GATEWAY
from backend.llm.prompts import (
    SCORING_PLANNER_SYSTEM_PROMPT,
    SCORING_WORKER_SYSTEM_PROMPT,
    VISION_WORKER_SYSTEM_PROMPT,
)
from backend.parsers.excel_parser import detect_effective_headers
from backend.parsers.indexer import (
    SectionRetriever,
    build_lot_excluded_section_ids,
    build_tender_digest,
    extract_lot_codes_from_text,
    extract_media_jpeg,
)
from backend.parsers.models import (
    DeterministicFinding,
    DocumentAST,
    EmbeddedSpreadsheet,
    SectionNode,
)
from backend.schemas import (
    SCORING_DIM_LABELS,
    SCORING_SOURCE_LABELS,
    MatchedSectionRef,
    OverallScoringDimension,
    ScoringCriterionItem,
    ScoringDimensionSummary,
    ScoringPlan,
    ScoringSummary,
)

SCORING_SECTION_HINTS = (
    "评标方法",
    "评标办法",
    "评标标准",
    "评标细则",
    "评分标准",
    "评分办法",
    "评分表",
    "评分细则",
    "评分因素",
    "评定方法",
    "评定标准",
    "评定细则",
    "评审方法",
    "评审标准",
    "评审办法",
    "评审细则",
    "评价标准",
    "磋商评审",
    "磋商评定",
    "综合评分",
    "综合评分法",
    "综合评定",
    "打分标准",
    "打分表",
    "权重",
)
SCORING_VALUE_COL_HINTS = ("分值", "分数", "权重", "满分", "最高分", "配分", "得分", "占比")
SCORING_CRIT_COL_HINTS = ("评分", "评审", "打分", "指标", "标准", "细则", "维度", "评标", "考核", "评价")
TEMPLATE_NON_SCORING_HDRS = ("单价", "合价", "总价", "数量", "税率", "偏离", "规格", "型号")
_POINT_TOKEN_RE = r"\d+(?:\.\d+)?\s*分(?![钟贝秒辨析配割类组布享别支期批级层散离解包标段行部项之公母叉界歧裂担工摊流发成红毫])"
_POINT_RULE_RE = re.compile(
    rf"(?:(?:最高|满分|最多|每项|每个|每份|每提供|每满足|得分|分档|加分|扣分|加|扣|计|得|[一二三四五]档)\s*[^。；;，,、\n]{{0,14}}?{_POINT_TOKEN_RE}"
    rf"|{_POINT_TOKEN_RE}\s*[^。；;，,、\n]{{0,10}}?(?:最高|满分|最多|每项|每个|每份|得分|分档|封顶|为止|计分))"
)

PRICE_HINTS = ("报价", "价格", "投标总价", "竞标报价", "费用", "经济标")
POC_HINTS = ("poc", "现场演示", "系统演示", "实操测试", "原型演示", "答辩", "演示测试")
COMMERCIAL_HINTS = ("商务", "资信", "资质", "业绩", "案例", "信誉", "财务", "证书", "企业实力")
VISION_HINTS = ("资质", "证书", "iso", "cmmi", "案例", "业绩", "合同", "审计", "财报", "营业执照", "软著")


def _infer_dim_type(name: str, extra: str = "") -> Literal["technical", "commercial", "price", "poc", "other"]:
    blob = f"{name} {extra}".lower()
    if any(k in blob for k in POC_HINTS):
        return "poc"
    if any(k in blob for k in PRICE_HINTS) and "技术" not in name:
        return "price"
    if any(k in blob for k in COMMERCIAL_HINTS) and "技术" not in name and "建设方案" not in name:
        return "commercial"
    if any(
        k in blob
        for k in ("技术", "方案", "需求", "实施", "团队", "售后", "运维", "架构", "安全", "功能", "服务", "知识产权", "增值")
    ):
        return "technical"
    return "other"


_RANGE_SEP_RE = r"[-~～—–至到]"


def _norm_num_text(val: str) -> str:
    """Normalize full-width digits / percent / range separators (e.g. '３０％', '０～５分') to ASCII forms."""
    s = unicodedata.normalize("NFKC", val or "").strip()
    return s.replace("〜", "~").replace("－", "-")


def _infer_row_dim_type(
    title: str, category: str = ""
) -> Literal["technical", "commercial", "price", "poc", "other"]:
    """Classify a rubric row: price/POC by the item title first, then the rubric author's explicit
    category grouping (技术/商务), and only then fall back to keyword inference.

    Prevents e.g. a '技术部分 > 类似业绩案例' item from leaking into 商务 because of the word 案例,
    or a '价格及商务部分 > 企业资质' item from being treated as a price criterion.
    """
    t_low = (title or "").lower()
    if any(k in t_low for k in POC_HINTS):
        return "poc"
    if any(k in t_low for k in PRICE_HINTS) and "技术" not in t_low:
        return "price"
    cat = (category or "").lower()
    if cat:
        if any(k in cat for k in POC_HINTS):
            return "poc"
        has_tech_cat = any(k in cat for k in ("技术", "建设方案", "方案", "服务"))
        has_comm_cat = any(k in cat for k in ("商务", "资信", "信誉", "企业实力"))
        if has_tech_cat and not has_comm_cat:
            return "technical"
        if has_comm_cat and not has_tech_cat:
            return "commercial"
        if cat.strip() in ("价格", "报价", "价格部分", "报价部分", "价格分", "报价分", "经济标"):
            return "price"
    title_dt = _infer_dim_type(title)
    if title_dt != "other":
        return title_dt
    return _infer_dim_type(title, category)


def _parse_float(val: Any) -> float | None:
    if isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val)
    if not isinstance(val, str):
        return None
    s = _norm_num_text(val)
    if not s:
        return None
    m_pct = re.search(r"(\d+(?:\.\d+)?)\s*%", s)
    if m_pct:
        return float(m_pct.group(1)) / 100.0
    m_num = re.search(r"(\d+(?:\.\d+)?)", s)
    if m_num:
        return float(m_num.group(1))
    return None


def _parse_awarded_score(val: Any, max_score: float) -> float | None:
    """Parse LLM awarded_score handling numbers, '15分', and percentage strings like '80%'."""
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)):
        return float(val)
    if not isinstance(val, str):
        return None
    s = _norm_num_text(val)
    if not s:
        return None
    m_pct = re.search(r"(\d+(?:\.\d+)?)\s*%", s)
    if m_pct:
        return (float(m_pct.group(1)) / 100.0) * max_score
    # "12/15" or "12 / 15分" -> awarded is the numerator
    m_frac = re.search(r"(-?\d+(?:\.\d+)?)\s*分?\s*/\s*\d+(?:\.\d+)?", s)
    if m_frac:
        return float(m_frac.group(1))
    # "满分15分，得12分" / "最终得分：12.5" -> prefer the number following 得/得分
    m_got = re.search(r"得分?\s*[:：为]?\s*(-?\d+(?:\.\d+)?)", s)
    if m_got:
        return float(m_got.group(1))
    m_num = re.search(r"(-?\d+(?:\.\d+)?)", s)
    if m_num:
        return float(m_num.group(1))
    return None


def _is_tier_range(text: str) -> bool:
    """True for a score-band cell with a non-zero lower bound such as '6.1-9' / '8~10分' (a tier, not a max)."""
    s = _norm_num_text(text)
    m = re.search(rf"(\d+(?:\.\d+)?)\s*分?\s*{_RANGE_SEP_RE}\s*(\d+(?:\.\d+)?)", s)
    return bool(m) and float(m.group(1)) > 0


def _parse_score_number(text: str, allow_zero_range: bool = False) -> float | None:
    """Parse a rubric max-score cell.

    Accepts '10', '10分', '１０分', '满分10分', '最高10分', '本项最多 5 分'; and when
    `allow_zero_range` is set (table contains no tier bands), '0-10' / '0～10分' -> 10.
    Rejects tier bands like '6.1-9' and pure percentages (handled as weights by the caller).
    """
    s = _norm_num_text(text)
    if not s or "%" in s:
        return None
    val: float | None = None
    m_range = re.fullmatch(rf"(\d+(?:\.\d+)?)\s*分?\s*{_RANGE_SEP_RE}\s*(\d+(?:\.\d+)?)\s*分?", s)
    if m_range:
        lo, hi = float(m_range.group(1)), float(m_range.group(2))
        if allow_zero_range and lo == 0 and hi > 0:
            val = hi
        else:
            return None
    elif re.search(rf"\d\s*分?\s*{_RANGE_SEP_RE}\s*\d", s):
        return None
    else:
        m = re.fullmatch(r"\(?\s*(\d+(?:\.\d+)?)\s*分?\s*\)?", s)
        if m:
            val = float(m.group(1))
        else:
            m_cap = re.fullmatch(
                r"\(?\s*(?:本项)?(?:满分|最高|最多|共|计|合计)\s*(?:为|得)?\s*(\d+(?:\.\d+)?)\s*分?\s*\)?",
                s,
            )
            if m_cap:
                val = float(m_cap.group(1))
    if val is not None and 0 < val <= 200:
        return val
    return None


_HEADING_TITLE_RE = re.compile(r"^(?:[一二三四五六七八九十]+[、.．]|[(（][一二三四五六七八九十]+[)）]|第[一二三四五六七八九十]+部分)")


def _drop_category_summary_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Remove category subtotal rows (e.g. '商务部分 | 41分' followed by 5+30+6 child items) that
    would otherwise be double counted as an extra criterion."""
    if len(rows) < 3:
        return rows
    drop: set[int] = set()
    for i, row in enumerate(rows):
        if not row.get("_summary_like"):
            continue
        target = float(row["max_score"])
        acc = 0.0
        for j in range(i + 1, len(rows)):
            if rows[j].get("_summary_like"):
                break
            acc += float(rows[j]["max_score"])
            if abs(acc - target) <= 0.01 and j - i >= 2:
                drop.add(i)
                break
            if acc > target + 0.01:
                break
    return [r for idx, r in enumerate(rows) if idx not in drop]


def format_uploaded_scoring_excel(xls: EmbeddedSpreadsheet, max_chars: int = 24000) -> str:
    """Format an uploaded standalone scoring Excel workbook into structured text for Master Agent."""
    parts: list[str] = [f"文件名称：{xls.filename}（共 {len(xls.sheets)} 个工作表）"]
    for sh in xls.sheets:
        parts.append(
            f"\n### 工作表：{sh.sheet_name} ({sh.row_count}行×{sh.col_count}列)\n{sh.markdown[:9000]}"
        )
    return "\n".join(parts)[:max_chars]


def _extract_rows_from_table_grid(
    headers: list[str],
    rows: list[list[str]],
    header_row_idx: int,
    source_label: str,
) -> list[dict[str, Any]]:
    """Deterministically extract scoring criteria rows from a structured table grid."""
    if not rows or header_row_idx >= len(rows) - 1:
        return []
    hdrs = [h.strip() for h in headers]
    score_col = -1
    weight_col = -1
    title_col = -1
    cat_col = -1
    rule_col = -1

    # Prefer a max-points column (分值/满分/配分) over an evaluator fill-in "得分" column, which is usually blank.
    earned_only_col = -1
    for idx, h in enumerate(hdrs):
        if any(k in h for k in ("分值", "满分", "最高分", "分数", "配分")):
            if score_col == -1:
                score_col = idx
        elif "得分" in h:
            if earned_only_col == -1:
                earned_only_col = idx
        elif "权重" in h or "占比" in h:
            if weight_col == -1:
                weight_col = idx
        elif any(k in h for k in ("评分标准", "评分细则", "评审标准", "评标标准", "打分标准", "打分细则", "标准", "说明", "内容")):
            if rule_col == -1:
                rule_col = idx
        elif any(k in h for k in ("一级指标", "评分大类", "评分维度", "评审维度", "评审类别", "类别", "分类", "维度")):
            if cat_col == -1:
                cat_col = idx
        elif any(k in h for k in ("二级指标", "评分项", "评审项", "评分因素", "评审因素", "子项", "指标名称", "评分项目", "项目")):
            if title_col == -1:
                title_col = idx
        elif idx == 0 and not h:
            if cat_col == -1:
                cat_col = idx

    if score_col == -1 and earned_only_col >= 0:
        score_col = earned_only_col
    if score_col == -1 and weight_col == -1:
        return []

    data_rows = rows[header_row_idx + 1 :]
    # Score-band tables (优 8-10 / 良 5-7.9 / 差 0-4.9) must not turn a '0-x' band into a criterion
    table_has_tier_bands = score_col >= 0 and any(
        _is_tier_range(r[score_col]) for r in data_rows if score_col < len(r)
    )
    # A "分值" column that actually holds percentages (and no separate 权重 column) is a weight column
    if score_col >= 0 and weight_col == -1:
        score_cells = [r[score_col].strip() for r in data_rows if score_col < len(r) and r[score_col].strip()]
        pct_cells = [c for c in score_cells if "%" in _norm_num_text(c)]
        if score_cells and len(pct_cells) * 2 > len(score_cells):
            weight_col = score_col
            score_col = -1
    if title_col == -1:
        reserved = {c for c in (score_col, weight_col, rule_col) if c >= 0}
        if cat_col >= 0 and cat_col not in reserved:
            title_col = cat_col
            cat_col = -1
        else:
            # Pick the nearest non-reserved descriptive column (never weight_col / rule_col / 序号!)
            picked = -1
            for ci in range(len(hdrs)):
                if ci in reserved:
                    continue
                if hdrs[ci] in ("序号", "编号", "No", "NO", "ID"):
                    continue
                picked = ci
                break
            title_col = picked if picked >= 0 else 0

    extracted: list[dict[str, Any]] = []
    last_cat = ""
    last_cat_weight: float | None = None
    for r in data_rows:
        row_joined = " ".join(c.strip() for c in r if c.strip())
        if not row_joined:
            continue
        # Skip repeated header rows (tables split across pages repeat their header row)
        if [c.strip() for c in r] == hdrs:
            continue
        if any(tot in row_joined for tot in ("合计", "总计", "总分")):
            if re.match(r"^(合计|总计|总分)", r[0].strip()) or (
                title_col < len(r) and re.match(r"^(合计|总计|总分)", r[title_col].strip())
            ):
                continue

        raw_cat_val = r[cat_col].strip() if (0 <= cat_col < len(r)) else ""
        raw_title_val = r[title_col].strip() if (0 <= title_col < len(r)) else ""
        cat_val = raw_cat_val or last_cat
        title_val = raw_title_val or cat_val
        if not title_val:
            continue

        explicit_score_val: float | None = None
        if 0 <= score_col < len(r):
            explicit_score_val = _parse_score_number(r[score_col], allow_zero_range=not table_has_tier_bands)
        weight_val: float | None = None
        if 0 <= weight_col < len(r):
            weight_val = _parse_float(r[weight_col])
            if weight_val is not None and weight_val > 1.0 and weight_val <= 100.0:
                weight_val = weight_val / 100.0

        # Forward-fill category & dimension-level weight across unmerged continuation rows,
        # while avoiding propagating weight from a category-only summary row onto its children.
        if raw_cat_val:
            last_cat = raw_cat_val
            if raw_title_val and raw_title_val != raw_cat_val and 0 <= cat_col != title_col:
                last_cat_weight = weight_val
            else:
                last_cat_weight = None
        elif weight_val is None and last_cat_weight is not None and 0 <= cat_col != title_col:
            weight_val = last_cat_weight

        score_val = explicit_score_val
        if score_val is None and weight_val is not None:
            score_val = round(weight_val * 100.0, 2)
        if score_val is None or score_val <= 0:
            continue

        rule_val = r[rule_col].strip() if (0 <= rule_col < len(r)) else ""
        explicit_rule = bool(rule_val) and rule_val not in (raw_cat_val, raw_title_val)
        # Category subtotal rows: no own rule text and the title is just the category / a heading
        summary_like = not explicit_rule and (
            (bool(raw_cat_val) and (not raw_title_val or raw_title_val == raw_cat_val))
            or bool(_HEADING_TITLE_RE.match(title_val))
            or bool(re.search(r"(部分|评价|评分|评审)$", re.sub(r"[（(][^)）]*[)）]\s*$", "", title_val).strip()))
        )
        if not rule_val:
            other_cells = [
                c.strip()
                for ci, c in enumerate(r)
                if ci not in (cat_col, title_col, score_col, weight_col) and c.strip()
            ]
            rule_val = " / ".join(other_cells)

        extracted.append(
            {
                "category": re.sub(r"[（(]\s*\d+(?:\.\d+)?\s*分?\s*[)）]", "", cat_val).strip(),
                "title": re.sub(r"[（(]\s*\d+(?:\.\d+)?\s*分?\s*[)）]", "", title_val).strip()[:40],
                "max_score": score_val,
                "has_explicit_score": explicit_score_val is not None,
                "weight": weight_val,
                "scoring_rules": rule_val[:1200],
                "tender_source": source_label,
                "_summary_like": summary_like,
            }
        )
    extracted = _drop_category_summary_rows(extracted)
    for row in extracted:
        row.pop("_summary_like", None)
    return extracted


def _dedupe_scoring_row_groups(
    groups: list[tuple[str, list[dict[str, Any]]]],
    target_lot: str | None,
) -> list[dict[str, Any]]:
    """Merge per-table rubric rows without double counting.

    1. Multi-lot tenders often repeat an identical rubric table per lot (A/B/C/D标段). Without a locked
       target lot every copy used to be summed (e.g. 400 instead of 100 points); now only the first lot's
       table (plus lot-agnostic tables) is kept. With a target lot, other-lot tables are dropped.
    2. The same rubric pasted both as a Word table and as an embedded Excel (or repeated in an appendix)
       is kept once: a table whose (title, max_score) set is contained in an already kept table is skipped.
    """
    groups = [(lot, rows) for lot, rows in groups if rows]
    if not groups:
        return []
    lot_codes = list(dict.fromkeys(lot for lot, _ in groups if lot))
    tgt = (target_lot or "").strip().upper()
    if tgt:
        kept_lot_groups = [(lot, rows) for lot, rows in groups if not lot or lot == tgt]
        if kept_lot_groups:
            groups = kept_lot_groups
    elif len(lot_codes) >= 2:
        first_lot = lot_codes[0]
        groups = [(lot, rows) for lot, rows in groups if not lot or lot == first_lot]

    def _sig(rows: list[dict[str, Any]]) -> set[tuple[str, float]]:
        return {
            (re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(r.get("title", "")))), round(float(r["max_score"]), 2))
            for r in rows
        }

    kept: list[tuple[str, list[dict[str, Any]], set[tuple[str, float]]]] = []
    for lot, rows in groups:
        sig = _sig(rows)
        if any(sig <= k_sig and (lot == k_lot or not lot or not k_lot) for k_lot, _, k_sig in kept):
            continue
        # A larger table that fully contains a previously kept smaller copy replaces it
        kept = [
            (k_lot, k_rows, k_sig)
            for k_lot, k_rows, k_sig in kept
            if not (k_sig < sig and (lot == k_lot or not lot or not k_lot))
        ]
        kept.append((lot, rows, sig))

    out: list[dict[str, Any]] = []
    for lot, rows, _ in kept:
        for r in rows:
            r["lot_code"] = lot
            out.append(r)
    return out


def extract_tender_scoring_candidates(
    tender_ast: DocumentAST,
    target_lot: str | None = None,
) -> tuple[str, bool, list[dict[str, Any]]]:
    """Extract scoring sections, tables, and embedded scoring Excels from tender_ast (lot-filtered)."""
    excluded_ids = build_lot_excluded_section_ids(tender_ast, target_lot, skip_contract=True)
    tgt_lot_upper = (target_lot or "").strip().upper()

    chunks: list[str] = []
    det_groups: list[tuple[str, list[dict[str, Any]]]] = []  # (lot_code, rows) per source table/sheet
    xls_by_id = {x.attachment_id: x for x in tender_ast.embedded_spreadsheets}

    def _lot_code_of(text: str) -> str:
        found = extract_lot_codes_from_text(text)
        if not found:
            return ""
        if len(found) == 1:
            return found[0]
        # Shared multi-lot section (e.g. "A/B/E标段综合评分表"): tag as target_lot if covered, else lot-agnostic
        return tgt_lot_upper if (tgt_lot_upper and tgt_lot_upper in found) else ""

    for sec in tender_ast.sections:
        if sec.section_id in excluded_ids:
            continue

        sec_matches = any(h in sec.breadcrumb for h in SCORING_SECTION_HINTS)
        table_matches = False
        table_headers_cache: dict[str, tuple[int, list[str]]] = {}
        for tbl in sec.tables:
            h_idx, eff_hdrs = detect_effective_headers(tbl.rows) if tbl.rows else (0, tbl.headers)
            if not eff_hdrs:
                eff_hdrs = tbl.headers
            table_headers_cache[tbl.table_id] = (h_idx, eff_hdrs)
            hdr_blob = " ".join(eff_hdrs)
            if (
                any(k in hdr_blob for k in SCORING_VALUE_COL_HINTS)
                and any(k in hdr_blob for k in SCORING_CRIT_COL_HINTS)
            ):
                table_matches = True
            elif not any(k in hdr_blob for k in TEMPLATE_NON_SCORING_HDRS):
                cell_blob = _norm_num_text(tbl.markdown or " ".join(" ".join(r) for r in tbl.rows))
                if len(_POINT_RULE_RE.findall(cell_blob)) >= 2:
                    table_matches = True

        prose_matches = False
        if not sec_matches and not table_matches and sec.paragraphs:
            para_blob = _norm_num_text("\n".join(sec.paragraphs[:60]))
            if "违约金" not in para_blob and len(_POINT_RULE_RE.findall(para_blob)) >= 2:
                prose_matches = True

        matched_xls_ids: set[str] = set()
        for xid in sec.embedded_spreadsheets:
            xobj = xls_by_id.get(xid)
            if not xobj:
                continue
            xls_meta_blob = f"{xobj.filename} {xobj.context_text} {' '.join(sh.sheet_name for sh in xobj.sheets)}"
            if any(h in xls_meta_blob for h in SCORING_SECTION_HINTS):
                matched_xls_ids.add(xid)
                continue
            for sh in xobj.sheets:
                sh_hdr_blob = " ".join(sh.headers)
                if any(k in sh_hdr_blob for k in TEMPLATE_NON_SCORING_HDRS):
                    continue
                sh_banner_blob = " ".join(
                    c.strip()
                    for r in sh.rows[: sh.header_row_idx]
                    for c in r
                    if c.strip()
                )
                sh_cell_blob = _norm_num_text(sh.markdown or " ".join(" ".join(r) for r in sh.rows[:40]))
                if (
                    any(h in sh_banner_blob for h in SCORING_SECTION_HINTS)
                    or (
                        any(k in sh_hdr_blob for k in SCORING_VALUE_COL_HINTS)
                        and any(k in sh_hdr_blob for k in SCORING_CRIT_COL_HINTS)
                    )
                    or len(_POINT_RULE_RE.findall(sh_cell_blob)) >= 2
                ):
                    matched_xls_ids.add(xid)
                    break

        xls_matches = bool(matched_xls_ids)
        if not (sec_matches or table_matches or prose_matches or xls_matches):
            continue

        sec_lines = [f"\n### [{sec.section_id} | {sec.page_label}] {sec.breadcrumb}"]
        if sec.paragraphs:
            sec_lines.append("\n".join(sec.paragraphs)[:4000])
        for tbl in sec.tables:
            sec_lines.append(f"\n[表格 {tbl.table_id} ({tbl.row_count}行×{tbl.col_count}列)]:\n{tbl.markdown[:9000]}")
            t_h_idx, t_eff_hdrs = table_headers_cache.get(tbl.table_id, (0, tbl.headers))
            rows_found = _extract_rows_from_table_grid(
                t_eff_hdrs, tbl.rows, t_h_idx, f"{sec.title[:22]} ({sec.page_label})"
            )
            if rows_found:
                det_groups.append((_lot_code_of(sec.breadcrumb), rows_found))
        for xid in sec.embedded_spreadsheets:
            if not sec_matches and xid not in matched_xls_ids:
                continue
            xobj = xls_by_id.get(xid)
            if xobj:
                for sh in xobj.sheets[:6]:
                    if not sec_matches and any(k in " ".join(sh.headers) for k in TEMPLATE_NON_SCORING_HDRS):
                        continue
                    sec_lines.append(
                        f"\n[内嵌评分Excel {xobj.filename} / {sh.sheet_name}]:\n{sh.markdown[:7000]}"
                    )
                    rows_found = _extract_rows_from_table_grid(
                        sh.headers, sh.rows, sh.header_row_idx, f"{xobj.filename}/{sh.sheet_name}"
                    )
                    if rows_found:
                        det_groups.append(
                            (_lot_code_of(f"{sec.breadcrumb} {xobj.filename} {sh.sheet_name}"), rows_found)
                        )
        chunks.append("\n".join(sec_lines))

    det_rows = _dedupe_scoring_row_groups(det_groups, target_lot)

    formatted = "\n".join(chunks)[:26000]
    norm_formatted = _norm_num_text(formatted)
    has_explicit = bool(det_rows) or bool(
        formatted
        and (
            (
                re.search(r"(分值|权重|评分|评审|评定|评标|评价|打分|满分|最高|每项|分档)", norm_formatted)
                and re.search(_POINT_TOKEN_RE + r"|\d+(?:\.\d+)?\s*%", norm_formatted)
            )
            or len(_POINT_RULE_RE.findall(norm_formatted)) >= 2
        )
    )
    return formatted, has_explicit, det_rows


def _build_plan_from_det_rows(
    det_rows: list[dict[str, Any]],
    source: Literal["uploaded_excel", "tender_extracted"],
    source_note: str,
) -> ScoringPlan:
    """Convert deterministically extracted scoring rows into a clean dual-table ScoringPlan.

    Preserves explicit fractional weights (0 < weight < 1.0) without double-weighting,
    supporting raw-100 weighted tables, weight-only tables, already-weighted tables,
    merged dimension-level weight tables, and direct-points tables.
    """
    dim_buckets: dict[str, list[dict[str, Any]]] = {
        "technical": [],
        "commercial": [],
        "price": [],
        "poc": [],
        "other": [],
    }
    for row in det_rows:
        dtype = _infer_row_dim_type(row["title"], row.get("category", ""))
        dim_buckets[dtype].append(row)

    dimensions: list[OverallScoringDimension] = []
    criteria: list[ScoringCriterionItem] = []
    tech_idx = 0
    other_idx = 0

    dim_order: list[tuple[Literal["technical", "commercial", "price", "poc", "other"], str, str]] = [
        ("technical", "DIM-TECH", "技术评分"),
        ("commercial", "DIM-COMM", "商务资信"),
        ("price", "DIM-PRICE", "报价评分"),
        ("poc", "DIM-POC", "POC 演示"),
        ("other", "DIM-OTHER", "其他评分"),
    ]

    def _has_frac_wt(row: dict[str, Any]) -> bool:
        wt = row.get("weight")
        return wt is not None and 0.0 < float(wt) < 1.0

    wt_rows = [r for r in det_rows if _has_frac_wt(r)]
    use_merged_dim_weights = False
    merged_bucket_already_weighted = False
    rows_already_weighted = False
    preserve_explicit_direct_points = False

    if wt_rows:
        naive_wt_sum = sum(float(r["weight"]) for r in wt_rows)
        per_bucket_single_wt: dict[str, float] = {}
        has_multi_row_merged_wt = False
        for dtype, _, _ in dim_order:
            b = dim_buckets[dtype]
            if not b:
                continue
            b_wts = [round(float(r["weight"]), 4) for r in b if _has_frac_wt(r)]
            if b_wts and len(b_wts) == len(b) and len(set(b_wts)) == 1:
                per_bucket_single_wt[dtype] = b_wts[0]
                if len(b) >= 2:
                    has_multi_row_merged_wt = True

        distinct_wt_sum = sum(per_bucket_single_wt.values())
        if (
            has_multi_row_merged_wt
            and naive_wt_sum > 1.15
            and 0.0 < distinct_wt_sum <= 1.15
        ):
            use_merged_dim_weights = True
            bucket_raw_sums = [
                sum(float(r["max_score"]) for r in dim_buckets[dt])
                for dt in per_bucket_single_wt
            ]
            merged_bucket_already_weighted = (
                85.0 <= sum(bucket_raw_sums) <= 115.0
                and all(
                    abs(sum(float(r["max_score"]) for r in dim_buckets[dt]) - w_b * 100.0) <= 3.0
                    for dt, w_b in per_bucket_single_wt.items()
                )
            )
        else:
            sum_wt = naive_wt_sum
            sum_sc = sum(float(r["max_score"]) for r in wt_rows)
            no_explicit_scores = all(not r.get("has_explicit_score", True) for r in wt_rows)
            scores_match_weighted_100 = (
                0.85 <= sum_wt <= 1.15
                and 85.0 <= sum_sc <= 115.0
                and all(abs(float(r["max_score"]) - float(r["weight"]) * 100.0) <= 3.0 for r in wt_rows)
            )
            rows_already_weighted = no_explicit_scores or scores_match_weighted_100
            # When detailed sub-criteria already specify direct points (e.g. 35/35%, 25/25%, 20/20%, 20/20%),
            # keep those exact point scales so worker LLMs don't clash with scoring_rules text ("得30-35分").
            has_sub_criteria = any(len(b) >= 2 for b in dim_buckets.values())
            preserve_explicit_direct_points = (
                scores_match_weighted_100 and not no_explicit_scores and has_sub_criteria
            )

    for dtype, dim_id, dim_name in dim_order:
        bucket = dim_buckets[dtype]
        if not bucket:
            continue

        # Pair each emitted criterion row with its resolved max_score
        crit_rows_with_scores: list[tuple[dict[str, Any], float]] = []
        raw_sum = round(sum(float(r["max_score"]) for r in bucket), 2)

        if not wt_rows or preserve_explicit_direct_points:
            dim_raw = raw_sum
            dim_weight = 1.0
            dim_w_max = raw_sum
            crit_rows_with_scores = [(r, round(float(r["max_score"]), 2)) for r in bucket]
        elif use_merged_dim_weights and all(_has_frac_wt(r) for r in bucket):
            w_b = round(float(bucket[0]["weight"]), 4)
            if merged_bucket_already_weighted:
                if len(bucket) == 1:
                    dim_w_max = raw_sum
                    dim_raw = round(dim_w_max / w_b, 2)
                    dim_weight = w_b
                    crit_rows_with_scores = [(bucket[0], dim_raw)]
                else:
                    dim_raw = raw_sum
                    dim_w_max = raw_sum
                    dim_weight = 1.0
                    crit_rows_with_scores = [(r, round(float(r["max_score"]), 2)) for r in bucket]
            elif len(bucket) == 1 and not bucket[0].get("has_explicit_score", True):
                dim_w_max = round(w_b * 100.0, 2)
                dim_raw = 100.0
                dim_weight = w_b
                crit_rows_with_scores = [(bucket[0], dim_raw)]
            else:
                dim_raw = raw_sum
                dim_weight = w_b
                dim_w_max = round(dim_raw * dim_weight, 2)
                crit_rows_with_scores = [(r, round(float(r["max_score"]), 2)) for r in bucket]
        else:
            b_wt_items = [r for r in bucket if _has_frac_wt(r)]
            b_unwt_items = [r for r in bucket if not _has_frac_wt(r)]

            if len(b_wt_items) == 1 and len(b_unwt_items) >= 2:
                # 1 summary weighted row + N detailed child rows in the same dimension (prevent double-counting)
                sum_row = b_wt_items[0]
                wt = round(float(sum_row["weight"]), 4)
                cell_sc = float(sum_row["max_score"])
                dim_w_max = round(cell_sc, 2) if rows_already_weighted else round(cell_sc * wt, 2)
                dim_raw = round(sum(float(r["max_score"]) for r in b_unwt_items), 2)
                if dim_raw > 0 and abs(dim_w_max - dim_raw) > 0.5:
                    dim_weight = round(dim_w_max / dim_raw, 4)
                else:
                    dim_w_max = dim_raw
                    dim_weight = 1.0
                crit_rows_with_scores = [(r, round(float(r["max_score"]), 2)) for r in b_unwt_items]
            else:
                row_specs: list[tuple[dict[str, Any], float, float, float]] = []
                for r in bucket:
                    if _has_frac_wt(r):
                        wt = round(float(r["weight"]), 4)
                        cell_sc = float(r["max_score"])
                        if rows_already_weighted:
                            r_w_max = round(cell_sc, 2)
                            r_raw = round(r_w_max / wt, 2)
                        else:
                            r_raw = round(cell_sc, 2)
                            r_w_max = round(r_raw * wt, 2)
                        row_specs.append((r, r_raw, r_w_max, wt))
                    else:
                        sc = round(float(r["max_score"]), 2)
                        row_specs.append((r, sc, sc, 1.0))

                if len(row_specs) == 1:
                    r0, dim_raw, dim_w_max, dim_weight = row_specs[0]
                    crit_rows_with_scores = [(r0, dim_raw)]
                else:
                    bucket_w_max = round(sum(rw for _, _, rw, _ in row_specs), 2)
                    all_frac = all(_has_frac_wt(r) for r in bucket)
                    bucket_wt_sum = round(sum(wt for _, _, _, wt in row_specs), 4) if all_frac else 1.0
                    if all_frac and 0.01 <= bucket_wt_sum < 0.999 and bucket_w_max > 0:
                        dim_weight = bucket_wt_sum
                        dim_w_max = bucket_w_max
                        dim_raw = round(bucket_w_max / bucket_wt_sum, 2)
                        rem = dim_raw
                        for idx_r, (r_obj, _rr, rw, _wt) in enumerate(row_specs):
                            if idx_r == len(row_specs) - 1:
                                alloc = round(max(0.1, rem), 2)
                            else:
                                alloc = round(dim_raw * (rw / bucket_w_max), 2)
                                rem = round(rem - alloc, 2)
                            crit_rows_with_scores.append((r_obj, alloc))
                    else:
                        dim_raw = bucket_w_max
                        dim_w_max = bucket_w_max
                        dim_weight = 1.0
                        crit_rows_with_scores = [(r_obj, round(rw, 2)) for r_obj, _, rw, _ in row_specs]

        is_dim_weighted = 0.01 <= dim_weight < 0.999 and abs(dim_raw - dim_w_max) > 0.5
        dim_desc = (
            f"共 {len(crit_rows_with_scores)} 项，原始满分 {dim_raw:g} 分 × {int(round(dim_weight * 100))}% = {dim_w_max:g} 分"
            if is_dim_weighted
            else f"共 {len(crit_rows_with_scores)} 项，合计 {dim_w_max:g} 分"
        )
        dimensions.append(
            OverallScoringDimension(
                dim_id=dim_id,
                name=dim_name,
                dim_type=dtype,
                raw_max_score=dim_raw,
                weight=dim_weight,
                weighted_max_score=dim_w_max,
                description=dim_desc,
                evaluable_from_bid=dtype not in ("price", "poc"),
                linked_table="technical" if dtype == "technical" else "overall",
            )
        )
        for r, crit_max_score in crit_rows_with_scores:
            if dtype == "technical":
                tech_idx += 1
                cid = f"SC-T{tech_idx:02d}"
                tbl_type: Literal["technical", "overall"] = "technical"
            else:
                other_idx += 1
                cid = f"SC-O{other_idx:02d}"
                tbl_type = "overall"
            title = r["title"]
            rules = r.get("scoring_rules", "")
            req_vis = any(k in f"{title} {rules}".lower() for k in VISION_HINTS) and dtype == "commercial"
            kws = [w for w in re.split(r"[\s、，,：:（）()]+", title) if len(w) >= 2][:5]
            criteria.append(
                ScoringCriterionItem(
                    criterion_id=cid,
                    order_index=len(criteria),
                    table_type=tbl_type,
                    dimension_id=dim_id,
                    dim_type=dtype,
                    category=r.get("category") or dim_name,
                    title=title,
                    max_score=round(crit_max_score, 2),
                    scoring_rules=rules or f"对照招标要求评估「{title}」响应质量与完整性。",
                    tender_source=r.get("tender_source", source_note),
                    search_keywords=kws or [title],
                    requires_vision=req_vis,
                    evaluable_from_bid=dtype not in ("price", "poc"),
                )
            )

    is_weighted = any(
        0.01 <= d.weight < 0.999 and abs(d.raw_max_score - d.weighted_max_score) > 0.5
        for d in dimensions
    )
    total_max = round(sum(d.weighted_max_score for d in dimensions), 2) or 100.0
    tech_max = round(sum(c.max_score for c in criteria if c.table_type == "technical"), 2)
    return ScoringPlan(
        source=source,
        source_label=SCORING_SOURCE_LABELS[source],
        source_note=source_note,
        scoring_mode="weighted" if is_weighted else "direct_points",
        total_max_score=total_max,
        technical_max_score=tech_max,
        overall_dimensions=dimensions,
        criteria=criteria,
    )


def _build_industry_convention_plan(tender_ast: DocumentAST) -> ScoringPlan:
    """Industry-convention weighted dual-table scoring plan when tender lacks an explicit scoring rubric."""
    proj_name = tender_ast.metadata.get("project_name") or tender_ast.filename
    source_note = f"招标文件未明确评分表，已结合《{proj_name[:20]}》按政企信息化招标惯例构思加权评分体系"
    dimensions = [
        OverallScoringDimension(
            dim_id="DIM-TECH",
            name="技术评分",
            dim_type="technical",
            raw_max_score=100.0,
            weight=0.50,
            weighted_max_score=50.0,
            description="依据技术评分表（满分100分）按 50% 权重折算计入总分",
            evaluable_from_bid=True,
            linked_table="technical",
        ),
        OverallScoringDimension(
            dim_id="DIM-PRICE",
            name="报价评分",
            dim_type="price",
            raw_max_score=100.0,
            weight=0.25,
            weighted_max_score=25.0,
            description="按低价优先/基准价法（满分100分）× 25% 权重折算",
            evaluable_from_bid=False,
            linked_table="overall",
        ),
        OverallScoringDimension(
            dim_id="DIM-COMM",
            name="商务资信",
            dim_type="commercial",
            raw_max_score=100.0,
            weight=0.15,
            weighted_max_score=15.0,
            description="综合评估企业资质认证与同类项目实施业绩（满分100分 × 15%）",
            evaluable_from_bid=True,
            linked_table="overall",
        ),
        OverallScoringDimension(
            dim_id="DIM-POC",
            name="POC 演示",
            dim_type="poc",
            raw_max_score=100.0,
            weight=0.10,
            weighted_max_score=10.0,
            description="评估系统演示方案、POC 测试响应度与现场验证能力（满分100分 × 10%）",
            evaluable_from_bid=False,
            linked_table="overall",
        ),
    ]

    tech_specs = [
        ("需求响应", "功能需求响应与业务契合度", 25.0, "逐条对照采购功能需求，全满足且有业务贴合亮点得 21-25 分；基本满足得 15-20 分；部分偏离或漏填得 0-14 分。", ["功能需求", "满足情况", "业务方案"]),
        ("架构设计", "总体技术架构与非功能性指标", 20.0, "架构先进合理、高可用/性能/安全/信创指标完整响应得 17-20 分；较完整得 12-16 分；粗略或缺失得 0-11 分。", ["技术架构", "非功能需求", "性能", "高可用"]),
        ("项目实施", "项目实施方案与进度质量保障", 20.0, "实施计划、里程碑、测试验收、风险控制及培训体系详实可行得 17-20 分；一般得 11-16 分；简略得 0-10 分。", ["实施方案", "项目计划", "测试验收", "项目管理"]),
        ("团队实力", "实施团队人员配置与从业经验", 15.0, "项目经理及核心成员具备同类行业经验、资质证书与驻场承诺得 12-15 分；基本满足得 8-11 分；不足得 0-7 分。", ["实施团队", "项目经理", "人员简历", "驻场"]),
        ("售后服务", "售后运维保障与应急响应体系", 12.0, "维保期限、SLA响应时效、应急预案与巡检机制完备得 10-12 分；一般得 6-9 分；缺项得 0-5 分。", ["售后服务", "维保", "应急预案", "运维"]),
        ("合规增值", "安全合规、知识产权与增值服务", 8.0, "数据安全、知识产权归属承诺完整且提供有价值增值服务得 6.5-8 分；基本满足得 4-6 分；缺失得 0-3.5 分。", ["安全", "知识产权", "增值服务", "承诺"]),
    ]

    criteria: list[ScoringCriterionItem] = []
    for idx, (cat, title, mx, rules, kws) in enumerate(tech_specs, start=1):
        criteria.append(
            ScoringCriterionItem(
                criterion_id=f"SC-T{idx:02d}",
                order_index=len(criteria),
                table_type="technical",
                dimension_id="DIM-TECH",
                dim_type="technical",
                category=cat,
                title=title,
                max_score=mx,
                scoring_rules=rules,
                tender_source="行业惯例构建（技术评分表）",
                search_keywords=kws,
                requires_vision=False,
                evaluable_from_bid=True,
            )
        )

    overall_specs = [
        ("DIM-COMM", "commercial", "商务资信", "企业资质与管理体系认证", 45.0, "具备 ISO9001/ISO27001/ISO20000/CMMI 等权威认证且扫描件齐全有效得 38-45 分；部分具备得 20-37 分；缺失得 0-19 分。", ["资质", "ISO", "CMMI", "认证证书"], True, True),
        ("DIM-COMM", "commercial", "商务资信", "同业类似项目实施案例", 55.0, "提供近三年同行业标杆项目合同/中标通知书扫描件，数量与匹配度高得 45-55 分；一般得 25-44 分；无案例得 0-24 分。", ["业绩", "案例", "合同", "类似项目"], True, True),
        ("DIM-PRICE", "price", "项目报价", "投标报价完整性与合理性", 100.0, "报价表填写完整、无留空/待补充占位符且在预算限价内，结合基准价法模拟评估；若报价表留空或未填写判 0 分。", ["报价表", "投标报价", "开标一览表", "总价"], False, False),
        ("DIM-POC", "poc", "POC 演示", "POC 验证与系统演示准备度", 100.0, "基于投标文件中提供的演示场景响应、原型截图、测试验证方案及环境承诺评估准备度（最终分值待现场 POC 实测）。", ["POC", "演示", "测试验证", "原型"], False, False),
    ]
    for idx, (did, dtype, cat, title, mx, rules, kws, req_v, ev) in enumerate(overall_specs, start=1):
        criteria.append(
            ScoringCriterionItem(
                criterion_id=f"SC-O{idx:02d}",
                order_index=len(criteria),
                table_type="overall",
                dimension_id=did,
                dim_type=dtype,  # type: ignore[arg-type]
                category=cat,
                title=title,
                max_score=mx,
                scoring_rules=rules,
                tender_source="行业惯例构建（总评分表）",
                search_keywords=kws,
                requires_vision=req_v,
                evaluable_from_bid=ev,
            )
        )

    return ScoringPlan(
        source="industry_convention",
        source_label=SCORING_SOURCE_LABELS["industry_convention"],
        source_note=source_note,
        scoring_mode="weighted",
        total_max_score=100.0,
        technical_max_score=100.0,
        overall_dimensions=dimensions,
        criteria=criteria,
    )


def _normalize_llm_scoring_plan(
    raw: dict[str, Any],
    forced_source: Literal["uploaded_excel", "tender_extracted", "industry_convention"] | None = None,
) -> ScoringPlan | None:
    """Validate and mathematically reconcile LLM-returned dual scoring tables."""
    raw_dims = raw.get("overall_dimensions")
    raw_tech = raw.get("technical_criteria") or []
    raw_overall = raw.get("overall_criteria") or []
    if not isinstance(raw_dims, list) or not raw_dims:
        return None
    if not isinstance(raw_tech, list):
        raw_tech = []
    if not isinstance(raw_overall, list):
        raw_overall = []
    if not raw_tech and not raw_overall:
        return None

    src_raw = str(raw.get("source") or "tender_extracted").strip()
    if forced_source:
        source = forced_source
    elif src_raw in ("uploaded_excel", "tender_extracted", "industry_convention"):
        source = src_raw  # type: ignore[assignment]
    else:
        source = "tender_extracted"

    mode_raw = str(raw.get("scoring_mode") or "direct_points").strip()
    scoring_mode: Literal["weighted", "direct_points"] = (
        "weighted" if mode_raw == "weighted" else "direct_points"
    )
    source_note = str(raw.get("source_note") or SCORING_SOURCE_LABELS[source]).strip()[:120]

    # Pre-check whether LLM passed already-weighted points as raw_max_score (e.g. raw=50, weight=0.5, w_max omitted)
    parsed_raw_dims: list[tuple[dict[str, Any], float, float | None, float]] = []
    for d in raw_dims:
        if not isinstance(d, dict) or not d.get("name"):
            continue
        rm = _parse_float(d.get("raw_max_score")) or 0.0
        wt = _parse_float(d.get("weight"))
        wm = _parse_float(d.get("weighted_max_score")) or 0.0
        if wt is not None and 1.0 < wt <= 100.0:
            if scoring_mode == "weighted" or (rm > 0 and abs(rm * (wt / 100.0) - wm) < 1.5):
                wt = round(wt / 100.0, 4)
            else:
                wt = 1.0
        parsed_raw_dims.append((d, rm, wt, wm))

    weighted_rows = [(rm, wt, wm) for _, rm, wt, wm in parsed_raw_dims if wt is not None and 0 < wt < 1.0]
    sum_w_all = sum(wt for _, wt, _ in weighted_rows)
    sum_rm_all = sum(rm for rm, _, _ in weighted_rows)
    raw_looks_already_weighted = (
        len(weighted_rows) >= 2
        and 0.85 <= sum_w_all <= 1.15
        and 85.0 <= sum_rm_all <= 115.0
        and all(abs(rm - wt * 100.0) <= 3.0 for rm, wt, _ in weighted_rows)
    )

    # Parse overall dimensions
    dimensions: list[OverallScoringDimension] = []
    dim_by_id: dict[str, OverallScoringDimension] = {}
    for idx, (d, raw_max, weight, w_max) in enumerate(parsed_raw_dims, start=1):
        name = str(d.get("name")).strip()[:30]
        dim_id = str(d.get("dim_id") or f"DIM-{idx:02d}").strip()
        dt_raw = str(d.get("dim_type") or "").strip().lower()
        dtype = (
            dt_raw
            if dt_raw in ("technical", "commercial", "price", "poc", "other")
            else _infer_dim_type(name, str(d.get("description") or ""))
        )

        if weight is None:
            weight = 1.0 if scoring_mode == "direct_points" else 0.0

        # Guard against double-weighting when raw_max_score is already weighted (e.g. 50 with weight 0.5)
        if w_max <= 0 and raw_max > 0:
            if raw_looks_already_weighted and 0 < weight < 1.0:
                w_max = raw_max
                raw_max = round(w_max / weight, 2)
            else:
                w_max = round(raw_max * (weight if weight > 0 else 1.0), 2)
        if raw_max <= 0 and w_max > 0:
            raw_max = round(w_max / weight, 2) if (0 < weight < 1.0) else w_max
        if raw_max <= 0:
            continue

        linked: Literal["technical", "overall"] = (
            "technical" if (dtype == "technical" or d.get("linked_table") == "technical") else "overall"
        )
        dim_obj = OverallScoringDimension(
            dim_id=dim_id,
            name=name,
            dim_type=dtype,  # type: ignore[arg-type]
            raw_max_score=round(raw_max, 2),
            weight=round(weight if weight > 0 else 1.0, 4),
            weighted_max_score=round(w_max, 2),
            description=str(d.get("description") or "").strip()[:140],
            evaluable_from_bid=bool(d.get("evaluable_from_bid", dtype not in ("price", "poc"))),
            linked_table=linked,
        )
        dimensions.append(dim_obj)
        dim_by_id[dim_id] = dim_obj

    if not dimensions:
        return None

    # Find default technical dimension
    tech_dim = next((d for d in dimensions if d.dim_type == "technical" or d.linked_table == "technical"), None)
    if tech_dim is None and raw_tech:
        tech_raw_sum = round(sum(_parse_float(x.get("max_score")) or 0.0 for x in raw_tech if isinstance(x, dict)), 2) or 50.0
        tech_dim = OverallScoringDimension(
            dim_id="DIM-TECH",
            name="技术评分",
            dim_type="technical",
            raw_max_score=tech_raw_sum,
            weight=1.0,
            weighted_max_score=tech_raw_sum,
            description="技术评分表综合评价",
            evaluable_from_bid=True,
            linked_table="technical",
        )
        dimensions.insert(0, tech_dim)
        dim_by_id[tech_dim.dim_id] = tech_dim

    criteria: list[ScoringCriterionItem] = []

    # Parse Technical Scoring Table criteria
    t_counter = 0
    for item in raw_tech:
        if not isinstance(item, dict) or not item.get("title"):
            continue
        mx = _parse_float(item.get("max_score"))
        if not mx or mx <= 0:
            continue
        t_counter += 1
        did = str(item.get("dimension_id") or "").strip()
        if did not in dim_by_id:
            did = tech_dim.dim_id if tech_dim else dimensions[0].dim_id
        # Keep criterion dim_type / table_type consistent with the dimension it is attached to
        t_dtype = dim_by_id[did].dim_type if did in dim_by_id else "technical"
        if t_dtype not in ("technical", "commercial", "price", "poc", "other"):
            t_dtype = "technical"
        kws = [str(k).strip() for k in (item.get("search_keywords") or []) if str(k).strip()][:8]
        title = str(item.get("title")).strip()[:50]
        criteria.append(
            ScoringCriterionItem(
                criterion_id=f"SC-T{t_counter:02d}",
                order_index=len(criteria),
                table_type="technical" if t_dtype == "technical" or dim_by_id[did].linked_table == "technical" else "overall",
                dimension_id=did,
                dim_type=t_dtype,  # type: ignore[arg-type]
                category=str(item.get("category") or "技术方案").strip()[:24],
                title=title,
                max_score=round(mx, 2),
                scoring_rules=str(item.get("scoring_rules") or "").strip()[:800],
                tender_source=str(item.get("tender_source") or source_note).strip()[:60],
                search_keywords=kws or [title],
                requires_vision=bool(item.get("requires_vision", False)),
                evaluable_from_bid=t_dtype not in ("price", "poc"),
            )
        )

    # Parse Overall non-technical criteria
    o_counter = 0
    for item in raw_overall:
        if not isinstance(item, dict) or not item.get("title"):
            continue
        mx = _parse_float(item.get("max_score"))
        if not mx or mx <= 0:
            continue
        o_counter += 1
        title = str(item.get("title")).strip()[:50]
        did = str(item.get("dimension_id") or "").strip()
        dt_raw = str(item.get("dim_type") or "").strip().lower()
        if did in dim_by_id:
            dtype = dim_by_id[did].dim_type
        else:
            dtype = (
                dt_raw
                if dt_raw in ("technical", "commercial", "price", "poc", "other")
                else _infer_dim_type(title, str(item.get("category") or ""))
            )
            matched_d = next((d for d in dimensions if d.dim_type == dtype), None)
            did = matched_d.dim_id if matched_d else dimensions[-1].dim_id
        kws = [str(k).strip() for k in (item.get("search_keywords") or []) if str(k).strip()][:8]
        criteria.append(
            ScoringCriterionItem(
                criterion_id=f"SC-O{o_counter:02d}",
                order_index=len(criteria),
                table_type="technical" if dtype == "technical" else "overall",
                dimension_id=did,
                dim_type=dtype,  # type: ignore[arg-type]
                category=str(item.get("category") or SCORING_DIM_LABELS.get(dtype, "综合评审")).strip()[:24],
                title=title,
                max_score=round(mx, 2),
                scoring_rules=str(item.get("scoring_rules") or "").strip()[:800],
                tender_source=str(item.get("tender_source") or source_note).strip()[:60],
                search_keywords=kws or [title],
                requires_vision=bool(item.get("requires_vision", False)),
                evaluable_from_bid=bool(item.get("evaluable_from_bid", dtype not in ("price", "poc"))),
            )
        )

    # Ensure every dimension has at least one criterion so worker scoring covers Price / POC / etc.
    for dim in dimensions:
        children = [c for c in criteria if c.dimension_id == dim.dim_id]
        if not children:
            o_counter += 1
            default_kws = (
                ["报价表", "投标报价", "开标一览表"]
                if dim.dim_type == "price"
                else (["POC", "演示", "测试验证"] if dim.dim_type == "poc" else [dim.name])
            )
            criteria.append(
                ScoringCriterionItem(
                    criterion_id=f"SC-O{o_counter:02d}",
                    order_index=len(criteria),
                    table_type="technical" if dim.dim_type == "technical" else "overall",
                    dimension_id=dim.dim_id,
                    dim_type=dim.dim_type,
                    category=dim.name,
                    title=dim.name,
                    max_score=dim.raw_max_score,
                    scoring_rules=dim.description or f"依据招标要求评审「{dim.name}」。",
                    tender_source=source_note,
                    search_keywords=default_kws,
                    requires_vision=False,
                    evaluable_from_bid=dim.evaluable_from_bid,
                )
            )
        else:
            # Reconcile dimension raw_max_score to exact sum of child criteria
            child_sum = round(sum(c.max_score for c in children), 2)
            if child_sum > 0:
                dim.raw_max_score = child_sum
                if scoring_mode == "direct_points":
                    if abs(dim.weighted_max_score - child_sum) > 0.5 and dim.weighted_max_score > 0 and dim.dim_type == "technical":
                        # Overall table specifies a different weighted cap than technical sheet sum (e.g. 60 vs 100)
                        dim.weight = round(dim.weighted_max_score / child_sum, 4)
                        scoring_mode = "weighted"
                    else:
                        dim.weighted_max_score = child_sum
                        dim.weight = 1.0
                else:
                    if dim.weighted_max_score <= 0:
                        dim.weighted_max_score = round(dim.raw_max_score * dim.weight, 2)
                    elif dim.raw_max_score > 0 and abs(dim.raw_max_score * dim.weight - dim.weighted_max_score) > 0.5:
                        dim.weight = round(dim.weighted_max_score / dim.raw_max_score, 4)

    # Detect actual scoring_mode accurately if any dimension uses weight < 1.0
    if any(0.01 <= d.weight < 0.999 and abs(d.raw_max_score - d.weighted_max_score) > 0.5 for d in dimensions):
        scoring_mode = "weighted"

    total_max = round(sum(d.weighted_max_score for d in dimensions), 2) or 100.0
    tech_max = round(sum(c.max_score for c in criteria if c.table_type == "technical"), 2)

    return ScoringPlan(
        source=source,
        source_label=SCORING_SOURCE_LABELS[source],
        source_note=source_note,
        scoring_mode=scoring_mode,
        total_max_score=total_max,
        technical_max_score=tech_max,
        overall_dimensions=dimensions,
        criteria=criteria,
    )


def _build_plan_from_uploaded_workbook_fallback(
    xls: EmbeddedSpreadsheet,
    tender_ast: DocumentAST,
) -> ScoringPlan:
    """Smart deterministic fallback for uploaded multi-sheet scoring Excel (e.g. 总评分表 + 技术评分表 + 商务评分表)."""
    overall_sheet_rows: list[dict[str, Any]] = []
    tech_sheet_rows: list[dict[str, Any]] = []
    other_sheet_groups: list[tuple[str, list[dict[str, Any]]]] = []
    parsed_sheet_names: list[str] = []

    for sh in xls.sheets:
        rows_found = _extract_rows_from_table_grid(
            sh.headers, sh.rows, sh.header_row_idx, f"{xls.filename}/{sh.sheet_name}"
        )
        if not rows_found:
            continue
        parsed_sheet_names.append(sh.sheet_name)
        sname = sh.sheet_name
        sname_low = sname.lower()
        has_weights = any(r.get("weight") is not None and 0 < r["weight"] < 1.0 for r in rows_found)
        is_specific_subsheet = any(
            k in sname_low for k in ("技术", "商务", "资信", "报价", "价格", "poc", "演示")
        )
        is_overall_name = any(k in sname for k in ("总", "汇总", "综合", "概览", "主表"))
        if (is_overall_name or has_weights) and not is_specific_subsheet:
            overall_sheet_rows.extend(rows_found)
        elif "技术" in sname:
            tech_sheet_rows.extend(rows_found)
        else:
            other_sheet_groups.append((sname, rows_found))

    # Case 1: Multi-sheet workbook (总评分表 + 技术评分表 and/or 商务评分表/其他子表)
    if overall_sheet_rows and (tech_sheet_rows or other_sheet_groups):
        dimensions: list[OverallScoringDimension] = []
        overall_row_by_dim_id: dict[str, dict[str, Any]] = {}
        criteria: list[ScoringCriterionItem] = []
        tech_dim_id = "DIM-TECH"
        t_idx = 0
        o_idx = 0

        # Detect whether max_score in 总评分表 is already weighted (e.g. 50%/50, 30%/30, 20%/20 or weight-only)
        # versus an unweighted 100-point raw base (e.g. 50%/100, 30%/100, 20%/100)
        wt_rows = [r for r in overall_sheet_rows if r.get("weight") is not None and 0 < float(r["weight"]) < 1.0]
        sum_wt = sum(float(r["weight"]) for r in wt_rows)
        sum_sc = sum(float(r["max_score"]) for r in wt_rows)
        no_explicit_scores = bool(wt_rows) and all(not r.get("has_explicit_score", True) for r in wt_rows)
        scores_match_weighted_100 = (
            bool(wt_rows)
            and 0.85 <= sum_wt <= 1.15
            and 85.0 <= sum_sc <= 115.0
            and all(abs(float(r["max_score"]) - float(r["weight"]) * 100.0) <= 3.0 for r in wt_rows)
        )
        overall_scores_already_weighted = no_explicit_scores or scores_match_weighted_100

        for idx, row in enumerate(overall_sheet_rows, start=1):
            dtype = _infer_dim_type(row["title"], row.get("category", ""))
            cell_score = float(row["max_score"])
            wt = row.get("weight")
            if wt is not None and 0 < float(wt) < 1.0:
                weight = round(float(wt), 4)
                if overall_scores_already_weighted:
                    w_max = round(cell_score, 2)
                    raw_max = round(w_max / weight, 2)
                else:
                    raw_max = round(cell_score, 2)
                    w_max = round(raw_max * weight, 2)
            else:
                raw_max = round(cell_score, 2)
                w_max = raw_max
                weight = 1.0
            did = (
                tech_dim_id
                if (dtype == "technical" and tech_dim_id not in overall_row_by_dim_id)
                else f"DIM-{dtype.upper()}-{idx}"
            )
            dimensions.append(
                OverallScoringDimension(
                    dim_id=did,
                    name=row["title"],
                    dim_type=dtype,
                    raw_max_score=raw_max,
                    weight=weight,
                    weighted_max_score=w_max,
                    description=row.get("scoring_rules", "")[:140],
                    evaluable_from_bid=dtype not in ("price", "poc"),
                    linked_table="technical" if dtype == "technical" else "overall",
                )
            )
            overall_row_by_dim_id[did] = row

        def _append_detailed_criterion(dim: OverallScoringDimension, r: dict[str, Any]) -> None:
            nonlocal t_idx, o_idx
            title = r["title"]
            rules = r.get("scoring_rules", "")
            kws = [w for w in re.split(r"[\s、，,：:（）()]+", title) if len(w) >= 2][:5]
            if dim.dim_type == "technical":
                t_idx += 1
                cid = f"SC-T{t_idx:02d}"
                tbl_type: Literal["technical", "overall"] = "technical"
                default_cat = "技术方案"
            else:
                o_idx += 1
                cid = f"SC-O{o_idx:02d}"
                tbl_type = "overall"
                default_cat = dim.name
            req_v = any(k in f"{title} {rules}".lower() for k in VISION_HINTS) and dim.dim_type == "commercial"
            criteria.append(
                ScoringCriterionItem(
                    criterion_id=cid,
                    order_index=len(criteria),
                    table_type=tbl_type,
                    dimension_id=dim.dim_id,
                    dim_type=dim.dim_type,
                    category=r.get("category") or default_cat,
                    title=title,
                    max_score=round(float(r["max_score"]), 2),
                    scoring_rules=rules or f"依据独立评分表评审「{title}」。",
                    tender_source=r.get("tender_source", xls.filename),
                    search_keywords=kws or [title],
                    requires_vision=req_v,
                    evaluable_from_bid=dim.dim_type not in ("price", "poc"),
                )
            )

        detailed_dim_ids: set[str] = set()

        # Attach 技术评分表 items to DIM-TECH without double-counting
        if tech_sheet_rows:
            tech_dim = next((d for d in dimensions if d.dim_type == "technical"), None)
            if tech_dim is None:
                tech_raw = round(sum(float(r["max_score"]) for r in tech_sheet_rows), 2)
                tech_dim = OverallScoringDimension(
                    dim_id=tech_dim_id,
                    name="技术评分",
                    dim_type="technical",
                    raw_max_score=tech_raw,
                    weight=1.0,
                    weighted_max_score=tech_raw,
                    description="技术评分表",
                    evaluable_from_bid=True,
                    linked_table="technical",
                )
                dimensions.insert(0, tech_dim)
            for r in tech_sheet_rows:
                _append_detailed_criterion(tech_dim, r)
            detailed_dim_ids.add(tech_dim.dim_id)

        # Attach any additional sub-sheets (e.g. 商务评分表 / POC评分表 / 资信评分表) to matching overall dimensions
        def _clean_sheet_stem(sname: str) -> str:
            return re.sub(r"(评分标准表|评分细则表|评分标准|评分细则|评分表|评价表|评审表|明细表|评分|表)$", "", sname).strip()

        for other_sname, other_rows in other_sheet_groups:
            sheet_dtype = _infer_dim_type(other_sname)
            if sheet_dtype == "other":
                row_dtypes = [_infer_dim_type(r["title"], r.get("category", "")) for r in other_rows]
                non_other = [dt for dt in row_dtypes if dt != "other"]
                if non_other:
                    counts: dict[str, int] = {}
                    for dt in non_other:
                        counts[dt] = counts.get(dt, 0) + 1
                    top_dt, top_cnt = max(counts.items(), key=lambda kv: kv[1])
                    has_unfilled_top = any(
                        d.dim_type == top_dt and d.dim_id not in detailed_dim_ids for d in dimensions
                    )
                    if len(counts) == 1 or (top_cnt * 2 >= len(non_other) and has_unfilled_top):
                        sheet_dtype = top_dt  # type: ignore[assignment]

            stem = _clean_sheet_stem(other_sname)
            matched_dim: OverallScoringDimension | None = None
            if sheet_dtype != "other":
                candidates_d = [d for d in dimensions if d.dim_type == sheet_dtype]
                unfilled = [d for d in candidates_d if d.dim_id not in detailed_dim_ids]
                pool = unfilled or candidates_d
                if pool:
                    matched_dim = next(
                        (d for d in pool if stem and (stem in d.name or d.name in stem)),
                        pool[0],
                    )
            if matched_dim is None and len(stem) >= 2:
                matched_dim = next(
                    (d for d in dimensions if stem in d.name or d.name in stem),
                    None,
                )

            if matched_dim is not None:
                for r in other_rows:
                    _append_detailed_criterion(matched_dim, r)
                detailed_dim_ids.add(matched_dim.dim_id)
            else:
                # Mixed or extra sub-sheet: route rows only to unfilled matching dimensions, else create an extra dim
                unmatched_rows: list[dict[str, Any]] = []
                for r in other_rows:
                    r_dt = _infer_dim_type(r["title"], r.get("category", ""))
                    r_dim = next(
                        (
                            d
                            for d in dimensions
                            if r_dt != "other" and d.dim_type == r_dt and d.dim_id not in detailed_dim_ids
                        ),
                        None,
                    )
                    if r_dim is not None:
                        _append_detailed_criterion(r_dim, r)
                    else:
                        unmatched_rows.append(r)
                for dim_chk in dimensions:
                    if any(c.dimension_id == dim_chk.dim_id for c in criteria):
                        detailed_dim_ids.add(dim_chk.dim_id)
                if unmatched_rows:
                    extra_sum = round(sum(float(r["max_score"]) for r in unmatched_rows), 2)
                    extra_dim = OverallScoringDimension(
                        dim_id=f"DIM-EXTRA-{len(dimensions) + 1}",
                        name=stem or other_sname[:24],
                        dim_type=sheet_dtype,
                        raw_max_score=extra_sum,
                        weight=1.0,
                        weighted_max_score=extra_sum,
                        description=f"解析自工作表《{other_sname}》",
                        evaluable_from_bid=sheet_dtype not in ("price", "poc"),
                        linked_table="technical" if sheet_dtype == "technical" else "overall",
                    )
                    dimensions.append(extra_dim)
                    for r in unmatched_rows:
                        _append_detailed_criterion(extra_dim, r)
                    detailed_dim_ids.add(extra_dim.dim_id)

        # Reconcile raw_max_score & weight for all dimensions populated by detailed sub-sheets,
        # and create synthetic single-criterion placeholders ONLY for overall dimensions without a sub-sheet
        for dim in dimensions:
            children = [c for c in criteria if c.dimension_id == dim.dim_id]
            if children:
                child_sum = round(sum(c.max_score for c in children), 2)
                if child_sum > 0:
                    dim.raw_max_score = child_sum
                    if dim.weighted_max_score > 0 and abs(dim.weighted_max_score - child_sum) > 0.5:
                        dim.weight = round(dim.weighted_max_score / child_sum, 4)
                    else:
                        dim.weighted_max_score = child_sum
                        dim.weight = 1.0
            else:
                row = overall_row_by_dim_id.get(dim.dim_id)
                if row is None:
                    continue
                o_idx += 1
                title = row["title"]
                rules = row.get("scoring_rules", "")
                req_v = any(k in f"{title} {rules}".lower() for k in VISION_HINTS) and dim.dim_type == "commercial"
                criteria.append(
                    ScoringCriterionItem(
                        criterion_id=f"SC-O{o_idx:02d}",
                        order_index=len(criteria),
                        table_type="technical" if dim.dim_type == "technical" else "overall",
                        dimension_id=dim.dim_id,
                        dim_type=dim.dim_type,
                        category=row.get("category") or title,
                        title=title,
                        max_score=dim.raw_max_score,
                        scoring_rules=rules or f"依据独立评分表评审「{title}」。",
                        tender_source=row.get("tender_source", xls.filename),
                        search_keywords=[title],
                        requires_vision=req_v,
                        evaluable_from_bid=dim.dim_type not in ("price", "poc"),
                    )
                )

        for idx_c, crit in enumerate(criteria):
            crit.order_index = idx_c

        is_weighted = any(
            0.01 <= d.weight < 0.999 and abs(d.raw_max_score - d.weighted_max_score) > 0.5
            for d in dimensions
        )
        total_max = round(sum(d.weighted_max_score for d in dimensions), 2) or 100.0
        tech_max = round(sum(c.max_score for c in criteria if c.table_type == "technical"), 2)
        sheet_label = " + ".join(parsed_sheet_names[:4])
        return ScoringPlan(
            source="uploaded_excel",
            source_label=SCORING_SOURCE_LABELS["uploaded_excel"],
            source_note=f"解析自独立评分表《{xls.filename}》（{sheet_label}）",
            scoring_mode="weighted" if is_weighted else "direct_points",
            total_max_score=total_max,
            technical_max_score=tech_max,
            overall_dimensions=dimensions,
            criteria=criteria,
        )

    all_rows = overall_sheet_rows + tech_sheet_rows + [r for _, grp in other_sheet_groups for r in grp]
    if all_rows:
        return _build_plan_from_det_rows(
            all_rows,
            "uploaded_excel",
            f"解析自独立评分表《{xls.filename}》",
        )

    return _build_industry_convention_plan(tender_ast).model_copy(
        update={
            "source": "uploaded_excel",
            "source_label": SCORING_SOURCE_LABELS["uploaded_excel"],
            "source_note": f"基于独立评分表《{xls.filename}》构建",
        }
    )


async def build_scoring_plan(
    project_id: str,
    tender_ast: DocumentAST,
    response_ast: DocumentAST | None,
    target_lot: str | None = None,
    uploaded_scoring_xls: EmbeddedSpreadsheet | None = None,
) -> ScoringPlan:
    """Acquire/build the Dual Scoring Plan (Total + Technical) using the 3-tier priority strategy."""
    # Tier 1: User-uploaded independent Excel scoring table
    if uploaded_scoring_xls is not None and uploaded_scoring_xls.sheets:
        xls_text = format_uploaded_scoring_excel(uploaded_scoring_xls)
        fallback = _build_plan_from_uploaded_workbook_fallback(uploaded_scoring_xls, tender_ast)

        if LLM_GATEWAY.has_configured_key("master"):
            user_prompt = (
                f"【任务模式】: uploaded_excel（用户已上传独立评分表 Excel，请完整还原总评分表与技术评分表）\n"
                f"【项目名称】: {tender_ast.metadata.get('project_name') or tender_ast.filename}\n"
                f"【目标标段】: {target_lot or '不区分标段'}\n\n"
                f"【独立上传评分表 Excel 全量内容】:\n{xls_text}\n"
            )
            try:
                raw_json, _, _ = await LLM_GATEWAY.chat_json(
                    project_id=project_id,
                    role="master",
                    system_prompt=SCORING_PLANNER_SYSTEM_PROMPT,
                    user_prompt=user_prompt,
                    temperature=0.1,
                    max_tokens=8192,
                )
                normalized = _normalize_llm_scoring_plan(raw_json, forced_source="uploaded_excel")
                if normalized is not None:
                    return normalized
            except Exception:
                pass
        return fallback

    # Tier 2 & Tier 3: Extract from Tender Document, or synthesize via Industry Convention if absent
    tender_scoring_text, has_explicit, det_rows = await asyncio.to_thread(
        extract_tender_scoring_candidates, tender_ast, target_lot
    )

    det_is_direct_points = bool(det_rows) and all(
        r.get("has_explicit_score") and not (r.get("weight") is not None and 0 < float(r["weight"]) < 1.0)
        for r in det_rows
    )
    if has_explicit and det_rows:
        picked_lot = next((r.get("lot_code") for r in det_rows if r.get("lot_code")), "")
        if target_lot:
            lot_note = f"{target_lot}标段"
        elif picked_lot:
            lot_note = f"未锁定标段，暂按{picked_lot}标段评分表"
        else:
            lot_note = "全标段"
        fallback_plan = _build_plan_from_det_rows(
            det_rows,
            "tender_extracted",
            f"从招标文件提取评分标准（{lot_note}）",
        )
    else:
        fallback_plan = _build_industry_convention_plan(tender_ast)

    if not LLM_GATEWAY.has_configured_key("master"):
        return fallback_plan

    # Build lot-filtered overview of tender procurement needs (for Tier 2/3 extraction & synthesis)
    excluded_outline_ids = build_lot_excluded_section_ids(tender_ast, target_lot, skip_contract=True)
    req_outline = "\n".join(
        f"- [{s.page_label}] {s.breadcrumb}"
        for s in tender_ast.sections
        if s.section_id not in excluded_outline_ids and s.level <= 3
    )[:4500]
    if has_explicit:
        user_prompt = (
            f"【任务模式】: auto（请优先从下方招标文件评分章节忠实提取总评分表与技术评分表；严格过滤非目标标段）\n"
            f"【项目名称】: {tender_ast.metadata.get('project_name') or tender_ast.filename}\n"
            f"【目标标段】: {target_lot or '不区分标段'}\n\n"
            f"【招标文件评分相关章节与表格】:\n{tender_scoring_text}\n\n"
            f"【招标文件章节概览】:\n{req_outline}"
        )
    else:
        # Pass full lot-filtered digest (including tables & embedded spreadsheets!) so real tender rubrics are never missed
        tender_brief = await asyncio.to_thread(build_tender_digest, tender_ast, target_lot)
        tender_brief = tender_brief[:18000]
        user_prompt = (
            f"【任务模式】: auto（规则未自动定位到结构化评分表；请优先仔细核查下方招标文件摘录（含表格与内嵌附件）中是否存在明确评分标准/分值细则，若有则忠实提取并设 source='tender_extracted'；仅在确无明确评分表时，再按行业惯例构思一套专业加权总评分表与技术评分表并设 source='industry_convention'）\n"
            f"【项目名称】: {tender_ast.metadata.get('project_name') or tender_ast.filename}\n"
            f"【目标标段】: {target_lot or '不区分标段'}\n\n"
            f"【招标文件章节概览】:\n{req_outline}\n\n"
            f"【招标文件正文、表格与内嵌附件摘录（已过滤非目标标段）】:\n{tender_brief}"
        )

    try:
        raw_json, _, _ = await LLM_GATEWAY.chat_json(
            project_id=project_id,
            role="master",
            system_prompt=SCORING_PLANNER_SYSTEM_PROMPT,
            user_prompt=user_prompt,
            temperature=0.1,
            max_tokens=8192,
        )
        normalized = _normalize_llm_scoring_plan(raw_json)
        if normalized is not None:
            # Deterministic guard: a complete explicit direct-points rubric (totalling ~100) is authoritative for
            # point totals. If the LLM re-plan disagrees on the total (e.g. summed every lot's table, dropped or
            # invented items), keep the deterministic extraction instead of a mis-scaled plan. Rubrics split into
            # separately weighted raw tables (e.g. 技术100 + 商务100 with weights in prose) are left to the LLM.
            if (
                det_is_direct_points
                and fallback_plan.source == "tender_extracted"
                and 95.0 <= fallback_plan.total_max_score <= 105.0
                and abs(normalized.total_max_score - fallback_plan.total_max_score) > 0.5
            ):
                return fallback_plan
            return normalized
    except Exception:
        pass

    return fallback_plan


def _format_sections_for_scoring(
    sections: list[SectionNode],
    ast: DocumentAST,
    det_by_sec: dict[str, list[DeterministicFinding]] | None = None,
    max_chars: int = 10000,
) -> str:
    if not sections:
        return "（未检索到直接匹配的章节）"
    xls_by_id = {x.attachment_id: x for x in ast.embedded_spreadsheets}
    blocks: list[str] = []
    for sec in sections:
        tbl_imgs = [mid for t in sec.tables for mid in t.media_ids]
        all_imgs = list(dict.fromkeys(sec.media_ids + tbl_imgs))
        parts = [
            f"=== 章节 [{sec.section_id}] | 页码: {sec.page_label} | 路径: {sec.breadcrumb} "
            f"| 正文{len(sec.paragraphs)}段 / 表格{len(sec.tables)}个 / 图片{len(all_imgs)}张 ==="
        ]
        if det_by_sec:
            sec_dets = det_by_sec.get(sec.section_id, [])
            if sec_dets:
                parts.append("【系统内置红线预警】:")
                for d in sec_dets[:6]:
                    parts.append(f"  - [{d.severity.upper()}] {d.title}: {d.detail}")
        if sec.paragraphs:
            parts.append("【正文内容】:\n" + "\n".join(sec.paragraphs[:40])[:2400])
        for tbl in sec.tables[:3]:
            parts.append(f"【表格 {tbl.table_id} ({tbl.row_count}行×{tbl.col_count}列)】:\n{tbl.markdown[:2200]}")
        for xid in sec.embedded_spreadsheets[:2]:
            xobj = xls_by_id.get(xid)
            if xobj:
                for sh in xobj.sheets[:2]:
                    parts.append(f"【内嵌Excel {xobj.filename}/{sh.sheet_name}】:\n{sh.markdown[:2000]}")
        if all_imgs:
            parts.append(f"【扫描件图片】: {', '.join(all_imgs[:12])} (共 {len(all_imgs)} 张)")
        blocks.append("\n".join(parts))
    return "\n\n".join(blocks)[:max_chars]


_TENDER_SYNONYM_MAP: tuple[tuple[tuple[str, ...], list[str]], ...] = (
    (("功能需求", "业务功能", "业务契合"), ["功能需求", "系统建设"]),
    (("非功能", "性能", "架构", "高可用", "信创"), ["非功能需求", "技术架构", "标准化", "性能"]),
    (("售后", "维保", "运维", "质保"), ["免费维保", "维保服务", "售后服务", "运维"]),
    (("实施团队", "项目经理", "人员"), ["项目实施要求", "实施团队", "人员配置", "驻场"]),
    (("实施方案", "项目实施", "进度", "交付"), ["项目实施要求", "项目建设方案", "实施方案", "验收"]),
    (("知识产权",), ["知识产权要求", "知识产权"]),
    (("增值",), ["项目建设方案", "增值服务", "免费维保"]),
    (("报价", "价格", "费用"), ["投标报价要求", "报价", "预算", "最高限价"]),
    (("资质", "认证", "企业实力"), ["资格", "资质", "认证", "商务"]),
    (("案例", "业绩", "合同"), ["业绩", "案例", "类似项目", "合同"]),
    (("poc", "演示", "测试验证"), ["POC", "演示", "测试", "验证"]),
)


def _build_tender_search_terms(criterion: ScoringCriterionItem) -> tuple[str, list[str]]:
    """Build targeted tender requirement query & keywords without echoing Chapter 2 scoring rubric text."""
    blob = f"{criterion.category} {criterion.title}".lower()
    is_non_func = "非功能" in blob
    expanded_kws: list[str] = list(criterion.search_keywords)
    for triggers, syns in _TENDER_SYNONYM_MAP:
        # Guard against "功能需求" matching as a substring of "非功能需求"
        matched = False
        for t in triggers:
            if t == "功能需求" and is_non_func:
                if re.search(r"(?<!非)功能需求", blob):
                    matched = True
                    break
            elif t in blob:
                matched = True
                break
        if matched:
            for s in syns:
                if s not in expanded_kws:
                    expanded_kws.append(s)
    # Strip generic suffix "响应情况" / "评价" that only exists in Chapter 2 rubric titles
    clean_title = re.sub(r"(响应情况|评价|评分|情况)$", "", criterion.title).strip() or criterion.title
    if clean_title not in expanded_kws:
        expanded_kws.insert(0, clean_title)
    query = f"{clean_title} {' '.join(expanded_kws[:6])}"
    return query, expanded_kws[:10]


_CERT_ENTITY_RULES: tuple[tuple[re.Pattern[str], list[str]], ...] = (
    (re.compile(r"cmmi", re.I), ["CMMI", "CMMI5", "CMMI4", "CMMI3"]),
    (re.compile(r"iso\s*900[01]", re.I), ["ISO9001", "IS09001", "ISO9000", "质量管理体系"]),
    (re.compile(r"iso\s*20000", re.I), ["ISO20000", "IS020000", "信息技术服务管理体系"]),
    (re.compile(r"iso\s*2700[01]", re.I), ["ISO27001", "IS027001", "ISO27000", "信息安全管理体系"]),
    (re.compile(r"iso\s*14001", re.I), ["ISO14001", "环境管理体系"]),
    (re.compile(r"iso\s*45001", re.I), ["ISO45001", "职业健康安全管理体系"]),
    (re.compile(r"iso\s*22301", re.I), ["ISO22301", "业务连续性管理体系"]),
    (re.compile(r"\bitss\b", re.I), ["ITSS", "运行维护标准"]),
    (re.compile(r"等保|等级保护"), ["等保", "等级保护"]),
    (re.compile(r"高新技术企业"), ["高新技术企业"]),
    (re.compile(r"软著|软件著作权"), ["软件著作权", "软著"]),
    (re.compile(r"\bpmp\b", re.I), ["PMP", "项目管理专业"]),
)

_QUOTED_REF_RE = re.compile(r"《([^《》]{2,26})》")


def _extract_required_proof_groups(scoring_rules: str) -> list[list[str]]:
    """Extract distinct concrete proof entities (certifications, quoted form names) named in scoring_rules."""
    rules = unicodedata.normalize("NFKC", scoring_rules or "")
    if not rules:
        return []
    groups: list[list[str]] = []
    seen_primary: set[str] = set()
    for pat, aliases in _CERT_ENTITY_RULES:
        if pat.search(rules):
            key = aliases[0].lower()
            if key not in seen_primary:
                seen_primary.add(key)
                groups.append(aliases)
    for m in _QUOTED_REF_RE.finditer(rules):
        name = m.group(1).strip()
        if name and name.lower() not in seen_primary:
            seen_primary.add(name.lower())
            groups.append([name])
    return groups


def _build_response_search_terms(criterion: ScoringCriterionItem) -> tuple[str, list[str], list[list[str]]]:
    """Build response-focused query, keywords, and required proof-entity groups from a scoring criterion."""
    proof_groups = _extract_required_proof_groups(criterion.scoring_rules)
    clean_title = re.sub(r"(响应情况|评价|评分|情况)$", "", criterion.title).strip() or criterion.title
    kws: list[str] = []
    for k in [clean_title, *criterion.search_keywords]:
        if k and k not in kws:
            kws.append(k)
    for grp in proof_groups:
        if grp[0] not in kws:
            kws.append(grp[0])
    # Add response-safe synonyms (avoid tender-chapter-only headings like "项目建设方案" on 增值服务)
    blob = f"{criterion.category} {criterion.title}".lower()
    is_non_func = "非功能" in blob
    if not is_non_func and any(t in blob for t in ("功能需求", "业务功能")):
        for s in ("功能需求满足情况表", "功能需求"):
            if s not in kws:
                kws.append(s)
    elif is_non_func:
        for s in ("非功能需求满足情况表", "非功能需求"):
            if s not in kws:
                kws.append(s)
    elif "增值" in blob:
        for s in ("增值服务", "额外功能承诺", "承诺函"):
            if s not in kws:
                kws.append(s)
    elif any(t in blob for t in ("报价", "价格")):
        for s in ("报价表", "开标一览表", "投标报价"):
            if s not in kws:
                kws.append(s)
    elif any(t in blob for t in ("案例", "业绩")):
        for s in ("类似案例", "业绩证明", "合同"):
            if s not in kws:
                kws.append(s)
    elif any(t in blob for t in ("实施团队", "人员")):
        for s in ("拟投入人员", "项目实施团队", "项目经理"):
            if s not in kws:
                kws.append(s)
    elif any(t in blob for t in ("售后", "维保")):
        for s in ("售后服务", "维保服务", "响应时间"):
            if s not in kws:
                kws.append(s)
    query = f"{criterion.category} {criterion.title} {' '.join(kws[:6])} {criterion.scoring_rules[:180]}"
    return query, kws[:12], proof_groups


def _retrieve_response_evidence(
    criterion: ScoringCriterionItem,
    response_ast: DocumentAST,
    response_retriever: SectionRetriever,
    base_top_k: int = 6,
    max_hits: int = 8,
) -> list[SectionNode]:
    """Retrieve response sections for a criterion and ensure every explicit proof entity
    (e.g. CMMI alongside multiple ISO certs) present in the bid is represented."""
    resp_query, resp_kws, proof_groups = _build_response_search_terms(criterion)
    hits = list(response_retriever.search(resp_query, keywords=resp_kws, top_k=base_top_k))
    if not proof_groups:
        return hits

    xls_by_id = {x.attachment_id: x for x in response_ast.embedded_spreadsheets}

    def _sec_text_lower(sec: SectionNode) -> str:
        parts = [sec.breadcrumb, " ".join(sec.paragraphs[:8])]
        for tb in sec.tables[:4]:
            parts.append(tb.markdown[:3000])
        for xid in sec.embedded_spreadsheets[:2]:
            xobj = xls_by_id.get(xid)
            if xobj:
                for sh in xobj.sheets[:2]:
                    parts.append(sh.markdown[:2000])
        return " ".join(parts).lower()

    hit_ids = {s.section_id for s in hits}
    covered_texts = [_sec_text_lower(s) for s in hits]
    extra_hits: list[SectionNode] = []

    for grp in proof_groups:
        aliases_low = [a.lower() for a in grp]
        if any(any(a in txt for a in aliases_low) for txt in covered_texts):
            continue
        # First check exact breadcrumb / title match (fast & high precision for certificate subsections)
        best: SectionNode | None = None
        for sec in response_ast.sections:
            if sec.section_id in hit_ids:
                continue
            bc_low = sec.breadcrumb.lower()
            if any(a in bc_low for a in aliases_low):
                best = sec
                break
        if best is None:
            sub_hits = response_retriever.search(" ".join(grp[:3]), keywords=grp, top_k=2)
            for sh in sub_hits:
                if sh.section_id not in hit_ids and any(a in _sec_text_lower(sh) for a in aliases_low):
                    best = sh
                    break
        if best is not None:
            hit_ids.add(best.section_id)
            covered_texts.append(_sec_text_lower(best))
            extra_hits.append(best)

    if not extra_hits:
        return hits
    # Keep top initial hits plus every targeted proof hit within max_hits
    keep_base = max(2, max_hits - len(extra_hits))
    return (hits[:keep_base] + extra_hits)[:max_hits]


def _collect_media_round_robin(sections: list[SectionNode], limit: int = 12) -> list[str]:
    """Collect image IDs round-robin across sections so every matched proof section is represented
    in the vision worker's image budget instead of 3 pages from the first section only."""
    per_sec: list[list[str]] = []
    for s_obj in sections:
        imgs = list(dict.fromkeys(s_obj.media_ids + [m for tb in s_obj.tables for m in tb.media_ids]))
        if imgs:
            per_sec.append(imgs)
    out: list[str] = []
    seen: set[str] = set()
    idx = 0
    while len(out) < limit and per_sec:
        progressed = False
        for imgs in per_sec:
            if idx < len(imgs):
                mid = imgs[idx]
                progressed = True
                if mid not in seen:
                    seen.add(mid)
                    out.append(mid)
                    if len(out) >= limit:
                        break
        if not progressed:
            break
        idx += 1
    return out


def _sample_evenly(items: list[str], count: int) -> list[str]:
    """Sample `count` items evenly across `items` covering first, evenly-spaced middle, and last."""
    n = len(items)
    if count <= 0 or n == 0:
        return []
    if n <= count:
        return list(items)
    if count == 1:
        return [items[0]]
    chosen: list[str] = []
    used: set[int] = set()
    for i in range(count):
        idx = round(i * (n - 1) / (count - 1))
        if idx not in used:
            used.add(idx)
            chosen.append(items[idx])
    return chosen


def select_vision_media_ids(
    sections: list[SectionNode],
    max_images: int = 5,
    pool_limit: int = 12,
) -> tuple[list[str], list[str], int]:
    """Select representative image IDs across matched sections for Vision VLM + Evidence gallery.

    Uses round-robin slot allocation across matched sections, and when a section has more images
    than its allocated slots (e.g. 25 monthly tax/social-security scans), samples evenly across the
    entire sequence (first, middle, last) so multi-month proofs are never blind past early pages.
    Returns (vision_sample_ids, collected_media_ids, total_unique_images).
    """
    per_sec: list[list[str]] = []
    seen_all: set[str] = set()
    for s_obj in sections:
        raw_imgs = list(dict.fromkeys(s_obj.media_ids + [m for tb in s_obj.tables for m in tb.media_ids]))
        dedup_imgs = [m for m in raw_imgs if m not in seen_all]
        if dedup_imgs:
            per_sec.append(dedup_imgs)
            seen_all.update(dedup_imgs)

    total_unique = len(seen_all)
    if total_unique == 0:
        return [], [], 0

    budget = min(max_images, total_unique)
    slots = [0] * len(per_sec)
    rem = budget
    while rem > 0:
        progressed = False
        for i, imgs in enumerate(per_sec):
            if slots[i] < len(imgs):
                slots[i] += 1
                rem -= 1
                progressed = True
                if rem == 0:
                    break
        if not progressed:
            break

    sampled_per_sec = [_sample_evenly(imgs, slots[i]) for i, imgs in enumerate(per_sec) if slots[i] > 0]
    vision_ids: list[str] = []
    idx = 0
    while len(vision_ids) < budget and sampled_per_sec:
        progressed = False
        for s_list in sampled_per_sec:
            if idx < len(s_list):
                vision_ids.append(s_list[idx])
                progressed = True
                if len(vision_ids) >= budget:
                    break
        if not progressed:
            break
        idx += 1

    rr_fill = _collect_media_round_robin(sections, limit=max(pool_limit, budget) * 2)
    collected: list[str] = list(vision_ids)
    col_seen = set(collected)
    for mid in rr_fill:
        if len(collected) >= pool_limit:
            break
        if mid not in col_seen:
            col_seen.add(mid)
            collected.append(mid)
    return vision_ids, collected, total_unique


def _get_tender_scoring_section_ids(tender_ast: DocumentAST) -> set[str]:
    """Identify pure scoring-rubric sections (e.g. 第二章 评标方法) so requirement chapters rank above them."""
    scoring_ids: set[str] = set()
    rubric_headings = (
        "评标方法",
        "评标办法",
        "评标标准",
        "评定方法",
        "评定标准",
        "评审方法",
        "评审标准",
        "评审办法",
        "评分标准",
        "评分办法",
        "评分细则",
        "评分表",
        "磋商评审",
        "磋商评定",
        "综合评分法",
    )
    for sec in tender_ast.sections:
        if any(h in sec.breadcrumb for h in rubric_headings):
            scoring_ids.add(sec.section_id)
    return scoring_ids


def _normalize_section_ids(raw: Any) -> list[str]:
    """Robustly extract section ids from LLM output: accepts ['sec_0012'], 'sec_0012, sec_0013',
    ['[sec_0012] 第三章 | P10'], [{'section_id': 'sec_0012'}], and de-duplicates preserving order."""
    items: list[Any]
    if raw is None:
        return []
    if isinstance(raw, (str, dict)):
        items = [raw]
    elif isinstance(raw, (list, tuple)):
        items = list(raw)
    else:
        return []
    out: list[str] = []
    for it in items:
        if isinstance(it, dict):
            it = it.get("section_id") or it.get("id") or ""
        if not isinstance(it, str):
            continue
        cands = [it.strip()] + [m.group(0) for m in re.finditer(r"sec_[0-9A-Za-z_]+", it)]
        for cand in cands:
            if cand and cand not in out:
                out.append(cand)
    return out


async def score_single_criterion(
    project_id: str,
    criterion: ScoringCriterionItem,
    tender_ast: DocumentAST,
    response_ast: DocumentAST,
    tender_retriever: SectionRetriever,
    response_retriever: SectionRetriever,
    response_outline: str,
    det_by_sec: dict[str, list[DeterministicFinding]],
    target_lot: str | None = None,
) -> ScoringCriterionItem:
    """Divided Scoring Worker: retrieves corresponding content from BOTH tender & response docs and assigns a score."""
    t_start = time.perf_counter()
    criterion.score_status = "running"
    plan_snapshot = update_scoring_criterion(project_id, criterion)
    if plan_snapshot:
        await EVENT_BUS.emit(project_id, "scoring_plan_updated", plan_snapshot.model_dump())

    try:
        eff_lot = (target_lot or response_ast.metadata.get("target_lot") or "").strip().upper()
        excluded_tender_ids = build_lot_excluded_section_ids(tender_ast, eff_lot or None, skip_contract=True)
        deprio_tender_ids = _get_tender_scoring_section_ids(tender_ast)
        boost_markers = [f"{eff_lot}标段", f"标段{eff_lot}", "采购需求"] if eff_lot else ["采购需求"]

        tender_query, tender_kws = _build_tender_search_terms(criterion)
        tender_hits = tender_retriever.search(
            tender_query,
            keywords=tender_kws,
            top_k=5,
            exclude_section_ids=excluded_tender_ids,
            deprioritize_section_ids=deprio_tender_ids,
            boost_markers=boost_markers,
        )

        response_hits = _retrieve_response_evidence(criterion, response_ast, response_retriever)

        tender_ctx = _format_sections_for_scoring(tender_hits, tender_ast, max_chars=5500)
        response_ctx = _format_sections_for_scoring(response_hits, response_ast, det_by_sec=det_by_sec, max_chars=9500)

        # Surface any template comparison warnings relevant to price/table criteria
        tpl_note = ""
        if response_ast.template_comparisons and criterion.dim_type in ("price", "technical"):
            tpl_lines = [
                f"- {tc.tender_filename}/{tc.tender_sheet_name}: [{tc.status}] {tc.summary}"
                for tc in response_ast.template_comparisons[:6]
            ]
            tpl_note = "\n\n【招标 Excel 模板格式比对结果】:\n" + "\n".join(tpl_lines)

        role_desc = SCORING_DIM_LABELS.get(criterion.dim_type, "综合评审")
        user_prompt = (
            f"【评审分工】: {role_desc}（{'技术评分表' if criterion.table_type == 'technical' else '总评分表'}）\n"
            f"【评分项编号】: {criterion.criterion_id}\n"
            f"【一级/二级指标】: {criterion.category} — {criterion.title}\n"
            f"【该项满分】: {criterion.max_score:g} 分\n"
            f"【评分细则与档位标准】: {criterion.scoring_rules}\n"
            f"【出处】: {criterion.tender_source}\n"
            f"【是否可仅凭标书文档客观评分】: {'是' if criterion.evaluable_from_bid else '否（涉及报价基准价或现场POC演示，需按规则标注 estimated/not_evaluable）'}\n\n"
            f"【一、从官方招标文件检索到的对应要求内容】:\n{tender_ctx}\n\n"
            f"【二、从我方投标响应文件检索到的对应内容】:\n{response_ctx}"
            f"{tpl_note}\n\n"
            f"【响应文件章节目录速览】:\n{response_outline[:5000]}"
        )

        res_json, used_model, _ = await LLM_GATEWAY.chat_json(
            project_id=project_id,
            role="text_worker",
            system_prompt=SCORING_WORKER_SYSTEM_PROMPT,
            user_prompt=user_prompt,
            temperature=0.1,
            max_tokens=4096,
        )

        # Check if response follows scoring schema (graceful fallback for legacy test mocks)
        has_score_payload = any(
            k in res_json for k in ("awarded_score", "score_status", "rationale", "score_tier")
        )
        sec_by_id = {s.section_id: s for s in response_ast.sections}

        if has_score_payload:
            raw_status = str(res_json.get("score_status", "scored")).lower().strip()
            if raw_status not in ("scored", "estimated", "not_evaluable"):
                raw_status = "scored"
            raw_award = res_json.get("awarded_score")
            awarded: float | None = None
            if raw_status != "not_evaluable" and raw_award is not None:
                parsed_num = _parse_awarded_score(raw_award, criterion.max_score)
                if parsed_num is not None:
                    awarded = round(max(0.0, min(criterion.max_score, parsed_num)), 1)
            if raw_status == "estimated" and awarded is None:
                raw_status = "not_evaluable"
            elif raw_status == "scored" and awarded is None:
                awarded = 0.0
            # Price / POC cannot be definitively scored from the bid alone (baseline price & live demo are
            # unknown): a positive LLM score is a simulation, so keep it out of the strictly-evaluated subtotal.
            if not criterion.evaluable_from_bid and raw_status == "scored" and (awarded or 0) > 0:
                raw_status = "estimated"

            raw_sids = _normalize_section_ids(res_json.get("matched_section_ids"))
            matched_refs: list[MatchedSectionRef] = []
            matched_secs: list[SectionNode] = []
            for sid in raw_sids:
                if sid in sec_by_id and all(m.section_id != sid for m in matched_refs):
                    s_obj = sec_by_id[sid]
                    matched_secs.append(s_obj)
                    matched_refs.append(
                        MatchedSectionRef(
                            section_id=s_obj.section_id,
                            breadcrumb=s_obj.breadcrumb,
                            page_label=s_obj.page_label,
                        )
                    )

            media_source_secs: list[SectionNode]
            if not matched_refs and response_hits and (awarded or 0) > 0:
                top_r = response_hits[0]
                matched_refs.append(
                    MatchedSectionRef(
                        section_id=top_r.section_id,
                        breadcrumb=top_r.breadcrumb,
                        page_label=top_r.page_label,
                    )
                )
                media_source_secs = response_hits[:4]
            else:
                media_source_secs = matched_secs
            vision_sample_ids, collected_media_ids, total_media_cnt = select_vision_media_ids(
                media_source_secs, max_images=5, pool_limit=12
            )
            score_tier = str(res_json.get("score_tier") or "").strip()[:24]
            tender_ev = str(res_json.get("tender_evidence") or "").strip()[:240]
            resp_ev = str(res_json.get("response_evidence") or "").strip()[:320]
            rationale = str(res_json.get("rationale") or "").strip()[:360]
            tip = str(res_json.get("improvement_tip") or "").strip()[:260]
        else:
            # Graceful deterministic fallback when mock LLM returns compliance JSON instead of scoring JSON
            comp_st = str(res_json.get("compliance_status", "partial")).lower().strip()
            ratio = 0.85 if comp_st == "passed" else (0.45 if comp_st == "partial" else 0.0)
            raw_status = "estimated" if (criterion.dim_type in ("price", "poc") and ratio > 0) else "scored"
            awarded = round(criterion.max_score * ratio, 1)
            matched_refs = [
                MatchedSectionRef(
                    section_id=response_hits[0].section_id,
                    breadcrumb=response_hits[0].breadcrumb,
                    page_label=response_hits[0].page_label,
                )
            ] if response_hits else []
            vision_sample_ids, collected_media_ids, total_media_cnt = select_vision_media_ids(
                response_hits[:1], max_images=5, pool_limit=12
            )
            score_tier = "良好" if ratio >= 0.8 else ("待补充" if ratio > 0 else "缺项")
            tender_ev = tender_hits[0].breadcrumb if tender_hits else criterion.tender_source
            resp_ev = str(res_json.get("evidence_excerpt") or (response_hits[0].breadcrumb if response_hits else ""))[:240]
            rationale = str(res_json.get("conclusion") or f"依据响应覆盖度模拟评分 {awarded:g}/{criterion.max_score:g} 分。")[:320]
            tip = str(res_json.get("remediation") or "")[:240]

        # Hard deterministic guard: if matched section has fatal placeholder/blank on Price or key table, cap score!
        has_fatal_blank = False
        for mref in matched_refs:
            for d in det_by_sec.get(mref.section_id, []):
                if d.severity == "fatal" and d.rule_type in ("placeholder_text", "empty_section", "empty_table_cell"):
                    has_fatal_blank = True
                    break
        if has_fatal_blank and awarded is not None:
            if criterion.dim_type == "price":
                awarded = 0.0
                raw_status = "scored"
                score_tier = "未填写/待补充"
                if "待补充" not in rationale and "留空" not in rationale:
                    rationale = f"检测到报价表存在待补充/空白单元格，按零分预警计。{rationale}"
            elif awarded > criterion.max_score * 0.6:
                awarded = round(criterion.max_score * 0.5, 1)
                rationale = f"对应章节存在待补充/空白预警，已扣减模拟得分。{rationale}"

        # Optional multimodal verification for certificate/case scoring criteria
        vision_verified = False
        vision_note = ""
        models_chain = [used_model]
        if criterion.requires_vision and (awarded or 0) > 0:
            if not collected_media_ids:
                vision_sample_ids, collected_media_ids, total_media_cnt = select_vision_media_ids(
                    response_hits[:5], max_images=5, pool_limit=12
                )

            if not collected_media_ids:
                vision_note = "该评分项需图片证明，但未检测到内嵌扫描件，已下调得分。"
                if awarded is not None:
                    awarded = round(min(awarded, criterion.max_score * 0.3), 1)
            elif LLM_GATEWAY.has_configured_key("vision_worker"):
                jpeg_paths: list[Path] = []
                for mid in vision_sample_ids[:5]:
                    jp = await asyncio.to_thread(extract_media_jpeg, response_ast, mid, 1024, 78)
                    if jp and jp.exists():
                        jpeg_paths.append(jp)
                if jpeg_paths:
                    try:
                        sample_desc = (
                            f"相关章节共含 {total_media_cnt} 张图，以下已附上全部 {len(jpeg_paths)} 张证明图片核验。"
                            if len(jpeg_paths) >= total_media_cnt
                            else f"相关章节共含 {total_media_cnt} 张图，以下按首/中/尾均匀抽样附 {len(jpeg_paths)} 张代表性证明图片核验。"
                        )
                        v_prompt = (
                            f"【评分核验项】: {criterion.title}（满分 {criterion.max_score:g} 分）\n"
                            f"【评分细则】: {criterion.scoring_rules[:300]}\n"
                            f"【所在章节】: {' / '.join(m.breadcrumb for m in matched_refs[:2])}\n"
                            f"{sample_desc}"
                        )
                        v_res, v_model, _ = await LLM_GATEWAY.chat_json(
                            project_id=project_id,
                            role="vision_worker",
                            system_prompt=VISION_WORKER_SYSTEM_PROMPT,
                            user_prompt=v_prompt,
                            image_paths=jpeg_paths,
                            temperature=0.1,
                            max_tokens=2048,
                        )
                        vision_verified = True
                        vision_note = str(v_res.get("vision_note") or "").strip()[:120]
                        downgrade = str(v_res.get("downgrade_to", "keep")).lower().strip()
                        if downgrade == "missing" and awarded is not None:
                            awarded = 0.0
                        elif downgrade == "partial" and awarded is not None:
                            awarded = round(min(awarded, criterion.max_score * 0.5), 1)
                        if v_model not in models_chain:
                            models_chain.append(v_model)
                    except Exception as v_exc:
                        vision_note = f"已定位 {len(collected_media_ids)} 张图（视觉跳过：{str(v_exc)[:40]}）"

        elapsed_sec = time.perf_counter() - t_start
        criterion.score_status = raw_status  # type: ignore[assignment]
        criterion.awarded_score = awarded
        criterion.score_tier = score_tier
        criterion.matched_sections = matched_refs
        criterion.tender_evidence = tender_ev
        criterion.response_evidence = resp_ev
        criterion.media_ids = collected_media_ids
        criterion.vision_verified = vision_verified
        criterion.vision_note = vision_note
        criterion.rationale = rationale
        criterion.improvement_tip = tip
        criterion.scored_by_model = " + ".join(models_chain)
        criterion.duration_ms = int(elapsed_sec * 1000)

        EVENT_BUS.record_item_finished(project_id, elapsed_sec)
        updated_plan = update_scoring_criterion(project_id, criterion)
        if updated_plan:
            await EVENT_BUS.emit(project_id, "scoring_plan_updated", updated_plan.model_dump())
        return criterion

    except asyncio.CancelledError:
        criterion.score_status = "pending"
        updated_plan = update_scoring_criterion(project_id, criterion)
        if updated_plan:
            await EVENT_BUS.emit(project_id, "scoring_plan_updated", updated_plan.model_dump())
        raise
    except Exception as exc:
        elapsed_sec = time.perf_counter() - t_start
        criterion.score_status = "failed"
        criterion.awarded_score = None
        criterion.rationale = f"评分执行异常：{str(exc)[:160]}"
        criterion.duration_ms = int(elapsed_sec * 1000)
        EVENT_BUS.record_item_finished(project_id, elapsed_sec)
        updated_plan = update_scoring_criterion(project_id, criterion)
        if updated_plan:
            await EVENT_BUS.emit(project_id, "scoring_plan_updated", updated_plan.model_dump())
        return criterion


def _clamped(c: ScoringCriterionItem) -> float:
    """Per-criterion clamp to [0, max_score] so one over-max item cannot mask another item's loss."""
    return max(0.0, min(float(c.max_score), float(c.awarded_score or 0.0)))


def _to_dec(val: float | int | Decimal) -> Decimal:
    return val if isinstance(val, Decimal) else Decimal(str(val))


def _rhu(val: float | int | Decimal, places: int = 1) -> float:
    """Deterministic Decimal ROUND_HALF_UP helper to avoid Python banker's-rounding display drift."""
    d = _to_dec(val)
    q = Decimal("1") if places <= 0 else Decimal("1." + "0" * places)
    return float(d.quantize(q, rounding=ROUND_HALF_UP))


def aggregate_scoring_summary(plan: ScoringPlan) -> ScoringSummary:
    """Deterministically compute Technical score, Weighted Overall Dimension scores, and Final Score."""
    dim_summaries: list[ScoringDimensionSummary] = []
    estimated_dims: list[str] = []

    final_score_dec = Decimal("0")
    final_max_dec = Decimal("0")
    evaluated_score_dec = Decimal("0")
    evaluated_max_dec = Decimal("0")
    failed_weighted_max_dec = Decimal("0")

    tech_raw_scored_dec = Decimal("0")
    tech_raw_max_dec = Decimal("0")
    tech_weighted_scored_dec = Decimal("0")
    tech_weighted_max_dec = Decimal("0")

    enabled_criteria = [c for c in plan.criteria if c.enabled]
    total_criteria = len(enabled_criteria)
    scored_criteria = sum(
        1 for c in enabled_criteria if c.score_status in ("scored", "estimated", "not_evaluable")
    )
    failed_criteria = sum(1 for c in enabled_criteria if c.score_status == "failed")

    for dim in plan.overall_dimensions:
        children = [c for c in enabled_criteria if c.dimension_id == dim.dim_id]
        raw_max_dec = (
            sum((_to_dec(c.max_score) for c in children), Decimal("0"))
            if children
            else _to_dec(dim.raw_max_score)
        )
        if raw_max_dec <= 0:
            raw_max_dec = max(Decimal("0"), _to_dec(dim.raw_max_score))

        scored_children = [
            c for c in children if c.awarded_score is not None and c.score_status in ("scored", "estimated")
        ]
        only_strict_scored = [
            c for c in children if c.awarded_score is not None and c.score_status == "scored"
        ]
        failed_children = [c for c in children if c.score_status == "failed"]
        has_estimated = any(c.score_status == "estimated" and c.awarded_score is not None for c in children)
        all_not_eval = bool(children) and all(
            c.score_status == "not_evaluable" or (c.score_status == "estimated" and c.awarded_score is None)
            for c in children
        )

        raw_scored_dec = sum((_to_dec(_clamped(c)) for c in scored_children), Decimal("0"))
        if raw_max_dec > 0 and raw_scored_dec > raw_max_dec:
            raw_scored_dec = raw_max_dec

        w_max_dec = (
            _to_dec(dim.weighted_max_score)
            if dim.weighted_max_score > 0
            else (raw_max_dec * _to_dec(dim.weight))
        )
        w_score_dec = (raw_scored_dec / raw_max_dec) * w_max_dec if raw_max_dec > 0 else Decimal("0")
        rate_pct = (
            _rhu((raw_scored_dec / raw_max_dec) * Decimal("100"), 1)
            if raw_max_dec > 0
            else 0.0
        )

        dim_status: Literal["scored", "estimated", "partial", "not_evaluable"]
        dim_note = ""
        if not children:
            # Every criterion of this dimension was skipped (or none exists): never report it as "scored"
            dim_status = "not_evaluable"
            dim_note = "已跳过"
            estimated_dims.append(dim.name)
        elif all_not_eval:
            dim_status = "not_evaluable"
            dim_note = "待现场/开标评定"
            estimated_dims.append(dim.name)
        elif failed_children:
            dim_status = "partial"
            dim_note = f"已评 {len(scored_children)}/{len(children)} 项（{len(failed_children)} 项评分异常）"
            if has_estimated:
                estimated_dims.append(dim.name)
        elif has_estimated:
            dim_status = "estimated"
            dim_note = "含基准模拟估算"
            estimated_dims.append(dim.name)
        elif len(scored_children) < len(children):
            dim_status = "partial"
            dim_note = f"已评 {len(scored_children)}/{len(children)} 项"
        else:
            dim_status = "scored"

        dim_summaries.append(
            ScoringDimensionSummary(
                dim_id=dim.dim_id,
                name=dim.name,
                dim_type=dim.dim_type,
                raw_scored=_rhu(raw_scored_dec, 2),
                raw_max_score=_rhu(raw_max_dec, 2),
                weight=dim.weight,
                weighted_score=_rhu(w_score_dec, 1),
                weighted_max_score=_rhu(w_max_dec, 2),
                score_rate_pct=rate_pct,
                status=dim_status,
                item_count=len(children),
                scored_count=len(scored_children),
                note=dim_note,
            )
        )

        final_max_dec += w_max_dec
        final_score_dec += w_score_dec

        if dim.dim_type == "technical" or dim.linked_table == "technical":
            tech_raw_scored_dec += raw_scored_dec
            tech_raw_max_dec += raw_max_dec
            tech_weighted_scored_dec += w_score_dec
            tech_weighted_max_dec += w_max_dec

        # Strictly evaluated subtotal (excluding estimated / not_evaluable / failed items)
        strict_raw_max_dec = sum((_to_dec(c.max_score) for c in only_strict_scored), Decimal("0"))
        strict_raw_scored_dec = sum((_to_dec(_clamped(c)) for c in only_strict_scored), Decimal("0"))
        if raw_max_dec > 0 and strict_raw_max_dec > 0:
            evaluated_max_dec += (strict_raw_max_dec / raw_max_dec) * w_max_dec
            evaluated_score_dec += (strict_raw_scored_dec / raw_max_dec) * w_max_dec

        # Weighted max points lost to API/execution failures (not bid quality)
        failed_raw_max_dec = sum((_to_dec(c.max_score) for c in failed_children), Decimal("0"))
        if raw_max_dec > 0 and failed_raw_max_dec > 0:
            failed_weighted_max_dec += (failed_raw_max_dec / raw_max_dec) * w_max_dec

    final_score = _rhu(final_score_dec, 1)
    effective_final_max_dec = final_max_dec if final_max_dec > 0 else _to_dec(plan.total_max_score or 100.0)
    final_max_score = _rhu(effective_final_max_dec, 1)
    final_rate = (
        _rhu((final_score_dec / effective_final_max_dec) * Decimal("100"), 1)
        if effective_final_max_dec > 0
        else 0.0
    )
    evaluated_rate_pct = (
        _rhu((evaluated_score_dec / evaluated_max_dec) * Decimal("100"), 1)
        if evaluated_max_dec > 0
        else 0.0
    )
    is_complete = failed_criteria == 0

    if not is_complete:
        if evaluated_max_dec > 0:
            if evaluated_rate_pct >= 85.0:
                grade_label = "评分不完整（已评优秀）"
            elif evaluated_rate_pct >= 75.0:
                grade_label = "评分不完整（已评良好）"
            elif evaluated_rate_pct >= 60.0:
                grade_label = "评分不完整（已评一般）"
            else:
                grade_label = "评分不完整（已评偏低）"
        else:
            grade_label = "评分不完整"
    else:
        # Grade classification based on final rate (or evaluated rate when external portion is not_evaluable/partial)
        grade_basis = final_rate
        if evaluated_max_dec > 0 and any(ds.status in ("not_evaluable", "partial") for ds in dim_summaries):
            grade_basis = evaluated_rate_pct

        if grade_basis >= 85.0:
            grade_label = "优秀"
        elif grade_basis >= 75.0:
            grade_label = "良好"
        elif grade_basis >= 60.0:
            grade_label = "中等"
        else:
            grade_label = "偏低"

    # Identify top deduction items sorted by absolute point loss (never blame execution-failed items!)
    deductions: list[tuple[float, str]] = []
    for c in enabled_criteria:
        if c.awarded_score is None or c.score_status in ("not_evaluable", "failed"):
            continue
        awarded_c = _clamped(c)
        loss = _rhu(_to_dec(c.max_score) - _to_dec(awarded_c), 1)
        if loss >= 0.5:
            deductions.append(
                (
                    loss,
                    f"{c.title}（{awarded_c:g}/{c.max_score:g}分，扣 {loss:g} 分）：{c.rationale[:80]}",
                )
            )
    deductions.sort(key=lambda x: x[0], reverse=True)

    return ScoringSummary(
        source=plan.source,
        source_label=plan.source_label,
        source_note=plan.source_note,
        scoring_mode=plan.scoring_mode,
        final_score=final_score,
        final_max_score=final_max_score,
        final_rate_pct=final_rate,
        grade_label=grade_label,
        technical_score=_rhu(tech_raw_scored_dec, 1),
        technical_max_score=_rhu(tech_raw_max_dec, 1),
        technical_weighted_score=_rhu(tech_weighted_scored_dec, 1),
        technical_weighted_max=_rhu(tech_weighted_max_dec, 1),
        evaluated_score=_rhu(evaluated_score_dec, 1),
        evaluated_max_score=_rhu(evaluated_max_dec, 1),
        evaluated_rate_pct=evaluated_rate_pct,
        dimension_summaries=dim_summaries,
        estimated_dimensions=list(dict.fromkeys(estimated_dims)),
        top_deductions=[text for _, text in deductions[:6]],
        total_criteria=total_criteria,
        scored_criteria=scored_criteria,
        failed_criteria=failed_criteria,
        failed_weighted_max=_rhu(failed_weighted_max_dec, 1),
        is_complete=is_complete,
    )
