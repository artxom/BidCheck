"""Concurrent sub-inspection worker engine combining built-in deterministic rules, text LLM, and on-demand Vision VLM."""

from __future__ import annotations

import asyncio
import re
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

from backend.agents.scoring_engine import (
    _CERT_ENTITY_RULES,
    _QUOTED_REF_RE,
    score_single_criterion,
    select_vision_media_ids,
)
from backend.db import (
    append_message,
    get_project,
    save_scoring_plan,
    update_scoring_criterion,
    upsert_checklist_item,
)
from backend.llm.gateway import EVENT_BUS, LLM_GATEWAY
from backend.llm.prompts import TEXT_WORKER_SYSTEM_PROMPT, VISION_WORKER_SYSTEM_PROMPT
from backend.parsers.indexer import (
    SectionRetriever,
    build_response_outline_summary,
    extract_media_jpeg,
    parse_and_cache_document,
)
from backend.parsers.models import DeterministicFinding, DocumentAST, EmbeddedSpreadsheet, SectionNode
from backend.schemas import (
    CATEGORY_LABELS,
    ChecklistItem,
    MatchedSectionRef,
    ScoringCriterionItem,
    TextWorkerResponsePayload,
    VisionWorkerResponsePayload,
)

# Per-item safety timeout (seconds) so one hung API call cannot stall an entire concurrent batch
WORKER_ITEM_TIMEOUT_SEC: float = 240.0

_COMPACT_STRIP_RE = re.compile(r"[^\u4e00-\u9fa5a-z0-9.%]+")
_EXPLICIT_QUOTE_RE = re.compile(r"[“\"「『]([^”\"」』]{4,120})[”\"」』]")
_ELLIPSIS_SPLIT_RE = re.compile(r"(?:\.{2,}|…+|……)")
_SIGNIFICANT_NUM_RE = re.compile(r"(?:[a-z]{2,}\d+[a-z0-9\-]*|\d+(?:\.\d+)?%?)")
_CITATION_META_RE = re.compile(
    r"(?:(?<![a-z0-9])[pP]\d+(?:\s*[-~–—]\s*[pP]?\d+)?|第\s*\d+\s*页|\b(?:sec|tbl|img|att|xls)_[a-z0-9_]+\b)",
    re.IGNORECASE,
)
_FATAL_DET_RULE_TYPES = (
    "placeholder_text",
    "empty_section",
    "empty_table_cell",
    "template_format_mismatch",
    "wrong_entity_or_lot",
    "cover_blank",
)
_GENERIC_EXCERPT_WORDS = {
    "已提供", "已附", "已响应", "满足", "完全满足", "符合", "要求", "相关", "内容",
    "材料", "证明", "扫描件", "复印件", "章节", "表格", "响应", "投标", "文件",
    "承诺", "具备", "提供", "完整", "齐全", "清晰", "有效", "情况", "说明",
}
_CHECKLIST_ENTITY_RULES: tuple[tuple[re.Pattern[str], list[str]], ...] = (
    *_CERT_ENTITY_RULES,
    (re.compile(r"tmmi", re.I), ["TMMI"]),
    (re.compile(r"软件企业|双软"), ["软件企业", "双软"]),
    (re.compile(r"营业执照|三证合一"), ["营业执照", "三证合一"]),
    (re.compile(r"信用中国|失信被执行人|重大税收违法|政府采购严重违法"), ["信用中国", "信用声明", "失信被执行人", "重大税收违法"]),
    (re.compile(r"完税|纳税"), ["完税证明", "纳税证明", "缴纳税收"]),
    (re.compile(r"社保|社会保障"), ["社保缴纳证明", "社保证明", "社会保障"]),
    (re.compile(r"学历|学位"), ["学历", "学位", "毕业证"]),
    (re.compile(r"履历|简历"), ["履历表", "简历", "拟投入人员情况表", "拟投入人员"]),
    (re.compile(r"资产负债表"), ["资产负债表"]),
    (re.compile(r"利润表|损益表"), ["利润表", "损益表"]),
    (re.compile(r"现金流量表"), ["现金流量表"]),
    (re.compile(r"审计报告|财务报表"), ["审计报告", "财务报表", "财务审计"]),
    (re.compile(r"身份证"), ["身份证", "法定代表人身份证明", "授权委托书"]),
)
_TITLE_NUM_PREFIX_RE = re.compile(
    r"^\s*(?:第[一二三四五六七八九十\d]+[条款项章部分]\s*|"
    r"[（(][一二三四五六七八九十\d]+[)）]\s*|"
    r"(?!(?:19|20)\d{2}(?:[^\d]|$))\d+(?:\.\d+)+[、.．)）\s]*|"
    r"(?!(?:19|20)\d{2}(?:[^\d]|$))\d+[、.．)）]\s*|"
    r"[一二三四五六七八九十]+[、.．]\s*)"
)


def _diversity_title_key(sec: SectionNode) -> str:
    """Year-aware normalized leaf title so repeated siblings (e.g. 7x 社保缴纳证明) share a key
    while distinct years (e.g. 2024利润表 vs 2023利润表) stay distinct."""
    raw = unicodedata.normalize("NFKC", sec.title or "").strip().lower()
    clean = _TITLE_NUM_PREFIX_RE.sub("", raw).strip() or raw
    clean = re.sub(r"\s+", "", clean)
    m_yr = re.search(r"(20\d{2})", unicodedata.normalize("NFKC", sec.breadcrumb or ""))
    if m_yr and m_yr.group(1) not in clean:
        return f"{m_yr.group(1)}:{clean}"
    return clean


def _extract_checklist_proof_groups(item: ChecklistItem) -> list[list[str]]:
    blob = unicodedata.normalize("NFKC", f"{item.title} {item.requirement_text} {' '.join(item.search_keywords)}")
    groups: list[list[str]] = []
    seen_primary: set[str] = set()
    for pat, aliases in _CHECKLIST_ENTITY_RULES:
        if pat.search(blob):
            key = aliases[0].lower()
            if key not in seen_primary:
                seen_primary.add(key)
                groups.append(aliases)
    for m in _QUOTED_REF_RE.finditer(blob):
        name = m.group(1).strip()
        if name and name.lower() not in seen_primary:
            seen_primary.add(name.lower())
            groups.append([name])
    return groups


def _retrieve_checklist_candidates(
    item: ChecklistItem,
    response_ast: DocumentAST,
    retriever: SectionRetriever,
    top_k: int = 9,
    max_per_title: int = 2,
) -> list[SectionNode]:
    """Retrieve diverse candidate sections with repeated-sibling cap + proof-entity backfill."""
    pool = list(
        retriever.search(
            f"{item.title} {item.requirement_text}",
            keywords=item.search_keywords,
            top_k=max(18, top_k * 2),
        )
    )
    selected: list[SectionNode] = []
    deferred: list[SectionNode] = []
    title_counts: dict[str, int] = {}

    for sec in pool:
        dkey = _diversity_title_key(sec)
        if title_counts.get(dkey, 0) < max_per_title:
            selected.append(sec)
            title_counts[dkey] = title_counts.get(dkey, 0) + 1
            if len(selected) >= top_k:
                break
        else:
            deferred.append(sec)

    if len(selected) < top_k and deferred:
        for sec in deferred:
            selected.append(sec)
            if len(selected) >= top_k:
                break

    proof_groups = _extract_checklist_proof_groups(item)
    if not proof_groups:
        return selected

    xls_by_id = {x.attachment_id: x for x in response_ast.embedded_spreadsheets}

    def _sec_text_lower(sec: SectionNode) -> str:
        parts = [sec.breadcrumb, " ".join(sec.paragraphs[:8])]
        for tb in sec.tables[:4]:
            parts.append(tb.markdown[:3000])
        for xid in sec.embedded_spreadsheets[:2]:
            xobj = xls_by_id.get(xid)
            if xobj:
                for sh in xobj.sheets[:2]:
                    parts.append(sh.markdown[:2000])
        return unicodedata.normalize("NFKC", " ".join(parts)).lower()

    hit_ids = {s.section_id for s in selected}
    covered_bcs = [unicodedata.normalize("NFKC", s.breadcrumb).lower() for s in selected]
    covered_texts = [_sec_text_lower(s) for s in selected]
    extra_hits: list[SectionNode] = []

    for grp in proof_groups:
        aliases_low = [a.lower() for a in grp]
        # Skip only when a selected section's own breadcrumb already represents this proof entity
        if any(any(a in bc for a in aliases_low) for bc in covered_bcs):
            continue

        # Look for a dedicated breadcrumb-matching section first so passing mentions in a summary
        # table (e.g. "| 姓名 | 学历 |" or "具备CMMI5") do not suppress dedicated certificate/scan leaves
        dedicated_best: SectionNode | None = None
        for sec in response_ast.sections:
            if sec.section_id in hit_ids:
                continue
            bc_low = unicodedata.normalize("NFKC", sec.breadcrumb).lower()
            if any(a in bc_low for a in aliases_low):
                has_content = bool(sec.paragraphs or sec.tables or sec.media_ids or sec.embedded_spreadsheets)
                if has_content:
                    dedicated_best = sec
                    break
                if dedicated_best is None:
                    dedicated_best = sec

        if dedicated_best is not None and bool(
            dedicated_best.paragraphs
            or dedicated_best.tables
            or dedicated_best.media_ids
            or dedicated_best.embedded_spreadsheets
        ):
            best: SectionNode | None = dedicated_best
        elif any(any(a in txt for a in aliases_low) for txt in covered_texts):
            continue
        else:
            best = dedicated_best
            if best is None:
                sub_hits = retriever.search(" ".join(grp[:3]), keywords=grp, top_k=2)
                for sh in sub_hits:
                    if sh.section_id not in hit_ids and any(a in _sec_text_lower(sh) for a in aliases_low):
                        best = sh
                        break

        if best is not None:
            hit_ids.add(best.section_id)
            covered_bcs.append(unicodedata.normalize("NFKC", best.breadcrumb).lower())
            covered_texts.append(_sec_text_lower(best))
            extra_hits.append(best)

    if not extra_hits:
        return selected

    # Fit extra proof hits within max_hits without ever evicting newly backfilled proofs or top-2 initial hits
    max_hits = max(top_k, 10)
    protected_ids = {eh.section_id for eh in extra_hits}
    combined = list(selected)
    for eh in extra_hits:
        if len(combined) >= max_hits:
            key_counts: dict[str, int] = {}
            for s in combined:
                k = _diversity_title_key(s)
                key_counts[k] = key_counts.get(k, 0) + 1
            evict_idx: int | None = None
            for i in range(len(combined) - 1, 1, -1):
                if combined[i].section_id in protected_ids:
                    continue
                if key_counts.get(_diversity_title_key(combined[i]), 0) > 1:
                    evict_idx = i
                    break
            if evict_idx is None:
                for i in range(len(combined) - 1, 1, -1):
                    if combined[i].section_id not in protected_ids:
                        evict_idx = i
                        break
            if evict_idx is None:
                for i in range(len(combined) - 1, -1, -1):
                    if combined[i].section_id not in protected_ids:
                        evict_idx = i
                        break
            if evict_idx is not None:
                combined.pop(evict_idx)
        if len(combined) < max_hits:
            combined.append(eh)
    return combined[:max_hits]


@dataclass
class QuoteVerificationResult:
    verified: bool | None = None
    verified_quotes: list[str] = field(default_factory=list)
    unverified_quotes: list[str] = field(default_factory=list)
    relocated_sections: list[MatchedSectionRef] = field(default_factory=list)
    should_downgrade: bool = False
    note: str = ""


def _compact_quote_text(text: str) -> str:
    """Normalize text for verbatim matching (NFKC, lowercase, strip whitespace/punctuation/markdown)."""
    nfkc = unicodedata.normalize("NFKC", text or "").lower()
    return _COMPACT_STRIP_RE.sub("", nfkc)


def _extract_significant_numbers(text: str) -> set[str]:
    """Extract significant numeric/standard tokens (e.g. '1500', '99.99%', 'iso9001', 'cmmi5')."""
    nfkc = unicodedata.normalize("NFKC", text or "").lower()
    # Normalize thousands separators (1,500 -> 1500) and spaced codes (ISO 9001 -> iso9001)
    nfkc = re.sub(r"(?<=\d),(?=\d{3}\b)", "", nfkc)
    nfkc = re.sub(r"([a-z]{2,})\s+(\d)", r"\1\2", nfkc)
    out: set[str] = set()
    for m in _SIGNIFICANT_NUM_RE.findall(nfkc):
        # Ignore bare single digits like "1" or "2" (often list/chapter numbers) unless paired with % or letters
        if len(m) >= 2 or "%" in m or "." in m:
            out.add(m)
    return out


def _build_section_corpus(
    sec: SectionNode,
    xls_by_id: dict[str, EmbeddedSpreadsheet],
) -> tuple[str, int]:
    """Build full searchable raw text of a section (including full tables & embedded Excel rows)."""
    parts: list[str] = [sec.title, sec.breadcrumb]
    body_chars = 0
    if sec.paragraphs:
        p_txt = "\n".join(sec.paragraphs)
        parts.append(p_txt)
        body_chars += len(p_txt)
    for tbl in sec.tables:
        if tbl.headers:
            parts.append(" ".join(tbl.headers))
        for row in tbl.rows:
            row_txt = " ".join(c for c in row if c)
            parts.append(row_txt)
            body_chars += len(row_txt)
        if tbl.markdown:
            parts.append(tbl.markdown)
    for xid in sec.embedded_spreadsheets:
        xobj = xls_by_id.get(xid)
        if xobj:
            parts.append(f"{xobj.filename} {xobj.context_text}")
            for sh in xobj.sheets:
                parts.append(f"{sh.sheet_name} {' '.join(sh.headers)}")
                for row in sh.rows:
                    row_txt = " ".join(str(c) for c in row if c)
                    parts.append(row_txt)
                    body_chars += len(row_txt)
                if sh.markdown:
                    parts.append(sh.markdown)
    return "\n".join(parts), body_chars


def _quote_exists_in_corpus(quote: str, corpus_compact: str, corpus_nums: set[str]) -> bool:
    """Verify that `quote` appears verbatim in `corpus_compact` without altered numeric/code tokens."""
    q_compact = _compact_quote_text(quote)
    if not q_compact:
        return False
    # Check every significant number/code in quote actually exists in the source corpus (exact token match)
    q_nums = _extract_significant_numbers(quote)
    for num in q_nums:
        if num not in corpus_nums:
            return False

    # Support ellipsis-shortened verbatim excerpts: every substantive segment must match verbatim
    raw_segs = [s.strip() for s in _ELLIPSIS_SPLIT_RE.split(quote) if s.strip()]
    segs_compact = [_compact_quote_text(s) for s in raw_segs]
    segs_compact = [s for s in segs_compact if len(s) >= 3]
    if not segs_compact:
        return q_compact in corpus_compact

    return all(seg in corpus_compact for seg in segs_compact)


def _cn_bigrams_for_grounding(text: str) -> set[str]:
    cleaned = unicodedata.normalize("NFKC", text or "").lower()
    for w in _GENERIC_EXCERPT_WORDS:
        cleaned = cleaned.replace(w, " ")
    out: set[str] = set()
    for asc in re.findall(r"[a-z0-9]{2,}", cleaned):
        out.add(asc)
    cn = re.sub(r"[^\u4e00-\u9fa5]", "", cleaned)
    for i in range(len(cn) - 1):
        out.add(cn[i : i + 2])
    return out


def verify_worker_quotes(
    compliance_status: str,
    verbatim_quotes: list[str],
    evidence_excerpt: str,
    matched_sections: list[MatchedSectionRef],
    candidate_sections: list[SectionNode],
    response_ast: DocumentAST,
    requires_vision: bool = False,
    collected_media_ids: list[str] | None = None,
    vision_verified: bool = False,
    skip_empty_quote_penalty: bool = False,
) -> QuoteVerificationResult:
    """Post-hoc verify that cited quotes / evidence really exist in the response document text.

    Downgrades unverifiable `"passed"` findings so hallucinated quotes or altered numbers cannot pass.
    """
    if compliance_status == "missing":
        return QuoteVerificationResult(verified=None)

    xls_by_id = {x.attachment_id: x for x in response_ast.embedded_spreadsheets}
    sec_by_id = {s.section_id: s for s in response_ast.sections}

    # Build primary corpus from matched sections (and secondary from candidates)
    matched_ids = {m.section_id for m in matched_sections}
    matched_objs = [sec_by_id[sid] for sid in matched_ids if sid in sec_by_id]
    matched_raw_parts: list[str] = []
    matched_body_chars = 0
    for s in matched_objs:
        raw_t, b_chars = _build_section_corpus(s, xls_by_id)
        matched_raw_parts.append(raw_t)
        matched_body_chars += b_chars

    cand_objs = [s for s in candidate_sections if s.section_id not in matched_ids]
    cand_corpora: list[tuple[SectionNode, str, set[str]]] = []
    cand_raw_parts: list[str] = []
    for s in cand_objs:
        raw_t, _ = _build_section_corpus(s, xls_by_id)
        cand_raw_parts.append(raw_t)
        cand_corpora.append((s, _compact_quote_text(raw_t), _extract_significant_numbers(raw_t)))

    primary_raw = "\n".join(matched_raw_parts)
    primary_compact = _compact_quote_text(primary_raw)
    primary_nums = _extract_significant_numbers(primary_raw)

    # Also include cover_lines & headers_footers for global/cover checks
    cover_raw = "\n".join((response_ast.cover_lines or []) + (response_ast.headers_footers or []))
    if cover_raw:
        primary_compact += _compact_quote_text(cover_raw)
        primary_nums |= _extract_significant_numbers(cover_raw)

    # 1. Explicit verbatim_quotes verification (strict)
    clean_quotes = [q.strip() for q in verbatim_quotes if q and len(_compact_quote_text(q)) >= 3]
    if clean_quotes:
        verified_q: list[str] = []
        unverified_q: list[str] = []
        relocated: list[MatchedSectionRef] = []
        relocated_ids: set[str] = set(matched_ids)
        full_ast_corpora: list[tuple[SectionNode, str, set[str]]] | None = None

        for q in clean_quotes:
            if _quote_exists_in_corpus(q, primary_compact, primary_nums):
                verified_q.append(q)
                continue

            # Check candidate sections in case LLM picked a sibling section_id
            found_sec: SectionNode | None = None
            for s_obj, s_comp, s_nums in cand_corpora:
                if _quote_exists_in_corpus(q, s_comp, s_nums):
                    found_sec = s_obj
                    break

            # Last resort: scan remaining sections of response_ast so true quotes aren't falsely rejected
            if found_sec is None:
                if full_ast_corpora is None:
                    seen_set = matched_ids | {s.section_id for s in cand_objs}
                    full_ast_corpora = []
                    for s_obj in response_ast.sections:
                        if s_obj.section_id in seen_set:
                            continue
                        raw_t, _ = _build_section_corpus(s_obj, xls_by_id)
                        full_ast_corpora.append(
                            (s_obj, _compact_quote_text(raw_t), _extract_significant_numbers(raw_t))
                        )
                for s_obj, s_comp, s_nums in full_ast_corpora:
                    if _quote_exists_in_corpus(q, s_comp, s_nums):
                        found_sec = s_obj
                        break

            if found_sec is not None:
                verified_q.append(q)
                if found_sec.section_id not in relocated_ids:
                    relocated_ids.add(found_sec.section_id)
                    relocated.append(
                        MatchedSectionRef(
                            section_id=found_sec.section_id,
                            breadcrumb=found_sec.breadcrumb,
                            page_label=found_sec.page_label,
                        )
                    )
            else:
                unverified_q.append(q)

        if unverified_q:
            sample = unverified_q[0][:42]
            should_down = compliance_status == "passed"
            return QuoteVerificationResult(
                verified=False,
                verified_quotes=verified_q,
                unverified_quotes=unverified_q,
                relocated_sections=relocated,
                should_downgrade=should_down,
                note=f"原文引用未核实（响应文件中未找到「{sample}」）",
            )
        return QuoteVerificationResult(
            verified=True,
            verified_quotes=verified_q,
            unverified_quotes=[],
            relocated_sections=relocated,
            should_downgrade=False,
            note="已定位跨章节原文引用" if relocated else "",
        )

    # 2. No explicit verbatim_quotes provided — check if image-only or fallback-verify evidence_excerpt
    if compliance_status != "passed":
        return QuoteVerificationResult(verified=None)

    if skip_empty_quote_penalty and evidence_excerpt.strip():
        return QuoteVerificationResult(verified=None)

    has_media = bool(collected_media_ids)
    if (requires_vision and has_media) or (matched_body_chars < 30 and has_media):
        return QuoteVerificationResult(
            verified=True if vision_verified else None,
            should_downgrade=False,
        )

    excerpt = (evidence_excerpt or "").strip()
    if not excerpt:
        return QuoteVerificationResult(
            verified=False,
            should_downgrade=True,
            note="未提供可核验的逐字原文引用或证据摘录，已降级待复核",
        )

    # Combined corpus of matched + candidate sections for excerpt grounding
    combined_compact = primary_compact + "".join(c[1] for c in cand_corpora)
    combined_nums = set(primary_nums)
    for _, _, c_nums in cand_corpora:
        combined_nums |= c_nums

    # 2a. Any explicitly quoted substring inside evidence_excerpt must exist verbatim
    explicit_spans = [m.strip() for m in _EXPLICIT_QUOTE_RE.findall(excerpt) if len(_compact_quote_text(m)) >= 4]
    if explicit_spans:
        bad_spans = [sp for sp in explicit_spans if not _quote_exists_in_corpus(sp, combined_compact, combined_nums)]
        if bad_spans:
            return QuoteVerificationResult(
                verified=False,
                unverified_quotes=bad_spans,
                should_downgrade=True,
                note=f"证据摘录中的引文未在原文找到（「{bad_spans[0][:40]}」）",
            )

    # 2b. Any specific numeric metric / standard code cited in evidence_excerpt must exist in source
    # Strip prompt/citation metadata (P12, 第12页, sec_0014, tbl_0001, img_0001) so references don't false-positive.
    excerpt_for_nums = _CITATION_META_RE.sub(" ", excerpt)
    excerpt_nums = _extract_significant_numbers(excerpt_for_nums)
    missing_nums = [n for n in sorted(excerpt_nums) if n not in combined_nums]
    if missing_nums:
        return QuoteVerificationResult(
            verified=False,
            unverified_quotes=[excerpt[:60]],
            should_downgrade=True,
            note=f"证据摘录中的数值/编号未在原文找到（{', '.join(missing_nums[:3])}）",
        )

    # 2c. Lexical grounding check for non-trivial excerpts when matched/candidate sections have text
    excerpt_compact = _compact_quote_text(excerpt)
    if len(excerpt_compact) >= 10 and len(combined_compact) >= 15:
        has_4gram = any(
            excerpt_compact[i : i + 4] in combined_compact
            for i in range(0, len(excerpt_compact) - 3)
        )
        ex_bg = _cn_bigrams_for_grounding(excerpt)
        if ex_bg:
            src_bg = _cn_bigrams_for_grounding(primary_raw + "\n" + "\n".join(cand_raw_parts))
            overlap = len(ex_bg & src_bg) / len(ex_bg)
        else:
            overlap = 1.0 if has_4gram else 0.0
        if not has_4gram and overlap < 0.25:
            return QuoteVerificationResult(
                verified=False,
                unverified_quotes=[excerpt[:60]],
                should_downgrade=True,
                note="证据摘录与响应文件候选章节原文缺乏对应依据，已降级待复核",
            )

    return QuoteVerificationResult(verified=True, should_downgrade=False)


def _format_candidate_sections(
    sections: list[SectionNode],
    det_by_sec: dict[str, list[DeterministicFinding]],
    response_ast: DocumentAST | None = None,
    total_budget: int = 14000,
) -> str:
    if not sections:
        return "（未检索到直接匹配的候选章节）"

    xls_by_id = {x.attachment_id: x for x in (response_ast.embedded_spreadsheets if response_ast else [])}
    n_sec = len(sections)
    # Allocate higher budget to top-ranked candidates while reserving space for every candidate
    per_sec_budgets: list[int] = []
    if n_sec == 1:
        per_sec_budgets = [total_budget]
    else:
        min_share = min(1400, total_budget // n_sec)
        extra = max(0, total_budget - min_share * n_sec)
        weights = [max(1, n_sec - i) for i in range(n_sec)]
        w_sum = sum(weights)
        for w in weights:
            per_sec_budgets.append(min_share + int(extra * (w / w_sum)))

    blocks: list[str] = []
    for idx, sec in enumerate(sections):
        sec_budget = per_sec_budgets[idx]
        tbl_imgs: list[str] = []
        for t in sec.tables:
            tbl_imgs.extend(t.media_ids)
        all_imgs = list(dict.fromkeys(sec.media_ids + tbl_imgs))

        header = (
            f"=== 章节 [{sec.section_id}] | 页码: {sec.page_label} | 路径: {sec.breadcrumb} "
            f"| 正文{len(sec.paragraphs)}段 / 表格{len(sec.tables)}个 / 内嵌图片{len(all_imgs)}张 ==="
        )
        parts = [header]

        sec_dets = det_by_sec.get(sec.section_id, [])
        if sec_dets:
            parts.append("【系统固有规则预警】:")
            for d in sec_dets:
                parts.append(f"  - [{d.severity.upper()}] {d.title}: {d.detail}")

        para_limit = max(800, min(2800, int(sec_budget * 0.55)))
        if sec.paragraphs:
            p_full = "\n".join(sec.paragraphs[:45])
            if len(p_full) > para_limit or len(sec.paragraphs) > 45:
                parts.append(f"【正文内容】:\n{p_full[:para_limit]}\n[...正文后续已截断...]")
            else:
                parts.append(f"【正文内容】:\n{p_full}")

        tbl_limit = max(600, min(2600, int(sec_budget * 0.45)))
        for tbl in sec.tables[:4]:
            md = tbl.markdown
            if len(md) > tbl_limit:
                md = md[:tbl_limit] + "\n[...表格后续行已截断...]"
            parts.append(f"【表格 {tbl.table_id} ({tbl.row_count}行×{tbl.col_count}列)】:\n{md}")

        for xid in sec.embedded_spreadsheets[:3]:
            xobj = xls_by_id.get(xid)
            if xobj:
                for sh in xobj.sheets[:2]:
                    smd = sh.markdown
                    if len(smd) > 2200:
                        smd = smd[:2200] + "\n[...工作表后续行已截断...]"
                    parts.append(
                        f"【内嵌Excel附件 {xobj.filename}/{sh.sheet_name} ({sh.row_count}行×{sh.col_count}列)】:\n{smd}"
                    )

        if all_imgs:
            parts.append(f"【章节内嵌扫描件/图片编号】: {', '.join(all_imgs[:15])} (共 {len(all_imgs)} 张)")

        block_txt = "\n".join(parts)
        if len(block_txt) > sec_budget:
            block_txt = block_txt[: max(200, sec_budget - 18)] + "\n[...章节内容已截断...]"
        blocks.append(block_txt)

    return "\n\n".join(blocks)[: total_budget + 400]


async def _inspect_single_item(
    project_id: str,
    item: ChecklistItem,
    response_ast: DocumentAST,
    retriever: SectionRetriever,
    outline_brief: str,
    det_by_sec: dict[str, list[DeterministicFinding]],
) -> ChecklistItem:
    t_start = time.perf_counter()
    item.run_status = "running"
    upsert_checklist_item(project_id, item)
    await EVENT_BUS.emit(project_id, "item_updated", item.model_dump())

    try:
        # Special handling for global formal redline item & Excel template format comparison item
        is_global_redline = item.category == "format_redline" and any(
            k in item.title
            for k in ("全局形式红线", "封面完整性", "封面与留空", "防串标", "一致性与防串标")
        )
        is_template_format_item = item.category == "format_redline" and any(
            k in item.title.lower() for k in ("excel", "模板格式", "附件模板")
        )

        candidates = _retrieve_checklist_candidates(item, response_ast, retriever, top_k=9)
        if is_global_redline and response_ast.sections:
            if response_ast.sections[0] not in candidates:
                candidates.insert(0, response_ast.sections[0])

        candidates_text = _format_candidate_sections(candidates, det_by_sec, response_ast, total_budget=15000)
        global_det_summary = ""
        if is_global_redline and response_ast.deterministic_findings:
            lines = [
                f"- [{d.severity.upper()}] {d.page_hint} {d.breadcrumb}: {d.title} ({d.detail})"
                for d in response_ast.deterministic_findings[:25]
            ]
            global_det_summary = "\n\n【全篇确定性红线扫描汇总】:\n" + "\n".join(lines)
        if is_template_format_item and response_ast.template_comparisons:
            tpl_lines = []
            for tc in response_ast.template_comparisons:
                diff_txt = "；".join(d.message for d in tc.diffs) if tc.diffs else "无格式差异"
                tpl_lines.append(
                    f"- 招标模板《{tc.tender_filename} / {tc.tender_sheet_name}》"
                    f"(列：{'|'.join(tc.tender_headers[:8])}) => 状态: {tc.status} "
                    f"| 匹配目标: {tc.response_target_label or '未找到'} ({tc.response_page_hint}) "
                    f"| 比对详情: {diff_txt}"
                )
            global_det_summary += "\n\n【系统确定性招标 Excel 模板格式比对明细】:\n" + "\n".join(tpl_lines)

        doc_file_type = (response_ast.file_type or "docx").lower()
        doc_type_desc = (
            "可编辑 Word 草稿（.docx，法定文书通常在导出 PDF 后线下盖章或统一电子签章）"
            if doc_file_type == "docx"
            else f"PDF 文档（.{doc_file_type}）"
        )
        user_prompt = (
            f"【检查项编号】: {item.item_id}\n"
            f"【所属维度】: {CATEGORY_LABELS.get(item.category, item.category)}\n"
            f"【检查项标题】: {item.title}\n"
            f"【响应文件格式】: {doc_type_desc}\n"
            f"【招标要求详情】: {item.requirement_text}\n"
            f"【招标文件出处】: {item.tender_source or '招标文件要求'}\n"
            f"【是否要求图片/扫描件证明】: {'是' if item.requires_vision else '否'}\n\n"
            f"【我方响应文件候选章节内容】:\n{candidates_text}"
            f"{global_det_summary}\n\n"
            f"【响应文件章节目录速览（辅助确认是否存在其他命名章节）】:\n{outline_brief[:8000]}"
        )

        res_json, used_model, _ = await LLM_GATEWAY.chat_json(
            project_id=project_id,
            role="text_worker",
            system_prompt=TEXT_WORKER_SYSTEM_PROMPT,
            user_prompt=user_prompt,
            temperature=0.0,
            max_tokens=4096,
        )

        # Schema validation & single-shot repair retry on malformed/unrecognized worker JSON
        verification_notes: list[str] = []
        payload: TextWorkerResponsePayload | None = None
        try:
            payload = TextWorkerResponsePayload.from_raw(res_json)
        except ValueError:
            payload = None

        if payload is None or not payload.status_recognized:
            repair_prompt = (
                user_prompt
                + "\n\n【格式纠错】：上一次返回的 JSON 缺少合法的 compliance_status（必须为 passed / partial / missing 之一）或结构不完整，请重新输出严格符合格式的 JSON。"
            )
            try:
                retry_json, retry_model, _ = await LLM_GATEWAY.chat_json(
                    project_id=project_id,
                    role="text_worker",
                    system_prompt=TEXT_WORKER_SYSTEM_PROMPT,
                    user_prompt=repair_prompt,
                    temperature=0.0,
                    max_tokens=4096,
                )
                payload = TextWorkerResponsePayload.from_raw(retry_json)
                used_model = retry_model
            except Exception:
                if payload is None:
                    payload = TextWorkerResponsePayload(
                        compliance_status="partial",
                        status_recognized=False,
                        conclusion="模型返回结构异常，已自动降级为待补充。",
                        remediation="请人工复核该条款对应响应章节。",
                    )
                verification_notes.append("模型输出状态未识别，已保守降级为待补充")

        status_raw = payload.compliance_status
        if not payload.status_recognized:
            status_raw = "partial"
            if "模型输出状态未识别" not in " ".join(verification_notes):
                verification_notes.append("模型输出状态未识别，已保守降级为待补充")

        sec_by_id = {s.section_id: s for s in response_ast.sections}
        raw_matched_ids = payload.matched_section_ids
        matched_refs: list[MatchedSectionRef] = []
        matched_secs: list[SectionNode] = []

        for sid in raw_matched_ids:
            if isinstance(sid, str) and sid in sec_by_id and all(m.section_id != sid for m in matched_refs):
                s_obj = sec_by_id[sid]
                matched_secs.append(s_obj)
                matched_refs.append(
                    MatchedSectionRef(
                        section_id=s_obj.section_id,
                        breadcrumb=s_obj.breadcrumb,
                        page_label=s_obj.page_label,
                    )
                )

        # Fallback matched_refs from top candidate if status != missing and LLM forgot section_id
        media_source_secs: list[SectionNode]
        if not matched_refs and status_raw != "missing" and candidates:
            top_c = candidates[0]
            matched_refs.append(
                MatchedSectionRef(
                    section_id=top_c.section_id,
                    breadcrumb=top_c.breadcrumb,
                    page_label=top_c.page_label,
                )
            )
            media_source_secs = candidates[:4]
        else:
            media_source_secs = matched_secs

        vision_sample_ids, collected_media_ids, total_media_cnt = select_vision_media_ids(
            media_source_secs, max_images=5, pool_limit=12
        )

        # Enforce hard deterministic guard: fatal redlines on matched section cannot be marked "passed"
        fatal_guard_reasons: list[str] = []
        for mref in matched_refs:
            for d in det_by_sec.get(mref.section_id, []):
                if d.severity == "fatal" and d.rule_type in _FATAL_DET_RULE_TYPES:
                    if status_raw == "passed":
                        status_raw = "partial"
                        fatal_guard_reasons.append(d.title)
        if is_global_redline and status_raw == "passed":
            global_fatals = [d for d in response_ast.deterministic_findings if d.severity == "fatal"]
            if global_fatals:
                status_raw = "partial"
                fatal_guard_reasons.append(global_fatals[0].title)
        if is_template_format_item and response_ast.template_comparisons:
            if any(tc.status == "missing" for tc in response_ast.template_comparisons) and status_raw in (
                "passed",
                "partial",
            ):
                status_raw = "missing"
                fatal_guard_reasons.append("缺失招标内嵌 Excel 模板对应表格")
            elif any(tc.status == "inconsistent" for tc in response_ast.template_comparisons) and status_raw == "passed":
                status_raw = "partial"
                fatal_guard_reasons.append("招标内嵌 Excel 模板表头或列结构不一致")
        if fatal_guard_reasons:
            verification_notes.append(f"命中确定性红线（{fatal_guard_reasons[0]}），禁止判为已响应")

        vision_verified = False
        vision_note = ""
        models_chain = [used_model]

        # On-demand multimodal verification ONLY for certificate/contract/ID/financial items
        if item.requires_vision and status_raw != "missing":
            if not collected_media_ids:
                # Check if candidates had images even if parent section_id was matched
                vision_sample_ids, collected_media_ids, total_media_cnt = select_vision_media_ids(
                    candidates[:5], max_images=5, pool_limit=12
                )

            if not collected_media_ids:
                if status_raw == "passed":
                    status_raw = "partial"
                    verification_notes.append("条款要求扫描件证明，但对应章节未检测到图片")
                vision_note = "条款要求提供扫描件/图片证明，但对应章节未检测到内嵌图片。"
            elif LLM_GATEWAY.has_configured_key("vision_worker"):
                jpeg_paths: list[Path] = []
                for mid in vision_sample_ids[:5]:
                    jp = await asyncio.to_thread(extract_media_jpeg, response_ast, mid, 1024, 78)
                    if jp and jp.exists():
                        jpeg_paths.append(jp)

                if jpeg_paths:
                    try:
                        sample_desc = (
                            f"相关章节共含 {total_media_cnt} 张图，以下已附上全部 {len(jpeg_paths)} 张扫描图进行核验。"
                            if len(jpeg_paths) >= total_media_cnt
                            else f"相关章节共含 {total_media_cnt} 张图，以下按首/中/尾均匀抽样附 {len(jpeg_paths)} 张代表性扫描图进行核验。"
                        )
                        v_prompt = (
                            f"【核验条款】: {item.title}\n"
                            f"【招标要求】: {item.requirement_text}\n"
                            f"【所在章节】: {' / '.join(m.breadcrumb for m in matched_refs[:2])}\n"
                            f"{sample_desc}"
                        )
                        v_res, v_model, _ = await LLM_GATEWAY.chat_json(
                            project_id=project_id,
                            role="vision_worker",
                            system_prompt=VISION_WORKER_SYSTEM_PROMPT,
                            user_prompt=v_prompt,
                            image_paths=jpeg_paths,
                            temperature=0.0,
                            max_tokens=3072,
                        )
                        v_payload = VisionWorkerResponsePayload.from_raw(v_res)
                        vision_verified = True
                        vision_note = v_payload.vision_note
                        downgrade = v_payload.downgrade_to
                        # Monotonic severity escalation: passed -> partial/missing, partial -> missing
                        if downgrade == "missing" and status_raw in ("passed", "partial"):
                            status_raw = "missing"
                            verification_notes.append("视觉核验判定证明材料缺失/不符")
                        elif downgrade == "partial" and status_raw == "passed":
                            status_raw = "partial"
                            verification_notes.append("视觉核验判定证明材料不完整或存疑")
                        if v_model not in models_chain:
                            models_chain.append(v_model)
                    except Exception as v_exc:
                        vision_note = f"已定位 {len(collected_media_ids)} 张扫描图（视觉模型跳过：{str(v_exc)[:45]}）"
            else:
                vision_note = f"已定位 {len(collected_media_ids)} 张内嵌扫描图（可在证据面板预览原图）"

        # Post-hoc quote verification: confirm cited quotes / numbers actually exist in response_ast
        qv = verify_worker_quotes(
            compliance_status=status_raw,
            verbatim_quotes=payload.verbatim_quotes,
            evidence_excerpt=payload.evidence_excerpt,
            matched_sections=matched_refs,
            candidate_sections=candidates,
            response_ast=response_ast,
            requires_vision=item.requires_vision,
            collected_media_ids=collected_media_ids,
            vision_verified=vision_verified,
            skip_empty_quote_penalty=(is_global_redline or is_template_format_item),
        )
        if qv.relocated_sections:
            existing_sids = {m.section_id for m in matched_refs}
            for rel_ref in qv.relocated_sections:
                if rel_ref.section_id not in existing_sids:
                    matched_refs.append(rel_ref)
                    existing_sids.add(rel_ref.section_id)
                # Also enforce deterministic fatal guard on newly relocated sections
                for d in det_by_sec.get(rel_ref.section_id, []):
                    if d.severity == "fatal" and d.rule_type in _FATAL_DET_RULE_TYPES:
                        if status_raw == "passed":
                            status_raw = "partial"
                            fatal_guard_reasons.append(d.title)
                            verification_notes.append(f"命中确定性红线（{d.title}），禁止判为已响应")
        if qv.note:
            verification_notes.append(qv.note)
        if qv.should_downgrade and status_raw == "passed":
            status_raw = "partial"

        conclusion_txt = payload.conclusion
        remediation_txt = payload.remediation
        if qv.verified is False:
            if "【原文引用未核实】" not in conclusion_txt:
                conclusion_txt = f"【原文引用未核实】{conclusion_txt}".strip()
            if not remediation_txt:
                remediation_txt = "请人工核对响应文件原文，确认该条款的具体指标数值与实质响应内容。"
        elif fatal_guard_reasons and not remediation_txt:
            remediation_txt = f"请优先处理系统检测到的确定性红线：{fatal_guard_reasons[0]}。"

        elapsed_sec = time.perf_counter() - t_start
        item.run_status = "completed"
        item.compliance_status = status_raw  # type: ignore[assignment]
        item.matched_sections = matched_refs
        item.evidence_excerpt = payload.evidence_excerpt
        item.verbatim_quotes = qv.verified_quotes if qv.verified_quotes else payload.verbatim_quotes
        item.quote_verified = qv.verified
        item.verification_note = "；".join(dict.fromkeys(verification_notes))[:220]
        item.media_ids = collected_media_ids
        item.vision_verified = vision_verified
        item.vision_note = vision_note
        item.conclusion = conclusion_txt
        item.remediation = remediation_txt
        item.checked_by_model = " + ".join(models_chain)
        item.duration_ms = int(elapsed_sec * 1000)

        EVENT_BUS.record_item_finished(project_id, elapsed_sec)
        upsert_checklist_item(project_id, item)
        await EVENT_BUS.emit(project_id, "item_updated", item.model_dump())
        return item

    except asyncio.CancelledError:
        item.run_status = "pending"
        upsert_checklist_item(project_id, item)
        await EVENT_BUS.emit(project_id, "item_updated", item.model_dump())
        raise
    except Exception as exc:
        elapsed_sec = time.perf_counter() - t_start
        item.run_status = "failed"
        item.conclusion = f"检查执行异常：{str(exc)[:160]}"
        item.duration_ms = int(elapsed_sec * 1000)
        EVENT_BUS.record_item_finished(project_id, elapsed_sec)
        upsert_checklist_item(project_id, item)
        await EVENT_BUS.emit(project_id, "item_updated", item.model_dump())
        return item


async def execute_inspection_workflow(project_id: str, recheck_only: bool = False) -> None:
    """Run all enabled checklist items concurrently, checkpointing each to SQLite, then assemble final report."""
    from backend.agents.report_agent import assemble_final_report

    proj = get_project(project_id)
    if not proj or not proj.response_doc or not proj.tender_doc:
        return

    tender_ast_path = proj.tender_doc.metadata.get("source_path", "")
    resp_ast_path = proj.response_doc.metadata.get("source_path", "")
    tender_ast = await asyncio.to_thread(
        parse_and_cache_document, tender_ast_path, "tender", proj.tender_doc.doc_id
    )
    response_ast = await asyncio.to_thread(
        parse_and_cache_document,
        resp_ast_path,
        "response",
        proj.response_doc.doc_id,
        tender_ast,
        False,
        proj.target_lot or None,
    )

    enabled_items = [it for it in proj.checklist if it.enabled]
    for it in proj.checklist:
        if not it.enabled and it.run_status != "skipped":
            it.run_status = "skipped"
            upsert_checklist_item(project_id, it)

    if recheck_only:
        target_items = [
            it
            for it in enabled_items
            if it.run_status in ("pending", "failed") or it.compliance_status in ("unchecked", "partial", "missing")
        ]
    else:
        target_items = enabled_items
        for it in target_items:
            it.run_status = "pending"
            it.compliance_status = "unchecked"
            it.matched_sections = []
            it.evidence_excerpt = ""
            it.verbatim_quotes = []
            it.quote_verified = None
            it.verification_note = ""
            it.media_ids = []
            it.vision_verified = False
            it.vision_note = ""
            it.conclusion = ""
            it.remediation = ""
            it.checked_by_model = ""
            it.duration_ms = 0
            upsert_checklist_item(project_id, it)

    scoring_plan = proj.scoring_plan
    enabled_scoring: list[ScoringCriterionItem] = (
        [c for c in scoring_plan.criteria if c.enabled] if scoring_plan else []
    )
    if recheck_only:
        target_scoring = [
            c
            for c in enabled_scoring
            if c.score_status in ("pending", "failed", "running")
            or (
                c.score_status == "scored"
                and (
                    c.awarded_score is None
                    or c.awarded_score <= 0.0
                    or (c.max_score > 0 and c.awarded_score < c.max_score * 0.85)
                )
            )
            or (
                c.score_status == "estimated"
                and (
                    c.awarded_score is None
                    or c.awarded_score <= 0.0
                    or (c.max_score > 0 and c.awarded_score < c.max_score * 0.65)
                )
            )
        ]
    else:
        target_scoring = enabled_scoring
        if scoring_plan and target_scoring:
            for c in target_scoring:
                c.score_status = "pending"
                c.awarded_score = None
            save_scoring_plan(project_id, scoring_plan)
            await EVENT_BUS.emit(project_id, "scoring_plan_updated", scoring_plan.model_dump())

    total_enabled = len(enabled_items) + len(enabled_scoring)
    already_done = (len(enabled_items) - len(target_items)) + (len(enabled_scoring) - len(target_scoring))

    EVENT_BUS.mark_run_started(project_id, base_completed=already_done)
    await EVENT_BUS.sync_and_broadcast_telemetry(
        project_id,
        stage="inspecting",
        stage_label=f"核查评分 {already_done}/{total_enabled}",
        completed_items=already_done,
        total_items=total_enabled,
    )

    tender_retriever = await asyncio.to_thread(SectionRetriever, tender_ast)
    retriever = await asyncio.to_thread(SectionRetriever, response_ast)
    outline_brief = await asyncio.to_thread(build_response_outline_summary, response_ast)
    det_by_sec: dict[str, list[DeterministicFinding]] = {}
    for df in response_ast.deterministic_findings:
        det_by_sec.setdefault(df.section_id, []).append(df)

    done_counter = [already_done]
    counter_lock = asyncio.Lock()

    async def _bump_progress() -> None:
        async with counter_lock:
            done_counter[0] += 1
            await EVENT_BUS.sync_and_broadcast_telemetry(
                project_id,
                stage="inspecting",
                stage_label=f"核查评分 {done_counter[0]}/{total_enabled}",
                completed_items=done_counter[0],
                total_items=total_enabled,
            )

    async def _worker_wrapper(chk_item: ChecklistItem) -> None:
        try:
            await asyncio.wait_for(
                _inspect_single_item(
                    project_id=project_id,
                    item=chk_item,
                    response_ast=response_ast,
                    retriever=retriever,
                    outline_brief=outline_brief,
                    det_by_sec=det_by_sec,
                ),
                timeout=WORKER_ITEM_TIMEOUT_SEC,
            )
        except asyncio.TimeoutError:
            chk_item.run_status = "failed"
            chk_item.conclusion = f"检查执行超时（>{int(WORKER_ITEM_TIMEOUT_SEC)}s），请重试该项。"
            chk_item.verification_note = "单项执行超时"
            EVENT_BUS.record_item_finished(project_id, WORKER_ITEM_TIMEOUT_SEC)
            upsert_checklist_item(project_id, chk_item)
            await EVENT_BUS.emit(project_id, "item_updated", chk_item.model_dump())
        await _bump_progress()

    async def _scoring_wrapper(crit: ScoringCriterionItem) -> None:
        try:
            await asyncio.wait_for(
                score_single_criterion(
                    project_id=project_id,
                    criterion=crit,
                    tender_ast=tender_ast,
                    response_ast=response_ast,
                    tender_retriever=tender_retriever,
                    response_retriever=retriever,
                    response_outline=outline_brief,
                    det_by_sec=det_by_sec,
                    target_lot=proj.target_lot or None,
                ),
                timeout=WORKER_ITEM_TIMEOUT_SEC,
            )
        except asyncio.TimeoutError:
            crit.score_status = "failed"
            crit.awarded_score = None
            crit.rationale = f"评分执行超时（>{int(WORKER_ITEM_TIMEOUT_SEC)}s），请复检该评分项。"
            EVENT_BUS.record_item_finished(project_id, WORKER_ITEM_TIMEOUT_SEC)
            updated_plan = update_scoring_criterion(project_id, crit)
            if updated_plan:
                await EVENT_BUS.emit(project_id, "scoring_plan_updated", updated_plan.model_dump())
        except Exception as sc_exc:
            crit.score_status = "failed"
            crit.awarded_score = None
            crit.rationale = f"评分执行异常：{str(sc_exc)[:160]}"
            EVENT_BUS.record_item_finished(project_id, 0.1)
            updated_plan = update_scoring_criterion(project_id, crit)
            if updated_plan:
                await EVENT_BUS.emit(project_id, "scoring_plan_updated", updated_plan.model_dump())
        await _bump_progress()

    try:
        tasks = [_worker_wrapper(it) for it in target_items] + [
            _scoring_wrapper(sc) for sc in target_scoring
        ]
        if tasks:
            await asyncio.gather(*tasks)

        # Assemble final report via Report Assembler Agent
        await assemble_final_report(project_id, response_ast)
    except asyncio.CancelledError:
        await EVENT_BUS.sync_and_broadcast_telemetry(
            project_id,
            stage="awaiting_confirm",
            stage_label="已停止",
        )
        msg = append_message(project_id, "assistant", "已停止核查任务。", msg_type="text")
        await EVENT_BUS.emit(project_id, "chat_message", msg.model_dump())
        raise
    except Exception as exc:
        await EVENT_BUS.sync_and_broadcast_telemetry(
            project_id,
            stage="error",
            stage_label="异常",
        )
        err_msg = append_message(
            project_id,
            "assistant",
            f"核查执行遇到异常：`{str(exc)[:220]}`",
            msg_type="error",
        )
        await EVENT_BUS.emit(project_id, "chat_message", err_msg.model_dump())
        raise
