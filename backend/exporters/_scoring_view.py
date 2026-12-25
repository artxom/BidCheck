"""Shared scoring view helpers so every exporter (docx / xlsx / html) shows the same numbers as the engine."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
import math
import re

from backend.agents.scoring_engine import aggregate_scoring_summary
from backend.schemas import (
    ChecklistItem,
    ProjectDetail,
    ScoringCriterionItem,
    ScoringPlan,
    ScoringSummary,
    has_mandatory_clause_marker,
)

SCORE_STATUS_LABELS: dict[str, str] = {
    "pending": "待评",
    "running": "评分中",
    "scored": "已评",
    "estimated": "模拟估算",
    "not_evaluable": "待现场/开标",
    "failed": "评分异常",
}

_UNVERIFIED_PREFIX_RE = re.compile(r"^(?:【原文引用未核实】|\[引用未核实\])\s*")


def _round_half_up(value: float, digits: int = 1) -> float:
    if not math.isfinite(value):
        return 0.0
    quant = Decimal("1") if digits <= 0 else Decimal(f"1e-{digits}")
    return float(Decimal(str(value)).quantize(quant, rounding=ROUND_HALF_UP))


@dataclass(frozen=True)
class ScoringViewMetrics:
    """Normalized completeness and display metrics shared across DOCX, XLSX, and HTML exporters."""

    failed_criteria: int
    failed_weighted_max: float
    evaluated_rate_pct: float
    is_complete: bool
    grade_display: str
    incomplete_warning: str


def current_scoring_summary(proj: ProjectDetail) -> ScoringSummary | None:
    """Recompute the summary from the live scoring plan.

    `proj.report.scoring_summary` is a snapshot taken when the report was assembled; criteria may have been
    re-scored, skipped or re-planned since. Exports list the live criteria, so the headline numbers must be
    derived from the same criteria to stay consistent. Falls back to the stored snapshot when no plan exists.
    """
    plan = proj.scoring_plan
    if plan is not None and plan.criteria:
        try:
            return aggregate_scoring_summary(plan)
        except Exception:
            pass
    return proj.report.scoring_summary if proj.report else None


def _compute_plan_failed_weighted_max(plan: ScoringPlan) -> float:
    enabled = [c for c in plan.criteria if c.enabled]
    if not enabled:
        return 0.0
    total = 0.0
    seen_dim_ids: set[str] = set()
    for dim in plan.overall_dimensions:
        seen_dim_ids.add(dim.dim_id)
        children = [c for c in enabled if c.dimension_id == dim.dim_id]
        raw_max = sum(float(c.max_score) for c in children) if children else float(dim.raw_max_score)
        if raw_max <= 0:
            raw_max = max(0.0, float(dim.raw_max_score))
        w_max = float(dim.weighted_max_score) if dim.weighted_max_score > 0 else raw_max * float(dim.weight)
        failed_raw = sum(float(c.max_score) for c in children if c.score_status == "failed")
        if raw_max > 0 and failed_raw > 0:
            total += (failed_raw / raw_max) * w_max
    for c in enabled:
        if c.score_status == "failed" and c.dimension_id not in seen_dim_ids:
            total += float(c.max_score)
    return _round_half_up(total, 1)


def scoring_view_metrics(summary: ScoringSummary, plan: ScoringPlan | None = None) -> ScoringViewMetrics:
    """Derive safe completeness metrics & qualified grade labels even for legacy ScoringSummary payloads."""
    raw_failed = int(getattr(summary, "failed_criteria", 0) or 0)
    raw_failed_w = float(getattr(summary, "failed_weighted_max", 0.0) or 0.0)
    raw_eval_rate = getattr(summary, "evaluated_rate_pct", None)
    raw_is_complete = getattr(summary, "is_complete", None)

    plan_failed = (
        sum(1 for c in plan.criteria if c.enabled and c.score_status == "failed")
        if (plan is not None and plan.criteria)
        else 0
    )
    failed_criteria = max(raw_failed, plan_failed)

    if raw_failed_w > 0.0:
        failed_weighted_max = _round_half_up(raw_failed_w, 1)
    elif failed_criteria > 0 and plan is not None and plan.criteria:
        failed_weighted_max = _compute_plan_failed_weighted_max(plan)
    else:
        failed_weighted_max = 0.0

    if raw_eval_rate is not None and float(raw_eval_rate) > 0.0:
        evaluated_rate_pct = _round_half_up(float(raw_eval_rate), 1)
    elif summary.evaluated_max_score > 0.0:
        evaluated_rate_pct = _round_half_up((summary.evaluated_score / summary.evaluated_max_score) * 100.0, 1)
    else:
        evaluated_rate_pct = 0.0

    is_complete = (True if raw_is_complete is None else bool(raw_is_complete)) and (failed_criteria == 0)

    raw_grade = str(getattr(summary, "grade_label", "") or "").strip()
    if is_complete:
        grade_display = raw_grade
    elif "不完整" in raw_grade or "异常" in raw_grade:
        grade_display = raw_grade
    elif summary.evaluated_max_score > 0.0 and raw_grade:
        grade_display = f"评分不完整（已评{raw_grade}）"
    else:
        grade_display = "评分不完整"

    if is_complete:
        incomplete_warning = ""
    elif failed_criteria > 0 and failed_weighted_max > 0.0:
        incomplete_warning = (
            f"注意：{failed_criteria} 项评分异常（涉及 {failed_weighted_max:g} 分未计入），"
            "当前总分为不完整评分，请复检失败项。"
        )
    elif failed_criteria > 0:
        incomplete_warning = f"注意：{failed_criteria} 项评分异常未计入，当前总分为不完整评分，请复检失败项。"
    else:
        incomplete_warning = "注意：部分评分项未完成评估，当前总分为不完整评分。"

    return ScoringViewMetrics(
        failed_criteria=failed_criteria,
        failed_weighted_max=failed_weighted_max,
        evaluated_rate_pct=evaluated_rate_pct,
        is_complete=is_complete,
        grade_display=grade_display,
        incomplete_warning=incomplete_warning,
    )


def scoring_incomplete_warning(summary: ScoringSummary, plan: ScoringPlan | None = None) -> str:
    """Return a concise localized warning when scoring is incomplete, else empty string."""
    return scoring_view_metrics(summary, plan).incomplete_warning


def format_scoring_grade(summary: ScoringSummary, plan: ScoringPlan | None = None) -> str:
    """Return a qualified grade label that never hides failed criteria behind an unqualified '良好'/'优秀'."""
    return scoring_view_metrics(summary, plan).grade_display


def criterion_status_label(sc: ScoringCriterionItem) -> str:
    """Tier label from the scorer, else a localized status (never raw enum strings like 'not_evaluable')."""
    if sc.score_status == "failed":
        return SCORE_STATUS_LABELS["failed"]
    return sc.score_tier or SCORE_STATUS_LABELS.get(sc.score_status, sc.score_status)


def format_dimension_weight(scoring_mode: str, weight: float) -> str:
    """Format a dimension weight without truncating fractional percentages (e.g. 0.125 -> '12.5%')."""
    if scoring_mode == "weighted" and abs(weight - 1.0) > 1e-3:
        pct = round(weight * 100.0, 2)
        return f"{pct:g}%"
    return "直计"


def criterion_awarded_display(sc: ScoringCriterionItem) -> float | str:
    """Awarded score clamped to [0, max_score] (as aggregated), or a localized placeholder when unscored/failed."""
    if sc.score_status == "failed":
        return SCORE_STATUS_LABELS["failed"]
    if sc.score_status == "not_evaluable":
        return SCORE_STATUS_LABELS["not_evaluable"]
    if sc.awarded_score is None:
        return SCORE_STATUS_LABELS.get(sc.score_status, "待评")
    return round(max(0.0, min(float(sc.max_score), float(sc.awarded_score))), 1)


def is_quote_unverified(item: ChecklistItem) -> bool:
    """True when post-hoc quote verification explicitly failed for this checklist item."""
    return getattr(item, "quote_verified", None) is False


def mandatory_marker(item: ChecklistItem) -> str:
    """Return '★' for fatal/star mandatory clauses, '▲' for non-fatal important clauses, else ''."""
    if not getattr(item, "is_mandatory", False):
        return ""
    title = str(getattr(item, "title", "") or "")
    req = str(getattr(item, "requirement_text", "") or "")
    has_star, _ = has_mandatory_clause_marker(f"{title}\n{req}")
    if has_star or getattr(item, "risk_level", "") == "fatal":
        return "★"
    return "▲"


def mandatory_badge_label(item: ChecklistItem) -> str:
    """Return '★强制' for fatal/star clauses, '▲关键' for non-fatal triangle clauses, else ''."""
    marker = mandatory_marker(item)
    if marker == "★":
        return "★强制"
    if marker == "▲":
        return "▲关键"
    return ""


def format_checklist_title(item: ChecklistItem) -> str:
    """Prefix mandatory clauses cleanly with '★ ' or '▲ ' without duplicating an existing marker."""
    title = str(getattr(item, "title", "") or "")
    marker = mandatory_marker(item)
    if not marker or "★" in title or "▲" in title:
        return title
    return f"{marker} {title}"


def format_checklist_conclusion(item: ChecklistItem) -> str:
    """Surface unverified-quote notice cleanly without duplicating raw '【原文引用未核实】' prefixes."""
    raw_conc = str(getattr(item, "conclusion", "") or "").strip()
    if is_quote_unverified(item):
        cleaned = _UNVERIFIED_PREFIX_RE.sub("", raw_conc).strip()
        v_note = str(getattr(item, "verification_note", "") or "").strip()
        header = f"[引用未核实] {v_note}" if v_note else "[引用未核实]"
        return f"{header}\n{cleaned}".strip() if cleaned else header
    return raw_conc
