"""Shared scoring view helpers so every exporter (docx / xlsx / html) shows the same numbers as the engine."""

from __future__ import annotations

from backend.agents.scoring_engine import aggregate_scoring_summary
from backend.schemas import ProjectDetail, ScoringCriterionItem, ScoringSummary

SCORE_STATUS_LABELS: dict[str, str] = {
    "pending": "待评",
    "running": "评分中",
    "scored": "已评",
    "estimated": "模拟估算",
    "not_evaluable": "待现场/开标",
    "failed": "评分失败",
}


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


def criterion_status_label(sc: ScoringCriterionItem) -> str:
    """Tier label from the scorer, else a localized status (never raw enum strings like 'not_evaluable')."""
    return sc.score_tier or SCORE_STATUS_LABELS.get(sc.score_status, sc.score_status)


def format_dimension_weight(scoring_mode: str, weight: float) -> str:
    """Format a dimension weight without truncating fractional percentages (e.g. 0.125 -> '12.5%')."""
    if scoring_mode == "weighted" and abs(weight - 1.0) > 1e-3:
        pct = round(weight * 100.0, 2)
        return f"{pct:g}%"
    return "直计"


def criterion_awarded_display(sc: ScoringCriterionItem) -> float | str:
    """Awarded score clamped to [0, max_score] (as aggregated), or a localized placeholder when unscored."""
    if sc.awarded_score is None or sc.score_status == "not_evaluable":
        return SCORE_STATUS_LABELS["not_evaluable"] if sc.score_status == "not_evaluable" else "待评"
    return round(max(0.0, min(float(sc.max_score), float(sc.awarded_score))), 1)
