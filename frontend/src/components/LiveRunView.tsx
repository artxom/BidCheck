import React, { useState, useRef, useLayoutEffect } from 'react';
import {
  CheckCircle2,
  AlertTriangle,
  XCircle,
  Loader2,
  Circle,
  Eye,
  ChevronRight,
  ChevronDown,
  ShieldAlert,
  Check,
  Award,
} from 'lucide-react';
import {
  CATEGORY_LABELS,
  type CategoryType,
  type ChecklistItem,
  type DeterministicFinding,
  type ScoringCriterionItem,
  type ScoringPlan,
} from '../types';

interface LiveRunViewProps {
  checklist: ChecklistItem[];
  scoringPlan?: ScoringPlan | null;
  deterministicFindings: DeterministicFinding[];
  isRunning: boolean;
  readOnly?: boolean;
  isActive?: boolean;
  selectedItemId?: string | null;
  selectedCriterionId?: string | null;
  onToggleItem: (itemId: string, enabled: boolean) => void;
  onInspectEvidence: (
    item: ChecklistItem | null,
    sectionId?: string,
    finding?: DeterministicFinding | null,
  ) => void;
  onInspectCriterion?: (criterion: ScoringCriterionItem, sectionId?: string) => void;
}

const ORDERED_CATEGORIES: CategoryType[] = [
  'qualification',
  'commercial_scoring',
  'technical_scoring',
  'procurement_req',
  'format_redline',
];

function stripUnverifiedPrefix(text: string): string {
  return text.replace(/^(?:【原文引用未核实】\s*)+/, '').trim();
}

function mandatorySymbol(it: ChecklistItem): '★' | '▲' | null {
  if (!it.is_mandatory) return null;
  if (
    it.risk_level !== 'fatal' &&
    (it.title.includes('▲') || it.requirement_text.includes('▲')) &&
    !it.title.includes('★')
  ) {
    return '▲';
  }
  return '★';
}

export const LiveRunView: React.FC<LiveRunViewProps> = ({
  checklist,
  scoringPlan,
  deterministicFindings,
  isRunning,
  readOnly = false,
  isActive = true,
  selectedItemId = null,
  selectedCriterionId = null,
  onToggleItem,
  onInspectEvidence,
  onInspectCriterion,
}) => {
  const [showDet, setShowDet] = useState(true);
  const [showScoring, setShowScoring] = useState(true);
  const scrollContainerRef = useRef<HTMLDivElement>(null);
  const scrollTopRef = useRef(0);

  useLayoutEffect(() => {
    if (isActive && scrollContainerRef.current && scrollTopRef.current > 0) {
      scrollContainerRef.current.scrollTop = scrollTopRef.current;
    }
  }, [isActive]);

  if (
    checklist.length === 0 &&
    deterministicFindings.length === 0 &&
    (!scoringPlan || scoringPlan.criteria.length === 0)
  ) {
    return (
      <div className="h-full flex items-center justify-center text-[12px] text-[#6E6E73] dark:text-[#98989D]">
        待生成清单
      </div>
    );
  }

  const renderStatusIcon = (it: ChecklistItem) => {
    if (!it.enabled) {
      return <Circle className="w-[15px] h-[15px] text-[#C7C7CC] dark:text-[#48484A] shrink-0" />;
    }
    if (it.run_status === 'running') {
      return (
        <Loader2 className="w-[15px] h-[15px] text-[#007AFF] dark:text-[#0A84FF] animate-spin shrink-0" />
      );
    }
    if (it.run_status === 'failed') {
      return (
        <AlertTriangle className="w-[15px] h-[15px] text-[#DC2626] dark:text-[#FF6961] shrink-0" />
      );
    }
    if (it.compliance_status === 'passed') {
      return (
        <CheckCircle2 className="w-[15px] h-[15px] text-[#15803D] dark:text-[#30D158] shrink-0" />
      );
    }
    if (it.compliance_status === 'partial') {
      return (
        <AlertTriangle className="w-[15px] h-[15px] text-[#B45309] dark:text-[#FFB340] shrink-0" />
      );
    }
    if (it.compliance_status === 'missing') {
      return <XCircle className="w-[15px] h-[15px] text-[#DC2626] dark:text-[#FF6961] shrink-0" />;
    }
    return <Circle className="w-[15px] h-[15px] text-[#C7C7CC] dark:text-[#48484A] shrink-0" />;
  };

  const renderRiskTag = (risk: ChecklistItem['risk_level']) => {
    if (risk === 'fatal') {
      return (
        <span className="px-1.5 py-[0.5px] rounded-[4px] bg-[#FF3B30]/10 dark:bg-[#FF453A]/18 text-[#B91C1C] dark:text-[#FF6961] text-[10px] font-semibold shrink-0">
          红线
        </span>
      );
    }
    if (risk === 'score_loss') {
      return (
        <span className="px-1.5 py-[0.5px] rounded-[4px] bg-[#FF9500]/12 dark:bg-[#FF9F0A]/18 text-[#92400E] dark:text-[#FFB340] text-[10px] font-semibold shrink-0">
          评分
        </span>
      );
    }
    return (
      <span className="px-1.5 py-[0.5px] rounded-[4px] bg-black/[0.05] dark:bg-white/[0.08] text-[#515154] dark:text-[#AEAEB2] text-[10px] font-medium shrink-0">
        形式
      </span>
    );
  };

  return (
    <div
      ref={scrollContainerRef}
      onScroll={(e) => {
        scrollTopRef.current = e.currentTarget.scrollTop;
      }}
      className="flex-1 overflow-y-auto p-3.5 space-y-3.5 selectable-text print-scroll-reset"
    >
      {/* Deterministic Scanners Collapsible Card */}
      {deterministicFindings.length > 0 && (
        <div className="rounded-[10px] macos-card overflow-hidden print-avoid-break">
          <button
            type="button"
            onClick={() => setShowDet((v) => !v)}
            className="w-full px-3 py-2 flex items-center justify-between bg-[#FF9500]/[0.06] dark:bg-[#FF9F0A]/[0.08] border-b border-black/[0.05] dark:border-white/[0.06] text-left"
          >
            <div className="flex items-center gap-2 text-[12px] font-semibold text-[#1D1D1F] dark:text-[#F5F5F7]">
              <ShieldAlert className="w-3.5 h-3.5 text-[#B45309] dark:text-[#FFB340]" />
              <span>形式预警</span>
              <span className="px-1.5 py-[0.5px] rounded-full bg-[#FF9500]/15 dark:bg-[#FF9F0A]/20 text-[#92400E] dark:text-[#FFB340] text-[10px] tabular-nums">
                {deterministicFindings.length}
              </span>
            </div>
            {showDet ? (
              <ChevronDown className="w-3.5 h-3.5 text-[#6E6E73] dark:text-[#98989D]" />
            ) : (
              <ChevronRight className="w-3.5 h-3.5 text-[#6E6E73] dark:text-[#98989D]" />
            )}
          </button>

          {showDet && (
            <div className="divide-y divide-black/[0.05] dark:divide-white/[0.06] max-h-52 overflow-y-auto">
              {deterministicFindings.map((df) => (
                <div
                  key={df.finding_id}
                  onClick={() => onInspectEvidence(null, df.section_id, df)}
                  className="px-3 py-2 hover:bg-black/[0.025] dark:hover:bg-white/[0.035] cursor-pointer flex items-center justify-between gap-2 transition-colors"
                >
                  <div className="flex items-center gap-2 min-w-0">
                    <span
                      className={`w-1.5 h-1.5 rounded-full shrink-0 ${
                        df.severity === 'fatal'
                          ? 'bg-[#FF3B30] dark:bg-[#FF453A]'
                          : df.severity === 'warning'
                            ? 'bg-[#FF9500] dark:bg-[#FF9F0A]'
                            : 'bg-[#007AFF] dark:bg-[#0A84FF]'
                      }`}
                    />
                    <span className="text-[12px] font-medium text-[#1D1D1F] dark:text-[#EAEAEF] truncate">
                      {df.title}
                    </span>
                  </div>
                  <span className="text-[10.5px] text-[#6E6E73] dark:text-[#98989D] macos-well px-1.5 py-0.5 rounded-[4px] shrink-0 tabular-nums">
                    {df.page_hint}
                  </span>
                </div>
              ))}
            </div>
          )}
        </div>
      )}

      {/* Live Dual Scoring Plan Section */}
      {scoringPlan && scoringPlan.criteria.length > 0 && (() => {
        const doneScoring = scoringPlan.criteria.filter((c) =>
          ['scored', 'estimated', 'not_evaluable'].includes(c.score_status),
        ).length;
        const failedScoring = scoringPlan.criteria.filter((c) => c.score_status === 'failed').length;
        return (
          <div className="rounded-[10px] macos-card overflow-hidden">
            <button
              type="button"
              onClick={() => setShowScoring((v) => !v)}
              className="w-full px-3 py-2 flex items-center justify-between bg-[#007AFF]/[0.05] dark:bg-[#0A84FF]/[0.1] border-b border-black/[0.05] dark:border-white/[0.06] text-left"
            >
              <div className="flex items-center gap-1.5 min-w-0 text-[12px] font-semibold text-[#1D1D1F] dark:text-[#F5F5F7]">
                <Award className="w-3.5 h-3.5 text-[#007AFF] dark:text-[#409CFF] shrink-0" />
                <span>评分表</span>
                <span
                  className={`px-1.5 py-[0.5px] rounded-[4px] text-[10px] font-medium shrink-0 ${
                    scoringPlan.source === 'industry_convention'
                      ? 'bg-[#FF9500]/12 dark:bg-[#FF9F0A]/18 text-[#92400E] dark:text-[#FFB340]'
                      : 'bg-[#007AFF]/12 dark:bg-[#0A84FF]/20 text-[#005FCC] dark:text-[#409CFF]'
                  }`}
                >
                  {scoringPlan.source_label}
                </span>
                <span className="text-[10.5px] font-normal text-[#6E6E73] dark:text-[#98989D] tabular-nums shrink-0">
                  {doneScoring}/{scoringPlan.criteria.length}
                </span>
                {failedScoring > 0 && (
                  <span className="px-1.5 py-[0.5px] rounded-[4px] bg-[#FF3B30]/10 dark:bg-[#FF453A]/18 text-[#B91C1C] dark:text-[#FF6961] text-[10px] font-semibold shrink-0 tabular-nums">
                    {failedScoring}异常
                  </span>
                )}
              </div>
              {showScoring ? (
                <ChevronDown className="w-3.5 h-3.5 text-[#6E6E73] dark:text-[#98989D] shrink-0" />
              ) : (
                <ChevronRight className="w-3.5 h-3.5 text-[#6E6E73] dark:text-[#98989D] shrink-0" />
              )}
            </button>

            {showScoring && (
              <div>
                {/* Compact Overall Dimension Weight Pills */}
                {scoringPlan.overall_dimensions.length > 0 && (
                  <div className="px-3 py-2 flex flex-wrap items-center gap-1.5 border-b border-black/[0.05] dark:border-white/[0.06] bg-black/[0.015] dark:bg-white/[0.02] tabular-nums">
                    {scoringPlan.overall_dimensions.map((d) => (
                      <span
                        key={d.dim_id}
                        className="px-2 py-0.5 rounded-[5px] macos-well text-[10.5px] text-[#515154] dark:text-[#AEAEB2]"
                      >
                        {d.name}{' '}
                        <strong className="font-semibold text-[#1D1D1F] dark:text-[#F5F5F7]">
                          {d.weighted_max_score}分
                        </strong>
                        {scoringPlan.scoring_mode === 'weighted' && d.weight < 0.999 && (
                          <span className="ml-0.5 text-[#6E6E73] dark:text-[#98989D]">
                            ({Math.round(d.weight * 100)}%)
                          </span>
                        )}
                      </span>
                    ))}
                  </div>
                )}

                <div className="divide-y divide-black/[0.05] dark:divide-white/[0.06]">
                  {scoringPlan.criteria.map((sc) => {
                    const isSelected = selectedCriterionId === sc.criterion_id;
                    return (
                      <div
                        key={sc.criterion_id}
                        title={sc.scoring_rules}
                        onClick={() => {
                          if (onInspectCriterion) {
                            onInspectCriterion(sc, sc.matched_sections[0]?.section_id);
                          } else if (sc.matched_sections[0]?.section_id) {
                            onInspectEvidence(null, sc.matched_sections[0].section_id);
                          }
                        }}
                        className={`px-3 py-2 hover:bg-black/[0.022] dark:hover:bg-white/[0.03] cursor-pointer transition-colors flex items-start justify-between gap-2 ${
                          isSelected ? 'bg-[#007AFF]/[0.07] dark:bg-[#0A84FF]/[0.14]' : ''
                        }`}
                      >
                        <div className="flex items-start gap-2 min-w-0">
                          <div className="mt-[2px]">
                            {sc.score_status === 'running' ? (
                              <Loader2 className="w-[14px] h-[14px] text-[#007AFF] dark:text-[#0A84FF] animate-spin shrink-0" />
                            ) : sc.score_status === 'failed' ? (
                              <AlertTriangle className="w-[14px] h-[14px] text-[#DC2626] dark:text-[#FF6961] shrink-0" />
                            ) : ['scored', 'estimated'].includes(sc.score_status) ? (
                              <CheckCircle2 className="w-[14px] h-[14px] text-[#15803D] dark:text-[#30D158] shrink-0" />
                            ) : (
                              <Circle className="w-[14px] h-[14px] text-[#C7C7CC] dark:text-[#48484A] shrink-0" />
                            )}
                          </div>
                          <div className="min-w-0">
                            <div className="flex items-center gap-1.5 min-w-0">
                              <span className="px-1.5 py-[0.5px] rounded-[4px] bg-black/[0.05] dark:bg-white/[0.08] text-[#515154] dark:text-[#AEAEB2] text-[10px] shrink-0">
                                {sc.table_type === 'technical' ? '技术' : sc.category || '总评'}
                              </span>
                              <span className="text-[12px] font-medium text-[#1D1D1F] dark:text-[#F5F5F7] truncate">
                                {sc.title}
                              </span>
                              {sc.score_status === 'failed' && (
                                <span className="px-1.5 py-[0.5px] rounded-[4px] bg-[#FF3B30]/10 dark:bg-[#FF453A]/18 text-[#B91C1C] dark:text-[#FF6961] text-[10px] font-semibold shrink-0">
                                  异常
                                </span>
                              )}
                              {sc.score_status === 'estimated' && (
                                <span className="px-1.5 py-[0.5px] rounded-[4px] bg-[#FF9500]/12 dark:bg-[#FF9F0A]/18 text-[#92400E] dark:text-[#FFB340] text-[10px] font-medium shrink-0">
                                  估算
                                </span>
                              )}
                              {sc.score_status === 'not_evaluable' && (
                                <span className="px-1.5 py-[0.5px] rounded-[4px] bg-black/[0.06] dark:bg-white/[0.1] text-[#6E6E73] dark:text-[#98989D] text-[10px] shrink-0">
                                  待现场
                                </span>
                              )}
                            </div>
                            {sc.rationale && (
                              <div className="text-[11px] text-[#6E6E73] dark:text-[#98989D] line-clamp-1 mt-0.5">
                                {sc.rationale}
                              </div>
                            )}
                          </div>
                        </div>
                        <span
                          className={`text-[11px] font-semibold tabular-nums shrink-0 macos-well px-1.5 py-0.5 rounded-[4px] ${
                            sc.score_status === 'failed'
                              ? 'text-[#B91C1C] dark:text-[#FF6961]'
                              : sc.score_status === 'not_evaluable'
                                ? 'text-[#6E6E73] dark:text-[#98989D]'
                                : 'text-[#1D1D1F] dark:text-[#F5F5F7]'
                          }`}
                        >
                          {sc.score_status === 'failed'
                            ? `异常/${sc.max_score}`
                            : sc.score_status === 'not_evaluable'
                              ? `待现场/${sc.max_score}`
                              : sc.awarded_score !== null
                                ? `${sc.awarded_score}/${sc.max_score}`
                                : `${sc.max_score}分`}
                        </span>
                      </div>
                    );
                  })}
                </div>
              </div>
            )}
          </div>
        );
      })()}

      {/* Categorized Checklist Items */}
      {ORDERED_CATEGORIES.map((cat) => {
        const items = checklist.filter((it) => it.category === cat);
        if (items.length === 0) return null;
        const doneCnt = items.filter((it) => it.run_status === 'completed').length;

        return (
          <div key={cat} className="space-y-1.5">
            <div className="px-1 flex items-center justify-between text-[11px] font-semibold text-[#515154] dark:text-[#AEAEB2]">
              <span>{CATEGORY_LABELS[cat]}</span>
              <span className="tabular-nums font-normal text-[#6E6E73] dark:text-[#98989D]">
                {doneCnt}/{items.length}
              </span>
            </div>

            <div className="rounded-[10px] macos-card divide-y divide-black/[0.05] dark:divide-white/[0.06] overflow-hidden">
              {items.map((it) => {
                const canToggle = !isRunning && !readOnly && it.run_status === 'pending';
                const isSelected = selectedItemId === it.item_id;
                const sym = mandatorySymbol(it);
                const cleanConclusion = it.conclusion ? stripUnverifiedPrefix(it.conclusion) : '';
                return (
                  <div
                    key={it.item_id}
                    title={it.requirement_text}
                    onClick={() => onInspectEvidence(it, it.matched_sections[0]?.section_id)}
                    className={`px-3 py-2 hover:bg-black/[0.022] dark:hover:bg-white/[0.03] cursor-pointer transition-colors ${
                      !it.enabled ? 'opacity-45' : ''
                    } ${isSelected ? 'bg-[#007AFF]/[0.07] dark:bg-[#0A84FF]/[0.14]' : ''}`}
                  >
                    <div className="flex items-start gap-2.5">
                      {canToggle ? (
                        <button
                          type="button"
                          aria-label={it.enabled ? `跳过 ${it.title}` : `启用 ${it.title}`}
                          onClick={(e) => {
                            e.stopPropagation();
                            onToggleItem(it.item_id, !it.enabled);
                          }}
                          className={`mt-[2px] w-[15px] h-[15px] rounded-[4px] flex items-center justify-center shrink-0 transition-all ${
                            it.enabled
                              ? 'macos-btn-primary'
                              : 'macos-well border border-black/[0.16] dark:border-white/[0.18]'
                          }`}
                        >
                          {it.enabled && <Check className="w-2.5 h-2.5 stroke-[3] text-white" />}
                        </button>
                      ) : (
                        <div className="mt-[2px]">{renderStatusIcon(it)}</div>
                      )}

                      <div className="flex-1 min-w-0">
                        <div className="flex items-center justify-between gap-2">
                          <div className="flex items-center gap-1.5 min-w-0">
                            {renderRiskTag(it.risk_level)}
                            {sym && !it.title.includes(sym) && (
                              <span
                                title={sym === '★' ? '强制实质性条款' : '关键评分条款'}
                                className={`text-[11px] font-bold shrink-0 ${
                                  sym === '★'
                                    ? 'text-[#B91C1C] dark:text-[#FF6961]'
                                    : 'text-[#92400E] dark:text-[#FFB340]'
                                }`}
                              >
                                {sym}
                              </span>
                            )}
                            <span className="text-[12.5px] font-medium text-[#1D1D1F] dark:text-[#F5F5F7] truncate">
                              {it.title}
                            </span>
                            {it.quote_verified === false && (
                              <span
                                title={it.verification_note || '原文引用未核实'}
                                className="px-1.5 py-[0.5px] rounded-[4px] bg-[#FF9500]/12 dark:bg-[#FF9F0A]/18 text-[#92400E] dark:text-[#FFB340] text-[10px] font-medium shrink-0"
                              >
                                未核实
                              </span>
                            )}
                            {(it.vision_verified || it.requires_vision) && (
                              <Eye
                                className={`w-3.5 h-3.5 shrink-0 ${
                                  it.vision_verified
                                    ? 'text-[#005FCC] dark:text-[#409CFF]'
                                    : 'text-[#6E6E73] dark:text-[#98989D]'
                                }`}
                              />
                            )}
                          </div>

                          {it.matched_sections[0] ? (
                            <span className="text-[10.5px] text-[#515154] dark:text-[#AEAEB2] macos-well px-1.5 py-0.5 rounded-[4px] shrink-0 tabular-nums">
                              {it.matched_sections[0].page_label}
                            </span>
                          ) : (
                            it.tender_source && (
                              <span className="text-[10.5px] text-[#6E6E73] dark:text-[#98989D] truncate max-w-[96px] shrink-0">
                                {it.tender_source}
                              </span>
                            )
                          )}
                        </div>

                        {cleanConclusion && (
                          <div className="text-[11.5px] text-[#515154] dark:text-[#AEAEB2] line-clamp-1 mt-0.5 leading-snug">
                            {cleanConclusion}
                          </div>
                        )}

                        {it.vision_note && (
                          <div className="text-[11px] text-[#005FCC] dark:text-[#409CFF] mt-0.5 truncate">
                            {it.vision_note}
                          </div>
                        )}
                      </div>
                    </div>
                  </div>
                );
              })}
            </div>
          </div>
        );
      })}
    </div>
  );
};
