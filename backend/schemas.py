"""Core Pydantic schemas for settings, checklist items, telemetry, chat, and inspection reports."""

from __future__ import annotations

from typing import Any, Literal
import re
from pydantic import BaseModel, Field, field_validator

from backend.parsers.models import DeterministicFinding, TemplateFormatComparison


CategoryType = Literal[
    "qualification",       # 资格与符合性审查
    "commercial_scoring",  # 商务与资信评分项
    "technical_scoring",   # 技术与服务评分项
    "procurement_req",     # 采购需求响应（功能/非功能/实施维保）
    "format_redline",      # 响应文件格式与形式红线
]

CATEGORY_LABELS: dict[str, str] = {
    "qualification": "资格审查",
    "commercial_scoring": "商务资信",
    "technical_scoring": "技术方案",
    "procurement_req": "采购需求",
    "format_redline": "形式红线",
}

RISK_LABELS: dict[str, str] = {
    "fatal": "废标红线",
    "score_loss": "扣分风险",
    "minor": "形式瑕疵",
}

STATUS_LABELS: dict[str, str] = {
    "unchecked": "待检查",
    "passed": "已响应",
    "partial": "待补充",
    "missing": "未响应",
}

ScoringSourceType = Literal["uploaded_excel", "tender_extracted", "industry_convention"]

SCORING_SOURCE_LABELS: dict[str, str] = {
    "uploaded_excel": "独立评分表",
    "tender_extracted": "招标文件提取",
    "industry_convention": "行业惯例构建",
}

ScoringDimType = Literal["technical", "commercial", "price", "poc", "other"]

SCORING_DIM_LABELS: dict[str, str] = {
    "technical": "技术评分",
    "commercial": "商务资信",
    "price": "报价评分",
    "poc": "POC 演示",
    "other": "其他评分",
}


class ProviderConfig(BaseModel):
    id: str
    name: str
    base_url: str
    api_key: str = ""
    currency: str = "CNY"
    enabled: bool = True


class RoleRouteConfig(BaseModel):
    role: Literal["master", "text_worker", "vision_worker", "report_assembler"]
    provider_id: str = "dashscope"
    model: str = "qwen-plus"
    concurrency: int = 4
    input_price_per_m: float = 0.8   # Price per 1M prompt tokens
    output_price_per_m: float = 2.0  # Price per 1M completion tokens
    enabled: bool = True


class AppSettings(BaseModel):
    providers: list[ProviderConfig] = Field(default_factory=list)
    routes: dict[str, RoleRouteConfig] = Field(default_factory=dict)
    setup_completed: bool = False


class SetupStatus(BaseModel):
    is_configured: bool = False
    has_api_key: bool = False
    models_configured: bool = False
    setup_completed: bool = False
    configured_provider_ids: list[str] = Field(default_factory=list)
    missing_roles: list[str] = Field(default_factory=list)
    issues: list[str] = Field(default_factory=list)


class MatchedSectionRef(BaseModel):
    section_id: str
    breadcrumb: str
    page_label: str


class ChecklistItem(BaseModel):
    item_id: str
    order_index: int = 0
    category: CategoryType = "procurement_req"
    title: str
    requirement_text: str
    tender_source: str = ""
    risk_level: Literal["fatal", "score_loss", "minor"] = "score_loss"
    requires_vision: bool = False
    search_keywords: list[str] = Field(default_factory=list)
    enabled: bool = True

    # Execution & result fields
    is_mandatory: bool = False
    run_status: Literal["pending", "running", "completed", "skipped", "failed"] = "pending"
    compliance_status: Literal["unchecked", "passed", "partial", "missing"] = "unchecked"
    matched_sections: list[MatchedSectionRef] = Field(default_factory=list)
    evidence_excerpt: str = ""
    verbatim_quotes: list[str] = Field(default_factory=list)
    quote_verified: bool | None = None
    verification_note: str = ""
    media_ids: list[str] = Field(default_factory=list)
    vision_verified: bool = False
    vision_note: str = ""
    conclusion: str = ""
    remediation: str = ""
    checked_by_model: str = ""
    duration_ms: int = 0


class ActiveModelStat(BaseModel):
    role: str
    role_label: str
    model: str
    active_calls: int = 0
    total_calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cost: float = 0.0


class TelemetrySnapshot(BaseModel):
    project_id: str
    stage: Literal[
        "idle",
        "parsing",
        "planning",
        "awaiting_confirm",
        "inspecting",
        "assembling_report",
        "completed",
        "error",
    ] = "idle"
    stage_label: str = "就绪"
    completed_items: int = 0
    total_items: int = 0
    progress_pct: float = 0.0
    eta_seconds: int | None = None
    elapsed_seconds: float = 0.0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    estimated_cost: float = 0.0
    currency: str = "CNY"
    estimated_plan_tokens: int = 0
    estimated_plan_cost: float = 0.0
    estimated_plan_seconds: int = 0
    active_models: list[ActiveModelStat] = Field(default_factory=list)


class CategoryStat(BaseModel):
    category: str
    label: str
    total: int = 0
    passed: int = 0
    partial: int = 0
    missing: int = 0


class ScoringDocSummary(BaseModel):
    doc_id: str
    filename: str
    file_ext: str = ".xlsx"
    file_size_bytes: int = 0
    sheet_names: list[str] = Field(default_factory=list)
    total_sheets: int = 0
    total_rows: int = 0
    metadata: dict[str, Any] = Field(default_factory=dict)


class OverallScoringDimension(BaseModel):
    dim_id: str
    name: str
    dim_type: ScoringDimType = "other"
    raw_max_score: float = 100.0
    weight: float = 1.0
    weighted_max_score: float = 0.0
    description: str = ""
    evaluable_from_bid: bool = True
    linked_table: Literal["technical", "overall"] = "overall"


class ScoringCriterionItem(BaseModel):
    criterion_id: str
    order_index: int = 0
    table_type: Literal["technical", "overall"] = "technical"
    dimension_id: str = "DIM-TECH"
    dim_type: ScoringDimType = "technical"
    category: str = ""
    title: str
    max_score: float = 10.0
    scoring_rules: str = ""
    tender_source: str = ""
    search_keywords: list[str] = Field(default_factory=list)
    requires_vision: bool = False
    evaluable_from_bid: bool = True
    enabled: bool = True

    score_status: Literal["pending", "running", "scored", "estimated", "not_evaluable", "failed"] = "pending"
    awarded_score: float | None = None
    score_tier: str = ""
    matched_sections: list[MatchedSectionRef] = Field(default_factory=list)
    tender_evidence: str = ""
    response_evidence: str = ""
    media_ids: list[str] = Field(default_factory=list)
    vision_verified: bool = False
    vision_note: str = ""
    rationale: str = ""
    improvement_tip: str = ""
    scored_by_model: str = ""
    duration_ms: int = 0


class ScoringPlan(BaseModel):
    source: ScoringSourceType = "tender_extracted"
    source_label: str = "招标文件提取"
    source_note: str = ""
    scoring_mode: Literal["weighted", "direct_points"] = "direct_points"
    total_max_score: float = 100.0
    technical_max_score: float = 0.0
    overall_dimensions: list[OverallScoringDimension] = Field(default_factory=list)
    criteria: list[ScoringCriterionItem] = Field(default_factory=list)


class ScoringDimensionSummary(BaseModel):
    dim_id: str
    name: str
    dim_type: ScoringDimType = "other"
    raw_scored: float = 0.0
    raw_max_score: float = 0.0
    weight: float = 1.0
    weighted_score: float = 0.0
    weighted_max_score: float = 0.0
    score_rate_pct: float = 0.0
    status: Literal["scored", "estimated", "partial", "not_evaluable"] = "scored"
    item_count: int = 0
    scored_count: int = 0
    note: str = ""


class ScoringSummary(BaseModel):
    source: ScoringSourceType = "tender_extracted"
    source_label: str = "招标文件提取"
    source_note: str = ""
    scoring_mode: Literal["weighted", "direct_points"] = "direct_points"
    final_score: float = 0.0
    final_max_score: float = 100.0
    final_rate_pct: float = 0.0
    grade_label: str = ""
    technical_score: float = 0.0
    technical_max_score: float = 0.0
    technical_weighted_score: float = 0.0
    technical_weighted_max: float = 0.0
    evaluated_score: float = 0.0
    evaluated_max_score: float = 0.0
    evaluated_rate_pct: float = 0.0
    dimension_summaries: list[ScoringDimensionSummary] = Field(default_factory=list)
    estimated_dimensions: list[str] = Field(default_factory=list)
    top_deductions: list[str] = Field(default_factory=list)
    total_criteria: int = 0
    scored_criteria: int = 0
    failed_criteria: int = 0
    failed_weighted_max: float = 0.0
    is_complete: bool = True


class InspectionReport(BaseModel):
    generated_at: str
    project_name: str = ""
    target_lot: str = ""
    overall_verdict: Literal["ready", "needs_fix", "high_risk"] = "needs_fix"
    verdict_label: str = ""
    readiness_score: int = 0
    executive_summary: str = ""
    key_risks: list[str] = Field(default_factory=list)
    priority_actions: list[str] = Field(default_factory=list)
    total_items: int = 0
    passed_count: int = 0
    partial_count: int = 0
    missing_count: int = 0
    fatal_issue_count: int = 0
    score_issue_count: int = 0
    minor_issue_count: int = 0
    category_stats: list[CategoryStat] = Field(default_factory=list)
    deterministic_findings: list[DeterministicFinding] = Field(default_factory=list)
    template_comparisons: list[TemplateFormatComparison] = Field(default_factory=list)
    scoring_summary: ScoringSummary | None = None


class DocumentSummary(BaseModel):
    doc_id: str
    filename: str
    file_type: str
    doc_role: str
    file_size_bytes: int
    total_pages: int
    total_chars: int
    total_tables: int
    total_images: int
    total_embedded_spreadsheets: int = 0
    embedded_spreadsheet_names: list[str] = Field(default_factory=list)
    detected_lots: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)
    deterministic_count: int = 0


class ChatMessage(BaseModel):
    id: str
    project_id: str
    role: Literal["user", "assistant", "system"]
    content: str
    msg_type: Literal["text", "precheck_card", "plan_card", "report_ready", "error"] = "text"
    meta: dict[str, Any] = Field(default_factory=dict)
    created_at: str


class ProjectDetail(BaseModel):
    id: str
    name: str
    created_at: str
    updated_at: str
    stage: str
    target_lot: str = ""
    tender_doc: DocumentSummary | None = None
    response_doc: DocumentSummary | None = None
    scoring_doc: ScoringDocSummary | None = None
    scoring_plan: ScoringPlan | None = None
    telemetry: TelemetrySnapshot
    checklist: list[ChecklistItem] = Field(default_factory=list)
    report: InspectionReport | None = None
    messages: list[ChatMessage] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Consistent severity / verdict / category normalizers & LLM output schemas
# ---------------------------------------------------------------------------

_META_SYMBOL_DEF_RE = re.compile(
    r"(?:标注|带|加注|标有|带有|注有|凡标|凡带|标)\s*[“\"'‘]?\s*[★▲]\s*[”\"'’]?\s*(?:号|的|条款|技术|指标|项|要求)"
    r"|[★▲]\s*(?:号|项|条款|指标)?\s*(?:为|表示|代表|指|属于)\s*(?:实质性|重要|强制|关键|必须|不可偏离|废标)"
)

_COMPLIANCE_STATUS_ALIASES: dict[str, Literal["passed", "partial", "missing"]] = {
    "passed": "passed",
    "pass": "passed",
    "compliant": "passed",
    "met": "passed",
    "satisfied": "passed",
    "ok": "passed",
    "yes": "passed",
    "已响应": "passed",
    "通过": "passed",
    "满足": "passed",
    "完全满足": "passed",
    "符合": "passed",
    "合格": "passed",
    "partial": "partial",
    "partially_compliant": "partial",
    "partially_met": "partial",
    "incomplete": "partial",
    "doubt": "partial",
    "uncertain": "partial",
    "warning": "partial",
    "needs_fix": "partial",
    "待补充": "partial",
    "部分响应": "partial",
    "部分满足": "partial",
    "存疑": "partial",
    "待核实": "partial",
    "不完整": "partial",
    "missing": "missing",
    "fail": "missing",
    "failed": "missing",
    "non_compliant": "missing",
    "noncompliant": "missing",
    "unmet": "missing",
    "absent": "missing",
    "no": "missing",
    "未响应": "missing",
    "缺失": "missing",
    "未提供": "missing",
    "不满足": "missing",
    "不符合": "missing",
    "负偏离": "missing",
}

_RISK_LEVEL_ALIASES: dict[str, Literal["fatal", "score_loss", "minor"]] = {
    "fatal": "fatal",
    "critical": "fatal",
    "high": "fatal",
    "blocker": "fatal",
    "mandatory": "fatal",
    "disqualify": "fatal",
    "废标": "fatal",
    "废标红线": "fatal",
    "红线": "fatal",
    "实质性": "fatal",
    "无效标": "fatal",
    "score_loss": "score_loss",
    "score": "score_loss",
    "medium": "score_loss",
    "major": "score_loss",
    "important": "score_loss",
    "扣分": "score_loss",
    "扣分风险": "score_loss",
    "评分": "score_loss",
    "重要": "score_loss",
    "minor": "minor",
    "low": "minor",
    "info": "minor",
    "trivial": "minor",
    "轻微": "minor",
    "形式": "minor",
    "形式瑕疵": "minor",
}

_CATEGORY_ALIASES: dict[str, CategoryType] = {
    "qualification": "qualification",
    "资格审查": "qualification",
    "资格与符合性审查": "qualification",
    "符合性审查": "qualification",
    "资格条件": "qualification",
    "commercial_scoring": "commercial_scoring",
    "商务资信": "commercial_scoring",
    "商务评分": "commercial_scoring",
    "商务与资信评分项": "commercial_scoring",
    "technical_scoring": "technical_scoring",
    "技术方案": "technical_scoring",
    "技术评分": "technical_scoring",
    "技术与服务评分项": "technical_scoring",
    "procurement_req": "procurement_req",
    "采购需求": "procurement_req",
    "功能需求": "procurement_req",
    "非功能需求": "procurement_req",
    "技术需求": "procurement_req",
    "format_redline": "format_redline",
    "形式红线": "format_redline",
    "格式红线": "format_redline",
    "响应文件格式": "format_redline",
}

_VERDICT_ALIASES: dict[str, Literal["ready", "needs_fix", "high_risk"]] = {
    "ready": "ready",
    "pass": "ready",
    "passed": "ready",
    "ok": "ready",
    "可封标": "ready",
    "具备封标条件": "ready",
    "needs_fix": "needs_fix",
    "need_fix": "needs_fix",
    "warning": "needs_fix",
    "medium_risk": "needs_fix",
    "partial": "needs_fix",
    "待整改": "needs_fix",
    "整改后可封标": "needs_fix",
    "high_risk": "high_risk",
    "high": "high_risk",
    "fatal": "high_risk",
    "reject": "high_risk",
    "fail": "high_risk",
    "不可封标": "high_risk",
    "高风险": "high_risk",
    "废标风险": "high_risk",
}

_VISION_DOWNGRADE_ALIASES: dict[str, Literal["keep", "partial", "missing"]] = {
    "keep": "keep",
    "pass": "keep",
    "passed": "keep",
    "ok": "keep",
    "保持": "keep",
    "不变": "keep",
    "partial": "partial",
    "downgrade": "partial",
    "待补充": "partial",
    "存疑": "partial",
    "missing": "missing",
    "fail": "missing",
    "未响应": "missing",
    "缺失": "missing",
}


def has_mandatory_clause_marker(text: str) -> tuple[bool, bool]:
    """Return (has_star, has_triangle) ignoring boilerplate legend sentences explaining the symbols."""
    if not text or ("★" not in text and "▲" not in text):
        return False, False
    cleaned = _META_SYMBOL_DEF_RE.sub("", text)
    # Also strip quoted single-symbol mentions like “★” / "★" / '▲'
    cleaned = re.sub(r"[“\"'‘]\s*[★▲]\s*[”\"'’]", "", cleaned)
    has_star = "★" in cleaned
    has_tri = "▲" in cleaned
    return has_star, has_tri


def normalize_compliance_status(raw: Any) -> tuple[Literal["passed", "partial", "missing"], bool]:
    """Normalize LLM compliance_status value. Returns (normalized_status, was_recognized)."""
    key = re.sub(r"[\s\-]+", "_", str(raw or "").strip().lower())
    if key in _COMPLIANCE_STATUS_ALIASES:
        return _COMPLIANCE_STATUS_ALIASES[key], True
    # Substring fallback for verbose labels (check negations & partial BEFORE positives!)
    raw_s = str(raw or "").strip().lower()
    for token, target in (
        ("未响应", "missing"),
        ("无响应", "missing"),
        ("未满足", "missing"),
        ("不满足", "missing"),
        ("不符合", "missing"),
        ("不通过", "missing"),
        ("未通过", "missing"),
        ("未提供", "missing"),
        ("缺失", "missing"),
        ("负偏离", "missing"),
        ("not passed", "missing"),
        ("not_passed", "missing"),
        ("non-compliant", "missing"),
        ("non_compliant", "missing"),
        ("noncompliant", "missing"),
        ("unmet", "missing"),
        ("fail", "missing"),
        ("missing", "missing"),
        ("待补充", "partial"),
        ("部分", "partial"),
        ("存疑", "partial"),
        ("partial", "partial"),
        ("incomplete", "partial"),
        ("已响应", "passed"),
        ("满足", "passed"),
        ("符合", "passed"),
        ("passed", "passed"),
    ):
        if token in raw_s:
            return target, True  # type: ignore[return-value]
    return "partial", False


def normalize_risk_level(raw: Any, context_text: str = "") -> Literal["fatal", "score_loss", "minor"]:
    """Normalize risk_level and enforce fatal elevation for ★ substantive clauses."""
    has_star, _ = has_mandatory_clause_marker(context_text)
    if has_star:
        return "fatal"
    key = re.sub(r"[\s\-]+", "_", str(raw or "").strip().lower())
    if key in _RISK_LEVEL_ALIASES:
        return _RISK_LEVEL_ALIASES[key]
    raw_s = str(raw or "").strip().lower()
    if any(k in raw_s for k in ("fatal", "废标", "红线", "实质性")):
        return "fatal"
    if any(k in raw_s for k in ("minor", "瑕疵", "轻微", "low")):
        return "minor"
    return "score_loss"


def normalize_category(raw: Any) -> CategoryType:
    """Normalize checklist category accepting English keys or Chinese display labels."""
    key = re.sub(r"[\s\-]+", "_", str(raw or "").strip().lower())
    if key in _CATEGORY_ALIASES:
        return _CATEGORY_ALIASES[key]
    raw_s = str(raw or "").strip()
    if raw_s in _CATEGORY_ALIASES:
        return _CATEGORY_ALIASES[raw_s]
    if "资格" in raw_s or "符合性" in raw_s:
        return "qualification"
    if "商务" in raw_s or "资信" in raw_s:
        return "commercial_scoring"
    if "技术" in raw_s and ("评分" in raw_s or "方案" in raw_s):
        return "technical_scoring"
    if "格式" in raw_s or "红线" in raw_s or "模板" in raw_s:
        return "format_redline"
    return "procurement_req"


def normalize_verdict(raw: Any) -> tuple[Literal["ready", "needs_fix", "high_risk"], bool]:
    """Normalize overall_verdict value. Returns (normalized_verdict, was_recognized)."""
    key = re.sub(r"[\s\-]+", "_", str(raw or "").strip().lower())
    if key in _VERDICT_ALIASES:
        return _VERDICT_ALIASES[key], True
    raw_s = str(raw or "").strip().lower()
    if any(
        k in raw_s
        for k in ("high_risk", "高风险", "不可封标", "暂不可", "不具备", "废标", "not ready", "not_ready")
    ):
        return "high_risk", True
    if any(k in raw_s for k in ("needs_fix", "待整改", "整改后", "待补充")):
        return "needs_fix", True
    if any(k in raw_s for k in ("ready", "可封标", "具备封标")):
        return "ready", True
    return "needs_fix", False


def normalize_vision_downgrade(raw: Any, vision_match: Any = True) -> Literal["keep", "partial", "missing"]:
    """Normalize vision worker downgrade_to and enforce downgrade when vision_match is explicitly False."""
    key = re.sub(r"[\s\-]+", "_", str(raw or "").strip().lower())
    res: Literal["keep", "partial", "missing"] = _VISION_DOWNGRADE_ALIASES.get(key, "keep")
    if res == "keep" and vision_match is False:
        return "partial"
    return res


def _coerce_str_list(val: Any, limit: int = 12) -> list[str]:
    if isinstance(val, str):
        s = val.strip()
        return [s] if s else []
    if not isinstance(val, list):
        return []
    out: list[str] = []
    for x in val:
        s = str(x or "").strip()
        if s and s not in out:
            out.append(s)
        if len(out) >= limit:
            break
    return out


class TextWorkerResponsePayload(BaseModel):
    """Validated and normalized output from the text checking worker."""

    compliance_status: Literal["passed", "partial", "missing"] = "partial"
    status_recognized: bool = True
    matched_section_ids: list[str] = Field(default_factory=list)
    verbatim_quotes: list[str] = Field(default_factory=list)
    evidence_excerpt: str = ""
    conclusion: str = ""
    remediation: str = ""

    @classmethod
    def from_raw(cls, data: dict[str, Any]) -> "TextWorkerResponsePayload":
        if not isinstance(data, dict):
            raise ValueError("Worker payload must be a JSON object")
        raw_status = data.get("compliance_status")
        norm_status, recognized = normalize_compliance_status(raw_status)
        quotes = _coerce_str_list(data.get("verbatim_quotes"), limit=6)
        sec_ids = _coerce_str_list(data.get("matched_section_ids"), limit=10)
        excerpt = str(data.get("evidence_excerpt") or "").strip()
        conclusion = str(data.get("conclusion") or "").strip()
        remediation = str(data.get("remediation") or "").strip()
        # Reject completely vacuous payloads (e.g. `{}` or `{"foo": "bar"}`)
        if not recognized and not conclusion and not excerpt and not quotes:
            raise ValueError("Worker JSON 缺少 compliance_status / conclusion 等核心字段")
        return cls(
            compliance_status=norm_status,
            status_recognized=recognized,
            matched_section_ids=sec_ids,
            verbatim_quotes=quotes,
            evidence_excerpt=excerpt,
            conclusion=conclusion,
            remediation=remediation,
        )


class VisionWorkerResponsePayload(BaseModel):
    """Validated and normalized output from the vision verification worker."""

    vision_match: bool = True
    downgrade_to: Literal["keep", "partial", "missing"] = "keep"
    vision_note: str = ""

    @classmethod
    def from_raw(cls, data: dict[str, Any]) -> "VisionWorkerResponsePayload":
        if not isinstance(data, dict):
            raise ValueError("Vision payload must be a JSON object")
        raw_match = data.get("vision_match", True)
        if isinstance(raw_match, str):
            vision_match = raw_match.strip().lower() not in ("false", "0", "no", "否", "不符")
        else:
            vision_match = bool(raw_match)
        downgrade = normalize_vision_downgrade(data.get("downgrade_to", "keep"), vision_match=vision_match)
        note = str(data.get("vision_note") or "").strip()
        return cls(vision_match=vision_match, downgrade_to=downgrade, vision_note=note)


class ReportAssemblerResponsePayload(BaseModel):
    """Validated and normalized output from the report assembler agent."""

    overall_verdict: Literal["ready", "needs_fix", "high_risk"] = "needs_fix"
    verdict_recognized: bool = True
    verdict_label: str = ""
    readiness_score: int | None = None
    executive_summary: str = ""
    key_risks: list[str] = Field(default_factory=list)
    priority_actions: list[str] = Field(default_factory=list)

    @field_validator("readiness_score", mode="before")
    @classmethod
    def _clamp_score(cls, v: Any) -> int | None:
        if v is None or isinstance(v, bool):
            return None
        try:
            return max(0, min(100, int(round(float(v)))))
        except (TypeError, ValueError):
            return None

    @classmethod
    def from_raw(cls, data: dict[str, Any]) -> "ReportAssemblerResponsePayload":
        if not isinstance(data, dict):
            raise ValueError("Report payload must be a JSON object")
        verdict, recognized = normalize_verdict(data.get("overall_verdict"))
        return cls(
            overall_verdict=verdict,
            verdict_recognized=recognized,
            verdict_label=str(data.get("verdict_label") or "").strip(),
            readiness_score=data.get("readiness_score"),
            executive_summary=str(data.get("executive_summary") or "").strip(),
            key_risks=_coerce_str_list(data.get("key_risks"), limit=12),
            priority_actions=_coerce_str_list(data.get("priority_actions"), limit=12),
        )

