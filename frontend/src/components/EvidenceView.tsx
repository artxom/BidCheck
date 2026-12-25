import React, { useState, useEffect, useRef, useMemo } from 'react';
import {
  Loader2,
  Image as ImageIcon,
  ImageOff,
  X,
  FileSearch,
  FileSpreadsheet,
  Award,
  ArrowLeft,
  ChevronLeft,
  ChevronRight,
  ChevronsUpDown,
  Search,
  RotateCw,
  ZoomIn,
  ZoomOut,
  AlertTriangle,
  Quote,
  Eye,
  ShieldAlert,
} from 'lucide-react';
import { api } from '../api';
import {
  getSnapshotOmittedMediaCount,
  getSnapshotSection,
  hasSnapshotMedia,
  isOfflineSnapshotMode,
} from '../snapshot';
import type {
  ChecklistItem,
  DeterministicFinding,
  EmptyCellAlert,
  OutlineSectionLite,
  ScoringCriterionItem,
  SectionDetail,
} from '../types';

interface EvidenceViewProps {
  projectId: string;
  selectedItem: ChecklistItem | null;
  selectedCriterion?: ScoringCriterionItem | null;
  selectedFinding?: DeterministicFinding | null;
  selectedSectionId: string | null;
  outline: OutlineSectionLite[];
  deterministicFindings?: DeterministicFinding[];
  onSelectSectionId: (secId: string) => void;
  showBackToReport?: boolean;
  onBackToReport?: () => void;
}

const GALLERY_PAGE_SIZE = 8;
const OUTLINE_INITIAL_LIMIT = 120;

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

function formatPageLabel(pageLabel: string, estimated?: boolean): string {
  if (!pageLabel) return '';
  if (estimated && !pageLabel.startsWith('~')) return `~${pageLabel}`;
  return pageLabel;
}

function escapeRegExp(str: string): string {
  return str.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

function cleanQuoteFragment(raw: string): string {
  return raw
    .trim()
    .replace(/^[「『“"'`【\[]+/, '')
    .replace(/[」』”"'`】\]]+$/, '')
    .trim();
}

function buildHighlightTerms(rawQuotes: string[]): string[] {
  const seen = new Set<string>();
  const terms: string[] = [];

  const pushTerm = (s: string) => {
    const cleaned = cleanQuoteFragment(s);
    if (cleaned.length < 4) return;
    const key = cleaned.toLowerCase();
    if (seen.has(key)) return;
    seen.add(key);
    terms.push(cleaned);
  };

  for (const raw of rawQuotes) {
    if (!raw) continue;
    const cleaned = cleanQuoteFragment(raw);
    if (cleaned.length >= 4 && cleaned.length <= 120) {
      pushTerm(cleaned);
    }
    if (cleaned.length > 40) {
      const parts = cleaned.split(/[。；;\n]+/);
      for (const part of parts) {
        const sub = cleanQuoteFragment(part);
        if (sub.length >= 6 && sub.length <= 80) pushTerm(sub);
      }
    }
  }

  // Prefer longer phrases first so overlapping matches highlight cleanly
  return terms.sort((a, b) => b.length - a.length).slice(0, 8);
}

function renderHighlightedText(text: string, terms: string[]): React.ReactNode {
  if (!text || terms.length === 0) return text;
  const pattern = terms
    .map((t) => {
      const tokens = t.split(/\s+/).filter(Boolean).map(escapeRegExp);
      return tokens.join('\\s+');
    })
    .filter(Boolean)
    .join('|');
  if (!pattern) return text;

  let regex: RegExp;
  try {
    regex = new RegExp(`(${pattern})`, 'gi');
  } catch {
    return text;
  }

  const parts = text.split(regex);
  if (parts.length <= 1) return text;

  return parts.map((part, idx) =>
    idx % 2 === 1 ? (
      <mark
        key={idx}
        data-evidence-mark="true"
        className="bg-[#FFD60A]/40 dark:bg-[#FFD60A]/28 text-inherit rounded-[2px] px-0.5"
      >
        {part}
      </mark>
    ) : (
      <React.Fragment key={idx}>{part}</React.Fragment>
    ),
  );
}

function buildEmptyCellSet(alerts?: EmptyCellAlert[]): Set<string> {
  const set = new Set<string>();
  if (!alerts) return set;
  for (const a of alerts) {
    if (typeof a?.row_idx === 'number' && typeof a?.col_idx === 'number') {
      set.add(`${a.row_idx}:${a.col_idx}`);
    }
  }
  return set;
}

export const EvidenceView: React.FC<EvidenceViewProps> = ({
  projectId,
  selectedItem,
  selectedCriterion = null,
  selectedFinding = null,
  selectedSectionId,
  outline,
  deterministicFindings = [],
  onSelectSectionId,
  showBackToReport = false,
  onBackToReport,
}) => {
  const [section, setSection] = useState<SectionDetail | null>(null);
  const [loading, setLoading] = useState(false);
  const [manualBrowseForKey, setManualBrowseForKey] = useState<string | null>(null);
  const [activeQuoteState, setActiveQuoteState] = useState<{ key: string; quote: string } | null>(
    null,
  );
  const [expandedTables, setExpandedTables] = useState<Record<string, boolean>>({});
  const [showAllImages, setShowAllImages] = useState(false);
  const [failedMedia, setFailedMedia] = useState<Record<string, boolean>>({});

  // Lightbox state
  const [lightboxMediaId, setLightboxMediaId] = useState<string | null>(null);
  const [lightboxZoom, setLightboxZoom] = useState(1);
  const [lightboxRotate, setLightboxRotate] = useState(0);

  // Searchable outline combobox state
  const [outlineOpen, setOutlineOpen] = useState(false);
  const [outlineQuery, setOutlineQuery] = useState('');
  const [outlineOnlyWarn, setOutlineOnlyWarn] = useState(false);
  const [outlineOnlyImg, setOutlineOnlyImg] = useState(false);
  const [outlineShowAll, setOutlineShowAll] = useState(false);

  const outlinePopRef = useRef<HTMLDivElement>(null);
  const outlineSearchRef = useRef<HTMLInputElement>(null);
  const sectionBodyRef = useRef<HTMLDivElement>(null);

  const offlineMode = isOfflineSnapshotMode();
  const snapshotOmittedCount = offlineMode ? getSnapshotOmittedMediaCount() : 0;

  // Synchronous per-selection tracking avoids any 1-frame Cover Page flash on unmatched items
  const selectionIdentity = `${selectedItem?.item_id ?? ''}|${selectedCriterion?.criterion_id ?? ''}|${selectedFinding?.finding_id ?? ''}`;
  const manualBrowse = manualBrowseForKey === selectionIdentity;
  const activeQuoteOverride =
    activeQuoteState && activeQuoteState.key === selectionIdentity ? activeQuoteState.quote : null;

  // Close outline popover on outside click or Escape
  useEffect(() => {
    if (!outlineOpen) return;
    const onMouseDown = (e: MouseEvent) => {
      if (outlinePopRef.current && !outlinePopRef.current.contains(e.target as Node)) {
        setOutlineOpen(false);
      }
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setOutlineOpen(false);
    };
    window.addEventListener('mousedown', onMouseDown);
    window.addEventListener('keydown', onKey);
    return () => {
      window.removeEventListener('mousedown', onMouseDown);
      window.removeEventListener('keydown', onKey);
    };
  }, [outlineOpen]);

  useEffect(() => {
    if (outlineOpen) {
      window.setTimeout(() => outlineSearchRef.current?.focus(), 0);
    } else {
      setOutlineQuery('');
      setOutlineShowAll(false);
    }
  }, [outlineOpen]);

  // Determine unmatched-section guard state
  const hasEntitySelection = Boolean(selectedItem || selectedCriterion);
  const selectionHasMatches = Boolean(
    (selectedItem && selectedItem.matched_sections.length > 0) ||
      (selectedCriterion && selectedCriterion.matched_sections.length > 0),
  );
  const isUnmatchedGuard =
    hasEntitySelection && !selectionHasMatches && !selectedSectionId && !manualBrowse;

  const targetSectionId = isUnmatchedGuard
    ? null
    : selectedSectionId ||
      selectedItem?.matched_sections[0]?.section_id ||
      selectedCriterion?.matched_sections[0]?.section_id ||
      selectedFinding?.section_id ||
      outline[0]?.section_id ||
      null;

  // Load target section
  useEffect(() => {
    setExpandedTables({});
    setShowAllImages(false);
    setLightboxMediaId(null);

    if (!targetSectionId) {
      setSection(null);
      setLoading(false);
      return;
    }

    if (offlineMode) {
      setSection(getSnapshotSection(targetSectionId));
      setLoading(false);
      return;
    }

    let cancelled = false;
    setLoading(true);
    api
      .getSection(projectId, targetSectionId)
      .then((res) => {
        if (!cancelled) setSection(res.section);
      })
      .catch(() => {
        if (!cancelled) setSection(null);
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });

    return () => {
      cancelled = true;
    };
  }, [projectId, targetSectionId, offlineMode]);

  // Quote & snippet pills + highlight terms
  const quotePills = useMemo(() => {
    const raw: string[] = [];
    if (selectedItem) {
      if (selectedItem.verbatim_quotes && selectedItem.verbatim_quotes.length > 0) {
        raw.push(...selectedItem.verbatim_quotes);
      } else if (selectedItem.evidence_excerpt) {
        raw.push(selectedItem.evidence_excerpt);
      }
    } else if (selectedCriterion) {
      if (selectedCriterion.response_evidence) {
        raw.push(selectedCriterion.response_evidence);
      }
    } else if (selectedFinding?.snippet) {
      raw.push(selectedFinding.snippet);
    }
    return raw.map(cleanQuoteFragment).filter((q) => q.length >= 4);
  }, [selectedItem, selectedCriterion, selectedFinding]);

  const highlightTerms = useMemo(() => {
    if (activeQuoteOverride) {
      return buildHighlightTerms([activeQuoteOverride]);
    }
    return buildHighlightTerms(quotePills);
  }, [activeQuoteOverride, quotePills]);

  // Auto-scroll to first highlighted match when section renders or active quote changes
  useEffect(() => {
    if (!section || loading || highlightTerms.length === 0) return;
    const raf = window.requestAnimationFrame(() => {
      const firstMark = sectionBodyRef.current?.querySelector('[data-evidence-mark="true"]');
      if (firstMark) {
        firstMark.scrollIntoView({ behavior: 'smooth', block: 'center' });
      }
    });
    return () => window.cancelAnimationFrame(raf);
  }, [section?.section_id, loading, highlightTerms]);

  // Outline helpers
  const warnSectionIds = useMemo(() => {
    const s = new Set<string>();
    for (const df of deterministicFindings) {
      if (df.section_id) s.add(df.section_id);
    }
    return s;
  }, [deterministicFindings]);

  const filteredOutline = useMemo(() => {
    const q = outlineQuery.trim().toLowerCase();
    return outline.filter((s) => {
      if (outlineOnlyWarn && !warnSectionIds.has(s.section_id)) return false;
      if (outlineOnlyImg && s.image_count <= 0) return false;
      if (!q) return true;
      const hay = `${s.page_label} ${s.number_label || ''} ${s.title} ${s.breadcrumb}`.toLowerCase();
      return hay.includes(q);
    });
  }, [outline, outlineQuery, outlineOnlyWarn, outlineOnlyImg, warnSectionIds]);

  const currentOutlineIdx = useMemo(() => {
    if (!section) return -1;
    return outline.findIndex((s) => s.section_id === section.section_id);
  }, [outline, section]);

  const citedMediaSet = useMemo(() => {
    const s = new Set<string>();
    if (selectedItem?.media_ids) {
      for (const m of selectedItem.media_ids) s.add(m);
    }
    if (selectedCriterion?.media_ids) {
      for (const m of selectedCriterion.media_ids) s.add(m);
    }
    return s;
  }, [selectedItem, selectedCriterion]);

  // Viewable media list for Lightbox navigation (excluding omitted/broken images)
  const viewableMediaIds = useMemo(() => {
    if (!section) return [];
    return section.media_ids.filter(
      (mid) => !(offlineMode && !hasSnapshotMedia(mid)) && !failedMedia[mid],
    );
  }, [section, offlineMode, failedMedia]);

  const lightboxIndex = lightboxMediaId ? viewableMediaIds.indexOf(lightboxMediaId) : -1;

  // Lightbox keyboard shortcuts: Esc, ArrowLeft, ArrowRight, r, +, -, 0
  useEffect(() => {
    if (!lightboxMediaId) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.preventDefault();
        setLightboxMediaId(null);
      } else if (e.key === 'ArrowLeft' && viewableMediaIds.length > 1) {
        e.preventDefault();
        const nextIdx = (lightboxIndex - 1 + viewableMediaIds.length) % viewableMediaIds.length;
        setLightboxMediaId(viewableMediaIds[nextIdx]);
        setLightboxZoom(1);
        setLightboxRotate(0);
      } else if (e.key === 'ArrowRight' && viewableMediaIds.length > 1) {
        e.preventDefault();
        const nextIdx = (lightboxIndex + 1) % viewableMediaIds.length;
        setLightboxMediaId(viewableMediaIds[nextIdx]);
        setLightboxZoom(1);
        setLightboxRotate(0);
      } else if (e.key === 'r' || e.key === 'R') {
        e.preventDefault();
        setLightboxRotate((deg) => (deg + 90) % 360);
      } else if (e.key === '+' || e.key === '=') {
        e.preventDefault();
        setLightboxZoom((z) => Math.min(3, Number((z + 0.25).toFixed(2))));
      } else if (e.key === '-') {
        e.preventDefault();
        setLightboxZoom((z) => Math.max(0.5, Number((z - 0.25).toFixed(2))));
      } else if (e.key === '0') {
        e.preventDefault();
        setLightboxZoom(1);
        setLightboxRotate(0);
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [lightboxMediaId, lightboxIndex, viewableMediaIds]);

  const openLightbox = (mid: string) => {
    setLightboxMediaId(mid);
    setLightboxZoom(1);
    setLightboxRotate(0);
  };

  const stepOutline = (delta: -1 | 1) => {
    if (outline.length === 0) return;
    const baseIdx = currentOutlineIdx >= 0 ? currentOutlineIdx : 0;
    const nextIdx = Math.max(0, Math.min(outline.length - 1, baseIdx + delta));
    const nextSec = outline[nextIdx];
    if (nextSec) {
      setManualBrowseForKey(selectionIdentity);
      onSelectSectionId(nextSec.section_id);
    }
  };

  const distinctParagraphPages = useMemo(() => {
    if (!section?.paragraph_pages || section.paragraph_pages.length === 0) return 0;
    return new Set(section.paragraph_pages.filter((p) => typeof p === 'number' && p > 0)).size;
  }, [section?.paragraph_pages]);

  const sectionHeaderBreadcrumb = useMemo(() => {
    if (!section) return '';
    if (section.number_label && !section.breadcrumb.includes(section.number_label)) {
      return `${section.number_label} ${section.breadcrumb}`;
    }
    return section.breadcrumb;
  }, [section]);

  if (!selectedItem && !selectedCriterion && !selectedFinding && outline.length === 0) {
    return (
      <div className="h-full flex items-center justify-center text-[12px] text-[#6E6E73] dark:text-[#98989D]">
        选择条目或章节预览原文
      </div>
    );
  }

  const visibleOutlineRows =
    outlineQuery.trim() || outlineOnlyWarn || outlineOnlyImg || outlineShowAll
      ? filteredOutline
      : filteredOutline.slice(0, OUTLINE_INITIAL_LIMIT);

  return (
    <div className="flex-1 overflow-y-auto overflow-x-hidden p-3.5 space-y-3 selectable-text print-scroll-reset">
      {/* Compact Back to Report button (single-pane mode) */}
      {showBackToReport && onBackToReport && (
        <div className="flex items-center justify-between gap-2 print-hidden">
          <button
            type="button"
            onClick={onBackToReport}
            className="h-[27px] px-2.5 rounded-[6px] macos-btn-secondary text-[11.5px] font-medium text-[#1D1D1F] dark:text-[#F5F5F7] flex items-center gap-1 transition-all active:scale-[0.98]"
          >
            <ArrowLeft className="w-3.5 h-3.5 text-[#515154] dark:text-[#AEAEB2]" />
            <span>返回报告</span>
          </button>
          {section && (
            <span
              title={section.page_estimated ? '估算页码' : '精准页码'}
              className="text-[11px] text-[#6E6E73] dark:text-[#98989D] tabular-nums"
            >
              {formatPageLabel(section.page_label, section.page_estimated)}
            </span>
          )}
        </div>
      )}

      {/* Clause Summary Card */}
      {selectedItem && (() => {
        const sym = mandatorySymbol(selectedItem);
        return (
        <div className="rounded-[10px] macos-card p-3 space-y-2 selectable-text">
          <div className="flex items-start justify-between gap-2">
            <div className="flex flex-wrap items-center gap-1.5 min-w-0">
              {sym && !selectedItem.title.includes(sym) && (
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
              <span className="text-[12.5px] font-semibold text-[#1D1D1F] dark:text-[#F5F5F7]">
                {selectedItem.item_id} · {selectedItem.title}
              </span>
              {selectedItem.quote_verified === false && (
                <span className="px-1.5 py-[0.5px] rounded-[4px] bg-[#FF9500]/12 dark:bg-[#FF9F0A]/18 text-[#92400E] dark:text-[#FFB340] text-[10px] font-semibold shrink-0">
                  未核实
                </span>
              )}
              {selectedItem.vision_verified && (
                <span className="inline-flex items-center gap-0.5 px-1.5 py-[0.5px] rounded-[4px] bg-[#007AFF]/10 dark:bg-[#0A84FF]/18 text-[#005FCC] dark:text-[#409CFF] text-[10px] font-medium shrink-0">
                  <Eye className="w-2.5 h-2.5" />
                  <span>视觉已验</span>
                </span>
              )}
            </div>
            {selectedItem.tender_source && (
              <span className="text-[10.5px] text-[#6E6E73] dark:text-[#98989D] macos-well px-1.5 py-0.5 rounded-[4px] shrink-0">
                {selectedItem.tender_source}
              </span>
            )}
          </div>

          <div className="text-[11.5px] text-[#515154] dark:text-[#AEAEB2] leading-relaxed">
            {selectedItem.requirement_text}
          </div>

          {selectedItem.conclusion && (
            <div className="text-[11.5px] font-medium text-[#005FCC] dark:text-[#409CFF] pt-1.5 border-t border-black/[0.05] dark:border-white/[0.06]">
              {stripUnverifiedPrefix(selectedItem.conclusion)}
            </div>
          )}

          {/* Compact verification_note callout when quote_verified === false */}
          {selectedItem.quote_verified === false && (
            <div className="flex items-start gap-1.5 px-2.5 py-1.5 rounded-[6px] bg-[#FF9500]/[0.09] dark:bg-[#FF9F0A]/[0.14] border border-[#FF9500]/25 dark:border-[#FF9F0A]/30 text-[11px] text-[#92400E] dark:text-[#FFB340]">
              <AlertTriangle className="w-3.5 h-3.5 shrink-0 mt-[1px]" />
              <span>
                {selectedItem.verification_note ||
                  '模型引用的原文片段未在定位章节中逐字匹配，请人工复核下方原文。'}
              </span>
            </div>
          )}

          {selectedItem.vision_note && (
            <div className="text-[11px] text-[#515154] dark:text-[#AEAEB2]">
              <strong className="font-semibold text-[#1D1D1F] dark:text-[#F5F5F7]">视觉核验：</strong>
              {selectedItem.vision_note}
            </div>
          )}

          {selectedItem.remediation && selectedItem.compliance_status !== 'passed' && (
            <div className="text-[11.5px] text-[#92400E] dark:text-[#FFB340] bg-[#FF9500]/[0.08] dark:bg-[#FF9F0A]/[0.12] border border-[#FF9500]/20 dark:border-[#FF9F0A]/25 px-2.5 py-1.5 rounded-[6px]">
              {selectedItem.remediation}
            </div>
          )}

          {/* Verbatim Quotes / Evidence Excerpt Pills */}
          {quotePills.length > 0 && (
            <div className="flex flex-wrap items-center gap-1.5 pt-1">
              {quotePills.slice(0, 4).map((q, idx) => {
                const isSelected = activeQuoteOverride === q;
                return (
                  <button
                    key={idx}
                    type="button"
                    title={q}
                    onClick={() =>
                      setActiveQuoteState((cur) =>
                        cur && cur.key === selectionIdentity && cur.quote === q
                          ? null
                          : { key: selectionIdentity, quote: q },
                      )
                    }
                    className={`max-w-full inline-flex items-center gap-1 px-2 py-0.5 rounded-[5px] text-[10.5px] transition-colors ${
                      isSelected
                        ? 'bg-[#FFD60A]/45 dark:bg-[#FFD60A]/30 text-[#1D1D1F] dark:text-[#F5F5F7] ring-1 ring-[#B45309]/40'
                        : 'bg-[#FFD60A]/20 dark:bg-[#FFD60A]/15 text-[#515154] dark:text-[#D1D1D6] hover:bg-[#FFD60A]/35'
                    }`}
                  >
                    <Quote className="w-2.5 h-2.5 shrink-0 opacity-70" />
                    <span className="truncate max-w-[240px]">{q}</span>
                  </button>
                );
              })}
            </div>
          )}

          {selectedItem.matched_sections.length > 0 &&
            (selectedItem.matched_sections.length > 1 ||
              (section && selectedItem.matched_sections[0].section_id !== section.section_id)) && (
              <div className="flex flex-wrap items-center gap-1.5 pt-1">
                {selectedItem.matched_sections.map((ms) => (
                  <button
                    key={ms.section_id}
                    type="button"
                    onClick={() => onSelectSectionId(ms.section_id)}
                    className={`px-2 py-0.5 rounded-[5px] text-[11px] transition-colors ${
                      section?.section_id === ms.section_id
                        ? 'macos-btn-primary'
                        : 'macos-well text-[#515154] dark:text-[#AEAEB2] hover:bg-black/[0.07] dark:hover:bg-white/[0.1]'
                    }`}
                  >
                    {ms.page_label} · {ms.breadcrumb.split(' > ').pop()}
                  </button>
                ))}
              </div>
            )}
        </div>
        );
      })()}

      {/* Scoring Criterion Summary Card */}
      {selectedCriterion && !selectedItem && (
        <div className="rounded-[10px] macos-card p-3 space-y-2 selectable-text">
          <div className="flex items-start justify-between gap-2">
            <div className="flex flex-wrap items-center gap-1.5 min-w-0">
              <Award className="w-3.5 h-3.5 text-[#007AFF] dark:text-[#409CFF] shrink-0" />
              <span className="text-[12.5px] font-semibold text-[#1D1D1F] dark:text-[#F5F5F7]">
                {selectedCriterion.criterion_id} · {selectedCriterion.title}
              </span>
              {selectedCriterion.score_status === 'failed' && (
                <span className="px-1.5 py-[0.5px] rounded-[4px] bg-[#FF3B30]/12 dark:bg-[#FF453A]/18 text-[#B91C1C] dark:text-[#FF6961] text-[10px] font-semibold shrink-0">
                  异常
                </span>
              )}
              {selectedCriterion.score_status === 'estimated' && (
                <span className="px-1.5 py-[0.5px] rounded-[4px] bg-[#FF9500]/12 dark:bg-[#FF9F0A]/18 text-[#92400E] dark:text-[#FFB340] text-[10px] font-semibold shrink-0">
                  估算
                </span>
              )}
              {selectedCriterion.score_status === 'not_evaluable' && (
                <span className="px-1.5 py-[0.5px] rounded-[4px] bg-black/[0.06] dark:bg-white/[0.1] text-[#6E6E73] dark:text-[#98989D] text-[10px] font-medium shrink-0">
                  待现场
                </span>
              )}
            </div>
            <span
              className={`text-[11.5px] font-bold macos-well px-2 py-0.5 rounded-[5px] shrink-0 tabular-nums ${
                selectedCriterion.score_status === 'failed'
                  ? 'text-[#B91C1C] dark:text-[#FF6961]'
                  : selectedCriterion.score_status === 'not_evaluable'
                    ? 'text-[#6E6E73] dark:text-[#98989D]'
                    : 'text-[#005FCC] dark:text-[#409CFF]'
              }`}
            >
              {selectedCriterion.score_status === 'failed'
                ? `异常 / ${selectedCriterion.max_score}分`
                : selectedCriterion.score_status === 'not_evaluable'
                  ? `待现场 / ${selectedCriterion.max_score}分`
                  : selectedCriterion.awarded_score !== null
                    ? `${selectedCriterion.awarded_score} / ${selectedCriterion.max_score}分`
                    : `满分 ${selectedCriterion.max_score}分`}
            </span>
          </div>

          {selectedCriterion.tender_source && (
            <div className="text-[10.5px] text-[#6E6E73] dark:text-[#98989D]">
              评分来源：{selectedCriterion.tender_source}
            </div>
          )}

          {selectedCriterion.scoring_rules && (
            <div className="text-[11.5px] text-[#515154] dark:text-[#AEAEB2] leading-relaxed">
              {selectedCriterion.scoring_rules}
            </div>
          )}

          {selectedCriterion.tender_evidence && (
            <div className="text-[11px] text-[#515154] dark:text-[#AEAEB2] pt-1.5 border-t border-black/[0.05] dark:border-white/[0.06]">
              <strong className="font-semibold text-[#1D1D1F] dark:text-[#F5F5F7]">招标要求：</strong>
              {selectedCriterion.tender_evidence}
            </div>
          )}

          {selectedCriterion.response_evidence && (
            <div className="text-[11px] text-[#515154] dark:text-[#AEAEB2]">
              <strong className="font-semibold text-[#1D1D1F] dark:text-[#F5F5F7]">响应依据：</strong>
              {selectedCriterion.response_evidence}
            </div>
          )}

          {selectedCriterion.rationale && (
            <div className="text-[11.5px] font-medium text-[#005FCC] dark:text-[#409CFF] pt-1">
              {selectedCriterion.rationale}
            </div>
          )}

          {selectedCriterion.vision_note && (
            <div className="text-[11px] text-[#515154] dark:text-[#AEAEB2]">
              <strong className="font-semibold text-[#1D1D1F] dark:text-[#F5F5F7]">视觉核验：</strong>
              {selectedCriterion.vision_note}
            </div>
          )}

          {selectedCriterion.improvement_tip && (
            <div className="text-[11.5px] text-[#92400E] dark:text-[#FFB340] bg-[#FF9500]/[0.08] dark:bg-[#FF9F0A]/[0.12] border border-[#FF9500]/20 dark:border-[#FF9F0A]/25 px-2.5 py-1.5 rounded-[6px]">
              {selectedCriterion.improvement_tip}
            </div>
          )}

          {quotePills.length > 0 && (
            <div className="flex flex-wrap items-center gap-1.5 pt-0.5">
              {quotePills.slice(0, 3).map((q, idx) => {
                const isSelected = activeQuoteOverride === q;
                return (
                  <button
                    key={idx}
                    type="button"
                    title={q}
                    onClick={() =>
                      setActiveQuoteState((cur) =>
                        cur && cur.key === selectionIdentity && cur.quote === q
                          ? null
                          : { key: selectionIdentity, quote: q },
                      )
                    }
                    className={`max-w-full inline-flex items-center gap-1 px-2 py-0.5 rounded-[5px] text-[10.5px] transition-colors ${
                      isSelected
                        ? 'bg-[#FFD60A]/45 dark:bg-[#FFD60A]/30 text-[#1D1D1F] dark:text-[#F5F5F7] ring-1 ring-[#B45309]/40'
                        : 'bg-[#FFD60A]/20 dark:bg-[#FFD60A]/15 text-[#515154] dark:text-[#D1D1D6] hover:bg-[#FFD60A]/35'
                    }`}
                  >
                    <Quote className="w-2.5 h-2.5 shrink-0 opacity-70" />
                    <span className="truncate max-w-[240px]">{q}</span>
                  </button>
                );
              })}
            </div>
          )}

          {selectedCriterion.matched_sections.length > 0 &&
            (selectedCriterion.matched_sections.length > 1 ||
              (section &&
                selectedCriterion.matched_sections[0].section_id !== section.section_id)) && (
              <div className="flex flex-wrap items-center gap-1.5 pt-1">
                {selectedCriterion.matched_sections.map((ms) => (
                  <button
                    key={ms.section_id}
                    type="button"
                    onClick={() => onSelectSectionId(ms.section_id)}
                    className={`px-2 py-0.5 rounded-[5px] text-[11px] transition-colors ${
                      section?.section_id === ms.section_id
                        ? 'macos-btn-primary'
                        : 'macos-well text-[#515154] dark:text-[#AEAEB2] hover:bg-black/[0.07] dark:hover:bg-white/[0.1]'
                    }`}
                  >
                    {ms.page_label} · {ms.breadcrumb.split(' > ').pop()}
                  </button>
                ))}
              </div>
            )}
        </div>
      )}

      {/* Deterministic Finding Summary Card */}
      {selectedFinding && !selectedItem && !selectedCriterion && (
        <div className="rounded-[10px] macos-card p-3 space-y-1.5 selectable-text">
          <div className="flex items-center justify-between gap-2">
            <div className="flex items-center gap-1.5 min-w-0">
              <ShieldAlert
                className={`w-3.5 h-3.5 shrink-0 ${
                  selectedFinding.severity === 'fatal'
                    ? 'text-[#DC2626] dark:text-[#FF6961]'
                    : 'text-[#B45309] dark:text-[#FFB340]'
                }`}
              />
              <span className="text-[12.5px] font-semibold text-[#1D1D1F] dark:text-[#F5F5F7] truncate">
                {selectedFinding.title}
              </span>
            </div>
            {selectedFinding.page_hint && (
              <span className="text-[10.5px] text-[#515154] dark:text-[#AEAEB2] macos-well px-1.5 py-0.5 rounded-[4px] shrink-0 tabular-nums">
                {selectedFinding.page_hint}
              </span>
            )}
          </div>
          <div className="text-[11.5px] text-[#515154] dark:text-[#AEAEB2]">
            {selectedFinding.detail}
          </div>
        </div>
      )}

      {/* Searchable Outline Combobox + Prev/Next Buttons */}
      {outline.length > 0 && (
        <div className="relative flex items-center gap-1.5 min-w-0 print-hidden" ref={outlinePopRef}>
          <button
            type="button"
            onClick={() => setOutlineOpen((v) => !v)}
            aria-expanded={outlineOpen}
            aria-label="选择文档章节"
            className="flex-1 min-w-0 h-[30px] rounded-[7px] macos-input px-2.5 flex items-center justify-between gap-2 text-left text-[11.5px] text-[#1D1D1F] dark:text-[#F5F5F7]"
          >
            <span className="flex items-center gap-1.5 min-w-0 truncate">
              <FileSearch className="w-3.5 h-3.5 text-[#6E6E73] dark:text-[#98989D] shrink-0" />
              {section ? (
                <span className="truncate">
                  <span className="text-[#6E6E73] dark:text-[#98989D] mr-1 tabular-nums">
                    [{formatPageLabel(section.page_label, section.page_estimated)}]
                  </span>
                  {section.title}
                </span>
              ) : (
                <span className="text-[#6E6E73] dark:text-[#98989D] truncate">
                  浏览章节目录（{outline.length} 节）…
                </span>
              )}
            </span>
            <ChevronsUpDown className="w-3.5 h-3.5 text-[#6E6E73] dark:text-[#98989D] shrink-0" />
          </button>

          <button
            type="button"
            disabled={currentOutlineIdx <= 0}
            onClick={() => stepOutline(-1)}
            title="上一章节"
            aria-label="上一章节"
            className="w-[28px] h-[30px] rounded-[7px] macos-btn-secondary text-[#1D1D1F] dark:text-[#F5F5F7] flex items-center justify-center shrink-0 disabled:opacity-40"
          >
            <ChevronLeft className="w-3.5 h-3.5" />
          </button>
          <button
            type="button"
            disabled={currentOutlineIdx < 0 || currentOutlineIdx >= outline.length - 1}
            onClick={() => stepOutline(1)}
            title="下一章节"
            aria-label="下一章节"
            className="w-[28px] h-[30px] rounded-[7px] macos-btn-secondary text-[#1D1D1F] dark:text-[#F5F5F7] flex items-center justify-center shrink-0 disabled:opacity-40"
          >
            <ChevronRight className="w-3.5 h-3.5" />
          </button>

          {outlineOpen && (
            <div className="absolute top-full left-0 right-0 mt-1.5 rounded-[11px] macos-popover p-2 z-40 space-y-2">
              <div className="flex items-center gap-1.5">
                <div className="relative flex-1">
                  <Search className="w-3.5 h-3.5 text-[#6E6E73] dark:text-[#98989D] absolute left-2 top-1/2 -translate-y-1/2 pointer-events-none" />
                  <input
                    ref={outlineSearchRef}
                    type="text"
                    value={outlineQuery}
                    onChange={(e) => setOutlineQuery(e.target.value)}
                    placeholder="搜索章节标题、路径或页码…"
                    className="w-full h-[27px] pl-7 pr-6 rounded-[6px] macos-input text-[11.5px] text-[#1D1D1F] dark:text-[#F5F5F7] placeholder:text-[#6E6E73] dark:placeholder:text-[#8E8E93]"
                  />
                  {outlineQuery && (
                    <button
                      type="button"
                      onClick={() => setOutlineQuery('')}
                      aria-label="清空章节搜索"
                      className="absolute right-1.5 top-1/2 -translate-y-1/2 text-[#6E6E73]"
                    >
                      <X className="w-3 h-3" />
                    </button>
                  )}
                </div>

                {warnSectionIds.size > 0 && (
                  <button
                    type="button"
                    aria-pressed={outlineOnlyWarn}
                    onClick={() => setOutlineOnlyWarn((v) => !v)}
                    className={`h-[27px] px-2 rounded-[6px] text-[10.5px] font-medium shrink-0 transition-colors ${
                      outlineOnlyWarn
                        ? 'bg-[#FF9500]/16 dark:bg-[#FF9F0A]/22 text-[#92400E] dark:text-[#FFB340]'
                        : 'macos-well text-[#515154] dark:text-[#AEAEB2]'
                    }`}
                  >
                    含预警
                  </button>
                )}

                <button
                  type="button"
                  aria-pressed={outlineOnlyImg}
                  onClick={() => setOutlineOnlyImg((v) => !v)}
                  className={`h-[27px] px-2 rounded-[6px] text-[10.5px] font-medium shrink-0 transition-colors ${
                    outlineOnlyImg
                      ? 'bg-[#007AFF]/14 dark:bg-[#0A84FF]/22 text-[#005FCC] dark:text-[#409CFF]'
                      : 'macos-well text-[#515154] dark:text-[#AEAEB2]'
                  }`}
                >
                  含图
                </button>
              </div>

              <div className="max-h-[260px] overflow-y-auto divide-y divide-black/[0.04] dark:divide-white/[0.05]">
                {visibleOutlineRows.length === 0 ? (
                  <div className="py-5 text-center text-[11.5px] text-[#6E6E73] dark:text-[#98989D]">
                    无匹配章节
                  </div>
                ) : (
                  visibleOutlineRows.map((s) => {
                    const isCur = section?.section_id === s.section_id;
                    const hasWarn = warnSectionIds.has(s.section_id);
                    return (
                      <button
                        key={s.section_id}
                        type="button"
                        onClick={() => {
                          setManualBrowseForKey(selectionIdentity);
                          onSelectSectionId(s.section_id);
                          setOutlineOpen(false);
                        }}
                        style={{ paddingLeft: `${8 + Math.min(3, Math.max(0, s.level - 1)) * 12}px` }}
                        className={`w-full pr-2 py-1.5 text-left text-[11.5px] flex items-center justify-between gap-2 rounded-[5px] transition-colors ${
                          isCur
                            ? 'bg-[#0062CC] dark:bg-[#0A84FF] text-white'
                            : 'text-[#1D1D1F] dark:text-[#F5F5F7] hover:bg-black/[0.05] dark:hover:bg-white/[0.08]'
                        }`}
                      >
                        <span className="truncate min-w-0 flex items-center gap-1.5">
                          <span
                            className={`text-[10.5px] tabular-nums shrink-0 ${
                              isCur ? 'text-white/85' : 'text-[#6E6E73] dark:text-[#98989D]'
                            }`}
                          >
                            [{formatPageLabel(s.page_label, s.page_estimated)}]
                          </span>
                          <span className="truncate">{s.title}</span>
                        </span>
                        <span className="flex items-center gap-1 shrink-0 tabular-nums">
                          {hasWarn && (
                            <span
                              className={`w-1.5 h-1.5 rounded-full ${
                                isCur ? 'bg-white' : 'bg-[#FF9500]'
                              }`}
                            />
                          )}
                          {s.image_count > 0 && (
                            <span
                              className={`text-[10px] ${
                                isCur ? 'text-white/85' : 'text-[#6E6E73] dark:text-[#98989D]'
                              }`}
                            >
                              {s.image_count}图
                            </span>
                          )}
                        </span>
                      </button>
                    );
                  })
                )}
              </div>

              {!outlineShowAll &&
                !outlineQuery.trim() &&
                !outlineOnlyWarn &&
                !outlineOnlyImg &&
                filteredOutline.length > OUTLINE_INITIAL_LIMIT && (
                  <button
                    type="button"
                    onClick={() => setOutlineShowAll(true)}
                    className="w-full py-1 text-[11px] font-medium text-[#005FCC] dark:text-[#409CFF] hover:underline"
                  >
                    显示全部 {filteredOutline.length} 节
                  </button>
                )}
            </div>
          )}
        </div>
      )}

      {/* Unmatched Section Guard Banner (Never silently show Cover Page sec_0000!) */}
      {isUnmatchedGuard ? (
        <div className="rounded-[10px] macos-card p-6 flex flex-col items-center justify-center text-center space-y-2.5">
          <div className="w-9 h-9 rounded-[10px] macos-well flex items-center justify-center">
            <FileSearch className="w-4 h-4 text-[#6E6E73] dark:text-[#98989D]" />
          </div>
          <div className="space-y-1">
            <div className="text-[13px] font-semibold text-[#1D1D1F] dark:text-[#F5F5F7]">
              未定位到对应响应章节
            </div>
            <div className="text-[11.5px] text-[#6E6E73] dark:text-[#98989D]">
              {selectedCriterion?.score_status === 'failed'
                ? '该评分项执行异常，未关联响应章节'
                : '当前条款未在响应文件中匹配到直接对应章节'}
            </div>
          </div>
          {outline.length > 0 && (
            <button
              type="button"
              onClick={() => {
                setManualBrowseForKey(selectionIdentity);
                setOutlineOpen(true);
              }}
              className="h-[28px] px-3 rounded-[7px] macos-btn-secondary text-[11.5px] font-medium text-[#1D1D1F] dark:text-[#F5F5F7]"
            >
              手动浏览目录
            </button>
          )}
        </div>
      ) : loading ? (
        <div className="py-12 flex items-center justify-center text-[#6E6E73] dark:text-[#98989D] gap-2 text-[12px]">
          <Loader2 className="w-4 h-4 animate-spin text-[#007AFF] dark:text-[#0A84FF]" />
          <span>加载中…</span>
        </div>
      ) : section ? (
        <div
          ref={sectionBodyRef}
          className="rounded-[10px] macos-card p-3.5 space-y-3 selectable-text"
        >
          <div className="flex items-start justify-between gap-2 pb-2 border-b border-black/[0.06] dark:border-white/[0.07]">
            <div className="text-[12px] font-semibold text-[#1D1D1F] dark:text-[#F5F5F7] leading-snug">
              {sectionHeaderBreadcrumb}
            </div>
            <span
              title={section.page_estimated ? '估算页码' : '精准页码'}
              className="px-2 py-0.5 rounded-[5px] bg-[#007AFF]/10 dark:bg-[#0A84FF]/18 text-[#005FCC] dark:text-[#409CFF] text-[11px] font-semibold shrink-0 tabular-nums"
            >
              {formatPageLabel(section.page_label, section.page_estimated)}
            </span>
          </div>

          {section.deterministic_findings.length > 0 && (
            <div className="space-y-1">
              {section.deterministic_findings.map((d) => (
                <div
                  key={d.finding_id}
                  className="px-2.5 py-1.5 rounded-[6px] bg-[#FF9500]/[0.08] dark:bg-[#FF9F0A]/[0.12] border border-[#FF9500]/25 dark:border-[#FF9F0A]/25 text-[11.5px] text-[#92400E] dark:text-[#FFB340]"
                >
                  {d.title}：{d.detail}
                </div>
              ))}
            </div>
          )}

          {/* Paragraphs with Inline Page Dividers & Verbatim Highlighting */}
          {section.paragraphs.length > 0 && (
            <div className="space-y-1.5 text-[12.5px] text-[#2C2C2E] dark:text-[#D1D1D6] leading-relaxed">
              {section.paragraphs.map((p, idx) => {
                const curPage = section.paragraph_pages?.[idx];
                const prevPage = idx > 0 ? section.paragraph_pages?.[idx - 1] : undefined;
                const showPageMarker =
                  distinctParagraphPages > 1 &&
                  typeof curPage === 'number' &&
                  curPage > 0 &&
                  curPage !== prevPage;

                return (
                  <React.Fragment key={idx}>
                    {showPageMarker && (
                      <div className="flex items-center gap-2 py-1 select-none">
                        <span className="h-[1px] flex-1 bg-black/[0.06] dark:bg-white/[0.08]" />
                        <span
                          title={section.page_estimated ? '估算页码' : '精准页码'}
                          className="text-[10px] font-medium text-[#6E6E73] dark:text-[#98989D] tabular-nums"
                        >
                          {section.page_estimated ? `~P${curPage}` : `P${curPage}`}
                        </span>
                        <span className="h-[1px] flex-1 bg-black/[0.06] dark:bg-white/[0.08]" />
                      </div>
                    )}
                    <p>{renderHighlightedText(p, highlightTerms)}</p>
                  </React.Fragment>
                );
              })}
            </div>
          )}

          {/* Word Tables (Sticky Header + Flagged-Only Empty Cell Alerts) */}
          {section.tables.map((tbl) => {
            const isExpanded = Boolean(expandedTables[tbl.table_id]);
            const hasMoreRows = tbl.rows.length > 35;
            const visibleRows = isExpanded ? tbl.rows : tbl.rows.slice(0, 35);
            const headerRow = visibleRows[0] ?? null;
            const bodyRows = visibleRows.slice(1);
            const flaggedEmpty = buildEmptyCellSet(tbl.empty_cells);

            return (
              <div
                key={tbl.table_id}
                className="border border-black/[0.08] dark:border-white/[0.09] rounded-[7px] overflow-hidden"
              >
                <div className={`overflow-x-auto ${isExpanded ? 'max-h-[420px] overflow-y-auto' : ''}`}>
                  <table className="w-full text-[11.5px] border-collapse">
                    {headerRow && (
                      <thead className="sticky top-0 z-10 bg-[#F2F2F5] dark:bg-[#2C2C32]">
                        <tr className="font-semibold text-[#1D1D1F] dark:text-[#F5F5F7] border-b border-black/[0.08] dark:border-white/[0.09]">
                          {headerRow.map((cell, cIdx) => (
                            <th
                              key={cIdx}
                              className="px-2 py-1.5 text-left border-r last:border-r-0 border-black/[0.05] dark:border-white/[0.06] align-top"
                            >
                              {cell ? renderHighlightedText(cell, highlightTerms) : '\u00A0'}
                            </th>
                          ))}
                        </tr>
                      </thead>
                    )}
                    <tbody>
                      {bodyRows.map((row, bIdx) => {
                        const rIdx = bIdx + 1;
                        return (
                          <tr
                            key={rIdx}
                            className="border-t border-black/[0.06] dark:border-white/[0.07] text-[#2C2C2E] dark:text-[#D1D1D6]"
                          >
                            {row.map((cell, cIdx) => {
                              const trimmed = (cell || '').trim();
                              const isFlaggedBlank = !trimmed && flaggedEmpty.has(`${rIdx}:${cIdx}`);
                              return (
                                <td
                                  key={cIdx}
                                  className={`px-2 py-1.5 border-r last:border-r-0 border-black/[0.05] dark:border-white/[0.06] align-top ${
                                    isFlaggedBlank
                                      ? 'bg-[#FF3B30]/[0.07] dark:bg-[#FF453A]/[0.14]'
                                      : ''
                                  }`}
                                >
                                  {trimmed ? (
                                    renderHighlightedText(cell, highlightTerms)
                                  ) : isFlaggedBlank ? (
                                    <span className="text-[#B91C1C] dark:text-[#FF6961] italic font-medium">
                                      空
                                    </span>
                                  ) : (
                                    <span className="text-[#AEAEB2] dark:text-[#636366]">—</span>
                                  )}
                                </td>
                              );
                            })}
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                </div>
                {hasMoreRows && (
                  <button
                    type="button"
                    onClick={() =>
                      setExpandedTables((prev) => ({
                        ...prev,
                        [tbl.table_id]: !isExpanded,
                      }))
                    }
                    className="w-full py-1.5 px-2.5 text-[11px] font-medium text-[#005FCC] dark:text-[#409CFF] bg-black/[0.025] dark:bg-white/[0.03] hover:bg-black/[0.045] dark:hover:bg-white/[0.06] border-t border-black/[0.06] dark:border-white/[0.07] text-center transition-colors print-hidden"
                  >
                    {isExpanded
                      ? '收起表格'
                      : `展开其余 ${tbl.rows.length - 35} 行（共 ${tbl.rows.length} 行）`}
                  </button>
                )}
              </div>
            );
          })}

          {/* Embedded Excel Spreadsheets */}
          {(section.embedded_spreadsheets ?? []).map((xls) =>
            xls.sheets.length === 0 && xls.parse_error ? (
              <div
                key={xls.attachment_id}
                className="px-2.5 py-2 rounded-[7px] bg-[#FF9500]/[0.08] dark:bg-[#FF9F0A]/[0.12] border border-[#FF9500]/25 dark:border-[#FF9F0A]/25 text-[11.5px] text-[#92400E] dark:text-[#FFB340] flex items-center gap-2"
              >
                <FileSpreadsheet className="w-3.5 h-3.5 shrink-0" />
                <span className="truncate">
                  内嵌 Excel《{xls.filename}》解析失败：{xls.parse_error}
                </span>
              </div>
            ) : (
              xls.sheets.map((sh, sIdx) => {
                const key = `${xls.attachment_id}_${sIdx}`;
                const isExpanded = Boolean(expandedTables[key]);
                const hasMoreRows = sh.rows.length > 35;
                const visibleRows = isExpanded ? sh.rows : sh.rows.slice(0, 35);
                const flaggedEmpty = buildEmptyCellSet(sh.empty_cells);
                const hdrIdx = Math.max(0, Math.min(sh.header_row_idx, visibleRows.length - 1));

                return (
                  <div
                    key={key}
                    className="border border-[#007AFF]/20 dark:border-[#0A84FF]/25 rounded-[7px] overflow-hidden"
                  >
                    <div className="px-2.5 py-1.5 bg-[#007AFF]/[0.05] dark:bg-[#0A84FF]/[0.1] border-b border-black/[0.06] dark:border-white/[0.07] flex items-center justify-between gap-2 text-[11px] font-medium text-[#1D1D1F] dark:text-[#F5F5F7]">
                      <span className="flex items-center gap-1.5 truncate">
                        <FileSpreadsheet className="w-3.5 h-3.5 text-[#007AFF] dark:text-[#409CFF] shrink-0" />
                        <span className="truncate">
                          内嵌 Excel：{xls.filename} · {sh.sheet_name}
                        </span>
                      </span>
                      <span className="text-[10px] text-[#6E6E73] dark:text-[#98989D] tabular-nums shrink-0">
                        {sh.row_count}行×{sh.col_count}列
                      </span>
                    </div>
                    <div
                      className={`overflow-x-auto ${isExpanded ? 'max-h-[420px] overflow-y-auto' : ''}`}
                    >
                      <table className="w-full text-[11.5px] border-collapse">
                        <tbody>
                          {visibleRows.map((row, rIdx) => {
                            const isHdr = rIdx === hdrIdx;
                            return (
                              <tr
                                key={rIdx}
                                className={
                                  isHdr
                                    ? 'sticky top-0 z-10 bg-[#F2F2F5] dark:bg-[#2C2C32] font-semibold text-[#1D1D1F] dark:text-[#F5F5F7]'
                                    : 'border-t border-black/[0.06] dark:border-white/[0.07] text-[#2C2C2E] dark:text-[#D1D1D6]'
                                }
                              >
                                {row.map((cell, cIdx) => {
                                  const trimmed = (cell || '').trim();
                                  const isFlaggedBlank =
                                    !isHdr && !trimmed && flaggedEmpty.has(`${rIdx}:${cIdx}`);
                                  return (
                                    <td
                                      key={cIdx}
                                      className={`px-2 py-1.5 border-r last:border-r-0 border-black/[0.05] dark:border-white/[0.06] align-top ${
                                        isFlaggedBlank
                                          ? 'bg-[#FF3B30]/[0.07] dark:bg-[#FF453A]/[0.14]'
                                          : ''
                                      }`}
                                    >
                                      {trimmed ? (
                                        renderHighlightedText(cell, highlightTerms)
                                      ) : isFlaggedBlank ? (
                                        <span className="text-[#DC2626] dark:text-[#FF6961] italic font-medium">
                                          空
                                        </span>
                                      ) : (
                                        <span className="text-[#AEAEB2] dark:text-[#636366]">—</span>
                                      )}
                                    </td>
                                  );
                                })}
                              </tr>
                            );
                          })}
                        </tbody>
                      </table>
                    </div>
                    {hasMoreRows && (
                      <button
                        type="button"
                        onClick={() =>
                          setExpandedTables((prev) => ({
                            ...prev,
                            [key]: !isExpanded,
                          }))
                        }
                        className="w-full py-1.5 px-2.5 text-[11px] font-medium text-[#005FCC] dark:text-[#409CFF] bg-black/[0.025] dark:bg-white/[0.03] hover:bg-black/[0.045] dark:hover:bg-white/[0.06] border-t border-black/[0.06] dark:border-white/[0.07] text-center transition-colors print-hidden"
                      >
                        {isExpanded
                          ? '收起表格'
                          : `展开其余 ${sh.rows.length - 35} 行（共 ${sh.rows.length} 行）`}
                      </button>
                    )}
                  </div>
                );
              })
            ),
          )}

          {/* Paginated Scan Gallery with Clean Omitted-Media Placeholder */}
          {section.media_ids.length > 0 && (() => {
            const totalImgs = section.media_ids.length;
            const visibleMediaIds = showAllImages
              ? section.media_ids
              : section.media_ids.slice(0, GALLERY_PAGE_SIZE);
            const remaining = totalImgs - visibleMediaIds.length;

            return (
              <div className="space-y-2 pt-1">
                <div className="text-[11px] font-semibold text-[#6E6E73] dark:text-[#98989D] flex items-center justify-between gap-2">
                  <span className="flex items-center gap-1.5">
                    <ImageIcon className="w-3.5 h-3.5 text-[#007AFF] dark:text-[#409CFF]" />
                    <span>扫描件 ({totalImgs})</span>
                  </span>
                  {totalImgs > GALLERY_PAGE_SIZE && showAllImages && (
                    <button
                      type="button"
                      onClick={() => setShowAllImages(false)}
                      className="text-[10.5px] font-medium text-[#005FCC] dark:text-[#409CFF] hover:underline print-hidden"
                    >
                      收起画廊
                    </button>
                  )}
                </div>

                <div className="grid grid-cols-2 gap-2.5">
                  {visibleMediaIds.map((mid, idx) => {
                    const isCited = citedMediaSet.has(mid);
                    const isOmitted = offlineMode && !hasSnapshotMedia(mid);
                    const isBroken = Boolean(failedMedia[mid]);

                    if (isOmitted || isBroken) {
                      return (
                        <div
                          key={mid}
                          title={
                            isOmitted
                              ? `未引用章节原图已省略以减小离线报告体积${snapshotOmittedCount > 0 ? `（共省略 ${snapshotOmittedCount} 张）` : ''}`
                              : '扫描件加载失败'
                          }
                          className="rounded-[8px] macos-well p-2 flex flex-col justify-between gap-1.5"
                        >
                          <div className="h-32 rounded-[5px] border border-dashed border-black/[0.12] dark:border-white/[0.14] bg-black/[0.02] dark:bg-white/[0.02] flex flex-col items-center justify-center gap-1.5 px-2 text-center">
                            <ImageOff className="w-5 h-5 text-[#6E6E73] dark:text-[#98989D]" />
                            <span className="text-[11px] font-medium text-[#515154] dark:text-[#AEAEB2]">
                              {isOmitted ? '未引用原图已省略' : '扫描件加载失败'}
                            </span>
                          </div>
                          <div className="flex items-center justify-between gap-1 text-[10px] text-[#6E6E73] dark:text-[#98989D] tabular-nums">
                            <span>
                              图 {idx + 1}/{totalImgs}
                            </span>
                            <span className="font-mono truncate">{mid}</span>
                          </div>
                        </div>
                      );
                    }

                    return (
                      <div
                        key={mid}
                        onClick={() => openLightbox(mid)}
                        className={`group rounded-[8px] macos-well overflow-hidden cursor-zoom-in p-1.5 transition-all ${
                          isCited ? 'ring-1 ring-[#007AFF]/50 dark:ring-[#0A84FF]/60' : ''
                        }`}
                      >
                        <div className="rounded-[5px] overflow-hidden bg-white">
                          <img
                            src={api.getMediaUrl(projectId, mid)}
                            alt={`图 ${idx + 1}/${totalImgs} ${mid}`}
                            loading="lazy"
                            onError={() =>
                              setFailedMedia((prev) => ({ ...prev, [mid]: true }))
                            }
                            className="w-full h-36 object-contain group-hover:scale-[1.02] transition-transform"
                          />
                        </div>
                        <div className="pt-1 px-0.5 flex items-center justify-between gap-1 text-[10px] text-[#6E6E73] dark:text-[#98989D] tabular-nums">
                          <span>
                            图 {idx + 1}/{totalImgs}
                          </span>
                          {isCited ? (
                            <span className="inline-flex items-center gap-1 text-[#005FCC] dark:text-[#409CFF] font-medium shrink-0">
                              <span className="w-1.5 h-1.5 rounded-full bg-[#007AFF] dark:bg-[#0A84FF]" />
                              <span>视觉已验</span>
                            </span>
                          ) : (
                            <span className="font-mono truncate">{mid}</span>
                          )}
                        </div>
                      </div>
                    );
                  })}
                </div>

                {remaining > 0 && (
                  <button
                    type="button"
                    onClick={() => setShowAllImages(true)}
                    className="w-full h-[30px] rounded-[7px] macos-btn-secondary text-[11.5px] font-medium text-[#005FCC] dark:text-[#409CFF] print-hidden"
                  >
                    展开其余 {remaining} 张
                  </button>
                )}
              </div>
            );
          })()}

          {section.paragraphs.length === 0 &&
            section.tables.length === 0 &&
            (section.embedded_spreadsheets?.length ?? 0) === 0 &&
            section.media_ids.length === 0 && (
              <div className="py-6 text-center text-[12px] text-[#6E6E73] dark:text-[#98989D]">
                无直接正文
              </div>
            )}
        </div>
      ) : null}

      {/* Enhanced Quick Look Lightbox (Prev/Next, Counter, 90° Rotate, Zoom, Esc) */}
      {lightboxMediaId && lightboxIndex >= 0 && (
        <div
          data-lightbox-open="true"
          onClick={() => setLightboxMediaId(null)}
          className="fixed inset-0 bg-black/85 backdrop-blur-md z-50 flex flex-col select-none print-hidden"
        >
          {/* Lightbox Top Controls */}
          <div
            onClick={(e) => e.stopPropagation()}
            className="h-[48px] px-4 flex items-center justify-between gap-3 text-white bg-black/35 border-b border-white/10 shrink-0"
          >
            <div className="flex items-center gap-2 text-[12px] tabular-nums min-w-0">
              <span className="px-2 py-0.5 rounded-full bg-white/15 font-medium">
                {lightboxIndex + 1} / {viewableMediaIds.length}
              </span>
              <span className="font-mono text-white/75 truncate">{lightboxMediaId}</span>
              {citedMediaSet.has(lightboxMediaId) && (
                <span className="px-1.5 py-0.5 rounded-[4px] bg-[#0A84FF]/35 text-[#8AC4FF] text-[10.5px] font-medium">
                  视觉已验
                </span>
              )}
            </div>

            <div className="flex items-center gap-1.5 shrink-0">
              <button
                type="button"
                onClick={() => setLightboxRotate((d) => (d + 90) % 360)}
                title="旋转 90° (R)"
                aria-label="旋转 90 度"
                className="h-7 px-2 rounded-[6px] bg-white/12 hover:bg-white/22 text-white text-[11.5px] flex items-center gap-1 transition-colors"
              >
                <RotateCw className="w-3.5 h-3.5" />
                <span className="hidden sm:inline">90°</span>
              </button>
              <button
                type="button"
                onClick={() => setLightboxZoom((z) => Math.max(0.5, Number((z - 0.25).toFixed(2))))}
                title="缩小 (-)"
                aria-label="缩小"
                className="w-7 h-7 rounded-[6px] bg-white/12 hover:bg-white/22 text-white flex items-center justify-center transition-colors"
              >
                <ZoomOut className="w-3.5 h-3.5" />
              </button>
              <button
                type="button"
                onClick={() => {
                  setLightboxZoom(1);
                  setLightboxRotate(0);
                }}
                title="重置缩放 (0)"
                aria-label="重置缩放"
                className="h-7 px-2 rounded-[6px] bg-white/12 hover:bg-white/22 text-white text-[11.5px] tabular-nums transition-colors"
              >
                {Math.round(lightboxZoom * 100)}%
              </button>
              <button
                type="button"
                onClick={() => setLightboxZoom((z) => Math.min(3, Number((z + 0.25).toFixed(2))))}
                title="放大 (+)"
                aria-label="放大"
                className="w-7 h-7 rounded-[6px] bg-white/12 hover:bg-white/22 text-white flex items-center justify-center transition-colors"
              >
                <ZoomIn className="w-3.5 h-3.5" />
              </button>
              <span className="w-[1px] h-4 bg-white/15 mx-0.5" />
              <button
                type="button"
                onClick={() => setLightboxMediaId(null)}
                title="关闭 (Esc)"
                aria-label="关闭灯箱"
                className="w-7 h-7 rounded-full bg-white/15 hover:bg-white/28 text-white flex items-center justify-center transition-colors"
              >
                <X className="w-4 h-4" />
              </button>
            </div>
          </div>

          {/* Image Stage */}
          <div className="relative flex-1 min-h-0 flex items-center justify-center overflow-auto p-6">
            {viewableMediaIds.length > 1 && (
              <button
                type="button"
                onClick={(e) => {
                  e.stopPropagation();
                  const prevIdx =
                    (lightboxIndex - 1 + viewableMediaIds.length) % viewableMediaIds.length;
                  setLightboxMediaId(viewableMediaIds[prevIdx]);
                  setLightboxZoom(1);
                  setLightboxRotate(0);
                }}
                aria-label="上一张"
                title="上一张 (←)"
                className="absolute left-4 top-1/2 -translate-y-1/2 z-10 w-9 h-9 rounded-full bg-white/15 hover:bg-white/28 text-white flex items-center justify-center transition-colors"
              >
                <ChevronLeft className="w-5 h-5" />
              </button>
            )}

            <img
              src={api.getMediaUrl(projectId, lightboxMediaId)}
              alt={lightboxMediaId}
              onClick={(e) => e.stopPropagation()}
              onDoubleClick={(e) => {
                e.stopPropagation();
                setLightboxZoom((z) => (z > 1.1 ? 1 : 1.75));
              }}
              style={{
                transform: `scale(${lightboxZoom}) rotate(${lightboxRotate}deg)`,
              }}
              className="max-w-full max-h-full rounded-[10px] shadow-2xl bg-white transition-transform duration-150 cursor-zoom-in"
            />

            {viewableMediaIds.length > 1 && (
              <button
                type="button"
                onClick={(e) => {
                  e.stopPropagation();
                  const nextIdx = (lightboxIndex + 1) % viewableMediaIds.length;
                  setLightboxMediaId(viewableMediaIds[nextIdx]);
                  setLightboxZoom(1);
                  setLightboxRotate(0);
                }}
                aria-label="下一张"
                title="下一张 (→)"
                className="absolute right-4 top-1/2 -translate-y-1/2 z-10 w-9 h-9 rounded-full bg-white/15 hover:bg-white/28 text-white flex items-center justify-center transition-colors"
              >
                <ChevronRight className="w-5 h-5" />
              </button>
            )}
          </div>
        </div>
      )}
    </div>
  );
};
