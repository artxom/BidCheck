"""Report Assembler Agent: aggregates item findings and deterministic redlines into a structured InspectionReport."""

from __future__ import annotations

from difflib import SequenceMatcher
import re
import unicodedata

from backend.agents.scoring_engine import aggregate_scoring_summary
from backend.db import append_message, get_project, now_iso, update_project_fields
from backend.llm.gateway import EVENT_BUS, LLM_GATEWAY
from backend.llm.prompts import REPORT_ASSEMBLER_SYSTEM_PROMPT
from backend.parsers.models import DeterministicFinding, DocumentAST
from backend.schemas import (
    CATEGORY_LABELS,
    RISK_LABELS,
    STATUS_LABELS,
    CategoryStat,
    ChecklistItem,
    InspectionReport,
    ReportAssemblerResponsePayload,
    ScoringSummary,
)

_FINDING_NORM_RE = re.compile(r"[^\u4e00-\u9fa5a-z0-9]+")


def _finding_tokens(text: str) -> tuple[str, set[str]]:
    norm = _FINDING_NORM_RE.sub("", unicodedata.normalize("NFKC", text or "").lower())
    toks: set[str] = set()
    for asc in re.findall(r"[a-z0-9]{2,}", norm):
        toks.add(asc)
    cn = re.sub(r"[^\u4e00-\u9fa5]", "", norm)
    for i in range(len(cn) - 1):
        toks.add(cn[i : i + 2])
    return norm, toks


def deduplicate_findings(entries: list[str], limit: int = 8) -> list[str]:
    """Deduplicate overlapping risk/action strings across workers and deterministic scanners.

    Merges exact duplicates, substring containments, and near-identical CJK bigram entries,
    retaining the more informative phrasing.
    """
    kept: list[str] = []
    kept_meta: list[tuple[str, set[str]]] = []

    for raw in entries:
        text = str(raw or "").strip()
        if not text:
            continue
        norm, toks = _finding_tokens(text)
        if not norm:
            continue

        dup_idx: int | None = None
        for idx, (k_norm, k_toks) in enumerate(kept_meta):
            if norm == k_norm:
                dup_idx = idx
                break
            if len(norm) >= 8 and len(k_norm) >= 8 and (norm in k_norm or k_norm in norm):
                dup_idx = idx
                break
            if toks and k_toks:
                inter = len(toks & k_toks)
                union = len(toks | k_toks)
                min_len = min(len(toks), len(k_toks))
                jaccard = inter / union if union else 0.0
                containment = inter / min_len if min_len else 0.0
                seq_ratio = SequenceMatcher(None, norm, k_norm).ratio()
                if jaccard >= 0.62 or (min_len >= 8 and containment >= 0.78) or (min_len >= 8 and seq_ratio >= 0.74):
                    dup_idx = idx
                    break

        if dup_idx is None:
            kept.append(text)
            kept_meta.append((norm, toks))
        elif len(text) > len(kept[dup_idx]):
            kept[dup_idx] = text
            kept_meta[dup_idx] = (norm, toks)

    return kept[:limit]


def _build_prioritized_fallback_risks_and_actions(
    enabled_items: list[ChecklistItem],
    det_findings: list[DeterministicFinding],
    response_ast: DocumentAST,
) -> tuple[list[str], list[str]]:
    """Build severity-ordered, deduplicated fallback key_risks and priority_actions."""
    risk_order = {"fatal": 0, "score_loss": 1, "minor": 2}
    status_order = {"missing": 0, "unchecked": 1, "partial": 2, "passed": 3}

    problem_items = [
        it
        for it in enabled_items
        if it.compliance_status in ("missing", "partial")
        or it.run_status == "failed"
        or it.quote_verified is False
    ]
    problem_items.sort(
        key=lambda it: (
            risk_order.get(it.risk_level, 2),
            0 if it.is_mandatory else 1,
            status_order.get(it.compliance_status, 2),
            it.order_index,
        )
    )

    raw_risks: list[str] = []
    raw_actions: list[str] = []
    for it in problem_items:
        loc = f"（{it.matched_sections[0].page_label}）" if it.matched_sections else ""
        st_lbl = "执行失败" if it.run_status == "failed" else STATUS_LABELS.get(it.compliance_status, it.compliance_status)
        raw_risks.append(f"{it.title}{loc}（{st_lbl}）：{it.conclusion or it.verification_note or '需人工核查'}")
        if it.remediation:
            raw_actions.append(f"{it.title}：{it.remediation}")

    tpl_status_cn = {"inconsistent": "不一致", "missing": "缺失"}
    for tc in response_ast.template_comparisons:
        if tc.status != "consistent":
            st_zh = tpl_status_cn.get(tc.status, tc.status)
            raw_risks.append(f"招标模板《{tc.tender_filename}/{tc.tender_sheet_name}》格式{st_zh}：{tc.summary}")
            raw_actions.append(f"按招标模板《{tc.tender_filename}/{tc.tender_sheet_name}》补齐或对齐表头列结构。")

    for d in det_findings:
        if d.severity == "fatal":
            loc = f"{d.page_hint} {d.breadcrumb}".strip()
            raw_risks.append(f"{d.title}（{loc}）：{d.detail}")
            raw_actions.append(f"整改 {loc} 的「{d.title}」红线问题。")

    return deduplicate_findings(raw_risks, limit=8), deduplicate_findings(raw_actions, limit=8)


def _is_global_redline_item(item: ChecklistItem) -> bool:
    return item.category == "format_redline" and any(
        k in item.title
        for k in ("全局形式红线", "封面完整性", "封面与留空", "防串标", "一致性与防串标")
    )


def _is_template_format_item(item: ChecklistItem) -> bool:
    return item.category == "format_redline" and any(
        k in item.title.lower() for k in ("excel", "模板格式", "附件模板")
    )


def _compute_deduped_fatal_count(
    enabled_items: list[ChecklistItem],
    det_findings: list[DeterministicFinding],
) -> tuple[int, int, int]:
    """Return (deduped_fatal_count, checklist_fatal_count, det_fatal_count) without double-counting
    deterministic fatal findings already represented by a failed fatal checklist item or global_redline guard."""
    fatal_checklist = [
        it
        for it in enabled_items
        if it.risk_level == "fatal"
        and (it.compliance_status in ("partial", "missing") or it.run_status == "failed")
    ]
    det_fatals = [d for d in det_findings if d.severity == "fatal"]

    non_global_fatals = [it for it in fatal_checklist if not _is_global_redline_item(it)]
    global_fatals = [it for it in fatal_checklist if _is_global_redline_item(it)]

    linked_sec_ids = {m.section_id for it in non_global_fatals for m in it.matched_sections if m.section_id}
    has_tpl_fatal = any(_is_template_format_item(it) for it in non_global_fatals)

    unlinked_det_fatals = [
        d
        for d in det_fatals
        if not (d.section_id and d.section_id in linked_sec_ids)
        and not (has_tpl_fatal and d.rule_type == "template_format_mismatch")
    ]

    if global_fatals:
        deduped = len(non_global_fatals) + max(len(global_fatals), len(unlinked_det_fatals))
    else:
        deduped = len(non_global_fatals) + len(unlinked_det_fatals)
    return deduped, len(fatal_checklist), len(det_fatals)


async def assemble_final_report(project_id: str, response_ast: DocumentAST) -> InspectionReport | None:
    proj = get_project(project_id)
    if not proj:
        return None

    enabled_items = [it for it in proj.checklist if it.enabled]
    total = len(enabled_items)
    passed = sum(1 for it in enabled_items if it.compliance_status == "passed")
    partial = sum(
        1
        for it in enabled_items
        if it.compliance_status == "partial"
        or (it.compliance_status == "unchecked" and it.run_status == "failed")
    )
    missing = sum(1 for it in enabled_items if it.compliance_status == "missing")
    unresolved = total - passed

    fatal_issues, chk_fatal_cnt, det_fatal_cnt = _compute_deduped_fatal_count(
        enabled_items, response_ast.deterministic_findings
    )

    score_issues = sum(
        1
        for it in enabled_items
        if it.risk_level == "score_loss"
        and (it.compliance_status in ("partial", "missing") or it.run_status == "failed")
    )
    minor_issues = sum(
        1
        for it in enabled_items
        if it.risk_level == "minor"
        and (it.compliance_status in ("partial", "missing") or it.run_status == "failed")
    )
    det_warning_count = sum(1 for d in response_ast.deterministic_findings if d.severity == "warning")

    cat_stats: list[CategoryStat] = []
    for cat_key, cat_label in CATEGORY_LABELS.items():
        c_items = [it for it in enabled_items if it.category == cat_key]
        if not c_items:
            continue
        cat_stats.append(
            CategoryStat(
                category=cat_key,
                label=cat_label,
                total=len(c_items),
                passed=sum(1 for it in c_items if it.compliance_status == "passed"),
                partial=sum(
                    1
                    for it in c_items
                    if it.compliance_status == "partial"
                    or (it.compliance_status == "unchecked" and it.run_status == "failed")
                ),
                missing=sum(1 for it in c_items if it.compliance_status == "missing"),
            )
        )

    scoring_summary: ScoringSummary | None = None
    if proj.scoring_plan and proj.scoring_plan.criteria:
        scoring_summary = aggregate_scoring_summary(proj.scoring_plan)

    scoring_total_cnt = scoring_summary.total_criteria if scoring_summary else 0
    total_work = total + scoring_total_cnt

    await EVENT_BUS.sync_and_broadcast_telemetry(
        project_id,
        stage="assembling_report",
        stage_label="汇总中",
        completed_items=total_work,
        total_items=total_work,
    )

    # Build digest of all items, template comparisons, scoring results & deterministic redlines
    item_lines: list[str] = []
    for it in enabled_items:
        loc_str = " / ".join(f"{m.breadcrumb}({m.page_label})" for m in it.matched_sections[:2]) or "未定位"
        tags: list[str] = []
        if it.is_mandatory:
            tags.append("★/▲强制条款")
        if it.run_status == "failed":
            tags.append("执行失败")
        if it.quote_verified is False:
            tags.append("引用未核实")
        tag_str = f" [{'·'.join(tags)}]" if tags else ""
        item_lines.append(
            f"- [{it.item_id}] ({CATEGORY_LABELS.get(it.category)} | {RISK_LABELS.get(it.risk_level)}){tag_str} "
            f"{it.title} => 【{STATUS_LABELS.get(it.compliance_status, it.compliance_status)}】 "
            f"| 位置: {loc_str} | 结论: {it.conclusion} | 建议: {it.remediation}"
        )

    det_lines = [
        f"- [{d.severity.upper()}] {d.page_hint} {d.breadcrumb}: {d.title} — {d.detail}"
        for d in response_ast.deterministic_findings[:25]
    ]

    tpl_lines = [
        f"- 模板《{tc.tender_filename}/{tc.tender_sheet_name}》=> {tc.status}: {tc.summary}"
        for tc in response_ast.template_comparisons
    ]

    scoring_block = ""
    if scoring_summary:
        is_w = scoring_summary.scoring_mode == "weighted"
        dim_lines = [
            (
                f"  - {d.name}: 原始 {d.raw_scored:g}/{d.raw_max_score:g} × 权重 {int(round(d.weight*100))}% = 加权 {d.weighted_score:g}/{d.weighted_max_score:g}（{d.note or '实评'}）"
                if is_w and d.weight < 0.999
                else f"  - {d.name}: {d.weighted_score:g}/{d.weighted_max_score:g}分（{d.note or '实评'}）"
            )
            for d in scoring_summary.dimension_summaries
        ]
        ded_lines = [f"  - {x}" for x in scoring_summary.top_deductions[:5]]
        incomplete_warn = ""
        if not scoring_summary.is_complete or scoring_summary.failed_criteria > 0:
            failed_titles = [
                f"{c.criterion_id} {c.title}（满分{c.max_score:g}分）"
                for c in (proj.scoring_plan.criteria if proj.scoring_plan else [])
                if c.enabled and c.score_status == "failed"
            ]
            incomplete_warn = (
                f"- 【严重提示：评分不完整（is_complete=False）】有 {scoring_summary.failed_criteria} 项评分因模型调用异常/超时未能完成"
                f"（涉及加权满分 {scoring_summary.failed_weighted_max:g} 分：{('、'.join(failed_titles[:6])) or '详见评分明细'}）。\n"
                f"- 已实际客观评分部分：{scoring_summary.evaluated_score:g} / {scoring_summary.evaluated_max_score:g} 分"
                f"（得分率 {scoring_summary.evaluated_rate_pct:g}%）。\n"
                f"- 【严禁错误归因】：请如实说明有 {scoring_summary.failed_criteria} 项因执行异常未评分，严禁将未评/异常项归咎于投标文件方案薄弱或缺失！\n"
            )
        scoring_block = (
            f"\n\n【模拟评分汇总（来源：{scoring_summary.source_label}）】:\n"
            f"{incomplete_warn}"
            f"- 最终综合评分：{scoring_summary.final_score:g} / {scoring_summary.final_max_score:g}（{scoring_summary.grade_label}）\n"
            f"- 技术标得分：{scoring_summary.technical_score:g} / {scoring_summary.technical_max_score:g}（加权折算 {scoring_summary.technical_weighted_score:g} / {scoring_summary.technical_weighted_max:g}）\n"
            f"- 总评分表分维汇总:\n" + "\n".join(dim_lines) + "\n"
            + (f"- 主要失分项:\n" + "\n".join(ded_lines) if ded_lines else "")
        )

    assembler_input = (
        f"项目名称：{proj.name}\n"
        f"目标标段：{proj.target_lot or '全标段'}\n"
        f"统计概览：共检查 {total} 项，已响应 {passed} 项，待补充/存疑 {partial} 项，未响应 {missing} 项；"
        f"其中废标红线风险点 {fatal_issues} 处（清单红线项 {chk_fatal_cnt} 项、确定性致命预警 {det_fatal_cnt} 处，去重后 {fatal_issues} 处），"
        f"评分扣分风险 {score_issues} 处，形式瑕疵 {minor_issues} 处，确定性形式预警 {det_warning_count} 处。\n\n"
        f"【逐项检查明细】:\n" + "\n".join(item_lines) + "\n\n"
        f"【内置确定性形式扫描发现】:\n" + ("\n".join(det_lines) if det_lines else "无异常")
        + ("\n\n【招标 Excel 附件模板格式比对】:\n" + "\n".join(tpl_lines) if tpl_lines else "")
        + scoring_block
    )

    template_mismatches = sum(1 for tc in response_ast.template_comparisons if tc.status != "consistent")
    unverified_cnt = sum(1 for it in enabled_items if it.quote_verified is False)

    # Fallback defaults in case report_assembler API errors at the very end
    default_verdict = (
        "high_risk"
        if fatal_issues > 0
        else (
            "needs_fix"
            if (partial + missing + unresolved + score_issues + minor_issues + det_warning_count + template_mismatches) > 0
            else "ready"
        )
    )
    default_label = (
        "存在废标红线缺项，严禁直接封标"
        if default_verdict == "high_risk"
        else ("存在待补充项，整改后可封标" if default_verdict == "needs_fix" else "全部要求已响应，具备封标条件")
    )
    base_score = int(round((passed / max(1, total)) * 100)) - (fatal_issues * 12) - (partial * 3)
    if default_verdict == "high_risk":
        base_score = min(75, base_score)
    elif default_verdict == "needs_fix":
        base_score = min(92, base_score)
    default_score = max(0, min(100, base_score))

    verdict = default_verdict
    verdict_label = default_label
    readiness_score = default_score
    scoring_fail_clause = (
        f"，另有 {scoring_summary.failed_criteria} 项评分因执行异常未完成（涉及加权 {scoring_summary.failed_weighted_max:g} 分，建议复检）"
        if (scoring_summary and scoring_summary.failed_criteria > 0)
        else ""
    )
    exec_summary = (
        f"本次共核查 {total} 项要求：通过 {passed} 项，待补充 {partial} 项，未响应 {missing} 项"
        f"{f'，引用未核实 {unverified_cnt} 项' if unverified_cnt else ''}"
        f"{f'，形式预警 {len(response_ast.deterministic_findings)} 处' if response_ast.deterministic_findings else ''}"
        f"{scoring_fail_clause}。"
    )
    key_risks, priority_actions = _build_prioritized_fallback_risks_and_actions(
        enabled_items, response_ast.deterministic_findings, response_ast
    )

    if LLM_GATEWAY.has_configured_key("report_assembler"):
        try:
            rep_json, _, _ = await LLM_GATEWAY.chat_json(
                project_id=project_id,
                role="report_assembler",
                system_prompt=REPORT_ASSEMBLER_SYSTEM_PROMPT,
                user_prompt=assembler_input,
                temperature=0.0,
                max_tokens=8192,
            )
            rep_payload = ReportAssemblerResponsePayload.from_raw(rep_json)
            verdict_overridden = False
            if rep_payload.verdict_recognized:
                v_raw = rep_payload.overall_verdict
                if fatal_issues > 0 and v_raw != "high_risk":
                    verdict = "high_risk"
                    verdict_overridden = True
                elif (unresolved > 0 or minor_issues > 0 or det_warning_count > 0 or template_mismatches > 0) and v_raw == "ready":
                    verdict = "needs_fix"
                    verdict_overridden = True
                else:
                    verdict = v_raw
            else:
                verdict_overridden = True

            if not verdict_overridden and rep_payload.verdict_label:
                verdict_label = rep_payload.verdict_label
            else:
                verdict_label = default_label

            if rep_payload.readiness_score is not None:
                readiness_score = rep_payload.readiness_score
            if verdict == "high_risk":
                readiness_score = min(75, readiness_score)
            elif verdict == "needs_fix":
                readiness_score = min(92, readiness_score)

            if rep_payload.executive_summary:
                exec_summary = rep_payload.executive_summary
            if rep_payload.key_risks:
                key_risks = deduplicate_findings(rep_payload.key_risks, limit=8)
            if rep_payload.priority_actions:
                priority_actions = deduplicate_findings(rep_payload.priority_actions, limit=8)
        except Exception:
            pass

    report = InspectionReport(
        generated_at=now_iso(),
        project_name=proj.name,
        target_lot=proj.target_lot,
        overall_verdict=verdict,  # type: ignore[arg-type]
        verdict_label=verdict_label,
        readiness_score=readiness_score,
        executive_summary=exec_summary,
        key_risks=key_risks,
        priority_actions=priority_actions,
        total_items=total,
        passed_count=passed,
        partial_count=partial,
        missing_count=missing,
        fatal_issue_count=fatal_issues,
        score_issue_count=score_issues,
        minor_issue_count=minor_issues,
        category_stats=cat_stats,
        deterministic_findings=response_ast.deterministic_findings,
        template_comparisons=response_ast.template_comparisons,
        scoring_summary=scoring_summary,
    )

    update_project_fields(project_id, report_json=report.model_dump_json(), stage="completed")
    await EVENT_BUS.sync_and_broadcast_telemetry(
        project_id,
        stage="completed",
        stage_label="已完成",
        completed_items=total_work,
        total_items=total_work,
    )
    await EVENT_BUS.emit(project_id, "report_ready", report.model_dump())

    score_headline = ""
    if scoring_summary:
        score_headline = (
            f"\n- 最终评分 **`{scoring_summary.final_score:g} / {scoring_summary.final_max_score:g}`**（{scoring_summary.grade_label} · {scoring_summary.source_label}）"
            + (
                f" · 技术标 `{scoring_summary.technical_score:g}/{scoring_summary.technical_max_score:g}`"
                if scoring_summary.technical_max_score > 0
                else ""
            )
        )
    msg_body = (
        f"**{report.verdict_label}** · 就绪度 `{report.readiness_score}/100`\n\n"
        f"- 通过 `{passed}` · 待补充 `{partial}` · 未响应 `{missing}` · 红线 `{fatal_issues}`"
        f"{score_headline}\n\n"
        f"{report.executive_summary}"
    )
    chat_msg = append_message(
        project_id,
        role="assistant",
        content=msg_body,
        msg_type="report_ready",
        meta={
            "verdict": report.overall_verdict,
            "readiness_score": report.readiness_score,
            "final_score": scoring_summary.final_score if scoring_summary else None,
            "final_max_score": scoring_summary.final_max_score if scoring_summary else None,
        },
    )
    await EVENT_BUS.emit(project_id, "chat_message", chat_msg.model_dump())
    return report
