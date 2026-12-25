import React from 'react';
import { LiveRunView } from './LiveRunView';
import { ReportView } from './ReportView';
import { EvidenceView } from './EvidenceView';
import type {
  ChecklistItem,
  DeterministicFinding,
  InspectionReport,
  OutlineSectionLite,
  ScoringCriterionItem,
  ScoringPlan,
} from '../types';

export type InspectorTab = 'live' | 'report' | 'evidence';

interface InspectorPaneProps {
  projectId: string;
  exportedAt?: string;
  activeTab: InspectorTab;
  onChangeTab: (t: InspectorTab) => void;
  checklist: ChecklistItem[];
  scoringPlan?: ScoringPlan | null;
  report: InspectionReport | null;
  deterministicFindings: DeterministicFinding[];
  outline: OutlineSectionLite[];
  isRunning: boolean;
  selectedItem: ChecklistItem | null;
  selectedCriterion?: ScoringCriterionItem | null;
  selectedFinding?: DeterministicFinding | null;
  selectedSectionId: string | null;
  onToggleItem: (itemId: string, enabled: boolean) => void;
  onInspectEvidence: (
    item: ChecklistItem | null,
    sectionId?: string,
    finding?: DeterministicFinding | null,
  ) => void;
  onInspectCriterion?: (criterion: ScoringCriterionItem, sectionId?: string) => void;
  onSelectSectionId: (secId: string) => void;
  readOnly?: boolean;
  fullWidth?: boolean;
  splitPane?: boolean;
}

export const InspectorPane: React.FC<InspectorPaneProps> = ({
  projectId,
  exportedAt,
  activeTab,
  onChangeTab,
  checklist,
  scoringPlan = null,
  report,
  deterministicFindings,
  outline,
  isRunning,
  selectedItem,
  selectedCriterion = null,
  selectedFinding = null,
  selectedSectionId,
  onToggleItem,
  onInspectEvidence,
  onInspectCriterion,
  onSelectSectionId,
  readOnly = false,
  fullWidth = false,
  splitPane = false,
}) => {
  const totalLiveBadge = checklist.length + (scoringPlan?.criteria?.length ?? 0);
  const issueBadge = report ? report.partial_count + report.missing_count : undefined;

  if (splitPane) {
    const leftTab: 'report' | 'live' =
      activeTab === 'live' ? 'live' : report ? 'report' : 'live';
    const leftTabs: { key: 'report' | 'live'; label: string; badge?: number }[] = [
      { key: 'report', label: '报告', badge: issueBadge },
      { key: 'live', label: '清单', badge: totalLiveBadge || undefined },
    ];
    const activeContextTitle = selectedItem
      ? `${selectedItem.item_id} · ${selectedItem.title}`
      : selectedCriterion
        ? `${selectedCriterion.criterion_id} · ${selectedCriterion.title}`
        : selectedFinding
          ? selectedFinding.title
          : null;

    return (
      <div className="flex-1 min-w-0 flex h-full min-h-0 bg-[#F6F6F8] dark:bg-[#18181B] print-flow">
        {/* Left Split Pane: Report / Checklist */}
        <aside className="w-[52%] min-w-[440px] border-r border-black/[0.075] dark:border-white/[0.075] flex flex-col h-full min-h-0 print-only-full">
          <div className="h-[52px] px-3.5 border-b border-black/[0.065] dark:border-white/[0.075] flex items-center justify-center bg-white/60 dark:bg-[#1E1E22]/60 backdrop-blur-md shrink-0 print-hidden select-none">
            <div
              role="tablist"
              aria-label="报告与清单切换"
              className="w-full max-w-[230px] macos-segmented p-[2px] rounded-[8px] grid grid-cols-2 gap-0.5"
            >
              {leftTabs.map((t) => {
                const active = leftTab === t.key;
                return (
                  <button
                    key={t.key}
                    type="button"
                    role="tab"
                    aria-selected={active}
                    onClick={() => onChangeTab(t.key)}
                    className={`h-[25px] rounded-[6px] text-[12px] font-medium flex items-center justify-center gap-1.5 transition-all tabular-nums ${
                      active
                        ? 'macos-segmented-active text-[#1D1D1F] dark:text-[#F5F5F7]'
                        : 'text-[#515154] dark:text-[#98989D] hover:text-[#1D1D1F] dark:hover:text-[#F5F5F7]'
                    }`}
                  >
                    <span>{t.label}</span>
                    {t.badge !== undefined && t.badge > 0 && (
                      <span
                        className={`px-1.5 py-[0.5px] rounded-full text-[10px] font-semibold ${
                          t.key === 'report'
                            ? 'bg-[#FF9500]/15 dark:bg-[#FF9F0A]/20 text-[#92400E] dark:text-[#FFB340]'
                            : 'bg-black/[0.06] dark:bg-white/[0.1] text-[#515154] dark:text-[#AEAEB2]'
                        }`}
                      >
                        {t.badge}
                      </span>
                    )}
                  </button>
                );
              })}
            </div>
          </div>

          <div className={leftTab === 'live' ? 'flex-1 flex flex-col min-h-0 print-flow' : 'hidden'}>
            <LiveRunView
              checklist={checklist}
              scoringPlan={scoringPlan}
              deterministicFindings={deterministicFindings}
              isRunning={isRunning}
              readOnly={readOnly}
              isActive={leftTab === 'live'}
              selectedItemId={selectedItem?.item_id ?? null}
              selectedCriterionId={selectedCriterion?.criterion_id ?? null}
              onToggleItem={onToggleItem}
              onInspectEvidence={onInspectEvidence}
              onInspectCriterion={onInspectCriterion}
            />
          </div>

          <div className={leftTab === 'report' ? 'flex-1 flex flex-col min-h-0 print-flow' : 'hidden'}>
            <ReportView
              projectId={projectId}
              exportedAt={exportedAt}
              report={report}
              checklist={checklist}
              scoringPlan={scoringPlan}
              isActive={leftTab === 'report'}
              splitPaneMode
              selectedItemId={selectedItem?.item_id ?? null}
              selectedCriterionId={selectedCriterion?.criterion_id ?? null}
              selectedFindingId={selectedFinding?.finding_id ?? null}
              onInspectEvidence={onInspectEvidence}
              onInspectCriterion={onInspectCriterion}
            />
          </div>
        </aside>

        {/* Right Split Pane: Live-Synced Evidence Reader */}
        <section className="flex-1 min-w-[380px] flex flex-col h-full min-h-0 bg-[#F6F6F8] dark:bg-[#18181B] print-hidden">
          <div className="h-[52px] px-3.5 border-b border-black/[0.065] dark:border-white/[0.075] flex items-center justify-between gap-2 bg-white/60 dark:bg-[#1E1E22]/60 backdrop-blur-md shrink-0 select-none">
            <div className="flex items-center gap-2 min-w-0">
              <span className="px-2 py-0.5 rounded-[6px] macos-well text-[11.5px] font-semibold text-[#1D1D1F] dark:text-[#F5F5F7] shrink-0">
                原文
              </span>
              {activeContextTitle ? (
                <span
                  title={activeContextTitle}
                  className="text-[12px] text-[#515154] dark:text-[#AEAEB2] truncate"
                >
                  {activeContextTitle}
                </span>
              ) : (
                <span className="text-[11.5px] text-[#6E6E73] dark:text-[#98989D] truncate">
                  响应文件对照
                </span>
              )}
            </div>
            {outline.length > 0 && (
              <span className="text-[11px] text-[#6E6E73] dark:text-[#98989D] tabular-nums shrink-0">
                {outline.length} 节
              </span>
            )}
          </div>

          <EvidenceView
            projectId={projectId}
            selectedItem={selectedItem}
            selectedCriterion={selectedCriterion}
            selectedFinding={selectedFinding}
            selectedSectionId={selectedSectionId}
            outline={outline}
            deterministicFindings={deterministicFindings}
            onSelectSectionId={onSelectSectionId}
          />
        </section>
      </div>
    );
  }

  const tabs: { key: InspectorTab; label: string; badge?: number }[] = [
    { key: 'live', label: '实况', badge: totalLiveBadge || undefined },
    {
      key: 'report',
      label: '报告',
      badge: issueBadge,
    },
    { key: 'evidence', label: '原文' },
  ];

  return (
    <aside
      className={
        fullWidth
          ? 'flex-1 min-w-0 bg-[#F6F6F8] dark:bg-[#18181B] flex flex-col h-full min-h-0 print-only-full'
          : 'w-[45%] max-w-[660px] min-w-[320px] bg-[#F6F6F8] dark:bg-[#18181B] flex flex-col h-full min-h-0 print-only-full'
      }
    >
      {/* macOS Segmented Control Header */}
      <div className="h-[52px] px-3.5 border-b border-black/[0.065] dark:border-white/[0.075] flex items-center justify-center bg-white/60 dark:bg-[#1E1E22]/60 backdrop-blur-md shrink-0 print-hidden select-none">
        <div
          role="tablist"
          aria-label="检查面板"
          className="w-full max-w-[300px] macos-segmented p-[2px] rounded-[8px] grid grid-cols-3 gap-0.5"
        >
          {tabs.map((t) => {
            const active = activeTab === t.key;
            return (
              <button
                key={t.key}
                type="button"
                role="tab"
                aria-selected={active}
                onClick={() => onChangeTab(t.key)}
                className={`h-[25px] rounded-[6px] text-[12px] font-medium flex items-center justify-center gap-1.5 transition-all tabular-nums ${
                  active
                    ? 'macos-segmented-active text-[#1D1D1F] dark:text-[#F5F5F7]'
                    : 'text-[#515154] dark:text-[#98989D] hover:text-[#1D1D1F] dark:hover:text-[#F5F5F7]'
                }`}
              >
                <span>{t.label}</span>
                {t.badge !== undefined && t.badge > 0 && (
                  <span
                    className={`px-1.5 py-[0.5px] rounded-full text-[10px] font-semibold ${
                      t.key === 'report'
                        ? 'bg-[#FF9500]/15 dark:bg-[#FF9F0A]/20 text-[#92400E] dark:text-[#FFB340]'
                        : 'bg-black/[0.06] dark:bg-white/[0.1] text-[#515154] dark:text-[#AEAEB2]'
                    }`}
                  >
                    {t.badge}
                  </span>
                )}
              </button>
            );
          })}
        </div>
      </div>

      {/* Keep LiveRunView & ReportView mounted via hidden CSS so filters & scrollTop never reset */}
      <div className={activeTab === 'live' ? 'flex-1 flex flex-col min-h-0 print-flow' : 'hidden'}>
        <LiveRunView
          checklist={checklist}
          scoringPlan={scoringPlan}
          deterministicFindings={deterministicFindings}
          isRunning={isRunning}
          readOnly={readOnly}
          isActive={activeTab === 'live'}
          selectedItemId={selectedItem?.item_id ?? null}
          selectedCriterionId={selectedCriterion?.criterion_id ?? null}
          onToggleItem={onToggleItem}
          onInspectEvidence={onInspectEvidence}
          onInspectCriterion={onInspectCriterion}
        />
      </div>

      <div className={activeTab === 'report' ? 'flex-1 flex flex-col min-h-0 print-flow' : 'hidden'}>
        <ReportView
          projectId={projectId}
          exportedAt={exportedAt}
          report={report}
          checklist={checklist}
          scoringPlan={scoringPlan}
          isActive={activeTab === 'report'}
          selectedItemId={selectedItem?.item_id ?? null}
          selectedCriterionId={selectedCriterion?.criterion_id ?? null}
          selectedFindingId={selectedFinding?.finding_id ?? null}
          onInspectEvidence={onInspectEvidence}
          onInspectCriterion={onInspectCriterion}
        />
      </div>

      {activeTab === 'evidence' && (
        <EvidenceView
          projectId={projectId}
          selectedItem={selectedItem}
          selectedCriterion={selectedCriterion}
          selectedFinding={selectedFinding}
          selectedSectionId={selectedSectionId}
          outline={outline}
          deterministicFindings={deterministicFindings}
          onSelectSectionId={onSelectSectionId}
          showBackToReport={Boolean(report)}
          onBackToReport={() => onChangeTab('report')}
        />
      )}
    </aside>
  );
};
