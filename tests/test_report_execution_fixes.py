"""Offline regression tests for BidGuard report execution & accuracy fixes (P0/P1/P2).

Covers all 8 backend-core fix areas with 100% synthetic offline fixtures:
1. ScoringSummary schema backward compatibility, Decimal ROUND_HALF_UP math, and incomplete-scoring grade qualification.
2. Reasoning-model truncation one-shot max_tokens auto-escalation & raised worker/scoring/vision token budgets.
3. Lot-aware shared multi-lot scoring rubric extraction, consultation headings, cell/prose point-rule matching,
   and lot-filtered digest fallback (including tables & embedded spreadsheets).
4. Editable-DOCX pre-seal guidance & file_type forwarding, narrowed empty_section fatal keywords (det_004 fix),
   and L1/L2 seal_signature_slot coverage.
5. Vision image cap (6 in gateway, 5 in workers) + round-robin & even first/middle/last sampling across long scan batches.
6. Checklist sibling-diverse retrieval (year-aware repeated-title cap + proof-entity backfill) & compact outline upgrade.
7. Report fatal double-counting elimination, warning/minor separation, and incomplete-scoring prompt guardrails.
8. DOCX grouped multi-blip <w:drawing> extraction (skipping mc:Fallback/a14:imgLayer/nested duplicates)
   and reasoning-model telemetry calibration.
"""

from __future__ import annotations

import io
import os
import tempfile
import types
import zipfile
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import docx
import pytest
from PIL import Image
from lxml import etree

if "BIDGUARD_DATA_DIR" not in os.environ:
    os.environ["BIDGUARD_DATA_DIR"] = tempfile.mkdtemp(prefix="bidguard_exec_fixes_")

from backend.agents import scoring_engine as se  # noqa: E402
from backend.agents.master_agent import _estimate_plan_metrics  # noqa: E402
from backend.agents.report_agent import _compute_deduped_fatal_count, assemble_final_report  # noqa: E402
from backend.agents.scoring_engine import (  # noqa: E402
    aggregate_scoring_summary,
    build_scoring_plan,
    extract_tender_scoring_candidates,
    score_single_criterion,
    select_vision_media_ids,
)
from backend.agents.worker_engine import (  # noqa: E402
    _inspect_single_item,
    _retrieve_checklist_candidates,
)
from backend.config import is_reasoning_model  # noqa: E402
from backend.db import create_project, get_settings, init_db, save_checklist, save_scoring_plan, save_settings  # noqa: E402
from backend.llm.gateway import LLM_GATEWAY, NonRetryableLLMError  # noqa: E402
from backend.llm.prompts import (  # noqa: E402
    MASTER_PLANNER_SYSTEM_PROMPT,
    REPORT_ASSEMBLER_SYSTEM_PROMPT,
    TEXT_WORKER_SYSTEM_PROMPT,
)
from backend.parsers.docx_parser import parse_docx  # noqa: E402
from backend.parsers.indexer import (  # noqa: E402
    SectionRetriever,
    build_lot_excluded_section_ids,
    build_response_outline_summary,
    extract_lot_codes_from_text,
    run_deterministic_scanners,
)
from backend.parsers.models import (  # noqa: E402
    DeterministicFinding,
    DocumentAST,
    EmbeddedSpreadsheet,
    EmbeddedSpreadsheetSheet,
    SectionNode,
    TableBlock,
)
from backend.schemas import (  # noqa: E402
    ChecklistItem,
    MatchedSectionRef,
    OverallScoringDimension,
    ScoringCriterionItem,
    ScoringPlan,
    ScoringSummary,
)

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
WP_NS = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"
MC_NS = "http://schemas.openxmlformats.org/markup-compatibility/2006"
PIC_NS = "http://schemas.openxmlformats.org/drawingml/2006/picture"
WPG_NS = "http://schemas.microsoft.com/office/word/2010/wordprocessingGroup"
WPS_NS = "http://schemas.microsoft.com/office/word/2010/wordprocessingShape"
A14_NS = "http://schemas.microsoft.com/office/drawing/2010/main"
REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"


def _make_png_bytes(w: int = 80, h: int = 60, color: tuple[int, int, int] = (30, 100, 200)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="PNG")
    return buf.getvalue()


def _table(table_id: str, rows: list[list[str]]) -> TableBlock:
    return TableBlock(
        table_id=table_id,
        row_count=len(rows),
        col_count=max(len(r) for r in rows),
        headers=rows[0],
        rows=rows,
        markdown="\n".join("| " + " | ".join(r) + " |" for r in rows),
    )


def _make_ast(
    role: str,
    sections: list[SectionNode],
    *,
    file_type: str = "docx",
    detected_lots: list[str] | None = None,
    det_findings: list[DeterministicFinding] | None = None,
    embedded_spreadsheets: list[EmbeddedSpreadsheet] | None = None,
) -> DocumentAST:
    return DocumentAST(
        doc_id=f"syn_{role}",
        filename=f"synthetic_{role}.{file_type}",
        source_path=f"/tmp/synthetic_{role}.{file_type}",
        file_type=file_type,
        doc_role=role,  # type: ignore[arg-type]
        total_pages=20,
        detected_lots=detected_lots or [],
        sections=sections,
        deterministic_findings=det_findings or [],
        embedded_spreadsheets=embedded_spreadsheets or [],
    )


# ---------------------------------------------------------------------------
# 1. ScoringSummary schema backward compatibility, ROUND_HALF_UP & incomplete grade
# ---------------------------------------------------------------------------


def test_scoring_summary_backward_compat_round_half_up_and_incomplete_grade() -> None:
    # Legacy JSON missing the 4 new optional fields still validates cleanly
    legacy_payload = {
        "source": "tender_extracted",
        "source_label": "招标文件提取",
        "scoring_mode": "weighted",
        "final_score": 81.0,
        "final_max_score": 100.0,
        "final_rate_pct": 81.0,
        "grade_label": "良好",
        "total_criteria": 5,
        "scored_criteria": 5,
    }
    legacy_summary = ScoringSummary.model_validate(legacy_payload)
    assert legacy_summary.failed_criteria == 0
    assert legacy_summary.failed_weighted_max == 0.0
    assert legacy_summary.evaluated_rate_pct == 0.0
    assert legacy_summary.is_complete is True

    # Exact forensic scenario from #27:
    # DIM-TECH (50% weight): 4 scored = 44.5/50 + 3 failed = 50 raw pts -> weighted 22.25 -> 22.3 (ROUND_HALF_UP!)
    # DIM-COMM (20% weight): 3 scored = 60/80 + 1 failed = 20 raw pts -> weighted 12.0
    # DIM-PRICE (30% weight): 1 estimated = 82/100 -> weighted 24.6
    # Sum = 22.3 + 12.0 + 24.6 = 58.9 (no banker's rounding 22.2 mismatch!)
    plan = ScoringPlan(
        source="tender_extracted",
        source_label="招标文件提取",
        scoring_mode="weighted",
        total_max_score=100.0,
        technical_max_score=100.0,
        overall_dimensions=[
            OverallScoringDimension(
                dim_id="DIM-TECH", name="技术评分", dim_type="technical",
                raw_max_score=100.0, weight=0.5, weighted_max_score=50.0, linked_table="technical",
            ),
            OverallScoringDimension(
                dim_id="DIM-COMM", name="商务资信", dim_type="commercial",
                raw_max_score=100.0, weight=0.2, weighted_max_score=20.0, linked_table="overall",
            ),
            OverallScoringDimension(
                dim_id="DIM-PRICE", name="报价评分", dim_type="price",
                raw_max_score=100.0, weight=0.3, weighted_max_score=30.0,
                evaluable_from_bid=False, linked_table="overall",
            ),
        ],
        criteria=[
            ScoringCriterionItem(criterion_id="T1", table_type="technical", dimension_id="DIM-TECH", dim_type="technical", title="需求响应", max_score=20, score_status="scored", awarded_score=18.0),
            ScoringCriterionItem(criterion_id="T2", table_type="technical", dimension_id="DIM-TECH", dim_type="technical", title="架构设计", max_score=10, score_status="scored", awarded_score=9.0),
            ScoringCriterionItem(criterion_id="T3", table_type="technical", dimension_id="DIM-TECH", dim_type="technical", title="安全合规", max_score=10, score_status="scored", awarded_score=8.5),
            ScoringCriterionItem(criterion_id="T4", table_type="technical", dimension_id="DIM-TECH", dim_type="technical", title="运维方案", max_score=10, score_status="scored", awarded_score=9.0),
            ScoringCriterionItem(criterion_id="T5", table_type="technical", dimension_id="DIM-TECH", dim_type="technical", title="实施方案", max_score=20, score_status="failed", awarded_score=None, rationale="截断异常"),
            ScoringCriterionItem(criterion_id="T6", table_type="technical", dimension_id="DIM-TECH", dim_type="technical", title="培训计划", max_score=15, score_status="failed", awarded_score=None, rationale="截断异常"),
            ScoringCriterionItem(criterion_id="T7", table_type="technical", dimension_id="DIM-TECH", dim_type="technical", title="应急预案", max_score=15, score_status="failed", awarded_score=None, rationale="截断异常"),
            ScoringCriterionItem(criterion_id="C1", table_type="overall", dimension_id="DIM-COMM", dim_type="commercial", title="企业资质", max_score=30, score_status="scored", awarded_score=25.0),
            ScoringCriterionItem(criterion_id="C2", table_type="overall", dimension_id="DIM-COMM", dim_type="commercial", title="同业案例", max_score=30, score_status="scored", awarded_score=20.0),
            ScoringCriterionItem(criterion_id="C3", table_type="overall", dimension_id="DIM-COMM", dim_type="commercial", title="企业实力", max_score=20, score_status="scored", awarded_score=15.0),
            ScoringCriterionItem(criterion_id="C4", table_type="overall", dimension_id="DIM-COMM", dim_type="commercial", title="核心资质", max_score=20, score_status="failed", awarded_score=None, rationale="截断异常"),
            ScoringCriterionItem(criterion_id="P1", table_type="overall", dimension_id="DIM-PRICE", dim_type="price", title="报价评估", max_score=100, score_status="estimated", awarded_score=82.0),
        ],
    )

    ss = aggregate_scoring_summary(plan)
    dim_by_id = {d.dim_id: d for d in ss.dimension_summaries}
    assert dim_by_id["DIM-TECH"].weighted_score == 22.3
    assert dim_by_id["DIM-COMM"].weighted_score == 12.0
    assert dim_by_id["DIM-PRICE"].weighted_score == 24.6
    assert round(sum(d.weighted_score for d in ss.dimension_summaries), 1) == ss.final_score == 58.9
    assert ss.technical_weighted_score == 22.3
    assert ss.evaluated_score == 34.3
    assert ss.evaluated_max_score == 41.0
    assert ss.evaluated_rate_pct == 83.5
    assert ss.failed_criteria == 4
    assert ss.failed_weighted_max == 29.0
    assert ss.is_complete is False
    assert ss.grade_label == "评分不完整（已评良好）"
    assert ss.grade_label != "良好"
    assert "3 项评分异常" in dim_by_id["DIM-TECH"].note
    assert all("实施方案" not in d and "核心资质" not in d for d in ss.top_deductions)

    # All-failed criteria -> grade_label == "评分不完整"
    plan_all_fail = ScoringPlan(
        source="tender_extracted",
        scoring_mode="direct_points",
        total_max_score=100.0,
        technical_max_score=100.0,
        overall_dimensions=[
            OverallScoringDimension(dim_id="D1", name="技术评分", dim_type="technical", raw_max_score=100, weight=1.0, weighted_max_score=100, linked_table="technical")
        ],
        criteria=[
            ScoringCriterionItem(criterion_id="F1", table_type="technical", dimension_id="D1", dim_type="technical", title="技术", max_score=100, score_status="failed", awarded_score=None)
        ],
    )
    ss_fail = aggregate_scoring_summary(plan_all_fail)
    assert ss_fail.is_complete is False
    assert ss_fail.failed_criteria == 1
    assert ss_fail.failed_weighted_max == 100.0
    assert ss_fail.evaluated_rate_pct == 0.0
    assert ss_fail.grade_label == "评分不完整"

    # Partial evaluated >= 85% -> "评分不完整（已评优秀）"
    plan_hi = ScoringPlan(
        source="tender_extracted",
        scoring_mode="direct_points",
        total_max_score=100.0,
        technical_max_score=100.0,
        overall_dimensions=[
            OverallScoringDimension(dim_id="D1", name="技术评分", dim_type="technical", raw_max_score=100, weight=1.0, weighted_max_score=100, linked_table="technical")
        ],
        criteria=[
            ScoringCriterionItem(criterion_id="S1", table_type="technical", dimension_id="D1", dim_type="technical", title="A", max_score=50, score_status="scored", awarded_score=45),
            ScoringCriterionItem(criterion_id="S2", table_type="technical", dimension_id="D1", dim_type="technical", title="B", max_score=50, score_status="failed"),
        ],
    )
    assert aggregate_scoring_summary(plan_hi).grade_label == "评分不完整（已评优秀）"


# ---------------------------------------------------------------------------
# 2. Truncation auto-escalation & raised worker/scoring/vision max_tokens
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_gateway_length_truncation_auto_escalates_once_and_caps_at_8192() -> None:
    init_db()
    orig = get_settings()
    try:
        cfg = orig.model_copy(deep=True)
        cfg.providers[0].api_key = "sk-test-esc"
        cfg.routes["text_worker"].provider_id = cfg.providers[0].id
        cfg.routes["text_worker"].model = "deepseek-flash"
        save_settings(cfg)
        proj = create_project("截断倍增重试测试")

        # 2a. Empty output on max_tokens=2048 -> auto-retries ONCE with max_tokens=4096 and succeeds
        seen_max_tokens: list[int] = []

        async def escalate_then_ok(**kwargs: Any) -> Any:
            seen_max_tokens.append(int(kwargs["max_tokens"]))
            if len(seen_max_tokens) == 1:
                return types.SimpleNamespace(
                    choices=[types.SimpleNamespace(finish_reason="length", message=types.SimpleNamespace(content=""))],
                    usage=types.SimpleNamespace(prompt_tokens=800, completion_tokens=2048),
                )
            return types.SimpleNamespace(
                choices=[
                    types.SimpleNamespace(
                        finish_reason="stop",
                        message=types.SimpleNamespace(content='{"score_status": "scored", "awarded_score": 18}'),
                    )
                ],
                usage=types.SimpleNamespace(prompt_tokens=800, completion_tokens=2600),
            )

        with patch(
            "backend.llm.gateway.AsyncOpenAI",
            return_value=types.SimpleNamespace(
                chat=types.SimpleNamespace(completions=types.SimpleNamespace(create=AsyncMock(side_effect=escalate_then_ok)))
            ),
        ):
            parsed, _, _ = await LLM_GATEWAY.chat_json(
                project_id=proj.id,
                role="text_worker",
                system_prompt="sys",
                user_prompt="usr",
                max_tokens=2048,
            )
        assert parsed["awarded_score"] == 18
        assert seen_max_tokens == [2048, 4096]

        # 2b. Unsalvageable output on max_tokens=4096 -> retries ONCE with 8192, then raises NonRetryableLLMError
        seen_max_tokens2: list[int] = []

        async def always_truncated(**kwargs: Any) -> Any:
            seen_max_tokens2.append(int(kwargs["max_tokens"]))
            return types.SimpleNamespace(
                choices=[types.SimpleNamespace(finish_reason="length", message=types.SimpleNamespace(content='{"only_one_ke'))],
                usage=types.SimpleNamespace(prompt_tokens=800, completion_tokens=kwargs["max_tokens"]),
            )

        with patch(
            "backend.llm.gateway.AsyncOpenAI",
            return_value=types.SimpleNamespace(
                chat=types.SimpleNamespace(completions=types.SimpleNamespace(create=AsyncMock(side_effect=always_truncated)))
            ),
        ):
            with pytest.raises(NonRetryableLLMError):
                await LLM_GATEWAY.chat_json(
                    project_id=proj.id,
                    role="text_worker",
                    system_prompt="sys",
                    user_prompt="usr",
                    max_tokens=4096,
                )
        assert seen_max_tokens2 == [4096, 8192]
    finally:
        save_settings(orig)


@pytest.mark.asyncio
async def test_scoring_and_worker_raised_max_tokens_and_vision_budget(tmp_path: Path) -> None:
    init_db()
    proj = create_project("Token与视觉预算测试")

    fake_imgs = []
    for i in range(6):
        p = tmp_path / f"scan_{i}.jpg"
        p.write_bytes(b"\xff\xd8\xff\xe0dummy")
        fake_imgs.append(p)

    # Verify gateway accepts up to 6 multimodal images (not sliced at 4)
    orig = get_settings()
    try:
        cfg = orig.model_copy(deep=True)
        cfg.providers[0].api_key = "sk-test-vis"
        cfg.routes["vision_worker"].provider_id = cfg.providers[0].id
        cfg.routes["vision_worker"].model = "qwen-vl-plus"
        save_settings(cfg)
        captured_img_counts: list[int] = []

        async def capture_multimodal(**kwargs: Any) -> Any:
            user_content = kwargs["messages"][1]["content"]
            captured_img_counts.append(sum(1 for part in user_content if part.get("type") == "image_url"))
            return types.SimpleNamespace(
                choices=[types.SimpleNamespace(finish_reason="stop", message=types.SimpleNamespace(content='{"vision_match": true}'))],
                usage=types.SimpleNamespace(prompt_tokens=100, completion_tokens=20),
            )

        with patch(
            "backend.llm.gateway.AsyncOpenAI",
            return_value=types.SimpleNamespace(
                chat=types.SimpleNamespace(completions=types.SimpleNamespace(create=AsyncMock(side_effect=capture_multimodal)))
            ),
        ):
            await LLM_GATEWAY.chat_json(
                project_id=proj.id,
                role="vision_worker",
                system_prompt="sys",
                user_prompt="check scans",
                image_paths=fake_imgs,
            )
        assert captured_img_counts == [6]
    finally:
        save_settings(orig)

    # Verify score_single_criterion uses max_tokens=4096 (text) and 2048 (vision) with 5 sampled images
    many_mids = [f"img_{i:02d}" for i in range(1, 26)]
    tender = _make_ast("tender", [SectionNode(section_id="t1", title="完税证明", breadcrumb="完税证明", paragraphs=["提供近3个月完税证明"])])
    resp = _make_ast("response", [SectionNode(section_id="r1", title="完税证明", breadcrumb="完税证明", paragraphs=["详见以下25张完税扫描件"], media_ids=many_mids)])
    crit = ScoringCriterionItem(
        criterion_id="SC-O01", table_type="overall", dimension_id="DIM-COMM", dim_type="commercial",
        category="商务", title="完税证明", max_score=5.0, scoring_rules="提供近3个月完税证明", requires_vision=True,
    )
    sc_calls: list[tuple[str, int, int]] = []

    async def mock_sc_chat(role: str, max_tokens: int, image_paths: list[Path] | None = None, **_kw: Any) -> tuple[dict[str, Any], str, int]:
        sc_calls.append((role, max_tokens, len(image_paths or [])))
        if role == "text_worker":
            return ({"score_status": "scored", "awarded_score": 5.0, "matched_section_ids": ["r1"], "rationale": "完整"}, "mock-t", 10)
        return ({"vision_match": True, "downgrade_to": "keep", "vision_note": "3个月完税齐全"}, "mock-v", 10)

    def fake_extract(_ast: DocumentAST, mid: str, *_a: Any, **_kw: Any) -> Path:
        p = tmp_path / f"{mid}.jpg"
        p.write_bytes(b"\xff\xd8\xff\xe0dummy")
        return p

    with (
        patch.object(se, "update_scoring_criterion", return_value=None),
        patch.object(se.LLM_GATEWAY, "has_configured_key", return_value=True),
        patch.object(se, "extract_media_jpeg", side_effect=fake_extract),
        patch.object(se.LLM_GATEWAY, "chat_json", new=AsyncMock(side_effect=mock_sc_chat)),
    ):
        scored_c = await score_single_criterion(
            proj.id, crit, tender, resp, SectionRetriever(tender), SectionRetriever(resp), "", {}, None
        )
    assert sc_calls == [("text_worker", 4096, 0), ("vision_worker", 2048, 5)]
    # Evenly sampled across 25 scans: includes first (img_01), middle (img_13), and last (img_25)!
    assert scored_c.media_ids[:5] == ["img_01", "img_07", "img_13", "img_19", "img_25"]

    # Verify _inspect_single_item passes doc_file_type and uses vision max_tokens=3072 with 5 sampled images
    chk = ChecklistItem(
        item_id="CHK-004", order_index=0, category="qualification", title="近三个月完税证明",
        requirement_text="提供近三个月完税证明扫描件", risk_level="fatal", requires_vision=True, search_keywords=["完税证明"],
    )
    save_checklist(proj.id, [chk])
    wk_calls: list[tuple[str, int, int, str]] = []

    async def mock_wk_chat(role: str, max_tokens: int, user_prompt: str, image_paths: list[Path] | None = None, **_kw: Any) -> tuple[dict[str, Any], str, int]:
        wk_calls.append((role, max_tokens, len(image_paths or []), user_prompt))
        if role == "text_worker":
            return (
                {
                    "compliance_status": "passed",
                    "matched_section_ids": ["r1"],
                    "verbatim_quotes": ["详见以下25张完税扫描件"],
                    "evidence_excerpt": "已附25张完税扫描件",
                    "conclusion": "完税证明齐全。",
                    "remediation": "",
                },
                "mock-t",
                10,
            )
        return ({"vision_match": True, "downgrade_to": "keep", "vision_note": "核验首中尾3个月完税均清晰"}, "mock-v", 10)

    with (
        patch("backend.agents.worker_engine.LLM_GATEWAY.has_configured_key", return_value=True),
        patch("backend.agents.worker_engine.extract_media_jpeg", side_effect=fake_extract),
        patch("backend.agents.worker_engine.LLM_GATEWAY.chat_json", new=AsyncMock(side_effect=mock_wk_chat)),
    ):
        out_chk = await _inspect_single_item(proj.id, chk, resp, SectionRetriever(resp), "r1 完税证明", {})
    assert [(r, mt, ni) for r, mt, ni, _ in wk_calls] == [("text_worker", 4096, 0), ("vision_worker", 3072, 5)]
    assert "【响应文件格式】: 可编辑 Word 草稿（.docx" in wk_calls[0][3]
    assert "首/中/尾均匀抽样" in wk_calls[1][3]
    assert out_chk.media_ids[:5] == ["img_01", "img_07", "img_13", "img_19", "img_25"]


# ---------------------------------------------------------------------------
# 3. Tender scoring-table extraction: shared multi-lot, consultation headings,
#    cell/prose rubrics & digest fallback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tender_scoring_extraction_shared_lots_rubric_rules_and_digest_fallback() -> None:
    # 3a. Shared multi-lot section mentioning A/B/E标段 MUST NOT be excluded when target_lot='E',
    #     while exclusive A标段 section IS excluded. Also tests consultation heading '磋商评审方法'.
    shared_rows = [
        ["评分因素", "分值", "评审细则"],
        ["企业资质", "10", "高新技术企业、CMMI5等每项0.5分，最高3分"],
        ["项目报价", "30", "基准价法"],
        ["技术建设方案", "60", "综合评审"],
    ]
    a_only_rows = [
        ["评分因素", "分值", "评审细则"],
        ["A标段反洗钱专属", "100", "仅A标段"],
    ]
    tender_shared = _make_ast(
        "tender",
        detected_lots=["A标段：反洗钱", "B标段：审计", "E标段：智能体平台"],
        sections=[
            SectionNode(
                section_id="sec_a_only", title="A标段评审标准",
                breadcrumb="第二章 磋商评审方法 > A标段评审标准",
                tables=[_table("tbl_a", a_only_rows)],
            ),
            SectionNode(
                section_id="sec_shared", title="A标段、B标段、E标段综合评分法",
                breadcrumb="第二章 磋商评审方法 > A标段、B标段、E标段综合评分法",
                tables=[_table("tbl_shared", shared_rows)],
            ),
        ],
    )
    formatted, has_exp, det_rows = extract_tender_scoring_candidates(tender_shared, target_lot="E")
    assert has_exp is True
    assert "A标段反洗钱专属" not in formatted
    assert {r["title"] for r in det_rows} == {"企业资质", "项目报价", "技术建设方案"}
    assert sum(r["max_score"] for r in det_rows) == 100.0

    # 3b. Table without standard 分值/评分 headers whose cell text allocates >=2 point rules
    unheaded_tbl = _table(
        "tbl_prose_cells",
        [
            ["类别", "内容说明"],
            ["企业资质", "具备高新技术企业、软件企业、CMMI5、ISO9001等证书，每项0.5分，最高3分"],
            ["实施团队", "项目经理具有PMP证书得2分，高级职称得3分，最高5分"],
        ],
    )
    tender_cell_rules = _make_ast(
        "tender",
        sections=[
            SectionNode(
                section_id="sec_noise", title="非功能要求", breadcrumb="第三章 需求 > 非功能要求",
                paragraphs=["故障响应时间不超过5分钟，现场到达时间不超过30分钟，分辨率1920*1080。"],
            ),
            SectionNode(
                section_id="sec_rubric", title="商务与技术要求", breadcrumb="第二章 商务与技术要求",
                tables=[unheaded_tbl],
            ),
        ],
    )
    fmt_cell, has_cell, _ = extract_tender_scoring_candidates(tender_cell_rules, target_lot=None)
    assert has_cell is True
    assert "每项0.5分" in fmt_cell
    assert "故障响应时间" not in fmt_cell

    # 3c. Prose-only rubric (no table)
    tender_prose = _make_ast(
        "tender",
        sections=[
            SectionNode(
                section_id="sec_prose", title="第二章 商务约定", breadcrumb="第二章 商务约定",
                paragraphs=["本项目采用综合评定：技术部分满分60分，商务部分最高15分，价格部分满分25分。"],
            )
        ],
    )
    fmt_prose, has_prose, _ = extract_tender_scoring_candidates(tender_prose, target_lot=None)
    assert has_prose is True
    assert "满分60分" in fmt_prose

    # 3d. When has_explicit=False, build_scoring_plan passes lot-filtered build_tender_digest
    #     INCLUDING tables & embedded spreadsheets (excluding other lots & Ch.5 contract)!
    xls = EmbeddedSpreadsheet(
        attachment_id="xls_e",
        filename="E标段需求与要点.xlsx",
        sheets=[
            EmbeddedSpreadsheetSheet(
                sheet_name="要点表",
                row_count=2,
                col_count=2,
                header_row_idx=0,
                headers=["模块", "说明"],
                rows=[["模块", "说明"], ["智能体编排引擎", "支持多智能体协作"]],
                markdown="| 模块 | 说明 |\n| --- | --- |\n| 智能体编排引擎 | 支持多智能体协作 |",
            )
        ],
    )
    tender_no_explicit = _make_ast(
        "tender",
        detected_lots=["A标段：反洗钱", "E标段：智能体"],
        embedded_spreadsheets=[xls],
        sections=[
            SectionNode(section_id="s_a", title="A标段需求", breadcrumb="第三章 > A标段需求", paragraphs=["A标段反洗钱专属模块"]),
            SectionNode(
                section_id="s_e", title="E标段需求", breadcrumb="第三章 > E标段需求",
                paragraphs=["E标段核心建设内容"],
                tables=[_table("tbl_e", [["系统", "目标"], ["数字人平台", "全渠道交互"]])],
                embedded_spreadsheets=["xls_e"],
            ),
            SectionNode(section_id="s_c5", title="合同模板", breadcrumb="第五章 合同格式 > 通用条款", paragraphs=["合同违约条款"]),
        ],
    )
    seen_planner_prompts: list[str] = []

    async def capture_scoring_planner(user_prompt: str, **_kw: Any) -> tuple[dict[str, Any], str, int]:
        seen_planner_prompts.append(user_prompt)
        return (
            {
                "source": "industry_convention",
                "scoring_mode": "weighted",
                "overall_dimensions": [
                    {"dim_id": "DIM-TECH", "name": "技术评分", "dim_type": "technical", "raw_max_score": 100, "weight": 0.6, "weighted_max_score": 60, "linked_table": "technical"},
                    {"dim_id": "DIM-PRICE", "name": "报价评分", "dim_type": "price", "raw_max_score": 100, "weight": 0.4, "weighted_max_score": 40, "linked_table": "overall"},
                ],
                "technical_criteria": [{"dimension_id": "DIM-TECH", "title": "系统方案", "max_score": 100}],
                "overall_criteria": [{"dimension_id": "DIM-PRICE", "title": "报价", "max_score": 100}],
            },
            "mock-master",
            10,
        )

    with (
        patch.object(se.LLM_GATEWAY, "has_configured_key", return_value=True),
        patch.object(se.LLM_GATEWAY, "chat_json", new=AsyncMock(side_effect=capture_scoring_planner)),
    ):
        await build_scoring_plan("proj_fb", tender_no_explicit, None, target_lot="E")

    assert len(seen_planner_prompts) == 1
    p_txt = seen_planner_prompts[0]
    assert "数字人平台" in p_txt  # table included!
    assert "智能体编排引擎" in p_txt  # embedded spreadsheet included!
    assert "A标段反洗钱专属模块" not in p_txt  # other lot filtered out!
    assert "合同违约条款" not in p_txt  # Ch.5 contract filtered out!


# ---------------------------------------------------------------------------
# 4. Editable-DOCX prompts, det_004 empty_section narrowing & L2 seal slots
# ---------------------------------------------------------------------------


def test_prompts_editable_docx_guidance_and_indexer_det_rules() -> None:
    assert "可编辑" in TEXT_WORKER_SYSTEM_PROMPT and ".docx" in TEXT_WORKER_SYSTEM_PROMPT
    assert "封顶" in TEXT_WORKER_SYSTEM_PROMPT
    assert ".docx" in MASTER_PLANNER_SYSTEM_PROMPT
    assert "评分不完整" in REPORT_ASSEMBLER_SYSTEM_PROMPT

    # Deterministic scanners:
    # 1) Empty optional "企业信用等级证书" -> warning (NOT fatal!)
    # 2) Empty mandatory "信用声明函" & "信用中国查询截图" & "无重大违法记录声明" -> fatal
    # 3) Level-2 legal forms ("控股关系表", "无违法记录承诺函") trigger seal_signature_slot
    resp = _make_ast(
        "response",
        sections=[
            SectionNode(section_id="s1", level=2, title="企业信用等级证书", breadcrumb="商务资质 > 企业信用等级证书"),
            SectionNode(section_id="s2", level=2, title="信用声明函", breadcrumb="资格证明 > 信用声明函"),
            SectionNode(section_id="s3", level=2, title="信用中国查询截图", breadcrumb="资格证明 > 信用中国查询截图"),
            SectionNode(section_id="s4", level=2, title="无重大违法记录声明", breadcrumb="资格证明 > 无重大违法记录声明"),
            SectionNode(
                section_id="s5", level=2, title="竞标人直接控股、管理关系信息表",
                breadcrumb="资格文件 > 竞标人直接控股、管理关系信息表",
                paragraphs=["我公司股权结构清晰，无关联串标关系。法定代表人签字或盖章：____ 竞标人公章：____ 2026年12月"],
            ),
            SectionNode(
                section_id="s6", level=2, title="无违法记录承诺函",
                breadcrumb="资格文件 > 无违法记录承诺函",
                paragraphs=["我公司承诺近三年在经营活动中没有重大违法记录，特此郑重声明。"],
            ),
        ],
    )
    findings = run_deterministic_scanners(resp)
    by_sec_rule = {(f.section_id, f.rule_type): f for f in findings}

    assert by_sec_rule[("s1", "empty_section")].severity == "warning"
    assert by_sec_rule[("s2", "empty_section")].severity == "fatal"
    assert by_sec_rule[("s3", "empty_section")].severity == "fatal"
    assert by_sec_rule[("s4", "empty_section")].severity == "fatal"
    # L2 legal statements checked for seal_signature_slot!
    assert by_sec_rule[("s5", "seal_signature_slot")].severity == "info"
    assert by_sec_rule[("s6", "seal_signature_slot")].severity == "warning"


# ---------------------------------------------------------------------------
# 5. Vision sampling across multi-section & large single-section scans
# ---------------------------------------------------------------------------


def test_select_vision_media_ids_round_robin_and_even_sampling() -> None:
    # Case A: 4 Credit China screenshots across 2 sections -> all 4 selected
    s_cc1 = SectionNode(section_id="cc1", title="失信被执行人", breadcrumb="失信被执行人", media_ids=["m1", "m2"])
    s_cc2 = SectionNode(section_id="cc2", title="重大税收违法", breadcrumb="重大税收违法", media_ids=["m3", "m4"])
    vis_cc, col_cc, tot_cc = select_vision_media_ids([s_cc1, s_cc2], max_images=5)
    assert tot_cc == 4
    assert vis_cc == ["m1", "m3", "m2", "m4"]
    assert set(vis_cc) <= set(col_cc)

    # Case B: Single section with 25 monthly scans -> first, evenly-spaced middle, last
    s_tax = SectionNode(section_id="tax", title="完税与社保", breadcrumb="完税与社保", media_ids=[f"p{i:02d}" for i in range(1, 26)])
    vis_tax, col_tax, tot_tax = select_vision_media_ids([s_tax], max_images=5, pool_limit=12)
    assert tot_tax == 25
    assert vis_tax == ["p01", "p07", "p13", "p19", "p25"]
    assert col_tax[:5] == vis_tax
    assert len(col_tax) == 12


# ---------------------------------------------------------------------------
# 6. Checklist sibling-diverse retrieval & compact outline
# ---------------------------------------------------------------------------


def test_checklist_diverse_sibling_retrieval_entity_backfill_and_compact_outline() -> None:
    # 6a. CHK-005 financial statements: 3 years x 3 statement types = 9 leaves
    fin_secs: list[SectionNode] = []
    idx = 0
    for yr in ("2024", "2023", "2022"):
        for st in ("资产负债表", "利润表", "现金流量表"):
            idx += 1
            fin_secs.append(
                SectionNode(
                    section_id=f"fin_{idx:02d}", order_index=idx, level=3,
                    title=st, breadcrumb=f"财务报告 > {yr}年度财务报表 > {st}",
                    paragraphs=[f"{yr}年度{st}数据完整"], media_ids=[f"fimg_{idx}"],
                )
            )
    fin_ast = _make_ast("response", fin_secs)
    fin_item = ChecklistItem(
        item_id="CHK-005", title="近三年财务报表核查",
        requirement_text="提供2022、2023、2024年度资产负债表、利润表、现金流量表",
        search_keywords=["财务报表", "资产负债表", "利润表", "现金流量表"],
    )
    fin_hits = _retrieve_checklist_candidates(fin_item, fin_ast, SectionRetriever(fin_ast), top_k=9)
    assert len(fin_hits) == 9
    assert {s.section_id for s in fin_hits} == {s.section_id for s in fin_secs}

    # 6b. CHK-016 staff team: 7 repeated 社保缴纳证明 leaves MUST NOT crowd out 拟投入人员情况表 / 履历表 / 学历学位证
    staff_secs: list[SectionNode] = [
        SectionNode(section_id="st_sum", level=2, title="拟投入人员情况表", breadcrumb="项目团队 > 拟投入人员情况表", paragraphs=["项目团队共7人，配备项目经理与架构师"]),
        SectionNode(section_id="st_res", level=3, title="项目经理履历表", breadcrumb="项目团队 > 项目经理 > 项目经理履历表", paragraphs=["张三，10年金融系统实施经验"]),
        SectionNode(section_id="st_edu", level=3, title="学历/学位证", breadcrumb="项目团队 > 项目经理 > 学历/学位证", paragraphs=["硕士学位证书"], media_ids=["edu_1"]),
    ]
    for i in range(1, 8):
        staff_secs.append(
            SectionNode(
                section_id=f"st_ss_{i}", level=3, title=f"3.{i}.4 社保缴纳证明",
                breadcrumb=f"项目团队 > 成员{i} > 3.{i}.4 社保缴纳证明",
                paragraphs=[f"成员{i}社保缴纳证明社保社保社保缴纳明细"], media_ids=[f"ss_{i}"],
            )
        )
    staff_ast = _make_ast("response", staff_secs)
    staff_item = ChecklistItem(
        item_id="CHK-016", title="拟投入人员履历学历与社保证明",
        requirement_text="提供拟投入人员情况表、核心人员履历表、学历/学位证及近三个月社保缴纳证明",
        search_keywords=["社保缴纳证明", "拟投入人员", "履历表", "学历"],
    )
    staff_hits = _retrieve_checklist_candidates(staff_item, staff_ast, SectionRetriever(staff_ast), top_k=9)
    staff_hit_ids = {s.section_id for s in staff_hits}
    assert {"st_sum", "st_res", "st_edu"} <= staff_hit_ids

    # 6c. CHK-017 cert entity backfill: CMMI5 scan retrieved even when many ISO certs exist
    cert_secs = [
        SectionNode(section_id="c_cmmi", level=3, title="CMMI5级认证证书", breadcrumb="企业资质 > CMMI5级认证证书", media_ids=["cmmi_1"]),
        SectionNode(section_id="c_ht", level=3, title="高新技术企业证书", breadcrumb="企业资质 > 高新技术企业证书", media_ids=["ht_1"]),
        *[
            SectionNode(section_id=f"c_iso_{i}", level=3, title=f"ISO{20000 + i}管理体系认证证书", breadcrumb=f"企业资质 > ISO{20000 + i}管理体系认证证书", paragraphs=[f"企业资质认证证书ISO{20000 + i}有效"])
            for i in range(10)
        ],
    ]
    cert_ast = _make_ast("response", cert_secs)
    cert_item = ChecklistItem(
        item_id="CHK-017", title="企业资质认证加分项",
        requirement_text="具备高新技术企业、CMMI5、ISO9001、ISO20000、ISO27001等证书，每项0.5分最高3分",
        search_keywords=["企业资质", "认证证书", "ISO"],
    )
    cert_hits = _retrieve_checklist_candidates(cert_item, cert_ast, SectionRetriever(cert_ast), top_k=9)
    cert_hit_ids = {s.section_id for s in cert_hits}
    assert "c_cmmi" in cert_hit_ids and "c_ht" in cert_hit_ids

    # 6d. build_response_outline_summary(compact=True) shows all 9 distinct financial leaves + groups repeated staff leaves
    combined_outline_ast = _make_ast(
        "response",
        [
            SectionNode(section_id="p_fin", level=2, title="近三年财务报表", breadcrumb="近三年财务报表"),
            *fin_secs,
            SectionNode(section_id="p_staff", level=2, title="拟投入人员材料", breadcrumb="拟投入人员材料"),
            *[s for s in staff_secs if s.level >= 3],
        ],
    )
    outline_txt = build_response_outline_summary(combined_outline_ast, compact=True)
    assert "2024利润表" in outline_txt and "2023利润表" in outline_txt and "2022现金流量表" in outline_txt
    assert "学历/学位证" in outline_txt
    assert "社保缴纳证明×7" in outline_txt


# ---------------------------------------------------------------------------
# 7. Report fatal dedup, warning separation & incomplete scoring prompt
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_report_dedupes_fatal_double_counting_and_warns_on_incomplete_scoring() -> None:
    init_db()
    proj = create_project("报告去重与评分不完整测试")

    det_fatal = DeterministicFinding(
        finding_id="det_001", rule_type="empty_section", severity="fatal",
        title="空章节：信用声明函", detail="无内容", section_id="sec_credit", breadcrumb="信用声明函", page_hint="P10",
    )
    det_warn = DeterministicFinding(
        finding_id="det_002", rule_type="empty_section", severity="warning",
        title="空章节：企业信用等级证书", detail="无内容", section_id="sec_opt", breadcrumb="企业信用等级证书", page_hint="P82",
    )

    # Pure unit test of _compute_deduped_fatal_count:
    chk_global = ChecklistItem(
        item_id="CHK-028", order_index=0, category="format_redline",
        title="封面完整性、无待补充留白与防串标一致性核查",
        requirement_text="全局红线", risk_level="fatal",
        run_status="completed", compliance_status="partial",
        matched_sections=[MatchedSectionRef(section_id="sec_0000", breadcrumb="封面", page_label="P1")],
        conclusion="命中确定性红线",
    )
    deduped, chk_f, det_f = _compute_deduped_fatal_count([chk_global], [det_fatal, det_warn])
    assert deduped == 1 and chk_f == 1 and det_f == 1  # NOT 2!

    # Add a specific fatal checklist item linked to sec_credit + a 2nd unlinked det fatal -> count = 2
    det_fatal2 = DeterministicFinding(
        finding_id="det_003", rule_type="wrong_entity_or_lot", severity="fatal",
        title="错写采购人", detail="抬头写错", section_id="sec_wrong", breadcrumb="磋商书", page_hint="P3",
    )
    chk_credit = ChecklistItem(
        item_id="CHK-006", order_index=1, category="qualification", title="信用声明函",
        requirement_text="信用声明", risk_level="fatal",
        run_status="completed", compliance_status="partial",
        matched_sections=[MatchedSectionRef(section_id="sec_credit", breadcrumb="信用声明函", page_label="P10")],
    )
    deduped2, _, _ = _compute_deduped_fatal_count([chk_credit, chk_global], [det_fatal, det_fatal2])
    assert deduped2 == 2  # chk_credit covers det_fatal; chk_global covers det_fatal2 (NOT 4!)

    # Full assemble_final_report: verify scoring_block warns on failed_criteria & minor_issue_count != det_warn
    save_checklist(proj.id, [chk_global])
    save_scoring_plan(
        proj.id,
        ScoringPlan(
            source="tender_extracted",
            scoring_mode="weighted",
            total_max_score=100.0,
            technical_max_score=100.0,
            overall_dimensions=[
                OverallScoringDimension(dim_id="DIM-TECH", name="技术评分", dim_type="technical", raw_max_score=100, weight=0.6, weighted_max_score=60, linked_table="technical"),
                OverallScoringDimension(dim_id="DIM-PRICE", name="报价评分", dim_type="price", raw_max_score=100, weight=0.4, weighted_max_score=40, evaluable_from_bid=False, linked_table="overall"),
            ],
            criteria=[
                ScoringCriterionItem(criterion_id="T1", table_type="technical", dimension_id="DIM-TECH", dim_type="technical", title="核心方案", max_score=50, score_status="scored", awarded_score=45),
                ScoringCriterionItem(criterion_id="T2", table_type="technical", dimension_id="DIM-TECH", dim_type="technical", title="实施方案", max_score=50, score_status="failed", awarded_score=None, rationale="截断异常"),
                ScoringCriterionItem(criterion_id="P1", table_type="overall", dimension_id="DIM-PRICE", dim_type="price", title="报价", max_score=100, score_status="estimated", awarded_score=80),
            ],
        ),
    )
    resp_ast = _make_ast(
        "response",
        sections=[SectionNode(section_id="sec_0000", title="封面", breadcrumb="封面", paragraphs=["封面"])],
        det_findings=[det_fatal, det_warn],
    )
    captured_report_prompts: list[str] = []

    async def capture_report_llm(user_prompt: str, max_tokens: int, **_kw: Any) -> tuple[dict[str, Any], str, int]:
        captured_report_prompts.append(user_prompt)
        assert max_tokens == 8192
        return (
            {
                "overall_verdict": "high_risk",
                "verdict_label": "存在废标红线缺项，暂不可封标",
                "readiness_score": 70,
                "executive_summary": "存在1处致命红线；另有1项评分因执行异常未完成。",
                "key_risks": ["信用声明函为空"],
                "priority_actions": ["补齐信用声明函"],
            },
            "mock-rep",
            20,
        )

    with (
        patch("backend.agents.report_agent.LLM_GATEWAY.has_configured_key", return_value=True),
        patch("backend.agents.report_agent.LLM_GATEWAY.chat_json", new=AsyncMock(side_effect=capture_report_llm)),
    ):
        rep = await assemble_final_report(proj.id, resp_ast)

    assert rep is not None
    assert rep.fatal_issue_count == 1  # deduped!
    assert rep.minor_issue_count == 0  # warning det_002 NOT miscounted as 形式瑕疵!
    assert rep.scoring_summary is not None
    assert rep.scoring_summary.is_complete is False
    assert rep.scoring_summary.failed_criteria == 1
    assert rep.scoring_summary.failed_weighted_max == 30.0
    assert rep.scoring_summary.grade_label == "评分不完整（已评优秀）"

    assert len(captured_report_prompts) == 1
    rp = captured_report_prompts[0]
    assert "评分不完整（is_complete=False）" in rp
    assert "30 分" in rp
    assert "严禁将未评/异常项归咎于投标文件" in rp


# ---------------------------------------------------------------------------
# 8. DOCX multi-blip <w:drawing> extraction & reasoning-model telemetry calibration
# ---------------------------------------------------------------------------


def test_docx_grouped_multi_blip_extraction_and_duplicate_filtering(tmp_path: Path) -> None:
    base = tmp_path / "base_grp.docx"
    d = docx.Document()
    d.add_paragraph("init")
    d.save(base)

    doc_xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
    <w:document xmlns:w="{W_NS}" xmlns:r="{R_NS}" xmlns:a="{A_NS}" xmlns:wp="{WP_NS}"
                xmlns:mc="{MC_NS}" xmlns:pic="{PIC_NS}" xmlns:wpg="{WPG_NS}" xmlns:wps="{WPS_NS}"
                xmlns:a14="{A14_NS}">
      <w:body>
        <w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>身份证扫描件</w:t></w:r></w:p>
        <w:p>
          <w:r>
            <w:drawing>
              <wp:inline>
                <wp:extent cx="3810000" cy="1905000"/>
                <a:graphic>
                  <a:graphicData>
                    <wpg:wgp>
                      <pic:pic>
                        <pic:blipFill>
                          <a:blip r:embed="rIdFront">
                            <a:extLst>
                              <a:ext uri="{{28A0092B-C50C-407E-A947-70E740481C1C}}">
                                <a14:imgLayer r:embed="rIdFront"><a:blip r:embed="rIdFront"/></a14:imgLayer>
                              </a:ext>
                            </a:extLst>
                          </a:blip>
                        </pic:blipFill>
                        <pic:spPr><a:xfrm><a:ext cx="1905000" cy="1200000"/></a:xfrm></pic:spPr>
                      </pic:pic>
                      <pic:pic>
                        <pic:blipFill>
                          <a:blip r:embed="rIdBack"/>
                        </pic:blipFill>
                        <pic:spPr><a:xfrm><a:ext cx="1905000" cy="1200000"/></a:xfrm></pic:spPr>
                      </pic:pic>
                      <mc:AlternateContent>
                        <mc:Choice Requires="wps">
                          <wps:wsp>
                            <wps:txbx>
                              <w:txbxContent>
                                <w:p>
                                  <w:r>
                                    <w:drawing>
                                      <wp:inline>
                                        <wp:extent cx="952500" cy="952500"/>
                                        <a:graphic><a:graphicData><a:blip r:embed="rIdNested"/></a:graphicData></a:graphic>
                                      </wp:inline>
                                    </w:drawing>
                                  </w:r>
                                </w:p>
                              </w:txbxContent>
                            </wps:txbx>
                          </wps:wsp>
                        </mc:Choice>
                        <mc:Fallback>
                          <pic:pic><pic:blipFill><a:blip r:embed="rIdFallbackDup"/></pic:blipFill></pic:pic>
                        </mc:Fallback>
                      </mc:AlternateContent>
                    </wpg:wgp>
                  </a:graphicData>
                </a:graphic>
              </wp:inline>
            </w:drawing>
          </w:r>
        </w:p>
      </w:body>
    </w:document>""".encode("utf-8")

    with zipfile.ZipFile(base, "r") as zin:
        entries = {info.filename: zin.read(info.filename) for info in zin.infolist()}
    entries["word/document.xml"] = doc_xml
    for name, color in (
        ("word/media/front.png", (10, 20, 30)),
        ("word/media/back.png", (40, 50, 60)),
        ("word/media/nested.png", (70, 80, 90)),
        ("word/media/fb.png", (100, 110, 120)),
    ):
        entries[name] = _make_png_bytes(color=color)

    rels_root = etree.fromstring(entries["word/_rels/document.xml.rels"])
    img_type = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/image"
    for rid, target in (
        ("rIdFront", "media/front.png"),
        ("rIdBack", "media/back.png"),
        ("rIdNested", "media/nested.png"),
        ("rIdFallbackDup", "media/fb.png"),
    ):
        el = etree.SubElement(rels_root, f"{{{REL_NS}}}Relationship")
        el.set("Id", rid)
        el.set("Type", img_type)
        el.set("Target", target)
    entries["word/_rels/document.xml.rels"] = etree.tostring(rels_root, xml_declaration=True, encoding="UTF-8", standalone=True)

    dst = tmp_path / "grouped_blips.docx"
    with zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as zout:
        for k, v in entries.items():
            zout.writestr(k, v)

    ast = parse_docx(dst, "response", "r_grp")
    sec = next(s for s in ast.sections if s.title == "身份证扫描件")
    sources = [ast.media_index[mid].source_key for mid in sec.media_ids]
    assert sources.count("word/media/front.png") == 1  # a14:imgLayer duplicate skipped
    assert sources.count("word/media/back.png") == 1   # 2nd grouped blip extracted!
    assert sources.count("word/media/nested.png") == 1  # nested drawing extracted once, not twice
    assert "word/media/fb.png" not in sources           # mc:Fallback skipped
    assert len(sec.media_ids) == 3


def test_reasoning_model_detection_and_telemetry_calibration() -> None:
    assert is_reasoning_model("deepseek-flash") is True
    assert is_reasoning_model("deepseek-reasoner") is True
    assert is_reasoning_model("deepseek-v4-pro") is True
    assert is_reasoning_model("o3-mini") is True
    assert is_reasoning_model("qwen-plus") is False
    assert is_reasoning_model("deepseek-chat") is False

    init_db()
    orig = get_settings()
    items = [
        ChecklistItem(item_id=f"CHK-{i:03d}", order_index=i, title=f"条款{i}", requirement_text="检查条款", requires_vision=(i < 3))
        for i in range(10)
    ]
    sc_plan = ScoringPlan(
        source="tender_extracted",
        scoring_mode="direct_points",
        total_max_score=100.0,
        technical_max_score=100.0,
        overall_dimensions=[OverallScoringDimension(dim_id="T", name="技术", dim_type="technical", raw_max_score=100, weight=1, weighted_max_score=100, linked_table="technical")],
        criteria=[ScoringCriterionItem(criterion_id=f"SC-{i}", title=f"评分{i}", max_score=20) for i in range(5)],
    )
    try:
        cfg_std = orig.model_copy(deep=True)
        cfg_std.routes["text_worker"].model = "qwen-plus"
        cfg_std.routes["vision_worker"].model = "qwen-vl-plus"
        cfg_std.routes["report_assembler"].model = "qwen-max"
        save_settings(cfg_std)
        tok_std, _, sec_std = _estimate_plan_metrics(items, None, sc_plan)

        cfg_reas = cfg_std.model_copy(deep=True)
        cfg_reas.routes["text_worker"].model = "deepseek-flash"
        cfg_reas.routes["vision_worker"].model = "qvq-max"
        cfg_reas.routes["report_assembler"].model = "deepseek-reasoner"
        save_settings(cfg_reas)
        tok_reas, _, sec_reas = _estimate_plan_metrics(items, None, sc_plan)

        assert tok_reas > tok_std + 10_000
        assert sec_reas > sec_std * 1.8
    finally:
        save_settings(orig)


# ---------------------------------------------------------------------------
# 9. Review follow-up regressions: multi-extra-hit eviction protection,
#    passing-mention dedicated-section backfill, slash/comma multi-lot shorthands,
#    and empty section_id guard in fatal deduplication
# ---------------------------------------------------------------------------


def test_checklist_retrieval_protects_multiple_extra_hits_and_backfills_past_passing_mentions() -> None:
    # 9a. 9 unique initial hits outrank 4 dedicated proof leaves in BM25F so all 4 enter via extra_hits,
    #     exercising multi-extra-hit eviction protection AND passing-mention bypass!
    unique_distractors = [
        SectionNode(
            section_id=f"u_{i:02d}", order_index=i, level=3,
            title=f"资质说明模块{i}", breadcrumb=f"企业资质总览 > 核心团队能力 > 资质说明模块{i}",
            paragraphs=[f"企业资质总览核心团队能力综合说明模块{i}，资质说明模块{i}核验材料完整。"],
        )
        for i in range(1, 10)
    ]
    # u_01 mentions "CMMI5" & "高新技术企业" in passing prose AND has a summary table header with "学历"
    unique_distractors[0].paragraphs.append("本公司简介：已具备CMMI5和高新技术企业资质，团队全员本科学历。")
    unique_distractors[0].tables = [_table("t_sum", [["姓名", "学历", "岗位"], ["张三", "硕士", "项目经理"]])]

    dedicated_proofs = [
        SectionNode(section_id="p_cmmi", order_index=20, level=3, title="CMMI5级认证", breadcrumb="扫描附件 > CMMI5级认证", media_ids=["img_cmmi"]),
        SectionNode(section_id="p_ht", order_index=21, level=3, title="高新技术企业", breadcrumb="扫描附件 > 高新技术企业", media_ids=["img_ht"]),
        SectionNode(section_id="p_sw", order_index=22, level=3, title="软著登记", breadcrumb="扫描附件 > 软著登记", media_ids=["img_sw"]),
        SectionNode(section_id="p_edu", order_index=23, level=3, title="学历/学位证", breadcrumb="扫描附件 > 学历/学位证", media_ids=["img_edu"]),
    ]
    ast = _make_ast("response", [*unique_distractors, *dedicated_proofs])
    item = ChecklistItem(
        item_id="CHK-BACKFILL",
        title="企业资质总览与核心团队能力",
        requirement_text="核查企业资质总览与核心团队能力，含CMMI5、高新技术企业、软著及学历证明",
        search_keywords=["企业资质总览", "核心团队能力", "资质说明模块"],
    )
    retr = SectionRetriever(ast)
    raw_top9_ids = {s.section_id for s in retr.search(f"{item.title} {item.requirement_text}", keywords=item.search_keywords, top_k=9)}
    # Confirm raw BM25F top-9 was completely filled by the 9 unique distractors (0 of the 4 dedicated proofs)
    assert raw_top9_ids == {s.section_id for s in unique_distractors}

    hits = _retrieve_checklist_candidates(item, ast, retr, top_k=9)
    hit_ids = [s.section_id for s in hits]
    assert len(hits) == 10
    # All 4 dedicated proof/scan sections MUST be backfilled & survive eviction (including past passing mentions in u_01)!
    assert {"p_cmmi", "p_ht", "p_sw", "p_edu"} <= set(hit_ids)
    # Top 2 initial BM25 hits are also preserved
    assert hit_ids[0].startswith("u_") and hit_ids[1].startswith("u_")


def test_multi_lot_shorthand_delimiters_in_indexer_and_scoring_engine() -> None:
    assert extract_lot_codes_from_text("第二章 评标办法 > A/B/E标段综合评分表") == ["A", "B", "E"]
    assert extract_lot_codes_from_text("第二章 > A、B、E标段评审标准") == ["A", "B", "E"]
    assert extract_lot_codes_from_text("第二章 > 标段：A、B、E") == ["A", "B", "E"]
    assert extract_lot_codes_from_text("第二章 > 第一、二、三标段") == ["1", "2", "3"]
    assert extract_lot_codes_from_text("第三章 > Java包与Web包及分包1说明") == []
    assert extract_lot_codes_from_text("第三章 > 第11标段") == ["11"]

    rubric = [
        ["评分因素", "分值", "评审标准"],
        ["技术方案", "70", "综合评审"],
        ["投标报价", "30", "基准价法"],
    ]
    tender = _make_ast(
        "tender",
        detected_lots=["A标段：反洗钱", "B标段：审计", "D标段：客服", "E标段：智能体"],
        sections=[
            SectionNode(
                section_id="sec_slash", title="A/B/E标段综合评分表",
                breadcrumb="第二章 评审方法 > A/B/E标段综合评分表",
                tables=[_table("tbl_slash", rubric)],
            ),
            SectionNode(
                section_id="sec_colon", title="标段：A、B、E评审细则",
                breadcrumb="第二章 评审方法 > 标段：A、B、E评审细则",
                paragraphs=["技术方案满分70分，报价满分30分。"],
            ),
            SectionNode(
                section_id="sec_d", title="D标段评分标准",
                breadcrumb="第二章 评审方法 > D标段评分标准",
                tables=[_table("tbl_d", [["评分因素", "分值", "评审标准"], ["D专属项", "100", "仅D标段"]])],
            ),
        ],
    )
    # Target lot A MUST keep A/B/E shorthand sections and exclude D标段
    excl_a = build_lot_excluded_section_ids(tender, target_lot="A", skip_contract=True)
    assert "sec_slash" not in excl_a and "sec_colon" not in excl_a
    assert "sec_d" in excl_a

    # Target lot D MUST exclude A/B/E shorthand sections and keep D标段
    excl_d = build_lot_excluded_section_ids(tender, target_lot="D", skip_contract=True)
    assert "sec_slash" in excl_d and "sec_colon" in excl_d
    assert "sec_d" not in excl_d

    # Scoring extraction for target_lot="A" keeps A/B/E table and tags lot_code="A" (NOT "E"!)
    fmt_a, has_a, rows_a = extract_tender_scoring_candidates(tender, target_lot="A")
    assert has_a is True
    assert "D专属项" not in fmt_a
    assert {r["title"] for r in rows_a} == {"技术方案", "投标报价"}
    assert {r["lot_code"] for r in rows_a} == {"A"}


def test_fatal_dedup_empty_section_id_guard() -> None:
    chk_empty = ChecklistItem(
        item_id="CHK-01", order_index=0, category="qualification", title="营业执照",
        requirement_text="提供营业执照", risk_level="fatal",
        run_status="completed", compliance_status="partial",
        matched_sections=[MatchedSectionRef(section_id="", breadcrumb="", page_label="")],
    )
    det_empty = DeterministicFinding(
        finding_id="det_e", rule_type="wrong_entity_or_lot", severity="fatal",
        title="页眉错写采购人", detail="页眉出现他司", section_id="", breadcrumb="页眉", page_hint="P1",
    )
    deduped, chk_f, det_f = _compute_deduped_fatal_count([chk_empty], [det_empty])
    assert chk_f == 1 and det_f == 1
    assert deduped == 2  # empty section_id must NOT falsely link unrelated fatals!
