"""Deterministic format consistency comparator between Tender embedded Excel templates and Bid Response content."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Literal

from backend.parsers.excel_parser import (
    NOTE_ROW_RE,
    classify_summary_row,
    detect_effective_headers,
    is_note_or_banner_row,
)
from backend.parsers.models import (
    DeterministicFinding,
    DocumentAST,
    EmbeddedSpreadsheet,
    EmbeddedSpreadsheetSheet,
    TemplateFormatComparison,
    TemplateFormatDiff,
)

PLACEHOLDER_RE = re.compile(
    r"(待补充|待填写|待提供|待完善|待确认|待更新|待粘贴|【待[^】]{0,8}】|\(待[^)]{0,8}\)|（待[^）]{0,8}）|TODO|TBD|XXXX+)",
    re.IGNORECASE,
)

SCORING_ONLY_HINTS = ("评分表", "评分标准", "评分细则", "评标办法", "评标方法", "打分表", "评分办法", "评审标准")
SCORING_VALUE_COL_HINTS = ("分值", "分数", "权重", "满分", "最高分", "配分", "得分", "占比")
SCORING_CRIT_COL_HINTS = ("评分", "评审", "打分", "指标", "标准", "细则", "维度", "评标", "考核", "评价")
TEMPLATE_FORCE_HINTS = ("报价", "偏离", "满足", "清单", "响应", "模板", "格式", "明细", "人员", "业绩", "硬件", "配置")
GENERIC_SHEET_NAME_RE = re.compile(r"^(sheet\s*\d+|工作表\s*\d+|表\s*\d+)$", re.IGNORECASE)
FATAL_TEMPLATE_HINTS = ("报价", "开标一览", "价格", "分项", "偏离", "满足情况")
GENERIC_HEADERS = {"序号", "编号", "备注", "说明", "no", "id"}
SUMMARY_ROW_PREFIXES = ("合计", "总计", "小计", "总报价", "项目报价", "大写", "小写", "税后", "含税")
REQUIRED_MARK_RE = re.compile(r"[*★☆▲△※#＃]+")


def _norm_header(text: str) -> str:
    """Normalize header cell text for robust comparison across fullwidth/whitespace/line-break variants.

    NFKC folds full-width letters/digits/punctuation (（）：／％Ａ１ -> ()/:%A1); mandatory markers
    such as '*' / '★' / '▲' and trailing colons are dropped so '*单价(元)：' matches '单价（元）'.
    """
    s = unicodedata.normalize("NFKC", text or "").strip().lower()
    s = REQUIRED_MARK_RE.sub("", s)
    s = s.replace("、", "").replace("【", "(").replace("】", ")").replace("[", "(").replace("]", ")")
    s = re.sub(r"[\s\u3000/\\|_\-]+", "", s)
    s = s.rstrip(":")
    return s


def _norm_header_core(text: str) -> str:
    """Header core without parenthetical unit suffixes like (元) / (万元) for near-match detection."""
    s = _norm_header(text)
    return re.sub(r"\([^)]*\)", "", s)


_UNIT_EXACT = frozenset({"万元", "元", "%", "人天", "人月", "天", "月", "年", "台", "套", "个", "项", "人", "次"})
_UNIT_PREFIX_RE = re.compile(r"^(?:单位\s*[:：]\s*|人民币\s*|rmb\s*|含税\s*|不含税\s*|税前\s*|税后\s*)+", re.I)


def _unit_of(text: str) -> str:
    """Return an explicit measurement unit declared inside a header's parenthetical, e.g. '单价(万元)' -> '万元'.

    Uses strict token matching after splitting clauses and stripping currency/tax qualifiers so ordinary
    parenthetical notes like '单价(人民币)', '单价(含平台费)', '总价(分项汇总)', '报价(不含配套)' never
    trigger false unit-mismatch errors.
    """
    norm = unicodedata.normalize("NFKC", text or "").strip().lower()
    norm = norm.replace("【", "(").replace("】", ")").replace("[", "(").replace("]", ")")
    for inner in re.findall(r"\(([^)]*)\)", norm):
        for clause in re.split(r"[,，;；、\s]+", inner.strip()):
            cand = _UNIT_PREFIX_RE.sub("", clause.strip()).strip(":：")
            if not cand:
                continue
            if cand in _UNIT_EXACT:
                return cand
            if "/" in cand:
                parts = [p.strip() for p in cand.split("/") if p.strip()]
                if len(parts) == 2 and all(p in _UNIT_EXACT for p in parts):
                    return f"{parts[0]}/{parts[1]}"
    return ""


def _logical_headers(raw_headers: list[str]) -> list[str]:
    """Collapse consecutive duplicate strings created by horizontal merged-cell expansion."""
    out: list[str] = []
    prev_norm = None
    for h in raw_headers:
        clean = h.strip()
        n = _norm_header(clean)
        if not clean:
            # Keep empty placeholder only if surrounded by non-empty headers
            out.append("")
            prev_norm = ""
            continue
        if n == prev_norm:
            continue
        out.append(clean)
        prev_norm = n
    # Trim trailing blank header cells
    while out and not out[-1].strip():
        out.pop()
    return out


def _char_bigrams(text: str) -> set[str]:
    cleaned = re.sub(r"[^\u4e00-\u9fa5A-Za-z0-9]+", "", (text or "").lower())
    if not cleaned:
        return set()
    if len(cleaned) == 1:
        return {cleaned}
    return {cleaned[i : i + 2] for i in range(len(cleaned) - 1)}


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / float(len(a | b))


def _extract_fixed_row_labels(rows: list[list[str]], header_row_idx: int) -> list[str]:
    """Extract non-trivial template row labels (e.g. '实施评估报价', '产品报价', '合计') below header."""
    labels: list[str] = []
    seen: set[str] = set()
    for r in rows[header_row_idx + 1 :]:
        first_cell = next((c.strip() for c in r if c.strip()), "")
        if NOTE_ROW_RE.match(unicodedata.normalize("NFKC", first_cell)):
            continue
        # Pick the first descriptive text cell (skipping pure sequence numbers like 1, 2, 3)
        chosen = ""
        for cell in r[:3]:
            c = cell.strip()
            if not c or re.fullmatch(r"\d+(?:\.\d+)?", c):
                continue
            if len(c) >= 2:
                chosen = c
                break
        if not chosen:
            continue
        norm = _norm_header(chosen)
        if norm and norm not in seen and len(chosen) <= 32:
            seen.add(norm)
            labels.append(chosen)
    return labels


def _is_pure_scoring_rubric_sheet(xls: EmbeddedSpreadsheet, sheet: EmbeddedSpreadsheetSheet) -> bool:
    """Avoid treating an embedded buyer scoring rubric as a bidder fill-in template."""
    sheet_name = sheet.sheet_name or ""
    hdr_blob = " ".join(sheet.headers)
    has_scoring_sheet_name = any(k in sheet_name for k in SCORING_ONLY_HINTS)
    has_template_hdr = any(k in hdr_blob for k in ("单价", "合价", "总价", "数量", "税率", "偏离", "规格", "型号"))
    has_scoring_cols = (
        not has_template_hdr
        and any(k in hdr_blob for k in SCORING_VALUE_COL_HINTS)
        and any(k in hdr_blob for k in SCORING_CRIT_COL_HINTS)
    )
    if (has_scoring_sheet_name and not has_template_hdr) or has_scoring_cols:
        return True
    if any(k in sheet_name for k in TEMPLATE_FORCE_HINTS):
        return False
    banner_blob = " ".join(
        c.strip() for r in sheet.rows[: sheet.header_row_idx] for c in r if c.strip()
    )
    if not has_template_hdr and any(k in banner_blob for k in SCORING_ONLY_HINTS):
        return True
    title_blob = f"{xls.filename} {xls.context_text} {xls.breadcrumb}"
    if any(k in title_blob for k in TEMPLATE_FORCE_HINTS):
        return False
    return any(k in title_blob for k in SCORING_ONLY_HINTS)


@dataclass
class _CandidateResponseTable:
    source: Literal["embedded_excel", "word_table"]
    label: str
    section_id: str
    breadcrumb: str
    page_hint: str
    context_text: str
    rows: list[list[str]]
    header_row_idx: int
    headers: list[str]
    logical_headers: list[str]
    markdown: str


def _collect_response_candidates(response_ast: DocumentAST) -> list[_CandidateResponseTable]:
    candidates: list[_CandidateResponseTable] = []
    sec_by_id = {s.section_id: s for s in response_ast.sections}

    # 1. Embedded Excel sheets inside response document
    for xls in response_ast.embedded_spreadsheets:
        sec = sec_by_id.get(xls.section_id)
        bc = xls.breadcrumb or (sec.breadcrumb if sec else "响应文档附件")
        page = xls.page_hint or (sec.page_label if sec else "")
        for sheet in xls.sheets:
            candidates.append(
                _CandidateResponseTable(
                    source="embedded_excel",
                    label=f"附件 {xls.filename} / {sheet.sheet_name}",
                    section_id=xls.section_id or (sec.section_id if sec else "sec_0000"),
                    breadcrumb=bc,
                    page_hint=page,
                    context_text=f"{xls.filename} {sheet.sheet_name} {xls.context_text} {bc}",
                    rows=sheet.rows,
                    header_row_idx=sheet.header_row_idx,
                    headers=sheet.headers,
                    logical_headers=_logical_headers(sheet.headers),
                    markdown=sheet.markdown,
                )
            )

    # 2. Regular Word/PDF tables inside response sections
    for sec in response_ast.sections:
        for tbl in sec.tables:
            if not tbl.rows or tbl.col_count < 2:
                continue
            h_idx, hdrs = detect_effective_headers(tbl.rows)
            if not hdrs:
                hdrs = tbl.headers
            candidates.append(
                _CandidateResponseTable(
                    source="word_table",
                    label=f"正文表格 {tbl.table_id} ({sec.title[:22]})",
                    section_id=sec.section_id,
                    breadcrumb=sec.breadcrumb,
                    page_hint=tbl.page_hint or sec.page_label,
                    context_text=f"{sec.breadcrumb} {sec.title} {' '.join(sec.paragraphs[:2])[:120]}",
                    rows=tbl.rows,
                    header_row_idx=h_idx,
                    headers=hdrs,
                    logical_headers=_logical_headers(hdrs),
                    markdown=tbl.markdown,
                )
            )

    return candidates


def _weighted_header_sim(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    def _w(tok: str) -> float:
        return 0.25 if tok in GENERIC_HEADERS else 1.0
    inter = sum(_w(t) for t in (a & b))
    union = sum(_w(t) for t in (a | b))
    return inter / union if union > 0 else 0.0


def _score_candidate_match(
    tender_xls: EmbeddedSpreadsheet,
    tender_sheet: EmbeddedSpreadsheetSheet,
    tender_logical_hdrs: list[str],
    tender_row_labels: list[str],
    cand: _CandidateResponseTable,
) -> float:
    t_h_norms = {_norm_header(h) for h in tender_logical_hdrs if h.strip()}
    c_h_norms = {_norm_header(h) for h in cand.logical_headers if h.strip()}
    t_h_cores = {_norm_header_core(h) for h in tender_logical_hdrs if h.strip()}
    c_h_cores = {_norm_header_core(h) for h in cand.logical_headers if h.strip()}

    exact_hdr_sim = _weighted_header_sim(t_h_norms, c_h_norms)
    core_hdr_sim = _weighted_header_sim(t_h_cores, c_h_cores)
    hdr_sim = max(exact_hdr_sim, core_hdr_sim * 0.92)

    # Require at least one non-generic header overlap OR strong row/context alignment
    domain_overlap = (t_h_cores & c_h_cores) - GENERIC_HEADERS

    # Context/title similarity (filename + sheet name + tender section vs response section/filename)
    t_ctx = f"{tender_xls.filename} {tender_sheet.sheet_name} {tender_xls.context_text} {tender_xls.breadcrumb}"
    ctx_sim = _jaccard(_char_bigrams(t_ctx), _char_bigrams(cand.context_text))

    # Direct sheet-name alignment bonus (prevents long shared workbook paths from diluting distinct sheet names)
    sheet_bonus = 0.0
    sname_raw = (tender_sheet.sheet_name or "").strip()
    if sname_raw and not GENERIC_SHEET_NAME_RE.match(sname_raw):
        sname_norm = _norm_header(sname_raw)
        cand_ctx_norm = _norm_header(cand.context_text)
        if len(sname_norm) >= 2 and sname_norm in cand_ctx_norm:
            sheet_bonus = 0.08

    # Row label overlap (for fixed-row templates like 报价明细表)
    cand_row_labels = _extract_fixed_row_labels(cand.rows, cand.header_row_idx)
    t_r_set = {_norm_header(x) for x in tender_row_labels}
    c_r_set = {_norm_header(x) for x in cand_row_labels}
    row_sim = _jaccard(t_r_set, c_r_set) if (t_r_set and c_r_set) else 0.0

    if not domain_overlap and row_sim < 0.25 and ctx_sim < 0.35:
        return 0.0

    # Mild bonus if response also provided an embedded Excel
    src_bonus = 0.05 if cand.source == "embedded_excel" else 0.0
    return hdr_sim * 0.62 + ctx_sim * 0.23 + row_sim * 0.15 + src_bonus + sheet_bonus


def _compare_headers_and_structure(
    tender_xls: EmbeddedSpreadsheet,
    tender_sheet: EmbeddedSpreadsheetSheet,
    cand: _CandidateResponseTable,
    similarity: float,
    comp_id: str,
) -> TemplateFormatComparison:
    t_logical = _logical_headers(tender_sheet.headers)
    c_logical = cand.logical_headers
    is_fatal_tpl = any(
        k in f"{tender_xls.filename} {tender_sheet.sheet_name} {tender_xls.context_text} {tender_xls.breadcrumb}"
        for k in FATAL_TEMPLATE_HINTS
    )
    sev_high: Literal["fatal", "warning"] = "fatal" if is_fatal_tpl else "warning"

    t_non_empty = [h for h in t_logical if h.strip()]
    c_non_empty = [h for h in c_logical if h.strip()]

    t_norm_list = [_norm_header(h) for h in t_non_empty]
    c_norm_list = [_norm_header(h) for h in c_non_empty]
    c_core_list = [_norm_header_core(h) for h in c_non_empty]

    diffs: list[TemplateFormatDiff] = []

    # 1. Column count diff (based on logical columns)
    if len(t_non_empty) != len(c_non_empty):
        diffs.append(
            TemplateFormatDiff(
                diff_type="column_count_mismatch",
                severity=sev_high,
                message=f"列数不一致：招标模板为 {len(t_non_empty)} 列，投标对应表格为 {len(c_non_empty)} 列。",
            )
        )

    # 2. One-to-one index-based matching (handles duplicate sub-headers like 单价/合价 accurately!)
    used_c_indices: set[int] = set()
    t_to_c: dict[int, int] = {}
    renamed_pairs: list[str] = []
    unit_pairs: list[str] = []

    # Pass A: exact normalized match in sequential order
    for t_idx, tn in enumerate(t_norm_list):
        for c_idx, cn in enumerate(c_norm_list):
            if c_idx not in used_c_indices and cn == tn:
                used_c_indices.add(c_idx)
                t_to_c[t_idx] = c_idx
                break

    # Pass B: core-header (without parenthetical unit) match for remaining unmatched columns
    missing_cols: list[str] = []
    for t_idx, th in enumerate(t_non_empty):
        if t_idx in t_to_c:
            continue
        tc = _norm_header_core(th)
        matched_c: int | None = None
        if tc:
            for c_idx, cc in enumerate(c_core_list):
                if c_idx not in used_c_indices and cc == tc:
                    matched_c = c_idx
                    break
        if matched_c is not None:
            used_c_indices.add(matched_c)
            t_to_c[t_idx] = matched_c
            pair_txt = f"「{th}」→「{c_non_empty[matched_c]}」"
            if _unit_of(th) and _unit_of(c_non_empty[matched_c]) and _unit_of(th) != _unit_of(c_non_empty[matched_c]):
                unit_pairs.append(pair_txt)
            else:
                renamed_pairs.append(pair_txt)
        else:
            missing_cols.append(th)

    extra_cols = [c_non_empty[c_idx] for c_idx in range(len(c_non_empty)) if c_idx not in used_c_indices]
    common_c_positions = [t_to_c[t_idx] for t_idx in range(len(t_non_empty)) if t_idx in t_to_c]

    if missing_cols:
        diffs.append(
            TemplateFormatDiff(
                diff_type="missing_columns",
                severity=sev_high,
                message=f"缺少招标模板规定列：{'、'.join(f'「{c}」' for c in missing_cols)}。",
            )
        )
    if extra_cols:
        diffs.append(
            TemplateFormatDiff(
                diff_type="extra_columns",
                severity="warning",
                message=f"投标表格新增了模板外列：{'、'.join(f'「{c}」' for c in extra_cols)}。",
            )
        )
    if unit_pairs:
        # 元 vs 万元 (or 台 vs 套) silently changes the meaning of every value in the column
        diffs.append(
            TemplateFormatDiff(
                diff_type="header_text_mismatch",
                severity=sev_high,
                message=f"计量单位与招标模板不一致：{'；'.join(unit_pairs)}。",
            )
        )
    if renamed_pairs:
        diffs.append(
            TemplateFormatDiff(
                diff_type="header_text_mismatch",
                severity="warning",
                message=f"列标题或单位表述存在差异：{'；'.join(renamed_pairs)}。",
            )
        )

    # 3. Column order check across matched columns
    if len(common_c_positions) >= 2 and common_c_positions != sorted(common_c_positions):
        diffs.append(
            TemplateFormatDiff(
                diff_type="column_order_mismatch",
                severity="warning",
                message="列顺序与招标 Excel 模板不一致，存在列位调换。",
            )
        )

    # 4. Fixed template row preservation check (only when template has explicit named rows)
    t_row_labels = _extract_fixed_row_labels(tender_sheet.rows, tender_sheet.header_row_idx)
    c_row_labels = _extract_fixed_row_labels(cand.rows, cand.header_row_idx)
    if t_row_labels:
        c_row_norm_set = {_norm_header(x) for x in c_row_labels}
        c_all_text_norm = _norm_header(" ".join(" ".join(r) for r in cand.rows[cand.header_row_idx + 1 :]))
        missing_rows = [
            lbl
            for lbl in t_row_labels
            if _norm_header(lbl) not in c_row_norm_set and _norm_header(lbl) not in c_all_text_norm
        ]
        # Only warn if a meaningful portion of template rows are fixed rows (not sample/fill-prompt rows)
        filtered_missing = [
            lbl
            for lbl in missing_rows
            if not any(w in lbl for w in ("示例", "样例", "填报说明", "备注", "请填写", "填写", "如：", "例如"))
            and not PLACEHOLDER_RE.search(lbl)
        ]
        if filtered_missing:
            sample_missing = "、".join(f"「{x}」" for x in filtered_missing[:6])
            more = f" 等 {len(filtered_missing)} 项" if len(filtered_missing) > 6 else ""
            diffs.append(
                TemplateFormatDiff(
                    diff_type="missing_template_rows",
                    severity="warning",
                    message=f"未匹配到招标模板预设行项：{sample_missing}{more}。",
                )
            )

    # 5. Placeholder & unfilled cells inside matched response table
    body_text = "\n".join(" ".join(r) for r in cand.rows[cand.header_row_idx + 1 :])
    m_ph = PLACEHOLDER_RE.search(body_text)
    if m_ph:
        diffs.append(
            TemplateFormatDiff(
                diff_type="placeholder_detected",
                severity=sev_high,
                message=f"对应表格内检测到未清理占位符「{m_ph.group(0)}」。",
            )
        )

    # Check empty required data cells in response rows (skipping summary/total rows whose mid columns are naturally blank)
    data_rows = cand.rows[cand.header_row_idx + 1 :]
    hdr_norm_row = [_norm_header(h) for h in cand.headers]
    empty_data_cells = 0
    for r in data_rows:
        non_empty_cells = [c.strip() for c in r if c.strip()]
        if not non_empty_cells:
            continue
        if is_note_or_banner_row(r):
            continue
        # Repeated header row (table continued across pages)
        if [_norm_header(c) for c in r] == hdr_norm_row:
            continue
        is_summary, summary_has_val = classify_summary_row(non_empty_cells)
        if is_summary:
            # Summary row (e.g. "合计" or "2 | 合计") only needs at least one filled value besides its label
            if not summary_has_val and len(r) >= 2:
                empty_data_cells += 1
            continue
        for c_idx, val in enumerate(r):
            hdr = cand.headers[c_idx] if c_idx < len(cand.headers) else ""
            if not val.strip() and hdr.strip() and not any(skip in hdr for skip in ("备注", "说明")):
                empty_data_cells += 1
    if empty_data_cells > 0:
        diffs.append(
            TemplateFormatDiff(
                diff_type="unfilled_cells",
                severity="warning",
                message=f"对应表格中存在 {empty_data_cells} 处非备注空白单元格，请确认是否漏填。",
            )
        )

    status: Literal["consistent", "inconsistent"] = "consistent" if not diffs else "inconsistent"
    if status == "consistent":
        summary = f"与招标附件《{tender_xls.filename} / {tender_sheet.sheet_name}》格式完全一致（{len(t_non_empty)} 列对齐）。"
    else:
        summary = f"发现 {len(diffs)} 处格式或填报差异：" + " ".join(d.message for d in diffs[:2])

    return TemplateFormatComparison(
        comparison_id=comp_id,
        tender_attachment_id=tender_xls.attachment_id,
        tender_filename=tender_xls.filename,
        tender_sheet_name=tender_sheet.sheet_name,
        tender_section=tender_xls.breadcrumb or tender_xls.context_text,
        tender_headers=t_non_empty,
        tender_row_count=tender_sheet.row_count,
        tender_col_count=len(t_non_empty),
        matched=True,
        match_source=cand.source,
        response_target_label=cand.label,
        response_section_id=cand.section_id,
        response_breadcrumb=cand.breadcrumb,
        response_page_hint=cand.page_hint,
        response_headers=c_non_empty,
        response_row_count=len(cand.rows),
        response_col_count=len(c_non_empty),
        status=status,
        similarity_score=round(similarity, 3),
        diffs=diffs,
        summary=summary,
    )


def compare_embedded_excel_formats(
    tender_ast: DocumentAST,
    response_ast: DocumentAST,
    target_lot: str | None = None,
) -> tuple[list[TemplateFormatComparison], list[DeterministicFinding]]:
    """Compare all embedded Excel templates in tender_ast against response_ast tables & embedded Excels."""
    if not tender_ast.embedded_spreadsheets:
        return [], []

    eff_lot = str(target_lot or response_ast.metadata.get("target_lot") or "").strip().upper()
    other_lot_prefixes: set[str] = set()
    if eff_lot and tender_ast.detected_lots:
        for ld in tender_ast.detected_lots:
            m = re.match(r"^([A-Z0-9]+)标段", ld)
            if m and m.group(1).upper() != eff_lot:
                code = m.group(1).upper()
                other_lot_prefixes.update(
                    {f"{code}标段", f"标段{code}", f"分标{code}", f"标号：{code}", f"标号:{code}"}
                )

    candidates = _collect_response_candidates(response_ast)
    ordered_tasks: list[
        tuple[
            Literal["parse_error", "sheet"],
            EmbeddedSpreadsheet,
            EmbeddedSpreadsheetSheet | None,
            list[str],
            list[str],
        ]
    ] = []

    for xls in tender_ast.embedded_spreadsheets:
        xls_lot_blob = f"{xls.breadcrumb or ''} {xls.context_text or ''} {xls.filename or ''}".upper()
        if other_lot_prefixes and any(op in xls_lot_blob for op in other_lot_prefixes):
            continue

        # Surface unparseable embedded spreadsheets so they are never silently ignored
        if not xls.sheets and xls.parse_error:
            ordered_tasks.append(("parse_error", xls, None, [], []))
            continue

        for sheet in xls.sheets:
            if other_lot_prefixes and any(op in (sheet.sheet_name or "").upper() for op in other_lot_prefixes):
                continue
            if sheet.col_count < 2 or _is_pure_scoring_rubric_sheet(xls, sheet):
                continue
            t_logical = _logical_headers(sheet.headers)
            t_non_empty = [h for h in t_logical if h.strip()]
            t_row_labels = _extract_fixed_row_labels(sheet.rows, sheet.header_row_idx)
            ordered_tasks.append(("sheet", xls, sheet, t_non_empty, t_row_labels))

    # Global greedy highest-similarity-first one-to-one assignment:
    # each response candidate table/sheet can satisfy at most one tender template sheet.
    match_threshold = 0.28
    sim_matrix: dict[tuple[int, int], float] = {}
    eligible_pairs: list[tuple[float, int, int]] = []
    for task_idx, (kind, xls, sheet, t_non_empty, t_row_labels) in enumerate(ordered_tasks):
        if kind != "sheet" or sheet is None:
            continue
        for cand_idx, cand in enumerate(candidates):
            sim = _score_candidate_match(xls, sheet, t_non_empty, t_row_labels, cand)
            sim_matrix[(task_idx, cand_idx)] = sim
            if sim >= match_threshold:
                eligible_pairs.append((sim, task_idx, cand_idx))

    eligible_pairs.sort(key=lambda pair: (-pair[0], pair[1], pair[2]))
    assigned_match: dict[int, tuple[int, float]] = {}
    claimed_candidates: set[int] = set()

    def _is_duplicate_of_matched_sibling(task_idx: int, cand_idx: int, sim: float) -> bool:
        """Prevent a duplicate response copy (e.g. embedded + pasted Word table) of an already-matched
        tender sheet from falsely satisfying an omitted sibling sheet with identical headers."""
        this_sheet = ordered_tasks[task_idx][2]
        if this_sheet is None:
            return False
        this_norm = _norm_header(this_sheet.sheet_name or "")
        cand_ctx_norm = _norm_header(candidates[cand_idx].context_text)
        if this_norm and not GENERIC_SHEET_NAME_RE.match(this_sheet.sheet_name or "") and this_norm in cand_ctx_norm:
            return False
        for other_idx in assigned_match:
            other_sheet = ordered_tasks[other_idx][2]
            if other_sheet is None:
                continue
            other_raw = (other_sheet.sheet_name or "").strip()
            if not other_raw or GENERIC_SHEET_NAME_RE.match(other_raw):
                continue
            other_norm = _norm_header(other_raw)
            if len(other_norm) < 3 or other_norm == this_norm or (this_norm and other_norm in this_norm):
                continue
            if other_norm in cand_ctx_norm and sim_matrix.get((other_idx, cand_idx), 0.0) > sim + 0.08:
                return True
        return False

    for sim, task_idx, cand_idx in eligible_pairs:
        if task_idx in assigned_match or cand_idx in claimed_candidates:
            continue
        if _is_duplicate_of_matched_sibling(task_idx, cand_idx, sim):
            continue
        assigned_match[task_idx] = (cand_idx, sim)
        claimed_candidates.add(cand_idx)

    comparisons: list[TemplateFormatComparison] = []
    findings: list[DeterministicFinding] = []
    comp_counter = 0

    for task_idx, (kind, xls, sheet, t_non_empty, _t_row_labels) in enumerate(ordered_tasks):
        comp_counter += 1
        comp_id = f"tpl_{comp_counter:03d}"

        if kind == "parse_error" or sheet is None:
            err_msg = f"招标内嵌 Excel 附件《{xls.filename}》未能正常解析（{xls.parse_error}），请人工核对格式。"
            comp = TemplateFormatComparison(
                comparison_id=comp_id,
                tender_attachment_id=xls.attachment_id,
                tender_filename=xls.filename,
                tender_sheet_name="解析失败",
                tender_section=xls.breadcrumb or xls.context_text,
                matched=False,
                match_source="none",
                status="missing",
                diffs=[
                    TemplateFormatDiff(
                        diff_type="missing_table",
                        severity="warning",
                        message=err_msg,
                    )
                ],
                summary=err_msg,
            )
            comparisons.append(comp)
            findings.append(
                DeterministicFinding(
                    finding_id=f"det_tpl_{comp_counter:03d}",
                    rule_type="template_format_mismatch",
                    severity="warning",
                    title=f"招标内嵌 Excel 附件解析受限：《{xls.filename}》",
                    detail=err_msg,
                    section_id="sec_0000",
                    breadcrumb=xls.breadcrumb or "招标附件",
                    page_hint=xls.page_hint or "未定位",
                    snippet=xls.parse_error[:200],
                )
            )
            continue

        match_info = assigned_match.get(task_idx)
        if match_info is not None:
            cand_idx, best_sim = match_info
            comp = _compare_headers_and_structure(xls, sheet, candidates[cand_idx], best_sim, comp_id)
        else:
            best_unclaimed_sim = max(
                (
                    sim_matrix.get((task_idx, ci), 0.0)
                    for ci in range(len(candidates))
                    if ci not in claimed_candidates
                ),
                default=0.0,
            )
            is_fatal_tpl = any(
                k in f"{xls.filename} {sheet.sheet_name} {xls.context_text} {xls.breadcrumb}"
                for k in FATAL_TEMPLATE_HINTS
            )
            miss_sev: Literal["fatal", "warning"] = "fatal" if is_fatal_tpl else "warning"
            comp = TemplateFormatComparison(
                comparison_id=comp_id,
                tender_attachment_id=xls.attachment_id,
                tender_filename=xls.filename,
                tender_sheet_name=sheet.sheet_name,
                tender_section=xls.breadcrumb or xls.context_text,
                tender_headers=t_non_empty,
                tender_row_count=sheet.row_count,
                tender_col_count=len(t_non_empty),
                matched=False,
                match_source="none",
                status="missing",
                similarity_score=round(best_unclaimed_sim, 3),
                diffs=[
                    TemplateFormatDiff(
                        diff_type="missing_table",
                        severity=miss_sev,
                        message=(
                            f"未在响应文件中匹配到与招标 Excel 附件《{xls.filename} / {sheet.sheet_name}》"
                            f"（表头：{'、'.join(t_non_empty[:6])}）对应的表格或内嵌表。"
                        ),
                    )
                ],
                summary=f"响应文件未找到招标 Excel 模板《{xls.filename} / {sheet.sheet_name}》对应内容。",
            )

        comparisons.append(comp)

        if comp.status != "consistent":
            top_sev: Literal["fatal", "warning", "info"] = (
                "fatal"
                if any(d.severity == "fatal" for d in comp.diffs)
                else ("warning" if any(d.severity == "warning" for d in comp.diffs) else "info")
            )
            findings.append(
                DeterministicFinding(
                    finding_id=f"det_tpl_{comp_counter:03d}",
                    rule_type="template_format_mismatch",
                    severity=top_sev,
                    title=(
                        f"未匹配招标 Excel 模板《{comp.tender_filename} / {comp.tender_sheet_name}》"
                        if comp.status == "missing"
                        else f"Excel 模板格式不一致：《{comp.tender_filename} / {comp.tender_sheet_name}》"
                    ),
                    detail=comp.summary,
                    section_id=comp.response_section_id or "sec_0000",
                    breadcrumb=comp.response_breadcrumb or "全篇模板比对",
                    page_hint=comp.response_page_hint or "未定位",
                    snippet=(
                        f"招标列：[{' | '.join(comp.tender_headers[:8])}]"
                        + (
                            f" vs 投标列：[{' | '.join(comp.response_headers[:8])}]"
                            if comp.response_headers
                            else ""
                        )
                    )[:220],
                )
            )

    return comparisons, findings
