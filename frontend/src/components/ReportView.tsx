import React, { useState, useEffect, useLayoutEffect, useRef, useMemo, useCallback } from 'react';
import {
  CheckCircle2,
  AlertTriangle,
  XCircle,
  Circle,
  ChevronRight,
  ShieldAlert,
  Award,
  FileSpreadsheet,
  Search,
  X,
  Check,
  Copy,
  Eye,
} from 'lucide-react';
import {
  CATEGORY_LABELS,
  type CategoryType,
  type ChecklistItem,
  type DeterministicFinding,
  type InspectionReport,
  type ScoringCriterionItem,
  type ScoringPlan,
} from '../types';

interface ReportViewProps {
  projectId?: string;
  exportedAt?: string;
  report: InspectionReport | null;
  checklist: ChecklistItem[];
  scoringPlan?: ScoringPlan | null;
  isActive?: boolean;
  splitPaneMode?: boolean;
  selectedItemId?: string | null;
  selectedCriterionId?: string | null;
  selectedFindingId?: string | null;
  onInspectEvidence: (
    item: ChecklistItem | null,
    sectionId?: string,
    finding?: DeterministicFinding | null,
  ) => void;
  onInspectCriterion?: (criterion: ScoringCriterionItem, sectionId?: string) => void;
}

type FilterMode = 'issues' | 'scoring' | 'templates' | 'all' | 'fatal' | 'deterministic';
type StatusSubFilter = 'all' | 'passed' | 'partial' | 'missing';

function formatNum(v: number | null | undefined): string {
  if (v === null || v === undefined || Number.isNaN(v)) return '-';
  return Number.isInteger(v) ? String(v) : v.toFixed(1).replace(/\.0$/, '');
}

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

function scoreColorClass(ratePct: number): string {
  if (ratePct >= 85) return 'text-[#166534] dark:text-[#30D158]';
  if (ratePct >= 70) return 'text-[#005FCC] dark:text-[#409CFF]';
  if (ratePct >= 55) return 'text-[#92400E] dark:text-[#FFB340]';
  return 'text-[#B91C1C] dark:text-[#FF6961]';
}

function barColorClass(ratePct: number): string {
  if (ratePct >= 85) return 'bg-[#34C759] dark:bg-[#30D158]';
  if (ratePct >= 70) return 'bg-[#007AFF] dark:bg-[#0A84FF]';
  if (ratePct >= 55) return 'bg-[#FF9500] dark:bg-[#FF9F0A]';
  return 'bg-[#FF3B30] dark:bg-[#FF453A]';
}

function riskRank(risk: ChecklistItem['risk_level']): number {
  if (risk === 'fatal') return 0;
  if (risk === 'score_loss') return 1;
  return 2;
}

function statusRank(it: ChecklistItem): number {
  if (it.compliance_status === 'missing' || it.run_status === 'failed') return 0;
  if (it.compliance_status === 'partial') return 1;
  if (it.compliance_status === 'unchecked') return 2;
  return 3;
}

function compareChecklistItems(a: ChecklistItem, b: ChecklistItem): number {
  return (
    riskRank(a.risk_level) - riskRank(b.risk_level) ||
    (b.is_mandatory ? 1 : 0) - (a.is_mandatory ? 1 : 0) ||
    statusRank(a) - statusRank(b) ||
    a.order_index - b.order_index
  );
}

function isActionableCriterion(sc: ScoringCriterionItem): boolean {
  if (sc.score_status === 'failed') return true;
  if (sc.awarded_score !== null && sc.max_score > 0 && sc.awarded_score / sc.max_score < 0.85) {
    return true;
  }
  return false;
}

function loadFixedIds(storageKey: string): Set<string> {
  try {
    const raw = window.localStorage.getItem(storageKey);
    if (!raw) return new Set();
    const arr = JSON.parse(raw);
    if (Array.isArray(arr)) {
      return new Set(arr.filter((v): v is string => typeof v === 'string'));
    }
  } catch {
    // fallback to in-memory set when localStorage is restricted
  }
  return new Set();
}

function saveFixedIds(storageKey: string, ids: Set<string>): void {
  try {
    window.localStorage.setItem(storageKey, JSON.stringify(Array.from(ids)));
  } catch {
    // ignore quota or file:// sandbox errors
  }
}

async function copyTextSafe(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // fallback below
  }
  try {
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.setAttribute('readonly', '');
    ta.style.position = 'fixed';
    ta.style.opacity = '0';
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand('copy');
    ta.remove();
    return ok;
  } catch {
    return false;
  }
}

export const ReportView: React.FC<ReportViewProps> = ({
  projectId = 'default',
  exportedAt,
  report,
  checklist,
  scoringPlan,
  isActive = true,
  splitPaneMode = false,
  selectedItemId = null,
  selectedCriterionId = null,
  selectedFindingId = null,
  onInspectEvidence,
  onInspectCriterion,
}) => {
  const [filter, setFilter] = useState<FilterMode>('issues');
  const [statusSubFilter, setStatusSubFilter] = useState<StatusSubFilter>('all');
  const [categoryFilter, setCategoryFilter] = useState<string>('all');
  const [searchQuery, setSearchQuery] = useState('');
  const [onlyMandatory, setOnlyMandatory] = useState(false);
  const [onlyUnverified, setOnlyUnverified] = useState(false);
  const [onlyUnfixed, setOnlyUnfixed] = useState(false);
  const [includePassedFatal, setIncludePassedFatal] = useState(false);
  const [copiedNotice, setCopiedNotice] = useState(false);

  const storageKey = `bidguard-fixed:${projectId}:${exportedAt || 'live'}`;
  const [fixedIds, setFixedIds] = useState<Set<string>>(() => loadFixedIds(storageKey));

  const scrollContainerRef = useRef<HTMLDivElement>(null);
  const scrollTopRef = useRef(0);
  const searchInputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    setFixedIds(loadFixedIds(storageKey));
  }, [storageKey]);

  useLayoutEffect(() => {
    if (isActive && scrollContainerRef.current && scrollTopRef.current > 0) {
      scrollContainerRef.current.scrollTop = scrollTopRef.current;
    }
  }, [isActive]);

  const toggleFixed = useCallback(
    (key: string) => {
      setFixedIds((prev) => {
        const next = new Set(prev);
        if (next.has(key)) next.delete(key);
        else next.add(key);
        saveFixedIds(storageKey, next);
        return next;
      });
    },
    [storageKey],
  );

  const enabledItems = useMemo(() => checklist.filter((i) => i.enabled), [checklist]);
  const issueItems = useMemo(
    () =>
      enabledItems.filter(
        (it) =>
          it.compliance_status === 'partial' ||
          it.compliance_status === 'missing' ||
          it.run_status === 'failed',
      ),
    [enabledItems],
  );
  const fatalIssueItems = useMemo(
    () =>
      enabledItems.filter(
        (it) =>
          it.risk_level === 'fatal' &&
          (it.compliance_status !== 'passed' || it.run_status === 'failed'),
      ),
    [enabledItems],
  );
  const fatalPassedItems = useMemo(
    () =>
      enabledItems.filter(
        (it) =>
          it.risk_level === 'fatal' &&
          it.compliance_status === 'passed' &&
          it.run_status !== 'failed',
      ),
    [enabledItems],
  );

  const detFindings = report?.deterministic_findings ?? [];
  const fatalDetFindings = useMemo(
    () => detFindings.filter((df) => df.severity === 'fatal'),
    [detFindings],
  );
  const fatalRiskCount = fatalIssueItems.length + fatalDetFindings.length;
  const displayedFatalKpi =
    report ? (enabledItems.length > 0 ? fatalRiskCount : report.fatal_issue_count) : 0;

  const templateComparisons = report?.template_comparisons ?? [];
  const tplMismatchCount = templateComparisons.filter((t) => t.status !== 'consistent').length;
  const scoringSummary = report?.scoring_summary ?? null;
  const enabledCriteria = useMemo(
    () => (scoringPlan?.criteria ?? []).filter((c) => c.enabled),
    [scoringPlan],
  );

  const hasAnyMandatory = useMemo(
    () => enabledItems.some((i) => i.is_mandatory === true),
    [enabledItems],
  );
  const hasAnyUnverified = useMemo(
    () => enabledItems.some((i) => i.quote_verified === false),
    [enabledItems],
  );

  // Actionable remediation universe for live 已整改 X/Y counter
  const actionableKeys = useMemo(() => {
    const keys: string[] = [];
    for (const it of issueItems) keys.push(`chk:${it.item_id}`);
    for (const df of detFindings) keys.push(`det:${df.finding_id}`);
    for (const sc of enabledCriteria) {
      if (isActionableCriterion(sc)) keys.push(`sc:${sc.criterion_id}`);
    }
    return keys;
  }, [issueItems, detFindings, enabledCriteria]);

  const fixedActionableCount = useMemo(
    () => actionableKeys.filter((k) => fixedIds.has(k)).length,
    [actionableKeys, fixedIds],
  );

  const normalizedQuery = searchQuery.trim().toLowerCase();

  const matchesItemSearch = useCallback(
    (it: ChecklistItem): boolean => {
      if (!normalizedQuery) return true;
      const hay = [
        it.item_id,
        it.title,
        it.conclusion,
        it.remediation,
        it.requirement_text,
        it.tender_source,
        CATEGORY_LABELS[it.category] || it.category,
        ...it.matched_sections.map((m) => `${m.page_label} ${m.breadcrumb}`),
      ]
        .join(' ')
        .toLowerCase();
      return hay.includes(normalizedQuery);
    },
    [normalizedQuery],
  );

  const matchesFindingSearch = useCallback(
    (df: DeterministicFinding): boolean => {
      if (!normalizedQuery) return true;
      const hay = [df.title, df.detail, df.breadcrumb, df.page_hint, df.snippet]
        .join(' ')
        .toLowerCase();
      return hay.includes(normalizedQuery);
    },
    [normalizedQuery],
  );

  const matchesCriterionSearch = useCallback(
    (sc: ScoringCriterionItem): boolean => {
      if (!normalizedQuery) return true;
      const hay = [
        sc.criterion_id,
        sc.title,
        sc.category,
        sc.rationale,
        sc.improvement_tip,
        sc.scoring_rules,
        ...sc.matched_sections.map((m) => `${m.page_label} ${m.breadcrumb}`),
      ]
        .join(' ')
        .toLowerCase();
      return hay.includes(normalizedQuery);
    },
    [normalizedQuery],
  );

  // Filtered checklist rows
  const filteredChecklistItems = useMemo(() => {
    const base =
      filter === 'issues'
        ? issueItems
        : filter === 'fatal'
          ? includePassedFatal
            ? [...fatalIssueItems, ...fatalPassedItems]
            : fatalIssueItems
          : enabledItems;

    return base
      .filter((it) => {
        if (categoryFilter !== 'all' && it.category !== categoryFilter) return false;
        if (statusSubFilter === 'passed' && it.compliance_status !== 'passed') return false;
        if (statusSubFilter === 'partial' && it.compliance_status !== 'partial') return false;
        if (
          statusSubFilter === 'missing' &&
          it.compliance_status !== 'missing' &&
          it.run_status !== 'failed'
        ) {
          return false;
        }
        if (onlyMandatory && !it.is_mandatory) return false;
        if (onlyUnverified && it.quote_verified !== false) return false;
        if (onlyUnfixed && fixedIds.has(`chk:${it.item_id}`)) return false;
        return matchesItemSearch(it);
      })
      .slice()
      .sort(compareChecklistItems);
  }, [
    filter,
    issueItems,
    fatalIssueItems,
    fatalPassedItems,
    includePassedFatal,
    enabledItems,
    categoryFilter,
    statusSubFilter,
    onlyMandatory,
    onlyUnverified,
    onlyUnfixed,
    fixedIds,
    matchesItemSearch,
  ]);

  const filteredFatalDetFindings = useMemo(
    () =>
      fatalDetFindings.filter((df) => {
        if (onlyUnfixed && fixedIds.has(`det:${df.finding_id}`)) return false;
        return matchesFindingSearch(df);
      }),
    [fatalDetFindings, onlyUnfixed, fixedIds, matchesFindingSearch],
  );

  const filteredDetFindings = useMemo(
    () =>
      detFindings.filter((df) => {
        if (onlyUnfixed && fixedIds.has(`det:${df.finding_id}`)) return false;
        return matchesFindingSearch(df);
      }),
    [detFindings, onlyUnfixed, fixedIds, matchesFindingSearch],
  );

  const filteredCriteria = useMemo(
    () =>
      enabledCriteria.filter((sc) => {
        if (onlyUnfixed && fixedIds.has(`sc:${sc.criterion_id}`)) return false;
        return matchesCriterionSearch(sc);
      }),
    [enabledCriteria, onlyUnfixed, fixedIds, matchesCriterionSearch],
  );

  const techCriteria = useMemo(
    () => filteredCriteria.filter((c) => c.table_type === 'technical'),
    [filteredCriteria],
  );
  const overallCriteria = useMemo(
    () => filteredCriteria.filter((c) => c.table_type !== 'technical'),
    [filteredCriteria],
  );

  // Ordered keyboard-navigable entries for j/k navigation in split-pane mode
  const navigableEntries = useMemo(() => {
    type NavEntry =
      | { key: string; kind: 'item'; item: ChecklistItem }
      | { key: string; kind: 'criterion'; criterion: ScoringCriterionItem }
      | { key: string; kind: 'finding'; finding: DeterministicFinding };

    const entries: NavEntry[] = [];
    if (filter === 'scoring') {
      for (const sc of techCriteria) entries.push({ key: `sc:${sc.criterion_id}`, kind: 'criterion', criterion: sc });
      for (const sc of overallCriteria) entries.push({ key: `sc:${sc.criterion_id}`, kind: 'criterion', criterion: sc });
    } else if (filter === 'deterministic') {
      for (const df of filteredDetFindings) entries.push({ key: `det:${df.finding_id}`, kind: 'finding', finding: df });
    } else if (filter === 'fatal') {
      for (const it of filteredChecklistItems) entries.push({ key: `chk:${it.item_id}`, kind: 'item', item: it });
      for (const df of filteredFatalDetFindings) entries.push({ key: `det:${df.finding_id}`, kind: 'finding', finding: df });
    } else if (filter === 'issues' || filter === 'all') {
      for (const it of filteredChecklistItems) entries.push({ key: `chk:${it.item_id}`, kind: 'item', item: it });
    }
    return entries;
  }, [
    filter,
    techCriteria,
    overallCriteria,
    filteredDetFindings,
    filteredChecklistItems,
    filteredFatalDetFindings,
  ]);

  // Global keyboard shortcuts: `/` focuses search; `j`/`k` steps through items in split-pane mode
  useEffect(() => {
    if (!isActive || !report) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (document.querySelector('[data-lightbox-open="true"]')) return;
      const target = e.target as HTMLElement | null;
      const tag = target?.tagName?.toLowerCase();
      const isEditing =
        tag === 'input' || tag === 'textarea' || tag === 'select' || Boolean(target?.isContentEditable);

      if (e.key === '/' && !isEditing && !e.metaKey && !e.ctrlKey && !e.altKey) {
        e.preventDefault();
        searchInputRef.current?.focus();
        searchInputRef.current?.select();
        return;
      }

      if (!splitPaneMode || isEditing || e.metaKey || e.ctrlKey || e.altKey) return;
      if (e.key !== 'j' && e.key !== 'k') return;
      if (navigableEntries.length === 0) return;

      e.preventDefault();
      const activeKey = selectedItemId
        ? `chk:${selectedItemId}`
        : selectedCriterionId
          ? `sc:${selectedCriterionId}`
          : selectedFindingId
            ? `det:${selectedFindingId}`
            : null;
      const curIdx = activeKey ? navigableEntries.findIndex((entry) => entry.key === activeKey) : -1;
      const nextIdx =
        e.key === 'j'
          ? curIdx < 0
            ? 0
            : Math.min(navigableEntries.length - 1, curIdx + 1)
          : curIdx <= 0
            ? 0
            : curIdx - 1;
      const entry = navigableEntries[nextIdx];
      if (!entry) return;

      if (entry.kind === 'item') {
        onInspectEvidence(entry.item, entry.item.matched_sections[0]?.section_id);
      } else if (entry.kind === 'criterion') {
        if (onInspectCriterion) {
          onInspectCriterion(entry.criterion, entry.criterion.matched_sections[0]?.section_id);
        } else {
          onInspectEvidence(null, entry.criterion.matched_sections[0]?.section_id);
        }
      } else {
        onInspectEvidence(null, entry.finding.section_id, entry.finding);
      }

      const rowEl = scrollContainerRef.current?.querySelector(
        `[data-report-row-key="${entry.key}"]`,
      );
      rowEl?.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
    };

    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [
    isActive,
    report,
    splitPaneMode,
    navigableEntries,
    selectedItemId,
    selectedCriterionId,
    selectedFindingId,
    onInspectEvidence,
    onInspectCriterion,
  ]);

  const handleCopyRemediation = async () => {
    if (!report) return;
    const lines: string[] = [];
    const lotSuffix = report.target_lot ? `（${report.target_lot}标段）` : '';
    lines.push(`# ${report.project_name}${lotSuffix} — 标书整改清单`);
    lines.push(`封标结论：${report.verdict_label}（就绪度 ${report.readiness_score}/100）`);
    if (actionableKeys.length > 0) {
      lines.push(`当前整改进度：${fixedActionableCount}/${actionableKeys.length}`);
    }
    lines.push('');

    const unfixedFatalItems = fatalIssueItems
      .filter((it) => !fixedIds.has(`chk:${it.item_id}`))
      .slice()
      .sort(compareChecklistItems);
    const unfixedFatalDets = fatalDetFindings.filter((df) => !fixedIds.has(`det:${df.finding_id}`));

    if (unfixedFatalItems.length > 0 || unfixedFatalDets.length > 0) {
      lines.push('## 一、废标红线（优先处理）');
      for (const it of unfixedFatalItems) {
        const page = it.matched_sections[0]?.page_label ? ` [${it.matched_sections[0].page_label}]` : '';
        const fix = it.remediation || stripUnverifiedPrefix(it.conclusion) || it.requirement_text;
        lines.push(`- [ ] **${it.title}**${page}：${fix}`);
      }
      for (const df of unfixedFatalDets) {
        const page = df.page_hint ? ` [${df.page_hint}]` : '';
        lines.push(`- [ ] **${df.title}**${page}：${df.detail}`);
      }
      lines.push('');
    }

    const unfixedOtherIssues = issueItems
      .filter((it) => it.risk_level !== 'fatal' && !fixedIds.has(`chk:${it.item_id}`))
      .slice()
      .sort(compareChecklistItems);
    const unfixedLowCriteria = enabledCriteria.filter(
      (sc) => isActionableCriterion(sc) && !fixedIds.has(`sc:${sc.criterion_id}`),
    );

    if (unfixedOtherIssues.length > 0 || unfixedLowCriteria.length > 0) {
      lines.push('## 二、扣分与待补充项');
      for (const it of unfixedOtherIssues) {
        const page = it.matched_sections[0]?.page_label ? ` [${it.matched_sections[0].page_label}]` : '';
        const fix = it.remediation || stripUnverifiedPrefix(it.conclusion) || it.requirement_text;
        lines.push(`- [ ] **${it.title}**${page}：${fix}`);
      }
      for (const sc of unfixedLowCriteria) {
        const page = sc.matched_sections[0]?.page_label ? ` [${sc.matched_sections[0].page_label}]` : '';
        const scorePart =
          sc.score_status === 'failed'
            ? `（评分异常/${formatNum(sc.max_score)}分）`
            : `（${formatNum(sc.awarded_score)}/${formatNum(sc.max_score)}分）`;
        const tip = sc.improvement_tip || sc.rationale || '补充佐证材料以提升得分';
        lines.push(`- [ ] **${sc.title}**${scorePart}${page}：${tip}`);
      }
      lines.push('');
    }

    const unfixedOtherDets = detFindings.filter(
      (df) => df.severity !== 'fatal' && !fixedIds.has(`det:${df.finding_id}`),
    );
    if (unfixedOtherDets.length > 0) {
      lines.push('## 三、形式预警');
      for (const df of unfixedOtherDets) {
        const page = df.page_hint ? ` [${df.page_hint}]` : '';
        lines.push(`- [ ] **${df.title}**${page}：${df.detail}`);
      }
      lines.push('');
    }

    if (
      unfixedFatalItems.length === 0 &&
      unfixedFatalDets.length === 0 &&
      unfixedOtherIssues.length === 0 &&
      unfixedLowCriteria.length === 0 &&
      unfixedOtherDets.length === 0
    ) {
      lines.push('全部待整改项均已勾销完成。');
    }

    const ok = await copyTextSafe(lines.join('\n').trim());
    if (ok) {
      setCopiedNotice(true);
      window.setTimeout(() => setCopiedNotice(false), 2000);
    }
  };

  if (!report) {
    return (
      <div className="h-full flex items-center justify-center text-[12px] text-[#6E6E73] dark:text-[#98989D]">
        待生成报告
      </div>
    );
  }

  const verdictStyle =
    report.overall_verdict === 'ready'
      ? 'bg-[#34C759]/12 dark:bg-[#30D158]/18 border-[#34C759]/30 dark:border-[#30D158]/30 text-[#166534] dark:text-[#30D158]'
      : report.overall_verdict === 'needs_fix'
        ? 'bg-[#FF9500]/12 dark:bg-[#FF9F0A]/18 border-[#FF9500]/30 dark:border-[#FF9F0A]/30 text-[#92400E] dark:text-[#FFB340]'
        : 'bg-[#FF3B30]/12 dark:bg-[#FF453A]/18 border-[#FF3B30]/30 dark:border-[#FF453A]/30 text-[#B91C1C] dark:text-[#FF6961]';

  const gradeBadgeStyle = (grade: string, incomplete: boolean) => {
    if (incomplete) {
      return 'bg-[#FF9500]/12 dark:bg-[#FF9F0A]/18 text-[#92400E] dark:text-[#FFB340] border-[#FF9500]/30 dark:border-[#FF9F0A]/30';
    }
    if (grade === '优秀') {
      return 'bg-[#34C759]/12 dark:bg-[#30D158]/18 text-[#166534] dark:text-[#30D158] border-[#34C759]/30 dark:border-[#30D158]/30';
    }
    if (grade === '良好') {
      return 'bg-[#007AFF]/12 dark:bg-[#0A84FF]/18 text-[#005FCC] dark:text-[#409CFF] border-[#007AFF]/25 dark:border-[#0A84FF]/30';
    }
    if (grade === '中等') {
      return 'bg-[#FF9500]/12 dark:bg-[#FF9F0A]/18 text-[#92400E] dark:text-[#FFB340] border-[#FF9500]/30 dark:border-[#FF9F0A]/30';
    }
    return 'bg-[#FF3B30]/12 dark:bg-[#FF453A]/18 text-[#B91C1C] dark:text-[#FF6961] border-[#FF3B30]/30 dark:border-[#FF453A]/30';
  };

  const renderRiskPill = (risk: ChecklistItem['risk_level']) => {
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

  const renderFixCheckbox = (fixKey: string, label: string) => {
    const checked = fixedIds.has(fixKey);
    return (
      <button
        type="button"
        onClick={(e) => {
          e.stopPropagation();
          toggleFixed(fixKey);
        }}
        title={checked ? '取消已整改标记' : '标记为已整改'}
        aria-label={`${checked ? '取消已整改' : '标记已整改'}：${label}`}
        aria-pressed={checked}
        className={`mt-[2px] w-[15px] h-[15px] rounded-[4px] flex items-center justify-center shrink-0 transition-all print-hidden ${
          checked
            ? 'bg-[#15803D] dark:bg-[#30D158] text-white'
            : 'border border-black/[0.2] dark:border-white/[0.22] bg-white dark:bg-[#1B1B1E] hover:border-[#007AFF] dark:hover:border-[#0A84FF]'
        }`}
      >
        {checked && <Check className="w-2.5 h-2.5 stroke-[3]" />}
      </button>
    );
  };

  const renderChecklistRow = (it: ChecklistItem) => {
    const fixKey = `chk:${it.item_id}`;
    const isIssue =
      it.compliance_status === 'partial' ||
      it.compliance_status === 'missing' ||
      it.run_status === 'failed';
    const isFixed = isIssue && fixedIds.has(fixKey);
    const isSelected = selectedItemId === it.item_id;
    const sym = mandatorySymbol(it);
    const cleanConclusion = stripUnverifiedPrefix(it.conclusion || '');
    const catLabel = CATEGORY_LABELS[it.category] || it.category;

    return (
      <div
        key={it.item_id}
        data-report-row-key={fixKey}
        onClick={() => onInspectEvidence(it, it.matched_sections[0]?.section_id)}
        className={`p-3 hover:bg-black/[0.024] dark:hover:bg-white/[0.032] cursor-pointer transition-colors space-y-1.5 print-avoid-break ${
          isFixed ? 'opacity-55' : ''
        } ${isSelected ? 'bg-[#007AFF]/[0.07] dark:bg-[#0A84FF]/[0.14]' : ''}`}
      >
        <div className="flex items-start justify-between gap-2">
          <div className="flex items-start gap-2 min-w-0 flex-1">
            {isIssue && renderFixCheckbox(fixKey, it.title)}
            <div className="mt-[2px] shrink-0">
              {it.run_status === 'failed' ? (
                <AlertTriangle className="w-[15px] h-[15px] text-[#DC2626] dark:text-[#FF6961]" />
              ) : it.compliance_status === 'passed' ? (
                <CheckCircle2 className="w-[15px] h-[15px] text-[#15803D] dark:text-[#30D158]" />
              ) : it.compliance_status === 'partial' ? (
                <AlertTriangle className="w-[15px] h-[15px] text-[#B45309] dark:text-[#FFB340]" />
              ) : it.compliance_status === 'missing' ? (
                <XCircle className="w-[15px] h-[15px] text-[#DC2626] dark:text-[#FF6961]" />
              ) : (
                <Circle className="w-[15px] h-[15px] text-[#C7C7CC] dark:text-[#48484A]" />
              )}
            </div>
            <div className="min-w-0 flex-1">
              <div className="flex flex-wrap items-center gap-1.5 min-w-0">
                {renderRiskPill(it.risk_level)}
                <span className="px-1.5 py-[0.5px] rounded-[4px] bg-black/[0.045] dark:bg-white/[0.07] text-[#6E6E73] dark:text-[#98989D] text-[10px] font-medium shrink-0">
                  {catLabel}
                </span>
                {sym && !it.title.includes(sym) && (
                  <span
                    title={sym === '★' ? '强制实质性条款' : '关键评分条款'}
                    aria-label={sym === '★' ? '强制条款' : '关键条款'}
                    className={`text-[11px] font-bold shrink-0 ${
                      sym === '★'
                        ? 'text-[#B91C1C] dark:text-[#FF6961]'
                        : 'text-[#92400E] dark:text-[#FFB340]'
                    }`}
                  >
                    {sym}
                  </span>
                )}
                <span
                  className={`text-[12.5px] font-semibold text-[#1D1D1F] dark:text-[#F5F5F7] truncate ${
                    isFixed ? 'line-through' : ''
                  }`}
                >
                  {it.title}
                </span>
                {it.quote_verified === false && (
                  <span
                    title={it.verification_note || '原文引用未核实'}
                    className="px-1.5 py-[0.5px] rounded-[4px] bg-[#FF9500]/12 dark:bg-[#FF9F0A]/18 text-[#92400E] dark:text-[#FFB340] text-[10px] font-semibold shrink-0"
                  >
                    未核实
                  </span>
                )}
                {it.vision_verified && (
                  <span
                    title={it.vision_note || '已完成视觉验图'}
                    className="inline-flex items-center gap-0.5 px-1.5 py-[0.5px] rounded-[4px] bg-[#007AFF]/10 dark:bg-[#0A84FF]/18 text-[#005FCC] dark:text-[#409CFF] text-[10px] font-medium shrink-0"
                  >
                    <Eye className="w-2.5 h-2.5" />
                    <span>视觉已验</span>
                  </span>
                )}
              </div>
            </div>
          </div>

          <div className="flex items-center gap-1.5 shrink-0">
            {it.matched_sections[0] && (
              <span className="text-[10.5px] text-[#515154] dark:text-[#AEAEB2] macos-well px-1.5 py-0.5 rounded-[4px] tabular-nums">
                {it.matched_sections[0].page_label}
              </span>
            )}
            <ChevronRight className="w-3.5 h-3.5 text-[#AEAEB2] dark:text-[#636366] print-hidden" />
          </div>
        </div>

        <div className="text-[12px] text-[#3A3A3C] dark:text-[#D1D1D6] leading-snug selectable-text">
          {cleanConclusion || it.requirement_text}
        </div>

        {it.remediation && it.compliance_status !== 'passed' && (
          <div className="text-[11.5px] text-[#92400E] dark:text-[#FFB340] bg-[#FF9500]/[0.08] dark:bg-[#FF9F0A]/[0.12] border border-[#FF9500]/20 dark:border-[#FF9F0A]/25 px-2.5 py-1.5 rounded-[6px] selectable-text">
            {it.remediation}
          </div>
        )}
      </div>
    );
  };

  const renderDeterministicRow = (df: DeterministicFinding) => {
    const fixKey = `det:${df.finding_id}`;
    const isFixed = fixedIds.has(fixKey);
    const isSelected = selectedFindingId === df.finding_id;
    return (
      <div
        key={df.finding_id}
        data-report-row-key={fixKey}
        onClick={() => onInspectEvidence(null, df.section_id, df)}
        className={`p-3 hover:bg-black/[0.024] dark:hover:bg-white/[0.032] cursor-pointer flex items-start justify-between gap-2.5 transition-colors print-avoid-break ${
          isFixed ? 'opacity-55' : ''
        } ${isSelected ? 'bg-[#007AFF]/[0.07] dark:bg-[#0A84FF]/[0.14]' : ''}`}
      >
        <div className="flex items-start gap-2 min-w-0 flex-1">
          {renderFixCheckbox(fixKey, df.title)}
          <div className="space-y-1 min-w-0 flex-1">
            <div className="flex flex-wrap items-center gap-1.5">
              <ShieldAlert
                className={`w-3.5 h-3.5 shrink-0 ${
                  df.severity === 'fatal'
                    ? 'text-[#DC2626] dark:text-[#FF6961]'
                    : df.severity === 'warning'
                      ? 'text-[#B45309] dark:text-[#FFB340]'
                      : 'text-[#005FCC] dark:text-[#409CFF]'
                }`}
              />
              <span
                className={`px-1.5 py-[0.5px] rounded-[4px] text-[10px] font-semibold shrink-0 ${
                  df.severity === 'fatal'
                    ? 'bg-[#FF3B30]/10 dark:bg-[#FF453A]/18 text-[#B91C1C] dark:text-[#FF6961]'
                    : df.severity === 'warning'
                      ? 'bg-[#FF9500]/12 dark:bg-[#FF9F0A]/18 text-[#92400E] dark:text-[#FFB340]'
                      : 'bg-black/[0.05] dark:bg-white/[0.08] text-[#515154] dark:text-[#AEAEB2]'
                }`}
              >
                {df.severity === 'fatal' ? '形式红线' : df.severity === 'warning' ? '预警' : '提示'}
              </span>
              <span
                className={`text-[12.5px] font-medium text-[#1D1D1F] dark:text-[#F5F5F7] ${
                  isFixed ? 'line-through' : ''
                }`}
              >
                {df.title}
              </span>
            </div>
            <div className="text-[11.5px] text-[#515154] dark:text-[#AEAEB2] selectable-text">
              {df.detail}
            </div>
            <div className="text-[11px] text-[#6E6E73] dark:text-[#98989D] truncate">
              {df.breadcrumb}
            </div>
          </div>
        </div>
        <span className="text-[10.5px] text-[#515154] dark:text-[#AEAEB2] macos-well px-1.5 py-0.5 rounded-[4px] shrink-0 tabular-nums">
          {df.page_hint}
        </span>
      </div>
    );
  };

  const renderCriterionRow = (sc: ScoringCriterionItem) => {
    const rate =
      sc.awarded_score !== null && sc.max_score > 0 ? (sc.awarded_score / sc.max_score) * 100 : 0;
    const isFailed = sc.score_status === 'failed';
    const isNotEval = sc.score_status === 'not_evaluable';
    const isEst = sc.score_status === 'estimated';
    const actionable = isActionableCriterion(sc);
    const fixKey = `sc:${sc.criterion_id}`;
    const isFixed = actionable && fixedIds.has(fixKey);
    const isSelected = selectedCriterionId === sc.criterion_id;

    return (
      <div
        key={sc.criterion_id}
        data-report-row-key={fixKey}
        onClick={() => {
          if (onInspectCriterion) {
            onInspectCriterion(sc, sc.matched_sections[0]?.section_id);
          } else if (sc.matched_sections[0]?.section_id) {
            onInspectEvidence(null, sc.matched_sections[0].section_id);
          }
        }}
        className={`p-3 hover:bg-black/[0.024] dark:hover:bg-white/[0.032] cursor-pointer transition-colors space-y-1.5 print-avoid-break ${
          isFixed ? 'opacity-55' : ''
        } ${isSelected ? 'bg-[#007AFF]/[0.07] dark:bg-[#0A84FF]/[0.14]' : ''}`}
      >
        <div className="flex items-start justify-between gap-2">
          <div className="flex items-start gap-2 min-w-0 flex-1">
            {actionable && renderFixCheckbox(fixKey, sc.title)}
            <div className="flex flex-wrap items-center gap-1.5 min-w-0">
              <span className="px-1.5 py-[0.5px] rounded-[4px] bg-black/[0.05] dark:bg-white/[0.08] text-[#515154] dark:text-[#AEAEB2] text-[10px] font-medium shrink-0">
                {sc.category}
              </span>
              <span
                className={`text-[12.5px] font-semibold text-[#1D1D1F] dark:text-[#F5F5F7] truncate ${
                  isFixed ? 'line-through' : ''
                }`}
              >
                {sc.title}
              </span>
              {isFailed && (
                <span className="px-1.5 py-[0.5px] rounded-[4px] bg-[#FF3B30]/12 dark:bg-[#FF453A]/18 text-[#B91C1C] dark:text-[#FF6961] text-[10px] font-semibold shrink-0">
                  异常
                </span>
              )}
              {isEst && (
                <span className="px-1.5 py-[0.5px] rounded-[4px] bg-[#FF9500]/12 dark:bg-[#FF9F0A]/18 text-[#92400E] dark:text-[#FFB340] text-[10px] font-semibold shrink-0">
                  估算
                </span>
              )}
              {isNotEval && (
                <span className="px-1.5 py-[0.5px] rounded-[4px] bg-black/[0.06] dark:bg-white/[0.1] text-[#6E6E73] dark:text-[#98989D] text-[10px] font-medium shrink-0">
                  待现场
                </span>
              )}
              {!isFailed && sc.score_tier && (
                <span className="px-1.5 py-[0.5px] rounded-[4px] bg-[#007AFF]/10 dark:bg-[#0A84FF]/18 text-[#005FCC] dark:text-[#409CFF] text-[10px] font-medium shrink-0">
                  {sc.score_tier}
                </span>
              )}
              {sc.vision_verified && (
                <span
                  title={sc.vision_note || '已完成视觉验图'}
                  className="inline-flex items-center gap-0.5 px-1.5 py-[0.5px] rounded-[4px] bg-[#007AFF]/10 dark:bg-[#0A84FF]/18 text-[#005FCC] dark:text-[#409CFF] text-[10px] font-medium shrink-0"
                >
                  <Eye className="w-2.5 h-2.5" />
                  <span>视觉已验</span>
                </span>
              )}
            </div>
          </div>

          <div className="flex items-center gap-1.5 shrink-0 tabular-nums">
            <span
              className={`text-[12.5px] font-bold ${
                isFailed
                  ? 'text-[#B91C1C] dark:text-[#FF6961]'
                  : isNotEval
                    ? 'text-[#6E6E73] dark:text-[#98989D]'
                    : scoreColorClass(rate)
              }`}
            >
              {isFailed
                ? '异常'
                : isNotEval
                  ? '待现场'
                  : sc.awarded_score !== null
                    ? formatNum(sc.awarded_score)
                    : '待评'}
              <span className="text-[10.5px] font-normal text-[#6E6E73] dark:text-[#98989D]">
                /{formatNum(sc.max_score)}
              </span>
            </span>
            {sc.matched_sections[0] && (
              <span className="text-[10.5px] text-[#515154] dark:text-[#AEAEB2] macos-well px-1.5 py-0.5 rounded-[4px]">
                {sc.matched_sections[0].page_label}
              </span>
            )}
            <ChevronRight className="w-3.5 h-3.5 text-[#AEAEB2] dark:text-[#636366] print-hidden" />
          </div>
        </div>

        {sc.rationale && (
          <div className="text-[12px] text-[#3A3A3C] dark:text-[#D1D1D6] leading-snug selectable-text">
            {sc.rationale}
          </div>
        )}

        {sc.improvement_tip && (
          <div className="text-[11.5px] text-[#92400E] dark:text-[#FFB340] bg-[#FF9500]/[0.08] dark:bg-[#FF9F0A]/[0.12] border border-[#FF9500]/20 dark:border-[#FF9F0A]/25 px-2.5 py-1.5 rounded-[6px] selectable-text">
            {sc.improvement_tip}
          </div>
        )}
      </div>
    );
  };

  const filterTabs: [FilterMode, string][] = [
    ['issues', `问题 ${issueItems.length}`],
    ...(enabledCriteria.length > 0
      ? ([['scoring', `评分明细 ${enabledCriteria.length}`]] as [FilterMode, string][])
      : []),
    ...(templateComparisons.length > 0
      ? ([['templates', `模板比对 ${templateComparisons.length}`]] as [FilterMode, string][])
      : []),
    ['all', `全部 ${enabledItems.length}`],
    ['fatal', `红线风险 ${fatalRiskCount}`],
    ['deterministic', `形式 ${detFindings.length}`],
  ];

  const isChecklistTab = filter === 'issues' || filter === 'all' || filter === 'fatal';
  const availableCategories = (Object.keys(CATEGORY_LABELS) as CategoryType[]).filter((cat) =>
    enabledItems.some((it) => it.category === cat),
  );

  const handleCategoryChipClick = (catKey: string) => {
    const next = categoryFilter === catKey ? 'all' : catKey;
    setCategoryFilter(next);
    if (next !== 'all' && !isChecklistTab) {
      const hasCatIssues = issueItems.some((it) => it.category === next);
      setFilter(hasCatIssues ? 'issues' : 'all');
    }
  };

  return (
    <div
      ref={scrollContainerRef}
      onScroll={(e) => {
        scrollTopRef.current = e.currentTarget.scrollTop;
      }}
      className="flex-1 overflow-y-auto p-3.5 space-y-3.5 selectable-text print-scroll-reset"
    >
      {/* 1. PRIMARY HERO: Executive Seal/Submit Verdict Card */}
      <div className="rounded-[12px] macos-card p-3.5 space-y-3 print-avoid-break">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex flex-wrap items-center gap-1.5 min-w-0">
            <div
              className={`px-2.5 py-1 rounded-[7px] border text-[12px] font-semibold ${verdictStyle}`}
            >
              {report.verdict_label}
            </div>
            {actionableKeys.length > 0 && (
              <span
                className={`px-2 py-0.5 rounded-[6px] text-[11px] font-semibold tabular-nums ${
                  fixedActionableCount === actionableKeys.length
                    ? 'bg-[#34C759]/12 dark:bg-[#30D158]/18 text-[#166534] dark:text-[#30D158]'
                    : 'macos-well text-[#515154] dark:text-[#AEAEB2]'
                }`}
              >
                已整改 {fixedActionableCount}/{actionableKeys.length}
              </span>
            )}
          </div>

          <div className="flex items-center gap-2 shrink-0">
            <button
              type="button"
              onClick={handleCopyRemediation}
              title="复制未整改项 Markdown 清单"
              className="h-[26px] px-2 rounded-[6px] macos-btn-secondary text-[11px] font-medium text-[#1D1D1F] dark:text-[#F5F5F7] flex items-center gap-1 transition-all active:scale-[0.98] print-hidden"
            >
              {copiedNotice ? (
                <>
                  <Check className="w-3 h-3 text-[#15803D] dark:text-[#30D158]" />
                  <span className="text-[#15803D] dark:text-[#30D158]">已复制</span>
                </>
              ) : (
                <>
                  <Copy className="w-3 h-3 text-[#515154] dark:text-[#AEAEB2]" />
                  <span>复制整改清单</span>
                </>
              )}
            </button>

            <div className="text-right tabular-nums">
              <span className="text-[11px] text-[#6E6E73] dark:text-[#98989D] mr-1">就绪度</span>
              <span className="text-[20px] font-bold tracking-tight text-[#1D1D1F] dark:text-[#F5F5F7]">
                {report.readiness_score}
              </span>
              <span className="text-[11px] text-[#6E6E73] dark:text-[#98989D]"> / 100</span>
            </div>
          </div>
        </div>

        {/* 4 Clickable High-Contrast KPI Tiles */}
        <div className="grid grid-cols-4 gap-2 tabular-nums">
          <button
            type="button"
            onClick={() => {
              setFilter('all');
              setStatusSubFilter((cur) => (cur === 'passed' ? 'all' : 'passed'));
            }}
            className={`text-left rounded-[8px] macos-well px-2.5 py-2 transition-all hover:bg-black/[0.04] dark:hover:bg-white/[0.06] ${
              filter === 'all' && statusSubFilter === 'passed'
                ? 'ring-1 ring-[#007AFF] dark:ring-[#0A84FF]'
                : ''
            }`}
          >
            <div className="text-[10.5px] text-[#6E6E73] dark:text-[#98989D]">通过</div>
            <div className="text-[16px] font-semibold text-[#166534] dark:text-[#30D158] mt-0.5">
              {report.passed_count}
            </div>
          </button>

          <button
            type="button"
            onClick={() => {
              setFilter('issues');
              setStatusSubFilter((cur) => (cur === 'partial' ? 'all' : 'partial'));
            }}
            className={`text-left rounded-[8px] macos-well px-2.5 py-2 transition-all hover:bg-black/[0.04] dark:hover:bg-white/[0.06] ${
              filter === 'issues' && statusSubFilter === 'partial'
                ? 'ring-1 ring-[#007AFF] dark:ring-[#0A84FF]'
                : ''
            }`}
          >
            <div className="text-[10.5px] text-[#6E6E73] dark:text-[#98989D]">待补充</div>
            <div className="text-[16px] font-semibold text-[#92400E] dark:text-[#FFB340] mt-0.5">
              {report.partial_count}
            </div>
          </button>

          <button
            type="button"
            onClick={() => {
              setFilter('issues');
              setStatusSubFilter((cur) => (cur === 'missing' ? 'all' : 'missing'));
            }}
            className={`text-left rounded-[8px] macos-well px-2.5 py-2 transition-all hover:bg-black/[0.04] dark:hover:bg-white/[0.06] ${
              filter === 'issues' && statusSubFilter === 'missing'
                ? 'ring-1 ring-[#007AFF] dark:ring-[#0A84FF]'
                : ''
            }`}
          >
            <div className="text-[10.5px] text-[#6E6E73] dark:text-[#98989D]">未响应</div>
            <div className="text-[16px] font-semibold text-[#B91C1C] dark:text-[#FF6961] mt-0.5">
              {report.missing_count}
            </div>
          </button>

          <button
            type="button"
            onClick={() => {
              setFilter('fatal');
              setStatusSubFilter('all');
            }}
            className={`text-left rounded-[8px] macos-well px-2.5 py-2 transition-all hover:bg-black/[0.04] dark:hover:bg-white/[0.06] ${
              filter === 'fatal' ? 'ring-1 ring-[#007AFF] dark:ring-[#0A84FF]' : ''
            }`}
          >
            <div className="text-[10.5px] text-[#6E6E73] dark:text-[#98989D]">红线</div>
            <div className="text-[16px] font-semibold text-[#B91C1C] dark:text-[#FF6961] mt-0.5">
              {displayedFatalKpi}
            </div>
          </button>
        </div>

        {/* 5-Chip Clickable Category Health Bar */}
        {report.category_stats && report.category_stats.length > 0 && (
          <div className="flex flex-wrap items-center gap-1.5 tabular-nums">
            {report.category_stats.map((st) => {
              const allPassed = st.total > 0 && st.passed === st.total;
              const hasMissing = st.missing > 0;
              const hasPartial = st.partial > 0;
              const active = categoryFilter === st.category;
              const toneClass = allPassed
                ? 'bg-[#34C759]/10 dark:bg-[#30D158]/16 text-[#166534] dark:text-[#30D158]'
                : hasMissing
                  ? 'bg-[#FF3B30]/10 dark:bg-[#FF453A]/16 text-[#B91C1C] dark:text-[#FF6961]'
                  : hasPartial
                    ? 'bg-[#FF9500]/12 dark:bg-[#FF9F0A]/16 text-[#92400E] dark:text-[#FFB340]'
                    : 'macos-well text-[#515154] dark:text-[#AEAEB2]';
              return (
                <button
                  key={st.category}
                  type="button"
                  onClick={() => handleCategoryChipClick(st.category)}
                  title={`${st.label}：通过 ${st.passed} / 待补充 ${st.partial} / 未响应 ${st.missing}`}
                  className={`px-2 py-0.5 rounded-[6px] text-[11px] font-medium transition-all ${toneClass} ${
                    active ? 'ring-1 ring-[#007AFF] dark:ring-[#0A84FF]' : 'hover:opacity-85'
                  }`}
                >
                  {st.label} {st.passed}/{st.total}
                </button>
              );
            })}
          </div>
        )}

        {/* Compact Excel Template Format Summary Pill */}
        {templateComparisons.length > 0 && (
          <button
            type="button"
            onClick={() => setFilter('templates')}
            className={`w-full px-2.5 py-1.5 rounded-[8px] border text-left flex items-center justify-between gap-2 text-[11.5px] transition-colors ${
              tplMismatchCount > 0
                ? 'bg-[#FF9500]/[0.07] dark:bg-[#FF9F0A]/[0.12] border-[#FF9500]/25 dark:border-[#FF9F0A]/25 text-[#92400E] dark:text-[#FFB340]'
                : 'bg-[#34C759]/[0.07] dark:bg-[#30D158]/[0.12] border-[#34C759]/25 dark:border-[#30D158]/25 text-[#166534] dark:text-[#30D158]'
            }`}
          >
            <span className="flex items-center gap-1.5 font-medium truncate">
              <FileSpreadsheet className="w-3.5 h-3.5 shrink-0" />
              <span>
                招标 Excel 模板比对：{templateComparisons.length} 份（
                {tplMismatchCount > 0 ? `${tplMismatchCount} 份存在格式差异或缺失` : '格式全部一致'}）
              </span>
            </span>
            <ChevronRight className="w-3.5 h-3.5 shrink-0 opacity-70 print-hidden" />
          </button>
        )}

        <p className="text-[12.5px] text-[#3A3A3C] dark:text-[#D1D1D6] leading-relaxed selectable-text">
          {report.executive_summary}
        </p>

        {/* Key Risks & Priority Actions */}
        {((report.key_risks ?? []).length > 0 || (report.priority_actions ?? []).length > 0) && (
          <div
            className={`pt-2.5 border-t border-black/[0.06] dark:border-white/[0.07] grid gap-3 ${
              (report.key_risks ?? []).length > 0 && (report.priority_actions ?? []).length > 0
                ? 'grid-cols-1 md:grid-cols-2'
                : 'grid-cols-1'
            }`}
          >
            {(report.key_risks ?? []).length > 0 && (
              <div className="space-y-1">
                <div className="text-[11px] font-semibold text-[#B91C1C] dark:text-[#FF6961]">
                  核心风险
                </div>
                {(report.key_risks ?? []).map((risk, idx) => (
                  <div
                    key={idx}
                    className="text-[12px] text-[#1D1D1F] dark:text-[#EAEAEF] flex items-start gap-1.5 selectable-text"
                  >
                    <span className="mt-[6px] w-1.5 h-1.5 rounded-full bg-[#DC2626] dark:bg-[#FF6961] shrink-0" />
                    <span>{risk}</span>
                  </div>
                ))}
              </div>
            )}

            {(report.priority_actions ?? []).length > 0 && (
              <div className="space-y-1">
                <div className="text-[11px] font-semibold text-[#515154] dark:text-[#AEAEB2]">
                  优先整改
                </div>
                {(report.priority_actions ?? []).map((act, idx) => (
                  <div
                    key={idx}
                    className="text-[12px] text-[#1D1D1F] dark:text-[#EAEAEF] flex items-start gap-1.5 selectable-text"
                  >
                    <span className="text-[#005FCC] dark:text-[#409CFF] font-semibold tabular-nums shrink-0">
                      {idx + 1}.
                    </span>
                    <span>{act}</span>
                  </div>
                ))}
              </div>
            )}
          </div>
        )}
      </div>

      {/* 2. SECONDARY CARD: Simulated Final Score Card (De-contradicted) */}
      {scoringSummary && (() => {
        const failedInPlan = enabledCriteria.filter((c) => c.score_status === 'failed');
        const failedCount = Math.max(scoringSummary.failed_criteria ?? 0, failedInPlan.length);
        const isIncomplete = scoringSummary.is_complete === false || failedCount > 0;
        const isIndustryConvention = scoringSummary.source === 'industry_convention';
        const dimSummaries = scoringSummary.dimension_summaries ?? [];
        const estDims = scoringSummary.estimated_dimensions ?? [];
        const topDeductions = scoringSummary.top_deductions ?? [];
        const hasPendingDims = dimSummaries.some(
          (d) => d.status === 'not_evaluable' || d.status === 'partial',
        );
        const evalRatePct =
          scoringSummary.evaluated_rate_pct && scoringSummary.evaluated_rate_pct > 0
            ? scoringSummary.evaluated_rate_pct
            : scoringSummary.evaluated_max_score > 0
              ? (scoringSummary.evaluated_score / scoringSummary.evaluated_max_score) * 100
              : scoringSummary.final_rate_pct;

        const displayGrade = (() => {
          const raw = scoringSummary.grade_label || '';
          if (!isIncomplete) return raw;
          if (raw.includes('不完整') || raw.includes('已评部分')) return raw;
          if (scoringSummary.evaluated_max_score > 0 && raw) return `已评部分${raw}`;
          return '评分不完整';
        })();

        // Never render blue/green headline score when scoring is incomplete or failed!
        const headlineScoreClass = isIncomplete
          ? scoringSummary.final_rate_pct < 55
            ? 'text-[#B91C1C] dark:text-[#FF6961]'
            : 'text-[#92400E] dark:text-[#FFB340]'
          : scoreColorClass(hasPendingDims ? evalRatePct : scoringSummary.final_rate_pct);

        const failedDimIds = new Set(failedInPlan.map((c) => c.dimension_id));

        return (
          <div className="rounded-[12px] macos-card overflow-hidden border-[#007AFF]/20 dark:border-[#0A84FF]/28 bg-gradient-to-br from-[#007AFF]/[0.04] via-white to-white dark:from-[#0A84FF]/[0.11] dark:via-[#222226] dark:to-[#1E1E22] p-3.5 space-y-3 print-avoid-break">
            <div className="flex items-start justify-between gap-3">
              <div className="space-y-1.5 min-w-0 flex-1">
                <div className="flex flex-wrap items-center gap-1.5">
                  <Award className="w-4 h-4 text-[#007AFF] dark:text-[#409CFF] shrink-0" />
                  <span className="text-[13px] font-semibold text-[#1D1D1F] dark:text-[#F5F5F7]">
                    模拟最终评分
                  </span>
                  <span
                    className={`px-1.5 py-[1px] rounded-[5px] text-[10.5px] font-medium ${
                      isIndustryConvention
                        ? 'bg-[#FF9500]/12 dark:bg-[#FF9F0A]/18 text-[#92400E] dark:text-[#FFB340] border border-[#FF9500]/25 dark:border-[#FF9F0A]/30'
                        : 'bg-black/[0.05] dark:bg-white/[0.09] text-[#515154] dark:text-[#AEAEB2]'
                    }`}
                  >
                    {scoringSummary.source_label}
                  </span>
                  {failedCount > 0 && (
                    <span className="px-1.5 py-[1px] rounded-[5px] bg-[#FF9500]/14 dark:bg-[#FF9F0A]/20 border border-[#FF9500]/30 dark:border-[#FF9F0A]/30 text-[#92400E] dark:text-[#FFB340] text-[10.5px] font-semibold tabular-nums">
                      {failedCount} 项评分异常
                    </span>
                  )}
                  {displayGrade && (
                    <span
                      className={`px-1.5 py-[1px] rounded-[5px] border text-[10.5px] font-semibold ${gradeBadgeStyle(displayGrade, isIncomplete)}`}
                    >
                      {displayGrade}
                    </span>
                  )}
                </div>

                {/* Elevated non-truncated source_note when industry_convention */}
                {isIndustryConvention && scoringSummary.source_note && (
                  <div className="text-[11.5px] text-[#92400E] dark:text-[#FFB340] bg-[#FF9500]/[0.08] dark:bg-[#FF9F0A]/[0.12] border border-[#FF9500]/20 dark:border-[#FF9F0A]/25 rounded-[6px] px-2 py-1 leading-snug">
                    {scoringSummary.source_note}
                  </div>
                )}

                <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[11.5px] text-[#515154] dark:text-[#AEAEB2] tabular-nums">
                  {scoringSummary.evaluated_max_score > 0 && (
                    <span>
                      已评{' '}
                      <strong className="text-[#1D1D1F] dark:text-[#F5F5F7] font-semibold">
                        {formatNum(scoringSummary.evaluated_score)}/
                        {formatNum(scoringSummary.evaluated_max_score)}
                      </strong>
                      <span className="ml-1 text-[10.5px] text-[#6E6E73] dark:text-[#98989D]">
                        ({evalRatePct.toFixed(1)}%)
                      </span>
                    </span>
                  )}
                  {scoringSummary.technical_max_score > 0 && (
                    <span>
                      技术标{' '}
                      <strong className="text-[#1D1D1F] dark:text-[#F5F5F7] font-semibold">
                        {formatNum(scoringSummary.technical_score)}/
                        {formatNum(scoringSummary.technical_max_score)}
                      </strong>
                      {scoringSummary.scoring_mode === 'weighted' &&
                        scoringSummary.technical_weighted_max > 0 && (
                          <span className="ml-1 text-[10.5px] text-[#6E6E73] dark:text-[#98989D]">
                            (折算 {formatNum(scoringSummary.technical_weighted_score)}/
                            {formatNum(scoringSummary.technical_weighted_max)})
                          </span>
                        )}
                    </span>
                  )}
                  {(scoringSummary.failed_weighted_max ?? 0) > 0 && (
                    <span className="text-[#92400E] dark:text-[#FFB340]">
                      异常权重 {formatNum(scoringSummary.failed_weighted_max)}分
                    </span>
                  )}
                </div>
              </div>

              <div className="text-right shrink-0 tabular-nums">
                <div className="flex items-baseline justify-end gap-0.5 leading-none">
                  <span className={`text-[28px] font-bold tracking-tight ${headlineScoreClass}`}>
                    {formatNum(scoringSummary.final_score)}
                  </span>
                  <span className="text-[12px] text-[#6E6E73] dark:text-[#98989D]">
                    /{formatNum(scoringSummary.final_max_score)}
                  </span>
                </div>
                <div
                  className={`text-[10.5px] mt-1 ${
                    isIncomplete
                      ? 'text-[#92400E] dark:text-[#FFB340] font-medium'
                      : 'text-[#6E6E73] dark:text-[#98989D]'
                  }`}
                >
                  {isIncomplete
                    ? `不完整 · 总计 ${scoringSummary.final_rate_pct.toFixed(1)}%`
                    : hasPendingDims && scoringSummary.evaluated_max_score > 0
                      ? `已评得分率 ${evalRatePct.toFixed(1)}%`
                      : `得分率 ${scoringSummary.final_rate_pct.toFixed(1)}%`}
                </div>
              </div>
            </div>

            {/* Overall Weighted Dimension Breakdown Grid */}
            {dimSummaries.length > 0 && (
              <div className="grid grid-cols-1 sm:grid-cols-2 gap-2 tabular-nums">
                {dimSummaries.map((dim) => {
                  const dimHasFailed = failedDimIds.has(dim.dim_id);
                  return (
                    <div key={dim.dim_id} className="rounded-[8px] macos-well px-2.5 py-2 space-y-1.5">
                      <div className="flex items-center justify-between gap-2">
                        <div className="flex items-center gap-1.5 min-w-0">
                          <span className="text-[11.5px] font-semibold text-[#1D1D1F] dark:text-[#F5F5F7] truncate">
                            {dim.name}
                          </span>
                          {scoringSummary.scoring_mode === 'weighted' && dim.weight < 0.999 && (
                            <span className="text-[10px] text-[#6E6E73] dark:text-[#98989D] shrink-0">
                              {Math.round(dim.weight * 100)}%
                            </span>
                          )}
                          {dimHasFailed && (
                            <span className="px-1 py-[0.5px] rounded-[3px] bg-[#FF3B30]/12 dark:bg-[#FF453A]/18 text-[#B91C1C] dark:text-[#FF6961] text-[9.5px] font-semibold shrink-0">
                              异常
                            </span>
                          )}
                          {dim.status === 'estimated' && (
                            <span className="px-1 py-[0.5px] rounded-[3px] bg-[#FF9500]/14 dark:bg-[#FF9F0A]/20 text-[#92400E] dark:text-[#FFB340] text-[9.5px] font-medium shrink-0">
                              估算
                            </span>
                          )}
                          {dim.status === 'not_evaluable' && (
                            <span className="px-1 py-[0.5px] rounded-[3px] bg-black/[0.06] dark:bg-white/[0.1] text-[#6E6E73] dark:text-[#98989D] text-[9.5px] shrink-0">
                              待现场
                            </span>
                          )}
                        </div>
                        <div className="text-[12px] font-bold text-[#1D1D1F] dark:text-[#F5F5F7] shrink-0">
                          {dim.status === 'not_evaluable' ? '待评' : formatNum(dim.weighted_score)}
                          <span className="text-[10.5px] font-normal text-[#6E6E73] dark:text-[#98989D]">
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
                          <div className="text-[10px] text-[#6E6E73] dark:text-[#98989D] flex items-center justify-between">
                            <span>
                              原始 {formatNum(dim.raw_scored)}/{formatNum(dim.raw_max_score)}
                            </span>
                            <span>{dim.score_rate_pct.toFixed(0)}%</span>
                          </div>
                        )}
                    </div>
                  );
                })}
              </div>
            )}

            {/* Top Deductions Insight */}
            {topDeductions.length > 0 && (
              <div className="pt-2 border-t border-black/[0.05] dark:border-white/[0.06] space-y-1">
                <div className="text-[11px] font-semibold text-[#92400E] dark:text-[#FFB340]">
                  主要扣分项
                </div>
                {topDeductions.slice(0, 5).map((ded, idx) => (
                  <div
                    key={idx}
                    className="text-[11.5px] text-[#3A3A3C] dark:text-[#D1D1D6] flex items-start gap-1.5"
                  >
                    <span className="text-[#92400E] dark:text-[#FFB340] shrink-0">•</span>
                    <span>{ded}</span>
                  </div>
                ))}
              </div>
            )}

            <div className="flex flex-wrap items-center justify-between gap-2 pt-1 border-t border-black/[0.05] dark:border-white/[0.06] text-[11px] text-[#6E6E73] dark:text-[#98989D]">
              <span className="truncate">
                {!isIndustryConvention && scoringSummary.source_note
                  ? scoringSummary.source_note
                  : estDims.length > 0
                    ? `${estDims.join('、')}含基准模拟估算`
                    : '依据评分细则逐项核算'}
              </span>
              {enabledCriteria.length > 0 && filter !== 'scoring' && (
                <button
                  type="button"
                  onClick={() => setFilter('scoring')}
                  className="text-[#005FCC] dark:text-[#409CFF] font-medium hover:underline shrink-0 print-hidden"
                >
                  查看评分明细
                </button>
              )}
            </div>
          </div>
        );
      })()}

      {/* 3. Filter Pills + Inline Search & Quick Toggles */}
      <div className="space-y-2 print-hidden">
        <div role="tablist" aria-label="报告筛选视图" className="flex flex-wrap items-center gap-1.5">
          {filterTabs.map(([mode, label]) => {
            const active = filter === mode;
            return (
              <button
                key={mode}
                type="button"
                role="tab"
                aria-selected={active}
                onClick={() => {
                  setFilter(mode);
                  setStatusSubFilter('all');
                }}
                className={`px-2.5 py-1 rounded-full text-[11.5px] font-medium transition-all tabular-nums ${
                  active
                    ? 'bg-[#1D1D1F] dark:bg-[#F5F5F7] text-white dark:text-[#1D1D1F] shadow-xs'
                    : 'bg-black/[0.05] dark:bg-white/[0.07] text-[#515154] dark:text-[#AEAEB2] hover:bg-black/[0.09] dark:hover:bg-white/[0.12]'
                }`}
              >
                {label}
              </button>
            );
          })}
        </div>

        {/* Search Input + Conditional Quick Toggles */}
        {filter !== 'templates' && (
          <div className="space-y-1.5">
            <div className="flex flex-wrap items-center gap-1.5">
              <div className="relative flex-1 min-w-[180px]">
                <Search className="w-3.5 h-3.5 text-[#6E6E73] dark:text-[#98989D] absolute left-2.5 top-1/2 -translate-y-1/2 pointer-events-none" />
                <input
                  ref={searchInputRef}
                  type="text"
                  value={searchQuery}
                  onChange={(e) => setSearchQuery(e.target.value)}
                  placeholder="搜索条款、页码或结论…"
                  aria-label="搜索条款、页码或结论"
                  className="w-full h-[28px] pl-7 pr-7 rounded-[7px] macos-input text-[11.5px] text-[#1D1D1F] dark:text-[#F5F5F7] placeholder:text-[#6E6E73] dark:placeholder:text-[#8E8E93]"
                />
                {searchQuery ? (
                  <button
                    type="button"
                    onClick={() => setSearchQuery('')}
                    aria-label="清空搜索"
                    className="absolute right-2 top-1/2 -translate-y-1/2 text-[#6E6E73] hover:text-[#1D1D1F] dark:hover:text-[#F5F5F7]"
                  >
                    <X className="w-3 h-3" />
                  </button>
                ) : (
                  <span className="absolute right-2 top-1/2 -translate-y-1/2 px-1 rounded-[3px] bg-black/[0.05] dark:bg-white/[0.08] text-[9.5px] text-[#6E6E73] dark:text-[#98989D] font-mono pointer-events-none">
                    /
                  </span>
                )}
              </div>

              {isChecklistTab && hasAnyMandatory && (
                <button
                  type="button"
                  aria-pressed={onlyMandatory}
                  onClick={() => setOnlyMandatory((v) => !v)}
                  className={`h-[28px] px-2 rounded-[7px] text-[11px] font-medium transition-colors ${
                    onlyMandatory
                      ? 'bg-[#FF3B30]/12 dark:bg-[#FF453A]/20 text-[#B91C1C] dark:text-[#FF6961] border border-[#DC2626]/30'
                      : 'macos-btn-secondary text-[#515154] dark:text-[#AEAEB2]'
                  }`}
                >
                  仅强制
                </button>
              )}

              {isChecklistTab && hasAnyUnverified && (
                <button
                  type="button"
                  aria-pressed={onlyUnverified}
                  onClick={() => setOnlyUnverified((v) => !v)}
                  className={`h-[28px] px-2 rounded-[7px] text-[11px] font-medium transition-colors ${
                    onlyUnverified
                      ? 'bg-[#FF9500]/14 dark:bg-[#FF9F0A]/22 text-[#92400E] dark:text-[#FFB340] border border-[#FF9500]/30'
                      : 'macos-btn-secondary text-[#515154] dark:text-[#AEAEB2]'
                  }`}
                >
                  仅未核实
                </button>
              )}

              {actionableKeys.length > 0 && (
                <button
                  type="button"
                  aria-pressed={onlyUnfixed}
                  onClick={() => setOnlyUnfixed((v) => !v)}
                  className={`h-[28px] px-2 rounded-[7px] text-[11px] font-medium transition-colors ${
                    onlyUnfixed
                      ? 'bg-[#007AFF]/12 dark:bg-[#0A84FF]/20 text-[#005FCC] dark:text-[#409CFF] border border-[#007AFF]/30'
                      : 'macos-btn-secondary text-[#515154] dark:text-[#AEAEB2]'
                  }`}
                >
                  仅未整改
                </button>
              )}

              {filter === 'fatal' && fatalPassedItems.length > 0 && (
                <button
                  type="button"
                  aria-pressed={includePassedFatal}
                  onClick={() => setIncludePassedFatal((v) => !v)}
                  className={`h-[28px] px-2 rounded-[7px] text-[11px] font-medium transition-colors tabular-nums ${
                    includePassedFatal
                      ? 'bg-[#007AFF]/12 dark:bg-[#0A84FF]/20 text-[#005FCC] dark:text-[#409CFF] border border-[#007AFF]/30'
                      : 'macos-btn-secondary text-[#515154] dark:text-[#AEAEB2]'
                  }`}
                >
                  含已通过 ({fatalPassedItems.length})
                </button>
              )}
            </div>

            {/* Category Chips & Active Status Sub-Filter */}
            {isChecklistTab && (availableCategories.length > 1 || statusSubFilter !== 'all') && (
              <div className="flex flex-wrap items-center gap-1">
                {availableCategories.length > 1 && (
                  <>
                    <button
                      type="button"
                      onClick={() => setCategoryFilter('all')}
                      className={`px-2 py-0.5 rounded-full text-[10.5px] font-medium transition-colors ${
                        categoryFilter === 'all'
                          ? 'bg-[#0062CC] dark:bg-[#0A84FF] text-white'
                          : 'bg-black/[0.045] dark:bg-white/[0.07] text-[#515154] dark:text-[#AEAEB2] hover:bg-black/[0.08] dark:hover:bg-white/[0.12]'
                      }`}
                    >
                      全部分类
                    </button>
                    {availableCategories.map((cat) => (
                      <button
                        key={cat}
                        type="button"
                        onClick={() => setCategoryFilter((cur) => (cur === cat ? 'all' : cat))}
                        className={`px-2 py-0.5 rounded-full text-[10.5px] font-medium transition-colors ${
                          categoryFilter === cat
                            ? 'bg-[#0062CC] dark:bg-[#0A84FF] text-white'
                            : 'bg-black/[0.045] dark:bg-white/[0.07] text-[#515154] dark:text-[#AEAEB2] hover:bg-black/[0.08] dark:hover:bg-white/[0.12]'
                        }`}
                      >
                        {CATEGORY_LABELS[cat]}
                      </button>
                    ))}
                  </>
                )}

                {statusSubFilter !== 'all' && (
                  <button
                    type="button"
                    onClick={() => setStatusSubFilter('all')}
                    className="ml-auto inline-flex items-center gap-1 px-2 py-0.5 rounded-full bg-[#007AFF]/12 dark:bg-[#0A84FF]/20 text-[#005FCC] dark:text-[#409CFF] text-[10.5px] font-medium"
                  >
                    <span>
                      {statusSubFilter === 'passed'
                        ? '仅通过'
                        : statusSubFilter === 'partial'
                          ? '仅待补充'
                          : '仅未响应'}
                    </span>
                    <X className="w-2.5 h-2.5" />
                  </button>
                )}
              </div>
            )}
          </div>
        )}
      </div>

      {/* 4. List Content by Active Filter Tab */}
      {filter === 'scoring' ? (
        <div className="space-y-3">
          {techCriteria.length > 0 && (
            <div className="space-y-1.5">
              <div className="px-1 flex items-center justify-between text-[11px] font-semibold text-[#515154] dark:text-[#AEAEB2]">
                <span>技术评分表</span>
                {scoringSummary && (
                  <span className="tabular-nums font-semibold text-[#1D1D1F] dark:text-[#F5F5F7]">
                    {formatNum(scoringSummary.technical_score)} /{' '}
                    {formatNum(scoringSummary.technical_max_score)} 分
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
              <div className="px-1 flex items-center justify-between text-[11px] font-semibold text-[#515154] dark:text-[#AEAEB2]">
                <span>总评分表（商务 / 报价 / POC）</span>
                <span className="tabular-nums font-normal text-[#6E6E73] dark:text-[#98989D]">
                  {overallCriteria.length} 项
                </span>
              </div>
              <div className="rounded-[10px] macos-card divide-y divide-black/[0.05] dark:divide-white/[0.06]">
                {overallCriteria.map(renderCriterionRow)}
              </div>
            </div>
          )}

          {filteredCriteria.length === 0 && (
            <div className="rounded-[10px] macos-card py-8 text-center text-[12px] text-[#6E6E73] dark:text-[#98989D]">
              无匹配评分明细
            </div>
          )}
        </div>
      ) : filter === 'templates' ? (
        <div className="space-y-2.5">
          {templateComparisons.length === 0 ? (
            <div className="rounded-[10px] macos-card py-8 text-center text-[12px] text-[#6E6E73] dark:text-[#98989D]">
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
                className={`rounded-[10px] macos-card p-3 space-y-2 print-avoid-break ${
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
                        ? 'bg-[#34C759]/12 dark:bg-[#30D158]/18 text-[#166534] dark:text-[#30D158]'
                        : tc.status === 'inconsistent'
                          ? 'bg-[#FF9500]/12 dark:bg-[#FF9F0A]/18 text-[#92400E] dark:text-[#FFB340]'
                          : 'bg-[#FF3B30]/12 dark:bg-[#FF453A]/18 text-[#B91C1C] dark:text-[#FF6961]'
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
                    <span className="text-[#6E6E73] dark:text-[#98989D] shrink-0">招标列：</span>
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
                      <span className="text-[#6E6E73] dark:text-[#98989D] shrink-0">投标列：</span>
                      {tc.response_headers.map((h, i) => (
                        <span
                          key={i}
                          className="px-1.5 py-[1px] rounded-[4px] macos-well text-[#1D1D1F] dark:text-[#EAEAEF]"
                        >
                          {h}
                        </span>
                      ))}
                      {tc.response_page_hint && (
                        <span className="ml-auto text-[10.5px] text-[#005FCC] dark:text-[#409CFF] tabular-nums">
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
                            ? 'text-[#B91C1C] dark:text-[#FF6961]'
                            : 'text-[#92400E] dark:text-[#FFB340]'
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
          {filteredDetFindings.length === 0 ? (
            <div className="py-8 text-center text-[12px] text-[#6E6E73] dark:text-[#98989D]">
              无匹配形式预警
            </div>
          ) : (
            filteredDetFindings.map(renderDeterministicRow)
          )}
        </div>
      ) : filter === 'fatal' ? (
        <div className="space-y-3">
          {filteredChecklistItems.length === 0 && filteredFatalDetFindings.length === 0 ? (
            <div className="rounded-[10px] macos-card py-8 text-center text-[12px] text-[#6E6E73] dark:text-[#98989D]">
              无匹配红线风险
            </div>
          ) : (
            <>
              {filteredChecklistItems.length > 0 && (
                <div className="rounded-[10px] macos-card divide-y divide-black/[0.05] dark:divide-white/[0.06]">
                  {filteredChecklistItems.map(renderChecklistRow)}
                </div>
              )}

              {filteredFatalDetFindings.length > 0 && (
                <div className="space-y-1.5">
                  <div className="px-1 text-[11px] font-semibold text-[#B91C1C] dark:text-[#FF6961]">
                    形式红线预警 ({filteredFatalDetFindings.length})
                  </div>
                  <div className="rounded-[10px] macos-card divide-y divide-black/[0.05] dark:divide-white/[0.06]">
                    {filteredFatalDetFindings.map(renderDeterministicRow)}
                  </div>
                </div>
              )}
            </>
          )}
        </div>
      ) : (
        <div className="rounded-[10px] macos-card divide-y divide-black/[0.05] dark:divide-white/[0.06]">
          {filteredChecklistItems.length === 0 ? (
            <div className="py-8 text-center text-[12px] text-[#6E6E73] dark:text-[#98989D]">
              无匹配项
            </div>
          ) : (
            filteredChecklistItems.map(renderChecklistRow)
          )}
        </div>
      )}
    </div>
  );
};
