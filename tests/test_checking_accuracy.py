"""Offline regression tests for the LLM checking pipeline accuracy and robustness.

Covers:
1. Robust JSON extraction, <think> stripping, truncated JSON salvage, schema validation & retry,
   non-retryable fail-fast, Retry-After backoff, deterministic temperature, and token/ETA telemetry.
2. Consistent severity, compliance status, category, verdict, and vision-downgrade normalization.
3. Post-hoc verbatim quote verification (exact match, numeric anti-hallucination, section relocation,
   image-only exemption, auto-downgrade of fabricated quotes).
4. Mandatory ★/▲ clause deterministic extraction, meta-legend filtering, lot isolation, guaranteed
   coverage, and planner checklist deduplication.
5. Worker schema repair retry, vision monotonic downgrade, expanded deterministic fatal guards,
   balanced candidate truncation markers, and per-item concurrency timeout isolation.
6. Report assembly CategoryStat consistency, strict monotonic verdict/score/label guards, and
   cross-worker finding deduplication.

All tests are 100% offline (mocked LLM gateway, synthetic ASTs, isolated temporary DB).
"""

from __future__ import annotations

import asyncio
import os
import tempfile
import types
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from openai import AuthenticationError, RateLimitError

# Ensure isolated runtime storage if this file is run standalone
if "BIDGUARD_DATA_DIR" not in os.environ:
    os.environ["BIDGUARD_DATA_DIR"] = tempfile.mkdtemp(prefix="bidguard_chk_test_")

from backend.agents.master_agent import (  # noqa: E402
    _deduplicate_checklist_items,
    _ensure_mandatory_clause_coverage,
    extract_mandatory_clauses,
    generate_inspection_plan,
)
from backend.agents.report_agent import assemble_final_report, deduplicate_findings  # noqa: E402
from backend.agents.worker_engine import (  # noqa: E402
    _format_candidate_sections,
    _inspect_single_item,
    execute_inspection_workflow,
    verify_worker_quotes,
)
from backend.db import (  # noqa: E402
    aggregate_project_tokens,
    create_project,
    get_project,
    get_settings,
    init_db,
    save_checklist,
    save_scoring_plan,
    save_settings,
    update_project_fields,
    update_scoring_criterion,
)
from backend.llm.gateway import (  # noqa: E402
    EVENT_BUS,
    LLM_GATEWAY,
    NonRetryableLLMError,
    estimate_text_tokens,
    extract_json_payload,
    repair_truncated_json,
)
from backend.parsers.indexer import SectionRetriever  # noqa: E402
from backend.parsers.models import (  # noqa: E402
    DeterministicFinding,
    DocumentAST,
    EmbeddedSpreadsheet,
    EmbeddedSpreadsheetSheet,
    MediaRef,
    SectionNode,
    TableBlock,
    TemplateFormatComparison,
)
from backend.schemas import (  # noqa: E402
    ChecklistItem,
    DocumentSummary,
    MatchedSectionRef,
    OverallScoringDimension,
    ReportAssemblerResponsePayload,
    ScoringCriterionItem,
    ScoringPlan,
    TextWorkerResponsePayload,
    VisionWorkerResponsePayload,
    has_mandatory_clause_marker,
    normalize_category,
    normalize_compliance_status,
    normalize_risk_level,
    normalize_verdict,
    normalize_vision_downgrade,
)


def _make_response_ast(
    sections: list[SectionNode],
    *,
    det_findings: list[DeterministicFinding] | None = None,
    template_comparisons: list[TemplateFormatComparison] | None = None,
    embedded_spreadsheets: list[EmbeddedSpreadsheet] | None = None,
    cover_lines: list[str] | None = None,
    media_index: dict[str, MediaRef] | None = None,
) -> DocumentAST:
    return DocumentAST(
        doc_id="resp_syn",
        filename="synthetic_response.docx",
        source_path="/tmp/synthetic_response.docx",
        file_type="docx",
        doc_role="response",
        total_pages=20,
        sections=sections,
        deterministic_findings=det_findings or [],
        template_comparisons=template_comparisons or [],
        embedded_spreadsheets=embedded_spreadsheets or [],
        cover_lines=cover_lines or [],
        media_index=media_index or {},
    )


def _make_tender_ast(
    sections: list[SectionNode],
    *,
    detected_lots: list[str] | None = None,
    embedded_spreadsheets: list[EmbeddedSpreadsheet] | None = None,
) -> DocumentAST:
    return DocumentAST(
        doc_id="tender_syn",
        filename="synthetic_tender.docx",
        source_path="/tmp/synthetic_tender.docx",
        file_type="docx",
        doc_role="tender",
        total_pages=30,
        detected_lots=detected_lots or [],
        sections=sections,
        embedded_spreadsheets=embedded_spreadsheets or [],
    )


# ---------------------------------------------------------------------------
# 1. Gateway: JSON extraction, truncation salvage, retry, errors, telemetry
# ---------------------------------------------------------------------------


def test_extract_json_payload_edge_cases() -> None:
    # Orphan </think> tag + multiple code fences (should pick the real JSON object)
    raw = (
        "internal chain of thought mentioning {not json}\n</think>\n"
        "Example snippet:\n```json\n{\"hint\": 1}\n```\n"
        "Final answer:\n```json\n"
        "{\"compliance_status\": \"passed\", \"matched_section_ids\": [\"sec_0001\",], \"conclusion\": \"已完整响应\"}\n"
        "```"
    )
    parsed = extract_json_payload(raw)
    assert parsed["compliance_status"] == "passed"
    assert parsed["matched_section_ids"] == ["sec_0001"]

    # Prose with stray braces around the real JSON object
    prose = '说明：占位符如 {公司名} 应替换。\n{"overall_verdict": "high_risk", "readiness_score": 55,}\n注：{仅供参考}'
    parsed2 = extract_json_payload(prose)
    assert parsed2["overall_verdict"] == "high_risk"
    assert parsed2["readiness_score"] == 55


def test_repair_truncated_json_salvages_complete_items() -> None:
    truncated = (
        '<think>planning...</think>\n```json\n'
        '{"target_lot": "C", "plan_intro": "已锁定C标段", "items": ['
        '{"category": "qualification", "title": "营业执照", "risk_level": "fatal"},'
        '{"category": "procurement_req", "title": "★国密SM4", "risk_level": "fatal"},'
        '{"category": "technical_scoring", "title": "未写完的条款'
    )
    salvaged = repair_truncated_json(truncated)
    assert salvaged is not None
    assert salvaged["target_lot"] == "C"
    assert len(salvaged["items"]) == 2
    assert salvaged["items"][1]["title"] == "★国密SM4"

    # Completely unrecoverable text returns None
    assert repair_truncated_json("not json at all") is None


@pytest.mark.asyncio
async def test_gateway_truncation_salvage_and_unusable_fragment_no_retry() -> None:
    init_db()
    orig = get_settings()
    try:
        cfg = orig.model_copy(deep=True)
        cfg.providers[0].api_key = "sk-test-trunc"
        cfg.routes["master"].provider_id = cfg.providers[0].id
        cfg.routes["master"].model = "qwen-plus"
        save_settings(cfg)
        proj = create_project("截断抢救测试")

        # 1a. Truncated planner output with 2 complete items -> salvaged with _truncated=True (no retry!)
        trunc_planner = types.SimpleNamespace(
            choices=[
                types.SimpleNamespace(
                    finish_reason="length",
                    message=types.SimpleNamespace(
                        content='{"target_lot":"C","items":[{"title":"营业执照","risk_level":"fatal"},{"title":"★国密'
                    ),
                )
            ],
            usage=types.SimpleNamespace(prompt_tokens=1000, completion_tokens=400),
        )
        mock_create = AsyncMock(return_value=trunc_planner)
        with patch(
            "backend.llm.gateway.AsyncOpenAI",
            return_value=types.SimpleNamespace(
                chat=types.SimpleNamespace(completions=types.SimpleNamespace(create=mock_create))
            ),
        ):
            parsed, _, _ = await LLM_GATEWAY.chat_json(
                project_id=proj.id,
                role="master",
                system_prompt="sys",
                user_prompt="usr",
                max_tokens=4096,
            )
        assert mock_create.call_count == 1
        assert parsed["_truncated"] is True
        assert len(parsed["items"]) == 1

        # 1b. Truncated output missing required_keys -> NonRetryableLLMError without retry
        trunc_worker = types.SimpleNamespace(
            choices=[
                types.SimpleNamespace(
                    finish_reason="length",
                    message=types.SimpleNamespace(
                        content='{"compliance_status":"passed","matched_section_ids":["sec_0001"],"conclu'
                    ),
                )
            ],
            usage=types.SimpleNamespace(prompt_tokens=500, completion_tokens=300),
        )
        mock_create2 = AsyncMock(return_value=trunc_worker)
        with patch(
            "backend.llm.gateway.AsyncOpenAI",
            return_value=types.SimpleNamespace(
                chat=types.SimpleNamespace(completions=types.SimpleNamespace(create=mock_create2))
            ),
        ):
            with pytest.raises(NonRetryableLLMError):
                await LLM_GATEWAY.chat_json(
                    project_id=proj.id,
                    role="master",
                    system_prompt="sys",
                    user_prompt="usr",
                    required_keys=("compliance_status", "conclusion"),
                )
        assert mock_create2.call_count == 1
    finally:
        save_settings(orig)


@pytest.mark.asyncio
async def test_gateway_json_repair_retry_auth_failfast_and_telemetry() -> None:
    init_db()
    orig = get_settings()
    try:
        cfg = orig.model_copy(deep=True)
        cfg.providers[0].api_key = "sk-test-retry"
        cfg.routes["text_worker"].provider_id = cfg.providers[0].id
        cfg.routes["text_worker"].model = "qwen-plus"
        save_settings(cfg)
        proj = create_project("网关重试与遥测测试")

        # 1. Malformed JSON on attempt 1 -> sends repair message on attempt 2 and succeeds; temperature defaults to 0.0
        seen_calls: list[dict[str, Any]] = []

        async def flaky_json(**kwargs: Any) -> Any:
            seen_calls.append(dict(kwargs))
            if len(seen_calls) == 1:
                return types.SimpleNamespace(
                    choices=[types.SimpleNamespace(finish_reason="stop", message=types.SimpleNamespace(content="抱歉，这是纯文本回复"))],
                    usage=types.SimpleNamespace(prompt_tokens=200, completion_tokens=0),  # partial missing completion_tokens
                )
            return types.SimpleNamespace(
                choices=[
                    types.SimpleNamespace(
                        finish_reason="stop",
                        message=types.SimpleNamespace(content='{"compliance_status": "passed", "conclusion": "ok"}'),
                    )
                ],
                usage=types.SimpleNamespace(prompt_tokens=250, completion_tokens=40),
            )

        with (
            patch.object(LLM_GATEWAY, "_RETRY_DELAYS", (0.0, 0.0)),
            patch(
                "backend.llm.gateway.AsyncOpenAI",
                return_value=types.SimpleNamespace(
                    chat=types.SimpleNamespace(completions=types.SimpleNamespace(create=AsyncMock(side_effect=flaky_json)))
                ),
            ),
        ):
            parsed, _, _ = await LLM_GATEWAY.chat_json(
                project_id=proj.id,
                role="text_worker",
                system_prompt="sys",
                user_prompt="检查条款",
                required_keys=("compliance_status", "conclusion"),
            )

        assert parsed["compliance_status"] == "passed"
        assert len(seen_calls) == 2
        assert seen_calls[0]["temperature"] == 0.0
        # Repair turn includes previous bad output + correction instruction
        assert len(seen_calls[1]["messages"]) == 4
        assert "合法的 JSON" in seen_calls[1]["messages"][-1]["content"]

        # Token telemetry recorded BOTH attempts and estimated missing completion_tokens on attempt 1
        pt, ct, _, _ = aggregate_project_tokens(proj.id)
        assert pt == 450
        assert ct >= 70  # >= 30 (fallback estimate for attempt 1) + 40 (attempt 2)

        # 2. AuthenticationError fails fast without retrying
        auth_err = AuthenticationError(
            "Invalid API key",
            response=httpx.Response(401, request=httpx.Request("POST", "https://api.example.com/v1/chat/completions")),
            body=None,
        )
        mock_auth = AsyncMock(side_effect=auth_err)
        with (
            patch.object(LLM_GATEWAY, "_RETRY_DELAYS", (0.0, 0.0)),
            patch(
                "backend.llm.gateway.AsyncOpenAI",
                return_value=types.SimpleNamespace(
                    chat=types.SimpleNamespace(completions=types.SimpleNamespace(create=mock_auth))
                ),
            ),
        ):
            with pytest.raises(NonRetryableLLMError):
                await LLM_GATEWAY.chat_json(
                    project_id=proj.id,
                    role="text_worker",
                    system_prompt="sys",
                    user_prompt="usr",
                )
        assert mock_auth.call_count == 1

        # 3. RateLimitError retries and recovers
        rl_err = RateLimitError(
            "429 rate limited",
            response=httpx.Response(
                429,
                headers={"retry-after": "0"},
                request=httpx.Request("POST", "https://api.example.com/v1/chat/completions"),
            ),
            body=None,
        )
        ok_resp = types.SimpleNamespace(
            choices=[types.SimpleNamespace(finish_reason="stop", message=types.SimpleNamespace(content='{"ok": true}'))],
            usage=types.SimpleNamespace(prompt_tokens=50, completion_tokens=10),
        )
        mock_rl = AsyncMock(side_effect=[rl_err, ok_resp])
        with (
            patch.object(LLM_GATEWAY, "_RETRY_DELAYS", (0.0, 0.0)),
            patch(
                "backend.llm.gateway.AsyncOpenAI",
                return_value=types.SimpleNamespace(
                    chat=types.SimpleNamespace(completions=types.SimpleNamespace(create=mock_rl))
                ),
            ),
        ):
            res_ok, _, _ = await LLM_GATEWAY.chat_json(
                project_id=proj.id,
                role="text_worker",
                system_prompt="sys",
                user_prompt="usr",
            )
        assert res_ok == {"ok": True}
        assert mock_rl.call_count == 2
    finally:
        save_settings(orig)


@pytest.mark.asyncio
async def test_recheck_eta_excludes_already_completed_items() -> None:
    init_db()
    proj = create_project("复检ETA测试")
    # Simulate recheck where 40/45 items were already completed prior to this run
    EVENT_BUS.mark_run_started(proj.id, base_completed=40)
    # Backdate start time by 10 seconds so 1 completed item in this run = 0.1 items/sec -> ~40s remaining
    EVENT_BUS._run_start_ts[proj.id] -= 10.0
    snap = await EVENT_BUS.sync_and_broadcast_telemetry(
        proj.id,
        stage="inspecting",
        stage_label="核查评分 41/45",
        completed_items=41,
        total_items=45,
    )
    assert snap.eta_seconds is not None
    # With base_completed=40, remaining=4 at 0.1/s => ~40s (NOT 2s from 41/10s!)
    assert 25 <= snap.eta_seconds <= 55

    # Token estimation differentiates CJK vs ASCII
    assert estimate_text_tokens("招投标实质性条款核查" * 10) > estimate_text_tokens("abcdefghij" * 10)


# ---------------------------------------------------------------------------
# 2. Schema normalization helpers
# ---------------------------------------------------------------------------


def test_schema_normalizers_and_mandatory_marker_detection() -> None:
    assert normalize_compliance_status("已响应") == ("passed", True)
    assert normalize_compliance_status("Compliant") == ("passed", True)
    assert normalize_compliance_status("部分满足") == ("partial", True)
    assert normalize_compliance_status("负偏离") == ("missing", True)
    assert normalize_compliance_status("未满足") == ("missing", True)
    assert normalize_compliance_status("不通过") == ("missing", True)
    assert normalize_compliance_status("not passed") == ("missing", True)
    assert normalize_compliance_status("partially passed") == ("partial", True)
    assert normalize_compliance_status("???") == ("partial", False)

    assert normalize_category("资格审查") == "qualification"
    assert normalize_category("商务资信") == "commercial_scoring"
    assert normalize_category("形式红线") == "format_redline"

    assert normalize_verdict("不可封标") == ("high_risk", True)
    assert normalize_verdict("暂不可封标") == ("high_risk", True)
    assert normalize_verdict("不具备封标条件") == ("high_risk", True)
    assert normalize_verdict("not ready") == ("high_risk", True)
    assert normalize_verdict("整改后可封标") == ("needs_fix", True)
    assert normalize_verdict("可封标") == ("ready", True)

    # ★ substantive clause always promoted to fatal even if model returned "minor"
    assert normalize_risk_level("minor", "★系统必须支持国密SM4算法") == "fatal"
    # Meta-definition sentences (quoted OR unquoted) explaining ★/▲ are NOT actual clauses
    assert has_mandatory_clause_marker("经磋商小组认定与磋商采购文件中标注“★”的技术指标发生实质性偏离的视为无效") == (False, False)
    assert has_mandatory_clause_marker("注：★为实质性条款，负偏离将导致投标无效；▲表示重要指标") == (False, False)
    assert has_mandatory_clause_marker("★3.1 必须提供三年7×24小时原厂质保服务") == (True, False)
    assert has_mandatory_clause_marker("▲4.2 建议支持分布式集群水平扩展") == (False, True)

    # Vision match=False forces downgrade even when downgrade_to="keep"
    assert normalize_vision_downgrade("keep", vision_match=False) == "partial"
    assert VisionWorkerResponsePayload.from_raw({"vision_match": False, "downgrade_to": "keep"}).downgrade_to == "partial"

    # Vacuous worker payload rejected
    with pytest.raises(ValueError):
        TextWorkerResponsePayload.from_raw({})

    rep_p = ReportAssemblerResponsePayload.from_raw({"overall_verdict": "高风险", "readiness_score": 130})
    assert rep_p.overall_verdict == "high_risk"
    assert rep_p.readiness_score == 100


# ---------------------------------------------------------------------------
# 3. Post-hoc verbatim quote verification & worker engine accuracy
# ---------------------------------------------------------------------------


def test_post_hoc_quote_verification_catches_hallucinations_and_relocates() -> None:
    sec1 = SectionNode(
        section_id="sec_0001",
        order_index=0,
        title="技术架构方案",
        breadcrumb="第一章 > 技术架构方案",
        page_start=5,
        page_end=6,
        paragraphs=[
            "我方平台实测吞吐量支持 500 TPS 并发处理，采用双活高可用部署架构，系统可用性达到 99.9%。",
            "核心数据落盘加密全面支持国密 SM4 与 SM2 算法。",
        ],
    )
    sec2 = SectionNode(
        section_id="sec_0002",
        order_index=1,
        title="售后服务承诺",
        breadcrumb="第二章 > 售后服务承诺",
        page_start=12,
        page_end=12,
        paragraphs=["我方承诺提供三年 7×24 小时免费原厂维保服务，30 分钟内电话响应。"],
    )
    sec_img = SectionNode(
        section_id="sec_0003",
        order_index=2,
        title="营业执照扫描件",
        breadcrumb="第三章 > 营业执照扫描件",
        page_start=18,
        page_end=18,
        paragraphs=[],
        media_ids=["img_0001"],
    )
    ast = _make_response_ast([sec1, sec2, sec_img])
    ref1 = MatchedSectionRef(section_id="sec_0001", breadcrumb=sec1.breadcrumb, page_label=sec1.page_label)
    ref_img = MatchedSectionRef(section_id="sec_0003", breadcrumb=sec_img.breadcrumb, page_label=sec_img.page_label)

    # A. Genuine verbatim quote (even with ellipsis) passes verification
    ok_res = verify_worker_quotes(
        compliance_status="passed",
        verbatim_quotes=["我方平台实测吞吐量支持 500 TPS...支持国密 SM4 与 SM2 算法"],
        evidence_excerpt="支持 500 TPS 与国密 SM4",
        matched_sections=[ref1],
        candidate_sections=[sec1],
        response_ast=ast,
    )
    assert ok_res.verified is True
    assert ok_res.should_downgrade is False

    # B. Fabricated / altered number (1500 TPS instead of 500 TPS, 99.99% instead of 99.9%) -> CAUGHT & downgraded
    bad_num = verify_worker_quotes(
        compliance_status="passed",
        verbatim_quotes=["我方平台实测吞吐量支持 1500 TPS 并发处理，可用性达到 99.99%"],
        evidence_excerpt="支持 1500 TPS 与 99.99% 可用性",
        matched_sections=[ref1],
        candidate_sections=[sec1],
        response_ast=ast,
    )
    assert bad_num.verified is False
    assert bad_num.should_downgrade is True

    # C. Hallucinated quote without verbatim_quotes (legacy evidence_excerpt with fake ISO27001 / numbers) -> CAUGHT
    bad_excerpt = verify_worker_quotes(
        compliance_status="passed",
        verbatim_quotes=[],
        evidence_excerpt="已通过 ISO27001 与 CMMI5 认证，并承诺 5年 驻场运维",
        matched_sections=[ref1],
        candidate_sections=[sec1],
        response_ast=ast,
    )
    assert bad_excerpt.verified is False
    assert bad_excerpt.should_downgrade is True

    # C2. Substring-number attack: source has "500 TPS", excerpt alters to "50 TPS" (50 is substring of 500!)
    sub_num = verify_worker_quotes(
        compliance_status="passed",
        verbatim_quotes=[],
        evidence_excerpt="我方平台实测吞吐量支持 50 TPS",
        matched_sections=[ref1],
        candidate_sections=[sec1],
        response_ast=ast,
    )
    assert sub_num.verified is False
    assert sub_num.should_downgrade is True

    # C3. Citation metadata (P12, 第12页, sec_0001, tbl_0001) in evidence_excerpt must NOT false-positive!
    meta_ok = verify_worker_quotes(
        compliance_status="passed",
        verbatim_quotes=[],
        evidence_excerpt="见 P5 第5页 sec_0001 表格 tbl_0001，已明确支持 500 TPS 双活高可用部署架构",
        matched_sections=[ref1],
        candidate_sections=[sec1],
        response_ast=ast,
    )
    assert meta_ok.verified is True
    assert meta_ok.should_downgrade is False

    # D. Quote actually lives in sec_0002 while LLM cited sec_0001 -> verified AND sec_0002 auto-relocated!
    reloc = verify_worker_quotes(
        compliance_status="passed",
        verbatim_quotes=["我方承诺提供三年 7×24 小时免费原厂维保服务"],
        evidence_excerpt="提供三年7x24原厂维保",
        matched_sections=[ref1],
        candidate_sections=[sec1],
        response_ast=ast,
    )
    assert reloc.verified is True
    assert reloc.should_downgrade is False
    assert any(r.section_id == "sec_0002" for r in reloc.relocated_sections)

    # E. Image-only certificate section with media_ids is NOT falsely downgraded for empty verbatim_quotes
    img_res = verify_worker_quotes(
        compliance_status="passed",
        verbatim_quotes=[],
        evidence_excerpt="已附营业执照扫描件",
        matched_sections=[ref_img],
        candidate_sections=[sec_img],
        response_ast=ast,
        requires_vision=True,
        collected_media_ids=["img_0001"],
        vision_verified=True,
    )
    assert img_res.verified is True
    assert img_res.should_downgrade is False


@pytest.mark.asyncio
async def test_worker_downgrades_unverified_quote_retries_bad_schema_and_enforces_guards(tmp_path: Path) -> None:
    init_db()
    proj = create_project("Worker精度测试")

    sec1 = SectionNode(
        section_id="sec_0001",
        order_index=0,
        title="性能指标响应",
        breadcrumb="第一章 > 性能指标响应",
        page_start=3,
        page_end=3,
        paragraphs=["本方案支持单节点 200 TPS 处理能力，支持常规 HTTP 协议。"],
    )
    sec2 = SectionNode(
        section_id="sec_0002",
        order_index=1,
        title="营业执照副本",
        breadcrumb="第二章 > 营业执照副本",
        page_start=8,
        page_end=8,
        paragraphs=["企业法人营业执照副本扫描件如下："],
        media_ids=["img_lic"],
    )
    sec3 = SectionNode(
        section_id="sec_0003",
        order_index=2,
        title="响应函",
        breadcrumb="第三章 > 响应函",
        page_start=2,
        page_end=2,
        paragraphs=["致：某其他错误银行股份有限公司，我方完全响应贵行要求。"],
    )
    wrong_entity = DeterministicFinding(
        finding_id="DET-001",
        rule_type="wrong_entity_or_lot",
        severity="fatal",
        title="疑似串标/抬头采购人名称错误",
        detail="出现非本项目采购人名称",
        section_id="sec_0003",
        breadcrumb=sec3.breadcrumb,
        page_hint="P2",
    )
    ast = _make_response_ast([sec1, sec2, sec3], det_findings=[wrong_entity])
    retriever = SectionRetriever(ast)
    det_by_sec = {"sec_0003": [wrong_entity]}

    # 1. Worker claims passed with hallucinated quote + first attempt returns empty `{}` (tests repair retry!)
    item_halluc = ChecklistItem(
        item_id="CHK-001",
        order_index=0,
        category="procurement_req",
        title="★高并发性能指标",
        requirement_text="★系统吞吐量须不低于 1000 TPS",
        risk_level="fatal",
        is_mandatory=True,
        search_keywords=["TPS", "性能"],
    )
    save_checklist(proj.id, [item_halluc])
    attempts = [0]

    async def mock_halluc_chat(**kwargs: Any) -> tuple[dict[str, Any], str, int]:
        attempts[0] += 1
        if attempts[0] == 1:
            return ({}, "mock-text", 20)  # invalid schema -> triggers repair retry!
        return (
            {
                "compliance_status": "passed",
                "matched_section_ids": ["sec_0001"],
                "verbatim_quotes": ["本方案支持 1500 TPS 超高并发处理能力"],  # fabricated!
                "evidence_excerpt": "支持 1500 TPS",
                "conclusion": "性能完全达标。",
                "remediation": "",
            },
            "mock-text",
            30,
        )

    with patch("backend.agents.worker_engine.LLM_GATEWAY.chat_json", new=AsyncMock(side_effect=mock_halluc_chat)):
        res1 = await _inspect_single_item(proj.id, item_halluc, ast, retriever, "sec_0001 性能指标响应", det_by_sec)

    assert attempts[0] == 2  # retried once on empty schema
    assert res1.compliance_status == "partial"  # auto-downgraded from passed!
    assert res1.quote_verified is False
    assert "【原文引用未核实】" in res1.conclusion
    assert res1.remediation != ""

    # 2. Vision worker monotonic downgrade: text returned partial, vision returns missing -> escalated to missing
    fake_jpg = tmp_path / "lic.jpg"
    fake_jpg.write_bytes(b"\xff\xd8\xff\xe0dummy")
    item_vis = ChecklistItem(
        item_id="CHK-002",
        order_index=1,
        category="qualification",
        title="营业执照核验",
        requirement_text="提供有效营业执照扫描件",
        risk_level="fatal",
        requires_vision=True,
        search_keywords=["营业执照"],
    )

    async def mock_vision_chat(role: str, **_kwargs: Any) -> tuple[dict[str, Any], str, int]:
        if role == "text_worker":
            return (
                {
                    "compliance_status": "partial",
                    "matched_section_ids": ["sec_0002"],
                    "verbatim_quotes": ["企业法人营业执照副本扫描件如下"],
                    "evidence_excerpt": "营业执照章节含1张图",
                    "conclusion": "已定位营业执照章节，待核验图面。",
                    "remediation": "",
                },
                "mock-text",
                25,
            )
        return (
            {
                "vision_match": False,
                "downgrade_to": "missing",
                "vision_note": "图面为空白占位图，未见任何营业执照信息。",
            },
            "mock-vl",
            40,
        )

    with (
        patch("backend.agents.worker_engine.LLM_GATEWAY.has_configured_key", return_value=True),
        patch("backend.agents.worker_engine.extract_media_jpeg", return_value=fake_jpg),
        patch("backend.agents.worker_engine.LLM_GATEWAY.chat_json", new=AsyncMock(side_effect=mock_vision_chat)),
    ):
        res2 = await _inspect_single_item(proj.id, item_vis, ast, retriever, "sec_0002 营业执照", det_by_sec)

    assert res2.vision_verified is True
    assert res2.compliance_status == "missing"  # escalated partial -> missing!

    # 3. Deterministic wrong_entity_or_lot fatal guard blocks false "passed"
    item_ent = ChecklistItem(
        item_id="CHK-003",
        order_index=2,
        category="format_redline",
        title="响应函抬头检查",
        requirement_text="响应函抬头须正确填写本项目采购人名称",
        risk_level="fatal",
        search_keywords=["响应函"],
    )

    async def mock_entity_chat(**_kwargs: Any) -> tuple[dict[str, Any], str, int]:
        return (
            {
                "compliance_status": "passed",
                "matched_section_ids": ["sec_0003"],
                "verbatim_quotes": ["我方完全响应贵行要求"],
                "evidence_excerpt": "已提供响应函",
                "conclusion": "响应函完整。",
                "remediation": "",
            },
            "mock-text",
            20,
        )

    with patch("backend.agents.worker_engine.LLM_GATEWAY.chat_json", new=AsyncMock(side_effect=mock_entity_chat)):
        res3 = await _inspect_single_item(proj.id, item_ent, ast, retriever, "sec_0003 响应函", det_by_sec)

    assert res3.compliance_status == "partial"
    assert "确定性红线" in res3.verification_note

    # 4. Relocated section fatal guard: LLM cites clean sec_0001, but verbatim quote lives in sec_0003 (which has fatal wrong_entity_or_lot!)
    item_reloc_fatal = ChecklistItem(
        item_id="CHK-004",
        order_index=3,
        category="format_redline",
        title="采购人响应承诺",
        requirement_text="承诺响应采购人全部要求",
        risk_level="fatal",
        search_keywords=["响应"],
    )

    async def mock_reloc_fatal_chat(**_kwargs: Any) -> tuple[dict[str, Any], str, int]:
        return (
            {
                "compliance_status": "passed",
                "matched_section_ids": ["sec_0001"],
                "verbatim_quotes": ["致：某其他错误银行股份有限公司，我方完全响应贵行要求"],
                "evidence_excerpt": "我方完全响应贵行要求",
                "conclusion": "已承诺响应。",
                "remediation": "",
            },
            "mock-text",
            20,
        )

    with patch("backend.agents.worker_engine.LLM_GATEWAY.chat_json", new=AsyncMock(side_effect=mock_reloc_fatal_chat)):
        res4 = await _inspect_single_item(proj.id, item_reloc_fatal, ast, retriever, "sec_0001 性能", det_by_sec)

    assert any(m.section_id == "sec_0003" for m in res4.matched_sections)
    assert res4.compliance_status == "partial"
    assert "确定性红线" in res4.verification_note


def test_format_candidate_sections_balanced_and_marks_truncation() -> None:
    secs = [
        SectionNode(
            section_id=f"sec_{i:04d}",
            order_index=i,
            title=f"候选章节{i}",
            breadcrumb=f"第{i}章 > 候选章节{i}",
            page_start=i + 1,
            paragraphs=[f"章节{i}正文内容：" + ("测试文本内容" * 800)],
        )
        for i in range(6)
    ]
    formatted = _format_candidate_sections(secs, {}, total_budget=10000)
    # Every candidate section is represented (later candidates are not completely dropped)
    for i in range(6):
        assert f"sec_{i:04d}" in formatted
    assert "已截断" in formatted


@pytest.mark.asyncio
async def test_worker_workflow_isolates_per_item_timeout() -> None:
    init_db()
    proj = create_project("并发超时隔离测试")
    tender_ast = _make_tender_ast(
        [SectionNode(section_id="t1", order_index=0, title="需求", breadcrumb="需求", paragraphs=["要求A", "要求B"])]
    )
    resp_ast = _make_response_ast(
        [SectionNode(section_id="sec_0001", order_index=0, title="响应", breadcrumb="响应", paragraphs=["完整支持要求A与要求B"])]
    )
    update_project_fields(
        proj.id,
        tender_doc_json=DocumentSummary(
            doc_id="t1", filename="t.docx", file_type="docx", doc_role="tender",
            file_size_bytes=100, total_pages=1, total_chars=10, total_tables=0, total_images=0,
            metadata={"source_path": "/tmp/t.docx"},
        ).model_dump_json(),
        response_doc_json=DocumentSummary(
            doc_id="r1", filename="r.docx", file_type="docx", doc_role="response",
            file_size_bytes=100, total_pages=1, total_chars=10, total_tables=0, total_images=0,
            metadata={"source_path": "/tmp/r.docx"},
        ).model_dump_json(),
    )
    save_checklist(
        proj.id,
        [
            ChecklistItem(item_id="CHK-001", order_index=0, title="快速项", requirement_text="要求A", risk_level="score_loss"),
            ChecklistItem(item_id="CHK-002", order_index=1, title="卡死超时项", requirement_text="要求B", risk_level="score_loss"),
        ],
    )
    save_scoring_plan(
        proj.id,
        ScoringPlan(
            source="industry_convention",
            scoring_mode="direct_points",
            total_max_score=100.0,
            technical_max_score=100.0,
            overall_dimensions=[
                OverallScoringDimension(
                    dim_id="DIM-TECH", name="技术评分", dim_type="technical",
                    raw_max_score=100.0, weight=1.0, weighted_max_score=100.0, linked_table="technical",
                )
            ],
            criteria=[
                ScoringCriterionItem(criterion_id="SC-1", order_index=0, title="快速评分项", max_score=50.0),
                ScoringCriterionItem(criterion_id="SC-2", order_index=1, title="超时评分项", max_score=50.0),
            ],
        ),
    )

    async def slow_on_second(role: str, user_prompt: str, **_kwargs: Any) -> tuple[dict[str, Any], str, int]:
        if role == "text_worker" and "卡死超时项" in user_prompt:
            await asyncio.sleep(5.0)
        return (
            {
                "compliance_status": "passed",
                "matched_section_ids": ["sec_0001"],
                "verbatim_quotes": ["完整支持要求A与要求B"],
                "evidence_excerpt": "完整支持要求A与要求B",
                "conclusion": "已响应。",
                "remediation": "",
            },
            "mock-text",
            10,
        )

    async def mock_score_criterion(project_id: str, criterion: ScoringCriterionItem, **_kwargs: Any) -> ScoringCriterionItem:
        if criterion.criterion_id == "SC-2":
            await asyncio.sleep(5.0)
        criterion.score_status = "scored"
        criterion.awarded_score = 45.0
        update_scoring_criterion(project_id, criterion)
        return criterion

    def fake_parse(path: Any, role: str, *_args: Any, **_kwargs: Any) -> DocumentAST:
        return tender_ast if role == "tender" else resp_ast

    with (
        patch("backend.agents.worker_engine.WORKER_ITEM_TIMEOUT_SEC", 0.12),
        patch("backend.agents.worker_engine.parse_and_cache_document", side_effect=fake_parse),
        patch("backend.agents.worker_engine.LLM_GATEWAY.chat_json", new=AsyncMock(side_effect=slow_on_second)),
        patch("backend.agents.worker_engine.score_single_criterion", side_effect=mock_score_criterion),
        patch("backend.agents.report_agent.LLM_GATEWAY.has_configured_key", return_value=False),
    ):
        await execute_inspection_workflow(proj.id, recheck_only=False)

    done = get_project(proj.id)
    assert done is not None and done.stage == "completed"
    by_id = {it.item_id: it for it in done.checklist}
    assert by_id["CHK-001"].run_status == "completed"
    assert by_id["CHK-001"].compliance_status == "passed"
    assert by_id["CHK-002"].run_status == "failed"
    assert "超时" in by_id["CHK-002"].conclusion
    # Atomic update_scoring_criterion on SC-2 timeout MUST NOT overwrite SC-1's concurrent scored result!
    assert done.scoring_plan is not None
    sc_by_id = {c.criterion_id: c for c in done.scoring_plan.criteria}
    assert sc_by_id["SC-1"].score_status == "scored" and sc_by_id["SC-1"].awarded_score == 45.0
    assert sc_by_id["SC-2"].score_status == "failed" and "超时" in sc_by_id["SC-2"].rationale
    assert done.report is not None
    assert done.report.overall_verdict == "needs_fix"


# ---------------------------------------------------------------------------
# 4. Mandatory ★/▲ clause coverage & planner deduplication
# ---------------------------------------------------------------------------


def test_mandatory_clause_extraction_coverage_and_deduplication() -> None:
    xls = EmbeddedSpreadsheet(
        attachment_id="xls_1",
        filename="C标段技术指标.xlsx",
        sheets=[
            EmbeddedSpreadsheetSheet(
                sheet_name="指标清单",
                header_row_idx=0,
                headers=["序号", "级别", "指标内容"],
                rows=[
                    ["序号", "级别", "指标内容"],
                    ["1", "▲", "支持每秒 2000 次向量检索并输出命中溯源"],
                ],
            )
        ],
    )
    tender_ast = _make_tender_ast(
        detected_lots=["A标段（反洗钱）", "C标段（风控助手）"],
        embedded_spreadsheets=[xls],
        sections=[
            SectionNode(
                section_id="t_meta",
                order_index=0,
                title="无效标说明",
                breadcrumb="第一章 > 无效标说明",
                page_start=5,
                paragraphs=["凡与磋商采购文件中标注“★”的技术指标发生实质性偏离的，响应文件无效。"],
            ),
            SectionNode(
                section_id="t_lot_a",
                order_index=1,
                title="A标段需求",
                breadcrumb="第三章 > A标段需求",
                page_start=10,
                paragraphs=["★A标段反洗钱模型须支持SWIFT报文解析。"],
            ),
            SectionNode(
                section_id="t_lot_c",
                order_index=2,
                title="C标段核心需求",
                breadcrumb="第三章 > C标段核心需求",
                page_start=20,
                paragraphs=[
                    "★1. 系统必须支持国密SM4数据加密与私有化部署，不得调用公网API。",
                    "★2. 须具备有效的ISO27001信息安全管理体系认证证书扫描件。",
                ],
                tables=[
                    TableBlock(
                        table_id="tbl_c",
                        headers=["序号", "★/▲标识", "需求描述"],
                        rows=[
                            ["序号", "★/▲标识", "需求描述"],
                            ["1", "★", "核心数据库须兼容达梦DM8及国产麒麟操作系统"],
                        ],
                    ),
                    TableBlock(
                        table_id="tbl_hdr_star",
                        headers=["序号", "★分项名称", "单价"],
                        rows=[
                            ["序号", "★分项名称", "单价"],
                            ["1", "软件许可", "10000"],
                        ],
                    ),
                ],
                embedded_spreadsheets=["xls_1"],
            ),
            SectionNode(
                section_id="t_ch5",
                order_index=3,
                title="合同条款",
                breadcrumb="第五章 合同文本 > 通用条款",
                page_start=50,
                paragraphs=["★合同违约金按日千分之五计算。"],
            ),
        ],
    )

    clauses = extract_mandatory_clauses(tender_ast, target_lot="C")
    req_joined = "\n".join(c["requirement_text"] for c in clauses)
    # Must capture all 3 ★ + 1 ▲ in C标段 (paragraphs, Word table, embedded Excel)
    assert len(clauses) == 4
    assert "国密SM4" in req_joined
    assert "ISO27001" in req_joined
    assert "达梦DM8" in req_joined
    assert "向量检索" in req_joined
    # Must EXCLUDE meta-legend sentence, table header rows containing ★/▲, non-target lot A标段, and Chapter 5
    assert "SWIFT" not in req_joined
    assert "违约金" not in req_joined
    assert "发生实质性偏离" not in req_joined
    assert "★/▲标识" not in req_joined
    assert "★分项名称" not in req_joined

    # Planner emitted duplicates AND downgraded ISO27001 to minor AND completely omitted SM4/DM8/向量检索
    planner_items = [
        ChecklistItem(
            item_id="CHK-001",
            order_index=0,
            category="qualification",
            title="营业执照副本核验",
            requirement_text="提供有效企业法人营业执照副本复印件",
            tender_source="公告六",
            risk_level="score_loss",
            requires_vision=False,
            search_keywords=["营业执照"],
        ),
        ChecklistItem(
            item_id="CHK-002",
            order_index=1,
            category="qualification",
            title="营业执照副本核验",
            requirement_text="提供有效企业法人营业执照副本复印件并加盖公章",
            tender_source="第四章格式一",
            risk_level="fatal",
            requires_vision=True,
            search_keywords=["三证合一"],
        ),
        ChecklistItem(
            item_id="CHK-003",
            order_index=2,
            category="qualification",
            title="ISO27001信息安全管理体系认证",
            requirement_text="须具备有效的ISO27001信息安全管理体系认证证书扫描件",
            risk_level="minor",  # erroneously downgraded by LLM!
            requires_vision=True,
            search_keywords=["ISO27001"],
        ),
    ]

    deduped = _deduplicate_checklist_items(planner_items)
    assert len(deduped) == 2
    lic_item = next(it for it in deduped if "营业执照" in it.title)
    assert lic_item.risk_level == "fatal"
    assert lic_item.requires_vision is True
    assert "公告六" in lic_item.tender_source and "第四章格式一" in lic_item.tender_source
    assert set(lic_item.search_keywords) >= {"营业执照", "三证合一"}

    covered = _ensure_mandatory_clause_coverage(deduped, tender_ast, target_lot="C")
    # ISO27001 was covered -> elevated to fatal & marked mandatory
    iso_item = next(it for it in covered if "ISO27001" in it.title)
    assert iso_item.risk_level == "fatal"
    assert iso_item.is_mandatory is True
    # Omitted ★ SM4, ★ DM8, and ▲ 向量检索 were auto-injected!
    titles_and_reqs = " | ".join(f"{it.title}:{it.requirement_text}" for it in covered)
    assert "国密SM4" in titles_and_reqs
    assert "达梦DM8" in titles_and_reqs
    assert "向量检索" in titles_and_reqs
    sm4_item = next(it for it in covered if "SM4" in it.requirement_text)
    assert sm4_item.risk_level == "fatal" and sm4_item.is_mandatory is True
    vec_item = next(it for it in covered if "向量检索" in it.requirement_text)
    assert vec_item.risk_level == "score_loss" and vec_item.is_mandatory is True

    # Distinct technical code guard: ISO20000 item must NOT falsely satisfy ★ISO27001 coverage
    wrong_iso_only = [
        ChecklistItem(
            item_id="CHK-001",
            order_index=0,
            category="qualification",
            title="ISO20000信息安全管理体系认证",
            requirement_text="须具备有效的ISO20000信息安全管理体系认证证书扫描件",
            risk_level="score_loss",
            search_keywords=["ISO20000"],
        )
    ]
    covered_iso = _ensure_mandatory_clause_coverage(wrong_iso_only, tender_ast, target_lot="C")
    assert any("ISO27001" in it.requirement_text and it.risk_level == "fatal" for it in covered_iso)


@pytest.mark.asyncio
async def test_master_plan_retries_empty_items_and_notes_truncation() -> None:
    init_db()
    proj = create_project("规划重试与截断提示测试")
    tender_ast = _make_tender_ast(
        [
            SectionNode(
                section_id="t1",
                order_index=0,
                title="实质性条款",
                breadcrumb="第三章 > 实质性条款",
                page_start=4,
                paragraphs=["★系统须支持全链路操作审计日志留存不少于180天。"],
            )
        ]
    )
    resp_ast = _make_response_ast(
        [SectionNode(section_id="r1", order_index=0, title="方案", breadcrumb="方案", paragraphs=["审计日志留存365天。"])]
    )
    update_project_fields(
        proj.id,
        tender_doc_json=DocumentSummary(
            doc_id="t1", filename="t.docx", file_type="docx", doc_role="tender",
            file_size_bytes=100, total_pages=5, total_chars=100, total_tables=0, total_images=0,
            metadata={"source_path": "/tmp/t.docx"},
        ).model_dump_json(),
        response_doc_json=DocumentSummary(
            doc_id="r1", filename="r.docx", file_type="docx", doc_role="response",
            file_size_bytes=100, total_pages=5, total_chars=100, total_tables=0, total_images=0,
            metadata={"source_path": "/tmp/r.docx"},
        ).model_dump_json(),
    )

    planner_calls = [0]

    async def mock_plan_chat(role: str, system_prompt: str, **_kwargs: Any) -> tuple[dict[str, Any], str, int]:
        if role == "master" and "首席核查总控专家" in system_prompt:
            planner_calls[0] += 1
            if planner_calls[0] == 1:
                return ({"target_lot": "", "items": []}, "mock-master", 30)  # empty -> retry!
            return (
                {
                    "target_lot": "",
                    "plan_intro": "已提取基础清单。",
                    "_truncated": True,
                    "items": [
                        {
                            "category": "资格审查",
                            "title": "营业执照核验",
                            "requirement_text": "提供营业执照",
                            "risk_level": "废标红线",
                            "requires_vision": True,
                        }
                    ],
                },
                "mock-master",
                40,
            )
        # Scoring planner mock
        return (
            {
                "source": "industry_convention",
                "source_note": "行业惯例",
                "scoring_mode": "direct_points",
                "total_max_score": 100,
                "overall_dimensions": [
                    {
                        "dim_id": "DIM-TECH",
                        "name": "技术评分",
                        "dim_type": "technical",
                        "raw_max_score": 100,
                        "weight": 1.0,
                        "weighted_max_score": 100,
                        "linked_table": "technical",
                    }
                ],
                "technical_criteria": [
                    {"dimension_id": "DIM-TECH", "category": "技术", "title": "审计能力", "max_score": 100, "scoring_rules": "完整满足"}
                ],
                "overall_criteria": [],
            },
            "mock-master",
            30,
        )

    def fake_parse(path: Any, role: str, *_args: Any, **_kwargs: Any) -> DocumentAST:
        return tender_ast if role == "tender" else resp_ast

    with (
        patch("backend.agents.master_agent.parse_and_cache_document", side_effect=fake_parse),
        patch("backend.agents.master_agent.LLM_GATEWAY.has_configured_key", return_value=True),
        patch("backend.agents.master_agent.LLM_GATEWAY.chat_json", new=AsyncMock(side_effect=mock_plan_chat)),
        patch("backend.agents.scoring_engine.LLM_GATEWAY.has_configured_key", return_value=True),
        patch("backend.agents.scoring_engine.LLM_GATEWAY.chat_json", new=AsyncMock(side_effect=mock_plan_chat)),
    ):
        msg = await generate_inspection_plan(proj.id)

    assert planner_calls[0] == 2
    assert "触及长度上限" in msg.content
    updated = get_project(proj.id)
    assert updated is not None
    # Chinese category & risk normalized, AND omitted ★180天审计日志 clause auto-injected!
    assert any(it.category == "qualification" and it.risk_level == "fatal" for it in updated.checklist)
    assert any("180天" in it.requirement_text and it.risk_level == "fatal" and it.is_mandatory for it in updated.checklist)


# ---------------------------------------------------------------------------
# 5. Report assembly: verdict guards, CategoryStat consistency, deduplication
# ---------------------------------------------------------------------------


def test_deduplicate_findings_merges_overlaps() -> None:
    raw = [
        "磋商报价表（P7）存在（待补充）占位符且单价留空",
        "磋商报价表（P7）存在待补充占位符，单价与总价均留空未填写",
        "磋商报价表（P7）存在（待补充）占位符且单价留空",
        "封面联系人与联系电话留空未填",
        "封面项目编号留空未填",
    ]
    deduped = deduplicate_findings(raw)
    assert len(deduped) == 3
    assert any("报价表" in x and "总价" in x for x in deduped)
    assert any("联系人" in x for x in deduped)
    assert any("项目编号" in x for x in deduped)


@pytest.mark.asyncio
async def test_report_assembler_enforces_monotonic_verdict_category_stats_and_dedup() -> None:
    init_db()
    proj = create_project("报告一致性守卫测试")

    items = [
        ChecklistItem(
            item_id="CHK-001",
            order_index=0,
            category="qualification",
            title="★营业执照副本",
            requirement_text="提供营业执照",
            risk_level="fatal",
            is_mandatory=True,
            run_status="completed",
            compliance_status="missing",
            conclusion="未找到营业执照扫描件。",
            remediation="补充加盖公章的营业执照副本扫描件。",
        ),
        ChecklistItem(
            item_id="CHK-002",
            order_index=1,
            category="technical_scoring",
            title="性能指标响应",
            requirement_text="支持1000TPS",
            risk_level="score_loss",
            run_status="failed",
            compliance_status="unchecked",
            conclusion="检查执行异常：Timeout",
        ),
        ChecklistItem(
            item_id="CHK-003",
            order_index=2,
            category="procurement_req",
            title="维保响应时间",
            requirement_text="30分钟响应",
            risk_level="score_loss",
            run_status="completed",
            compliance_status="partial",
            quote_verified=False,
            conclusion="【原文引用未核实】疑似未写明30分钟。",
            remediation="核对并明确写明30分钟电话响应。",
        ),
    ]
    save_checklist(proj.id, items)

    resp_ast = _make_response_ast(
        [SectionNode(section_id="sec_0001", order_index=0, title="概述", breadcrumb="概述", paragraphs=["概述"])]
    )

    seen_prompts: list[str] = []

    async def optimistic_report_llm(user_prompt: str, **_kwargs: Any) -> tuple[dict[str, Any], str, int]:
        seen_prompts.append(user_prompt)
        # LLM erroneously outputs "needs_fix" with score=95 and optimistic label despite fatal missing item!
        return (
            {
                "overall_verdict": "needs_fix",
                "verdict_label": "主体完备，微调后即可封标",
                "readiness_score": 95,
                "executive_summary": "整体响应良好。",
                "key_risks": [
                    "缺失营业执照副本扫描件",
                    "缺失营业执照副本扫描件（废标红线）",
                    "性能指标检查超时失败",
                ],
                "priority_actions": ["补充营业执照扫描件", "补充营业执照扫描件"],
            },
            "mock-report",
            40,
        )

    with (
        patch("backend.agents.report_agent.LLM_GATEWAY.has_configured_key", return_value=True),
        patch("backend.agents.report_agent.LLM_GATEWAY.chat_json", new=AsyncMock(side_effect=optimistic_report_llm)),
    ):
        rep = await assemble_final_report(proj.id, resp_ast)

    assert rep is not None
    # Hard monotonic guard overrides needs_fix -> high_risk, caps score <= 75, and replaces misleading label!
    assert rep.overall_verdict == "high_risk"
    assert rep.readiness_score <= 75
    assert "严禁" in rep.verdict_label or "废标" in rep.verdict_label
    # Failed score_loss item counted in BOTH score_issue_count AND CategoryStat.partial!
    assert rep.score_issue_count == 2  # CHK-002 (failed) + CHK-003 (partial)
    tech_stat = next(cs for cs in rep.category_stats if cs.category == "technical_scoring")
    assert tech_stat.total == 1 and tech_stat.partial == 1
    assert sum(cs.passed + cs.partial + cs.missing for cs in rep.category_stats) == rep.total_items
    # Overlapping risks & actions deduplicated
    assert len(rep.key_risks) == 2
    assert len(rep.priority_actions) == 1
    # Assembler prompt explicitly surfaced mandatory, failed, and unverified tags
    assert "★/▲强制条款" in seen_prompts[0]
    assert "执行失败" in seen_prompts[0]
    assert "引用未核实" in seen_prompts[0]

    # Also verify non-fatal template mismatch blocks false "ready"
    proj2 = create_project("模板不一致阻断ready测试")
    save_checklist(
        proj2.id,
        [
            ChecklistItem(
                item_id="CHK-001",
                order_index=0,
                category="procurement_req",
                title="基本功能",
                requirement_text="支持查询",
                risk_level="score_loss",
                run_status="completed",
                compliance_status="passed",
                quote_verified=True,
                conclusion="已满足。",
            )
        ],
    )
    ast_tpl_bad = _make_response_ast(
        [SectionNode(section_id="s1", order_index=0, title="概述", breadcrumb="概述", paragraphs=["支持查询"])],
        template_comparisons=[
            TemplateFormatComparison(
                comparison_id="tc1",
                tender_attachment_id="a1",
                tender_filename="报价表.xlsx",
                tender_sheet_name="Sheet1",
                status="inconsistent",
                summary="缺少数量列",
            )
        ],
    )

    async def ready_llm(**_kwargs: Any) -> tuple[dict[str, Any], str, int]:
        return (
            {"overall_verdict": "ready", "verdict_label": "完美可封标", "readiness_score": 99},
            "mock-report",
            20,
        )

    with (
        patch("backend.agents.report_agent.LLM_GATEWAY.has_configured_key", return_value=True),
        patch("backend.agents.report_agent.LLM_GATEWAY.chat_json", new=AsyncMock(side_effect=ready_llm)),
    ):
        rep2 = await assemble_final_report(proj2.id, ast_tpl_bad)

    assert rep2 is not None
    assert rep2.overall_verdict == "needs_fix"
    assert rep2.readiness_score <= 92
    assert "完美" not in rep2.verdict_label
    # Fallback risks localize template status to Chinese (never raw "格式inconsistent")
    assert any("格式不一致" in r for r in rep2.key_risks)
    assert not any("inconsistent" in r for r in rep2.key_risks)
