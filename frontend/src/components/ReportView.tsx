import React, { useState } from 'react';
import {
  CheckCircle2,
  AlertTriangle,
  XCircle,
  Circle,
  ChevronRight,
  ShieldAlert,
  Award,
  FileSpreadsheet,
} from 'lucide-react';
import type {
  ChecklistItem,
  InspectionReport,
  ScoringCriterionItem,
  ScoringPlan,
} from '../types';

interface ReportViewProps {
  report: InspectionReport | null;
  checklist: ChecklistItem[];
  scoringPlan?: ScoringPlan | null;
  onInspectEvidence: (item: ChecklistItem | null, sectionId?: string) => void;
  onInspectCriterion?: (criterion: ScoringCriterionItem, sectionId?: string) => void;
}

type FilterMode = 'issues' | 'scoring' | 'templates' | 'all' | 'fatal' | 'deterministic';

function formatNum(v: number | null | undefined): string {
  if (v === null || v === undefined || Number.isNaN(v)) return '-';
  return Number.isInteger(v) ? String(v) : v.toFixed(1).replace(/\.0$/, '');
}

function scoreColorClass(ratePct: number): string {
  if (ratePct >= 85) return 'text-[#15803D] dark:text-[#30D158]';
  if (ratePct >= 70) return 'text-[#007AFF] dark:text-[#409CFF]';
  if (ratePct >= 55) return 'text-[#B45309] dark:text-[#FFB340]';
  return 'text-[#DC2626] dark:text-[#FF6961]';
}

function barColorClass(ratePct: number): string {
  if (ratePct >= 85) return 'bg-[#34C759] dark:bg-[#30D158]';
  if (ratePct >= 70) return 'bg-[#007AFF] dark:bg-[#0A84FF]';
  if (ratePct >= 55) return 'bg-[#FF9500] dark:bg-[#FF9F0A]';
  return 'bg-[#FF3B30] dark:bg-[#FF453A]';
}

export const ReportView: React.FC<ReportViewProps> = ({
  report,
  checklist,
  scoringPlan,
  onInspectEvidence,
  onInspectCriterion,
}) => {
  const [filter, setFilter] = useState<FilterMode>('issues');

  if (!report) {
    return (
      <div className="h-full flex items-center justify-center text-[12px] text-[#8E8E93]">
        待生成报告
      </div>
    );
  }

  const statusOrder = (it: ChecklistItem): number => {
    if (it.compliance_status === 'missing') return 0;
    if (it.run_status === 'failed') return 1;
    if (it.compliance_status === 'partial') return 2;
    if (it.compliance_status === 'unchecked') return 3;
    return 4;
  };

  const enabledItems = checklist.filter((i) => i.enabled);
  const issueItems = enabledItems.filter(
    (it) =>
      it.compliance_status === 'partial' ||
      it.compliance_status === 'missing' ||
      it.run_status === 'failed',
  );
  const fatalItems = enabledItems.filter((it) => it.risk_level === 'fatal');
  const templateComparisons = report.template_comparisons ?? [];
  const tplMismatchCount = templateComparisons.filter((t) => t.status !== 'consistent').length;
  const scoringSummary = report.scoring_summary ?? null;
  const enabledCriteria = (scoringPlan?.criteria ?? []).filter((c) => c.enabled);
  const techCriteria = enabledCriteria.filter((c) => c.table_type === 'technical');
  const overallCriteria = enabledCriteria.filter((c) => c.table_type !== 'technical');

  const filteredItems = (
    filter === 'issues' ? issueItems : filter === 'fatal' ? fatalItems : enabledItems
  )
    .slice()
    .sort((a, b) => statusOrder(a) - statusOrder(b) || a.order_index - b.order_index);

  const verdictStyle =
    report.overall_verdict === 'ready'
      ? 'bg-[#34C759]/12 dark:bg-[#30D158]/18 border-[#34C759]/25 dark:border-[#30D158]/30 text-[#15803D] dark:text-[#30D158]'
      : report.overall_verdict === 'needs_fix'
        ? 'bg-[#FF9500]/12 dark:bg-[#FF9F0A]/18 border-[#FF9500]/25 dark:border-[#FF9F0A]/30 text-[#B45309] dark:text-[#FFB340]'
        : 'bg-[#FF3B30]/12 dark:bg-[#FF453A]/18 border-[#FF3B30]/25 dark:border-[#FF453A]/30 text-[#DC2626] dark:text-[#FF6961]';

  const gradeBadgeStyle = (grade: string) => {
    if (grade === '优秀') {
      return 'bg-[#34C759]/12 dark:bg-[#30D158]/18 text-[#15803D] dark:text-[#30D158] border-[#34C759]/25 dark:border-[#30D158]/30';
    }
    if (grade === '良好') {
      return 'bg-[#007AFF]/12 dark:bg-[#0A84FF]/18 text-[#007AFF] dark:text-[#409CFF] border-[#007AFF]/25 dark:border-[#0A84FF]/30';
    }
    if (grade === '中等') {
      return 'bg-[#FF9500]/12 dark:bg-[#FF9F0A]/18 text-[#B45309] dark:text-[#FFB340] border-[#FF9500]/25 dark:border-[#FF9F0A]/30';
    }
    return 'bg-[#FF3B30]/12 dark:bg-[#FF453A]/18 text-[#DC2626] dark:text-[#FF6961] border-[#FF3B30]/25 dark:border-[#FF453A]/30';
  };

  const renderCriterionRow = (sc: ScoringCriterionItem) => {
    const rate =
      sc.awarded_score !== null && sc.max_score > 0
        ? (sc.awarded_score / sc.max_score) * 100
        : 0;
    return (
      <div
        key={sc.criterion_id}
        onClick={() => {
          if (onInspectCriterion) {
            onInspectCriterion(sc, sc.matched_sections[0]?.section_id);
          } else if (sc.matched_sections[0]?.section_id) {
            onInspectEvidence(null, sc.matched_sections[0].section_id);
          }
        }}
        className="p-3 hover:bg-black/[0.022] dark:hover:bg-white/[0.03] cursor-pointer transition-colors space-y-1.5"
      >
        <div className="flex items-center justify-between gap-2">
          <div className="flex items-center gap-1.5 min-w-0">
            <span className="px-1.5 py-[0.5px] rounded-[4px] bg-black/[0.05] dark:bg-white/[0.08] text-[#6E6E73] dark:text-[#98989D] text-[10px] font-medium shrink-0">
              {sc.category}
            </span>
            <span className="text-[12.5px] font-semibold text-[#1D1D1F] dark:text-[#F5F5F7] truncate">
              {sc.title}
            </span>
            {sc.score_tier && (
              <span className="px-1.5 py-[0.5px] rounded-[4px] bg-[#007AFF]/10 dark:bg-[#0A84FF]/18 text-[#007AFF] dark:text-[#409CFF] text-[10px] font-medium shrink-0">
                {sc.score_tier}
              </span>
            )}
            {sc.score_status === 'estimated' && (
              <span className="px-1.5 py-[0.5px] rounded-[4px] bg-[#FF9500]/12 dark:bg-[#FF9F0A]/18 text-[#B45309] dark:text-[#FFB340] text-[10px] font-medium shrink-0">
                估算
              </span>
            )}
          </div>
          <div className="flex items-center gap-1.5 shrink-0 tabular-nums">
            <span
              className={`text-[12.5px] font-bold ${
                sc.score_status === 'not_evaluable'
                  ? 'text-[#8E8E93]'
                  : scoreColorClass(rate)
              }`}
            >
              {sc.awarded_score !== null ? formatNum(sc.awarded_score) : '待评'}
              <span className="text-[10.5px] font-normal text-[#8E8E93]">
                /{formatNum(sc.max_score)}
              </span>
            </span>
            {sc.matched_sections[0] && (
              <span className="text-[10.5px] text-[#6E6E73] dark:text-[#98989D] macos-well px-1.5 py-0.5 rounded-[4px]">
                {sc.matched_sections[0].page_label}
              </span>
            )}
            <ChevronRight className="w-3.5 h-3.5 text-[#C7C7CC] dark:text-[#48484A]" />
          </div>
        </div>

        {sc.rationale && (
          <div className="text-[12px] text-[#3A3A3C] dark:text-[#D1D1D6] leading-snug selectable-text">
            {sc.rationale}
          </div>
        )}

        {sc.improvement_tip && (
          <div className="text-[11.5px] text-[#B45309] dark:text-[#FFB340] bg-[#FF9500]/[0.08] dark:bg-[#FF9F0A]/[0.12] border border-[#FF9500]/15 dark:border-[#FF9F0A]/20 px-2.5 py-1.5 rounded-[6px] selectable-text">
            {sc.improvement_tip}
          </div>
        )}
      </div>
    );
  };

  const filterTabs: [FilterMode, string][] = [
    ['issues', `问题 ${issueItems.length}`],
    ...(enabledCriteria.length > 0 ? ([['scoring', `评分明细 ${enabledCriteria.length}`]] as [FilterMode, string][]) : []),
    ...(templateComparisons.length > 0
      ? ([['templates', `模板比对 ${templateComparisons.length}`]] as [FilterMode, string][])
      : []),
    ['all', `全部 ${enabledItems.length}`],
    ['fatal', `红线 ${fatalItems.length}`],
    ['deterministic', `形式 ${report.deterministic_findings.length}`],
  ];

  return (
    <div className="flex-1 overflow-y-auto p-3.5 space-y-3.5">
      {/* Prominent Simulated Final Score Hero Card */}
      {scoringSummary && (() => {
        const hasPendingDims = scoringSummary.dimension_summaries.some(
          (d) => d.status === 'not_evaluable' || d.status === 'partial',
        );
        const evalRatePct =
          scoringSummary.evaluated_max_score > 0
            ? (scoringSummary.evaluated_score / scoringSummary.evaluated_max_score) * 100
            : scoringSummary.final_rate_pct;
        const heroRateForColor = hasPendingDims ? evalRatePct : scoringSummary.final_rate_pct;
        return (
        <div className="rounded-[12px] macos-card overflow-hidden border-[#007AFF]/20 dark:border-[#0A84FF]/28 bg-gradient-to-br from-[#007AFF]/[0.06] via-white to-white dark:from-[#0A84FF]/[0.14] dark:via-[#222226] dark:to-[#1E1E22] p-3.5 space-y-3">
          <div className="flex items-start justify-between gap-3">
            <div className="space-y-1.5 min-w-0">
              <div className="flex flex-wrap items-center gap-1.5">
                <Award className="w-4 h-4 text-[#007AFF] dark:text-[#409CFF] shrink-0" />
                <span className="text-[13px] font-semibold text-[#1D1D1F] dark:text-[#F5F5F7]">
                  模拟最终评分
                </span>
                <span className="px-1.5 py-[1px] rounded-[5px] bg-black/[0.05] dark:bg-white/[0.09] text-[#515154] dark:text-[#AEAEB2] text-[10.5px] font-medium">
                  {scoringSummary.source_label}
                </span>
                {scoringSummary.grade_label && (
                  <span
                    className={`px-1.5 py-[1px] rounded-[5px] border text-[10.5px] font-semibold ${gradeBadgeStyle(scoringSummary.grade_label)}`}
                  >
                    {scoringSummary.grade_label}
                  </span>
                )}
              </div>

              <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[11.5px] text-[#6E6E73] dark:text-[#98989D] tabular-nums">
                {scoringSummary.technical_max_score > 0 && (
                  <span>
                    技术标{' '}
                    <strong className="text-[#1D1D1F] dark:text-[#F5F5F7] font-semibold">
                      {formatNum(scoringSummary.technical_score)}/{formatNum(scoringSummary.technical_max_score)}
                    </strong>
                    {scoringSummary.scoring_mode === 'weighted' &&
                      scoringSummary.technical_weighted_max > 0 && (
                        <span className="ml-1 text-[10.5px]">
                          (折算 {formatNum(scoringSummary.technical_weighted_score)}/{formatNum(scoringSummary.technical_weighted_max)})
                        </span>
                      )}
                  </span>
                )}
                {scoringSummary.evaluated_max_score > 0 &&
                  scoringSummary.evaluated_max_score < scoringSummary.final_max_score && (
                    <span>
                      实评项{' '}
                      <strong className="text-[#1D1D1F] dark:text-[#F5F5F7] font-semibold">
                        {formatNum(scoringSummary.evaluated_score)}/{formatNum(scoringSummary.evaluated_max_score)}
                      </strong>
                    </span>
                  )}
              </div>
            </div>

            <div className="text-right shrink-0 tabular-nums">
              <div className="flex items-baseline justify-end gap-0.5 leading-none">
                <span
                  className={`text-[30px] font-bold tracking-tight ${scoreColorClass(heroRateForColor)}`}
                >
                  {formatNum(scoringSummary.final_score)}
                </span>
                <span className="text-[12px] text-[#8E8E93]">
                  /{formatNum(scoringSummary.final_max_score)}
                </span>
              </div>
              <div className="text-[10.5px] text-[#8E8E93] mt-1">
                {hasPendingDims && scoringSummary.evaluated_max_score > 0
                  ? `已评得分率 ${evalRatePct.toFixed(1)}%`
                  : `得分率 ${scoringSummary.final_rate_pct.toFixed(1)}%`}
              </div>
            </div>
          </div>

          {/* Overall Weighted Dimension Breakdown Grid */}
          {scoringSummary.dimension_summaries.length > 0 && (
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-2 tabular-nums">
              {scoringSummary.dimension_summaries.map((dim) => (
                <div
                  key={dim.dim_id}
                  className="rounded-[8px] macos-well px-2.5 py-2 space-y-1.5"
                >
                  <div className="flex items-center justify-between gap-2">
                    <div className="flex items-center gap-1.5 min-w-0">
                      <span className="text-[11.5px] font-semibold text-[#1D1D1F] dark:text-[#F5F5F7] truncate">
                        {dim.name}
                      </span>
                      {scoringSummary.scoring_mode === 'weighted' && dim.weight < 0.999 && (
                        <span className="text-[10px] text-[#8E8E93] shrink-0">
                          {Math.round(dim.weight * 100)}%
                        </span>
                      )}
                      {dim.status === 'estimated' && (
                        <span className="px-1 py-[0.5px] rounded-[3px] bg-[#FF9500]/14 dark:bg-[#FF9F0A]/20 text-[#B45309] dark:text-[#FFB340] text-[9.5px] font-medium shrink-0">
                          估算
                        </span>
                      )}
                      {dim.status === 'not_evaluable' && (
                        <span className="px-1 py-[0.5px] rounded-[3px] bg-black/[0.06] dark:bg-white/[0.1] text-[#8E8E93] text-[9.5px] shrink-0">
                          待现场
                        </span>
                      )}
                    </div>
                    <div className="text-[12px] font-bold text-[#1D1D1F] dark:text-[#F5F5F7] shrink-0">
                      {dim.status === 'not_evaluable' ? '待评' : formatNum(dim.weighted_score)}
                      <span className="text-[10.5px] font-normal text-[#8E8E93]">
                        /{formatNum(dim.weighted_max_score)}
                      </span>
                    </div>
                  </div>
                  <div className="h-[4px] w-full rounded-full bg-black/[0.07] dark:bg-white/[0.1] overflow-hidden">
                    <div
                      className={`h-full rounded-full transition-all duration-300 ${
                        dim.status === 'not_evaluable'
                          ? 'bg-[#8E8E93]/40'
                          : barColorClass(dim.score_rate_pct)
                      }`}
                      style={{ width: `${Math.min(100, Math.max(0, dim.score_rate_pct))}%` }}
                    />
                  </div>
                  {scoringSummary.scoring_mode === 'weighted' &&
                    Math.abs(dim.raw_max_score - dim.weighted_max_score) > 0.5 && (
                      <div className="text-[10px] text-[#8E8E93] flex items-center justify-between">
                        <span>原始 {formatNum(dim.raw_scored)}/{formatNum(dim.raw_max_score)}</span>
                        <span>{dim.score_rate_pct.toFixed(0)}%</span>
                      </div>
                    )}
                </div>
              ))}
            </div>
          )}

          <div className="flex flex-wrap items-center justify-between gap-2 pt-1 border-t border-black/[0.05] dark:border-white/[0.06] text-[11px] text-[#6E6E73] dark:text-[#98989D]">
            <span className="truncate">
              {scoringSummary.source_note ||
                (scoringSummary.estimated_dimensions.length > 0
                  ? `${scoringSummary.estimated_dimensions.join('、')}含基准模拟估算`
                  : '依据评分细则逐项核算')}
            </span>
            {enabledCriteria.length > 0 && filter !== 'scoring' && (
              <button
                type="button"
                onClick={() => setFilter('scoring')}
                className="text-[#007AFF] dark:text-[#409CFF] font-medium hover:underline shrink-0"
              >
                查看评分明细
              </button>
            )}
          </div>
        </div>
        );
      })()}

      {/* Executive Verdict Card */}
      <div className="rounded-[12px] macos-card p-3.5 space-y-3">
        <div className="flex items-center justify-between gap-3">
          <div className={`px-2.5 py-1 rounded-[7px] border text-[12px] font-semibold ${verdictStyle}`}>
            {report.verdict_label}
          </div>
          <div className="text-right tabular-nums">
            <span className="text-[11px] text-[#8E8E93] mr-1">就绪度</span>
            <span className="text-[20px] font-bold tracking-tight text-[#1D1D1F] dark:text-[#F5F5F7]">
              {report.readiness_score}
            </span>
            <span className="text-[11px] text-[#8E8E93]"> / 100</span>
          </div>
        </div>

        {/* 4 Compact KPI Tiles */}
        <div className="grid grid-cols-4 gap-2 tabular-nums">
          <div className="rounded-[8px] macos-well px-2.5 py-2">
            <div className="text-[10.5px] text-[#8E8E93]">通过</div>
            <div className="text-[16px] font-semibold text-[#34C759] dark:text-[#30D158] mt-0.5">
              {report.passed_count}
            </div>
          </div>
          <div className="rounded-[8px] macos-well px-2.5 py-2">
            <div className="text-[10.5px] text-[#8E8E93]">待补充</div>
            <div className="text-[16px] font-semibold text-[#FF9500] dark:text-[#FF9F0A] mt-0.5">
              {report.partial_count}
            </div>
          </div>
          <div className="rounded-[8px] macos-well px-2.5 py-2">
            <div className="text-[10.5px] text-[#8E8E93]">未响应</div>
            <div className="text-[16px] font-semibold text-[#FF3B30] dark:text-[#FF453A] mt-0.5">
              {report.missing_count}
            </div>
          </div>
          <div className="rounded-[8px] macos-well px-2.5 py-2">
            <div className="text-[10.5px] text-[#8E8E93]">红线</div>
            <div className="text-[16px] font-semibold text-[#FF3B30] dark:text-[#FF453A] mt-0.5">
              {report.fatal_issue_count}
            </div>
          </div>
        </div>

        {/* Compact Excel Template Format Summary Pill if applicable */}
        {templateComparisons.length > 0 && (
          <button
            type="button"
            onClick={() => setFilter('templates')}
            className={`w-full px-2.5 py-1.5 rounded-[8px] border text-left flex items-center justify-between gap-2 text-[11.5px] transition-colors ${
              tplMismatchCount > 0
                ? 'bg-[#FF9500]/[0.07] dark:bg-[#FF9F0A]/[0.12] border-[#FF9500]/20 dark:border-[#FF9F0A]/25 text-[#92400E] dark:text-[#FFB340]'
                : 'bg-[#34C759]/[0.07] dark:bg-[#30D158]/[0.12] border-[#34C759]/20 dark:border-[#30D158]/25 text-[#15803D] dark:text-[#30D158]'
            }`}
          >
            <span className="flex items-center gap-1.5 font-medium truncate">
              <FileSpreadsheet className="w-3.5 h-3.5 shrink-0" />
              <span>
                招标 Excel 模板比对：{templateComparisons.length} 份（
                {tplMismatchCount > 0 ? `${tplMismatchCount} 份存在格式差异或缺失` : '格式全部一致'}）
              </span>
            </span>
            <ChevronRight className="w-3.5 h-3.5 shrink-0 opacity-70" />
          </button>
        )}

        <p className="text-[12.5px] text-[#3A3A3C] dark:text-[#D1D1D6] leading-relaxed selectable-text">
          {report.executive_summary}
        </p>

        {report.priority_actions.length > 0 && (
          <div className="pt-2.5 border-t border-black/[0.06] dark:border-white/[0.07] space-y-1">
            <div className="text-[11px] font-semibold text-[#8E8E93]">优先整改</div>
            {report.priority_actions.map((act, idx) => (
              <div
                key={idx}
                className="text-[12px] text-[#1D1D1F] dark:text-[#EAEAEF] flex items-start gap-1.5 selectable-text"
              >
                <span className="text-[#007AFF] dark:text-[#409CFF] font-semibold tabular-nums">
                  {idx + 1}.
                </span>
                <span>{act}</span>
              </div>
            ))}
          </div>
        )}
      </div>

      {/* Filter Pills */}
      <div className="flex flex-wrap items-center gap-1.5">
        {filterTabs.map(([mode, label]) => (
          <button
            key={mode}
            onClick={() => setFilter(mode)}
            className={`px-2.5 py-1 rounded-full text-[11.5px] font-medium transition-all tabular-nums ${
              filter === mode
                ? 'bg-[#1D1D1F] dark:bg-[#F5F5F7] text-white dark:text-[#1D1D1F] shadow-xs'
                : 'bg-black/[0.05] dark:bg-white/[0.07] text-[#6E6E73] dark:text-[#98989D] hover:bg-black/[0.09] dark:hover:bg-white/[0.12]'
            }`}
          >
            {label}
          </button>
        ))}
      </div>

      {/* Scoring Details Tab (Technical Scoring Table + Overall Table Items) */}
      {filter === 'scoring' ? (
        <div className="space-y-3">
          {techCriteria.length > 0 && (
            <div className="space-y-1.5">
              <div className="px-1 flex items-center justify-between text-[11px] font-semibold text-[#6E6E73] dark:text-[#98989D]">
                <span>技术评分表</span>
                {scoringSummary && (
                  <span className="tabular-nums font-semibold text-[#1D1D1F] dark:text-[#F5F5F7]">
                    {formatNum(scoringSummary.technical_score)} / {formatNum(scoringSummary.technical_max_score)} 分
                  </span>
                )}
              </div>
              <div className="rounded-[10px] macos-card divide-y divide-black/[0.05] dark:divide-white/[0.06]">
                {techCriteria.map(renderCriterionRow)}
              </div>
            </div>
          )}

          {overallCriteria.length > 0 && (
            <div className="space-y-1.5">
              <div className="px-1 flex items-center justify-between text-[11px] font-semibold text-[#6E6E73] dark:text-[#98989D]">
                <span>总评分表（商务 / 报价 / POC）</span>
                <span className="tabular-nums font-normal text-[#8E8E93]">
                  {overallCriteria.length} 项
                </span>
              </div>
              <div className="rounded-[10px] macos-card divide-y divide-black/[0.05] dark:divide-white/[0.06]">
                {overallCriteria.map(renderCriterionRow)}
              </div>
            </div>
          )}

          {enabledCriteria.length === 0 && (
            <div className="rounded-[10px] macos-card py-8 text-center text-[12px] text-[#8E8E93]">
              暂无评分明细
            </div>
          )}
        </div>
      ) : filter === 'templates' ? (
        /* Embedded Excel Template Format Comparison Tab */
        <div className="space-y-2.5">
          {templateComparisons.length === 0 ? (
            <div className="rounded-[10px] macos-card py-8 text-center text-[12px] text-[#8E8E93]">
              招标文件无内嵌 Excel 模板
            </div>
          ) : (
            templateComparisons.map((tc) => (
              <div
                key={tc.comparison_id}
                onClick={() =>
                  tc.response_section_id
                    ? onInspectEvidence(null, tc.response_section_id)
                    : undefined
                }
                className={`rounded-[10px] macos-card p-3 space-y-2 ${
                  tc.response_section_id
                    ? 'cursor-pointer hover:border-black/[0.15] dark:hover:border-white/[0.16] transition-colors'
                    : ''
                }`}
              >
                <div className="flex items-center justify-between gap-2">
                  <div className="flex items-center gap-1.5 min-w-0">
                    <FileSpreadsheet className="w-3.5 h-3.5 text-[#007AFF] dark:text-[#409CFF] shrink-0" />
                    <span className="text-[12.5px] font-semibold text-[#1D1D1F] dark:text-[#F5F5F7] truncate">
                      {tc.tender_filename} · {tc.tender_sheet_name}
                    </span>
                  </div>
                  <span
                    className={`px-2 py-0.5 rounded-[5px] text-[10.5px] font-semibold shrink-0 ${
                      tc.status === 'consistent'
                        ? 'bg-[#34C759]/12 dark:bg-[#30D158]/18 text-[#15803D] dark:text-[#30D158]'
                        : tc.status === 'inconsistent'
                          ? 'bg-[#FF9500]/12 dark:bg-[#FF9F0A]/18 text-[#B45309] dark:text-[#FFB340]'
                          : 'bg-[#FF3B30]/12 dark:bg-[#FF453A]/18 text-[#DC2626] dark:text-[#FF6961]'
                    }`}
                  >
                    {tc.status === 'consistent'
                      ? '格式一致'
                      : tc.status === 'inconsistent'
                        ? '格式差异'
                        : '未匹配'}
                  </span>
                </div>

                <div className="text-[12px] text-[#3A3A3C] dark:text-[#D1D1D6] selectable-text">
                  {tc.summary}
                </div>

                <div className="space-y-1 text-[11px]">
                  <div className="flex flex-wrap items-center gap-1">
                    <span className="text-[#8E8E93] shrink-0">招标列：</span>
                    {tc.tender_headers.map((h, i) => (
                      <span
                        key={i}
                        className="px-1.5 py-[1px] rounded-[4px] macos-well text-[#1D1D1F] dark:text-[#EAEAEF]"
                      >
                        {h}
                      </span>
                    ))}
                  </div>
                  {tc.matched && (
                    <div className="flex flex-wrap items-center gap-1">
                      <span className="text-[#8E8E93] shrink-0">投标列：</span>
                      {tc.response_headers.map((h, i) => (
                        <span
                          key={i}
                          className="px-1.5 py-[1px] rounded-[4px] macos-well text-[#1D1D1F] dark:text-[#EAEAEF]"
                        >
                          {h}
                        </span>
                      ))}
                      {tc.response_page_hint && (
                        <span className="ml-auto text-[10.5px] text-[#007AFF] dark:text-[#409CFF] tabular-nums">
                          {tc.response_page_hint} · {tc.response_target_label}
                        </span>
                      )}
                    </div>
                  )}
                </div>

                {tc.diffs.length > 0 && (
                  <div className="pt-1.5 border-t border-black/[0.05] dark:border-white/[0.06] space-y-1">
                    {tc.diffs.map((d, idx) => (
                      <div
                        key={idx}
                        className={`text-[11.5px] selectable-text ${
                          d.severity === 'fatal'
                            ? 'text-[#DC2626] dark:text-[#FF6961]'
                            : 'text-[#B45309] dark:text-[#FFB340]'
                        }`}
                      >
                        • {d.message}
                      </div>
                    ))}
                  </div>
                )}
              </div>
            ))
          )}
        </div>
      ) : filter === 'deterministic' ? (
        <div className="rounded-[10px] macos-card divide-y divide-black/[0.05] dark:divide-white/[0.06]">
          {report.deterministic_findings.length === 0 ? (
            <div className="py-8 text-center text-[12px] text-[#8E8E93]">无形式预警</div>
          ) : (
            report.deterministic_findings.map((df) => (
              <div
                key={df.finding_id}
                onClick={() => onInspectEvidence(null, df.section_id)}
                className="p-3 hover:bg-black/[0.022] dark:hover:bg-white/[0.03] cursor-pointer flex items-start justify-between gap-2.5 transition-colors"
              >
                <div className="space-y-1 min-w-0">
                  <div className="flex items-center gap-1.5">
                    <ShieldAlert
                      className={`w-3.5 h-3.5 shrink-0 ${
                        df.severity === 'fatal'
                          ? 'text-[#FF3B30] dark:text-[#FF453A]'
                          : 'text-[#FF9500] dark:text-[#FF9F0A]'
                      }`}
                    />
                    <span className="text-[12.5px] font-medium text-[#1D1D1F] dark:text-[#F5F5F7]">
                      {df.title}
                    </span>
                  </div>
                  <div className="text-[11.5px] text-[#6E6E73] dark:text-[#98989D] selectable-text">
                    {df.detail}
                  </div>
                  <div className="text-[11px] text-[#8E8E93] truncate">{df.breadcrumb}</div>
                </div>
                <span className="text-[10.5px] text-[#8E8E93] macos-well px-1.5 py-0.5 rounded-[4px] shrink-0 tabular-nums">
                  {df.page_hint}
                </span>
              </div>
            ))
          )}
        </div>
      ) : (
        <div className="rounded-[10px] macos-card divide-y divide-black/[0.05] dark:divide-white/[0.06]">
          {filteredItems.length === 0 ? (
            <div className="py-8 text-center text-[12px] text-[#8E8E93]">无匹配项</div>
          ) : (
            filteredItems.map((it) => (
              <div
                key={it.item_id}
                onClick={() => onInspectEvidence(it, it.matched_sections[0]?.section_id)}
                className="p-3 hover:bg-black/[0.022] dark:hover:bg-white/[0.03] cursor-pointer transition-colors space-y-1.5"
              >
                <div className="flex items-center justify-between gap-2">
                  <div className="flex items-center gap-1.5 min-w-0">
                    {it.run_status === 'failed' ? (
                      <AlertTriangle className="w-[15px] h-[15px] text-[#FF3B30] dark:text-[#FF453A] shrink-0" />
                    ) : it.compliance_status === 'passed' ? (
                      <CheckCircle2 className="w-[15px] h-[15px] text-[#34C759] dark:text-[#30D158] shrink-0" />
                    ) : it.compliance_status === 'partial' ? (
                      <AlertTriangle className="w-[15px] h-[15px] text-[#FF9500] dark:text-[#FF9F0A] shrink-0" />
                    ) : it.compliance_status === 'missing' ? (
                      <XCircle className="w-[15px] h-[15px] text-[#FF3B30] dark:text-[#FF453A] shrink-0" />
                    ) : (
                      <Circle className="w-[15px] h-[15px] text-[#C7C7CC] dark:text-[#48484A] shrink-0" />
                    )}
                    <span className="text-[12.5px] font-semibold text-[#1D1D1F] dark:text-[#F5F5F7] truncate">
                      {it.title}
                    </span>
                  </div>
                  <div className="flex items-center gap-1.5 shrink-0">
                    {it.matched_sections[0] && (
                      <span className="text-[10.5px] text-[#6E6E73] dark:text-[#98989D] macos-well px-1.5 py-0.5 rounded-[4px] tabular-nums">
                        {it.matched_sections[0].page_label}
                      </span>
                    )}
                    <ChevronRight className="w-3.5 h-3.5 text-[#C7C7CC] dark:text-[#48484A]" />
                  </div>
                </div>

                <div className="text-[12px] text-[#3A3A3C] dark:text-[#D1D1D6] leading-snug selectable-text">
                  {it.conclusion || it.requirement_text}
                </div>

                {it.remediation && it.compliance_status !== 'passed' && (
                  <div className="text-[11.5px] text-[#B45309] dark:text-[#FFB340] bg-[#FF9500]/[0.08] dark:bg-[#FF9F0A]/[0.12] border border-[#FF9500]/15 dark:border-[#FF9F0A]/20 px-2.5 py-1.5 rounded-[6px] selectable-text">
                    {it.remediation}
                  </div>
                )}
              </div>
            ))
          )}
        </div>
      )}
    </div>
  );
};
