"""Comprehensive tests for embedded Excel extraction (OOXML/OLE2/BIFF8/CSV), template format comparison,
3-tier scoring table acquisition, divided multi-agent scoring math, exports, and SQLite migration."""

from __future__ import annotations

import io
import json
import os
import re
import sqlite3
import struct
import tempfile
import zipfile
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import docx
import pytest
from httpx import ASGITransport, AsyncClient
from openpyxl import Workbook, load_workbook

_TEST_TMP_DIR = tempfile.mkdtemp(prefix="bidguard_v8_test_")
os.environ.setdefault("BIDGUARD_DATA_DIR", _TEST_TMP_DIR)

from backend.agents.scoring_engine import (  # noqa: E402
    aggregate_scoring_summary,
    build_scoring_plan,
    extract_tender_scoring_candidates,
)
from backend.config import FRONTEND_DIST_DIR  # noqa: E402
from backend.db import get_conn, init_db  # noqa: E402
from backend.main import app  # noqa: E402
from backend.parsers.excel_parser import (  # noqa: E402
    is_likely_spreadsheet_bytes,
    parse_excel_bytes,
)
from backend.parsers.indexer import (  # noqa: E402
    SectionRetriever,
    build_tender_digest,
    parse_and_cache_document,
)
from backend.parsers.models import (  # noqa: E402
    DocumentAST,
    EmbeddedSpreadsheet,
    SectionNode,
    TableBlock,
)
from backend.parsers.template_comparator import compare_embedded_excel_formats  # noqa: E402
from backend.schemas import (  # noqa: E402
    OverallScoringDimension,
    ScoringCriterionItem,
    ScoringPlan,
)


def _make_xlsx_bytes(sheets_spec: dict[str, list[list[Any]]], pct_cells: dict[tuple[str, int, int], bool] | None = None, merged: dict[str, list[str]] | None = None) -> bytes:
    wb = Workbook()
    first = True
    for sname, rows in sheets_spec.items():
        ws = wb.active if first else wb.create_sheet(title=sname)
        assert ws is not None
        ws.title = sname
        first = False
        for r_idx, r in enumerate(rows, start=1):
            for c_idx, val in enumerate(r, start=1):
                cell = ws.cell(row=r_idx, column=c_idx, value=val)
                if pct_cells and pct_cells.get((sname, r_idx, c_idx)):
                    cell.number_format = "0%"
        for mref in (merged or {}).get(sname, []):
            ws.merge_cells(mref)
    buf = io.BytesIO()
    wb.save(buf)
    wb.close()
    return buf.getvalue()


def _build_minimal_ole2_cfb(streams: dict[str, bytes]) -> bytes:
    """Build a valid spec-compliant 512-byte-sector OLE2 Compound File containing the given streams."""
    sec_size = 512
    ENDOFCHAIN = 0xFFFFFFFE
    FREESECT = 0xFFFFFFFF
    FATSECT = 0xFFFFFFFD

    # Pad each stream to a multiple of 512 bytes (all stored in regular FAT sectors via mini_cutoff=0)
    stream_entries: list[tuple[str, bytes, int, list[int]]] = []
    # Sector 0 = FAT, Sector 1 = Directory, Sector 2+ = stream data
    next_sec = 2
    data_sectors: list[bytes] = []

    for name, payload in streams.items():
        if not payload:
            stream_entries.append((name, b"", 0, []))
            continue
        chunks = [payload[i : i + sec_size] for i in range(0, len(payload), sec_size)]
        sids: list[int] = []
        for ch in chunks:
            sids.append(next_sec)
            data_sectors.append(ch.ljust(sec_size, b"\x00"))
            next_sec += 1
        stream_entries.append((name, payload, len(payload), sids))

    # Build FAT (128 entries in sector 0)
    assert next_sec <= 128, "Test helper supports up to 128 sectors"
    fat = [FREESECT] * 128
    fat[0] = FATSECT
    fat[1] = ENDOFCHAIN  # Directory sector
    for _name, _payload, _sz, sids in stream_entries:
        for i, sid in enumerate(sids):
            fat[sid] = sids[i + 1] if i + 1 < len(sids) else ENDOFCHAIN
    fat_sec = struct.pack("<128I", *fat)

    # Build Directory sector (4 x 128-byte entries: Root + up to 3 streams)
    def _dir_entry(name: str, obj_type: int, start_sec: int, size: int, child: int = 0xFFFFFFFF, left: int = 0xFFFFFFFF, right: int = 0xFFFFFFFF) -> bytes:
        enc = (name + "\x00").encode("utf-16le")
        buf = bytearray(128)
        buf[: len(enc)] = enc[:64]
        struct.pack_into("<H", buf, 64, min(64, len(enc)))
        buf[66] = obj_type
        buf[67] = 1  # black node
        struct.pack_into("<III", buf, 68, left, right, child)
        struct.pack_into("<I", buf, 116, start_sec)
        struct.pack_into("<Q", buf, 120, size)
        return bytes(buf)

    dir_entries = [
        _dir_entry("Root Entry", 5, ENDOFCHAIN, 0, child=1 if stream_entries else 0xFFFFFFFF)
    ]
    for idx, (name, _payload, sz, sids) in enumerate(stream_entries, start=1):
        right_sib = idx + 1 if idx < len(stream_entries) else 0xFFFFFFFF
        dir_entries.append(_dir_entry(name, 2, sids[0] if sids else ENDOFCHAIN, sz, right=right_sib))
    dir_sec = b"".join(dir_entries).ljust(sec_size, b"\x00")

    # Build 512-byte Header
    hdr = bytearray(sec_size)
    hdr[:8] = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
    struct.pack_into("<H", hdr, 24, 0x003E)  # minor version
    struct.pack_into("<H", hdr, 26, 0x0003)  # major version v3
    struct.pack_into("<H", hdr, 28, 0xFFFE)  # little endian
    struct.pack_into("<H", hdr, 30, 9)       # sector shift = 512
    struct.pack_into("<H", hdr, 32, 6)       # mini sector shift = 64
    struct.pack_into("<I", hdr, 44, 1)       # 1 FAT sector
    struct.pack_into("<I", hdr, 48, 1)       # first dir sector = 1
    struct.pack_into("<I", hdr, 56, 0)       # mini cutoff = 0 (all regular FAT)
    struct.pack_into("<I", hdr, 60, ENDOFCHAIN)  # no MiniFAT
    struct.pack_into("<I", hdr, 68, ENDOFCHAIN)  # no DIFAT chain
    difat = [0] + [FREESECT] * 108
    struct.pack_into("<109I", hdr, 76, *difat)

    return bytes(hdr) + fat_sec + dir_sec + b"".join(data_sectors)


def _build_ole10_native_stream(filename: str, payload: bytes) -> bytes:
    label = filename.encode("utf-8") + b"\x00"
    orig_path = (f"C:\\temp\\{filename}").encode("utf-8") + b"\x00"
    temp_path = b"C:\\temp\\tmp.xlsx\x00"
    body = (
        struct.pack("<H", 2)
        + label
        + orig_path
        + struct.pack("<I", 0)
        + struct.pack("<I", len(temp_path))
        + temp_path
        + struct.pack("<I", len(payload))
        + payload
    )
    return struct.pack("<I", len(body)) + body


def _build_minimal_biff8_xls() -> bytes:
    """Build a valid minimal Excel 97-2003 BIFF8 .xls OLE2 file with Chinese text & numbers."""
    def _rec(rec_id: int, payload: bytes) -> bytes:
        return struct.pack("<HH", rec_id, len(payload)) + payload

    def _u16_str(s: str, count_bytes: int = 2) -> bytes:
        raw = s.encode("utf-16le")
        prefix = struct.pack("<B", len(s)) if count_bytes == 1 else struct.pack("<H", len(s))
        return prefix + b"\x01" + raw

    strings = ["序号", "分项名称", "单价", "核心软件", "合计"]
    sst_body = struct.pack("<II", len(strings), len(strings)) + b"".join(_u16_str(s, 2) for s in strings)

    bof_globals = _rec(0x0809, struct.pack("<HHHH", 0x0600, 0x0005, 0, 0) + b"\x00" * 8)
    sst_rec = _rec(0x00FC, sst_body)
    eof_rec = _rec(0x000A, b"")

    sheet_name_enc = _u16_str("报价明细", 1)
    # Placeholder BOUNDSHEET to compute exact offset of worksheet BOF
    bs_len = 4 + 6 + len(sheet_name_enc)
    ws_offset = len(bof_globals) + bs_len + len(sst_rec) + len(eof_rec)
    bs_rec = _rec(0x0085, struct.pack("<IBB", ws_offset, 0, 0) + sheet_name_enc)

    ws_records = b"".join(
        [
            _rec(0x0809, struct.pack("<HHHH", 0x0600, 0x0010, 0, 0) + b"\x00" * 8),
            # Row 0 headers: 序号, 分项名称, 单价
            _rec(0x00FD, struct.pack("<HHHI", 0, 0, 0, 0)),
            _rec(0x00FD, struct.pack("<HHHI", 0, 1, 0, 1)),
            _rec(0x00FD, struct.pack("<HHHI", 0, 2, 0, 2)),
            # Row 1: 1, 核心软件, 128000.5
            _rec(0x027E, struct.pack("<HHHI", 1, 0, 0, (1 << 2) | 0x02)),
            _rec(0x00FD, struct.pack("<HHHI", 1, 1, 0, 3)),
            _rec(0x0203, struct.pack("<HHHd", 1, 2, 0, 128000.5)),
            # Row 2: 合计, "", 128000.5
            _rec(0x00FD, struct.pack("<HHHI", 2, 0, 0, 4)),
            _rec(0x0203, struct.pack("<HHHd", 2, 2, 0, 128000.5)),
            eof_rec,
        ]
    )
    wb_stream = bof_globals + bs_rec + sst_rec + eof_rec + ws_records
    return _build_minimal_ole2_cfb({"Workbook": wb_stream})


def _inject_embedded_file_into_docx(
    docx_path: Path,
    embed_zip_path: str,
    embed_bytes: bytes,
    anchor_paragraph_substring: str,
    rel_type: str = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/package",
) -> None:
    """Inject an embedded Excel file & <w:object><o:OLEObject r:id='...'/></w:object> into an existing .docx."""
    rid = "rIdEmb99"
    with zipfile.ZipFile(docx_path, "r") as zin:
        entries = {name: zin.read(name) for name in zin.namelist()}

    # Add relationship in word/_rels/document.xml.rels
    rels_xml = entries["word/_rels/document.xml.rels"].decode("utf-8")
    rel_target = embed_zip_path.removeprefix("word/")
    rel_tag = f'<Relationship Id="{rid}" Type="{rel_type}" Target="{rel_target}"/>'
    rels_xml = rels_xml.replace("</Relationships>", f"{rel_tag}</Relationships>")
    entries["word/_rels/document.xml.rels"] = rels_xml.encode("utf-8")

    # Insert <w:object><o:OLEObject r:id="rIdEmb99" ProgID="Excel.Sheet.12"/></w:object> inside anchored paragraph
    doc_xml = entries["word/document.xml"].decode("utf-8")
    ole_run = (
        '<w:r><w:object>'
        f'<o:OLEObject xmlns:o="urn:schemas-microsoft-com:office:office" '
        f'Type="Embed" ProgID="Excel.Sheet.12" r:id="{rid}"/>'
        '</w:object></w:r>'
    )
    idx = doc_xml.find(anchor_paragraph_substring)
    assert idx != -1, f"Anchor substring not found: {anchor_paragraph_substring}"
    p_end = doc_xml.find("</w:p>", idx)
    assert p_end != -1
    doc_xml = doc_xml[:p_end] + ole_run + doc_xml[p_end:]
    entries["word/document.xml"] = doc_xml.encode("utf-8")
    entries[embed_zip_path] = embed_bytes

    with zipfile.ZipFile(docx_path, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        for name, content in entries.items():
            zout.writestr(name, content)


def test_embedded_excel_extraction_xlsx_ole2_package_ole10native_and_biff8(tmp_path: Path) -> None:
    # 1. Standard .xlsx with merged title banner and percentage formatting
    xlsx_bytes = _make_xlsx_bytes(
        {
            "分项报价表": [
                ["附件1：XX项目分项报价表模板", "", "", "", ""],
                ["序号", "分项名称", "数量", "单价(元)", "合价(元)"],
                [1, "平台建设费", 1, "", ""],
                [2, "维保服务费", 1, "", ""],
                ["合计", "", "", "", ""],
            ],
            "权重说明": [
                ["维度", "权重"],
                ["技术评分", 0.5],
                ["报价评分", 0.3],
            ],
        },
        pct_cells={("权重说明", 2, 2): True, ("权重说明", 3, 2): True},
        merged={"分项报价表": ["A1:E1"]},
    )

    parsed_xlsx = parse_excel_bytes(xlsx_bytes, "报价表模板.xlsx", "xls_1")
    assert not parsed_xlsx.parse_error
    assert len(parsed_xlsx.sheets) == 2
    sh0 = parsed_xlsx.sheets[0]
    assert sh0.sheet_name == "分项报价表"
    assert sh0.header_row_idx == 1  # Skipped merged title row!
    assert sh0.headers == ["序号", "分项名称", "数量", "单价(元)", "合价(元)"]
    sh1 = parsed_xlsx.sheets[1]
    assert sh1.rows[1][1] == "50%"
    assert sh1.rows[2][1] == "30%"

    # 2. OLE2 CFB wrapping `Package` stream (.bin containing .xlsx)
    ole_pkg = _build_minimal_ole2_cfb({"Package": xlsx_bytes})
    assert is_likely_spreadsheet_bytes(ole_pkg, "oleObject1.bin")
    parsed_pkg = parse_excel_bytes(ole_pkg, "oleObject1.bin", "xls_2")
    assert not parsed_pkg.parse_error
    assert parsed_pkg.file_ext == ".xlsx"
    assert parsed_pkg.sheets[0].headers == ["序号", "分项名称", "数量", "单价(元)", "合价(元)"]

    # 3. OLE2 CFB wrapping `\x01Ole10Native` stream (Word "Insert Object -> From File")
    ole_native = _build_minimal_ole2_cfb(
        {"\x01Ole10Native": _build_ole10_native_stream("分项报价模板.xlsx", xlsx_bytes)}
    )
    assert is_likely_spreadsheet_bytes(ole_native, "oleObject2.bin")
    parsed_nat = parse_excel_bytes(ole_native, "oleObject2.bin", "xls_3")
    assert not parsed_nat.parse_error
    assert parsed_nat.filename == "分项报价模板.xlsx"
    assert len(parsed_nat.sheets) == 2

    # 4. Legacy Excel 97-2003 BIFF8 .xls
    biff8_bytes = _build_minimal_biff8_xls()
    assert is_likely_spreadsheet_bytes(biff8_bytes, "legacy_quote.xls")
    parsed_xls = parse_excel_bytes(biff8_bytes, "legacy_quote.xls", "xls_4")
    assert not parsed_xls.parse_error
    assert parsed_xls.file_ext == ".xls"
    assert len(parsed_xls.sheets) == 1
    assert parsed_xls.sheets[0].sheet_name == "报价明细"
    assert parsed_xls.sheets[0].headers == ["序号", "分项名称", "单价"]
    assert parsed_xls.sheets[0].rows[1] == ["1", "核心软件", "128000.5"]

    # 5. GB18030 CSV & graceful corrupt bytes handling
    csv_bytes = "序号,指标名称,分值\n1,系统架构,20\n".encode("gb18030")
    parsed_csv = parse_excel_bytes(csv_bytes, "scores.csv", "xls_5")
    assert not parsed_csv.parse_error
    assert parsed_csv.sheets[0].rows[1] == ["1", "系统架构", "20"]

    parsed_bad = parse_excel_bytes(b"not an excel file at all", "broken.xlsx", "xls_6")
    assert parsed_bad.parse_error and not parsed_bad.sheets

    # 6. End-to-end extraction from a .docx with embedded Excel anchored inside Section 2
    tender_docx = tmp_path / "tender_with_excel.docx"
    d = docx.Document()
    d.add_heading("第一章 项目概述", level=1)
    d.add_paragraph("采购项目名称：智慧风控平台升级项目")
    d.add_heading("第二章 投标报价格式要求", level=1)
    d.add_paragraph("请严格按照下方内嵌报价表模板填写报价明细：")
    d.save(tender_docx)
    _inject_embedded_file_into_docx(
        tender_docx,
        "word/embeddings/oleObject1.bin",
        ole_native,
        "请严格按照下方内嵌报价表模板填写报价明细",
        rel_type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/oleObject",
    )

    ast = parse_and_cache_document(tender_docx, "tender", "ut_v8_emb_tender", force_reparse=True)
    assert ast.total_embedded_spreadsheets == 1
    assert ast.embedded_spreadsheets[0].filename == "分项报价模板.xlsx"
    assert "第二章" in ast.embedded_spreadsheets[0].breadcrumb
    sec2 = next(s for s in ast.sections if "第二章" in s.title)
    assert ast.embedded_spreadsheets[0].attachment_id in sec2.embedded_spreadsheets

    # Verify retriever & tender digest include embedded Excel content
    retriever = SectionRetriever(ast)
    hits = retriever.search("平台建设费 分项报价模板", ["报价表", "平台建设费"], top_k=3)
    assert any(h.section_id == sec2.section_id for h in hits)
    digest = build_tender_digest(ast)
    assert "内嵌Excel附件 分项报价模板.xlsx" in digest
    assert "平台建设费" in digest


def test_template_format_consistency_comparison_edge_cases(tmp_path: Path) -> None:
    # Tender with embedded Excel containing 1 quote template sheet + 1 scoring rubric sheet (should NOT trigger missing template!)
    tpl_xlsx = _make_xlsx_bytes(
        {
            "分项报价表": [
                ["序号", "分项名称", "数量", "单价(元)", "合价(元)"],
                [1, "平台建设费", "", "", ""],
                [2, "维保服务费", "", "", ""],
                ["合计", "", "", "", ""],
            ],
            "评分标准表": [
                ["一级指标", "二级指标", "分值", "评分标准"],
                ["技术", "架构设计", 20, "完整合理得20分"],
            ],
        }
    )
    tender_path = tmp_path / "tpl_tender.docx"
    td = docx.Document()
    td.add_heading("第四章 报价格式", level=1)
    td.add_paragraph("请按附件报价表模板填写。")
    td.save(tender_path)
    _inject_embedded_file_into_docx(tender_path, "word/embeddings/报价表模板.xlsx", tpl_xlsx, "请按附件报价表模板填写")
    tender_ast = parse_and_cache_document(tender_path, "tender", "ut_cmp_tender", force_reparse=True)

    # Case A: Fully consistent Word table (fullwidth parens + summary row blanks allowed!)
    resp_ok_path = tmp_path / "resp_ok.docx"
    rd = docx.Document()
    rd.add_heading("一、分项报价表", level=1)
    t = rd.add_table(rows=4, cols=5)
    for ci, h in enumerate(["序号", "分项名称", "数量", "单价（元）", "合价（元）"]):
        t.cell(0, ci).text = h
    for ri, row_vals in enumerate(
        [
            ["1", "平台建设费", "1", "500000", "500000"],
            ["2", "维保服务费", "1", "100000", "100000"],
            ["合计", "", "", "", "600000"],
        ],
        start=1,
    ):
        for ci, v in enumerate(row_vals):
            t.cell(ri, ci).text = v
    rd.save(resp_ok_path)
    resp_ok_ast = parse_and_cache_document(resp_ok_path, "response", "ut_cmp_resp_ok", tender_ast, force_reparse=True)
    comps_ok, findings_ok = compare_embedded_excel_formats(tender_ast, resp_ok_ast)
    assert len(comps_ok) == 1  # Scoring rubric sheet properly ignored!
    assert comps_ok[0].status == "consistent"
    assert comps_ok[0].diffs == []
    assert findings_ok == []

    # Case B: Inconsistent Word table (missing "数量", extra "折扣", reordered columns, placeholder "待补充")
    resp_bad_path = tmp_path / "resp_bad.docx"
    rb = docx.Document()
    rb.add_heading("一、分项报价表", level=1)
    tb = rb.add_table(rows=3, cols=5)
    for ci, h in enumerate(["序号", "分项名称", "合价(元)", "单价(元)", "折扣"]):
        tb.cell(0, ci).text = h
    for ri, row_vals in enumerate(
        [
            ["1", "平台建设费", "待补充", "500000", "无"],
            ["合计", "", "500000", "", ""],
        ],
        start=1,
    ):
        for ci, v in enumerate(row_vals):
            tb.cell(ri, ci).text = v
    rb.save(resp_bad_path)
    resp_bad_ast = parse_and_cache_document(resp_bad_path, "response", "ut_cmp_resp_bad", tender_ast, force_reparse=True)
    assert len(resp_bad_ast.template_comparisons) == 1
    bad_comp = resp_bad_ast.template_comparisons[0]
    assert bad_comp.status == "inconsistent"
    diff_types = {df.diff_type for df in bad_comp.diffs}
    assert "missing_columns" in diff_types
    assert "extra_columns" in diff_types
    assert "column_order_mismatch" in diff_types
    assert "missing_template_rows" in diff_types  # Missing "维保服务费"
    assert "placeholder_detected" in diff_types
    assert any(f.rule_type == "template_format_mismatch" and f.severity == "fatal" for f in resp_bad_ast.deterministic_findings)

    # Case C: Consistent via embedded Excel inside Response .docx
    resp_xls_bytes = _make_xlsx_bytes(
        {
            "分项报价表": [
                ["序号", "分项名称", "数量", "单价(元)", "合价(元)"],
                [1, "平台建设费", 1, 500000, 500000],
                [2, "维保服务费", 1, 100000, 100000],
                ["合计", "", "", "", 600000],
            ]
        }
    )
    resp_emb_path = tmp_path / "resp_emb.docx"
    re_doc = docx.Document()
    re_doc.add_heading("一、分项报价表", level=1)
    re_doc.add_paragraph("详见内嵌报价文件：")
    re_doc.save(resp_emb_path)
    _inject_embedded_file_into_docx(resp_emb_path, "word/embeddings/我方报价表.xlsx", resp_xls_bytes, "详见内嵌报价文件")
    resp_emb_ast = parse_and_cache_document(resp_emb_path, "response", "ut_cmp_resp_emb", tender_ast, force_reparse=True)
    assert len(resp_emb_ast.template_comparisons) == 1
    assert resp_emb_ast.template_comparisons[0].match_source == "embedded_excel"
    assert resp_emb_ast.template_comparisons[0].status == "consistent"

    # Case D: Missing template — generic-header table ["序号", "公司名称", "备注"] must NOT false-match!
    resp_miss_path = tmp_path / "resp_miss.docx"
    rm = docx.Document()
    rm.add_heading("一、企业基本信息", level=1)
    tm = rm.add_table(rows=2, cols=3)
    for ci, h in enumerate(["序号", "公司名称", "备注"]):
        tm.cell(0, ci).text = h
    tm.cell(1, 0).text = "1"
    tm.cell(1, 1).text = "测试科技公司"
    tm.cell(1, 2).text = "无"
    rm.save(resp_miss_path)
    resp_miss_ast = parse_and_cache_document(resp_miss_path, "response", "ut_cmp_resp_miss", tender_ast, force_reparse=True)
    assert len(resp_miss_ast.template_comparisons) == 1
    assert resp_miss_ast.template_comparisons[0].matched is False
    assert resp_miss_ast.template_comparisons[0].status == "missing"


@pytest.mark.asyncio
async def test_three_tier_scoring_acquisition_and_upload_api(tmp_path: Path) -> None:
    init_db()

    # Build a 2-sheet weighted independent scoring Excel (总评分表 + 技术评分表)
    scoring_xlsx_bytes = _make_xlsx_bytes(
        {
            "总评分表": [
                ["评审维度", "原始满分", "权重", "说明"],
                ["技术评分", 100, 0.50, "详见技术评分表"],
                ["报价评分", 100, 0.25, "低价基准法"],
                ["商务资信", 100, 0.15, "企业资质与同业案例"],
                ["POC演示", 100, 0.10, "现场原型演示验证"],
            ],
            "技术评分表": [
                ["一级指标", "二级指标", "分值", "评分标准"],
                ["需求响应", "核心功能满足度", 40, "全满足得35-40分"],
                ["架构设计", "高可用与安全架构", 35, "架构清晰得30-35分"],
                ["实施运维", "实施计划与售后服务", 25, "方案详实得20-25分"],
            ],
        },
        pct_cells={
            ("总评分表", 2, 3): True,
            ("总评分表", 3, 3): True,
            ("总评分表", 4, 3): True,
            ("总评分表", 5, 3): True,
        },
    )
    scoring_file = tmp_path / "独立评分表.xlsx"
    scoring_file.write_bytes(scoring_xlsx_bytes)

    # Synthetic multi-lot tender (A标段 vs B标段) with explicit scoring tables
    tender_with_scoring = tmp_path / "tender_lots.docx"
    td = docx.Document()
    td.add_heading("第二章 评标方法", level=1)
    td.add_heading("A标段：客服机器人", level=2)
    ta = td.add_table(rows=3, cols=4)
    for ci, h in enumerate(["一级指标", "二级指标", "分值", "评分标准"]):
        ta.cell(0, ci).text = h
    ta.cell(1, 0).text = "技术"
    ta.cell(1, 1).text = "A标段专属对话引擎"
    ta.cell(1, 2).text = "60"
    ta.cell(1, 3).text = "A标段对话能力"
    ta.cell(2, 0).text = "商务"
    ta.cell(2, 1).text = "项目报价"
    ta.cell(2, 2).text = "40"
    ta.cell(2, 3).text = "低价优先"

    td.add_heading("B标段：智能风控平台", level=2)
    tb = td.add_table(rows=4, cols=4)
    for ci, h in enumerate(["一级指标", "二级指标", "分值", "评分标准"]):
        tb.cell(0, ci).text = h
    tb.cell(1, 0).text = "技术方案"
    tb.cell(1, 1).text = "B标段风控规则引擎"
    tb.cell(1, 2).text = "55"
    tb.cell(1, 3).text = "风控规则响应"
    tb.cell(2, 0).text = "商务评价"
    tb.cell(2, 1).text = "企业资质"
    tb.cell(2, 2).text = "15"
    tb.cell(2, 3).text = "ISO/CMMI证书"
    tb.cell(3, 0).text = "商务评价"
    tb.cell(3, 1).text = "项目报价"
    tb.cell(3, 2).text = "30"
    tb.cell(3, 3).text = "基准价法"
    td.save(tender_with_scoring)
    tender_lots_ast = parse_and_cache_document(tender_with_scoring, "tender", "ut_lots_t", force_reparse=True)

    # Synthetic tender WITHOUT any scoring table (for Tier 3 industry convention)
    tender_no_scoring = tmp_path / "tender_no_scoring.docx"
    tn = docx.Document()
    tn.add_heading("第一章 采购需求书", level=1)
    tn.add_paragraph("本项目采购智能文档审核系统，需支持并发解析与权限隔离，提供三年维保。")
    tn.save(tender_no_scoring)
    tender_no_sc_ast = parse_and_cache_document(tender_no_scoring, "tender", "ut_nosc_t", force_reparse=True)

    # 1. Test Scoring Upload API + Validation + Deletion
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        r_proj = await client.post("/api/projects", json={"name": "评分表API测试"})
        pid = r_proj.json()["project"]["id"]

        # Reject invalid extension
        r_bad_ext = await client.post(
            f"/api/projects/{pid}/scoring-table/upload",
            files={"file": ("notes.txt", b"hello", "text/plain")},
        )
        assert r_bad_ext.status_code == 400

        # Reject corrupt empty Excel
        r_corrupt = await client.post(
            f"/api/projects/{pid}/scoring-table/upload",
            files={"file": ("corrupt.xlsx", b"bad bytes", "application/octet-stream")},
        )
        assert r_corrupt.status_code == 400

        # Upload valid 2-sheet weighted Excel
        r_ok = await client.post(
            f"/api/projects/{pid}/scoring-table/upload",
            files={
                "file": (
                    "独立评分表.xlsx",
                    scoring_xlsx_bytes,
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            },
        )
        assert r_ok.status_code == 200
        sdoc = r_ok.json()["project"]["scoring_doc"]
        assert sdoc["filename"] == "独立评分表.xlsx"
        assert sdoc["total_sheets"] == 2
        assert sdoc["sheet_names"] == ["总评分表", "技术评分表"]

        # Delete scoring doc cleanly
        r_del = await client.delete(f"/api/projects/{pid}/scoring-table")
        assert r_del.status_code == 200
        assert r_del.json()["project"]["scoring_doc"] is None

    # 2. Tier 1 fallback (Uploaded 2-sheet weighted Excel without double counting!)
    uploaded_parsed = parse_excel_bytes(scoring_xlsx_bytes, "独立评分表.xlsx", "sc_up_1")
    with patch("backend.agents.scoring_engine.LLM_GATEWAY.has_configured_key", return_value=False):
        plan_t1 = await build_scoring_plan(
            pid, tender_no_sc_ast, None, target_lot=None, uploaded_scoring_xls=uploaded_parsed
        )
    assert plan_t1.source == "uploaded_excel"
    assert plan_t1.scoring_mode == "weighted"
    assert plan_t1.total_max_score == 100.0
    assert plan_t1.technical_max_score == 100.0
    tech_items_t1 = [c for c in plan_t1.criteria if c.table_type == "technical"]
    overall_items_t1 = [c for c in plan_t1.criteria if c.table_type == "overall"]
    assert len(tech_items_t1) == 3  # 40 + 35 + 25 = 100, NO duplicate "技术评分 100"!
    assert len(overall_items_t1) == 3  # 报价, 商务, POC

    # 3. Tier 2 (Tender extraction strictly filtered to Lot B, excluding Lot A!)
    txt_b, has_b, det_b = extract_tender_scoring_candidates(tender_lots_ast, target_lot="B")
    assert has_b is True
    assert "B标段风控规则引擎" in txt_b
    assert "A标段专属对话引擎" not in txt_b
    with patch("backend.agents.scoring_engine.LLM_GATEWAY.has_configured_key", return_value=False):
        plan_t2 = await build_scoring_plan(pid, tender_lots_ast, None, target_lot="B")
    assert plan_t2.source == "tender_extracted"
    assert plan_t2.total_max_score == 100.0
    assert plan_t2.technical_max_score == 55.0
    assert all("A标段" not in c.title for c in plan_t2.criteria)
    assert any("B标段风控规则引擎" in c.title for c in plan_t2.criteria)

    # 4. Tier 3 (Industry convention synthesis when tender lacks any scoring table)
    _, has_no, _ = extract_tender_scoring_candidates(tender_no_sc_ast)
    assert has_no is False
    with patch("backend.agents.scoring_engine.LLM_GATEWAY.has_configured_key", return_value=False):
        plan_t3 = await build_scoring_plan(pid, tender_no_sc_ast, None)
    assert plan_t3.source == "industry_convention"
    assert plan_t3.scoring_mode == "weighted"
    assert plan_t3.total_max_score == 100.0
    assert plan_t3.technical_max_score == 100.0
    dim_types = {d.dim_type for d in plan_t3.overall_dimensions}
    assert {"technical", "price", "commercial", "poc"}.issubset(dim_types)


@pytest.mark.asyncio
async def test_full_divided_scoring_pipeline_math_and_all_exports(tmp_path: Path) -> None:
    init_db()

    # 1. Create Tender with embedded Excel quote template
    tpl_xlsx = _make_xlsx_bytes(
        {
            "报价明细表": [
                ["序号", "分项名称", "数量", "单价(元)", "合价(元)"],
                [1, "平台建设", "", "", ""],
                ["合计", "", "", "", ""],
            ]
        }
    )
    tender_path = tmp_path / "full_tender.docx"
    td = docx.Document()
    td.add_heading("第一章 采购需求", level=1)
    td.add_paragraph("采购项目名称：智慧数据分析平台项目")
    td.add_paragraph("系统须支持每秒 1000 并发请求、双活高可用部署，并提供三年原厂维保。")
    td.add_heading("第二章 报价格式", level=1)
    td.add_paragraph("请按附件报价明细表模板填写。")
    td.save(tender_path)
    _inject_embedded_file_into_docx(tender_path, "word/embeddings/报价明细模板.xlsx", tpl_xlsx, "请按附件报价明细表模板填写")

    # 2. Create Response with rich technical proposal + intentionally mismatched quote table (missing 数量)
    resp_path = tmp_path / "full_response.docx"
    rd = docx.Document()
    rd.add_heading("第一章 技术方案与架构设计", level=1)
    rd.add_paragraph("我方平台支持 1500 TPS 并发处理能力，采用双活高可用架构，满足全部核心功能需求，并提供三年 7×24 小时原厂维保。")
    rd.add_heading("第二章 报价明细表", level=1)
    rt = rd.add_table(rows=3, cols=4)
    for ci, h in enumerate(["序号", "分项名称", "单价(元)", "合价(元)"]):
        rt.cell(0, ci).text = h
    rt.cell(1, 0).text = "1"
    rt.cell(1, 1).text = "平台建设"
    rt.cell(1, 2).text = "800000"
    rt.cell(1, 3).text = "800000"
    rt.cell(2, 0).text = "合计"
    rt.cell(2, 3).text = "800000"
    rd.add_heading("第三章 商务资质与POC方案", level=1)
    rd.add_paragraph("公司具备 ISO9001 与 CMMI5 认证，已完成多家大型银行同类项目，并准备完整 POC 演示环境与测试用例。")
    rd.save(resp_path)

    # 3. Create 2-sheet weighted independent scoring table Excel
    scoring_bytes = _make_xlsx_bytes(
        {
            "总评分表": [
                ["评审维度", "原始满分", "权重", "说明"],
                ["技术评分", 100, 0.50, "详见技术评分表"],
                ["报价评分", 100, 0.25, "基准价法"],
                ["商务资信", 100, 0.15, "资质与业绩"],
                ["POC演示", 100, 0.10, "现场演示"],
            ],
            "技术评分表": [
                ["一级指标", "二级指标", "分值", "评分标准"],
                ["架构能力", "高并发与双活架构", 60, "满足1000并发及双活得满分"],
                ["服务保障", "售后维保方案", 40, "三年原厂维保得满分"],
            ],
        },
        pct_cells={
            ("总评分表", 2, 3): True,
            ("总评分表", 3, 3): True,
            ("总评分表", 4, 3): True,
            ("总评分表", 5, 3): True,
        },
    )

    seen_scoring_worker_prompts: list[str] = []

    async def mock_chat_json(
        project_id: str,
        role: str,
        system_prompt: str,
        user_prompt: str,
        image_paths: list[Path] | None = None,
        temperature: float = 0.1,
        max_tokens: int = 4096,
    ) -> tuple[dict[str, Any], str, int]:
        from backend.db import record_token_usage

        record_token_usage(project_id, role, "dashscope", f"mock-{role}", 900, 250, 0.002, 80)

        if role == "master" and "overall_dimensions" in system_prompt:
            return (
                {
                    "source": "uploaded_excel",
                    "source_note": "解析自独立评分表《项目评分标准.xlsx》",
                    "scoring_mode": "weighted",
                    "total_max_score": 100,
                    "overall_dimensions": [
                        {"dim_id": "DIM-TECH", "name": "技术评分", "dim_type": "technical", "raw_max_score": 100, "weight": 0.5, "weighted_max_score": 50, "evaluable_from_bid": True, "linked_table": "technical"},
                        {"dim_id": "DIM-PRICE", "name": "报价评分", "dim_type": "price", "raw_max_score": 100, "weight": 0.25, "weighted_max_score": 25, "evaluable_from_bid": False, "linked_table": "overall"},
                        {"dim_id": "DIM-COMM", "name": "商务资信", "dim_type": "commercial", "raw_max_score": 100, "weight": 0.15, "weighted_max_score": 15, "evaluable_from_bid": True, "linked_table": "overall"},
                        {"dim_id": "DIM-POC", "name": "POC演示", "dim_type": "poc", "raw_max_score": 100, "weight": 0.1, "weighted_max_score": 10, "evaluable_from_bid": False, "linked_table": "overall"},
                    ],
                    "technical_criteria": [
                        {"dimension_id": "DIM-TECH", "category": "架构能力", "title": "高并发与双活架构", "max_score": 60, "scoring_rules": "满足1000并发与双活", "tender_source": "技术评分表", "search_keywords": ["并发", "双活", "架构"]},
                        {"dimension_id": "DIM-TECH", "category": "服务保障", "title": "售后维保方案", "max_score": 40, "scoring_rules": "三年原厂维保", "tender_source": "技术评分表", "search_keywords": ["维保", "售后"]},
                    ],
                    "overall_criteria": [
                        {"dimension_id": "DIM-PRICE", "dim_type": "price", "category": "报价评分", "title": "投标报价评估", "max_score": 100, "scoring_rules": "基准价法", "tender_source": "总评分表", "search_keywords": ["报价明细表"], "evaluable_from_bid": False},
                        {"dimension_id": "DIM-COMM", "dim_type": "commercial", "category": "商务资信", "title": "资质与案例", "max_score": 100, "scoring_rules": "ISO/CMMI与案例", "tender_source": "总评分表", "search_keywords": ["ISO", "CMMI", "银行"], "requires_vision": False, "evaluable_from_bid": True},
                        {"dimension_id": "DIM-POC", "dim_type": "poc", "category": "POC演示", "title": "POC演示准备", "max_score": 100, "scoring_rules": "现场原型演示", "tender_source": "总评分表", "search_keywords": ["POC", "演示"], "evaluable_from_bid": False},
                    ],
                },
                "mock-master",
                100,
            )

        if role == "master" and "items" in system_prompt:
            return (
                {
                    "target_lot": "",
                    "plan_intro": "已提取核心核查清单。",
                    "items": [
                        {
                            "category": "technical_scoring",
                            "title": "高并发与高可用架构响应",
                            "requirement_text": "支持1000并发及双活部署",
                            "tender_source": "第一章",
                            "risk_level": "score_loss",
                            "requires_vision": False,
                            "search_keywords": ["并发", "双活"],
                        }
                    ],
                },
                "mock-master",
                100,
            )

        if role == "text_worker" and "awarded_score" in system_prompt:
            seen_scoring_worker_prompts.append(user_prompt)
            if "高并发与双活架构" in user_prompt:
                # Deliberately return out-of-range score (999) to verify strict clamping to max_score=60 -> wait, let's test clamping to 60 and 20 for the other so total tech = 80!
                return (
                    {
                        "score_status": "scored",
                        "awarded_score": 999,  # Must clamp to 60.0!
                        "score_tier": "一档",
                        "matched_section_ids": ["sec_0001"],
                        "tender_evidence": "招标要求 1000 并发与双活高可用。",
                        "response_evidence": "响应支持 1500 TPS 与双活部署。",
                        "rationale": "全面超越招标性能指标，给予满分。",
                        "improvement_tip": "",
                    },
                    "mock-text",
                    60,
                )
            if "售后维保方案" in user_prompt:
                return (
                    {
                        "score_status": "scored",
                        "awarded_score": 20.0,  # Tech raw total = 60 + 20 = 80/100 => weighted 40.0/50
                        "score_tier": "二档",
                        "matched_section_ids": ["sec_0001"],
                        "tender_evidence": "要求三年原厂维保。",
                        "response_evidence": "承诺三年 7×24 维保但缺少详细应急 SLA。",
                        "rationale": "维保年限满足但缺少应急排障时效指标，扣 20 分。",
                        "improvement_tip": "补充 15 分钟响应与 2 小时恢复 SLA 承诺。",
                    },
                    "mock-text",
                    60,
                )
            if "投标报价评估" in user_prompt:
                return (
                    {
                        "score_status": "estimated",
                        "awarded_score": 80.0,  # Price weighted = 80/100 * 25 = 20.0/25
                        "score_tier": "基准预估",
                        "matched_section_ids": ["sec_0002"],
                        "tender_evidence": "按基准价法计算报价分。",
                        "response_evidence": "报价总额 800000 元，表格缺数量列。",
                        "rationale": "基准价待开标确定，暂按完整响应基准预估。",
                        "improvement_tip": "补齐报价表缺少的「数量」列。",
                    },
                    "mock-text",
                    60,
                )
            if "资质与案例" in user_prompt:
                return (
                    {
                        "score_status": "scored",
                        "awarded_score": 80.0,  # Commercial weighted = 80/100 * 15 = 12.0/15
                        "score_tier": "良好",
                        "matched_section_ids": ["sec_0003"],
                        "tender_evidence": "具备 ISO/CMMI 与银行案例。",
                        "response_evidence": "具备 ISO9001/CMMI5 及多家银行案例。",
                        "rationale": "资质齐全，案例数量良好。",
                        "improvement_tip": "补充合同关键页扫描件。",
                    },
                    "mock-text",
                    60,
                )
            return (
                {
                    "score_status": "estimated",
                    "awarded_score": 90.0,  # POC weighted = 90/100 * 10 = 9.0/10
                    "score_tier": "准备充分",
                    "matched_section_ids": ["sec_0003"],
                    "tender_evidence": "需进行现场 POC 演示。",
                    "response_evidence": "已准备完整 POC 环境与测试用例。",
                    "rationale": "书面 POC 方案完备，最终分值待现场实测。",
                    "improvement_tip": "",
                },
                "mock-text",
                60,
            )

        if role == "text_worker":
            return (
                {
                    "compliance_status": "passed",
                    "matched_section_ids": ["sec_0001"],
                    "evidence_excerpt": "支持 1500 TPS 双活部署。",
                    "conclusion": "技术指标已完整响应。",
                    "remediation": "",
                },
                "mock-text",
                50,
            )

        if role == "report_assembler":
            return (
                {
                    "overall_verdict": "high_risk",
                    "verdict_label": "报价表缺列待修正，其余响应良好",
                    "readiness_score": 78,
                    "executive_summary": "模拟综合评分 81.0/100（技术标 80/100），但报价明细表缺少「数量」列，须在封标前对齐招标 Excel 模板。",
                    "key_risks": ["报价明细表缺少招标模板要求的「数量」列"],
                    "priority_actions": ["按招标报价明细模板补齐「数量」列", "补充维保 SLA 指标以提升技术分"],
                },
                "mock-report",
                80,
            )
        return ({"action": "reply", "reply_markdown": "收到"}, "mock-master", 40)

    with (
        patch("backend.llm.gateway.LLM_GATEWAY.has_configured_key", return_value=True),
        patch("backend.llm.gateway.LLM_GATEWAY.chat_json", new=AsyncMock(side_effect=mock_chat_json)),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            r_c = await client.post("/api/projects", json={"name": "端到端评分与模板测试"})
            pid = r_c.json()["project"]["id"]

            await client.post(
                f"/api/projects/{pid}/documents/upload",
                data={"doc_role": "tender"},
                files={"file": (tender_path.name, tender_path.read_bytes(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
            )
            await client.post(
                f"/api/projects/{pid}/documents/upload",
                data={"doc_role": "response"},
                files={"file": (resp_path.name, resp_path.read_bytes(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
            )
            r_sc = await client.post(
                f"/api/projects/{pid}/scoring-table/upload",
                files={"file": ("项目评分标准.xlsx", scoring_bytes, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
            )
            assert r_sc.status_code == 200

            # Plan
            r_plan = await client.post(f"/api/projects/{pid}/plan", json={"async_run": False})
            assert r_plan.status_code == 200
            p_plan = r_plan.json()["project"]
            assert any("模板格式" in it["title"] for it in p_plan["checklist"])
            assert p_plan["scoring_plan"]["source"] == "uploaded_excel"
            assert len(p_plan["scoring_plan"]["criteria"]) == 5

            # Execute inspection + divided scoring workflow
            from backend.agents.worker_engine import execute_inspection_workflow

            await execute_inspection_workflow(pid, recheck_only=False)

            # Verify scoring workers searched BOTH tender and response documents!
            assert len(seen_scoring_worker_prompts) == 5
            assert all("【一、从官方招标文件检索到的对应要求内容】" in p for p in seen_scoring_worker_prompts)
            assert all("【二、从我方投标响应文件检索到的对应内容】" in p for p in seen_scoring_worker_prompts)
            assert any("1000 并发" in p for p in seen_scoring_worker_prompts)

            r_done = await client.get(f"/api/projects/{pid}")
            done = r_done.json()["project"]
            rep = done["report"]
            ss = rep["scoring_summary"]
            assert ss is not None
            # Weighted math verification: 40 + 20 + 12 + 9 = 81.0 / 100.0
            assert ss["technical_score"] == 80.0
            assert ss["technical_max_score"] == 100.0
            assert ss["technical_weighted_score"] == 40.0
            assert ss["technical_weighted_max"] == 50.0
            assert ss["final_score"] == 81.0
            assert ss["final_max_score"] == 100.0
            assert ss["evaluated_score"] == 52.0  # Technical (40) + Commercial (12)
            assert ss["evaluated_max_score"] == 65.0
            assert ss["grade_label"] == "良好"
            assert set(ss["estimated_dimensions"]) == {"报价评分", "POC演示"}

            # Template comparison surfaced on report AND enforced fatal guard on template checklist item!
            assert len(rep["template_comparisons"]) == 1
            assert rep["template_comparisons"][0]["status"] == "inconsistent"
            tpl_chk = next(it for it in done["checklist"] if "模板格式" in it["title"])
            assert tpl_chk["compliance_status"] == "partial"  # Hard guard prevented false "passed"!

            # Verify Standalone HTML export sanitizes scoring_doc.source_path and embeds scoring + template data
            r_html = await client.get(f"/api/projects/{pid}/export/html")
            assert r_html.status_code == 200
            m_snap = re.search(
                r'<script id="bidguard-report-snapshot" type="application/json">(.*?)</script>',
                r_html.text,
                re.DOTALL,
            )
            assert m_snap is not None
            snap = json.loads(m_snap.group(1))
            assert "source_path" not in snap["project"]["scoring_doc"]["metadata"]
            assert snap["project"]["report"]["scoring_summary"]["final_score"] == 81.0
            assert len(snap["project"]["report"]["template_comparisons"]) == 1

            # Verify DOCX export contains prominent scoring & template comparison sections
            r_docx = await client.get(f"/api/projects/{pid}/export/docx")
            assert r_docx.status_code == 200
            with zipfile.ZipFile(io.BytesIO(r_docx.content)) as zdoc:
                doc_xml_text = zdoc.read("word/document.xml").decode("utf-8")
                assert "模拟评分总览" in doc_xml_text
                assert "81 / 100" in doc_xml_text
                assert "招标内嵌 Excel 模板格式一致性比对" in doc_xml_text

            # Verify XLSX export contains 模拟评分表 and 模板格式比对 sheets
            r_xlsx = await client.get(f"/api/projects/{pid}/export/xlsx")
            assert r_xlsx.status_code == 200
            wb_out = load_workbook(io.BytesIO(r_xlsx.content))
            assert "模拟评分表" in wb_out.sheetnames
            assert "模板格式比对" in wb_out.sheetnames
            wb_out.close()


def test_scoring_summary_math_with_not_evaluable_and_zero_clamping() -> None:
    plan = ScoringPlan(
        source="industry_convention",
        source_label="行业惯例构建",
        scoring_mode="weighted",
        total_max_score=100.0,
        technical_max_score=100.0,
        overall_dimensions=[
            OverallScoringDimension(dim_id="D-T", name="技术评分", dim_type="technical", raw_max_score=100, weight=0.6, weighted_max_score=60, linked_table="technical"),
            OverallScoringDimension(dim_id="D-P", name="报价评分", dim_type="price", raw_max_score=100, weight=0.3, weighted_max_score=30, evaluable_from_bid=False),
            OverallScoringDimension(dim_id="D-POC", name="POC演示", dim_type="poc", raw_max_score=100, weight=0.1, weighted_max_score=10, evaluable_from_bid=False),
        ],
        criteria=[
            ScoringCriterionItem(criterion_id="T1", table_type="technical", dimension_id="D-T", dim_type="technical", title="技术1", max_score=100, score_status="scored", awarded_score=90.0),
            ScoringCriterionItem(criterion_id="O1", table_type="overall", dimension_id="D-P", dim_type="price", title="报价", max_score=100, score_status="scored", awarded_score=0.0, rationale="报价表留空"),
            ScoringCriterionItem(criterion_id="O2", table_type="overall", dimension_id="D-POC", dim_type="poc", title="POC", max_score=100, score_status="not_evaluable", awarded_score=None),
        ],
    )
    summary = aggregate_scoring_summary(plan)
    assert summary.technical_score == 90.0
    assert summary.technical_weighted_score == 54.0
    assert summary.final_score == 54.0
    assert summary.evaluated_score == 54.0
    assert summary.evaluated_max_score == 90.0  # Technical 60 + Price 30 (strictly scored 0)
    assert "POC演示" in summary.estimated_dimensions
    assert any("报价" in d for d in summary.top_deductions)


def test_sqlite_v070_migration_and_frontend_scoring_ui_bundle(tmp_path: Path) -> None:
    # 1. Simulate legacy v0.7.0 SQLite DB without scoring_doc_json / scoring_plan_json
    legacy_db = tmp_path / "legacy_v070.db"
    conn = sqlite3.connect(str(legacy_db))
    conn.execute(
        """
        CREATE TABLE projects (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            stage TEXT NOT NULL DEFAULT 'idle',
            target_lot TEXT NOT NULL DEFAULT '',
            tender_doc_json TEXT,
            response_doc_json TEXT,
            report_json TEXT,
            telemetry_json TEXT NOT NULL
        );
        """
    )
    conn.execute(
        "INSERT INTO projects (id, name, created_at, updated_at, telemetry_json) VALUES (?, ?, ?, ?, ?)",
        ("proj_legacy", "旧版项目", "2026-01-01T00:00:00", "2026-01-01T00:00:00", '{"project_id":"proj_legacy"}'),
    )
    conn.commit()
    conn.close()

    with patch("backend.db.DB_PATH", legacy_db):
        init_db()
        c2 = get_conn()
        cols = {r["name"] for r in c2.execute("PRAGMA table_info(projects)").fetchall()}
        row = c2.execute("SELECT name FROM projects WHERE id = 'proj_legacy'").fetchone()
        c2.close()
    assert "scoring_doc_json" in cols
    assert "scoring_plan_json" in cols
    assert row is not None and row["name"] == "旧版项目"

    # 2. Verify compiled frontend bundle contains the new restrained macOS scoring & template UI strings
    js_files = list((FRONTEND_DIST_DIR / "assets").glob("*.js"))
    assert js_files, "Compiled JS bundle must exist"
    js_text = js_files[0].read_text(encoding="utf-8")
    for expected in (
        "评分表",
        "上传 Excel（可选，留空自动提取）",
        "模拟最终评分",
        "技术评分表",
        "评分明细",
        "模板比对",
        "内嵌 Excel：",
    ):
        assert expected in js_text


def test_ole2_non_excel_rejection_windows_path_sanitization_and_uncached_formulas() -> None:
    from backend.parsers.excel_parser import _unwrap_ole10_native, is_likely_spreadsheet_bytes

    # 1. Non-Excel .docx wrapped inside an OLE2 Package stream must NOT be misclassified as Excel
    fake_docx = io.BytesIO()
    with zipfile.ZipFile(fake_docx, "w") as zf:
        zf.writestr("word/document.xml", "<w:document/>")
    ole_docx = _build_minimal_ole2_cfb({"Package": fake_docx.getvalue()})
    assert is_likely_spreadsheet_bytes(ole_docx, "oleObject1.bin") is False
    parsed_non_xls = parse_excel_bytes(ole_docx, "oleObject1.bin")
    assert not parsed_non_xls.sheets and parsed_non_xls.parse_error

    # 2. Case-insensitive OLE2 stream name ("PACKAGE") with real .xlsx must parse cleanly
    valid_xlsx = _make_xlsx_bytes({"报价表": [["序号", "名称", "合价"], [1, "平台", 100]]})
    ole_upper = _build_minimal_ole2_cfb({"PACKAGE": valid_xlsx})
    assert is_likely_spreadsheet_bytes(ole_upper, "oleObject2.bin") is True
    parsed_upper = parse_excel_bytes(ole_upper, "oleObject2.bin")
    assert len(parsed_upper.sheets) == 1 and not parsed_upper.parse_error

    # 3. Windows backslash path in Ole10Native must be stripped to basename on POSIX
    ole10 = _build_ole10_native_stream(r"C:\Users\alice\Desktop\报价表模板.xlsx", valid_xlsx)
    unwrapped = _unwrap_ole10_native(ole10)
    assert unwrapped is not None and unwrapped[0] == "报价表模板.xlsx"
    parsed_win = parse_excel_bytes(_build_minimal_ole2_cfb({"\x01Ole10Native": ole10}), "oleObject3.bin")
    assert parsed_win.filename == "报价表模板.xlsx"

    # 4. Uncached formula cells (=B2*C2, =SUM(...)) must be evaluated instead of reading empty
    wb_f = Workbook()
    ws_f = wb_f.active
    assert ws_f is not None
    ws_f.title = "总评分表"
    ws_f.append(["评分维度", "权重", "原始满分", "加权满分"])
    ws_f.append(["技术评分", 0.5, 100, "=B2*C2"])
    ws_f.append(["报价评分", 0.3, 100, "=B3*C3"])
    ws_f.append(["POC演示", 0.2, 100, "=B4*C4"])
    ws_f.append(["合计", "=SUM(B2:B4)", "", "=SUM(D2:D4)"])
    for coord in ("B2", "B3", "B4", "B5"):
        ws_f[coord].number_format = "0%"
    buf_f = io.BytesIO()
    wb_f.save(buf_f)
    parsed_f = parse_excel_bytes(buf_f.getvalue(), "formula_score.xlsx")
    rows = parsed_f.sheets[0].rows
    assert rows[1][3] == "50" and rows[2][3] == "30" and rows[3][3] == "20"
    assert rows[4][1] == "100%" and rows[4][3] == "100"

    # 5. Filled summary (合计) row must not trigger false-positive empty_cells
    filled_xlsx = _make_xlsx_bytes(
        {
            "报价表": [
                ["序号", "分项名称", "数量", "单价", "合价", "备注"],
                [1, "平台建设", 1, 100000, 100000, ""],
                ["合计", "", "", "", 100000, ""],
            ]
        }
    )
    parsed_filled = parse_excel_bytes(filled_xlsx, "filled_price.xlsx")
    assert parsed_filled.sheets[0].empty_cells == []


def test_duplicate_headers_two_tier_merged_headers_and_parse_error_template_comparison() -> None:
    from backend.parsers.models import EmbeddedSpreadsheet

    # 1. Duplicate sub-headers (单价/合价 repeated) on identical tables must NOT false-alarm column_order_mismatch
    dup_xlsx = _make_xlsx_bytes(
        {
            "分项报价表": [
                ["序号", "名称", "单价", "合价", "单价", "合价", "备注"],
                [1, "大模型平台", "", "", "", "", ""],
            ]
        }
    )
    xls_dup = parse_excel_bytes(dup_xlsx, "报价表模板.xlsx", section_id="sec_0001", breadcrumb="报价模板")
    t_ast = DocumentAST(
        doc_id="t_dup", filename="t.docx", source_path="t.docx", file_type="docx", doc_role="tender",
        embedded_spreadsheets=[xls_dup],
    )
    r_tbl_ok = TableBlock(
        table_id="tbl_1", section_id="sec_0001", row_count=2, col_count=7,
        headers=["序号", "名称", "单价", "合价", "单价", "合价", "备注"],
        rows=[
            ["序号", "名称", "单价", "合价", "单价", "合价", "备注"],
            ["1", "大模型平台", "100", "100", "113", "113", ""],
        ],
    )
    r_ast_ok = DocumentAST(
        doc_id="r_ok", filename="r.docx", source_path="r.docx", file_type="docx", doc_role="response",
        sections=[SectionNode(section_id="sec_0001", title="分项报价表", breadcrumb="分项报价表", tables=[r_tbl_ok])],
    )
    comps_ok, _ = compare_embedded_excel_formats(t_ast, r_ast_ok)
    assert comps_ok[0].status == "consistent" and not comps_ok[0].diffs

    # Deleting one duplicate 单价 column MUST be caught as missing_columns
    r_tbl_del = TableBlock(
        table_id="tbl_2", section_id="sec_0001", row_count=2, col_count=6,
        headers=["序号", "名称", "单价", "合价", "合价", "备注"],
        rows=[
            ["序号", "名称", "单价", "合价", "合价", "备注"],
            ["1", "大模型平台", "100", "100", "113", ""],
        ],
    )
    r_ast_del = DocumentAST(
        doc_id="r_del", filename="r.docx", source_path="r.docx", file_type="docx", doc_role="response",
        sections=[SectionNode(section_id="sec_0001", title="分项报价表", breadcrumb="分项报价表", tables=[r_tbl_del])],
    )
    comps_del, _ = compare_embedded_excel_formats(t_ast, r_ast_del)
    assert comps_del[0].status == "inconsistent"
    assert any(d.diff_type == "missing_columns" and "单价" in d.message for d in comps_del[0].diffs)

    # 2. 2-tier merged parent group headers compose cleanly across both Excel & Word
    wb_2t = Workbook()
    ws_2t = wb_2t.active
    assert ws_2t is not None
    ws_2t.title = "分项报价表"
    ws_2t.append(["序号", "名称", "不含税报价(元)", "", "含税报价(元)", "", "备注"])
    ws_2t.append(["", "", "单价", "合价", "单价", "合价", ""])
    ws_2t.merge_cells("A1:A2")
    ws_2t.merge_cells("B1:B2")
    ws_2t.merge_cells("C1:D1")
    ws_2t.merge_cells("E1:F1")
    ws_2t.merge_cells("G1:G2")
    ws_2t.append([1, "平台建设", 100, 100, 113, 113, ""])
    buf_2t = io.BytesIO()
    wb_2t.save(buf_2t)
    xls_2t = parse_excel_bytes(buf_2t.getvalue(), "双层表头报价表.xlsx")
    sh_2t = xls_2t.sheets[0]
    assert sh_2t.header_row_idx == 1
    assert sh_2t.headers == [
        "序号", "名称", "不含税报价(元)-单价", "不含税报价(元)-合价", "含税报价(元)-单价", "含税报价(元)-合价", "备注"
    ]
    t_ast_2t = DocumentAST(
        doc_id="t2t", filename="t.docx", source_path="t.docx", file_type="docx", doc_role="tender",
        embedded_spreadsheets=[xls_2t],
    )
    r_tbl_2t = TableBlock(
        table_id="t1", section_id="sec_0001", row_count=3, col_count=7, headers=sh_2t.rows[0], rows=sh_2t.rows
    )
    r_ast_2t = DocumentAST(
        doc_id="r2t", filename="r.docx", source_path="r.docx", file_type="docx", doc_role="response",
        sections=[SectionNode(section_id="sec_0001", title="分项报价表", breadcrumb="分项报价表", tables=[r_tbl_2t])],
    )
    comps_2t, _ = compare_embedded_excel_formats(t_ast_2t, r_ast_2t)
    assert comps_2t[0].status == "consistent" and not comps_2t[0].diffs

    # 3. Unparseable embedded Excel surfaces as a visible warning instead of silent skip; target_lot filters other lots
    broken_xls = EmbeddedSpreadsheet(
        attachment_id="xls_broken", filename="加密报价表.xls", file_ext=".xls",
        breadcrumb="C标段附件", sheets=[], parse_error="工作簿受密码保护",
    )
    other_lot_xls = parse_excel_bytes(dup_xlsx, "A标段报价表.xlsx", attachment_id="xls_other", breadcrumb="A标段报价模板")
    t_ast_mix = DocumentAST(
        doc_id="t_mix", filename="t.docx", source_path="t.docx", file_type="docx", doc_role="tender",
        detected_lots=["A标段：反洗钱", "C标段：风控"],
        embedded_spreadsheets=[broken_xls, other_lot_xls],
    )
    comps_mix, finds_mix = compare_embedded_excel_formats(t_ast_mix, r_ast_ok, target_lot="C")
    assert len(comps_mix) == 1 and comps_mix[0].tender_filename == "加密报价表.xls"
    assert len(finds_mix) == 1 and "加密报价表.xls" in finds_mix[0].title


def test_weighted_scoring_no_double_weighting_and_header_mapping_edge_cases() -> None:
    from backend.agents.scoring_engine import (
        _build_plan_from_uploaded_workbook_fallback,
        _extract_rows_from_table_grid,
        _normalize_llm_scoring_plan,
        extract_tender_scoring_candidates,
    )

    dummy_tender = DocumentAST(
        doc_id="t0", filename="t.docx", source_path="t.docx", file_type="docx", doc_role="tender"
    )

    # 1. Column order [评分维度, 权重, 原始满分, 说明] must extract dimension name, NOT "50%"
    grid = [
        ["评分维度", "权重", "原始满分", "说明"],
        ["技术评分", "50%", "100", "技术标"],
        ["报价评分", "30%", "100", "低价优先"],
        ["POC演示", "20%", "100", "现场演示"],
    ]
    extracted = _extract_rows_from_table_grid(grid[0], grid, 0, "总评分表")
    assert [r["title"] for r in extracted] == ["技术评分", "报价评分", "POC演示"]

    # 2. Dual-sheet Excel with already-weighted scores [50%/50, 30%/30, 20%/20] must total 100 (NOT 38!)
    dual_already_weighted = _make_xlsx_bytes(
        {
            "总评分表": [
                ["评分项", "权重", "分值", "说明"],
                ["技术评分", "50%", 50, "详见技术评分表"],
                ["报价评分", "30%", 30, "基准价法"],
                ["POC演示", "20%", 20, "现场测试"],
            ],
            "技术评分表": [
                ["一级指标", "二级指标", "分值", "评分细则"],
                ["架构设计", "系统架构", 60, "架构合理"],
                ["实施保障", "实施计划", 40, "计划详实"],
            ],
        }
    )
    p_aw = _build_plan_from_uploaded_workbook_fallback(
        parse_excel_bytes(dual_already_weighted, "s1.xlsx"), dummy_tender
    )
    assert p_aw.scoring_mode == "weighted" and p_aw.total_max_score == 100.0
    assert [d.weighted_max_score for d in p_aw.overall_dimensions] == [50.0, 30.0, 20.0]

    # 3. Dual-sheet Excel with weight-only 总评分表 [50%, 30%, 20%] must also total 100 (NOT 38!)
    dual_weight_only = _make_xlsx_bytes(
        {
            "总评分表": [
                ["评分项", "权重", "说明"],
                ["技术评分", "50%", "详见技术评分表"],
                ["报价评分", "30%", "基准价法"],
                ["POC演示", "20%", "现场测试"],
            ],
            "技术评分表": [
                ["一级指标", "二级指标", "分值", "评分细则"],
                ["架构设计", "系统架构", 60, "架构合理"],
                ["实施保障", "实施计划", 40, "计划详实"],
            ],
        }
    )
    p_wo = _build_plan_from_uploaded_workbook_fallback(
        parse_excel_bytes(dual_weight_only, "s2.xlsx"), dummy_tender
    )
    assert p_wo.scoring_mode == "weighted" and p_wo.total_max_score == 100.0
    assert [d.weighted_max_score for d in p_wo.overall_dimensions] == [50.0, 30.0, 20.0]

    # 4. _normalize_llm_scoring_plan must avoid double-weighting when weighted_max_score is omitted
    p_llm = _normalize_llm_scoring_plan(
        {
            "source": "uploaded_excel",
            "scoring_mode": "weighted",
            "overall_dimensions": [
                {"dim_id": "DIM-TECH", "name": "技术评分", "dim_type": "technical", "raw_max_score": 50, "weight": 0.5},
                {"dim_id": "DIM-PRICE", "name": "报价评分", "dim_type": "price", "raw_max_score": 30, "weight": 0.3},
                {"dim_id": "DIM-POC", "name": "POC演示", "dim_type": "poc", "raw_max_score": 20, "weight": 0.2},
            ],
            "technical_criteria": [
                {"dimension_id": "DIM-TECH", "category": "架构", "title": "架构设计", "max_score": 100, "scoring_rules": "架构"}
            ],
            "overall_criteria": [
                {"dimension_id": "DIM-PRICE", "dim_type": "price", "category": "报价", "title": "报价", "max_score": 100, "scoring_rules": "报价"},
                {"dimension_id": "DIM-POC", "dim_type": "poc", "category": "POC", "title": "POC", "max_score": 100, "scoring_rules": "POC"},
            ],
        }
    )
    assert p_llm is not None and p_llm.total_max_score == 100.0
    assert [d.weighted_max_score for d in p_llm.overall_dimensions] == [50.0, 30.0, 20.0]

    # 5. Word scoring table with merged title row in row 0 must still be detected and extracted
    banner_tbl = TableBlock(
        table_id="tbl_b1", section_id="sec_0001", row_count=4, col_count=4,
        headers=["C标段综合评分表"] * 4,
        rows=[
            ["C标段综合评分表"] * 4,
            ["一级指标", "二级指标", "分值", "评分细则"],
            ["技术评分", "架构设计", "60", "架构合理"],
            ["报价评分", "投标报价", "40", "低价基准"],
        ],
    )
    t_banner = DocumentAST(
        doc_id="tb", filename="t.docx", source_path="t.docx", file_type="docx", doc_role="tender",
        sections=[SectionNode(section_id="sec_0001", title="评标办法", breadcrumb="第二章 评标办法", tables=[banner_tbl])],
    )
    _, has_exp, det_rows = extract_tender_scoring_candidates(t_banner)
    assert has_exp and len(det_rows) == 2

    # 6. aggregate_scoring_summary must treat estimated+None as not_evaluable rather than 0 points
    plan_est_none = ScoringPlan(
        source="industry_convention",
        scoring_mode="weighted",
        total_max_score=100.0,
        technical_max_score=100.0,
        overall_dimensions=[
            OverallScoringDimension(dim_id="T", name="技术评分", dim_type="technical", raw_max_score=100, weight=0.7, weighted_max_score=70, linked_table="technical"),
            OverallScoringDimension(dim_id="P", name="POC演示", dim_type="poc", raw_max_score=100, weight=0.3, weighted_max_score=30, linked_table="overall"),
        ],
        criteria=[
            ScoringCriterionItem(criterion_id="T1", table_type="technical", dimension_id="T", dim_type="technical", title="方案", max_score=100, score_status="scored", awarded_score=90),
            ScoringCriterionItem(criterion_id="O1", table_type="overall", dimension_id="P", dim_type="poc", title="POC", max_score=100, score_status="estimated", awarded_score=None),
        ],
    )
    summ = aggregate_scoring_summary(plan_est_none)
    assert summ.grade_label == "优秀"
    assert summ.dimension_summaries[1].status == "not_evaluable"


def test_divided_scoring_lot_filtered_tender_retrieval_and_score_parsing() -> None:
    from backend.agents.scoring_engine import (
        _build_plan_from_det_rows,
        _build_tender_search_terms,
        _get_tender_scoring_section_ids,
        _parse_awarded_score,
        extract_tender_scoring_candidates,
    )
    from backend.parsers.indexer import SectionRetriever, build_lot_excluded_section_ids

    # 1. Percentage & string score parsing
    assert _parse_awarded_score("80%", 20.0) == 16.0
    assert _parse_awarded_score("14.5分", 20.0) == 14.5
    assert _parse_awarded_score(None, 20.0) is None

    # 2. Multi-lot synthetic tender AST (always runs even if workspace docx absent)
    syn_tender = DocumentAST(
        doc_id="syn_t", filename="multi_lot.docx", source_path="multi_lot.docx", file_type="docx", doc_role="tender",
        detected_lots=["A标段：反洗钱助手", "C标段：风控助手"],
        sections=[
            SectionNode(section_id="sec_0001", title="A标段：反洗钱助手", breadcrumb="第二章 评标方法 > A标段：反洗钱助手", paragraphs=["功能需求响应情况 20分"]),
            SectionNode(section_id="sec_0002", title="C标段：风控助手", breadcrumb="第二章 评标方法 > C标段：风控助手", paragraphs=["功能需求响应情况 20分"]),
            SectionNode(section_id="sec_0003", title="A标段：反洗钱助手", breadcrumb="第三章 采购需求 > 五、功能需求 > A标段：反洗钱助手", paragraphs=["反洗钱功能需求清单"]),
            SectionNode(section_id="sec_0004", title="C标段：风控助手", breadcrumb="第三章 采购需求 > 五、功能需求 > C标段：风控助手", paragraphs=["风控报告生成功能需求清单"]),
            SectionNode(section_id="sec_0005", title="免费维保服务要求", breadcrumb="第三章 采购需求 > 八、免费维保服务要求", paragraphs=["免费维保期三年，7x24小时响应"]),
            SectionNode(section_id="sec_0006", title="售后服务承诺（样例）", breadcrumb="第五章 合同格式 > 售后服务承诺（样例）", paragraphs=["合同样例"]),
        ],
    )
    retr = SectionRetriever(syn_tender)
    excl = build_lot_excluded_section_ids(syn_tender, "C", skip_contract=True)
    deprio = _get_tender_scoring_section_ids(syn_tender)

    c_func = ScoringCriterionItem(criterion_id="SC-T01", title="功能需求响应情况", max_score=20, search_keywords=["功能需求响应情况"])
    q1, k1 = _build_tender_search_terms(c_func)
    h1 = retr.search(q1, keywords=k1, top_k=3, exclude_section_ids=excl, deprioritize_section_ids=deprio, boost_markers=["C标段", "采购需求"])
    assert all("A标段" not in h.breadcrumb for h in h1)
    assert h1[0].section_id == "sec_0004"

    c_maint = ScoringCriterionItem(criterion_id="SC-T02", title="售后服务", max_score=10, search_keywords=["售后服务"])
    q2, k2 = _build_tender_search_terms(c_maint)
    h2 = retr.search(q2, keywords=k2, top_k=3, exclude_section_ids=excl, deprioritize_section_ids=deprio, boost_markers=["C标段", "采购需求"])
    assert all("第五章" not in h.breadcrumb for h in h2)
    assert h2[0].section_id == "sec_0005"

    # 3. Also assert ZERO cross-lot leakage on the real workspace 4-lot tender if present
    real_tender = Path("广西北部湾银行大模型应用场景项目（20261009）竞争性磋商采购文件-发布.docx")
    if real_tender.exists():
        t_ast = parse_and_cache_document(real_tender, "tender", "test_real_multi_lot_t")
        _, has_exp, det_rows = extract_tender_scoring_candidates(t_ast, target_lot="C")
        assert has_exp and len(det_rows) >= 8
        plan = _build_plan_from_det_rows(det_rows, "tender_extracted", "real")
        r_real = SectionRetriever(t_ast)
        excl_real = build_lot_excluded_section_ids(t_ast, "C", skip_contract=True)
        deprio_real = _get_tender_scoring_section_ids(t_ast)
        for crit in plan.criteria:
            qq, kk = _build_tender_search_terms(crit)
            hits = r_real.search(
                qq, keywords=kk, top_k=5,
                exclude_section_ids=excl_real, deprioritize_section_ids=deprio_real,
                boost_markers=["C标段", "标段C", "采购需求"],
            )
            assert all(not any(bad in h.breadcrumb for bad in ("A标段", "B标段", "D标段", "第五章")) for h in hits), (
                f"Cross-lot/contract leak for {crit.title}: {[h.breadcrumb for h in hits]}"
            )
            if "功能需求" in crit.title and "非功能" not in crit.title:
                assert any("第三章" in h.breadcrumb and "C标段" in h.breadcrumb for h in hits)
            if "售后" in crit.title:
                assert any("免费维保" in h.breadcrumb for h in hits)
            if "报价" in crit.title:
                assert any("投标报价要求" in h.breadcrumb for h in hits)


def test_multi_sheet_template_one_to_one_assignment_no_duplicate_claim() -> None:
    """Each response candidate table/sheet can satisfy at most one tender template sheet (greedy highest-sim-first)."""
    two_sheet_xlsx = _make_xlsx_bytes(
        {
            "硬件报价表": [
                ["序号", "名称", "数量", "单价(元)", "合价(元)"],
                [1, "高性能GPU服务器", "", "", ""],
                ["合计", "", "", "", ""],
            ],
            "软件服务报价表": [
                ["序号", "名称", "数量", "单价(元)", "合价(元)"],
                [1, "大模型平台软件", "", "", ""],
                ["合计", "", "", "", ""],
            ],
        }
    )
    xls_tender = parse_excel_bytes(two_sheet_xlsx, "分项报价表模板.xlsx", section_id="sec_0001", breadcrumb="报价模板")
    tender_ast = DocumentAST(
        doc_id="t_2sh", filename="t.docx", source_path="t.docx", file_type="docx", doc_role="tender",
        embedded_spreadsheets=[xls_tender],
    )

    # Case A: Bidder ONLY fills 软件服务报价表 and omits 硬件报价表
    tbl_sw = TableBlock(
        table_id="tbl_sw", section_id="sec_0001", row_count=3, col_count=5,
        headers=["序号", "名称", "数量", "单价(元)", "合价(元)"],
        rows=[
            ["序号", "名称", "数量", "单价(元)", "合价(元)"],
            ["1", "大模型平台软件", "1", "500000", "500000"],
            ["合计", "", "", "", "500000"],
        ],
    )
    resp_partial = DocumentAST(
        doc_id="r_one", filename="r.docx", source_path="r.docx", file_type="docx", doc_role="response",
        sections=[SectionNode(section_id="sec_0001", title="软件服务报价表", breadcrumb="报价部分 > 软件服务报价表", tables=[tbl_sw])],
    )
    comps_a, finds_a = compare_embedded_excel_formats(tender_ast, resp_partial)
    assert len(comps_a) == 2
    by_sheet = {c.tender_sheet_name: c for c in comps_a}
    assert by_sheet["软件服务报价表"].matched is True
    assert by_sheet["软件服务报价表"].status == "consistent"
    assert by_sheet["硬件报价表"].matched is False
    assert by_sheet["硬件报价表"].status == "missing"
    assert any(d.diff_type == "missing_table" and d.severity == "fatal" for d in by_sheet["硬件报价表"].diffs)
    assert len(finds_a) == 1 and "硬件报价表" in finds_a[0].title

    # Case B: Bidder fills BOTH 硬件报价表 and 软件服务报价表
    tbl_hw = TableBlock(
        table_id="tbl_hw", section_id="sec_0002", row_count=3, col_count=5,
        headers=["序号", "名称", "数量", "单价(元)", "合价(元)"],
        rows=[
            ["序号", "名称", "数量", "单价(元)", "合价(元)"],
            ["1", "高性能GPU服务器", "2", "300000", "600000"],
            ["合计", "", "", "", "600000"],
        ],
    )
    resp_both = DocumentAST(
        doc_id="r_both", filename="r.docx", source_path="r.docx", file_type="docx", doc_role="response",
        sections=[
            SectionNode(section_id="sec_0001", title="软件服务报价表", breadcrumb="报价部分 > 软件服务报价表", tables=[tbl_sw]),
            SectionNode(section_id="sec_0002", title="硬件报价表", breadcrumb="报价部分 > 硬件报价表", tables=[tbl_hw]),
        ],
    )
    comps_b, finds_b = compare_embedded_excel_formats(tender_ast, resp_both)
    assert len(comps_b) == 2
    assert all(c.status == "consistent" for c in comps_b)
    assert len({c.response_target_label for c in comps_b}) == 2
    assert finds_b == []


def test_ole10_native_shifted_offset_and_chinese_filename_preservation() -> None:
    """Shifted \\x01Ole10Native headers (WPS / legacy Packager) must fall back to magic scan and preserve Chinese filename."""
    from backend.parsers.excel_parser import _unwrap_ole10_native

    valid_xlsx = _make_xlsx_bytes(
        {
            "报价明细": [
                ["序号", "分项名称", "合价(元)"],
                [1, "平台建设", 880000],
            ]
        }
    )

    # 1. Shifted temp_len (+3 bytes off) with GB18030 Chinese path + trailing Unicode footer after ZIP payload
    label_gb = r"C:\文档\分项报价模板.xlsx".encode("gb18030") + b"\x00"
    orig_gb = r"C:\文档\分项报价模板.xlsx".encode("gb18030") + b"\x00"
    temp_path = b"C:\\temp\\wps_tmp.xlsx\x00"
    trailing_footer = struct.pack("<I", 4) + "报价".encode("utf-16le") + b"\x00\x00"
    shifted_body = (
        struct.pack("<H", 2)
        + label_gb
        + orig_gb
        + struct.pack("<I", 0)
        + struct.pack("<I", len(temp_path) + 3)  # Intentionally shifted by +3 bytes!
        + temp_path
        + struct.pack("<I", len(valid_xlsx))
        + valid_xlsx
        + trailing_footer
    )
    shifted_stream = struct.pack("<I", len(shifted_body)) + shifted_body
    unwrapped = _unwrap_ole10_native(shifted_stream)
    assert unwrapped is not None
    uname, upayload = unwrapped
    assert uname == "分项报价模板.xlsx"
    assert upayload == valid_xlsx

    ole_shifted = _build_minimal_ole2_cfb({"\x01Ole10Native": shifted_stream})
    assert is_likely_spreadsheet_bytes(ole_shifted, "oleObject1.bin") is True
    parsed = parse_excel_bytes(ole_shifted, "oleObject1.bin", "xls_shift1")
    assert not parsed.parse_error
    assert parsed.filename == "分项报价模板.xlsx"
    assert parsed.sheets[0].rows[1] == ["1", "平台建设", "880000"]

    # 2. Wildly out-of-bounds temp_len must STILL fall back to magic scan AND preserve UTF-8 Chinese filename
    label_utf8 = "附件二_报价明细.xlsx".encode("utf-8") + b"\x00"
    oob_body = (
        struct.pack("<H", 2)
        + label_utf8
        + label_utf8
        + struct.pack("<I", 0)
        + struct.pack("<I", 999999)  # Exceeds stream length!
        + temp_path
        + struct.pack("<I", len(valid_xlsx))
        + valid_xlsx
    )
    oob_stream = struct.pack("<I", len(oob_body)) + oob_body
    unwrapped_oob = _unwrap_ole10_native(oob_stream)
    assert unwrapped_oob is not None
    assert unwrapped_oob[0] == "附件二_报价明细.xlsx"
    parsed_oob = parse_excel_bytes(_build_minimal_ole2_cfb({"\x01Ole10Native": oob_stream}), "oleObject2.bin")
    assert not parsed_oob.parse_error
    assert parsed_oob.filename == "附件二_报价明细.xlsx"
    assert len(parsed_oob.sheets) == 1

    # 3. Shifted \x01Ole10Native wrapping legacy BIFF8 .xls preserves Chinese .xls filename
    biff8 = _build_minimal_biff8_xls()
    xls_label = "旧版报价表.xls".encode("utf-8") + b"\x00"
    shifted_xls_body = (
        struct.pack("<H", 2)
        + xls_label
        + xls_label
        + struct.pack("<I", 0)
        + struct.pack("<I", len(temp_path) + 5)
        + temp_path
        + struct.pack("<I", len(biff8))
        + biff8
    )
    shifted_xls_stream = struct.pack("<I", len(shifted_xls_body)) + shifted_xls_body
    parsed_biff = parse_excel_bytes(
        _build_minimal_ole2_cfb({"\x01Ole10Native": shifted_xls_stream}), "oleObject3.bin"
    )
    assert not parsed_biff.parse_error
    assert parsed_biff.filename == "旧版报价表.xls"
    assert parsed_biff.file_ext == ".xls"
    assert parsed_biff.sheets[0].sheet_name == "报价明细"


def test_scoring_extraction_generic_excel_three_sheet_workbook_and_single_sheet_weights() -> None:
    """Verify (a) generic embedded Excel header detection, (b) 3-sheet workbook retention, (c) single-table weights."""
    from backend.agents.scoring_engine import (
        _build_plan_from_det_rows,
        _build_plan_from_uploaded_workbook_fallback,
        _extract_rows_from_table_grid,
    )

    dummy_tender = DocumentAST(
        doc_id="t0", filename="t.docx", source_path="t.docx", file_type="docx", doc_role="tender"
    )

    # (a) Generic Word-embedded scoring Excel (Microsoft_Excel_Worksheet1.xlsx / Sheet1 under 附件二)
    generic_scoring_xlsx = _make_xlsx_bytes(
        {
            "Sheet1": [
                ["一级指标", "二级指标", "分值", "评分标准"],
                ["技术方案", "架构设计", 40, "架构合理且高可用得40分"],
                ["商务资信", "同类案例", 20, "每个银行案例得5分，最高20分"],
                ["项目报价", "投标报价", 40, "低价基准法"],
            ]
        }
    )
    xls_generic = parse_excel_bytes(
        generic_scoring_xlsx,
        "Microsoft_Excel_Worksheet1.xlsx",
        attachment_id="xls_gen1",
        section_id="sec_att2",
        breadcrumb="附件二",
        context_text="详见下表",
    )
    t_generic = DocumentAST(
        doc_id="t_gen", filename="t.docx", source_path="t.docx", file_type="docx", doc_role="tender",
        sections=[
            SectionNode(
                section_id="sec_att2",
                title="附件二",
                breadcrumb="附件二",
                paragraphs=["详见下表"],
                embedded_spreadsheets=["xls_gen1"],
            )
        ],
        embedded_spreadsheets=[xls_generic],
    )
    formatted, has_explicit, det_rows = extract_tender_scoring_candidates(t_generic)
    assert has_explicit is True
    assert len(det_rows) == 3
    assert "架构设计" in formatted
    # Must NOT be misflagged by template_comparator as a missing bidder fill-in template!
    empty_resp = DocumentAST(
        doc_id="r_empty", filename="r.docx", source_path="r.docx", file_type="docx", doc_role="response"
    )
    tpl_comps, _ = compare_embedded_excel_formats(t_generic, empty_resp)
    assert tpl_comps == []

    # (b) 3-sheet uploaded scoring Excel (总评分表 + 技术评分表 + 商务评分表) must retain ALL 商务评分表 criteria
    three_sheet_100 = _make_xlsx_bytes(
        {
            "总评分表": [
                ["评分维度", "权重", "原始满分", "说明"],
                ["技术评分", "50%", 100, "详见技术评分表"],
                ["商务评分", "20%", 100, "详见商务评分表"],
                ["报价评分", "30%", 100, "基准价法"],
            ],
            "技术评分表": [
                ["一级指标", "二级指标", "分值", "评分细则"],
                ["架构", "总体架构设计", 60, "架构先进合理"],
                ["实施", "项目实施计划", 40, "计划详实"],
            ],
            "商务评分表": [
                ["一级指标", "二级指标", "分值", "评分细则"],
                ["资质", "企业权威资质认证", 40, "ISO/CMMI证书扫描件"],
                ["业绩", "金融行业同类案例", 60, "近三年银行合同扫描件"],
            ],
        }
    )
    plan_3sh = _build_plan_from_uploaded_workbook_fallback(
        parse_excel_bytes(three_sheet_100, "三表评分标准.xlsx"), dummy_tender
    )
    assert plan_3sh.scoring_mode == "weighted"
    assert plan_3sh.total_max_score == 100.0
    assert [d.weighted_max_score for d in plan_3sh.overall_dimensions] == [50.0, 20.0, 30.0]
    crit_titles = [c.title for c in plan_3sh.criteria]
    assert "总体架构设计" in crit_titles and "项目实施计划" in crit_titles
    assert "企业权威资质认证" in crit_titles and "金融行业同类案例" in crit_titles
    assert "商务评分" not in crit_titles  # Synthetic placeholder replaced by real sub-sheet criteria!
    assert len(plan_3sh.criteria) == 5  # 2 tech + 2 comm + 1 price
    comm_crits = [c for c in plan_3sh.criteria if c.dim_type == "commercial"]
    assert all(c.requires_vision for c in comm_crits)
    # Verify weighted aggregation math on 3-sheet plan (no double-weighting)
    for c in plan_3sh.criteria:
        c.score_status = "scored"
        c.awarded_score = c.max_score * 0.8
    agg_3sh = aggregate_scoring_summary(plan_3sh)
    assert agg_3sh.final_score == 80.0 and agg_3sh.final_max_score == 100.0

    # Also test 3-sheet where 商务评分表 sums directly to weighted cap (8 + 12 = 20)
    three_sheet_direct_comm = _make_xlsx_bytes(
        {
            "总评分表": [
                ["评分维度", "权重", "分值", "说明"],
                ["技术评分", "50%", 50, "技术标"],
                ["商务评分", "20%", 20, "商务标"],
                ["报价评分", "30%", 30, "报价"],
            ],
            "技术评分表": [
                ["一级指标", "二级指标", "分值", "评分细则"],
                ["架构", "总体架构", 100, "架构"],
            ],
            "商务评分表": [
                ["一级指标", "二级指标", "分值", "评分细则"],
                ["资质", "资质证书", 8, "ISO"],
                ["业绩", "合同案例", 12, "案例"],
            ],
        }
    )
    plan_3sh_dc = _build_plan_from_uploaded_workbook_fallback(
        parse_excel_bytes(three_sheet_direct_comm, "三表混合.xlsx"), dummy_tender
    )
    assert plan_3sh_dc.total_max_score == 100.0
    comm_dim = next(d for d in plan_3sh_dc.overall_dimensions if d.dim_type == "commercial")
    assert comm_dim.raw_max_score == 20.0 and comm_dim.weighted_max_score == 20.0 and comm_dim.weight == 1.0

    # (c) _build_plan_from_det_rows must preserve explicit fractional weights without double-weighting
    # c1: Single-sheet raw-100 + fractional weights
    g_raw100 = [
        ["评分维度", "权重", "原始满分", "说明"],
        ["技术评分", "50%", "100", "技术方案"],
        ["报价评分", "30%", "100", "低价优先"],
        ["POC演示", "20%", "100", "现场演示"],
    ]
    p_c1 = _build_plan_from_det_rows(_extract_rows_from_table_grid(g_raw100[0], g_raw100, 0, "单表"), "uploaded_excel", "c1")
    assert p_c1.scoring_mode == "weighted"
    assert p_c1.total_max_score == 100.0
    assert [(d.dim_type, d.raw_max_score, d.weight, d.weighted_max_score) for d in p_c1.overall_dimensions] == [
        ("technical", 100.0, 0.5, 50.0),
        ("price", 100.0, 0.3, 30.0),
        ("poc", 100.0, 0.2, 20.0),
    ]

    # c2: Single-sheet already-weighted (50%/50, 30%/30, 20%/20) -> MUST NOT double-weight!
    g_aw = [
        ["评分项", "权重", "分值", "说明"],
        ["技术方案", "50%", "50", "技术"],
        ["投标报价", "30%", "30", "报价"],
        ["POC演示", "20%", "20", "演示"],
    ]
    p_c2 = _build_plan_from_det_rows(_extract_rows_from_table_grid(g_aw[0], g_aw, 0, "单表"), "tender_extracted", "c2")
    assert p_c2.scoring_mode == "weighted"
    assert p_c2.total_max_score == 100.0
    assert [d.weighted_max_score for d in p_c2.overall_dimensions] == [50.0, 30.0, 20.0]

    # c3: Single-sheet merged dimension weight repeated across technical sub-items (50%, 50%, 30%, 20%)
    g_merged = [
        ["一级指标", "权重", "二级指标", "分值", "评分细则"],
        ["技术评分", "50%", "系统架构", "60", "架构合理"],
        ["技术评分", "50%", "实施计划", "40", "计划详实"],
        ["报价评分", "30%", "投标报价", "100", "基准价"],
        ["POC演示", "20%", "现场演示", "100", "实测"],
    ]
    p_c3 = _build_plan_from_det_rows(_extract_rows_from_table_grid(g_merged[0], g_merged, 0, "单表"), "uploaded_excel", "c3")
    assert p_c3.scoring_mode == "weighted"
    assert p_c3.total_max_score == 100.0
    tech_d3 = next(d for d in p_c3.overall_dimensions if d.dim_type == "technical")
    assert tech_d3.raw_max_score == 100.0 and tech_d3.weight == 0.5 and tech_d3.weighted_max_score == 50.0
    assert [c.max_score for c in p_c3.criteria if c.table_type == "technical"] == [60.0, 40.0]

    # c4: Multi-item unequal row-level weights (40% + 20% + 25% + 15%) preserve exact weighted score math
    g_unequal = [
        ["一级指标", "二级指标", "权重", "满分", "评分细则"],
        ["技术评分", "系统架构", "40%", "100", "架构"],
        ["技术评分", "实施计划", "20%", "100", "实施"],
        ["报价评分", "投标报价", "25%", "100", "报价"],
        ["POC演示", "现场演示", "15%", "100", "演示"],
    ]
    p_c4 = _build_plan_from_det_rows(_extract_rows_from_table_grid(g_unequal[0], g_unequal, 0, "单表"), "uploaded_excel", "c4")
    assert p_c4.scoring_mode == "weighted"
    assert p_c4.total_max_score == 100.0
    tech_crits4 = [c for c in p_c4.criteria if c.table_type == "technical"]
    # 90% on 40%-weight item + 50% on 20%-weight item => exact weighted tech score = 90*0.4 + 50*0.2 = 46.0
    tech_crits4[0].score_status = "scored"
    tech_crits4[0].awarded_score = round(tech_crits4[0].max_score * 0.9, 2)
    tech_crits4[1].score_status = "scored"
    tech_crits4[1].awarded_score = round(tech_crits4[1].max_score * 0.5, 2)
    agg_c4 = aggregate_scoring_summary(p_c4)
    assert agg_c4.technical_weighted_score == 46.0


@pytest.mark.asyncio
async def test_master_update_plan_ast_cache_sync_offer_replan_and_partial_score_recheck(tmp_path: Path) -> None:
    """Verify AST cache sync on final_lot switch, offer_replan inline CTA, action='update_plan', and partial-score recheck."""
    from backend.agents.worker_engine import execute_inspection_workflow
    from backend.db import save_scoring_plan

    init_db()

    # Build multi-lot tender where A标段 has an embedded Excel template and C标段 does not
    tender_path = tmp_path / "lot_sync_tender.docx"
    td = docx.Document()
    td.add_heading("第一章 项目概况", level=1)
    td.add_paragraph("A标段：反洗钱助手；C标段：风控助手")
    td.add_heading("第二章 A标段报价模板", level=1)
    td.add_paragraph("A标段专属报价附件：")
    td.add_heading("第三章 C标段采购需求", level=1)
    td.add_paragraph("C标段需支持实时风控规则引擎与报表导出。")
    td.save(tender_path)

    a_lot_xls = _make_xlsx_bytes({"A标段报价表": [["序号", "分项名称", "合价(元)"], [1, "反洗钱引擎", ""]]})
    _inject_embedded_file_into_docx(
        tender_path, "word/embeddings/A标段报价表.xlsx", a_lot_xls, "A标段专属报价附件"
    )

    # Response does NOT state lot on cover/filename (so initial detected_lot is "")
    resp_path = tmp_path / "bid_no_cover_lot.docx"
    rd = docx.Document()
    rd.add_heading("一、风控助手建设方案", level=1)
    rd.add_paragraph("我方提供实时风控规则引擎与报表导出功能，全面满足需求。")
    rd.save(resp_path)

    uploaded_scoring_bytes = _make_xlsx_bytes(
        {
            "总评分表": [
                ["评分维度", "权重", "原始满分", "说明"],
                ["技术评分", "60%", 100, "详见技术评分表"],
                ["报价评分", "40%", 100, "低价基准法"],
            ],
            "技术评分表": [
                ["一级指标", "二级指标", "分值", "评分细则"],
                ["技术", "风控引擎能力", 60, "规则引擎完整"],
                ["技术", "运维保障体系", 40, "SLA明确"],
            ],
        }
    )

    rechecked_cids: list[str] = []

    async def mock_chat_json(
        project_id: str,
        role: str,
        system_prompt: str,
        user_prompt: str,
        **kwargs: Any,
    ) -> tuple[dict[str, Any], str, int]:
        if role == "master" and "首席核查总控专家" in system_prompt:
            # Master identifies final_lot = "C" (differs from initial detected_lot = "")
            return (
                {
                    "target_lot": "C",
                    "plan_intro": "已锁定 C标段。",
                    "items": [
                        {
                            "category": "procurement_req",
                            "title": "风控引擎功能响应",
                            "requirement_text": "支持实时风控规则引擎。",
                            "tender_source": "第三章",
                            "risk_level": "score_loss",
                            "requires_vision": False,
                            "search_keywords": ["风控", "规则引擎"],
                        }
                    ],
                },
                "mock-master",
                60,
            )
        if role == "master" and "首席评标专家" in system_prompt:
            # Force fallback parser so uploaded_excel vs industry_convention is deterministically clear
            return ({}, "mock-master", 20)
        if role == "master":
            # Natural-language replan intent returns action="update_plan"
            return (
                {
                    "action": "update_plan",
                    "target_lot_override": "",
                    "disable_keywords": [],
                    "enable_only_fatal": False,
                    "reply_markdown": "好的，正按最新评分表重新规划。",
                },
                "mock-master",
                40,
            )
        if role == "text_worker" and "模拟评标专家" in system_prompt:
            m_cid = re.search(r"【评分项编号】:\s*(\S+)", user_prompt)
            if m_cid:
                rechecked_cids.append(m_cid.group(1))
            m_max = re.search(r"【该项满分】:\s*(\d+(?:\.\d+)?)", user_prompt)
            mx = float(m_max.group(1)) if m_max else 20.0
            return (
                {
                    "score_status": "scored",
                    "awarded_score": round(mx * 0.9, 1),
                    "score_tier": "优秀",
                    "matched_section_ids": ["sec_0001"],
                    "tender_evidence": "支持风控规则引擎。",
                    "response_evidence": "已补齐完整响应。",
                    "rationale": "复检已补齐，改评高分。",
                    "improvement_tip": "",
                },
                "mock-text",
                50,
            )
        if role == "text_worker":
            return (
                {
                    "compliance_status": "passed",
                    "matched_section_ids": ["sec_0001"],
                    "evidence_excerpt": "完整满足。",
                    "conclusion": "已响应。",
                    "remediation": "",
                },
                "mock-text",
                40,
            )
        return (
            {
                "overall_verdict": "ready",
                "verdict_label": "响应完备",
                "readiness_score": 92,
                "executive_summary": "复检完成。",
                "key_risks": [],
                "priority_actions": [],
            },
            "mock-report",
            50,
        )

    with (
        patch("backend.llm.gateway.LLM_GATEWAY.has_configured_key", return_value=True),
        patch("backend.llm.gateway.LLM_GATEWAY.chat_json", new=AsyncMock(side_effect=mock_chat_json)),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            pid = (await client.post("/api/projects", json={"name": "闭环测试"})).json()["project"]["id"]
            await client.post(
                f"/api/projects/{pid}/documents/upload",
                data={"doc_role": "tender"},
                files={"file": (tender_path.name, tender_path.read_bytes(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
            )
            await client.post(
                f"/api/projects/{pid}/documents/upload",
                data={"doc_role": "response"},
                files={"file": (resp_path.name, resp_path.read_bytes(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
            )

            # Before planning (detected_lot == ""), A标段 template is flagged in /outline
            outline_before = (await client.get(f"/api/projects/{pid}/outline")).json()
            assert any("A标段报价表" in f["title"] for f in outline_before["deterministic_findings"])

            # 1. Generate plan -> Master locks final_lot = "C" -> must persist AST cache & deterministic_count
            r_plan = await client.post(f"/api/projects/{pid}/plan", json={"async_run": False})
            assert r_plan.status_code == 200
            p_after_plan = r_plan.json()["project"]
            assert p_after_plan["target_lot"] == "C"

            outline_after = (await client.get(f"/api/projects/{pid}/outline")).json()
            assert not any("A标段报价表" in f["title"] for f in outline_after["deterministic_findings"])
            assert p_after_plan["response_doc"]["deterministic_count"] == len(outline_after["deterministic_findings"])

            # 2. Upload scoring table AFTER plan exists -> assistant message must include meta.offer_replan=True
            r_up_sc = await client.post(
                f"/api/projects/{pid}/scoring-table/upload",
                files={"file": ("独立评分表.xlsx", uploaded_scoring_bytes, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
            )
            assert r_up_sc.status_code == 200
            last_msg = r_up_sc.json()["project"]["messages"][-1]
            assert last_msg["meta"].get("offer_replan") is True

            # 3. Natural-language chat triggering action="update_plan" actually regenerates the plan!
            r_chat = await client.post(
                f"/api/projects/{pid}/chat",
                json={"message": "请按刚上传的评分表重新规划"},
            )
            assert r_chat.status_code == 200
            assert r_chat.json()["message"]["msg_type"] == "plan_card"
            assert r_chat.json()["project"]["scoring_plan"]["source"] == "uploaded_excel"

            # 4. Delete scoring table after uploaded_excel plan -> message also carries meta.offer_replan=True
            r_del_sc = await client.delete(f"/api/projects/{pid}/scoring-table")
            assert r_del_sc.status_code == 200
            del_msg = r_del_sc.json()["project"]["messages"][-1]
            assert del_msg["meta"].get("offer_replan") is True

            # 5. Recheck mode must re-score scored criteria that lost significant points (< 85%),
            #    while skipping already high-scoring (>= 85%) and healthy estimated benchmark items!
            seeded_plan = ScoringPlan(
                source="uploaded_excel",
                source_label="独立上传评分表",
                scoring_mode="weighted",
                total_max_score=100.0,
                technical_max_score=100.0,
                overall_dimensions=[
                    OverallScoringDimension(
                        dim_id="DIM-TECH", name="技术评分", dim_type="technical",
                        raw_max_score=100, weight=0.6, weighted_max_score=60, linked_table="technical",
                    ),
                    OverallScoringDimension(
                        dim_id="DIM-PRICE", name="报价评分", dim_type="price",
                        raw_max_score=100, weight=0.2, weighted_max_score=20, evaluable_from_bid=False,
                    ),
                    OverallScoringDimension(
                        dim_id="DIM-COMM", name="商务资信", dim_type="commercial",
                        raw_max_score=100, weight=0.2, weighted_max_score=20,
                    ),
                ],
                criteria=[
                    # Low partial score (30/60 = 50% < 85%) -> MUST re-score
                    ScoringCriterionItem(
                        criterion_id="SC-T01", order_index=0, table_type="technical", dimension_id="DIM-TECH",
                        dim_type="technical", title="风控引擎能力", max_score=60, score_status="scored", awarded_score=30.0,
                    ),
                    # High score (36/40 = 90% >= 85%) -> MUST NOT re-score
                    ScoringCriterionItem(
                        criterion_id="SC-T02", order_index=1, table_type="technical", dimension_id="DIM-TECH",
                        dim_type="technical", title="运维保障体系", max_score=40, score_status="scored", awarded_score=36.0,
                    ),
                    # Healthy benchmark estimated price (80/100) -> MUST NOT re-score
                    ScoringCriterionItem(
                        criterion_id="SC-O01", order_index=2, table_type="overall", dimension_id="DIM-PRICE",
                        dim_type="price", title="报价评分", max_score=100, score_status="estimated", awarded_score=80.0,
                    ),
                    # Failed criterion -> MUST re-score
                    ScoringCriterionItem(
                        criterion_id="SC-O02", order_index=3, table_type="overall", dimension_id="DIM-COMM",
                        dim_type="commercial", title="企业资质", max_score=50, score_status="failed", awarded_score=None,
                    ),
                    # Zero-score criterion -> MUST re-score
                    ScoringCriterionItem(
                        criterion_id="SC-O03", order_index=4, table_type="overall", dimension_id="DIM-COMM",
                        dim_type="commercial", title="同业案例", max_score=50, score_status="scored", awarded_score=0.0,
                    ),
                ],
            )
            save_scoring_plan(pid, seeded_plan)
            rechecked_cids.clear()

            await execute_inspection_workflow(pid, recheck_only=True)
            assert set(rechecked_cids) == {"SC-T01", "SC-O02", "SC-O03"}
            refreshed = (await client.get(f"/api/projects/{pid}")).json()["project"]
            by_cid = {c["criterion_id"]: c for c in refreshed["scoring_plan"]["criteria"]}
            assert by_cid["SC-T01"]["awarded_score"] == 54.0  # Updated from 30.0 -> 54.0!
            assert by_cid["SC-T02"]["awarded_score"] == 36.0  # Preserved untouched!
            assert by_cid["SC-O01"]["awarded_score"] == 80.0  # Preserved untouched!
            assert by_cid["SC-O02"]["awarded_score"] == 45.0  # Recovered from failed!
            assert by_cid["SC-O03"]["awarded_score"] == 45.0  # Recovered from 0.0!
            # Final weighted score: Tech (90/100*60=54) + Price (80/100*20=16) + Comm (90/100*20=18) = 88.0
            assert refreshed["report"]["scoring_summary"]["final_score"] == 88.0


def test_adversarial_template_duplicate_copy_scoring_sheet_names_and_ole10_edge_cases() -> None:
    """Verify duplicate-copy sibling guard, scoring-sheet exclusion/detection, and Ole10Native dotted/truncated fallback."""
    from backend.parsers.excel_parser import _is_valid_zip_bytes, _unwrap_ole10_native

    # 1. Duplicate response copy (embedded Excel + Word table of 硬件报价表) must NOT satisfy omitted 软件服务报价表
    t_xls = parse_excel_bytes(
        _make_xlsx_bytes(
            {
                "硬件报价表": [["序号", "名称", "数量", "单价", "合价"], [1, "服务器", "", "", ""]],
                "软件服务报价表": [["序号", "名称", "数量", "单价", "合价"], [1, "软件平台", "", "", ""]],
            }
        ),
        "报价模板.xlsx",
        section_id="sec_1",
        breadcrumb="报价模板",
    )
    t_ast = DocumentAST(
        doc_id="t_dup_copy", filename="t.docx", source_path="t.docx", file_type="docx", doc_role="tender",
        embedded_spreadsheets=[t_xls],
    )
    r_xls = parse_excel_bytes(
        _make_xlsx_bytes(
            {"硬件报价表": [["序号", "名称", "数量", "单价", "合价"], [1, "服务器", 2, 100, 200]]}
        ),
        "硬件报价表.xlsx",
        section_id="sec_1",
        breadcrumb="报价部分 > 硬件报价表",
    )
    r_tbl = TableBlock(
        table_id="tbl_hw_dup", section_id="sec_1", row_count=2, col_count=5,
        headers=["序号", "名称", "数量", "单价", "合价"],
        rows=[["序号", "名称", "数量", "单价", "合价"], ["1", "服务器", "2", "100", "200"]],
    )
    r_ast = DocumentAST(
        doc_id="r_dup_copy", filename="r.docx", source_path="r.docx", file_type="docx", doc_role="response",
        sections=[
            SectionNode(
                section_id="sec_1",
                title="硬件报价表",
                breadcrumb="报价部分 > 硬件报价表",
                tables=[r_tbl],
                embedded_spreadsheets=["xls_0001"],
            )
        ],
        embedded_spreadsheets=[r_xls],
    )
    comps_dup, _ = compare_embedded_excel_formats(t_ast, r_ast)
    by_sh = {c.tender_sheet_name: c for c in comps_dup}
    assert by_sh["硬件报价表"].status == "consistent"
    assert by_sh["软件服务报价表"].matched is False
    assert by_sh["软件服务报价表"].status == "missing"

    # 2. Scoring sheets named 报价评分标准 / 技术响应评分表 must NOT be misflagged as missing fill-in templates
    s_xls = parse_excel_bytes(
        _make_xlsx_bytes(
            {
                "报价评分标准": [["评审项目", "分值", "评分细则"], ["投标报价", 30, "低价基准法"]],
                "技术响应评分表": [["评审因素", "满分", "评分标准"], ["架构设计", 40, "架构合理"]],
            }
        ),
        "评分办法.xlsx",
        section_id="sec_2",
        breadcrumb="第二章 评标办法",
    )
    r_empty = DocumentAST(
        doc_id="r_empty2", filename="r.docx", source_path="r.docx", file_type="docx", doc_role="response"
    )
    t_s_ast = DocumentAST(
        doc_id="t_s_name", filename="t.docx", source_path="t.docx", file_type="docx", doc_role="tender",
        sections=[SectionNode(section_id="sec_2", title="评标办法", breadcrumb="第二章 评标办法", embedded_spreadsheets=["xls_0001"])],
        embedded_spreadsheets=[s_xls],
    )
    comps_s, _ = compare_embedded_excel_formats(t_s_ast, r_empty)
    assert comps_s == []

    # 3. Generic embedded scoring Excel using "分数" & "打分细则" co-located with a quotation template in 附件二
    quote_xls = parse_excel_bytes(
        _make_xlsx_bytes({"报价明细": [["序号", "名称", "数量", "单价", "合价"], [1, "平台", "", "", ""]]}),
        "报价表模板.xlsx",
        attachment_id="xls_q1",
        section_id="sec_att",
        breadcrumb="附件二",
    )
    score_gen_xls = parse_excel_bytes(
        _make_xlsx_bytes(
            {"Sheet1": [["序号", "评审因素", "分数", "打分细则"], [1, "架构设计", 60, "架构合理"], [2, "报价", 40, "低价优先"]]}
        ),
        "Microsoft_Excel_Worksheet1.xlsx",
        attachment_id="xls_s2",
        section_id="sec_att",
        breadcrumb="附件二",
    )
    t_mix_att = DocumentAST(
        doc_id="t_mix_att", filename="t.docx", source_path="t.docx", file_type="docx", doc_role="tender",
        sections=[
            SectionNode(
                section_id="sec_att",
                title="附件二",
                breadcrumb="附件二",
                embedded_spreadsheets=["xls_q1", "xls_s2"],
            )
        ],
        embedded_spreadsheets=[quote_xls, score_gen_xls],
    )
    fmt_mix, has_exp_mix, rows_mix = extract_tender_scoring_candidates(t_mix_att)
    assert has_exp_mix is True and len(rows_mix) == 2
    assert "Microsoft_Excel_Worksheet1.xlsx" in fmt_mix
    assert "报价表模板.xlsx" not in fmt_mix  # Non-scoring template not mislabeled as scoring Excel
    comps_mix_att, _ = compare_embedded_excel_formats(t_mix_att, r_empty)
    assert [c.tender_filename for c in comps_mix_att] == ["报价表模板.xlsx"]

    # 4. Ole10Native with dotted Chinese label ("附件1.报价表") + shifted small data_len must NOT return garbage
    valid_xlsx = _make_xlsx_bytes({"报价表": [["序号", "名称", "合价"], [1, "平台", 500]]})
    label_dot = "附件1.报价表".encode("utf-8") + b"\x00"
    temp_bogus = b"C:\\temp\\a\x00" + struct.pack("<I", 5) + b"GARBG"
    body_dot = (
        struct.pack("<H", 2)
        + label_dot
        + label_dot
        + struct.pack("<I", 0)
        + struct.pack("<I", 10)
        + temp_bogus
        + struct.pack("<I", len(valid_xlsx))
        + valid_xlsx
    )
    res_dot = _unwrap_ole10_native(struct.pack("<I", len(body_dot)) + body_dot)
    assert res_dot is not None
    assert res_dot[0] == "附件1.报价表" and _is_valid_zip_bytes(res_dot[1])

    # 5. Ole10Native with .xlsx label, truncated data_len=100, and stray PK\x03\x04 before real ZIP
    label_xlsx = "分项报价.xlsx".encode("utf-8") + b"\x00"
    body_trunc = (
        struct.pack("<H", 2)
        + label_xlsx
        + label_xlsx
        + struct.pack("<I", 0)
        + struct.pack("<I", 6)
        + b"tmp\x00\x00\x00"
        + struct.pack("<I", 100)  # Truncated length at exact offset!
        + b"PK\x03\x04" + b"\x00" * 120  # Stray fake PK header
        + struct.pack("<I", len(valid_xlsx))
        + valid_xlsx
        + b"\x00" * 32
    )
    res_trunc = _unwrap_ole10_native(struct.pack("<I", len(body_trunc)) + body_trunc)
    assert res_trunc is not None
    assert res_trunc[0] == "分项报价.xlsx" and res_trunc[1] == valid_xlsx


@pytest.mark.asyncio
async def test_adversarial_scoring_rubrics_unmerged_weights_zonghe_and_low_estimated_recheck(
    tmp_path: Path,
) -> None:
    """Verify rubric point-scale preservation, 综合评分表, generic Sheet3 isolation, unmerged/partial weights, lot precedence, and low-estimated recheck."""
    from backend.agents.scoring_engine import (
        _build_plan_from_det_rows,
        _build_plan_from_uploaded_workbook_fallback,
        _extract_rows_from_table_grid,
    )
    from backend.agents.worker_engine import execute_inspection_workflow
    from backend.db import save_scoring_plan

    dummy_tender = DocumentAST(
        doc_id="t0", filename="t.docx", source_path="t.docx", file_type="docx", doc_role="tender"
    )

    # 1. Single-sheet already-weighted sub-criteria (35/35%, 25/25%, 20/20%, 20/20%) keep rubric point scale!
    g_3a = [
        ["一级指标", "二级指标", "分值", "权重", "评分细则"],
        ["技术方案", "架构设计", "35", "35%", "详细完整得30-35分"],
        ["技术方案", "实施方案", "25", "25%", "计划清晰得20-25分"],
        ["商务资信", "案例资质", "20", "20%", "资质完整得20分"],
        ["报价评分", "投标报价", "20", "20%", "低价优先得20分"],
    ]
    p_3a = _build_plan_from_det_rows(_extract_rows_from_table_grid(g_3a[0], g_3a, 0, "单表"), "uploaded_excel", "3a")
    assert p_3a.total_max_score == 100.0
    assert [(c.title, c.max_score) for c in p_3a.criteria] == [
        ("架构设计", 35.0),
        ("实施方案", 25.0),
        ("案例资质", 20.0),
        ("投标报价", 20.0),
    ]

    # 2. Multi-sheet Excel with "综合评分表" (no "总", direct points) + "技术评分表" must total 100 (NOT 160!)
    wb_zh = _make_xlsx_bytes(
        {
            "综合评分表": [
                ["评分维度", "分值", "说明"],
                ["技术评分", 60, "详见技术评分表"],
                ["商务评分", 15, "资质案例"],
                ["报价评分", 25, "低价优先"],
            ],
            "技术评分表": [
                ["一级指标", "二级指标", "分值", "评分细则"],
                ["架构", "架构设计", 35, "合理"],
                ["实施", "实施方案", 25, "详实"],
            ],
        }
    )
    p_zh = _build_plan_from_uploaded_workbook_fallback(parse_excel_bytes(wb_zh, "综合.xlsx"), dummy_tender)
    assert p_zh.total_max_score == 100.0
    assert [d.weighted_max_score for d in p_zh.overall_dimensions] == [60.0, 15.0, 25.0]

    # 3. 3-sheet workbook where Sheet3 has majority commercial + 1 售后维保承诺 must NOT pollute DIM-TECH!
    wb_s3 = _make_xlsx_bytes(
        {
            "总评分表": [
                ["评分维度", "权重", "原始满分", "说明"],
                ["技术评分", "60%", 100, "详见技术评分表"],
                ["商务评分", "20%", 100, "详见商务评分表"],
                ["报价评分", "20%", 100, "低价优先"],
            ],
            "技术评分表": [
                ["一级指标", "二级指标", "分值", "评分细则"],
                ["架构", "系统架构", 60, "合理"],
                ["功能", "功能响应", 40, "完整"],
            ],
            "Sheet3": [
                ["一级指标", "二级指标", "分值", "评分细则"],
                ["资质", "企业资质", 40, "ISO证书"],
                ["服务", "售后维保承诺", 30, "三年维保"],
                ["业绩", "同类案例", 30, "银行合同"],
            ],
        }
    )
    p_s3 = _build_plan_from_uploaded_workbook_fallback(parse_excel_bytes(wb_s3, "三表泛化.xlsx"), dummy_tender)
    assert p_s3.total_max_score == 100.0
    d_tech = next(d for d in p_s3.overall_dimensions if d.dim_type == "technical")
    d_comm = next(d for d in p_s3.overall_dimensions if d.dim_type == "commercial")
    assert d_tech.raw_max_score == 100.0 and d_tech.weight == 0.6 and d_tech.weighted_max_score == 60.0
    assert d_comm.raw_max_score == 100.0 and d_comm.weight == 0.2 and d_comm.weighted_max_score == 20.0
    assert [c.title for c in p_s3.criteria if c.dimension_id == d_tech.dim_id] == ["系统架构", "功能响应"]

    # 4. Unmerged single-sheet weighted table (blank continuation cells) & partial merged weights (80% excerpt)
    g_unmerged = [
        ["一级指标", "权重", "二级指标", "分值", "评分细则"],
        ["技术评分", "50%", "系统架构", "60", "架构合理"],
        ["", "", "实施计划", "40", "计划详实"],
        ["报价评分", "30%", "投标报价", "100", "基准价"],
        ["商务评分", "20%", "资质业绩", "100", "资质案例"],
    ]
    p_unm = _build_plan_from_det_rows(
        _extract_rows_from_table_grid(g_unmerged[0], g_unmerged, 0, "单表"), "tender_extracted", "unm"
    )
    assert p_unm.scoring_mode == "weighted" and p_unm.total_max_score == 100.0
    dt_unm = next(d for d in p_unm.overall_dimensions if d.dim_type == "technical")
    assert dt_unm.raw_max_score == 100.0 and dt_unm.weight == 0.5 and dt_unm.weighted_max_score == 50.0

    g_partial_merged = [
        ["一级指标", "权重", "二级指标", "分值", "评分细则"],
        ["技术评分", "50%", "系统架构", "60", "架构合理"],
        ["技术评分", "50%", "实施计划", "40", "计划详实"],
        ["报价评分", "30%", "投标报价", "100", "基准价"],
    ]
    p_pm = _build_plan_from_det_rows(
        _extract_rows_from_table_grid(g_partial_merged[0], g_partial_merged, 0, "节选"), "tender_extracted", "pm"
    )
    assert p_pm.scoring_mode == "weighted" and p_pm.total_max_score == 80.0

    # 5. Low-scoring estimated criterion (< 65%) IS re-scored in recheck_only while healthy 80% estimated is skipped
    init_db()
    tender_path = tmp_path / "recheck_est_t.docx"
    td = docx.Document()
    td.add_heading("第一章 采购需求", level=1)
    td.add_paragraph("需提供完整 POC 演示方案与报价。")
    td.save(tender_path)
    resp_path = tmp_path / "recheck_est_r.docx"
    rd = docx.Document()
    rd.add_heading("一、POC 演示方案", level=1)
    rd.add_paragraph("我方已补全完整现场 POC 环境、测试用例与演示脚本。")
    rd.save(resp_path)

    seen_cids: list[str] = []

    async def mock_recheck_chat(project_id: str, role: str, system_prompt: str, user_prompt: str, **kwargs: Any):
        if role == "text_worker" and "模拟评标专家" in system_prompt:
            m = re.search(r"【评分项编号】:\s*(\S+)", user_prompt)
            if m:
                seen_cids.append(m.group(1))
            return (
                {
                    "score_status": "estimated",
                    "awarded_score": 85.0,
                    "score_tier": "准备充分",
                    "matched_section_ids": ["sec_0001"],
                    "tender_evidence": "POC",
                    "response_evidence": "完整POC方案",
                    "rationale": "已补全POC方案",
                    "improvement_tip": "",
                },
                "mock-text",
                40,
            )
        return (
            {
                "overall_verdict": "ready",
                "verdict_label": "良好",
                "readiness_score": 90,
                "executive_summary": "完成",
                "key_risks": [],
                "priority_actions": [],
            },
            "mock-report",
            40,
        )

    with (
        patch("backend.llm.gateway.LLM_GATEWAY.has_configured_key", return_value=True),
        patch("backend.llm.gateway.LLM_GATEWAY.chat_json", new=AsyncMock(side_effect=mock_recheck_chat)),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            pid = (await client.post("/api/projects", json={"name": "复检估算测试"})).json()["project"]["id"]
            await client.post(
                f"/api/projects/{pid}/documents/upload",
                data={"doc_role": "tender"},
                files={"file": (tender_path.name, tender_path.read_bytes(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
            )
            await client.post(
                f"/api/projects/{pid}/documents/upload",
                data={"doc_role": "response"},
                files={"file": (resp_path.name, resp_path.read_bytes(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
            )
            plan_est = ScoringPlan(
                source="industry_convention",
                source_label="行业惯例构建",
                scoring_mode="weighted",
                total_max_score=100.0,
                technical_max_score=0.0,
                overall_dimensions=[
                    OverallScoringDimension(dim_id="D-P", name="报价", dim_type="price", raw_max_score=100, weight=0.6, weighted_max_score=60),
                    OverallScoringDimension(dim_id="D-POC", name="POC", dim_type="poc", raw_max_score=100, weight=0.4, weighted_max_score=40),
                ],
                criteria=[
                    ScoringCriterionItem(criterion_id="SC-P1", order_index=0, table_type="overall", dimension_id="D-P", dim_type="price", title="报价", max_score=100, score_status="estimated", awarded_score=80.0),
                    ScoringCriterionItem(criterion_id="SC-POC1", order_index=1, table_type="overall", dimension_id="D-POC", dim_type="poc", title="POC演示", max_score=100, score_status="estimated", awarded_score=40.0),
                ],
            )
            save_scoring_plan(pid, plan_est)
            await execute_inspection_workflow(pid, recheck_only=True)
            assert seen_cids == ["SC-POC1"]
            proj_after = (await client.get(f"/api/projects/{pid}")).json()["project"]
            by_cid = {c["criterion_id"]: c for c in proj_after["scoring_plan"]["criteria"]}
            assert by_cid["SC-P1"]["awarded_score"] == 80.0
            assert by_cid["SC-POC1"]["awarded_score"] == 85.0

            # 6. Locked proj.target_lot must take precedence over stale response_ast.metadata["target_lot"] on replan
            from backend.db import update_project_fields

            resp_a_path = tmp_path / "A标段_bid.docx"
            ra = docx.Document()
            ra.add_paragraph("分标号：A")
            ra.add_heading("一、方案", level=1)
            ra.add_paragraph("方案正文。")
            ra.save(resp_a_path)
            await client.post(
                f"/api/projects/{pid}/documents/upload",
                data={"doc_role": "response"},
                files={"file": (resp_a_path.name, resp_a_path.read_bytes(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
            )
            update_project_fields(pid, target_lot="C")
            seen_planner_prompts: list[str] = []

            async def mock_lot_plan(project_id: str, role: str, system_prompt: str, user_prompt: str, **kwargs: Any):
                if role == "master" and "首席核查总控专家" in system_prompt:
                    seen_planner_prompts.append(user_prompt)
                    return ({"target_lot": "", "plan_intro": "完成", "items": []}, "mock-master", 30)
                return ({}, "mock-master", 10)

            with patch("backend.llm.gateway.LLM_GATEWAY.chat_json", new=AsyncMock(side_effect=mock_lot_plan)):
                r_replan = await client.post(f"/api/projects/{pid}/plan", json={"async_run": False})
                assert r_replan.status_code == 200
                assert r_replan.json()["project"]["target_lot"] == "C"
                assert seen_planner_prompts and "我方所投标段：C" in seen_planner_prompts[0]
