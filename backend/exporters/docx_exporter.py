"""Formal Word (.docx) Inspection Report Generator using python-docx."""

from __future__ import annotations

import sys
from pathlib import Path

from docx import Document
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, RGBColor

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
from backend.schemas import (
    CATEGORY_LABELS,
    RISK_LABELS,
    STATUS_LABELS,
    ProjectDetail,
)

_DEFAULT_CN_FONT = "Microsoft YaHei" if sys.platform == "win32" else "PingFang SC"


def _set_cn_font(run, font_name: str = _DEFAULT_CN_FONT, size_pt: float = 10.5, bold: bool = False, color: RGBColor | None = None) -> None:
    run.font.name = font_name
    run._element.rPr.rFonts.set(qn("w:eastAsia"), font_name)
    run.font.size = Pt(size_pt)
    run.bold = bold
    if color:
        run.font.color.rgb = color


def build_docx_report(proj: ProjectDetail) -> Path:
    ensure_data_dirs()
    out_path = REPORTS_DIR / f"{proj.id}_report.docx"
    rep = proj.report
    assert rep is not None

    doc = Document()
    for section in doc.sections:
        section.top_margin = Cm(2.2)
        section.bottom_margin = Cm(2.2)
        section.left_margin = Cm(2.0)
        section.right_margin = Cm(2.0)

    # Title
    title_p = doc.add_paragraph()
    title_p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    r_title = title_p.add_run(f"{proj.name} — 投标响应核查报告")
    _set_cn_font(r_title, size_pt=18, bold=True, color=RGBColor(0x1D, 0x1D, 0x1F))

    meta_p = doc.add_paragraph()
    meta_p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    live_ss = current_scoring_summary(proj)
    ss_metrics = scoring_view_metrics(live_ss, proj.scoring_plan) if live_ss else None
    if live_ss and ss_metrics:
        fail_tag = f" · {ss_metrics.failed_criteria} 项评分异常" if ss_metrics.failed_criteria > 0 else ""
        score_meta = (
            f"    |    模拟最终评分：{live_ss.final_score:g}/{live_ss.final_max_score:g}"
            f"（{ss_metrics.grade_display}{fail_tag}）"
        )
    else:
        score_meta = ""
    r_meta = meta_p.add_run(
        f"目标标段：{proj.target_lot or '全标段'}{score_meta}    |    就绪度：{rep.readiness_score}/100    |    生成时间：{rep.generated_at[:19].replace('T', ' ')}"
    )
    _set_cn_font(r_meta, size_pt=9.5, color=RGBColor(0x6E, 0x6E, 0x73))

    # Prominent Scoring Overview Section
    if live_ss and ss_metrics:
        ss = live_ss
        hs = doc.add_paragraph()
        _set_cn_font(
            hs.add_run("【模拟评分总览】"),
            size_pt=13.5,
            bold=True,
            color=RGBColor(0xB4, 0x53, 0x09) if not ss_metrics.is_complete else RGBColor(0x00, 0x7A, 0xFF),
        )
        sp_score = doc.add_paragraph()
        _set_cn_font(sp_score.add_run("最终综合评分："), size_pt=11.5, bold=True)
        _set_cn_font(
            sp_score.add_run(f"{ss.final_score:g} / {ss.final_max_score:g} 分（{ss_metrics.grade_display}）"),
            size_pt=12.5,
            bold=True,
            color=RGBColor(0xB4, 0x53, 0x09) if not ss_metrics.is_complete else RGBColor(0x00, 0x7A, 0xFF),
        )
        eval_part = (
            f"  |  已实评：{ss.evaluated_score:g}/{ss.evaluated_max_score:g}（{ss_metrics.evaluated_rate_pct:g}%）"
            if 0 < ss.evaluated_max_score < ss.final_max_score
            else ""
        )
        fail_part = (
            f"  |  {ss_metrics.failed_criteria} 项评分异常"
            + (f"（涉及 {ss_metrics.failed_weighted_max:g} 分）" if ss_metrics.failed_weighted_max > 0 else "")
            if ss_metrics.failed_criteria > 0
            else ""
        )
        _set_cn_font(
            sp_score.add_run(
                f"    来源：{ss.source_label}"
                + (f"  |  技术标得分：{ss.technical_score:g}/{ss.technical_max_score:g}" if ss.technical_max_score > 0 else "")
                + eval_part
                + fail_part
            ),
            size_pt=9.5,
            color=RGBColor(0x6E, 0x6E, 0x73),
        )
        if ss_metrics.incomplete_warning:
            warn_p = doc.add_paragraph()
            _set_cn_font(
                warn_p.add_run(ss_metrics.incomplete_warning),
                size_pt=9.5,
                bold=True,
                color=RGBColor(0xB4, 0x53, 0x09),
            )
        if ss.source_note:
            sn_p = doc.add_paragraph()
            _set_cn_font(sn_p.add_run(f"说明：{ss.source_note}"), size_pt=9, color=RGBColor(0x6E, 0x6E, 0x73))

        if ss.dimension_summaries:
            dim_tbl = doc.add_table(rows=1, cols=5)
            dim_tbl.style = "Table Grid"
            dim_tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
            for idx, text in enumerate(["总评分维度", "原始得分 / 满分", "权重", "加权得分 / 满分", "状态说明"]):
                _set_cn_font(dim_tbl.rows[0].cells[idx].paragraphs[0].add_run(text), size_pt=9.5, bold=True)
            for ds in ss.dimension_summaries:
                rc = dim_tbl.add_row().cells
                wt_lbl = format_dimension_weight(ss.scoring_mode, ds.weight)
                vals = [
                    ds.name,
                    f"{ds.raw_scored:g} / {ds.raw_max_score:g}",
                    wt_lbl,
                    f"{ds.weighted_score:g} / {ds.weighted_max_score:g}",
                    ds.note or "实评",
                ]
                for idx, v in enumerate(vals):
                    _set_cn_font(rc[idx].paragraphs[0].add_run(v), size_pt=9)

        if proj.scoring_plan and proj.scoring_plan.criteria:
            doc.add_paragraph()
            sub_h = doc.add_paragraph()
            _set_cn_font(sub_h.add_run("评分项逐条得分明细（技术评分表与总评分表）"), size_pt=11, bold=True)
            sc_tbl = doc.add_table(rows=1, cols=5)
            sc_tbl.style = "Table Grid"
            for idx, text in enumerate(["所属表 / 类别", "评分项", "得分 / 满分", "档位", "打分依据与提分建议"]):
                _set_cn_font(sc_tbl.rows[0].cells[idx].paragraphs[0].add_run(text), size_pt=9, bold=True)
            for sc in proj.scoring_plan.criteria:
                if not sc.enabled:
                    continue
                rc = sc_tbl.add_row().cells
                tbl_lbl = "技术评分表" if sc.table_type == "technical" else "总评分表"
                awarded_disp = criterion_awarded_display(sc)
                score_str = (
                    f"{awarded_disp:g} / {sc.max_score:g}"
                    if isinstance(awarded_disp, float)
                    else f"{awarded_disp} / {sc.max_score:g}"
                )
                score_color = RGBColor(0xDC, 0x26, 0x26) if sc.score_status == "failed" else None
                _set_cn_font(rc[0].paragraphs[0].add_run(f"{tbl_lbl}\n{sc.category}"), size_pt=8.5)
                _set_cn_font(rc[1].paragraphs[0].add_run(sc.title), size_pt=8.5, bold=True)
                _set_cn_font(rc[2].paragraphs[0].add_run(score_str), size_pt=8.5, bold=True, color=score_color)
                _set_cn_font(rc[3].paragraphs[0].add_run(criterion_status_label(sc)), size_pt=8.5, color=score_color)
                detail_txt = sc.rationale
                if sc.improvement_tip:
                    detail_txt += f"\n[提分建议] {sc.improvement_tip}"
                _set_cn_font(rc[4].paragraphs[0].add_run(detail_txt), size_pt=8.5)
        doc.add_paragraph()

    sec_num = 1
    _cn_nums = ["一", "二", "三", "四", "五", "六", "七"]

    def _next_h(title_text: str) -> str:
        nonlocal sec_num
        lbl = _cn_nums[sec_num - 1] if sec_num <= len(_cn_nums) else str(sec_num)
        sec_num += 1
        return f"{lbl}、{title_text}"

    # Section: Executive Conclusion
    h1 = doc.add_paragraph()
    _set_cn_font(h1.add_run(_next_h("总体核查结论与统计概览")), size_pt=13.5, bold=True)

    verdict_color = (
        RGBColor(0x15, 0x80, 0x3D)
        if rep.overall_verdict == "ready"
        else (RGBColor(0xB4, 0x53, 0x09) if rep.overall_verdict == "needs_fix" else RGBColor(0xDC, 0x26, 0x26))
    )
    vp = doc.add_paragraph()
    _set_cn_font(vp.add_run("封标评估结论："), size_pt=11, bold=True)
    _set_cn_font(vp.add_run(rep.verdict_label), size_pt=11, bold=True, color=verdict_color)

    sp = doc.add_paragraph()
    _set_cn_font(sp.add_run(rep.executive_summary), size_pt=10.5)

    # Category summary table
    if rep.category_stats:
        cat_tbl = doc.add_table(rows=1, cols=5)
        cat_tbl.style = "Table Grid"
        cat_tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
        hdrs = ["检查维度", "条款总数", "已响应", "待补充/存疑", "未响应"]
        for idx, text in enumerate(hdrs):
            c = cat_tbl.rows[0].cells[idx]
            p = c.paragraphs[0]
            _set_cn_font(p.add_run(text), size_pt=9.5, bold=True)
        for cs in rep.category_stats:
            row = cat_tbl.add_row().cells
            vals = [cs.label, str(cs.total), str(cs.passed), str(cs.partial), str(cs.missing)]
            for idx, v in enumerate(vals):
                _set_cn_font(row[idx].paragraphs[0].add_run(v), size_pt=9.5)

    # Section: Priority Remediation Actions
    if rep.priority_actions:
        doc.add_paragraph()
        h2 = doc.add_paragraph()
        _set_cn_font(h2.add_run(_next_h("封标前优先整改事项")), size_pt=13.5, bold=True)
        for idx, act in enumerate(rep.priority_actions, start=1):
            ap = doc.add_paragraph()
            _set_cn_font(ap.add_run(f"{idx}. {act}"), size_pt=10.5)

    # Section: Template Format Comparison (if Tender contains embedded Excel templates)
    if rep.template_comparisons:
        doc.add_paragraph()
        htpl = doc.add_paragraph()
        _set_cn_font(htpl.add_run(_next_h("招标内嵌 Excel 模板格式一致性比对")), size_pt=13.5, bold=True)
        tpl_tbl = doc.add_table(rows=1, cols=4)
        tpl_tbl.style = "Table Grid"
        for idx, text in enumerate(["招标模板附件 / Sheet", "比对结果", "投标匹配位置", "格式差异说明"]):
            _set_cn_font(tpl_tbl.rows[0].cells[idx].paragraphs[0].add_run(text), size_pt=9.5, bold=True)
        for tc in rep.template_comparisons:
            rc = tpl_tbl.add_row().cells
            st_lbl = {"consistent": "格式一致", "inconsistent": "存在差异", "missing": "未匹配"}.get(tc.status, tc.status)
            _set_cn_font(rc[0].paragraphs[0].add_run(f"{tc.tender_filename}\n{tc.tender_sheet_name}"), size_pt=9)
            _set_cn_font(rc[1].paragraphs[0].add_run(st_lbl), size_pt=9, bold=True)
            _set_cn_font(
                rc[2].paragraphs[0].add_run(f"{tc.response_page_hint} {tc.response_target_label}".strip() or "未找到"),
                size_pt=9,
            )
            _set_cn_font(rc[3].paragraphs[0].add_run(tc.summary), size_pt=9)

    # Section: Deterministic Formal Redlines
    if rep.deterministic_findings:
        doc.add_paragraph()
        h3 = doc.add_paragraph()
        _set_cn_font(h3.add_run(_next_h("系统固有形式与留空扫描预警")), size_pt=13.5, bold=True)
        det_tbl = doc.add_table(rows=1, cols=4)
        det_tbl.style = "Table Grid"
        for idx, text in enumerate(["级别", "页码", "章节位置", "预警问题与说明"]):
            _set_cn_font(det_tbl.rows[0].cells[idx].paragraphs[0].add_run(text), size_pt=9.5, bold=True)
        for d in rep.deterministic_findings:
            rc = det_tbl.add_row().cells
            sev_map = {"fatal": "废标红线", "warning": "重要提醒", "info": "提示"}
            _set_cn_font(rc[0].paragraphs[0].add_run(sev_map.get(d.severity, d.severity)), size_pt=9)
            _set_cn_font(rc[1].paragraphs[0].add_run(d.page_hint), size_pt=9)
            _set_cn_font(rc[2].paragraphs[0].add_run(d.breadcrumb), size_pt=9)
            _set_cn_font(rc[3].paragraphs[0].add_run(f"{d.title}：{d.detail}"), size_pt=9)

    # Section: Clause-by-Clause Detailed Table
    doc.add_paragraph()
    h4 = doc.add_paragraph()
    _set_cn_font(h4.add_run(_next_h("招标要求逐项核查明细表")), size_pt=13.5, bold=True)

    enabled_items = [it for it in proj.checklist if it.enabled]
    item_tbl = doc.add_table(rows=1, cols=6)
    item_tbl.style = "Table Grid"
    cols_hdr = ["编号", "维度/风险", "检查项与招标要求", "响应状态", "我方响应定位", "核查结论与建议"]
    for idx, text in enumerate(cols_hdr):
        _set_cn_font(item_tbl.rows[0].cells[idx].paragraphs[0].add_run(text), size_pt=9, bold=True)

    for it in enabled_items:
        rc = item_tbl.add_row().cells
        _set_cn_font(rc[0].paragraphs[0].add_run(it.item_id), size_pt=8.5)
        risk_cell_text = f"{CATEGORY_LABELS.get(it.category, it.category)}\n[{RISK_LABELS.get(it.risk_level, it.risk_level)}]"
        mand_badge = mandatory_badge_label(it)
        if mand_badge:
            risk_cell_text += f"\n{mand_badge}"
        risk_color = (
            RGBColor(0xDC, 0x26, 0x26)
            if mand_badge == "★强制"
            else (RGBColor(0xB4, 0x53, 0x09) if mand_badge == "▲关键" else None)
        )
        _set_cn_font(
            rc[1].paragraphs[0].add_run(risk_cell_text),
            size_pt=8.5,
            bold=bool(mand_badge),
            color=risk_color,
        )
        _set_cn_font(
            rc[2].paragraphs[0].add_run(f"【{format_checklist_title(it)}】\n{it.requirement_text}"),
            size_pt=8.5,
        )

        st_color = (
            RGBColor(0x15, 0x80, 0x3D)
            if it.compliance_status == "passed"
            else (RGBColor(0xB4, 0x53, 0x09) if it.compliance_status == "partial" else RGBColor(0xDC, 0x26, 0x26))
        )
        _set_cn_font(
            rc[3].paragraphs[0].add_run(STATUS_LABELS.get(it.compliance_status, it.compliance_status)),
            size_pt=9,
            bold=True,
            color=st_color,
        )
        if is_quote_unverified(it):
            _set_cn_font(
                rc[3].paragraphs[0].add_run("\n[引用未核实]"),
                size_pt=8,
                bold=True,
                color=RGBColor(0xB4, 0x53, 0x09),
            )

        loc_text = "\n".join(f"{m.page_label} {m.breadcrumb}" for m in it.matched_sections[:3]) or "未定位"
        _set_cn_font(rc[4].paragraphs[0].add_run(loc_text), size_pt=8.5)

        conc = format_checklist_conclusion(it)
        if it.vision_note:
            conc += f"\n[验图] {it.vision_note}"
        if it.remediation and it.compliance_status != "passed":
            conc += f"\n[整改] {it.remediation}"
        _set_cn_font(rc[5].paragraphs[0].add_run(conc), size_pt=8.5)

    doc.save(str(out_path))
    return out_path
