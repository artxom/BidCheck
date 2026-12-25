"""PDF (.pdf) parser using PyMuPDF (fitz) producing the unified DocumentAST.

Improvements over naive page-text extraction:
- Uses ``page.get_text("dict")`` with bounding boxes & font metrics to detect repeated headers/footers,
  compute median body font size, and support font-size/bold heading heuristics when PDF outlines are absent.
- Interleaves PDF outline bookmarks (using destination Y coordinates / title match), text lines, tables,
  and images in true top-to-bottom reading order per page so mid-page headings own their exact content.
- Excludes table-interior text spans from duplicating raw cells into ``paragraphs``, pads uneven table rows,
  and runs the same ``EmptyCellAlert`` detection as ``docx_parser`` for deterministic checking parity.
- Records per-paragraph ``paragraph_pages`` and accurate ``page_start`` / ``page_end``.
"""

from __future__ import annotations

import io
import re
from collections import Counter
from pathlib import Path
from typing import Any

import pymupdf as fitz  # PyMuPDF
from PIL import Image

from backend.config import MEDIA_CACHE_DIR, ensure_data_dirs
from backend.parsers.excel_parser import is_likely_spreadsheet_bytes, parse_excel_bytes
from backend.parsers.models import (
    CURRENT_AST_VERSION,
    DocumentAST,
    EmbeddedSpreadsheet,
    EmptyCellAlert,
    MediaRef,
    SectionNode,
    TableBlock,
)

CN_CHAPTER_RE = re.compile(r"^第[一二三四五六七八九十百0-9]+[章节篇部分][\s：:、.]*\S*")
CN_APPENDIX_RE = re.compile(r"^附件\s*[0-9一二三四五六七八九十]+[\s：:、.]+\S*")
CN_HEAD_H2 = re.compile(r"^([一二三四五六七八九十]{1,3}[、.．])\s*\S+")
CN_DECIMAL_HEAD_RE = re.compile(r"^(\d+(?:\.\d+){1,3})[\s、.．]+[\u4e00-\u9fa5A-Za-z]")
CN_LOT_RE = re.compile(r"^([A-Z0-9]+\s*[标分][段包号]|[标分][段包号]\s*[A-Z0-9]+)\s*[：:、—-]?\s*\S*")
MANUAL_TOC_LINE_RE = re.compile(r"^(?P<title>\S.{0,90}?)(?:\s*[.…·．_\-—]{2,}\s*|\t+\s*)(?P<page>\d{1,4})\s*$")
HF_PAGE_ONLY_RE = re.compile(r"^(?:第\s*\d+\s*页(?:\s*共\s*\d+\s*页)?|[-—–\s]*\d+[-—–\s]*|\d+\s*/\s*\d+)$")
_SUMMARY_PREFIXES = ("合计", "总计", "小计", "总报价", "项目报价", "大写", "小写")


def _clean_line(text: str) -> str:
    return re.sub(r"[ \t\u3000\xa0]+", " ", text).strip()


def _norm_title_cmp(text: str) -> str:
    return re.sub(r"[\s\u3000\xa0]+", "", text).lower()


def _hf_template(line: str) -> str:
    return re.sub(r"\d+", "#", _clean_line(line))


def _extract_page_lines(page: Any) -> list[dict[str, Any]]:
    """Extract visual lines with bbox, dominant font size, and bold flag."""
    out: list[dict[str, Any]] = []
    try:
        pdict = page.get_text("dict")
    except Exception:
        raw = page.get_text("text") or ""
        for idx, ln in enumerate(raw.splitlines()):
            c = _clean_line(ln)
            if c:
                out.append({"text": c, "y0": float(idx * 14), "y1": float(idx * 14 + 12), "x0": 0.0, "x1": 100.0, "size": 10.5, "bold": False})
        return out

    for blk in pdict.get("blocks", []):
        if blk.get("type") != 0:
            continue
        for ln in blk.get("lines", []):
            spans = ln.get("spans", [])
            if not spans:
                continue
            pieces: list[str] = []
            max_sz = 0.0
            weighted_sz = 0.0
            char_cnt = 0
            bold_chars = 0
            for sp in spans:
                t = sp.get("text") or ""
                if not t:
                    continue
                pieces.append(t)
                stripped_len = len(t.strip())
                if stripped_len:
                    sz = float(sp.get("size") or 10.5)
                    max_sz = max(max_sz, sz)
                    weighted_sz += sz * stripped_len
                    char_cnt += stripped_len
                    flags = int(sp.get("flags") or 0)
                    font_name = (sp.get("font") or "").lower()
                    if (flags & 16) or "bold" in font_name or "hei" in font_name or "simhei" in font_name:
                        bold_chars += stripped_len
            txt = _clean_line("".join(pieces))
            if not txt:
                continue
            bbox = ln.get("bbox") or (0.0, 0.0, 0.0, 0.0)
            avg_sz = (weighted_sz / char_cnt) if char_cnt else (max_sz or 10.5)
            out.append(
                {
                    "text": txt,
                    "x0": float(bbox[0]),
                    "y0": float(bbox[1]),
                    "x1": float(bbox[2]),
                    "y1": float(bbox[3]),
                    "size": avg_sz,
                    "bold": char_cnt > 0 and (bold_chars / char_cnt) >= 0.6,
                }
            )
    out.sort(key=lambda d: (round(d["y0"], 1), round(d["x0"], 1)))
    return out


def _detect_empty_cells(rows_grid: list[list[str]]) -> list[EmptyCellAlert]:
    if len(rows_grid) < 2:
        return []
    max_cols = max((len(r) for r in rows_grid), default=0)
    if max_cols < 2:
        return []
    headers = rows_grid[0]
    alerts: list[EmptyCellAlert] = []
    for r_idx, r in enumerate(rows_grid[1:], start=1):
        non_empty = [c.strip() for c in r if c.strip()]
        if not non_empty:
            continue
        if any(non_empty[0].startswith(p) for p in _SUMMARY_PREFIXES) and len(non_empty) >= 2:
            continue
        row_ctx = " | ".join(c for c in r[:2] if c)[:60]
        for c_idx, val in enumerate(r):
            hdr = headers[c_idx] if c_idx < len(headers) else f"列{c_idx + 1}"
            if not val.strip() and hdr and not any(skip in hdr for skip in ("备注", "说明")):
                if len(alerts) < 25:
                    alerts.append(
                        EmptyCellAlert(
                            row_idx=r_idx + 1,
                            col_idx=c_idx + 1,
                            col_header=hdr[:30],
                            row_context=row_ctx,
                        )
                    )
    return alerts


def _point_in_any_bbox(cx: float, cy: float, bboxes: list[tuple[float, float, float, float]]) -> bool:
    for x0, y0, x1, y1 in bboxes:
        if (x0 - 2.0) <= cx <= (x1 + 2.0) and (y0 - 2.0) <= cy <= (y1 + 2.0):
            return True
    return False


def parse_pdf(file_path: str | Path, doc_role: str, doc_id: str) -> DocumentAST:
    """Parse a PDF document into hierarchical SectionNodes with exact physical page numbers."""
    path = Path(file_path)
    file_size = path.stat().st_size

    doc = fitz.open(path)
    total_pages = len(doc)

    # Extract outline bookmarks with destination Y-coordinates when available
    try:
        raw_toc = doc.get_toc(simple=False)
    except Exception:
        raw_toc = doc.get_toc()
    toc_entries: list[dict[str, Any]] = []
    toc_by_page: dict[int, list[dict[str, Any]]] = {}
    for item in raw_toc:
        if len(item) < 3:
            continue
        title = _clean_line(str(item[1]))
        try:
            pg = int(item[2])
            lvl = max(1, min(int(item[0]), 6))
        except (TypeError, ValueError):
            continue
        if not title or pg < 1 or (total_pages and pg > total_pages):
            continue
        dest_y: float | None = None
        if len(item) >= 4 and isinstance(item[3], dict):
            to_pt = item[3].get("to")
            if to_pt is not None and hasattr(to_pt, "y"):
                dest_y = float(to_pt.y)
        toc_entries.append({"title": title, "page": pg, "level": lvl})
        toc_by_page.setdefault(pg, []).append({"level": min(lvl, 5), "title": title, "dest_y": dest_y})

    # Pass 1: Extract visual lines per page to compute median body font size & detect repeated headers/footers
    all_page_lines: list[list[dict[str, Any]]] = []
    page_heights: list[float] = []
    size_hist: Counter[float] = Counter()
    hf_counts: Counter[str] = Counter()
    hf_examples: dict[str, str] = {}

    for page_idx in range(total_pages):
        page = doc[page_idx]
        page_h = float(page.rect.height or 842.0)
        page_heights.append(page_h)
        lines = _extract_page_lines(page)
        all_page_lines.append(lines)
        seen_tpl_on_page: set[str] = set()
        for ln in lines:
            sz_key = round(ln["size"], 1)
            size_hist[sz_key] += len(ln["text"])
            if ln["y0"] < page_h * 0.09 or ln["y1"] > page_h * 0.91:
                tpl = _hf_template(ln["text"])
                if tpl and tpl not in seen_tpl_on_page:
                    seen_tpl_on_page.add(tpl)
                    hf_counts[tpl] += 1
                    hf_examples.setdefault(tpl, ln["text"])

    body_font_size = size_hist.most_common(1)[0][0] if size_hist else 10.5
    hf_threshold = max(3, int(total_pages * 0.35)) if total_pages >= 3 else total_pages + 1
    repeated_hf_templates = {tpl for tpl, cnt in hf_counts.items() if cnt >= hf_threshold}
    headers_footers: list[str] = []
    seen_hf: set[str] = set()
    for tpl in sorted(repeated_hf_templates):
        ex = hf_examples.get(tpl, "")
        if ex and ex not in seen_hf and not ex.isdigit() and not HF_PAGE_ONLY_RE.match(ex):
            seen_hf.add(ex)
            headers_footers.append(ex)

    sections: list[SectionNode] = []
    media_index: dict[str, MediaRef] = {}
    cover_lines: list[str] = []
    heading_stack: list[tuple[int, str, str]] = []
    sec_counter = 0
    tbl_counter = 0
    img_counter = 0
    has_seen_chapter = False
    in_toc_zone = False
    toc_zone_hits = 0

    current_section = SectionNode(
        section_id="sec_0000",
        order_index=0,
        level=0,
        title="封面与前导页",
        breadcrumb="封面与前导页",
        page_start=1,
        page_end=1,
    )
    sections.append(current_section)
    sec_last_page: dict[str, int] = {"sec_0000": 1}

    def _open_section(raw_lvl: int, title: str, page_num: int) -> SectionNode:
        nonlocal sec_counter, has_seen_chapter, current_section
        lvl = max(1, min(6, raw_lvl))
        if CN_CHAPTER_RE.match(title) and len(title) <= 72:
            has_seen_chapter = True
            lvl = 1
        elif has_seen_chapter:
            lvl = max(2, lvl)
            if doc_role == "tender":
                if CN_HEAD_H2.match(title):
                    lvl = 2
                elif CN_LOT_RE.match(title):
                    lvl = 3
        while heading_stack and heading_stack[-1][0] >= lvl:
            heading_stack.pop()
        parent_id = heading_stack[-1][1] if heading_stack else None
        sec_counter += 1
        sid = f"sec_{sec_counter:04d}"
        heading_stack.append((lvl, sid, title))
        breadcrumb = " > ".join(x[2] for x in heading_stack)
        current_section = SectionNode(
            section_id=sid,
            order_index=sec_counter,
            level=lvl,
            title=title,
            breadcrumb=breadcrumb,
            parent_id=parent_id,
            page_start=page_num,
            page_end=page_num,
        )
        sections.append(current_section)
        sec_last_page[sid] = page_num
        return current_section

    for page_idx in range(total_pages):
        page_num = page_idx + 1
        page = doc[page_idx]
        page_h = page_heights[page_idx]
        lines = all_page_lines[page_idx]

        # 1. Extract tables on this page first so we know their bounding boxes
        page_tables: list[dict[str, Any]] = []
        table_bboxes: list[tuple[float, float, float, float]] = []
        try:
            tabs = page.find_tables()
            for tab in tabs.tables:
                extracted = tab.extract()
                if not extracted or len(extracted) < 2:
                    continue
                rows_grid: list[list[str]] = []
                for row in extracted:
                    cleaned_row = [re.sub(r"\s+", " ", (cell or "")).strip() for cell in row]
                    rows_grid.append(cleaned_row)
                max_cols = max((len(r) for r in rows_grid), default=0)
                if max_cols < 2:
                    continue
                for r in rows_grid:
                    if len(r) < max_cols:
                        r.extend([""] * (max_cols - len(r)))
                bbox = tuple(float(v) for v in tab.bbox) if getattr(tab, "bbox", None) else (0.0, page_h, 0.0, page_h)
                table_bboxes.append(bbox)  # type: ignore[arg-type]
                page_tables.append({"y0": bbox[1], "rows": rows_grid, "max_cols": max_cols})
        except Exception:
            pass

        # 2. Filter body lines (drop repeated headers/footers, page-only footers, and table interior text)
        body_lines: list[dict[str, Any]] = []
        for ln in lines:
            in_margin = ln["y0"] < page_h * 0.09 or ln["y1"] > page_h * 0.91
            if in_margin:
                tpl = _hf_template(ln["text"])
                if tpl in repeated_hf_templates or HF_PAGE_ONLY_RE.match(ln["text"]):
                    continue
            if table_bboxes:
                cx = (ln["x0"] + ln["x1"]) * 0.5
                cy = (ln["y0"] + ln["y1"]) * 0.5
                if _point_in_any_bbox(cx, cy, table_bboxes):
                    continue
            body_lines.append(ln)

        if page_num <= 2 and len(cover_lines) < 35:
            cover_lines.extend(ln["text"] for ln in body_lines[:20] if len(cover_lines) < 35)

        # 3. Resolve Y-coordinates for outline bookmarks on this page (and avoid duplicating heading line as body)
        page_bookmarks = toc_by_page.get(page_num, [])
        consumed_line_indices: set[int] = set()
        events: list[tuple[float, int, int, str, Any]] = []
        seq = 0

        for bm in page_bookmarks:
            bm_norm = _norm_title_cmp(bm["title"])
            matched_y: float | None = None
            for li, ln in enumerate(body_lines):
                if li in consumed_line_indices:
                    continue
                ln_norm = _norm_title_cmp(ln["text"])
                if ln_norm == bm_norm or (len(bm_norm) >= 4 and bm_norm in ln_norm and len(ln_norm) <= len(bm_norm) + 12):
                    matched_y = ln["y0"] - 0.5
                    consumed_line_indices.add(li)
                    break
            if matched_y is None:
                dest_y = bm.get("dest_y")
                matched_y = float(dest_y) - 0.5 if (dest_y is not None and 0.0 <= dest_y <= page_h) else -1.0
            seq += 1
            events.append((matched_y, 0, seq, "bookmark", bm))

        for li, ln in enumerate(body_lines):
            if li in consumed_line_indices:
                continue
            seq += 1
            events.append((ln["y0"], 1, seq, "line", ln))

        for tbl_info in page_tables:
            seq += 1
            events.append((tbl_info["y0"], 2, seq, "table", tbl_info))

        # 4. Collect embedded images with Y-coordinates
        try:
            seen_xrefs_on_page: set[int] = set()
            for img_info in page.get_images(full=True):
                xref = int(img_info[0])
                if xref in seen_xrefs_on_page:
                    continue
                w_px = int(img_info[2] or 0)
                h_px = int(img_info[3] or 0)
                if w_px < 80 and h_px < 80:
                    continue
                seen_xrefs_on_page.add(xref)
                img_y = page_h
                try:
                    rects = page.get_image_rects(xref)
                    if rects:
                        img_y = float(rects[0].y0)
                except Exception:
                    pass
                seq += 1
                events.append((img_y, 3, seq, "image", (xref, w_px, h_px)))
        except Exception:
            pass

        events.sort(key=lambda ev: (round(ev[0], 1), ev[1], ev[2]))

        # 5. Walk events in reading order
        for _, _, _, kind, payload in events:
            if kind == "bookmark":
                in_toc_zone = False
                _open_section(payload["level"], payload["title"], page_num)

            elif kind == "line":
                txt = payload["text"]
                if not toc_entries:
                    if txt.replace(" ", "") == "目录":
                        in_toc_zone = True
                        toc_zone_hits = 0
                        continue
                    if in_toc_zone:
                        m_toc = MANUAL_TOC_LINE_RE.match(txt)
                        if m_toc:
                            toc_zone_hits += 1
                            continue
                        if toc_zone_hits > 0:
                            in_toc_zone = False

                    inferred_lvl: int | None = None
                    if len(txt) <= 72:
                        if CN_CHAPTER_RE.match(txt) and not txt.endswith(("。", "；", "：", ":")):
                            inferred_lvl = 1
                        elif CN_HEAD_H2.match(txt) and not txt.endswith(("。", "；")):
                            inferred_lvl = 2
                        elif not txt.endswith(("。", "；", "：", ":")):
                            if CN_APPENDIX_RE.match(txt) or CN_LOT_RE.match(txt):
                                inferred_lvl = 2
                            else:
                                m_dec = CN_DECIMAL_HEAD_RE.match(txt)
                                if m_dec and len(txt) <= 55 and not txt.endswith(("。", "；", "，", "！", "？")):
                                    inferred_lvl = min(5, m_dec.group(1).count(".") + 2)
                                elif (
                                    page_num > 1
                                    and len(txt) <= 48
                                    and not txt.endswith(("。", "；", "，", "：", ":", "！", "？"))
                                    and payload["size"] >= body_font_size * 1.18
                                    and (payload["bold"] or payload["size"] >= body_font_size * 1.32)
                                ):
                                    inferred_lvl = 1 if payload["size"] >= body_font_size * 1.45 else 2

                    if inferred_lvl is not None:
                        in_toc_zone = False
                        _open_section(inferred_lvl, txt, page_num)
                        continue

                current_section.paragraphs.append(txt)
                current_section.paragraph_pages.append(page_num)
                current_section.char_count += len(txt)
                sec_last_page[current_section.section_id] = max(sec_last_page.get(current_section.section_id, page_num), page_num)

            elif kind == "table":
                rows_grid = payload["rows"]
                max_cols = payload["max_cols"]
                tbl_counter += 1
                tid = f"tbl_{tbl_counter:04d}"
                md_lines = [
                    "| " + " | ".join(c.replace("|", "｜")[:200] for c in rows_grid[0]) + " |",
                    "| " + " | ".join(["---"] * max_cols) + " |",
                ]
                for r in rows_grid[1:]:
                    md_lines.append("| " + " | ".join(c.replace("|", "｜")[:200] for c in r) + " |")
                tb = TableBlock(
                    table_id=tid,
                    section_id=current_section.section_id,
                    row_count=len(rows_grid),
                    col_count=max_cols,
                    headers=rows_grid[0],
                    rows=rows_grid,
                    markdown="\n".join(md_lines),
                    empty_cells=_detect_empty_cells(rows_grid),
                    page_hint=f"P{page_num}",
                )
                current_section.tables.append(tb)
                current_section.char_count += len(tb.markdown)
                sec_last_page[current_section.section_id] = max(sec_last_page.get(current_section.section_id, page_num), page_num)

            elif kind == "image":
                xref, w_px, h_px = payload
                img_counter += 1
                mid = f"img_{img_counter:04d}"
                media_index[mid] = MediaRef(
                    media_id=mid,
                    rel_id=str(xref),
                    source_key=f"pdf:{page_idx}:{xref}",
                    ext=".jpg",
                    width_px=w_px,
                    height_px=h_px,
                    section_id=current_section.section_id,
                    breadcrumb=current_section.breadcrumb,
                    page_hint=f"P{page_num}",
                    context_text=current_section.title[:100],
                )
                current_section.media_ids.append(mid)
                sec_last_page[current_section.section_id] = max(sec_last_page.get(current_section.section_id, page_num), page_num)

    embedded_spreadsheets: list[EmbeddedSpreadsheet] = []
    try:
        emb_names = doc.embfile_names() if hasattr(doc, "embfile_names") else []
        for idx, ename in enumerate(emb_names, start=1):
            try:
                raw_bytes = doc.embfile_get(ename)
                if raw_bytes and is_likely_spreadsheet_bytes(raw_bytes, ename):
                    att_id = f"xls_{idx:04d}"
                    parsed = parse_excel_bytes(
                        raw_bytes=raw_bytes,
                        filename=ename,
                        attachment_id=att_id,
                        source_key=f"pdf_emb:{ename}",
                        section_id=sections[0].section_id,
                        breadcrumb=sections[0].breadcrumb,
                        page_hint="P1",
                        context_text=f"PDF 内嵌表格附件 ({ename})",
                    )
                    embedded_spreadsheets.append(parsed)
                    sections[0].embedded_spreadsheets.append(att_id)
            except Exception:
                continue
    except Exception:
        pass

    doc.close()

    for sec in sections:
        last_pg = sec_last_page.get(sec.section_id, sec.page_start or 1)
        sec.page_end = max(sec.page_start or 1, last_pg)

    total_chars = sum(s.char_count for s in sections)
    return DocumentAST(
        ast_version=CURRENT_AST_VERSION,
        doc_id=doc_id,
        filename=path.name,
        source_path=str(path.resolve()),
        file_type="pdf",
        doc_role=doc_role,  # type: ignore[arg-type]
        file_size_bytes=file_size,
        total_pages=total_pages,
        total_chars=total_chars,
        total_tables=tbl_counter,
        total_images=len(media_index),
        total_embedded_spreadsheets=len(embedded_spreadsheets),
        cover_lines=cover_lines,
        headers_footers=headers_footers,
        toc_entries=toc_entries,
        sections=sections,
        media_index=media_index,
        embedded_spreadsheets=embedded_spreadsheets,
    )


def extract_pdf_media_jpeg(
    pdf_path: str | Path,
    doc_id: str,
    media_ref: MediaRef,
    max_side: int = 1280,
    quality: int = 80,
) -> Path | None:
    """Lazily extract a PDF image xref or render page snapshot to compressed JPEG."""
    ensure_data_dirs()
    out_dir = MEDIA_CACHE_DIR / doc_id
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{media_ref.media_id}_{max_side}.jpg"
    if out_path.exists() and out_path.stat().st_size > 0:
        return out_path

    try:
        doc = fitz.open(pdf_path)
        parts = media_ref.source_key.split(":")
        xref = int(parts[2]) if len(parts) >= 3 else int(media_ref.rel_id)
        base_img = doc.extract_image(xref)
        raw_bytes = base_img["image"]
        doc.close()

        with Image.open(io.BytesIO(raw_bytes)) as im:
            rgb = im.convert("RGB")
            w, h = rgb.size
            if max(w, h) > max_side:
                scale = max_side / float(max(w, h))
                rgb = rgb.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.Resampling.LANCZOS)
            rgb.save(out_path, format="JPEG", quality=quality, optimize=True)
        return out_path
    except Exception:
        return None
