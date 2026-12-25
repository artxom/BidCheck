"""Master Agent: single conversational entry point for 0-token precheck, tender planning, cancellation, and Q&A."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import Any

from backend.agents.scoring_engine import build_scoring_plan
from backend.agents.worker_engine import execute_inspection_workflow
from backend.config import is_reasoning_model
from backend.db import (
    append_message,
    get_project,
    get_settings,
    save_checklist,
    save_scoring_plan,
    update_project_fields,
)
from backend.llm.gateway import EVENT_BUS, LLM_GATEWAY
from backend.llm.prompts import MASTER_CHAT_SYSTEM_PROMPT, MASTER_PLANNER_SYSTEM_PROMPT
from backend.parsers.excel_parser import parse_excel_file
from backend.parsers.indexer import (
    SectionRetriever,
    build_lot_excluded_section_ids,
    build_response_outline_summary,
    build_tender_digest,
    parse_and_cache_document,
    run_deterministic_scanners,
    save_ast_cache,
)
from backend.parsers.models import DocumentAST, EmbeddedSpreadsheet
from backend.schemas import (
    ChatMessage,
    ChecklistItem,
    ProjectDetail,
    ScoringPlan,
    has_mandatory_clause_marker,
    normalize_category,
    normalize_risk_level,
)

_RISK_SEVERITY_ORDER: dict[str, int] = {"minor": 0, "score_loss": 1, "fatal": 2}
_CLAUSE_PREFIX_RE = re.compile(r"^\s*(?:第?[一二三四五六七八九十\d]+[条款项、.．)）]\s*|\(?\d+(?:\.\d+)*\)?[.、)）\s]*)")
_VISION_HINT_RE = re.compile(
    r"营业执照|扫描件|复印件|证书|认证|审计报告|财务报表|完税|社保|身份证|合同首页|签章页|软件著作权|ISO|CMMI",
    re.IGNORECASE,
)
_SPEC_CODE_RE = re.compile(r"[a-z]{2,}\d+[a-z0-9\-]*", re.IGNORECASE)
_TABLE_HEADER_HINTS = (
    "序号", "编号", "标识", "级别", "重要性", "类别", "分类", "名称",
    "指标", "要求", "需求", "说明", "描述", "分项", "单价", "合价",
    "数量", "单位", "备注", "满足", "响应", "偏离", "评分", "分值",
)
_STOP_WORDS = {
    "必须", "应当", "要求", "提供", "满足", "投标", "响应", "文件", "采购", "招标",
    "供应商", "项目", "系统", "支持", "具备", "符合", "实质性", "条款", "重要", "功能",
    "检查", "核查", "核验", "完整性", "情况", "说明", "相关", "内容",
}


def _norm_clause_tokens(text: str) -> set[str]:
    """Produce normalized CJK bigrams + ASCII words for deduplication and coverage matching."""
    cleaned = re.sub(r"[^\u4e00-\u9fa5A-Za-z0-9]+", " ", (text or "").lower())
    out: set[str] = set()
    for part in cleaned.split():
        if re.match(r"^[a-z0-9]+$", part):
            if len(part) >= 2:
                out.add(part)
        else:
            for asc in re.findall(r"[a-z0-9]{2,}", part):
                out.add(asc)
            cn = re.sub(r"[^\u4e00-\u9fa5]", "", part)
            if len(cn) == 1:
                continue
            for i in range(len(cn) - 1):
                bg = cn[i : i + 2]
                if bg not in _STOP_WORDS:
                    out.add(bg)
    return out


def _extract_keywords_from_clause(text: str, section_title: str = "") -> list[str]:
    """Extract compact Chinese/English keywords for retrieving a mandatory clause in the response doc."""
    clean = re.sub(r"[★▲•·*()（）【】\[\]《》“”\"'：:；;，,。.\d]+", " ", text)
    kws: list[str] = []
    # Preserve technical standards/codes like ISO27001, SM4, TPS, 7x24
    for code in re.findall(r"[A-Za-z]{2,}\d*[A-Za-z0-9\-]*", text):
        if len(code) >= 2 and code not in kws:
            kws.append(code)
    for phrase in re.findall(r"[\u4e00-\u9fa5]{2,8}", clean):
        if phrase in _STOP_WORDS:
            continue
        if phrase not in kws:
            kws.append(phrase)
        if len(kws) >= 6:
            break
    if section_title:
        st_clean = re.sub(r"^\s*[\d一二三四五六七八九十]+[、.．\s]*", "", section_title).strip()
        if st_clean and st_clean not in kws:
            kws.append(st_clean[:12])
    return kws[:6]


def _is_table_header_row(row: list[str]) -> bool:
    """Detect whether a table row is a column header row (even if a header cell includes ★/▲ like '★/▲标识')."""
    cells = [c.strip() for c in row if c and c.strip()]
    if len(cells) < 2:
        return False
    if any(len(c) > 22 for c in cells):
        return False
    hits = sum(1 for c in cells if any(h in c for h in _TABLE_HEADER_HINTS))
    return hits >= 2 or (cells[0] in ("序号", "编号", "项次", "项目") and hits >= 1)


def extract_mandatory_clauses(
    tender_ast: DocumentAST,
    target_lot: str | None = None,
    max_clauses: int = 30,
) -> list[dict[str, Any]]:
    """Deterministically extract ★ (substantive fatal) and ▲ (important) clauses from target-lot sections.

    Filters out symbol legend/meta-definition sentences (e.g. '标注“★”的技术指标发生实质性偏离视为无效').
    """
    excluded = build_lot_excluded_section_ids(tender_ast, target_lot, skip_contract=True)
    xls_by_id = {x.attachment_id: x for x in tender_ast.embedded_spreadsheets}
    found: list[dict[str, Any]] = []
    seen_norms: set[str] = set()

    def _add_clause(marker: str, text: str, sec_title: str, breadcrumb: str, page_label: str) -> None:
        raw = re.sub(r"\s+", " ", text).strip()
        if len(raw) < 6:
            return
        norm_key = re.sub(r"[^\u4e00-\u9fa5A-Za-z0-9]", "", raw.lower())[:60]
        if not norm_key or norm_key in seen_norms:
            return
        seen_norms.add(norm_key)

        body_clean = re.sub(r"^\s*\d+\s*\|\s*", "", raw)
        body_clean = re.sub(r"\s*\|\s*", " ", body_clean)
        body_for_title = re.sub(r"[★▲]+", "", _CLAUSE_PREFIX_RE.sub("", body_clean)).strip(" ：:；;，,。")
        title = f"{marker}{body_for_title[:24]}" if body_for_title else f"{marker}{sec_title[:24]}"
        cat: str = "procurement_req"
        bc_low = breadcrumb.lower()
        if any(k in bc_low for k in ("资格", "符合性", "须知", "公告", "无效")):
            cat = "qualification"
        elif any(k in bc_low for k in ("商务", "资信")):
            cat = "commercial_scoring"
        elif any(k in bc_low for k in ("评分", "评标")) and "技术" in bc_low:
            cat = "technical_scoring"
        elif any(k in bc_low for k in ("格式", "文书", "第四章")):
            cat = "format_redline"

        found.append(
            {
                "marker": marker,
                "risk_level": "fatal" if marker == "★" else "score_loss",
                "category": cat,
                "title": title[:60],
                "requirement_text": raw[:400],
                "tender_source": f"{breadcrumb[:42]} {page_label}".strip()[:60],
                "requires_vision": bool(_VISION_HINT_RE.search(raw)),
                "search_keywords": _extract_keywords_from_clause(raw, sec_title),
            }
        )

    for sec in tender_ast.sections:
        if sec.section_id in excluded:
            continue
        for para in sec.paragraphs:
            has_star, has_tri = has_mandatory_clause_marker(para)
            if has_star or has_tri:
                _add_clause("★" if has_star else "▲", para, sec.title, sec.breadcrumb, sec.page_label)
                if len(found) >= max_clauses:
                    return found

        for tbl in sec.tables:
            start_row = 0
            if len(tbl.rows) > 1:
                r0_joined = " | ".join(c.strip() for c in tbl.rows[0] if c and c.strip())
                if _is_table_header_row(tbl.rows[0]) or not any(has_mandatory_clause_marker(r0_joined)):
                    start_row = 1
            for row in tbl.rows[start_row:]:
                joined = " | ".join(c.strip() for c in row if c and c.strip())
                has_star, has_tri = has_mandatory_clause_marker(joined)
                if has_star or has_tri:
                    _add_clause("★" if has_star else "▲", joined, sec.title, sec.breadcrumb, sec.page_label)
                    if len(found) >= max_clauses:
                        return found

        for xid in sec.embedded_spreadsheets:
            xobj = xls_by_id.get(xid)
            if not xobj:
                continue
            for sh in xobj.sheets:
                for row in sh.rows[sh.header_row_idx + 1 :]:
                    joined = " | ".join(c.strip() for c in row if c and c.strip())
                    has_star, has_tri = has_mandatory_clause_marker(joined)
                    if has_star or has_tri:
                        _add_clause(
                            "★" if has_star else "▲",
                            joined,
                            sh.sheet_name,
                            f"{xobj.filename}/{sh.sheet_name}",
                            sec.page_label,
                        )
                        if len(found) >= max_clauses:
                            return found
    return found


def _deduplicate_checklist_items(items: list[ChecklistItem]) -> list[ChecklistItem]:
    """Merge duplicate or near-duplicate checklist items emitted by the planner."""
    merged: list[ChecklistItem] = []
    merged_tokens: list[tuple[str, set[str]]] = []

    for it in items:
        norm_title = re.sub(r"[^\u4e00-\u9fa5A-Za-z0-9]", "", it.title.lower())
        toks = _norm_clause_tokens(f"{it.title} {it.requirement_text}")
        dup_idx: int | None = None

        for idx, (existing_norm_title, existing_toks) in enumerate(merged_tokens):
            if norm_title and existing_norm_title and norm_title == existing_norm_title:
                dup_idx = idx
                break
            if toks and existing_toks:
                inter = len(toks & existing_toks)
                min_len = min(len(toks), len(existing_toks))
                union_len = len(toks | existing_toks)
                jaccard = inter / union_len if union_len else 0.0
                containment = inter / min_len if min_len else 0.0
                title_toks = _norm_clause_tokens(it.title)
                ex_title_toks = _norm_clause_tokens(merged[idx].title)
                title_overlap = (
                    len(title_toks & ex_title_toks) / max(1, min(len(title_toks), len(ex_title_toks)))
                    if title_toks and ex_title_toks
                    else 0.0
                )
                if jaccard >= 0.72 or (containment >= 0.85 and title_overlap >= 0.65):
                    dup_idx = idx
                    break

        if dup_idx is None:
            merged.append(it)
            merged_tokens.append((norm_title, toks))
        else:
            base = merged[dup_idx]
            # Keep stricter risk level and combine metadata without losing anything
            if _RISK_SEVERITY_ORDER.get(it.risk_level, 1) > _RISK_SEVERITY_ORDER.get(base.risk_level, 1):
                base.risk_level = it.risk_level
            base.requires_vision = base.requires_vision or it.requires_vision
            base.is_mandatory = base.is_mandatory or it.is_mandatory
            if len(it.requirement_text) > len(base.requirement_text):
                base.requirement_text = it.requirement_text
            if it.tender_source and it.tender_source not in base.tender_source:
                combined_src = f"{base.tender_source} / {it.tender_source}".strip(" /")
                base.tender_source = combined_src[:60]
            base.search_keywords = list(dict.fromkeys(base.search_keywords + it.search_keywords))[:8]
            merged_tokens[dup_idx] = (
                merged_tokens[dup_idx][0],
                _norm_clause_tokens(f"{base.title} {base.requirement_text}"),
            )

    for idx, it in enumerate(merged, start=1):
        it.item_id = f"CHK-{idx:03d}"
        it.order_index = idx - 1
    return merged


def _ensure_mandatory_clause_coverage(
    checklist: list[ChecklistItem],
    tender_ast: DocumentAST,
    target_lot: str | None = None,
) -> list[ChecklistItem]:
    """Ensure every ★/▲ clause in the target lot is covered in `checklist` (auto-injecting missing ones)."""
    clauses = extract_mandatory_clauses(tender_ast, target_lot)
    if not clauses:
        return checklist

    item_tokens = [
        _norm_clause_tokens(f"{it.title} {it.requirement_text} {' '.join(it.search_keywords)}")
        for it in checklist
    ]

    for cl in clauses:
        cl_text = f"{cl['title']} {cl['requirement_text']}"
        cl_toks = _norm_clause_tokens(cl_text)
        cl_codes = {c.lower() for c in _SPEC_CODE_RE.findall(cl_text)}
        best_idx: int | None = None
        best_cov = 0.0
        for idx, it_toks in enumerate(item_tokens):
            if not cl_toks or not it_toks:
                continue
            # If the mandatory clause specifies concrete standard/product codes (e.g. ISO27001, SM4, DM8),
            # require at least one matching code so ISO20000 doesn't falsely "cover" ★ISO27001.
            if cl_codes:
                it_raw = f"{checklist[idx].title} {checklist[idx].requirement_text} {' '.join(checklist[idx].search_keywords)}".lower()
                if not any(code in it_raw for code in cl_codes):
                    continue
            cov = len(cl_toks & it_toks) / len(cl_toks)
            if cov > best_cov:
                best_cov = cov
                best_idx = idx

        if best_idx is not None and best_cov >= 0.45:
            matched_it = checklist[best_idx]
            matched_it.is_mandatory = True
            if cl["marker"] == "★":
                matched_it.risk_level = "fatal"
                if "★" not in matched_it.title and "★" not in matched_it.requirement_text:
                    matched_it.requirement_text = f"【★实质性条款】{matched_it.requirement_text}"
        else:
            next_idx = len(checklist) + 1
            new_item = ChecklistItem(
                item_id=f"CHK-{next_idx:03d}",
                order_index=next_idx - 1,
                category=normalize_category(cl["category"]),
                title=cl["title"],
                requirement_text=cl["requirement_text"],
                tender_source=cl["tender_source"],
                risk_level=cl["risk_level"],
                is_mandatory=True,
                requires_vision=bool(cl["requires_vision"]),
                search_keywords=cl["search_keywords"],
                enabled=True,
            )
            checklist.append(new_item)
            item_tokens.append(cl_toks)

    return checklist


_RUNNING_TASKS: dict[str, asyncio.Task[Any]] = {}


def is_project_running(project_id: str) -> bool:
    t = _RUNNING_TASKS.get(project_id)
    return bool(t and not t.done())


def _register_task(project_id: str, task: asyncio.Task[Any]) -> None:
    _RUNNING_TASKS[project_id] = task

    def _cleanup(done_t: asyncio.Task[Any]) -> None:
        if _RUNNING_TASKS.get(project_id) is done_t:
            _RUNNING_TASKS.pop(project_id, None)

    task.add_done_callback(_cleanup)


def launch_background_inspection(project_id: str, recheck_only: bool = False) -> bool:
    if is_project_running(project_id):
        return False
    task = asyncio.create_task(execute_inspection_workflow(project_id, recheck_only=recheck_only))
    _register_task(project_id, task)
    return True


async def _run_background_plan(project_id: str, target_lot_override: str | None = None) -> None:
    try:
        await generate_inspection_plan(project_id, target_lot_override=target_lot_override)
    except asyncio.CancelledError:
        return
    except Exception as exc:
        if get_project(project_id):
            err_msg = append_message(
                project_id,
                "assistant",
                f"生成检查计划时遇到异常：`{str(exc)[:240]}`",
                msg_type="error",
            )
            await EVENT_BUS.emit(project_id, "chat_message", err_msg.model_dump())


def launch_background_plan(project_id: str, target_lot_override: str | None = None) -> bool:
    if is_project_running(project_id):
        return False
    task = asyncio.create_task(_run_background_plan(project_id, target_lot_override=target_lot_override))
    _register_task(project_id, task)
    return True


async def cancel_project_task(project_id: str) -> bool:
    t = _RUNNING_TASKS.get(project_id)
    if not t or t.done():
        return False
    t.cancel()
    try:
        await t
    except (asyncio.CancelledError, Exception):
        pass
    if _RUNNING_TASKS.get(project_id) is t:
        _RUNNING_TASKS.pop(project_id, None)
    return True


def _load_response_ast_if_cached(proj: ProjectDetail | None) -> DocumentAST | None:
    if not proj or not proj.response_doc:
        return None
    src = str(proj.response_doc.metadata.get("source_path", ""))
    if not src or not Path(src).exists():
        return None
    try:
        return parse_and_cache_document(src, "response", proj.response_doc.doc_id)
    except Exception:
        return None


def _load_uploaded_scoring_excel(proj: ProjectDetail | None) -> EmbeddedSpreadsheet | None:
    if not proj or not proj.scoring_doc:
        return None
    src = str(proj.scoring_doc.metadata.get("source_path", ""))
    if not src or not Path(src).exists():
        return None
    try:
        return parse_excel_file(src, attachment_id=proj.scoring_doc.doc_id)
    except Exception:
        return None


def _estimate_plan_metrics(
    items: list[ChecklistItem],
    response_ast: DocumentAST | None = None,
    scoring_plan: ScoringPlan | None = None,
) -> tuple[int, float, int]:
    """Estimate pre-run tokens, CNY cost, and ETA from actual retrieved sections, model type, and role pricing."""
    settings = get_settings()
    enabled = [it for it in items if it.enabled]
    scoring_enabled = [c for c in (scoring_plan.criteria if scoring_plan else []) if c.enabled]

    text_route = settings.routes.get("text_worker")
    vision_route = settings.routes.get("vision_worker")
    report_route = settings.routes.get("report_assembler")

    text_conc = max(1, text_route.concurrency if text_route else 6)
    vision_conc = max(1, vision_route.concurrency if vision_route else 3)
    vision_enabled = bool(vision_route and vision_route.enabled)

    text_is_reasoning = is_reasoning_model(text_route.model if text_route else "")
    vision_is_reasoning = is_reasoning_model(vision_route.model if vision_route else "")
    report_is_reasoning = is_reasoning_model(report_route.model if report_route else "")

    chk_out_per_item = 1350 if text_is_reasoning else 420
    sc_out_per_item = 1550 if text_is_reasoning else 480
    vis_out_per_item = 950 if vision_is_reasoning else 220
    rep_out_tokens = 2200 if report_is_reasoning else 1000
    text_sec_per_item = 15.0 if text_is_reasoning else 5.5
    vision_sec_per_call = 12.0 if vision_is_reasoning else 5.5
    report_sec_base = 18.0 if report_is_reasoning else 8.0

    text_in_tokens = 0
    text_out_tokens = 0
    vision_in_tokens = 0
    vision_out_tokens = 0
    vision_calls = 0

    if response_ast is not None and enabled:
        retriever = SectionRetriever(response_ast)
        outline_len = min(8000, len(build_response_outline_summary(response_ast, compact=True)))
        for it in enabled:
            candidates = retriever.search(
                f"{it.title} {it.requirement_text}",
                keywords=it.search_keywords,
                top_k=9,
            )
            cand_chars = min(15000, sum(min(5400, s.char_count) + 180 for s in candidates))
            prompt_chars = cand_chars + outline_len + 1050
            text_in_tokens += int(prompt_chars * 0.68)
            text_out_tokens += chk_out_per_item

            if it.requires_vision and vision_enabled:
                c_mids: list[str] = []
                for c_sec in candidates[:5]:
                    c_mids.extend(c_sec.media_ids)
                    for tb in c_sec.tables:
                        c_mids.extend(tb.media_ids)
                img_cnt = min(5, max(1, len(set(c_mids))))
                vision_in_tokens += img_cnt * 780 + 350
                vision_out_tokens += vis_out_per_item
                vision_calls += 1
    else:
        text_in_tokens = len(enabled) * 4400
        text_out_tokens = len(enabled) * chk_out_per_item
        for it in enabled:
            if it.requires_vision and vision_enabled:
                vision_in_tokens += 3 * 780 + 350
                vision_out_tokens += vis_out_per_item
                vision_calls += 1

    # Add scoring workers' token & latency footprint
    for sc in scoring_enabled:
        text_in_tokens += 5400
        text_out_tokens += sc_out_per_item
        if sc.requires_vision and vision_enabled:
            vision_in_tokens += 3 * 780 + 350
            vision_out_tokens += vis_out_per_item
            vision_calls += 1

    total_work = len(enabled) + len(scoring_enabled)
    report_in_tokens = total_work * 150 + 1500 if total_work else 0
    report_out_tokens = rep_out_tokens if total_work else 0

    t_in_p = text_route.input_price_per_m if text_route else 0.8
    t_out_p = text_route.output_price_per_m if text_route else 2.0
    v_in_p = vision_route.input_price_per_m if vision_route else 1.5
    v_out_p = vision_route.output_price_per_m if vision_route else 4.5
    r_in_p = report_route.input_price_per_m if report_route else 2.4
    r_out_p = report_route.output_price_per_m if report_route else 9.6

    est_cost = (
        text_in_tokens * t_in_p
        + text_out_tokens * t_out_p
        + vision_in_tokens * v_in_p
        + vision_out_tokens * v_out_p
        + report_in_tokens * r_in_p
        + report_out_tokens * r_out_p
    ) / 1_000_000.0

    est_tokens = (
        text_in_tokens
        + text_out_tokens
        + vision_in_tokens
        + vision_out_tokens
        + report_in_tokens
        + report_out_tokens
    )
    est_sec = int(
        (total_work * text_sec_per_item) / text_conc
        + (vision_calls * vision_sec_per_call * 0.65) / vision_conc
        + report_sec_base
    )
    return est_tokens, round(est_cost, 3), max(8, est_sec)


async def emit_document_precheck(
    project_id: str,
    tender_ast: DocumentAST,
    response_ast: DocumentAST,
) -> ChatMessage:
    """Emit a 0-token local precheck card after both documents are mounted and await user confirmation."""
    proj = get_project(project_id)
    detected_lot = response_ast.metadata.get("target_lot", "") or (proj.target_lot if proj else "")
    proj_title = tender_ast.metadata.get("project_name") or (proj.name if proj else "新建项目")
    if detected_lot and f"{detected_lot}标" not in proj_title:
        proj_title = f"{proj_title}（{detected_lot}标段）"

    tender_digest = await asyncio.to_thread(build_tender_digest, tender_ast, detected_lot or None)
    resp_outline = await asyncio.to_thread(build_response_outline_summary, response_ast, True)
    est_plan_input_tokens = max(
        1000, int((len(tender_digest) + len(resp_outline) + 1400) * 0.6)
    )

    update_project_fields(
        project_id,
        name=proj_title[:60],
        target_lot=detected_lot,
        stage="idle",
    )
    await EVENT_BUS.sync_and_broadcast_telemetry(
        project_id,
        stage="idle",
        stage_label="待生成清单",
    )

    det_cnt = len(response_ast.deterministic_findings)
    lot_info = f"**{detected_lot}标段**" if detected_lot else "单标段"
    lots_str = ", ".join(tender_ast.detected_lots) if tender_ast.detected_lots else "单标段"
    has_key = LLM_GATEWAY.has_configured_key("master")

    xls_note = (
        f" · 内嵌 Excel `{tender_ast.total_embedded_spreadsheets}` 份"
        if tender_ast.total_embedded_spreadsheets > 0
        else ""
    )
    tpl_comps = response_ast.template_comparisons
    tpl_bad = sum(1 for c in tpl_comps if c.status != "consistent")
    scoring_line = (
        f"- 评分表：已上传独立表 `{proj.scoring_doc.filename}`（`{proj.scoring_doc.total_sheets}` 工作表）"
        if (proj and proj.scoring_doc)
        else "- 评分表：未单独上传（规划时自动从招标文件提取或按行业惯例构建）"
    )

    lines = [
        "**文档预检完成**",
        f"- 招标：`{tender_ast.total_pages}` 页 · `{len(tender_ast.sections)}` 节（{lots_str}）{xls_note}",
        f"- 响应：`{response_ast.total_pages}` 页 · `{response_ast.total_images}` 图 · {lot_info} · 形式预警 `{det_cnt}` 处",
        scoring_line,
    ]
    if tpl_comps:
        lines.append(
            f"- 模板比对：已提取 `{len(tpl_comps)}` 张 Excel 模板表（一致 `{len(tpl_comps) - tpl_bad}` · 差异/缺失 `{tpl_bad}`）"
        )
    lines.append(f"- 规划输入预估：`~{max(1, round(est_plan_input_tokens / 1000))}k` Tokens（未调用大模型）")
    if not has_key:
        lines.append("\n请先配置 API Key（`⌘,`）。")

    msg = append_message(
        project_id,
        role="assistant",
        content="\n".join(lines),
        msg_type="precheck_card",
        meta={
            "detected_lots": tender_ast.detected_lots,
            "target_lot": detected_lot,
            "est_plan_input_tokens": est_plan_input_tokens,
            "deterministic_count": det_cnt,
            "embedded_excel_count": tender_ast.total_embedded_spreadsheets,
            "template_mismatch_count": tpl_bad,
            "has_scoring_doc": bool(proj and proj.scoring_doc),
        },
    )
    await EVENT_BUS.emit(project_id, "chat_message", msg.model_dump())
    return msg


async def generate_inspection_plan(
    project_id: str,
    target_lot_override: str | None = None,
) -> ChatMessage:
    """Analyze attached Tender + Response ASTs, extract target lot & full checklist via Master Agent, and await confirm."""
    proj = get_project(project_id)
    if not proj or not proj.tender_doc or not proj.response_doc:
        raise ValueError("请先挂载《官方招标文件》与《我方响应文件》后再生成检查计划。")

    current_task = asyncio.current_task()
    existing_task = _RUNNING_TASKS.get(project_id)
    if existing_task and not existing_task.done() and existing_task is not current_task:
        raise RuntimeError("当前已有任务正在运行中，请等待或先停止当前任务。")
    if current_task and existing_task is not current_task:
        _register_task(project_id, current_task)

    eff_lot_hint = (target_lot_override or "").strip().upper() or proj.target_lot or None
    tender_ast = await asyncio.to_thread(
        parse_and_cache_document,
        proj.tender_doc.metadata.get("source_path", ""),
        "tender",
        proj.tender_doc.doc_id,
    )
    response_ast = await asyncio.to_thread(
        parse_and_cache_document,
        proj.response_doc.metadata.get("source_path", ""),
        "response",
        proj.response_doc.doc_id,
        tender_ast,
        False,
        eff_lot_hint,
    )

    detected_lot = (
        (target_lot_override or "").strip().upper()
        or proj.target_lot
        or response_ast.metadata.get("target_lot", "")
    )

    if not LLM_GATEWAY.has_configured_key("master"):
        if current_task and _RUNNING_TASKS.get(project_id) is current_task:
            _RUNNING_TASKS.pop(project_id, None)
        return await emit_document_precheck(project_id, tender_ast, response_ast)

    EVENT_BUS.mark_run_started(project_id)
    await EVENT_BUS.sync_and_broadcast_telemetry(
        project_id,
        stage="planning",
        stage_label="规划中",
    )

    async def _planning_heartbeat() -> None:
        while True:
            await asyncio.sleep(1.0)
            await EVENT_BUS.sync_and_broadcast_telemetry(project_id)

    heartbeat_task = asyncio.create_task(_planning_heartbeat())

    try:
        tender_digest = await asyncio.to_thread(build_tender_digest, tender_ast, detected_lot or None)
        resp_outline = await asyncio.to_thread(build_response_outline_summary, response_ast, True)

        planner_user_prompt = (
            f"【识别上下文】\n"
            f"- 招标文件名称：{tender_ast.filename}\n"
            f"- 招标文件包含标段：{', '.join(tender_ast.detected_lots) if tender_ast.detected_lots else '不区分标段'}\n"
            f"- 我方响应文件名称：{response_ast.filename}\n"
            f"- 自动检测/指定的我方所投标段：{detected_lot or '请根据响应文件封面与目录判断'}\n\n"
            f"【官方招标/采购文件核心内容（已过滤非目标标段与合同样板）】:\n{tender_digest}\n\n"
            f"【我方响应文件全篇章节与页码概览】:\n{resp_outline[:8000]}"
        )

        plan_json, _, _ = await LLM_GATEWAY.chat_json(
            project_id=project_id,
            role="master",
            system_prompt=MASTER_PLANNER_SYSTEM_PROMPT,
            user_prompt=planner_user_prompt,
            temperature=0.0,
            max_tokens=16384,
        )

        # Single-shot repair retry if planner returned an empty or non-list `items` field
        raw_items_check = plan_json.get("items") if isinstance(plan_json, dict) else None
        if not isinstance(raw_items_check, list) or not any(
            isinstance(x, dict) and x.get("title") for x in raw_items_check
        ):
            retry_prompt = (
                planner_user_prompt
                + "\n\n【格式纠错】：上一次返回的 JSON 缺少有效的 items 检查项数组。请务必返回包含非空 items 数组的完整 JSON 对象。"
            )
            plan_json, _, _ = await LLM_GATEWAY.chat_json(
                project_id=project_id,
                role="master",
                system_prompt=MASTER_PLANNER_SYSTEM_PROMPT,
                user_prompt=retry_prompt,
                temperature=0.0,
                max_tokens=16384,
            )

        was_truncated = bool(plan_json.get("_truncated"))
        final_lot = str(plan_json.get("target_lot") or detected_lot or "").strip().upper()
        if final_lot and final_lot != (detected_lot or ""):
            def _rescan_and_sync_cache() -> None:
                response_ast.metadata["target_lot"] = final_lot
                run_deterministic_scanners(response_ast, tender_ast, final_lot)
                save_ast_cache(response_ast)

            await asyncio.to_thread(_rescan_and_sync_cache)
        elif final_lot and response_ast.metadata.get("target_lot") != final_lot:
            response_ast.metadata["target_lot"] = final_lot
            await asyncio.to_thread(save_ast_cache, response_ast)
        raw_items = plan_json.get("items") or []

        checklist: list[ChecklistItem] = []
        for idx, raw in enumerate(raw_items, start=1):
            if not isinstance(raw, dict) or not raw.get("title"):
                continue
            title_str = str(raw.get("title", "")).strip()[:60]
            req_str = str(raw.get("requirement_text", "")).strip()
            cat = normalize_category(raw.get("category", "procurement_req"))
            has_star, has_tri = has_mandatory_clause_marker(f"{title_str} {req_str}")
            risk = normalize_risk_level(raw.get("risk_level", "score_loss"), context_text=f"{title_str} {req_str}")
            is_mand = bool(raw.get("is_mandatory", False)) or has_star or has_tri or risk == "fatal"
            kws = [str(k).strip() for k in (raw.get("search_keywords") or []) if str(k).strip()]
            checklist.append(
                ChecklistItem(
                    item_id=f"CHK-{idx:03d}",
                    order_index=idx - 1,
                    category=cat,
                    title=title_str,
                    requirement_text=req_str,
                    tender_source=str(raw.get("tender_source", "")).strip()[:60],
                    risk_level=risk,
                    is_mandatory=is_mand,
                    requires_vision=bool(raw.get("requires_vision", False)),
                    search_keywords=kws[:8],
                    enabled=True,
                )
            )

        # Deduplicate overlapping planner items and guarantee every ★/▲ clause in target lot is covered
        checklist = _deduplicate_checklist_items(checklist)
        checklist = _ensure_mandatory_clause_coverage(checklist, tender_ast, final_lot or None)

        # Always ensure a dedicated Global Redline & Consistency item exists
        if not any("全局形式红线" in it.title or "防串标" in it.title for it in checklist):
            next_idx = len(checklist) + 1
            checklist.append(
                ChecklistItem(
                    item_id=f"CHK-{next_idx:03d}",
                    order_index=next_idx - 1,
                    category="format_redline",
                    title="封面完整性、无待补充留白与防串标一致性核查",
                    requirement_text="封面项目名称、项目编号、分标号、联系人及电话填写完整；全篇无“（待补充）/XXXX/空章节”等未完稿标记；函件抬头与页眉页脚无其他采购人名称或非本标段名称混入；各法定文书落款签章位齐备。",
                    tender_source="第一章及第四章响应文件编制规范",
                    risk_level="fatal",
                    is_mandatory=True,
                    requires_vision=False,
                    search_keywords=["封面", "磋商书", "待补充", "授权书"],
                    enabled=True,
                )
            )

        # Ensure a dedicated Excel Template Format Consistency item when Tender embeds Excel attachments
        if response_ast.template_comparisons and not any(
            "excel" in it.title.lower() or "模板格式" in it.title for it in checklist
        ):
            tpl_names = "、".join(
                dict.fromkeys(
                    f"{tc.tender_filename}/{tc.tender_sheet_name}"
                    for tc in response_ast.template_comparisons[:5]
                )
            )
            next_idx = len(checklist) + 1
            checklist.append(
                ChecklistItem(
                    item_id=f"CHK-{next_idx:03d}",
                    order_index=next_idx - 1,
                    category="format_redline",
                    title="招标内嵌 Excel 模板格式一致性核查",
                    requirement_text=f"核查投标文件对应表格/内嵌附件是否与招标文件内嵌 Excel 模板（{tpl_names}）保持列数、表头字段、列顺序与固定行项一致，且无空白漏填或待补充占位符。",
                    tender_source="招标文件内嵌 Excel 模板附件",
                    risk_level="fatal",
                    is_mandatory=True,
                    requires_vision=False,
                    search_keywords=["报价表", "模板", "分项报价", "偏离表", "明细表"],
                    enabled=True,
                )
            )

        # Build Dual Scoring Plan (Uploaded Excel -> Tender Extraction -> Industry Convention)
        uploaded_scoring_xls = await asyncio.to_thread(_load_uploaded_scoring_excel, proj)
        scoring_plan = await build_scoring_plan(
            project_id=project_id,
            tender_ast=tender_ast,
            response_ast=response_ast,
            target_lot=final_lot or None,
            uploaded_scoring_xls=uploaded_scoring_xls,
        )

        save_checklist(project_id, checklist)
        save_scoring_plan(project_id, scoring_plan)
        est_tokens, est_cost, est_sec = await asyncio.to_thread(
            _estimate_plan_metrics, checklist, response_ast, scoring_plan
        )
        proj_title = tender_ast.metadata.get("project_name") or proj.name
        if final_lot and f"{final_lot}标" not in proj_title:
            proj_title = f"{proj_title}（{final_lot}标段）"

        new_det_count = len(response_ast.deterministic_findings)
        prev_det_count = proj.response_doc.deterministic_count
        prev_doc_lot = str(proj.response_doc.metadata.get("target_lot") or "")
        updated_resp_doc = proj.response_doc.model_copy(
            update={
                "deterministic_count": new_det_count,
                "metadata": {
                    **proj.response_doc.metadata,
                    **({"target_lot": final_lot} if final_lot else {}),
                },
            }
        )

        total_planned_tasks = len(checklist) + len(scoring_plan.criteria)
        update_project_fields(
            project_id,
            name=proj_title[:60],
            target_lot=final_lot,
            stage="awaiting_confirm",
            response_doc_json=updated_resp_doc.model_dump_json(),
        )
        if new_det_count != prev_det_count or (final_lot and final_lot != prev_doc_lot):
            await EVENT_BUS.emit(
                project_id,
                "doc_mounted",
                {"doc_role": "response", "summary": updated_resp_doc.model_dump()},
            )
        await EVENT_BUS.sync_and_broadcast_telemetry(
            project_id,
            stage="awaiting_confirm",
            stage_label="待确认",
            completed_items=0,
            total_items=total_planned_tasks,
            estimated_plan_tokens=est_tokens,
            estimated_plan_cost=est_cost,
            estimated_plan_seconds=est_sec,
        )
        await EVENT_BUS.emit(project_id, "checklist_replaced", {"items": [it.model_dump() for it in checklist]})
        await EVENT_BUS.emit(project_id, "scoring_plan_updated", scoring_plan.model_dump())

        vision_cnt = sum(1 for it in checklist if it.requires_vision)
        fatal_cnt = sum(1 for it in checklist if it.risk_level == "fatal")
        tech_cnt = sum(1 for c in scoring_plan.criteria if c.table_type == "technical")
        intro = str(plan_json.get("plan_intro") or "").strip()
        if not intro:
            intro = f"已锁定 **{final_lot + '标段' if final_lot else '全部要求'}**，共提取 **{len(checklist)} 项**核查条款与 **{len(scoring_plan.criteria)} 项**评分指标。"
        if was_truncated:
            intro += "（规划输出触及长度上限，已自动抢救已输出条款并补齐 ★/▲ 强制条款）"

        plan_lines = [
            intro,
            "",
            f"- **核查清单**：`{len(checklist)}` 项（红线 `{fatal_cnt}` · 验图 `{vision_cnt}`）",
            f"- **评分体系**：`{scoring_plan.source_label}`（总评分 `{len(scoring_plan.overall_dimensions)}` 维 · 技术评分表 `{tech_cnt}` 项 · 共 `{len(scoring_plan.criteria)}` 项）",
            f"- **形式预警**：`{len(response_ast.deterministic_findings)}` 处",
        ]
        if response_ast.template_comparisons:
            tpl_bad = sum(1 for tc in response_ast.template_comparisons if tc.status != "consistent")
            plan_lines.append(
                f"- **Excel 模板比对**：共 `{len(response_ast.template_comparisons)}` 张（差异/缺失 `{tpl_bad}`）"
            )
        plan_lines.append(
            f"- **预估**：`~{max(1, round(est_tokens / 1000))}k` Tokens · `~¥{est_cost:.2f}` · `~{est_sec}s`"
        )
        msg_md = "\n".join(plan_lines)
        msg = append_message(
            project_id,
            role="assistant",
            content=msg_md,
            msg_type="plan_card",
            meta={
                "target_lot": final_lot,
                "total_items": len(checklist),
                "fatal_items": fatal_cnt,
                "vision_items": vision_cnt,
                "scoring_source": scoring_plan.source,
                "scoring_criteria_count": len(scoring_plan.criteria),
                "estimated_tokens": est_tokens,
                "estimated_cost": est_cost,
                "estimated_seconds": est_sec,
            },
        )
        await EVENT_BUS.emit(project_id, "chat_message", msg.model_dump())
        return msg
    except asyncio.CancelledError:
        await EVENT_BUS.sync_and_broadcast_telemetry(
            project_id,
            stage="idle",
            stage_label="已停止",
        )
        c_msg = append_message(project_id, "assistant", "已停止生成检查计划。", msg_type="text")
        await EVENT_BUS.emit(project_id, "chat_message", c_msg.model_dump())
        raise
    except Exception:
        await EVENT_BUS.sync_and_broadcast_telemetry(
            project_id,
            stage="error",
            stage_label="规划异常",
        )
        raise
    finally:
        heartbeat_task.cancel()
        await asyncio.gather(heartbeat_task, return_exceptions=True)
        if current_task and _RUNNING_TASKS.get(project_id) is current_task:
            _RUNNING_TASKS.pop(project_id, None)


async def handle_user_chat(project_id: str, user_text: str) -> ChatMessage:
    """Process user's conversational input with Master Agent."""
    proj = get_project(project_id)
    if not proj:
        raise LookupError("项目不存在")

    clean_input = user_text.strip()
    user_msg = append_message(project_id, role="user", content=clean_input, msg_type="text")
    await EVENT_BUS.emit(project_id, "chat_message", user_msg.model_dump())

    # Fast deterministic shortcuts for unambiguous execution commands
    if clean_input in ("开始", "开始检查", "开始核查", "确认", "确认开始", "确认执行", "立即检查"):
        if not proj.checklist:
            if proj.tender_doc and proj.response_doc:
                return await generate_inspection_plan(project_id)
            reply = append_message(project_id, "assistant", "请先导入招标与响应文件。")
            await EVENT_BUS.emit(project_id, "chat_message", reply.model_dump())
            return reply
        started = launch_background_inspection(project_id, recheck_only=False)
        chk_cnt = sum(1 for i in proj.checklist if i.enabled)
        sc_cnt = sum(1 for c in (proj.scoring_plan.criteria if proj.scoring_plan else []) if c.enabled)
        sc_part = f" · 评分 `{sc_cnt}` 项" if sc_cnt > 0 else ""
        txt = (
            f"已开始并发核查（核查 `{chk_cnt}` 项{sc_part}）。"
            if started
            else "核查正在进行中。"
        )
        reply = append_message(project_id, "assistant", txt)
        await EVENT_BUS.emit(project_id, "chat_message", reply.model_dump())
        return reply

    if clean_input in ("生成清单", "生成检查计划", "重新规划", "重新生成计划"):
        if is_project_running(project_id):
            busy_reply = append_message(
                project_id,
                "assistant",
                "当前已有任务正在运行中，请等待完成或先点击停止后再重新规划。",
                msg_type="text",
            )
            await EVENT_BUS.emit(project_id, "chat_message", busy_reply.model_dump())
            return busy_reply
        return await generate_inspection_plan(project_id)

    if clean_input in ("复检", "复检问题项", "仅复检问题项", "复查问题项", "重新检查未通过项"):
        started = launch_background_inspection(project_id, recheck_only=True)
        txt = "已开始复检问题项。" if started else "核查正在进行中。"
        reply = append_message(project_id, "assistant", txt)
        await EVENT_BUS.emit(project_id, "chat_message", reply.model_dump())
        return reply

    if not LLM_GATEWAY.has_configured_key("master"):
        reply = append_message(
            project_id,
            "assistant",
            "请先配置 API Key（`⌘,`）。",
        )
        await EVENT_BUS.emit(project_id, "chat_message", reply.model_dump())
        return reply

    # Build rich context for Master Agent conversation
    chk_summary = "\n".join(
        f"- {it.item_id} [{'启用' if it.enabled else '跳过'} | 状态:{it.compliance_status} | 风险:{it.risk_level}] {it.title}: {it.conclusion or it.requirement_text[:80]}"
        for it in proj.checklist[:50]
    )
    rep_summary = ""
    if proj.report:
        score_brief = ""
        if proj.report.scoring_summary:
            ss = proj.report.scoring_summary
            score_brief = (
                f"模拟最终评分：{ss.final_score:g}/{ss.final_max_score:g}（{ss.grade_label} · 来源：{ss.source_label}），"
                f"技术标 {ss.technical_score:g}/{ss.technical_max_score:g}。\n"
            )
        rep_summary = (
            f"\n【最新检查报告结论】: {proj.report.verdict_label} (就绪度 {proj.report.readiness_score}/100)\n"
            f"{score_brief}"
            f"已响应 {proj.report.passed_count} / 待补充 {proj.report.partial_count} / 未响应 {proj.report.missing_count}\n"
            f"摘要：{proj.report.executive_summary}\n"
        )
    scoring_ctx = ""
    if proj.scoring_plan:
        is_w = proj.scoring_plan.scoring_mode == "weighted"
        dims_str = " / ".join(
            (
                f"{d.name}({d.weighted_max_score:g}分, 权重{int(round(d.weight*100))}%)"
                if is_w and d.weight < 0.999
                else f"{d.name}({d.weighted_max_score:g}分)"
            )
            for d in proj.scoring_plan.overall_dimensions
        )
        scoring_ctx = f"【评分体系 ({proj.scoring_plan.source_label})】: {dims_str}\n"
    recent_history = "\n".join(
        f"{'用户' if m.role == 'user' else 'Master'}: {m.content[:300]}"
        for m in proj.messages[-6:]
    )

    context_prompt = (
        f"【项目状态】: stage={proj.stage}, 目标标段={proj.target_lot or '未指定'}\n"
        f"【已挂载招标文件】: {proj.tender_doc.filename if proj.tender_doc else '未挂载'}\n"
        f"【已挂载响应文件】: {proj.response_doc.filename if proj.response_doc else '未挂载'}\n"
        f"【已上传独立评分表】: {proj.scoring_doc.filename if proj.scoring_doc else '未上传（自动提取/行业惯例）'}\n"
        f"{scoring_ctx}"
        f"{rep_summary}\n"
        f"【当前检查清单 ({len(proj.checklist)} 项)】:\n{chk_summary or '尚未生成'}\n\n"
        f"【最近对话记录】:\n{recent_history}\n\n"
        f"【用户最新指令】:\n{clean_input}"
    )

    res_json, _, _ = await LLM_GATEWAY.chat_json(
        project_id=project_id,
        role="master",
        system_prompt=MASTER_CHAT_SYSTEM_PROMPT,
        user_prompt=context_prompt,
        temperature=0.1,
        max_tokens=4096,
    )

    action = str(res_json.get("action", "reply")).strip().lower()
    lot_override = str(res_json.get("target_lot_override") or "").strip().upper()
    disable_kws = [str(k).strip() for k in (res_json.get("disable_keywords") or []) if str(k).strip()]
    only_fatal = bool(res_json.get("enable_only_fatal", False))
    reply_md = str(res_json.get("reply_markdown") or "收到。").strip()

    # If user requested switching lot, regenerate plan for that lot
    if lot_override and proj.tender_doc and proj.response_doc and lot_override != proj.target_lot:
        if is_project_running(project_id):
            busy_reply = append_message(
                project_id,
                "assistant",
                "当前已有任务正在运行中，请等待完成或先点击停止后再切换标段重新规划。",
                msg_type="text",
            )
            await EVENT_BUS.emit(project_id, "chat_message", busy_reply.model_dump())
            return busy_reply
        return await generate_inspection_plan(project_id, target_lot_override=lot_override)

    # Apply checklist modifications if any
    plan_modified = False
    if proj.checklist and (disable_kws or only_fatal):
        for it in proj.checklist:
            if only_fatal:
                it.enabled = it.risk_level == "fatal"
                plan_modified = True
            for kw in disable_kws:
                if kw.lower() in it.title.lower() or kw.lower() in it.requirement_text.lower():
                    it.enabled = False
                    plan_modified = True
        if plan_modified:
            save_checklist(project_id, proj.checklist)
            resp_ast = await asyncio.to_thread(_load_response_ast_if_cached, proj)
            est_tok, est_cost, est_sec = await asyncio.to_thread(
                _estimate_plan_metrics, proj.checklist, resp_ast, proj.scoring_plan
            )
            scoring_cnt = sum(1 for c in (proj.scoring_plan.criteria if proj.scoring_plan else []) if c.enabled)
            await EVENT_BUS.sync_and_broadcast_telemetry(
                project_id,
                total_items=sum(1 for x in proj.checklist if x.enabled) + scoring_cnt,
                estimated_plan_tokens=est_tok,
                estimated_plan_cost=est_cost,
                estimated_plan_seconds=est_sec,
            )
            await EVENT_BUS.emit(
                project_id, "checklist_replaced", {"items": [x.model_dump() for x in proj.checklist]}
            )

    # Handle explicit natural-language replan request (e.g. "按刚上传的评分表重新规划")
    if action == "update_plan" and not plan_modified:
        if proj.tender_doc and proj.response_doc:
            if is_project_running(project_id):
                busy_reply = append_message(
                    project_id,
                    "assistant",
                    "当前已有任务正在运行中，请等待完成或先点击停止后再重新规划。",
                    msg_type="text",
                )
                await EVENT_BUS.emit(project_id, "chat_message", busy_reply.model_dump())
                return busy_reply
            return await generate_inspection_plan(project_id, target_lot_override=lot_override or None)
        if reply_md == "收到。":
            reply_md = "请先导入招标与响应文件后再生成检查计划。"

    if action == "start_run" and proj.checklist:
        launch_background_inspection(project_id, recheck_only=False)
    elif action == "recheck_issues" and proj.checklist:
        launch_background_inspection(project_id, recheck_only=True)

    reply = append_message(project_id, "assistant", reply_md, msg_type="text")
    await EVENT_BUS.emit(project_id, "chat_message", reply.model_dump())
    return reply
