"""Regression tests for scoring-rubric extraction accuracy, score math, template format comparison
normalization, embedded-Excel edge cases and export/engine consistency (fully offline, synthetic data)."""

from __future__ import annotations

import io
import os
import tempfile
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from openpyxl import Workbook, load_workbook

_TEST_TMP_DIR = tempfile.mkdtemp(prefix="bidguard_scoring_acc_")
os.environ.setdefault("BIDGUARD_DATA_DIR", _TEST_TMP_DIR)

from backend.agents import scoring_engine as se  # noqa: E402
from backend.agents.scoring_engine import (  # noqa: E402
    _build_plan_from_det_rows,
    _build_tender_search_terms,
    _collect_media_round_robin,
    _extract_rows_from_table_grid,
    _infer_row_dim_type,
    _normalize_llm_scoring_plan,
    _normalize_section_ids,
    _parse_awarded_score,
    _parse_float,
    _parse_score_number,
    _retrieve_response_evidence,
    aggregate_scoring_summary,
    build_scoring_plan,
    extract_tender_scoring_candidates,
    score_single_criterion,
)
from backend.exporters._scoring_view import (  # noqa: E402
    criterion_awarded_display,
    criterion_status_label,
    current_scoring_summary,
    format_dimension_weight,
)
from backend.parsers.excel_parser import (  # noqa: E402
    detect_effective_headers,
    is_note_or_banner_row,
    parse_excel_bytes,
)
from backend.parsers.indexer import SectionRetriever  # noqa: E402
from backend.parsers.models import (  # noqa: E402
    DocumentAST,
    EmbeddedSpreadsheet,
    EmbeddedSpreadsheetSheet,
    SectionNode,
    TableBlock,
)
from backend.parsers.template_comparator import (  # noqa: E402
    _norm_header,
    _unit_of,
    compare_embedded_excel_formats,
)
from backend.schemas import (  # noqa: E402
    InspectionReport,
    OverallScoringDimension,
    ProjectDetail,
    ScoringCriterionItem,
    ScoringPlan,
    TelemetrySnapshot,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _table(table_id: str, rows: list[list[str]]) -> TableBlock:
    return TableBlock(
        table_id=table_id,
        row_count=len(rows),
        col_count=max(len(r) for r in rows),
        headers=rows[0],
        rows=rows,
        markdown="\n".join("| " + " | ".join(r) + " |" for r in rows),
    )


def _ast(role: str, sections: list[SectionNode], lots: list[str] | None = None, xls: list[EmbeddedSpreadsheet] | None = None) -> DocumentAST:
    return DocumentAST(
        doc_id=f"ut_{role}",
        filename=f"{role}.docx",
        source_path=f"/tmp/{role}.docx",
        file_type="docx",
        doc_role=role,  # type: ignore[arg-type]
        detected_lots=lots or [],
        sections=sections,
        embedded_spreadsheets=xls or [],
    )


def _sheet(name: str, rows: list[list[str]]) -> EmbeddedSpreadsheetSheet:
    h_idx, hdrs = detect_effective_headers(rows)
    return EmbeddedSpreadsheetSheet(
        sheet_name=name,
        row_count=len(rows),
        col_count=max(len(r) for r in rows),
        header_row_idx=h_idx,
        headers=hdrs,
        rows=rows,
    )


RUBRIC_ROWS = [
    ["", "二级指标", "分值", "评分标准"],
    ["商务评价（41分）", "公司资质", "5", "具有ISO9001得5分"],
    ["商务评价（41分）", "项目报价", "30", "低价优先法"],
    ["商务评价（41分）", "同业案例", "6", "每个案例得2分"],
    ["项目建设方案评价（59分）", "功能需求响应情况", "9", "三档评分"],
    ["项目建设方案评价（59分）", "实施方案", "20", "综合评估"],
    ["项目建设方案评价（59分）", "实施团队", "30", "按资质评分"],
]


# ---------------------------------------------------------------------------
# 1. Number parsing (full-width, caps, ranges, awarded strings)
# ---------------------------------------------------------------------------


def test_score_and_award_parsing_fullwidth_caps_ranges_and_fractions() -> None:
    assert _parse_score_number("１５分") == 15.0
    assert _parse_score_number("（10分）") == 10.0
    assert _parse_score_number("(12.5)") == 12.5
    assert _parse_score_number("满分10分") == 10.0
    assert _parse_score_number("最高 8 分") == 8.0
    assert _parse_score_number("本项最多5分") == 5.0
    # Tier bands are never a max score; 0-x only when the table has no tier bands
    assert _parse_score_number("6.1-9") is None
    assert _parse_score_number("0-10") is None
    assert _parse_score_number("0～10分", allow_zero_range=True) == 10.0
    assert _parse_score_number("8~10", allow_zero_range=True) is None
    assert _parse_score_number("30%") is None  # percentages are weights, not points
    assert _parse_score_number("300") is None

    assert _parse_float("３０％") == pytest.approx(0.30)
    assert _parse_float(True) is None

    assert _parse_awarded_score("８０％", 15.0) == pytest.approx(12.0)
    assert _parse_awarded_score("12/15", 15.0) == 12.0
    assert _parse_awarded_score("12.5分 / 15分", 15.0) == 12.5
    assert _parse_awarded_score("满分15分，得12分", 15.0) == 12.0
    assert _parse_awarded_score("最终得分：9.5", 10.0) == 9.5
    assert _parse_awarded_score(7, 10.0) == 7.0
    assert _parse_awarded_score(True, 10.0) is None


# ---------------------------------------------------------------------------
# 2. Rubric table extraction robustness
# ---------------------------------------------------------------------------


def test_rubric_grid_drops_category_subtotal_rows_and_repeated_headers() -> None:
    rows = [
        ["序号", "评分项", "分值", "评分标准"],
        ["一", "一、商务部分", "41", ""],
        ["1", "公司资质", "5", "具有ISO9001得5分"],
        ["2", "项目报价", "30", "低价优先"],
        ["3", "同业案例", "6", "每个案例2分"],
        ["序号", "评分项", "分值", "评分标准"],  # repeated header row on page break
        ["二", "二、技术部分", "59", ""],
        ["4", "功能需求", "29", "三档评分"],
        ["5", "实施方案", "30", "综合评估"],
        ["合计", "", "100", ""],
    ]
    h_idx, hdrs = detect_effective_headers(rows)
    out = _extract_rows_from_table_grid(hdrs, rows, h_idx, "ut")
    titles = [r["title"] for r in out]
    assert titles == ["公司资质", "项目报价", "同业案例", "功能需求", "实施方案"]
    assert sum(r["max_score"] for r in out) == 100.0

    # Category column with an explicit subtotal row (no own rule text) followed by children
    rows2 = [
        ["评分大类", "评分项", "分值", "评分标准"],
        ["技术部分（30分）", "", "30", ""],
        ["技术部分（30分）", "架构设计", "10", "合理得10分"],
        ["技术部分（30分）", "安全方案", "20", "完整得20分"],
        ["商务部分", "业绩", "70", "每个10分"],
    ]
    out2 = _extract_rows_from_table_grid(rows2[0], rows2, 0, "ut")
    assert [r["title"] for r in out2] == ["架构设计", "安全方案", "业绩"]

    # A genuine criterion whose score equals the sum of the next rows but HAS rule text is kept
    rows3 = [
        ["评分项", "分值", "评分标准"],
        ["技术方案", "10", "方案完整得10分"],
        ["培训", "5", "有培训计划得5分"],
        ["售后", "5", "7x24得5分"],
    ]
    out3 = _extract_rows_from_table_grid(rows3[0], rows3, 0, "ut")
    assert [r["title"] for r in out3] == ["技术方案", "培训", "售后"]


def test_rubric_grid_prefers_max_points_column_percent_scores_and_tier_bands() -> None:
    # Blank evaluator "得分" column placed BEFORE the "分值" column must not hide the rubric
    rows = [
        ["评分项", "评分标准", "得分", "分值"],
        ["架构设计", "合理得满分", "", "20"],
        ["实施方案", "完整得满分", "", "１５分"],
    ]
    out = _extract_rows_from_table_grid(rows[0], rows, 0, "ut")
    assert [(r["title"], r["max_score"]) for r in out] == [("架构设计", 20.0), ("实施方案", 15.0)]

    # A "分值" column that actually holds percentages is treated as weights
    rows_pct = [
        ["评分维度", "分值", "说明"],
        ["技术评分", "60%", "技术评分表"],
        ["报价评分", "30％", "低价优先"],
        ["商务评分", "10%", "资信"],
    ]
    out_pct = _extract_rows_from_table_grid(rows_pct[0], rows_pct, 0, "ut")
    assert [round(r["weight"], 2) for r in out_pct] == [0.6, 0.3, 0.1]
    assert [r["max_score"] for r in out_pct] == [60.0, 30.0, 10.0]

    # Score-band (tier) rows: '0-4' band must not become a 4-point criterion
    rows_tier = [
        ["评分项", "档位", "分值"],
        ["技术方案", "优", "8-10"],
        ["技术方案", "良", "5-7.9"],
        ["技术方案", "差", "0-4.9"],
    ]
    assert _extract_rows_from_table_grid(rows_tier[0], rows_tier, 0, "ut") == []

    # Without tier bands, a '0-x' range means max x
    rows_range = [
        ["评分项", "分值", "评分标准"],
        ["技术方案", "0-10", "酌情打分"],
        ["售后服务", "0～5分", "酌情打分"],
    ]
    out_range = _extract_rows_from_table_grid(rows_range[0], rows_range, 0, "ut")
    assert [r["max_score"] for r in out_range] == [10.0, 5.0]


def test_row_dimension_classification_honours_author_category() -> None:
    assert _infer_row_dim_type("类似项目业绩案例", "技术部分") == "technical"
    assert _infer_row_dim_type("企业资质证书", "价格及商务部分") == "commercial"
    assert _infer_row_dim_type("项目报价", "商务评价") == "price"
    assert _infer_row_dim_type("POC现场演示", "技术部分") == "poc"
    assert _infer_row_dim_type("功能需求响应情况", "项目建设方案评价") == "technical"
    assert _infer_row_dim_type("同业案例", "商务评价") == "commercial"
    assert _infer_row_dim_type("项目经理", "") in ("technical", "other")


# ---------------------------------------------------------------------------
# 3. Tender-level extraction: multi-lot dedupe and duplicate tables
# ---------------------------------------------------------------------------


def _multi_lot_tender(with_duplicate_excel: bool = False) -> DocumentAST:
    sections = [
        SectionNode(
            section_id=f"sec_000{i}",
            order_index=i,
            level=3,
            title=f"{lot}标段：子项目{lot}",
            breadcrumb=f"第二章 评标方法 > 二、评定方法 > {lot}标段：子项目{lot}",
            page_start=10,
            page_end=10,
            tables=[_table(f"tbl_{lot}", RUBRIC_ROWS)],
        )
        for i, lot in enumerate(["A", "B", "C"], start=1)
    ]
    xls: list[EmbeddedSpreadsheet] = []
    if with_duplicate_excel:
        xls.append(
            EmbeddedSpreadsheet(
                attachment_id="xls_dup",
                filename="评分表.xlsx",
                section_id="sec_0003",
                breadcrumb=sections[2].breadcrumb,
                sheets=[_sheet("评分标准", RUBRIC_ROWS)],
            )
        )
        sections[2].embedded_spreadsheets.append("xls_dup")
    return _ast("tender", sections, lots=["A标段：子项目A", "B标段：子项目B", "C标段：子项目C"], xls=xls)


def test_multi_lot_rubric_not_summed_without_target_lot_and_duplicates_kept_once() -> None:
    tender = _multi_lot_tender()
    _, has_explicit, rows_all = extract_tender_scoring_candidates(tender, None)
    assert has_explicit
    assert len(rows_all) == 6  # previously 18 rows -> 300 points
    assert {r["lot_code"] for r in rows_all} == {"A"}
    plan = _build_plan_from_det_rows(rows_all, "tender_extracted", "ut")
    assert plan.total_max_score == 100.0

    _, _, rows_b = extract_tender_scoring_candidates(tender, "B")
    assert len(rows_b) == 6 and all("B标段" in r["tender_source"] for r in rows_b)

    # Same rubric pasted as a Word table AND as an embedded Excel in the target lot's section
    tender_dup = _multi_lot_tender(with_duplicate_excel=True)
    _, _, rows_c = extract_tender_scoring_candidates(tender_dup, "C")
    assert len(rows_c) == 6
    plan_c = _build_plan_from_det_rows(rows_c, "tender_extracted", "ut")
    assert plan_c.total_max_score == 100.0
    assert {d.dim_type: d.weighted_max_score for d in plan_c.overall_dimensions} == {
        "technical": 59.0,
        "commercial": 11.0,
        "price": 30.0,
    }


@pytest.mark.asyncio
async def test_llm_scoring_plan_with_wrong_total_falls_back_to_deterministic_rubric() -> None:
    tender = _multi_lot_tender()
    bad_llm_plan = {
        "source": "tender_extracted",
        "scoring_mode": "direct_points",
        "overall_dimensions": [
            {"dim_id": "DIM-TECH", "name": "技术", "dim_type": "technical", "raw_max_score": 236, "weight": 1},
            {"dim_id": "DIM-COMM", "name": "商务", "dim_type": "commercial", "raw_max_score": 164, "weight": 1},
        ],
        "technical_criteria": [{"title": "功能需求", "max_score": 236, "dimension_id": "DIM-TECH"}],
        "overall_criteria": [{"title": "商务", "max_score": 164, "dimension_id": "DIM-COMM"}],
    }
    with (
        patch.object(se.LLM_GATEWAY, "has_configured_key", return_value=True),
        patch.object(se.LLM_GATEWAY, "chat_json", new=AsyncMock(return_value=(bad_llm_plan, "mock", 10))),
    ):
        plan = await build_scoring_plan("ut_proj", tender, None, target_lot=None)
    assert plan.total_max_score == 100.0
    assert "未锁定标段" in plan.source_note and "A标段" in plan.source_note

    good_llm_plan = {
        "source": "tender_extracted",
        "scoring_mode": "direct_points",
        "overall_dimensions": [
            {"dim_id": "DIM-TECH", "name": "技术", "dim_type": "technical", "raw_max_score": 59, "weight": 1},
            {"dim_id": "DIM-COMM", "name": "商务", "dim_type": "commercial", "raw_max_score": 41, "weight": 1},
        ],
        "technical_criteria": [{"title": "功能需求", "max_score": 59, "dimension_id": "DIM-TECH"}],
        "overall_criteria": [{"title": "商务", "max_score": 41, "dimension_id": "DIM-COMM"}],
    }
    with (
        patch.object(se.LLM_GATEWAY, "has_configured_key", return_value=True),
        patch.object(se.LLM_GATEWAY, "chat_json", new=AsyncMock(return_value=(good_llm_plan, "mock", 10))),
    ):
        plan_ok = await build_scoring_plan("ut_proj", tender, None, target_lot="A")
    assert plan_ok.total_max_score == 100.0
    assert [c.title for c in plan_ok.criteria] == ["功能需求", "商务"]  # LLM plan accepted when consistent


def test_llm_technical_criterion_attached_to_commercial_dimension_stays_consistent() -> None:
    raw = {
        "scoring_mode": "direct_points",
        "overall_dimensions": [
            {"dim_id": "DIM-TECH", "name": "技术", "dim_type": "technical", "raw_max_score": 60},
            {"dim_id": "DIM-COMM", "name": "商务", "dim_type": "commercial", "raw_max_score": 40},
        ],
        "technical_criteria": [
            {"title": "架构", "max_score": 60, "dimension_id": "DIM-TECH"},
            {"title": "业绩", "max_score": 40, "dimension_id": "DIM-COMM"},
        ],
    }
    plan = _normalize_llm_scoring_plan(raw)
    assert plan is not None
    yeji = next(c for c in plan.criteria if c.title == "业绩")
    assert yeji.dim_type == "commercial" and yeji.table_type == "overall"
    assert plan.technical_max_score == 60.0


# ---------------------------------------------------------------------------
# 4. Aggregation math
# ---------------------------------------------------------------------------


def _plan_for_agg(criteria: list[ScoringCriterionItem]) -> ScoringPlan:
    return ScoringPlan(
        source="tender_extracted",
        source_label="招标文件提取",
        scoring_mode="direct_points",
        total_max_score=100.0,
        technical_max_score=20.0,
        overall_dimensions=[
            OverallScoringDimension(dim_id="D-T", name="技术评分", dim_type="technical", raw_max_score=20, weight=1, weighted_max_score=20, linked_table="technical"),
            OverallScoringDimension(dim_id="D-C", name="商务资信", dim_type="commercial", raw_max_score=50, weight=1, weighted_max_score=50),
            OverallScoringDimension(dim_id="D-P", name="报价评分", dim_type="price", raw_max_score=30, weight=1, weighted_max_score=30, evaluable_from_bid=False),
        ],
        criteria=criteria,
    )


def test_aggregate_clamps_each_criterion_and_flags_fully_skipped_dimension() -> None:
    plan = _plan_for_agg(
        [
            # Over-max award (stale plan / bad LLM) must not compensate the sibling's loss
            ScoringCriterionItem(criterion_id="T1", table_type="technical", dimension_id="D-T", dim_type="technical", title="架构", max_score=10, score_status="scored", awarded_score=12.0),
            ScoringCriterionItem(criterion_id="T2", table_type="technical", dimension_id="D-T", dim_type="technical", title="安全", max_score=10, score_status="scored", awarded_score=2.0),
            ScoringCriterionItem(criterion_id="C1", table_type="overall", dimension_id="D-C", dim_type="commercial", title="业绩", max_score=50, score_status="scored", awarded_score=-5.0),
            ScoringCriterionItem(criterion_id="P1", table_type="overall", dimension_id="D-P", dim_type="price", title="报价", max_score=30, enabled=False),
        ]
    )
    ss = aggregate_scoring_summary(plan)
    tech = next(d for d in ss.dimension_summaries if d.dim_id == "D-T")
    assert tech.raw_scored == 12.0  # 10 (clamped) + 2, not 14
    comm = next(d for d in ss.dimension_summaries if d.dim_id == "D-C")
    assert comm.raw_scored == 0.0
    price = next(d for d in ss.dimension_summaries if d.dim_id == "D-P")
    assert price.status == "not_evaluable" and price.note == "已跳过"
    assert "报价评分" in ss.estimated_dimensions
    assert ss.final_score == 12.0
    assert any("架构" in d and "10/10" not in d for d in ss.top_deductions) is False
    assert any("安全" in d and "扣 8" in d for d in ss.top_deductions)
    assert any("业绩" in d and "0/50" in d for d in ss.top_deductions)


# ---------------------------------------------------------------------------
# 5. Worker scoring: evidence id normalization & price/POC status
# ---------------------------------------------------------------------------


def test_normalize_section_ids_from_messy_llm_output() -> None:
    assert _normalize_section_ids(None) == []
    assert _normalize_section_ids("sec_0003, sec_0004") == ["sec_0003, sec_0004", "sec_0003", "sec_0004"]
    assert _normalize_section_ids(["[sec_0001] 第三章 | P10", {"section_id": "sec_0002"}, "sec_0001", 5]) == [
        "[sec_0001] 第三章 | P10",
        "sec_0001",
        "sec_0002",
    ]


@pytest.mark.asyncio
async def test_score_single_criterion_maps_messy_evidence_ids_and_marks_price_estimated() -> None:
    tender = _ast(
        "tender",
        [SectionNode(section_id="sec_0001", title="投标报价要求", breadcrumb="第三章 采购需求 > 投标报价要求", paragraphs=["报价不得超过最高限价。"])],
    )
    resp_secs = [
        SectionNode(section_id="sec_0001", title="封面", breadcrumb="封面", paragraphs=["响应文件"]),
        SectionNode(section_id="sec_0002", title="报价一览表", breadcrumb="第三章 报价 > 报价一览表", page_start=5, page_end=5, paragraphs=["投标总价 80 万元。"]),
    ]
    response = _ast("response", resp_secs)
    crit = ScoringCriterionItem(
        criterion_id="SC-O01", table_type="overall", dimension_id="DIM-PRICE", dim_type="price",
        category="报价", title="项目报价", max_score=30, scoring_rules="低价优先", evaluable_from_bid=False,
    )
    llm_payload = {
        "score_status": "scored",
        "awarded_score": "24/30",
        "matched_section_ids": ["[sec_0002] 第三章 报价 > 报价一览表 | P5"],
        "rationale": "报价完整。",
    }
    with (
        patch.object(se, "update_scoring_criterion", return_value=None),
        patch.object(se.LLM_GATEWAY, "chat_json", new=AsyncMock(return_value=(llm_payload, "mock", 10))),
        patch.object(se.LLM_GATEWAY, "has_configured_key", return_value=False),
    ):
        out = await score_single_criterion(
            "ut_proj", crit, tender, response, SectionRetriever(tender), SectionRetriever(response), "", {}, None
        )
    assert out.awarded_score == 24.0
    assert out.score_status == "estimated"  # price can't be strictly scored from the bid alone
    assert [m.section_id for m in out.matched_sections] == ["sec_0002"]
    assert out.matched_sections[0].page_label == "P5"


# ---------------------------------------------------------------------------
# 6. Template comparison normalization & false positives
# ---------------------------------------------------------------------------


def _tpl_tender(rows: list[list[str]], sheet_name: str = "分项报价表") -> DocumentAST:
    xls = EmbeddedSpreadsheet(
        attachment_id="xls_t1",
        filename="报价表模板.xlsx",
        section_id="sec_0001",
        breadcrumb="第四章 响应文件格式 > 报价表",
        context_text="请按附件报价表模板填写",
        sheets=[_sheet(sheet_name, rows)],
    )
    sec = SectionNode(section_id="sec_0001", title="报价表", breadcrumb="第四章 响应文件格式 > 报价表", embedded_spreadsheets=["xls_t1"])
    return _ast("tender", [sec], xls=[xls])


def _tpl_response(rows: list[list[str]]) -> DocumentAST:
    sec = SectionNode(
        section_id="sec_0005", title="分项报价表", breadcrumb="五、分项报价表", page_start=8, page_end=8,
        tables=[_table("tbl_0001", rows)],
    )
    return _ast("response", [sec])


def test_header_normalization_fullwidth_and_required_markers() -> None:
    assert _norm_header("*单价（元）：") == _norm_header("单价(元)")
    assert _norm_header("★数量") == _norm_header("数量")
    assert _norm_header("ＩＤ号") == _norm_header("ID号")
    assert _norm_header("单价【元】") == _norm_header("单价(元)")

    tender = _tpl_tender([["序号", "*分项名称", "数量", "单价（元）"], ["1", "平台建设费", "", ""]])
    resp = _tpl_response([["序号", "分项名称", "数量", "单价(元)"], ["1", "平台建设费", "1", "500000"]])
    comps, findings = compare_embedded_excel_formats(tender, resp)
    assert len(comps) == 1 and comps[0].status == "consistent", comps[0].diffs
    assert findings == []


def test_unit_change_in_price_template_is_fatal_and_renames_stay_warnings() -> None:
    assert _unit_of("单价(元)") == "元"
    assert _unit_of("单价(单位：万元)") == "万元"
    assert _unit_of("单价(人民币元)") == "元"
    assert _unit_of("单价(元/台)") == "元/台"
    assert _unit_of("单价(人民币)") == ""
    assert _unit_of("单价(含平台费)") == ""
    assert _unit_of("总价(分项汇总)") == ""
    assert _unit_of("报价(不含配套)") == ""

    tender = _tpl_tender([["序号", "分项名称", "单价(元)", "合价(元)"], ["1", "平台建设费", "", ""]])
    resp = _tpl_response([["序号", "分项名称", "单价(万元)", "合价(元)"], ["1", "平台建设费", "50", "500000"]])
    comps, findings = compare_embedded_excel_formats(tender, resp)
    diffs = comps[0].diffs
    unit_diff = next(d for d in diffs if "计量单位" in d.message)
    assert unit_diff.severity == "fatal" and "万元" in unit_diff.message
    assert findings and findings[0].severity == "fatal"

    # Non-unit parenthetical notes (e.g. 人民币 / 含平台费 / 分项汇总 / 不含配套) must stay warning, never fatal
    resp_note = _tpl_response([["序号", "分项名称", "单价(人民币)", "合价(含平台费)"], ["1", "平台建设费", "500000", "500000"]])
    comps_note, findings_note = compare_embedded_excel_formats(tender, resp_note)
    assert not any("计量单位" in d.message for d in comps_note[0].diffs)
    assert all(d.severity == "warning" for d in comps_note[0].diffs)
    assert findings_note and findings_note[0].severity == "warning"


def test_note_and_banner_rows_are_not_unfilled_cells_but_blank_items_are() -> None:
    assert is_note_or_banner_row(["注：报价含税", "", "", ""])
    assert is_note_or_banner_row(["一、硬件部分", "一、硬件部分", "一、硬件部分", "一、硬件部分"])
    assert is_note_or_banner_row(["（二）软件服务", "", "", ""])
    assert not is_note_or_banner_row(["服务器", "", "", ""])
    assert not is_note_or_banner_row(["1", "", "", ""])

    tender = _tpl_tender([["序号", "分项名称", "数量", "单价(元)"], ["1", "服务器", "", ""], ["2", "软件", "", ""]])
    resp_ok = _tpl_response(
        [
            ["序号", "分项名称", "数量", "单价(元)"],
            ["一、硬件部分", "一、硬件部分", "一、硬件部分", "一、硬件部分"],
            ["1", "服务器", "2", "30000"],
            ["二、软件部分", "", "", ""],
            ["2", "软件", "1", "50000"],
            ["注：以上报价均含税", "", "", ""],
        ]
    )
    comps_ok, _ = compare_embedded_excel_formats(tender, resp_ok)
    assert not any(d.diff_type == "unfilled_cells" for d in comps_ok[0].diffs), comps_ok[0].diffs
    assert not any(d.diff_type == "missing_template_rows" for d in comps_ok[0].diffs)

    resp_blank = _tpl_response(
        [["序号", "分项名称", "数量", "单价(元)"], ["1", "服务器", "2", ""], ["2", "软件", "", ""]]
    )
    comps_bad, _ = compare_embedded_excel_formats(tender, resp_blank)
    unfilled = next(d for d in comps_bad[0].diffs if d.diff_type == "unfilled_cells")
    assert "3 处" in unfilled.message


# ---------------------------------------------------------------------------
# 7. Excel parser edge cases
# ---------------------------------------------------------------------------


def _xlsx_bytes(spec: dict[str, list[list[Any]]], hidden: set[str] | None = None) -> bytes:
    wb = Workbook()
    first = True
    for name, rows in spec.items():
        ws = wb.active if first else wb.create_sheet(title=name)
        assert ws is not None
        ws.title = name
        first = False
        for r in rows:
            ws.append(r)
        if hidden and name in hidden:
            ws.sheet_state = "hidden"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_hidden_lookup_sheets_skipped_tab_csv_and_note_rows_not_empty_alerts() -> None:
    raw = _xlsx_bytes(
        {
            "报价表": [["序号", "名称", "单价"], [1, "服务器", 100], ["注：单价含税", None, None]],
            "下拉选项": [["是"], ["否"]],
        },
        hidden={"下拉选项"},
    )
    parsed = parse_excel_bytes(raw, "报价表.xlsx")
    assert [s.sheet_name for s in parsed.sheets] == ["报价表"]
    assert parsed.sheets[0].empty_cells == []

    tsv = "序号\t指标名称\t分值\n1\t系统架构\t20\n2\t实施方案\t30\n".encode("utf-8")
    parsed_csv = parse_excel_bytes(tsv, "scores.csv")
    assert not parsed_csv.parse_error
    assert parsed_csv.sheets[0].headers == ["序号", "指标名称", "分值"]
    assert parsed_csv.sheets[0].rows[2] == ["2", "实施方案", "30"]


# ---------------------------------------------------------------------------
# 8. Export consistency with the engine
# ---------------------------------------------------------------------------


def test_exports_recompute_summary_from_live_plan_and_localize_statuses(tmp_path: Path) -> None:
    plan = _plan_for_agg(
        [
            ScoringCriterionItem(criterion_id="T1", table_type="technical", dimension_id="D-T", dim_type="technical", title="架构", max_score=20, score_status="scored", awarded_score=18.0, score_tier=""),
            ScoringCriterionItem(criterion_id="C1", table_type="overall", dimension_id="D-C", dim_type="commercial", title="业绩", max_score=50, score_status="scored", awarded_score=40.0, score_tier="良好"),
            ScoringCriterionItem(criterion_id="P1", table_type="overall", dimension_id="D-P", dim_type="price", title="报价", max_score=30, score_status="not_evaluable"),
        ]
    )
    stale = aggregate_scoring_summary(_plan_for_agg([]))
    report = InspectionReport(generated_at="2026-12-24T00:00:00", scoring_summary=stale)
    proj = ProjectDetail(
        id="ut_export",
        name="导出一致性",
        created_at="2026-12-24T00:00:00",
        updated_at="2026-12-24T00:00:00",
        stage="completed",
        scoring_plan=plan,
        telemetry=TelemetrySnapshot(project_id="ut_export", stage="completed"),
        report=report,
    )

    live = current_scoring_summary(proj)
    assert live is not None and live.final_score == 58.0
    assert criterion_status_label(plan.criteria[0]) == "已评"
    assert criterion_status_label(plan.criteria[1]) == "良好"
    assert criterion_status_label(plan.criteria[2]) == "待现场/开标"
    assert criterion_awarded_display(plan.criteria[2]) == "待现场/开标"

    from backend.exporters import xlsx_exporter

    with patch.object(xlsx_exporter, "REPORTS_DIR", tmp_path), patch.object(xlsx_exporter, "ensure_data_dirs", lambda: None):
        out = xlsx_exporter.build_xlsx_checklist(proj)
    wb = load_workbook(out)
    ws = wb["模拟评分表"]
    values = [[c for c in row] for row in ws.iter_rows(values_only=True)]
    assert values[0][1].startswith("58 / 100")
    flat = [str(v) for row in values for v in row if v is not None]
    assert "not_evaluable" not in flat and "scored" not in flat
    assert "待现场/开标" in flat
    wb.close()


# ---------------------------------------------------------------------------
# 9. Negation-aware search terms, multi-entity proof coverage & round-robin vision
# ---------------------------------------------------------------------------


def test_tender_search_terms_negation_guard_and_response_proof_coverage() -> None:
    nonfunc_crit = ScoringCriterionItem(
        criterion_id="SC-T02",
        table_type="technical",
        dimension_id="DIM-TECH",
        dim_type="technical",
        category="项目建设方案评价",
        title="非功能需求响应情况",
        max_score=8.0,
        scoring_rules="对照《非功能需求满足情况表》评分。",
        search_keywords=["非功能需求响应情况"],
    )
    _, t_kws = _build_tender_search_terms(nonfunc_crit)
    assert "非功能需求" in t_kws
    assert "功能需求" not in t_kws and "系统建设" not in t_kws

    # Multi-cert response where 6 ISO certificates would otherwise push CMMI out of top_k=6
    cert_sections = [
        SectionNode(section_id="sec_0001", title="7.2.1 CMMI5认定证书", breadcrumb="7 资质 > 7.2.1 CMMI5认定证书", paragraphs=["CMMI5评估证书"], media_ids=["m_cmmi_1", "m_cmmi_2"]),
        SectionNode(section_id="sec_0002", title="7.2.2 质量管理体系认证证书IS09001", breadcrumb="7 资质 > 7.2.2 质量管理体系认证证书IS09001", paragraphs=["质量管理体系认证证书"], media_ids=["m_9001_1", "m_9001_2", "m_9001_3"]),
        SectionNode(section_id="sec_0003", title="7.2.3 信息技术服务管理体系认证证书ISO20000", breadcrumb="7 资质 > 7.2.3 信息技术服务管理体系认证证书ISO20000", paragraphs=["ISO20000认证证书"], media_ids=["m_20000_1"]),
        SectionNode(section_id="sec_0004", title="7.2.4 信息安全管理体系认证证书ISO27001", breadcrumb="7 资质 > 7.2.4 信息安全管理体系认证证书ISO27001", paragraphs=["ISO27001认证证书"], media_ids=["m_27001_1"]),
        SectionNode(section_id="sec_0005", title="7.2.5 业务连续性认证证书ISO22301", breadcrumb="7 资质 > 7.2.5 业务连续性认证证书ISO22301", paragraphs=["ISO22301认证证书"]),
        SectionNode(section_id="sec_0006", title="7.2.6 隐私管理认证证书ISO27701", breadcrumb="7 资质 > 7.2.6 隐私管理认证证书ISO27701", paragraphs=["ISO27701认证证书"]),
        SectionNode(section_id="sec_0007", title="7.2.7 环境管理认证证书ISO14001", breadcrumb="7 资质 > 7.2.7 环境管理认证证书ISO14001", paragraphs=["ISO14001认证证书"]),
        SectionNode(section_id="sec_0008", title="7.2.8 职业健康认证证书ISO45001", breadcrumb="7 资质 > 7.2.8 职业健康认证证书ISO45001", paragraphs=["ISO45001认证证书"]),
    ]
    resp_ast = _ast("response", cert_sections)
    crit = ScoringCriterionItem(
        criterion_id="SC-O01",
        table_type="overall",
        dimension_id="DIM-COMM",
        dim_type="commercial",
        category="商务评价",
        title="公司资质",
        max_score=5.0,
        scoring_rules="一、ISO9000系列、ISO20000系列、ISO27000系列认证每项0.5分；二、CMMI证书5级得3.5分。",
        search_keywords=["公司资质"],
        requires_vision=True,
    )
    hits = _retrieve_response_evidence(crit, resp_ast, SectionRetriever(resp_ast), base_top_k=4, max_hits=6)
    hit_ids = {h.section_id for h in hits}
    assert {"sec_0001", "sec_0002", "sec_0003", "sec_0004"} <= hit_ids

    # Proof entity listed only inside a table under a generic heading (not in breadcrumb or paragraphs)
    table_cert_sections = [
        SectionNode(
            section_id="sec_t01",
            title="资质一览表",
            breadcrumb="七、资质一览表",
            paragraphs=["详见下表："],
            tables=[_table("tbl_cert", [["序号", "证书名称", "级别"], ["1", "CMMI认证", "CMMI5"]])],
        ),
        *[
            SectionNode(
                section_id=f"sec_iso_{i}",
                title=f"ISO{20000 + i}认证证书",
                breadcrumb=f"七、资质 > ISO{20000 + i}认证证书",
                paragraphs=[f"ISO{20000 + i}认证证书"],
            )
            for i in range(6)
        ],
    ]
    tbl_ast = _ast("response", table_cert_sections)
    tbl_hits = _retrieve_response_evidence(crit, tbl_ast, SectionRetriever(tbl_ast), base_top_k=3, max_hits=5)
    assert "sec_t01" in {h.section_id for h in tbl_hits}

    # Round-robin media collection gives 1st image from each matched section before 2nd pages
    rr_media = _collect_media_round_robin([cert_sections[1], cert_sections[0], cert_sections[2]], limit=4)
    assert rr_media[:3] == ["m_9001_1", "m_cmmi_1", "m_20000_1"]
    assert rr_media[3] == "m_9001_2"


# ---------------------------------------------------------------------------
# 10. Uncached ROUND formulas, BIFF8 percent & hidden sheets, template prompts, exporter parity
# ---------------------------------------------------------------------------


def test_uncached_round_formula_and_biff8_percent_and_hidden_sheet() -> None:
    import struct
    from tests.test_excel_and_scoring import _build_minimal_ole2_cfb

    # 1. Uncached =ROUND(...) formulas in .xlsx evaluate cleanly instead of leaving blank cells
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "分项报价表"
    ws.append(["序号", "分项名称", "数量", "单价", "合价"])
    ws.append([1, "平台建设", 3, 100.335, "=ROUND(C2*D2, 2)"])
    ws.append([2, "合计", "", "", "=ROUND(SUM(E2:E2), 1)"])  # numbered summary row -> no false EmptyCellAlert
    buf = io.BytesIO()
    wb.save(buf)
    wb.close()
    parsed = parse_excel_bytes(buf.getvalue(), "round_quote.xlsx")
    assert parsed.sheets[0].rows[1][4] == "301.01"
    assert parsed.sheets[0].rows[2][4] == "301"
    assert parsed.sheets[0].empty_cells == []

    # Huge float with high precision in =ROUND(...) must not crash with decimal.InvalidOperation
    wb_huge = Workbook()
    ws_h = wb_huge.active
    assert ws_h is not None
    ws_h.append(["名称", "值", "结果"])
    ws_h.append(["极端值", 1e25, "=ROUND(B2, 12)"])
    buf_h = io.BytesIO()
    wb_huge.save(buf_h)
    wb_huge.close()
    parsed_huge = parse_excel_bytes(buf_h.getvalue(), "huge_round.xlsx")
    assert not parsed_huge.parse_error
    assert len(parsed_huge.sheets) == 1
    assert parsed_huge.sheets[0].rows[1][2] == ""

    # 2. BIFF8 .xls with XF built-in percent format (fmt_id=9 -> "0%") AND a hidden sheet (hsState=1)
    def _rec(rec_id: int, payload: bytes) -> bytes:
        return struct.pack("<HH", rec_id, len(payload)) + payload

    def _u16(s: str, cbytes: int = 2) -> bytes:
        raw = s.encode("utf-16le")
        return (struct.pack("<B", len(s)) if cbytes == 1 else struct.pack("<H", len(s))) + b"\x01" + raw

    strings = ["维度", "权重", "技术评分"]
    sst_body = struct.pack("<II", len(strings), len(strings)) + b"".join(_u16(s, 2) for s in strings)
    bof_g = _rec(0x0809, struct.pack("<HHHH", 0x0600, 0x0005, 0, 0) + b"\x00" * 8)
    xf0 = _rec(0x00E0, struct.pack("<HH", 0, 0) + b"\x00" * 16)  # XF 0 -> General
    xf1 = _rec(0x00E0, struct.pack("<HH", 0, 9) + b"\x00" * 16)  # XF 1 -> 0%
    sst_r = _rec(0x00FC, sst_body)
    eof_r = _rec(0x000A, b"")

    vis_name = _u16("权重表", 1)
    hid_name = _u16("隐藏下拉", 1)
    bs_vis_len = 4 + 6 + len(vis_name)
    bs_hid_len = 4 + 6 + len(hid_name)
    ws_vis_off = len(bof_g) + xf0.__len__() + xf1.__len__() + bs_vis_len + bs_hid_len + len(sst_r) + len(eof_r)

    ws_vis = b"".join(
        [
            _rec(0x0809, struct.pack("<HHHH", 0x0600, 0x0010, 0, 0) + b"\x00" * 8),
            _rec(0x00FD, struct.pack("<HHHI", 0, 0, 0, 0)),
            _rec(0x00FD, struct.pack("<HHHI", 0, 1, 0, 1)),
            _rec(0x00FD, struct.pack("<HHHI", 1, 0, 0, 2)),
            _rec(0x0203, struct.pack("<HHHd", 1, 1, 1, 0.55)),  # xf_idx=1 -> 55%
            eof_r,
        ]
    )
    ws_hid_off = ws_vis_off + len(ws_vis)
    ws_hid = b"".join(
        [
            _rec(0x0809, struct.pack("<HHHH", 0x0600, 0x0010, 0, 0) + b"\x00" * 8),
            _rec(0x00FD, struct.pack("<HHHI", 0, 0, 0, 0)),
            eof_r,
        ]
    )
    bs_vis = _rec(0x0085, struct.pack("<IBB", ws_vis_off, 0, 0) + vis_name)
    bs_hid = _rec(0x0085, struct.pack("<IBB", ws_hid_off, 1, 0) + hid_name)  # hsState=1 (hidden)

    biff_bytes = _build_minimal_ole2_cfb(
        {"Workbook": bof_g + xf0 + xf1 + bs_vis + bs_hid + sst_r + eof_r + ws_vis + ws_hid}
    )
    parsed_biff = parse_excel_bytes(biff_bytes, "weights.xls")
    assert not parsed_biff.parse_error
    assert [s.sheet_name for s in parsed_biff.sheets] == ["权重表"]  # hidden sheet skipped
    assert parsed_biff.sheets[0].rows[1] == ["技术评分", "55%"]


def test_template_skips_fill_prompt_rows_and_numbered_summary_rows() -> None:
    tender = _tpl_tender(
        [
            ["序号", "分项名称", "数量", "单价(元)"],
            ["1", "请填写产品名称", "", ""],
            ["2", "待填写", "", ""],
            ["3", "合计", "", ""],
        ]
    )
    resp = _tpl_response(
        [
            ["序号", "分项名称", "数量", "单价(元)"],
            ["1", "智能分析引擎", "1", "200000"],
            ["2", "合计", "", "200000"],
        ]
    )
    comps, findings = compare_embedded_excel_formats(tender, resp)
    assert len(comps) == 1 and comps[0].status == "consistent", comps[0].diffs
    assert findings == []


def test_exporters_fractional_weight_docx_evaluated_subtotal_and_html_findings_sync(tmp_path: Path) -> None:
    import json
    import re
    import zipfile
    from backend.exporters import docx_exporter, html_exporter, xlsx_exporter
    from backend.parsers.models import DeterministicFinding

    assert format_dimension_weight("weighted", 0.125) == "12.5%"
    assert format_dimension_weight("weighted", 0.5) == "50%"
    assert format_dimension_weight("direct_points", 1.0) == "直计"

    plan = ScoringPlan(
        source="uploaded_excel",
        source_label="独立上传评分表",
        scoring_mode="weighted",
        total_max_score=100.0,
        technical_max_score=100.0,
        overall_dimensions=[
            OverallScoringDimension(dim_id="D-T", name="技术评分", dim_type="technical", raw_max_score=100, weight=0.625, weighted_max_score=62.5, linked_table="technical"),
            OverallScoringDimension(dim_id="D-C", name="商务资信", dim_type="commercial", raw_max_score=100, weight=0.125, weighted_max_score=12.5),
            OverallScoringDimension(dim_id="D-P", name="报价评分", dim_type="price", raw_max_score=100, weight=0.25, weighted_max_score=25.0, evaluable_from_bid=False),
        ],
        criteria=[
            ScoringCriterionItem(criterion_id="T1", table_type="technical", dimension_id="D-T", dim_type="technical", title="方案", max_score=100, score_status="scored", awarded_score=80.0),
            ScoringCriterionItem(criterion_id="C1", table_type="overall", dimension_id="D-C", dim_type="commercial", title="资质", max_score=100, score_status="scored", awarded_score=80.0),
            ScoringCriterionItem(criterion_id="P1", table_type="overall", dimension_id="D-P", dim_type="price", title="报价", max_score=100, score_status="not_evaluable"),
        ],
    )
    tpl_finding = DeterministicFinding(
        finding_id="det_tpl_001",
        rule_type="template_format_mismatch",
        severity="fatal",
        title="Excel 模板格式不一致",
        detail="缺少数量列",
        section_id="sec_0001",
        breadcrumb="报价表",
    )
    report = InspectionReport(
        generated_at="2026-12-24T00:00:00",
        deterministic_findings=[tpl_finding],
        scoring_summary=aggregate_scoring_summary(_plan_for_agg([])),  # intentionally stale
    )
    proj = ProjectDetail(
        id="ut_parity",
        name="多端导出一致性",
        created_at="2026-12-24T00:00:00",
        updated_at="2026-12-24T00:00:00",
        stage="completed",
        scoring_plan=plan,
        telemetry=TelemetrySnapshot(project_id="ut_parity", stage="completed"),
        report=report,
    )

    # 1. DOCX shows recomputed 60/100, fractional 62.5% / 12.5%, and 已实评 60/75
    with patch.object(docx_exporter, "REPORTS_DIR", tmp_path), patch.object(docx_exporter, "ensure_data_dirs", lambda: None):
        docx_path = docx_exporter.build_docx_report(proj)
    with zipfile.ZipFile(docx_path) as zf:
        xml = zf.read("word/document.xml").decode("utf-8")
    assert "60 / 100" in xml
    assert "62.5%" in xml and "12.5%" in xml
    assert "已实评：60/75" in xml

    # 2. XLSX exports live scoring summary even when proj.report is None
    proj_no_rep = proj.model_copy(update={"report": None})
    with patch.object(xlsx_exporter, "REPORTS_DIR", tmp_path), patch.object(xlsx_exporter, "ensure_data_dirs", lambda: None):
        xlsx_path = xlsx_exporter.build_xlsx_checklist(proj_no_rep)
    wb = load_workbook(xlsx_path)
    vals = [[c for c in r] for r in wb["模拟评分表"].iter_rows(values_only=True)]
    assert vals[0][1].startswith("60 / 100")
    assert any("12.5%" in str(c) for r in vals for c in r if c is not None)
    wb.close()

    # 3. HTML snapshot syncs deterministic_findings with proj.report and strips embedded Excel source_key
    fake_dist = tmp_path / "dist"
    (fake_dist / "assets").mkdir(parents=True)
    (fake_dist / "assets" / "app.css").write_text("body{}", encoding="utf-8")
    (fake_dist / "assets" / "app.js").write_text("console.log(1);", encoding="utf-8")
    (fake_dist / "index.html").write_text(
        '<link rel="stylesheet" href="/assets/app.css"><script src="/assets/app.js"></script>',
        encoding="utf-8",
    )
    resp_ast = _ast(
        "response",
        [SectionNode(section_id="sec_0001", title="报价表", breadcrumb="报价表", embedded_spreadsheets=["xls_r1"])],
        xls=[EmbeddedSpreadsheet(attachment_id="xls_r1", filename="报价.xlsx", source_key="/Users/secret/bid/报价.xlsx", section_id="sec_0001")],
    )
    with (
        patch.object(html_exporter, "_load_response_ast", return_value=resp_ast),
        patch.object(html_exporter.cfg, "REPORTS_DIR", tmp_path),
        patch.object(html_exporter.cfg, "ensure_data_dirs", lambda: None),
    ):
        html_path = html_exporter.build_html_report(proj, frontend_dist_dir=fake_dist)
    html_text = html_path.read_text(encoding="utf-8")
    m_snap = re.search(r'<script id="bidguard-report-snapshot" type="application/json">(.*?)</script>', html_text, re.DOTALL)
    assert m_snap is not None
    snap = json.loads(m_snap.group(1))
    assert snap["project"]["report"]["scoring_summary"]["final_score"] == 60.0
    assert [f["finding_id"] for f in snap["deterministic_findings"]] == ["det_tpl_001"]
    assert "/Users/secret" not in html_text
    assert "source_key" not in snap["sections"]["sec_0001"]["embedded_spreadsheets"][0]

