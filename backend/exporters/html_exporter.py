"""Standalone Single-File Interactive HTML Inspection Report Generator."""

from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import html
import io
import json
import os
from pathlib import Path
import re
from typing import Any
import zipfile

from PIL import Image
import pymupdf as fitz

import backend.config as cfg
from backend.db import now_iso
from backend.exporters._scoring_view import current_scoring_summary, scoring_view_metrics
from backend.parsers.indexer import parse_and_cache_document
from backend.parsers.models import DeterministicFinding, DocumentAST, MediaRef
from backend.schemas import ProjectDetail

_CSS_HREF_RE = re.compile(r'<link[^>]+rel=["\']stylesheet["\'][^>]+href=["\']([^"\']+)["\']', re.I)
_JS_SRC_RE = re.compile(r'<script[^>]+src=["\']([^"\']+)["\'][^>]*></script>', re.I)

# Tiered WebP compression profile: tier -> (max_side, quality, method)
# Tier 1: directly cited in checklist[].media_ids or scoring_plan.criteria[].media_ids
# Tier 2: other scans inside sections referenced by checklist/scoring matched_sections or deterministic findings
# Tier 3: scans inside completely unreferenced sections (capped at MAX_TIER3_BLOBS)
TIER_SPECS: dict[int, tuple[int, int, int]] = {
    1: (920, 62, 4),
    2: (640, 48, 4),
    3: (420, 38, 4),
}
MAX_TIER3_BLOBS = 200


def _read_frontend_bundle(dist_dir: Path) -> tuple[str, str]:
    """Read compiled CSS and JS assets from frontend/dist for inline single-file bundling."""
    index_path = dist_dir / "index.html"
    if not dist_dir.exists() or not index_path.exists():
        raise RuntimeError("前端静态产物尚未编译，无法导出交互式 HTML 报告。")

    root_resolved = dist_dir.resolve()
    index_html = index_path.read_text(encoding="utf-8")

    css_paths: list[Path] = []
    for href in _CSS_HREF_RE.findall(index_html):
        rel = href.lstrip("/")
        cand = (dist_dir / rel).resolve()
        if cand.is_file() and cand.is_relative_to(root_resolved):
            css_paths.append(cand)
    if not css_paths and (dist_dir / "assets").exists():
        css_paths = sorted((dist_dir / "assets").glob("*.css"))

    js_paths: list[Path] = []
    for src in _JS_SRC_RE.findall(index_html):
        rel = src.lstrip("/")
        cand = (dist_dir / rel).resolve()
        if cand.is_file() and cand.is_relative_to(root_resolved):
            js_paths.append(cand)
    if not js_paths and (dist_dir / "assets").exists():
        js_paths = sorted((dist_dir / "assets").glob("*.js"))

    if not css_paths or not js_paths:
        raise RuntimeError("前端编译产物缺失 CSS 或 JS 资源，请先构建前端。")

    css_text = "\n".join(p.read_text(encoding="utf-8") for p in css_paths)
    js_text = "\n".join(p.read_text(encoding="utf-8") for p in js_paths)
    return css_text, js_text


def _sanitize_project_dict(proj: ProjectDetail) -> dict[str, Any]:
    """Serialize ProjectDetail while stripping local filesystem paths.

    The embedded report's scoring summary is recomputed from the live scoring plan so the offline
    snapshot's headline score always matches the criteria table it ships with.
    """
    data = proj.model_dump()
    for doc_key in ("tender_doc", "response_doc", "scoring_doc"):
        doc_obj = data.get(doc_key)
        if isinstance(doc_obj, dict) and isinstance(doc_obj.get("metadata"), dict):
            doc_obj["metadata"].pop("source_path", None)
    if isinstance(data.get("report"), dict):
        live_ss = current_scoring_summary(proj)
        if live_ss is not None:
            ss_dict = live_ss.model_dump()
            metrics = scoring_view_metrics(live_ss, proj.scoring_plan)
            ss_dict["failed_criteria"] = metrics.failed_criteria
            ss_dict["failed_weighted_max"] = metrics.failed_weighted_max
            ss_dict["evaluated_rate_pct"] = metrics.evaluated_rate_pct
            ss_dict["is_complete"] = metrics.is_complete
            ss_dict["grade_label"] = metrics.grade_display
            data["report"]["scoring_summary"] = ss_dict
    return data


def _load_response_ast(proj: ProjectDetail) -> DocumentAST | None:
    if not proj.response_doc:
        return None
    src = str(proj.response_doc.metadata.get("source_path", ""))
    if src and Path(src).exists():
        return parse_and_cache_document(src, "response", proj.response_doc.doc_id)

    cache_file = cfg.AST_CACHE_DIR / f"{proj.response_doc.doc_id}.json"
    if cache_file.exists():
        try:
            return DocumentAST.model_validate_json(cache_file.read_text(encoding="utf-8"))
        except Exception:
            return None
    return None


def _encode_image_bytes_to_webp(
    raw_bytes: bytes,
    max_side: int = 920,
    quality: int = 62,
    method: int = 4,
) -> bytes:
    """Convert raw image bytes to white-backed RGB WebP constrained by max_side."""
    try:
        with Image.open(io.BytesIO(raw_bytes)) as im:
            if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
                bg = Image.new("RGB", im.size, (255, 255, 255))
                alpha = im.convert("RGBA")
                bg.paste(alpha, mask=alpha.split()[3])
                rgb = bg
            else:
                rgb = im.convert("RGB")

            w, h = rgb.size
            if max(w, h) > max_side:
                scale = max_side / float(max(w, h))
                new_w = max_side if w >= h else max(1, int(round(w * scale)))
                new_h = max_side if h > w else max(1, int(round(h * scale)))
                rgb = rgb.resize((new_w, new_h), Image.Resampling.LANCZOS)

            buf = io.BytesIO()
            rgb.save(buf, format="WEBP", quality=quality, method=method)
            return buf.getvalue()
    except Exception:
        return b""


def _webp_cache_path(
    cache_dir: Path,
    dedup_key: str,
    tier: int,
    max_side: int,
    quality: int,
    method: int,
) -> Path:
    """Build a tier/size/quality/method-parameterized cache filename so stale blobs never bypass compression."""
    digest = hashlib.sha1(dedup_key.encode("utf-8")).hexdigest()[:16]
    return cache_dir / f"snap_{digest}_t{tier}_{max_side}_q{quality}_m{method}.webp"


def _classify_media_tiers(
    ast: DocumentAST,
    proj: ProjectDetail,
    source_findings: list[DeterministicFinding] | None = None,
) -> tuple[
    list[str],
    dict[str, str],
    dict[str, MediaRef],
    dict[str, list[str]],
    dict[str, int],
]:
    """Collect ordered media IDs, deduplicate by source_key, and assign highest priority tier per unique blob."""
    ordered_mids: list[str] = []
    seen_mids: set[str] = set()

    for sec in ast.sections:
        for mid in sec.media_ids:
            if mid not in seen_mids and mid in ast.media_index:
                seen_mids.add(mid)
                ordered_mids.append(mid)
        for tbl in sec.tables:
            for mid in tbl.media_ids:
                if mid not in seen_mids and mid in ast.media_index:
                    seen_mids.add(mid)
                    ordered_mids.append(mid)

    tier1_mids: set[str] = set()
    referenced_section_ids: set[str] = set()

    for it in proj.checklist:
        for mid in it.media_ids:
            tier1_mids.add(mid)
            if mid not in seen_mids and mid in ast.media_index:
                seen_mids.add(mid)
                ordered_mids.append(mid)
        for ms in it.matched_sections:
            if ms.section_id:
                referenced_section_ids.add(ms.section_id)

    if proj.scoring_plan:
        for sc in proj.scoring_plan.criteria:
            for mid in sc.media_ids:
                tier1_mids.add(mid)
                if mid not in seen_mids and mid in ast.media_index:
                    seen_mids.add(mid)
                    ordered_mids.append(mid)
            for ms in sc.matched_sections:
                if ms.section_id:
                    referenced_section_ids.add(ms.section_id)

    findings = (
        source_findings
        if source_findings is not None
        else (
            proj.report.deterministic_findings
            if (proj.report and proj.report.deterministic_findings)
            else ast.deterministic_findings
        )
    )
    for df in findings:
        if df.section_id:
            referenced_section_ids.add(df.section_id)

    tier2_mids: set[str] = set()
    for sec in ast.sections:
        if sec.section_id in referenced_section_ids:
            tier2_mids.update(sec.media_ids)
            for tbl in sec.tables:
                tier2_mids.update(tbl.media_ids)
    for mid, mref in ast.media_index.items():
        if mref.section_id and mref.section_id in referenced_section_ids:
            tier2_mids.add(mid)

    source_to_blob: dict[str, str] = {}
    blob_to_ref: dict[str, MediaRef] = {}
    blob_to_mids: dict[str, list[str]] = {}
    blob_tiers: dict[str, int] = {}
    media_map: dict[str, str] = {}

    for mid in ordered_mids:
        mref = ast.media_index[mid]
        mid_tier = 1 if mid in tier1_mids else (2 if mid in tier2_mids else 3)
        dedup_key = mref.source_key or mid
        blob_key = source_to_blob.get(dedup_key)
        if blob_key is None:
            blob_key = f"b_{len(source_to_blob) + 1:04d}"
            source_to_blob[dedup_key] = blob_key
            blob_to_ref[blob_key] = mref
            blob_to_mids[blob_key] = []
            blob_tiers[blob_key] = mid_tier
        else:
            # Shared source_key takes the highest priority (lowest tier number)
            if mid_tier < blob_tiers[blob_key]:
                blob_tiers[blob_key] = mid_tier
        media_map[mid] = blob_key
        blob_to_mids[blob_key].append(mid)

    return ordered_mids, media_map, blob_to_ref, blob_to_mids, blob_tiers


def _extract_all_media_webp(
    ast: DocumentAST,
    proj: ProjectDetail,
    source_findings: list[DeterministicFinding] | None = None,
    max_tier3_blobs: int | None = None,
) -> tuple[dict[str, str], dict[str, str], int]:
    ordered_mids, media_map, blob_to_ref, blob_to_mids, blob_tiers = _classify_media_tiers(
        ast, proj, source_findings=source_findings
    )
    if not ordered_mids:
        return {}, {}, 0

    tier3_limit = MAX_TIER3_BLOBS if max_tier3_blobs is None else max(0, int(max_tier3_blobs))
    active_blobs: dict[str, MediaRef] = {}
    omitted_blob_keys: set[str] = set()
    kept_tier3 = 0

    for blob_key, mref in blob_to_ref.items():
        if blob_tiers[blob_key] == 3:
            if kept_tier3 < tier3_limit:
                kept_tier3 += 1
                active_blobs[blob_key] = mref
            else:
                omitted_blob_keys.add(blob_key)
        else:
            active_blobs[blob_key] = mref

    omitted_media_count = sum(len(blob_to_mids[bk]) for bk in omitted_blob_keys)

    if not active_blobs:
        return {}, {}, omitted_media_count

    cfg.ensure_data_dirs()
    cache_dir = cfg.MEDIA_CACHE_DIR / ast.doc_id
    cache_dir.mkdir(parents=True, exist_ok=True)

    webp_bytes_by_blob: dict[str, bytes] = {}
    pending_refs: dict[str, tuple[MediaRef, Path, int, int, int]] = {}

    for blob_key, mref in active_blobs.items():
        tier = blob_tiers[blob_key]
        max_side, quality, method = TIER_SPECS[tier]
        dedup_key = mref.source_key or mref.media_id
        cache_path = _webp_cache_path(cache_dir, dedup_key, tier, max_side, quality, method)
        if cache_path.exists() and cache_path.stat().st_size > 0:
            webp_bytes_by_blob[blob_key] = cache_path.read_bytes()
        else:
            pending_refs[blob_key] = (mref, cache_path, max_side, quality, method)

    if pending_refs:
        raw_jobs: list[tuple[str, bytes, Path, int, int, int]] = []
        src_path = Path(ast.source_path) if ast.source_path else None

        if ast.file_type == "docx" and src_path and src_path.exists():
            try:
                with zipfile.ZipFile(src_path, "r") as zf:
                    names = set(zf.namelist())
                    for blob_key, (mref, cache_path, max_side, quality, method) in pending_refs.items():
                        if mref.source_key in names:
                            raw_jobs.append(
                                (blob_key, zf.read(mref.source_key), cache_path, max_side, quality, method)
                            )
            except Exception:
                pass
        elif ast.file_type == "pdf" and src_path and src_path.exists():
            try:
                pdf_doc = fitz.open(src_path)
                try:
                    for blob_key, (mref, cache_path, max_side, quality, method) in pending_refs.items():
                        try:
                            parts = mref.source_key.split(":")
                            xref = int(parts[2]) if len(parts) >= 3 else int(mref.rel_id)
                            base_img = pdf_doc.extract_image(xref)
                            raw_bytes = base_img.get("image", b"")
                            if raw_bytes:
                                raw_jobs.append(
                                    (blob_key, raw_bytes, cache_path, max_side, quality, method)
                                )
                        except Exception:
                            continue
                finally:
                    pdf_doc.close()
            except Exception:
                pass

        # Fallback: check previously cached JPEGs if source document is unavailable
        queued_keys = {job[0] for job in raw_jobs}
        for blob_key, (_mref, cache_path, max_side, quality, method) in pending_refs.items():
            if blob_key in queued_keys:
                continue
            for mid in blob_to_mids.get(blob_key, []):
                jpg_matches = sorted(cache_dir.glob(f"{mid}_*.jpg"), reverse=True)
                if jpg_matches and jpg_matches[0].stat().st_size > 0:
                    raw_jobs.append(
                        (blob_key, jpg_matches[0].read_bytes(), cache_path, max_side, quality, method)
                    )
                    break

        if raw_jobs:
            def _convert(job: tuple[str, bytes, Path, int, int, int]) -> tuple[str, bytes]:
                b_key, raw, c_path, m_side, qual, meth = job
                encoded = _encode_image_bytes_to_webp(raw, max_side=m_side, quality=qual, method=meth)
                if encoded:
                    try:
                        c_path.write_bytes(encoded)
                    except OSError:
                        pass
                return b_key, encoded

            workers = min(8, os.cpu_count() or 4, len(raw_jobs))
            with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
                for b_key, encoded in pool.map(_convert, raw_jobs):
                    if encoded:
                        webp_bytes_by_blob[b_key] = encoded

    media_blobs: dict[str, str] = {}
    for blob_key, webp_bytes in webp_bytes_by_blob.items():
        if webp_bytes:
            b64 = base64.b64encode(webp_bytes).decode("ascii")
            media_blobs[blob_key] = f"data:image/webp;base64,{b64}"

    clean_media_map = {mid: b_key for mid, b_key in media_map.items() if b_key in media_blobs}
    return clean_media_map, media_blobs, omitted_media_count


def _escape_json_for_html_script(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return (
        raw.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def build_html_report(
    proj: ProjectDetail,
    frontend_dist_dir: Path | None = None,
) -> Path:
    """Generate a self-contained interactive static HTML inspection report matching the workbench UI."""
    cfg.ensure_data_dirs()
    out_path = cfg.REPORTS_DIR / f"{proj.id}_report.html"

    dist_dir = frontend_dist_dir or cfg.FRONTEND_DIST_DIR
    css_text, js_text = _read_frontend_bundle(dist_dir)

    response_ast = _load_response_ast(proj)
    outline: list[dict[str, Any]] = []
    sections_map: dict[str, dict[str, Any]] = {}
    deterministic_findings: list[dict[str, Any]] = []
    media_map: dict[str, str] = {}
    media_blobs: dict[str, str] = {}
    omitted_media_count = 0

    if response_ast is not None:
        # Prefer report's deterministic_findings when available so template_format_mismatch and
        # lot-filtered findings stay identical across HTML, DOCX and XLSX exports.
        source_findings = (
            proj.report.deterministic_findings
            if (proj.report and proj.report.deterministic_findings)
            else response_ast.deterministic_findings
        )
        deterministic_findings = [d.model_dump() for d in source_findings]
        det_by_sec: dict[str, list[dict[str, Any]]] = {}
        for d in source_findings:
            det_by_sec.setdefault(d.section_id, []).append(d.model_dump())
        xls_by_id = {}
        for x in response_ast.embedded_spreadsheets:
            xd = x.model_dump()
            xd.pop("source_key", None)
            xls_by_id[x.attachment_id] = xd

        for sec in response_ast.sections:
            all_imgs = list(
                dict.fromkeys(sec.media_ids + [mid for t in sec.tables for mid in t.media_ids])
            )
            number_label = str(getattr(sec, "number_label", "") or "")
            page_estimated = bool(getattr(sec, "page_estimated", False))
            paragraph_pages = list(getattr(sec, "paragraph_pages", []) or [])
            outline.append(
                {
                    "section_id": sec.section_id,
                    "level": sec.level,
                    "title": sec.title,
                    "number_label": number_label,
                    "breadcrumb": sec.breadcrumb,
                    "page_label": sec.page_label,
                    "page_estimated": page_estimated,
                    "char_count": sec.char_count,
                    "table_count": len(sec.tables),
                    "image_count": len(all_imgs),
                }
            )
            sections_map[sec.section_id] = {
                "section_id": sec.section_id,
                "level": sec.level,
                "title": sec.title,
                "number_label": number_label,
                "breadcrumb": sec.breadcrumb,
                "page_label": sec.page_label,
                "page_estimated": page_estimated,
                "paragraphs": sec.paragraphs,
                "paragraph_pages": paragraph_pages,
                "tables": [
                    {
                        "table_id": t.table_id,
                        "row_count": t.row_count,
                        "col_count": t.col_count,
                        "headers": t.headers,
                        "rows": t.rows,
                        "media_ids": t.media_ids,
                        "empty_cells": [ec.model_dump() for ec in getattr(t, "empty_cells", [])],
                    }
                    for t in sec.tables
                ],
                "embedded_spreadsheets": [
                    xls_by_id[xid] for xid in sec.embedded_spreadsheets if xid in xls_by_id
                ],
                "media_ids": all_imgs,
                "deterministic_findings": det_by_sec.get(sec.section_id, []),
            }

        media_map, media_blobs, omitted_media_count = _extract_all_media_webp(
            response_ast, proj, source_findings=source_findings
        )
    elif proj.report:
        deterministic_findings = [d.model_dump() for d in proj.report.deterministic_findings]

    snapshot = {
        "format": "bidguard-static-report-v1",
        "exported_at": now_iso()[:16].replace("T", " "),
        "app_version": cfg.APP_VERSION,
        "omitted_media_count": omitted_media_count,
        "project": _sanitize_project_dict(proj),
        "outline": outline,
        "deterministic_findings": deterministic_findings,
        "sections": sections_map,
        "media_map": media_map,
        "media_blobs": media_blobs,
    }

    safe_title = html.escape(f"{proj.name or '标书智检'} - 标书检查报告")
    safe_css = re.sub(r"</style", "<\\/style", css_text, flags=re.IGNORECASE)
    safe_js = re.sub(r"</script", "<\\/script", js_text, flags=re.IGNORECASE)
    safe_json = _escape_json_for_html_script(snapshot)

    html_doc = f"""<!doctype html>
<html lang="zh-CN">
  <head>
    <meta charset="UTF-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1.0" />
    <title>{safe_title}</title>
    <link rel="icon" type="image/svg+xml" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'%3E%3Crect width='64' height='64' rx='15' fill='%230A84FF'/%3E%3Crect x='17' y='13' width='30' height='38' rx='4' fill='%23fff'/%3E%3Crect x='22' y='19' width='15' height='3' rx='1.5' fill='%23C6DBFF'/%3E%3Crect x='22' y='25' width='20' height='3' rx='1.5' fill='%23C6DBFF'/%3E%3Ccircle cx='32' cy='38' r='8' fill='%2316A34A'/%3E%3Cpath d='M28 38l3 3 5-5.5' fill='none' stroke='%23fff' stroke-width='2.4' stroke-linecap='round' stroke-linejoin='round'/%3E%3C/svg%3E" />
    <script>
      (() => {{
        try {{
          const m = localStorage.getItem('bidguard-theme') || 'system';
          const d =
            m === 'dark' ||
            (m !== 'light' && window.matchMedia('(prefers-color-scheme: dark)').matches);
          document.documentElement.classList.toggle('dark', d);
          document.documentElement.style.colorScheme = d ? 'dark' : 'light';
        }} catch {{}}
      }})();
    </script>
    <style>{safe_css}</style>
  </head>
  <body class="bg-[#F4F4F6] text-[#1D1D1F] dark:bg-[#161618] dark:text-[#F5F5F7] antialiased selection:bg-[#007AFF]/20 dark:selection:bg-[#0A84FF]/30">
    <div id="root"></div>
    <script id="bidguard-report-snapshot" type="application/json">{safe_json}</script>
    <script type="module">{safe_js}</script>
  </body>
</html>
"""
    out_path.write_text(html_doc, encoding="utf-8")
    return out_path
