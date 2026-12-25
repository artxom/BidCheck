"""Excel (.xlsx) Team Remediation Checklist Generator using openpyxl."""

from __future__ import annotations

from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from backend.config import REPORTS_DIR, ensure_data_dirs
from backend.exporters._scoring_view import (
    criterion_awarded_display,
    criterion_status_label,
    current_scoring_summary,
    format_checklist_conclusion,
    format_checklist_title,
    format_dimension_weight,
    is_quote_unverified,
    mandatory_badge_label,
    scoring_view_metrics,
)
from backend.parsers.indexer import parse_and_cache_document
from backend.schemas import (
    CATEGORY_LABELS,
    RISK_LABELS,
    STATUS_LABELS,
    ChecklistItem,
    ProjectDetail,
)


def build_xlsx_checklist(proj: ProjectDetail) -> Path:
    ensure_data_dirs()
    out_path = REPORTS_DIR / f"{proj.id}_checklist.xlsx"

    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "条款整改销项表"

    thin = Side(border_style="thin", color="E5E7EB")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    hdr_fill = PatternFill(start_color="1D1D1F", end_color="1D1D1F", fill_type="solid")
    hdr_font = Font(name="PingFang SC", size=10, bold=True, color="FFFFFF")
    body_font = Font(name="PingFang SC", size=10, color="1D1D1F")

    fill_passed = PatternFill(start_color="DCFCE7", end_color="DCFCE7", fill_type="solid")
    fill_partial = PatternFill(start_color="FEF3C7", end_color="FEF3C7", fill_type="solid")
    fill_missing = PatternFill(start_color="FEE2E2", end_color="FEE2E2", fill_type="solid")

    headers = [
        "检查编号",
        "检查维度",
        "风险等级",
        "检查项标题",
        "响应状态",
        "我方响应页码与章节",
        "核查结论",
        "整改建议",
        "图面核验说明",
        "招标文件要求原文",
        "责任人(认领)",
        "销项状态",
    ]
    ws.append(headers)
    ws.freeze_panes = "A2"

    for col_idx in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.fill = hdr_fill
        cell.font = hdr_font
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    ws.row_dimensions[1].height = 26

    # Sort unresolved items first, then fatal -> score_loss -> minor, then mandatory, then status -> order_index
    status_priority = {"missing": 0, "partial": 1, "unchecked": 2, "passed": 3}
    risk_priority = {"fatal": 0, "score_loss": 1, "minor": 2}

    def _item_sort_key(x: ChecklistItem) -> tuple[int, int, int, int, int]:
        is_failed_run = getattr(x, "run_status", "") == "failed"
        unresolved = 0 if (x.compliance_status != "passed" or is_failed_run) else 1
        eff_status = 0 if (x.compliance_status == "missing" or is_failed_run) else status_priority.get(x.compliance_status, 9)
        return (
            unresolved,
            risk_priority.get(x.risk_level, 9),
            0 if getattr(x, "is_mandatory", False) else 1,
            eff_status,
            x.order_index,
        )

    sorted_items = sorted([it for it in proj.checklist if it.enabled], key=_item_sort_key)

    for r_idx, it in enumerate(sorted_items, start=2):
        loc_str = " ; ".join(f"[{m.page_label}] {m.breadcrumb}" for m in it.matched_sections) or "未定位"
        sign_off_default = (
            "无需整改"
            if (it.compliance_status == "passed" and getattr(it, "run_status", "") != "failed")
            else "待处理"
        )
        risk_lbl = RISK_LABELS.get(it.risk_level, it.risk_level)
        mand_badge = mandatory_badge_label(it)
        if mand_badge:
            risk_lbl = f"{risk_lbl}（{mand_badge}）"
        status_lbl = STATUS_LABELS.get(it.compliance_status, it.compliance_status)
        unverified = is_quote_unverified(it)
        if unverified:
            status_lbl = f"{status_lbl}\n[引用未核实]"
        row_vals = [
            it.item_id,
            CATEGORY_LABELS.get(it.category, it.category),
            risk_lbl,
            format_checklist_title(it),
            status_lbl,
            loc_str,
            format_checklist_conclusion(it),
            it.remediation,
            it.vision_note,
            it.requirement_text,
            "",
            sign_off_default,
        ]
        ws.append(row_vals)
        for c_idx in range(1, len(headers) + 1):
            c = ws.cell(row=r_idx, column=c_idx)
            c.font = body_font
            c.border = border
            c.alignment = Alignment(vertical="top", wrap_text=True)
            if c_idx == 3 and mand_badge:
                c.font = Font(
                    name="PingFang SC",
                    size=10,
                    bold=True,
                    color="DC2626" if mand_badge == "★强制" else "B45309",
                )
            if c_idx == 5:
                c.alignment = Alignment(horizontal="center", vertical="top", wrap_text=True)
                if it.compliance_status == "missing":
                    c.fill = fill_missing
                elif it.compliance_status == "partial" or unverified:
                    c.fill = fill_partial
                elif it.compliance_status == "passed":
                    c.fill = fill_passed

    col_widths = [11, 16, 11, 26, 12, 34, 38, 34, 24, 42, 14, 12]
    for idx, w in enumerate(col_widths, start=1):
        ws.column_dimensions[get_column_letter(idx)].width = w
    ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{max(2, len(sorted_items) + 1)}"

    # Sheet 2: Deterministic Formal Redlines
    det_list = proj.report.deterministic_findings if proj.report else []
    if not det_list and proj.response_doc:
        src = proj.response_doc.metadata.get("source_path", "")
        if src and Path(src).exists():
            ast = parse_and_cache_document(src, "response", proj.response_doc.doc_id)
            det_list = ast.deterministic_findings

    ws2 = wb.create_sheet(title="内置形式与留空预警")
    h2 = ["编号", "严重程度", "规则类型", "页码区间", "章节路径", "预警标题", "详细说明", "原文片段"]
    ws2.append(h2)
    ws2.freeze_panes = "A2"
    for col_idx in range(1, len(h2) + 1):
        c = ws2.cell(row=1, column=col_idx)
        c.fill = hdr_fill
        c.font = hdr_font
        c.alignment = Alignment(horizontal="center", vertical="center")
    ws2.row_dimensions[1].height = 24

    for r_idx, df in enumerate(det_list, start=2):
        ws2.append(
            [
                df.finding_id,
                "废标红线" if df.severity == "fatal" else ("重要提醒" if df.severity == "warning" else "提示"),
                df.rule_type,
                df.page_hint,
                df.breadcrumb,
                df.title,
                df.detail,
                df.snippet,
            ]
        )
        for c_idx in range(1, len(h2) + 1):
            c = ws2.cell(row=r_idx, column=c_idx)
            c.font = body_font
            c.border = border
            c.alignment = Alignment(vertical="top", wrap_text=True)
            if c_idx == 2:
                c.fill = fill_missing if df.severity == "fatal" else fill_partial

    w2 = [10, 12, 18, 12, 36, 30, 42, 36]
    for idx, w in enumerate(w2, start=1):
        ws2.column_dimensions[get_column_letter(idx)].width = w

    # Sheet 3: Simulated Scoring Table (Overall + Technical Criteria)
    if proj.scoring_plan and proj.scoring_plan.criteria:
        ws3 = wb.create_sheet(title="模拟评分表")
        ss = current_scoring_summary(proj)
        if ss is not None:
            ss_metrics = scoring_view_metrics(ss, proj.scoring_plan)
            fail_suffix = (
                f" · {ss_metrics.failed_criteria} 项评分异常"
                if ss_metrics.failed_criteria > 0
                else ""
            )
            ws3.append([
                "最终综合评分",
                f"{ss.final_score:g} / {ss.final_max_score:g} ({ss_metrics.grade_display}{fail_suffix})",
                "评分表来源",
                ss.source_label,
                "技术标得分",
                f"{ss.technical_score:g} / {ss.technical_max_score:g}",
                "说明",
                ss.source_note,
            ])
            if ss_metrics.incomplete_warning:
                eval_str = (
                    f"{ss.evaluated_score:g} / {ss.evaluated_max_score:g} ({ss_metrics.evaluated_rate_pct:g}%)"
                    if ss.evaluated_max_score > 0
                    else "暂无"
                )
                ws3.append([
                    "完整性警告",
                    ss_metrics.incomplete_warning,
                    "异常项数",
                    f"{ss_metrics.failed_criteria} 项评分异常",
                    "已实评得分",
                    eval_str,
                    "异常涉及分值",
                    f"{ss_metrics.failed_weighted_max:g} 分",
                ])
                warn_row = ws3.max_row
                for col_idx in range(1, 9):
                    wc = ws3.cell(row=warn_row, column=col_idx)
                    wc.fill = fill_partial
                    wc.font = Font(
                        name="PingFang SC",
                        size=10,
                        bold=(col_idx in (1, 2, 4)),
                        color="B45309",
                    )
                    wc.border = border
                    wc.alignment = Alignment(vertical="center", wrap_text=True)
            ws3.append([])
            ws3.append(["总评分维度", "原始得分", "原始满分", "权重", "加权得分", "加权满分", "得分率", "状态说明"])
            hdr_r_dim = ws3.max_row
            for col_idx in range(1, 9):
                c = ws3.cell(row=hdr_r_dim, column=col_idx)
                c.fill = hdr_fill
                c.font = hdr_font
                c.alignment = Alignment(horizontal="center", vertical="center")
            for ds in ss.dimension_summaries:
                wt_lbl = format_dimension_weight(ss.scoring_mode, ds.weight)
                ws3.append([
                    ds.name,
                    ds.raw_scored,
                    ds.raw_max_score,
                    wt_lbl,
                    ds.weighted_score,
                    ds.weighted_max_score,
                    f"{ds.score_rate_pct}%",
                    ds.note or "实评",
                ])
            ws3.append([])

        h3 = ["编号", "所属表", "一级类别", "评分项", "得分", "满分", "档位/状态", "打分依据与提分建议"]
        ws3.append(h3)
        hdr_r_crit = ws3.max_row
        for col_idx in range(1, len(h3) + 1):
            c = ws3.cell(row=hdr_r_crit, column=col_idx)
            c.fill = hdr_fill
            c.font = hdr_font
            c.alignment = Alignment(horizontal="center", vertical="center")
        for sc in proj.scoring_plan.criteria:
            if not sc.enabled:
                continue
            ws3.append([
                sc.criterion_id,
                "技术评分表" if sc.table_type == "technical" else "总评分表",
                sc.category,
                sc.title,
                criterion_awarded_display(sc),
                sc.max_score,
                criterion_status_label(sc),
                f"{sc.rationale}" + (f"\n[提分建议] {sc.improvement_tip}" if sc.improvement_tip else ""),
            ])
            crit_row = ws3.max_row
            for col_idx in range(1, len(h3) + 1):
                cc = ws3.cell(row=crit_row, column=col_idx)
                cc.font = body_font
                cc.border = border
                cc.alignment = Alignment(vertical="top", wrap_text=True)
                if sc.score_status == "failed" and col_idx in (5, 7):
                    cc.fill = fill_missing
                    cc.font = Font(name="PingFang SC", size=10, bold=True, color="DC2626")
        for idx, w in enumerate([11, 13, 16, 26, 12, 10, 14, 48], start=1):
            ws3.column_dimensions[get_column_letter(idx)].width = w

    # Sheet 4: Embedded Excel Template Format Comparison
    tpl_comps = proj.report.template_comparisons if proj.report else []
    if tpl_comps:
        ws4 = wb.create_sheet(title="模板格式比对")
        h4 = ["编号", "招标模板文件", "Sheet 名称", "比对状态", "投标匹配位置", "招标表头列", "投标表头列", "差异说明"]
        ws4.append(h4)
        for col_idx in range(1, len(h4) + 1):
            c = ws4.cell(row=1, column=col_idx)
            c.fill = hdr_fill
            c.font = hdr_font
            c.alignment = Alignment(horizontal="center", vertical="center")
        for tc in tpl_comps:
            st_lbl = {"consistent": "格式一致", "inconsistent": "存在差异", "missing": "未匹配"}.get(tc.status, tc.status)
            ws4.append([
                tc.comparison_id,
                tc.tender_filename,
                tc.tender_sheet_name,
                st_lbl,
                f"{tc.response_page_hint} {tc.response_target_label}".strip() or "未找到",
                " | ".join(tc.tender_headers),
                " | ".join(tc.response_headers),
                tc.summary,
            ])
        for idx, w in enumerate([10, 24, 18, 12, 26, 36, 36, 44], start=1):
            ws4.column_dimensions[get_column_letter(idx)].width = w

    wb.save(str(out_path))
    return out_path
