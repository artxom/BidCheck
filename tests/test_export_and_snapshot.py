"""Offline regression tests for v4 AST API serialization, tiered WebP HTML snapshot compression,
and DOCX/XLSX/HTML scoring & accuracy parity (100% synthetic fixtures)."""

from __future__ import annotations

import base64
import io
import json
import os
import random
import re
import tempfile
import zipfile
from pathlib import Path
from unittest.mock import patch

import docx
import pytest
from httpx import ASGITransport, AsyncClient
from openpyxl import load_workbook
from PIL import Image, ImageDraw

_TEST_TMP_DIR = tempfile.mkdtemp(prefix="bidguard_export_snap_")
os.environ.setdefault("BIDGUARD_DATA_DIR", _TEST_TMP_DIR)

from backend.db import create_project, init_db, update_project_fields  # noqa: E402
from backend.exporters import docx_exporter, html_exporter, xlsx_exporter  # noqa: E402
from backend.exporters._scoring_view import (  # noqa: E402
    SCORE_STATUS_LABELS,
    criterion_awarded_display,
    criterion_status_label,
    format_checklist_conclusion,
    format_checklist_title,
    mandatory_badge_label,
    scoring_view_metrics,
)
from backend.main import app  # noqa: E402
from backend.parsers.models import (  # noqa: E402
    CURRENT_AST_VERSION,
    DeterministicFinding,
    DocumentAST,
    EmbeddedSpreadsheet,
    EmbeddedSpreadsheetSheet,
    EmptyCellAlert,
    MediaRef,
    SectionNode,
    TableBlock,
)
from backend.schemas import (  # noqa: E402
    CategoryStat,
    ChecklistItem,
    DocumentSummary,
    InspectionReport,
    MatchedSectionRef,
    OverallScoringDimension,
    ProjectDetail,
    ScoringCriterionItem,
    ScoringPlan,
    ScoringSummary,
    TelemetrySnapshot,
)


def _make_fake_dist(tmp_path: Path) -> Path:
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True, exist_ok=True)
    (dist / "assets" / "app.css").write_text(".macos-toolbar{display:flex}", encoding="utf-8")
    (dist / "assets" / "app.js").write_text("console.log('bidguard');", encoding="utf-8")
    (dist / "index.html").write_text(
        '<link rel="stylesheet" href="/assets/app.css"><script src="/assets/app.js"></script>',
        encoding="utf-8",
    )
    return dist


def _make_textured_png_bytes(width: int, height: int, seed: int) -> bytes:
    """Create a realistic photographic scan-like image (paper grain, text blocks, red stamp)."""
    rng = random.Random(seed)
    im = Image.effect_noise((width, height), 55).convert("RGB")
    draw = ImageDraw.Draw(im)
    if width >= 120 and height >= 120:
        draw.rectangle([24, 24, width - 24, height - 24], outline=(160, 160, 168), width=2)
        for y in range(44, height - 44, 24):
            x = 40
            while x < width - 60:
                seg_w = rng.randint(28, 120)
                shade = rng.randint(15, 75)
                draw.rectangle(
                    [x, y, min(width - 40, x + seg_w), y + rng.randint(6, 10)],
                    fill=(shade, shade, shade + 4),
                )
                x += seg_w + rng.randint(10, 26)
        cx = width // 2 + rng.randint(-60, 60)
        cy = height // 2 + rng.randint(-60, 60)
        r = min(75, width // 6, height // 6)
        draw.ellipse([cx - r, cy - r, cx + r, cy + r], outline=(205, 42, 42), width=5)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def _make_docx_zip_with_images(path: Path, media_files: dict[str, bytes]) -> None:
    """Create a minimal zip archive at `path` containing `word/media/*` image entries for AST extraction."""
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        for zip_name, raw in media_files.items():
            zf.writestr(zip_name, raw)


def _extract_snapshot_json(html_text: str) -> dict:
    m = re.search(
        r'<script id="bidguard-report-snapshot" type="application/json">(.*?)</script>',
        html_text,
        re.DOTALL,
    )
    assert m is not None, "Snapshot JSON tag missing from HTML report"
    raw = m.group(1)
    assert "<" not in raw and ">" not in raw
    return json.loads(raw)


# ---------------------------------------------------------------------------
# 1. API & HTML snapshot v4 AST serialization (number_label, paragraph_pages, page_estimated, empty_cells)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_api_outline_and_section_detail_serialize_v4_ast_fields(tmp_path: Path) -> None:
    init_db()
    dummy_docx = tmp_path / "resp_v4.docx"
    d = docx.Document()
    d.add_paragraph("placeholder")
    d.save(dummy_docx)

    proj = create_project("v4 AST API 序列化测试")
    doc_id = f"{proj.id}_resp_v4"
    resp_summary = DocumentSummary(
        doc_id=doc_id,
        filename="resp_v4.docx",
        file_type="docx",
        doc_role="response",
        file_size_bytes=dummy_docx.stat().st_size,
        total_pages=25,
        total_chars=800,
        total_tables=1,
        total_images=2,
        metadata={"source_path": str(dummy_docx)},
    )
    update_project_fields(proj.id, response_doc_json=resp_summary.model_dump_json())

    ec_alert = EmptyCellAlert(row_idx=1, col_idx=1, col_header="响应情况", row_context="资质证明")
    xls_ec = EmptyCellAlert(row_idx=1, col_idx=2, col_header="单价", row_context="软件费")
    tbl = TableBlock(
        table_id="tbl_0001",
        section_id="sec_0001",
        row_count=3,
        col_count=2,
        headers=["项目", "响应情况"],
        rows=[["项目", "响应情况"], ["资质证明", ""], ["备注行", ""]],
        media_ids=["img_0001", "img_0002"],
        empty_cells=[ec_alert],
        page_hint="P12",
    )
    emb = EmbeddedSpreadsheet(
        attachment_id="xls_0001",
        filename="分项报价.xlsx",
        source_key="word/embeddings/secret_quote.xlsx",
        section_id="sec_0001",
        sheets=[
            EmbeddedSpreadsheetSheet(
                sheet_name="报价表",
                row_count=2,
                col_count=3,
                headers=["序号", "名称", "单价"],
                rows=[["序号", "名称", "单价"], ["1", "软件费", ""]],
                empty_cells=[xls_ec],
            )
        ],
    )
    sec = SectionNode(
        section_id="sec_0001",
        level=2,
        title="企业资质与证明",
        number_label="7.2.1",
        breadcrumb="七、商务响应 > 7.2.1 企业资质与证明",
        page_start=12,
        page_end=13,
        paragraphs=["第一段正文内容。", "第二段跨页正文内容。"],
        paragraph_pages=[12, 13],
        page_estimated=True,
        tables=[tbl],
        embedded_spreadsheets=["xls_0001"],
        media_ids=["img_0001"],  # overlaps with tbl.media_ids to test deduplicated image_count
        char_count=30,
    )
    v4_ast = DocumentAST(
        ast_version=CURRENT_AST_VERSION,
        doc_id=doc_id,
        filename="resp_v4.docx",
        source_path=str(dummy_docx),
        file_type="docx",
        doc_role="response",
        total_pages=25,
        sections=[sec],
        embedded_spreadsheets=[emb],
    )

    transport = ASGITransport(app=app)
    with patch("backend.routers.projects.parse_and_cache_document", return_value=v4_ast):
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            r_out = await client.get(f"/api/projects/{proj.id}/outline")
            assert r_out.status_code == 200
            out_sec = r_out.json()["sections"][0]
            assert out_sec["number_label"] == "7.2.1"
            assert out_sec["page_estimated"] is True
            assert out_sec["image_count"] == 2  # deduplicated across sec.media_ids & tbl.media_ids

            r_sec = await client.get(f"/api/projects/{proj.id}/sections/sec_0001")
            assert r_sec.status_code == 200
            detail = r_sec.json()["section"]
            assert detail["number_label"] == "7.2.1"
            assert detail["page_estimated"] is True
            assert detail["paragraph_pages"] == [12, 13]
            assert detail["tables"][0]["empty_cells"] == [
                {"row_idx": 1, "col_idx": 1, "col_header": "响应情况", "row_context": "资质证明"}
            ]
            assert detail["embedded_spreadsheets"][0]["sheets"][0]["empty_cells"] == [
                {"row_idx": 1, "col_idx": 2, "col_header": "单价", "row_context": "软件费"}
            ]


def test_html_snapshot_serializes_v4_ast_fields_and_sanitizes(tmp_path: Path) -> None:
    fake_dist = _make_fake_dist(tmp_path)
    ec_alert = EmptyCellAlert(row_idx=1, col_idx=1, col_header="金额", row_context="核心模块")
    sec = SectionNode(
        section_id="sec_0001",
        level=2,
        title="报价明细",
        number_label="二、1",
        breadcrumb="二、报价 > 二、1 报价明细",
        page_start=5,
        page_end=6,
        paragraphs=["报价正文 </script><script>alert(9)</script>", "次页说明"],
        paragraph_pages=[5, 6],
        page_estimated=True,
        tables=[
            TableBlock(
                table_id="tbl_1",
                section_id="sec_0001",
                row_count=3,
                col_count=2,
                headers=["模块", "金额"],
                rows=[["模块", "金额"], ["核心模块", ""], ["结构性空白行", ""]],
                empty_cells=[ec_alert],
            )
        ],
        embedded_spreadsheets=["xls_1"],
    )
    emb = EmbeddedSpreadsheet(
        attachment_id="xls_1",
        filename="报价表.xlsx",
        source_key="/private/secret/local/path/报价表.xlsx",
        section_id="sec_0001",
        sheets=[
            EmbeddedSpreadsheetSheet(
                sheet_name="明细",
                row_count=2,
                col_count=2,
                headers=["项", "值"],
                rows=[["项", "值"], ["A", ""]],
                empty_cells=[EmptyCellAlert(row_idx=1, col_idx=1, col_header="值", row_context="A")],
            )
        ],
    )
    ast = DocumentAST(
        ast_version=CURRENT_AST_VERSION,
        doc_id="ut_html_v4",
        filename="resp.docx",
        source_path="/private/secret/local/path/resp.docx",
        file_type="docx",
        doc_role="response",
        sections=[sec],
        embedded_spreadsheets=[emb],
    )
    proj = ProjectDetail(
        id="ut_html_v4_proj",
        name="HTML v4 字段测试",
        created_at="2026-12-25T00:00:00",
        updated_at="2026-12-25T00:00:00",
        stage="completed",
        response_doc=DocumentSummary(
            doc_id="ut_html_v4",
            filename="resp.docx",
            file_type="docx",
            doc_role="response",
            file_size_bytes=100,
            total_pages=6,
            total_chars=50,
            total_tables=1,
            total_images=0,
            metadata={"source_path": "/private/secret/local/path/resp.docx"},
        ),
        telemetry=TelemetrySnapshot(project_id="ut_html_v4_proj", stage="completed"),
    )

    with (
        patch.object(html_exporter, "_load_response_ast", return_value=ast),
        patch.object(html_exporter.cfg, "REPORTS_DIR", tmp_path),
        patch.object(html_exporter.cfg, "MEDIA_CACHE_DIR", tmp_path / "media_cache"),
        patch.object(html_exporter.cfg, "ensure_data_dirs", lambda: None),
    ):
        out_html = html_exporter.build_html_report(proj, frontend_dist_dir=fake_dist)

    html_text = out_html.read_text(encoding="utf-8")
    assert "/private/secret/local/path" not in html_text
    snap = _extract_snapshot_json(html_text)
    assert snap["omitted_media_count"] == 0
    assert snap["outline"][0]["number_label"] == "二、1"
    assert snap["outline"][0]["page_estimated"] is True

    sec_snap = snap["sections"]["sec_0001"]
    assert sec_snap["number_label"] == "二、1"
    assert sec_snap["page_estimated"] is True
    assert sec_snap["paragraph_pages"] == [5, 6]
    assert sec_snap["tables"][0]["empty_cells"] == [
        {"row_idx": 1, "col_idx": 1, "col_header": "金额", "row_context": "核心模块"}
    ]
    assert "source_key" not in sec_snap["embedded_spreadsheets"][0]
    assert sec_snap["embedded_spreadsheets"][0]["sheets"][0]["empty_cells"] == [
        {"row_idx": 1, "col_idx": 1, "col_header": "值", "row_context": "A"}
    ]


# ---------------------------------------------------------------------------
# 2. Tiered WebP compression, shared source_key promotion, cache parameterization, Tier 3 cap & ratio
# ---------------------------------------------------------------------------


def test_tiered_webp_compression_shared_source_key_cache_key_and_tier3_cap(tmp_path: Path) -> None:
    fake_dist = _make_fake_dist(tmp_path)
    cache_root = tmp_path / "media_cache"
    doc_id = "ut_tiered_doc"
    zip_path = tmp_path / "synthetic_scans.docx"

    # High-resolution images (1600x1200) so Tier 1 (920), Tier 2 (640), Tier 3 (420) produce distinct dimensions
    png_t1 = _make_textured_png_bytes(1600, 1200, seed=101)
    png_t1_sc = _make_textured_png_bytes(1500, 1000, seed=102)
    png_t2_chk = _make_textured_png_bytes(1600, 1200, seed=201)
    png_t2_det = _make_textured_png_bytes(1600, 1200, seed=202)
    png_t3 = _make_textured_png_bytes(1600, 1200, seed=301)
    png_shared = _make_textured_png_bytes(1600, 1200, seed=401)
    png_small = _make_textured_png_bytes(48, 36, seed=501)

    media_files: dict[str, bytes] = {
        "word/media/t1_chk.png": png_t1,
        "word/media/t1_sc.png": png_t1_sc,
        "word/media/t2_chk.png": png_t2_chk,
        "word/media/t2_det.png": png_t2_det,
        "word/media/t3_keep.png": png_t3,
        "word/media/shared_stamp.png": png_shared,
    }
    media_index: dict[str, MediaRef] = {
        "m_t1_chk": MediaRef(media_id="m_t1_chk", source_key="word/media/t1_chk.png", section_id="sec_ref_chk"),
        "m_t1_sc": MediaRef(media_id="m_t1_sc", source_key="word/media/t1_sc.png", section_id="sec_ref_sc"),
        "m_t2_chk": MediaRef(media_id="m_t2_chk", source_key="word/media/t2_chk.png", section_id="sec_ref_chk"),
        "m_t2_det": MediaRef(media_id="m_t2_det", source_key="word/media/t2_det.png", section_id="sec_ref_det"),
        "m_t3_keep": MediaRef(media_id="m_t3_keep", source_key="word/media/t3_keep.png", section_id="sec_unref"),
        # Same source_key appears FIRST in unreferenced sec (Tier 3) and ALSO cited in checklist (Tier 1)
        "m_shared_unref": MediaRef(media_id="m_shared_unref", source_key="word/media/shared_stamp.png", section_id="sec_unref"),
        "m_shared_cited": MediaRef(media_id="m_shared_cited", source_key="word/media/shared_stamp.png", section_id="sec_ref_chk"),
    }

    # Add 205 extra unique Tier 3 unreferenced blobs (total Tier 3 unique blobs = 206 -> 6 omitted at default cap 200!)
    extra_t3_mids: list[str] = []
    for i in range(205):
        mid = f"m_t3_extra_{i:03d}"
        skey = f"word/media/t3_extra_{i:03d}.png"
        media_files[skey] = png_small
        media_index[mid] = MediaRef(media_id=mid, source_key=skey, section_id="sec_unref_bulk")
        extra_t3_mids.append(mid)

    _make_docx_zip_with_images(zip_path, media_files)

    # Plant a stale legacy 1000-px cache file for t1_chk.png with 1000x750 dimensions to ensure new cache key ignores it!
    legacy_dir = cache_root / doc_id
    legacy_dir.mkdir(parents=True, exist_ok=True)
    import hashlib
    legacy_digest = hashlib.sha1(b"word/media/t1_chk.png").hexdigest()[:16]
    stale_webp_buf = io.BytesIO()
    Image.new("RGB", (1000, 750), (0, 255, 0)).save(stale_webp_buf, format="WEBP", quality=70)
    (legacy_dir / f"snap_{legacy_digest}_1000.webp").write_bytes(stale_webp_buf.getvalue())

    det_finding = DeterministicFinding(
        finding_id="det_img_sec",
        rule_type="seal_signature_slot",
        severity="info",
        title="盖章位置提醒",
        detail="请确认签章",
        section_id="sec_ref_det",
        breadcrumb="三、承诺函",
        page_hint="P8",
    )

    ast = DocumentAST(
        ast_version=CURRENT_AST_VERSION,
        doc_id=doc_id,
        filename="synthetic_scans.docx",
        source_path=str(zip_path),
        file_type="docx",
        doc_role="response",
        sections=[
            # Put unreferenced section FIRST so shared_stamp.png is seen as Tier 3 before Tier 1!
            SectionNode(section_id="sec_unref", title="未引用章节", breadcrumb="未引用章节", media_ids=["m_shared_unref", "m_t3_keep"]),
            SectionNode(section_id="sec_ref_chk", title="资质证书", breadcrumb="资质证书", media_ids=["m_t1_chk", "m_t2_chk", "m_shared_cited"]),
            SectionNode(section_id="sec_ref_sc", title="案例合同", breadcrumb="案例合同", media_ids=["m_t1_sc"]),
            SectionNode(section_id="sec_ref_det", title="承诺函", breadcrumb="承诺函", media_ids=["m_t2_det"]),
            SectionNode(section_id="sec_unref_bulk", title="大量附件", breadcrumb="大量附件", media_ids=extra_t3_mids),
        ],
        media_index=media_index,
        deterministic_findings=[det_finding],
    )

    proj = ProjectDetail(
        id="ut_tiered_proj",
        name="分层压缩测试",
        created_at="2026-12-25T00:00:00",
        updated_at="2026-12-25T00:00:00",
        stage="completed",
        checklist=[
            ChecklistItem(
                item_id="CHK-01",
                title="营业执照",
                requirement_text="提供执照",
                matched_sections=[MatchedSectionRef(section_id="sec_ref_chk", breadcrumb="资质证书", page_label="P2")],
                media_ids=["m_t1_chk", "m_shared_cited"],
            )
        ],
        scoring_plan=ScoringPlan(
            criteria=[
                ScoringCriterionItem(
                    criterion_id="SC-01",
                    title="同类案例",
                    max_score=10,
                    matched_sections=[MatchedSectionRef(section_id="sec_ref_sc", breadcrumb="案例合同", page_label="P5")],
                    media_ids=["m_t1_sc"],
                )
            ]
        ),
        report=InspectionReport(
            generated_at="2026-12-25T00:00:00",
            deterministic_findings=[det_finding],
        ),
        telemetry=TelemetrySnapshot(project_id="ut_tiered_proj", stage="completed"),
    )

    with (
        patch.object(html_exporter, "_load_response_ast", return_value=ast),
        patch.object(html_exporter.cfg, "REPORTS_DIR", tmp_path),
        patch.object(html_exporter.cfg, "MEDIA_CACHE_DIR", cache_root),
        patch.object(html_exporter.cfg, "ensure_data_dirs", lambda: None),
    ):
        out_html = html_exporter.build_html_report(proj, frontend_dist_dir=fake_dist)

    html_text = out_html.read_text(encoding="utf-8")
    # Zero source_key leakage
    assert "word/media/" not in html_text
    assert str(zip_path) not in html_text

    snap = _extract_snapshot_json(html_text)
    # 1 (m_t3_keep) + 205 (extra_t3) = 206 Tier 3 blobs; MAX_TIER3_BLOBS = 200 -> 6 omitted!
    # Crucially, m_shared_unref was promoted to Tier 1 so it was NOT counted as Tier 3!
    assert html_exporter.MAX_TIER3_BLOBS == 200
    assert snap["omitted_media_count"] == 6

    media_map = snap["media_map"]
    media_blobs = snap["media_blobs"]

    # Shared source_key maps both media_ids to the exact same Tier 1 blob
    assert media_map["m_shared_unref"] == media_map["m_shared_cited"]

    def _blob_size(mid: str) -> tuple[int, int]:
        bkey = media_map[mid]
        raw = base64.b64decode(media_blobs[bkey].split(",", 1)[1])
        with Image.open(io.BytesIO(raw)) as im:
            assert im.format == "WEBP"
            return im.size

    # Verify exact tiered max_side resizing (and stale 1000px cache was bypassed!)
    assert max(_blob_size("m_t1_chk")) == 920
    assert max(_blob_size("m_t1_sc")) == 920
    assert max(_blob_size("m_shared_unref")) == 920  # Promoted from Tier 3 to Tier 1!
    assert max(_blob_size("m_t2_chk")) == 640
    assert max(_blob_size("m_t2_det")) == 640
    assert max(_blob_size("m_t3_keep")) == 420

    # Verify parameterized cache files were written alongside (not overwriting) legacy cache
    t1_cache = legacy_dir / f"snap_{legacy_digest}_t1_920_q62_m4.webp"
    assert t1_cache.exists() and t1_cache.stat().st_size > 0

    # First 199 extra Tier 3 images kept (+ m_t3_keep = 200), last 6 omitted from media_map
    assert "m_t3_extra_198" in media_map
    for idx in range(199, 205):
        assert f"m_t3_extra_{idx:03d}" not in media_map
    # Omitted IDs remain visible in section metadata so UI can render clean placeholder cards
    assert "m_t3_extra_204" in snap["sections"]["sec_unref_bulk"]["media_ids"]


def test_tiered_webp_compression_slashing_snapshot_size_60_to_75_pct(tmp_path: Path) -> None:
    """Measure before (legacy uniform 1000/q70/m2) vs after (tiered 920/62, 640/48, 420/38 m4) on synthetic multi-image bid."""
    # Mirrors real-bid media distribution: 20% Tier 1 (4), 35% Tier 2 (7), 45% Tier 3 (9) -> 20 high-res scan images
    zip_path = tmp_path / "size_bench.docx"
    media_files: dict[str, bytes] = {}
    media_index: dict[str, MediaRef] = {}
    t1_mids: list[str] = []
    t2_mids: list[str] = []
    t3_mids: list[str] = []

    legacy_total_bytes = 0
    for idx in range(20):
        raw_png = _make_textured_png_bytes(1400, 1000, seed=1000 + idx)
        legacy_webp = html_exporter._encode_image_bytes_to_webp(raw_png, max_side=1000, quality=70, method=2)
        legacy_total_bytes += len(base64.b64encode(legacy_webp))

        mid = f"img_{idx:03d}"
        skey = f"word/media/scan_{idx:03d}.png"
        media_files[skey] = raw_png
        if idx < 4:
            sec_id = "sec_cited"
            t1_mids.append(mid)
        elif idx < 11:
            sec_id = "sec_matched"
            t2_mids.append(mid)
        else:
            sec_id = "sec_unref"
            t3_mids.append(mid)
        media_index[mid] = MediaRef(media_id=mid, source_key=skey, section_id=sec_id)

    _make_docx_zip_with_images(zip_path, media_files)

    ast = DocumentAST(
        ast_version=CURRENT_AST_VERSION,
        doc_id="ut_bench_doc",
        filename="size_bench.docx",
        source_path=str(zip_path),
        file_type="docx",
        doc_role="response",
        sections=[
            SectionNode(section_id="sec_cited", title="核心证照", breadcrumb="核心证照", media_ids=t1_mids),
            SectionNode(section_id="sec_matched", title="匹配章节", breadcrumb="匹配章节", media_ids=t2_mids),
            SectionNode(section_id="sec_unref", title="未引用附录", breadcrumb="未引用附录", media_ids=t3_mids),
        ],
        media_index=media_index,
    )
    proj = ProjectDetail(
        id="ut_bench_proj",
        name="压缩比基准",
        created_at="2026-12-25T00:00:00",
        updated_at="2026-12-25T00:00:00",
        stage="completed",
        checklist=[
            ChecklistItem(
                item_id="CHK-01",
                title="核心证照",
                requirement_text="提供证照",
                matched_sections=[
                    MatchedSectionRef(section_id="sec_cited", breadcrumb="核心证照", page_label="P1"),
                    MatchedSectionRef(section_id="sec_matched", breadcrumb="匹配章节", page_label="P2"),
                ],
                media_ids=t1_mids,
            )
        ],
        telemetry=TelemetrySnapshot(project_id="ut_bench_proj", stage="completed"),
    )

    with (
        patch.object(html_exporter.cfg, "MEDIA_CACHE_DIR", tmp_path / "bench_cache"),
        patch.object(html_exporter.cfg, "ensure_data_dirs", lambda: None),
    ):
        media_map, media_blobs, omitted = html_exporter._extract_all_media_webp(ast, proj)

    assert omitted == 0
    assert len(media_map) == 20
    tiered_total_bytes = sum(len(uri.split(",", 1)[1]) for uri in media_blobs.values())
    reduction_pct = (1.0 - tiered_total_bytes / legacy_total_bytes) * 100.0
    assert reduction_pct >= 60.0, (
        f"Expected >=60% WebP payload reduction, got {reduction_pct:.1f}% "
        f"(legacy={legacy_total_bytes}, tiered={tiered_total_bytes})"
    )


# ---------------------------------------------------------------------------
# 3. Exporter scoring & accuracy parity (incomplete scoring warnings, ★强制, 引用未核实)
# ---------------------------------------------------------------------------


def test_exporter_scoring_and_accuracy_parity_across_docx_xlsx_html(tmp_path: Path) -> None:
    fake_dist = _make_fake_dist(tmp_path)

    assert SCORE_STATUS_LABELS["failed"] == "评分异常"

    plan = ScoringPlan(
        source="industry_convention",
        source_label="行业惯例构建",
        source_note="招标文件未提供明确评分表，按行业惯例构建参考权重。",
        scoring_mode="weighted",
        total_max_score=100.0,
        technical_max_score=100.0,
        overall_dimensions=[
            OverallScoringDimension(
                dim_id="DIM-TECH",
                name="技术评分",
                dim_type="technical",
                raw_max_score=100,
                weight=0.5,
                weighted_max_score=50.0,
                linked_table="technical",
            ),
            OverallScoringDimension(
                dim_id="DIM-COMM",
                name="商务资信",
                dim_type="commercial",
                raw_max_score=100,
                weight=0.2,
                weighted_max_score=20.0,
            ),
            OverallScoringDimension(
                dim_id="DIM-PRICE",
                name="报价评分",
                dim_type="price",
                raw_max_score=100,
                weight=0.3,
                weighted_max_score=30.0,
                evaluable_from_bid=False,
            ),
        ],
        criteria=[
            ScoringCriterionItem(
                criterion_id="SC-T01",
                table_type="technical",
                dimension_id="DIM-TECH",
                dim_type="technical",
                category="技术方案",
                title="系统架构设计",
                max_score=50,
                score_status="scored",
                awarded_score=44.5,
                score_tier="优秀",
                rationale="架构清晰完整。",
            ),
            ScoringCriterionItem(
                criterion_id="SC-T02",
                table_type="technical",
                dimension_id="DIM-TECH",
                dim_type="technical",
                category="技术方案",
                title="安全合规方案",
                max_score=50,
                score_status="failed",
                awarded_score=None,
                score_tier="良好",  # Stale tier must NEVER mask failed status!
                rationale="评分执行异常：输出截断",
            ),
            ScoringCriterionItem(
                criterion_id="SC-O01",
                table_type="overall",
                dimension_id="DIM-COMM",
                dim_type="commercial",
                category="商务资信",
                title="企业资质",
                max_score=80,
                score_status="scored",
                awarded_score=64.0,
                score_tier="良好",
                rationale="具备主要认证。",
            ),
            ScoringCriterionItem(
                criterion_id="SC-O02",
                table_type="overall",
                dimension_id="DIM-COMM",
                dim_type="commercial",
                category="商务资信",
                title="同业案例",
                max_score=20,
                score_status="failed",
                awarded_score=None,
                rationale="评分执行异常：API 超时",
            ),
            ScoringCriterionItem(
                criterion_id="SC-O03",
                table_type="overall",
                dimension_id="DIM-PRICE",
                dim_type="price",
                category="报价评分",
                title="项目报价",
                max_score=100,
                score_status="estimated",
                awarded_score=82.0,
                score_tier="基准预估",
                rationale="按基准价估算。",
            ),
        ],
    )

    # Verify failed criteria display never returns '待评' or stale '良好'
    failed_sc = plan.criteria[1]
    assert criterion_status_label(failed_sc) == "评分异常"
    assert criterion_awarded_display(failed_sc) == "评分异常"

    # Simulate legacy summary (without new failed_* fields populated) -> metrics still detects 2 failed items (29.0 pts)!
    legacy_summary = ScoringSummary(
        source="industry_convention",
        source_label="行业惯例构建",
        scoring_mode="weighted",
        final_score=59.7,
        final_max_score=100.0,
        final_rate_pct=59.7,
        grade_label="良好",  # Misleading legacy unqualified grade!
        technical_score=44.5,
        technical_max_score=100.0,
        technical_weighted_score=22.3,
        technical_weighted_max=50.0,
        evaluated_score=35.1,
        evaluated_max_score=41.0,
        total_criteria=5,
        scored_criteria=3,
    )
    m_legacy = scoring_view_metrics(legacy_summary, plan)
    assert m_legacy.failed_criteria == 2
    assert m_legacy.failed_weighted_max == 29.0  # 50*0.5 + 20*0.2 = 25 + 4 = 29.0
    assert m_legacy.evaluated_rate_pct == 85.6
    assert m_legacy.is_complete is False
    assert "评分不完整" in m_legacy.grade_display
    assert "2 项评分异常" in m_legacy.incomplete_warning
    assert "29 分" in m_legacy.incomplete_warning

    # Checklist items with ★强制 and 引用未核实
    chk_mandatory = ChecklistItem(
        item_id="CHK-01",
        order_index=0,
        category="qualification",
        title="核心性能并发门槛",
        requirement_text="★须支持 1000 TPS 并发处理。",
        risk_level="fatal",
        is_mandatory=True,
        run_status="completed",
        compliance_status="missing",
        conclusion="未见 1000 TPS 并发承诺。",
        remediation="补充并发性能承诺函。",
    )
    chk_fatal_partial = ChecklistItem(
        item_id="CHK-01B",
        order_index=1,
        category="qualification",
        title="法人授权委托书签章",
        requirement_text="提供法人授权委托书。",
        risk_level="fatal",
        is_mandatory=False,
        run_status="completed",
        compliance_status="partial",
        conclusion="缺少被授权人身份证复印件。",
        remediation="补充身份证扫描件。",
    )
    chk_triangle = ChecklistItem(
        item_id="CHK-01C",
        order_index=2,
        category="procurement_req",
        title="▲ 双活故障切换时延",
        requirement_text="▲系统双活切换时延不超过 30 秒。",
        risk_level="score_loss",
        is_mandatory=True,
        run_status="completed",
        compliance_status="partial",
        conclusion="已提及双活但未量化切换时间。",
        remediation="补充 30 秒内切换承诺。",
    )
    chk_minor_missing = ChecklistItem(
        item_id="CHK-01D",
        order_index=0,
        category="format_redline",
        title="页眉项目编号核对",
        requirement_text="页眉标注项目编号。",
        risk_level="minor",
        is_mandatory=False,
        run_status="completed",
        compliance_status="missing",
        conclusion="页眉未标注项目编号。",
        remediation="补充页眉编号。",
    )
    chk_unverified = ChecklistItem(
        item_id="CHK-02",
        order_index=3,
        category="technical_scoring",
        title="等保三级证书核验",
        requirement_text="提供等保三级备案证明。",
        risk_level="score_loss",
        is_mandatory=False,
        run_status="completed",
        compliance_status="partial",
        quote_verified=False,
        verification_note="原文未检索到声称的备案编号",
        conclusion="【原文引用未核实】声称已取得等保三级备案。",
        remediation="核实并补附备案证明扫描件。",
    )
    chk_ok = ChecklistItem(
        item_id="CHK-03",
        order_index=4,
        category="format_redline",
        title="响应有效期",
        requirement_text="有效期不少于 90 天。",
        risk_level="minor",
        is_mandatory=False,
        run_status="completed",
        compliance_status="passed",
        quote_verified=True,
        conclusion="响应有效期为 120 天，满足要求。",
    )

    assert format_checklist_title(chk_mandatory) == "★ 核心性能并发门槛"
    assert mandatory_badge_label(chk_mandatory) == "★强制"
    # Non-fatal ▲ mandatory item must NOT be promoted to ★ or double-prefixed
    assert format_checklist_title(chk_triangle) == "▲ 双活故障切换时延"
    assert mandatory_badge_label(chk_triangle) == "▲关键"
    chk_tri_plain = ChecklistItem(
        item_id="CHK-TRI-PLAIN",
        title="数据加密标准",
        requirement_text="注：标注“★”为实质性要求；▲须支持国密 SM4 加密。",
        risk_level="score_loss",
        is_mandatory=True,
    )
    assert format_checklist_title(chk_tri_plain) == "▲ 数据加密标准"
    assert mandatory_badge_label(chk_tri_plain) == "▲关键"
    conc_unv = format_checklist_conclusion(chk_unverified)
    assert conc_unv.startswith("[引用未核实] 原文未检索到声称的备案编号")
    assert "【原文引用未核实】" not in conc_unv  # No duplicate raw prefix!

    report = InspectionReport(
        generated_at="2026-12-25T12:00:00",
        project_name="三端导出一致性测试",
        overall_verdict="high_risk",
        verdict_label="存在废标红线缺项，暂不可封标",
        readiness_score=45,
        executive_summary="存在 1 项强制缺项及 2 项评分异常。",
        priority_actions=["补齐核心性能承诺", "复检失败评分项"],
        total_items=6,
        passed_count=1,
        partial_count=3,
        missing_count=2,
        fatal_issue_count=2,
        category_stats=[CategoryStat(category="qualification", label="资格审查", total=2, missing=1, partial=1)],
        scoring_summary=legacy_summary,
    )
    proj = ProjectDetail(
        id="ut_parity_v9",
        name="三端导出一致性测试",
        created_at="2026-12-25T12:00:00",
        updated_at="2026-12-25T12:00:00",
        stage="completed",
        scoring_plan=plan,
        checklist=[chk_ok, chk_minor_missing, chk_unverified, chk_triangle, chk_fatal_partial, chk_mandatory],
        report=report,
        telemetry=TelemetrySnapshot(project_id="ut_parity_v9", stage="completed"),
    )

    # 1. DOCX verification
    with patch.object(docx_exporter, "REPORTS_DIR", tmp_path), patch.object(docx_exporter, "ensure_data_dirs", lambda: None):
        docx_path = docx_exporter.build_docx_report(proj)
    with zipfile.ZipFile(docx_path) as zf:
        doc_xml = zf.read("word/document.xml").decode("utf-8")
    assert "评分不完整" in doc_xml
    assert "2 项评分异常" in doc_xml
    assert "涉及 29 分" in doc_xml
    assert "评分异常" in doc_xml
    assert "★强制" in doc_xml
    assert "★ 核心性能并发门槛" in doc_xml
    assert "▲关键" in doc_xml
    assert "▲ 双活故障切换时延" in doc_xml
    assert "★ ▲" not in doc_xml
    assert "[引用未核实]" in doc_xml
    assert "原文未检索到声称的备案编号" in doc_xml
    assert "【原文引用未核实】" not in doc_xml

    # 2. XLSX verification
    with patch.object(xlsx_exporter, "REPORTS_DIR", tmp_path), patch.object(xlsx_exporter, "ensure_data_dirs", lambda: None):
        xlsx_path = xlsx_exporter.build_xlsx_checklist(proj)
    wb = load_workbook(xlsx_path)

    ws1 = wb["条款整改销项表"]
    s1_rows = [[c for c in r] for r in ws1.iter_rows(values_only=True)]
    ordered_ids = [r[0] for r in s1_rows[1:]]
    # Risk-first hierarchy for unresolved items: fatal+mandatory -> fatal+partial -> score_loss+▲ -> score_loss -> minor+missing -> passed!
    assert ordered_ids == ["CHK-01", "CHK-01B", "CHK-01C", "CHK-02", "CHK-01D", "CHK-03"]
    assert "★强制" in str(s1_rows[1][2])
    assert str(s1_rows[1][3]).startswith("★ ")
    tri_row = next(r for r in s1_rows[1:] if r[0] == "CHK-01C")
    assert "▲关键" in str(tri_row[2]) and "★强制" not in str(tri_row[2])
    assert str(tri_row[3]) == "▲ 双活故障切换时延"
    # Unverified quote item shows indicator in status & conclusion without duplicate raw prefix
    unv_row = next(r for r in s1_rows[1:] if r[0] == "CHK-02")
    assert "[引用未核实]" in str(unv_row[4])
    assert "[引用未核实]" in str(unv_row[6])
    assert "【原文引用未核实】" not in str(unv_row[6])

    ws3 = wb["模拟评分表"]
    s3_rows = [[c for c in r] for r in ws3.iter_rows(values_only=True)]
    assert "评分不完整" in str(s3_rows[0][1])
    assert "2 项评分异常" in str(s3_rows[0][1])
    assert s3_rows[1][0] == "完整性警告"
    assert "2 项评分异常" in str(s3_rows[1][1])
    assert "29 分" in str(s3_rows[1][7])
    s3_flat = [str(v) for r in s3_rows for v in r if v is not None]
    assert "评分异常" in s3_flat
    assert "failed" not in s3_flat
    # Failed criteria row must show '评分异常' in both score & status columns, never '待评' or stale '良好'
    sc_t02_row = next(r for r in s3_rows if r and r[0] == "SC-T02")
    assert sc_t02_row[4] == "评分异常"
    assert sc_t02_row[6] == "评分异常"
    wb.close()

    # 3. HTML snapshot verification
    with (
        patch.object(html_exporter, "_load_response_ast", return_value=None),
        patch.object(html_exporter.cfg, "REPORTS_DIR", tmp_path),
        patch.object(html_exporter.cfg, "ensure_data_dirs", lambda: None),
    ):
        html_path = html_exporter.build_html_report(proj, frontend_dist_dir=fake_dist)
    snap = _extract_snapshot_json(html_path.read_text(encoding="utf-8"))
    snap_ss = snap["project"]["report"]["scoring_summary"]
    assert snap_ss["failed_criteria"] == 2
    assert snap_ss["failed_weighted_max"] == 29.0
    assert snap_ss["evaluated_rate_pct"] > 0
    assert snap_ss["is_complete"] is False
    assert "评分不完整" in snap_ss["grade_label"]


def test_scoring_view_handles_pre_and_post_schema_fields_safely() -> None:
    """Verify scoring_view_metrics works identically whether ScoringSummary carries new fields or not."""
    import types

    # Simulated post-update ScoringSummary object (without plan) carrying all new fields
    modern_ss = types.SimpleNamespace(
        grade_label="评分不完整（已评良好）",
        evaluated_score=34.2,
        evaluated_max_score=41.0,
        failed_criteria=4,
        failed_weighted_max=29.0,
        evaluated_rate_pct=83.4,
        is_complete=False,
    )
    m_mod = scoring_view_metrics(modern_ss)  # type: ignore[arg-type]
    assert m_mod.failed_criteria == 4
    assert m_mod.failed_weighted_max == 29.0
    assert m_mod.evaluated_rate_pct == 83.4
    assert m_mod.is_complete is False
    assert m_mod.grade_display == "评分不完整（已评良好）"
    assert "4 项评分异常" in m_mod.incomplete_warning
    assert "29 分" in m_mod.incomplete_warning

    # Simulated complete ScoringSummary
    ok_ss = types.SimpleNamespace(
        grade_label="优秀",
        evaluated_score=90.0,
        evaluated_max_score=100.0,
        failed_criteria=0,
        failed_weighted_max=0.0,
        evaluated_rate_pct=90.0,
        is_complete=True,
    )
    m_ok = scoring_view_metrics(ok_ss)  # type: ignore[arg-type]
    assert m_ok.is_complete is True
    assert m_ok.grade_display == "优秀"
    assert m_ok.incomplete_warning == ""
