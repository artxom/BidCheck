"""Synthetic regression tests for document parsing (DOCX/PDF) and BM25F evidence retrieval accuracy.

All fixtures are generated on the fly with python-docx / zipfile / PyMuPDF (no real bid files).
"""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

import docx
import pymupdf as fitz
from lxml import etree
from PIL import Image

from backend.parsers.docx_parser import parse_docx
from backend.parsers.indexer import (
    SectionRetriever,
    _tokenize_cn,
    build_lot_excluded_section_ids,
    build_tender_digest,
    extract_document_metadata,
    extract_mandatory_clauses,
    run_deterministic_scanners,
)
from backend.parsers.models import (
    CURRENT_AST_VERSION,
    DocumentAST,
    EmbeddedSpreadsheet,
    EmbeddedSpreadsheetSheet,
    SectionNode,
    TableBlock,
)
from backend.parsers.pdf_parser import parse_pdf

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
WP_NS = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"
MC_NS = "http://schemas.openxmlformats.org/markup-compatibility/2006"
WPS_NS = "http://schemas.microsoft.com/office/word/2010/wordprocessingShape"
V_NS = "urn:schemas-microsoft-com:vml"
REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"


def _make_png_bytes(w: int = 160, h: int = 120, color: tuple[int, int, int] = (40, 120, 200)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="PNG")
    return buf.getvalue()


def _patch_docx_zip(
    src: Path,
    dst: Path,
    *,
    document_xml: bytes | None = None,
    extra_files: dict[str, bytes] | None = None,
    styles_patch: bytes | None = None,
    rels_extra: list[tuple[str, str, str]] | None = None,
) -> Path:
    """Create a modified copy of a python-docx archive with custom OOXML parts."""
    with zipfile.ZipFile(src, "r") as zin:
        entries = {info.filename: zin.read(info.filename) for info in zin.infolist()}

    if document_xml is not None:
        entries["word/document.xml"] = document_xml
    if styles_patch is not None:
        entries["word/styles.xml"] = styles_patch
    if extra_files:
        entries.update(extra_files)
    if rels_extra:
        rels_path = "word/_rels/document.xml.rels"
        rels_root = etree.fromstring(entries[rels_path])
        for rid, rtype, target in rels_extra:
            el = etree.SubElement(rels_root, f"{{{REL_NS}}}Relationship")
            el.set("Id", rid)
            el.set("Type", rtype)
            el.set("Target", target)
        entries[rels_path] = etree.tostring(rels_root, xml_declaration=True, encoding="UTF-8", standalone=True)

    with zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as zout:
        for name, data in entries.items():
            zout.writestr(name, data)
    return dst


def test_docx_automatic_numbering_and_clause_restoration(tmp_path: Path) -> None:
    """word/numbering.xml labels must be restored on body clauses, table cells, and unstyled headings,
    while styled headings keep clean titles plus ``number_label``."""
    base = tmp_path / "base.docx"
    d = docx.Document()
    d.add_heading("第三章 采购需求", level=1)
    d.save(base)

    numbering_xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
    <w:numbering xmlns:w="{W_NS}">
      <w:abstractNum w:abstractNumId="1">
        <w:lvl w:ilvl="0">
          <w:start w:val="1"/>
          <w:numFmt w:val="chineseCounting"/>
          <w:lvlText w:val="%1、"/>
        </w:lvl>
        <w:lvl w:ilvl="1">
          <w:start w:val="1"/>
          <w:numFmt w:val="decimal"/>
          <w:lvlText w:val="（%2）"/>
        </w:lvl>
      </w:abstractNum>
      <w:abstractNum w:abstractNumId="2">
        <w:lvl w:ilvl="0">
          <w:start w:val="1"/>
          <w:numFmt w:val="decimal"/>
          <w:lvlText w:val="%1."/>
        </w:lvl>
        <w:lvl w:ilvl="1">
          <w:start w:val="1"/>
          <w:numFmt w:val="decimal"/>
          <w:lvlText w:val="%1.%2"/>
        </w:lvl>
      </w:abstractNum>
      <w:abstractNum w:abstractNumId="3">
        <w:lvl w:ilvl="0">
          <w:start w:val="1"/>
          <w:numFmt w:val="bullet"/>
          <w:lvlText w:val="\uf0b7"/>
        </w:lvl>
      </w:abstractNum>
      <w:num w:numId="10">
        <w:abstractNumId w:val="1"/>
        <w:lvlOverride w:ilvl="0"><w:startOverride w:val="6"/></w:lvlOverride>
      </w:num>
      <w:num w:numId="11"><w:abstractNumId w:val="2"/></w:num>
      <w:num w:numId="12"><w:abstractNumId w:val="3"/></w:num>
    </w:numbering>""".encode("utf-8")

    doc_xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
    <w:document xmlns:w="{W_NS}">
      <w:body>
        <w:p>
          <w:pPr><w:pStyle w:val="Heading1"/></w:pPr>
          <w:r><w:t>第三章 采购需求</w:t></w:r>
        </w:p>
        <w:p>
          <w:pPr><w:pStyle w:val="Heading2"/><w:numPr><w:ilvl w:val="0"/><w:numId w:val="10"/></w:numPr></w:pPr>
          <w:r><w:t>非功能需求</w:t></w:r>
        </w:p>
        <w:p>
          <w:pPr><w:numPr><w:ilvl w:val="1"/><w:numId w:val="10"/></w:numPr></w:pPr>
          <w:r><w:t>系统响应时间不超过2秒。</w:t></w:r>
        </w:p>
        <w:p>
          <w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="11"/></w:numPr></w:pPr>
          <w:r><w:t>支持国产化信创环境部署。</w:t></w:r>
        </w:p>
        <w:p>
          <w:pPr><w:numPr><w:ilvl w:val="1"/><w:numId w:val="11"/></w:numPr></w:pPr>
          <w:r><w:t>兼容麒麟操作系统与达梦数据库。</w:t></w:r>
        </w:p>
        <w:p>
          <w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="12"/></w:numPr></w:pPr>
          <w:r><w:t>普通项目符号不应出现私用区乱码</w:t></w:r>
        </w:p>
        <w:p>
          <w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="10"/></w:numPr></w:pPr>
          <w:r><w:t>项目实施要求</w:t></w:r>
        </w:p>
        <w:tbl>
          <w:tr>
            <w:tc><w:p><w:r><w:t>条款</w:t></w:r></w:p></w:tc>
            <w:tc><w:p><w:r><w:t>内容</w:t></w:r></w:p></w:tc>
          </w:tr>
          <w:tr>
            <w:tc><w:p><w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="11"/></w:numPr></w:pPr><w:r><w:t>实施周期要求</w:t></w:r></w:p></w:tc>
            <w:tc><w:p><w:r><w:t>6个月内上线</w:t></w:r></w:p></w:tc>
          </w:tr>
        </w:tbl>
      </w:body>
    </w:document>""".encode("utf-8")

    out = _patch_docx_zip(
        base,
        tmp_path / "numbered.docx",
        document_xml=doc_xml,
        extra_files={"word/numbering.xml": numbering_xml},
    )
    ast = parse_docx(out, "tender", "t_num")

    nf = next(s for s in ast.sections if s.title == "非功能需求")
    assert nf.number_label == "六、"
    assert nf.level == 2
    assert any(p.startswith("（1）系统响应时间") for p in nf.paragraphs)
    assert any(p.startswith("1. 支持国产化") for p in nf.paragraphs)
    assert any(p.startswith("1.1 兼容麒麟") for p in nf.paragraphs)
    # Bullet PUA glyph must not leak into paragraph text
    bullet_p = next(p for p in nf.paragraphs if "普通项目符号" in p)
    assert "\uf0b7" not in bullet_p

    # Unstyled paragraph with auto-number "七、" must be promoted to a Level 2 section
    impl = next(s for s in ast.sections if "项目实施要求" in s.title)
    assert impl.title == "七、项目实施要求"
    assert impl.level == 2
    # Table cell numbering also restored ("2. 实施周期要求")
    assert impl.tables and impl.tables[0].rows[1][0].startswith("2. 实施周期要求")


def test_docx_toc_style_does_not_drop_body_text_or_images(tmp_path: Path) -> None:
    """Body paragraphs and pasted image paragraphs carrying a TOC/目录 style after the TOC must NOT be dropped."""
    base = tmp_path / "base_toc.docx"
    d = docx.Document()
    d.add_paragraph("placeholder")
    d.save(base)

    styles_xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
    <w:styles xmlns:w="{W_NS}">
      <w:style w:type="paragraph" w:styleId="Heading1">
        <w:name w:val="heading 1"/><w:pPr><w:outlineLvl w:val="0"/></w:pPr>
      </w:style>
      <w:style w:type="paragraph" w:styleId="Heading2">
        <w:name w:val="heading 2"/><w:pPr><w:outlineLvl w:val="1"/></w:pPr>
      </w:style>
      <w:style w:type="paragraph" w:styleId="TocStyle21">
        <w:name w:val="目录 21"/>
      </w:style>
    </w:styles>""".encode("utf-8")

    doc_xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
    <w:document xmlns:w="{W_NS}" xmlns:r="{R_NS}" xmlns:a="{A_NS}" xmlns:wp="{WP_NS}">
      <w:body>
        <w:p><w:r><w:t>目录</w:t></w:r></w:p>
        <w:p>
          <w:pPr><w:pStyle w:val="TocStyle21"/></w:pPr>
          <w:r><w:instrText> PAGEREF _Toc100 \\h </w:instrText></w:r>
          <w:r><w:t>信用声明函</w:t><w:tab/><w:t>3</w:t></w:r>
        </w:p>
        <w:p>
          <w:pPr><w:pStyle w:val="Heading1"/></w:pPr>
          <w:bookmarkStart w:id="1" w:name="_Toc100"/>
          <w:r><w:t>信用声明函</w:t></w:r>
        </w:p>
        <w:p>
          <w:pPr><w:pStyle w:val="Heading2"/></w:pPr>
          <w:r><w:t>失信被执行人</w:t></w:r>
        </w:p>
        <w:p>
          <w:pPr><w:pStyle w:val="TocStyle21"/></w:pPr>
          <w:r>
            <w:drawing>
              <wp:inline>
                <wp:extent cx="1905000" cy="1428750"/>
                <a:graphic><a:graphicData><a:blip r:embed="rIdImg1"/></a:graphicData></a:graphic>
              </wp:inline>
            </w:drawing>
          </w:r>
        </w:p>
        <w:p>
          <w:pPr><w:pStyle w:val="TocStyle21"/></w:pPr>
          <w:r><w:t>（6）智能问答：支持风险智能问答，覆盖历史风险报告。</w:t></w:r>
        </w:p>
        <w:p>
          <w:pPr><w:pStyle w:val="TocStyle21"/></w:pPr>
          <w:r><w:t>系统并发数不低于 2000</w:t></w:r>
        </w:p>
        <w:p>
          <w:pPr><w:pStyle w:val="TocStyle21"/></w:pPr>
          <w:r><w:t>详见附件 1</w:t></w:r>
        </w:p>
      </w:body>
    </w:document>""".encode("utf-8")

    out = _patch_docx_zip(
        base,
        tmp_path / "toc_style_guard.docx",
        document_xml=doc_xml,
        styles_patch=styles_xml,
        extra_files={"word/media/shot1.png": _make_png_bytes()},
        rels_extra=[
            ("rIdImg1", "http://schemas.openxmlformats.org/officeDocument/2006/relationships/image", "media/shot1.png")
        ],
    )
    ast = parse_docx(out, "response", "r_toc")
    extract_document_metadata(ast)
    findings = run_deterministic_scanners(ast)

    sec = next(s for s in ast.sections if s.title == "失信被执行人")
    assert len(sec.media_ids) == 1, "Image on TOC-styled paragraph must be preserved"
    assert any("智能问答" in p for p in sec.paragraphs), "Body text on TOC-styled paragraph must be preserved"
    assert any("系统并发数不低于 2000" in p for p in sec.paragraphs), "Space + trailing digits must NOT be dropped"
    assert any("详见附件 1" in p for p in sec.paragraphs), "Space + trailing attachment number must NOT be dropped"
    assert not any(f.rule_type == "empty_section" and "失信被执行人" in f.title for f in findings)


def test_docx_textboxes_tracked_changes_sdt_and_headers_footers(tmp_path: Path) -> None:
    """Verify tracked deletions are skipped, mc:Fallback text/images are not duplicated, VML textboxes/images
    and w:sdt wrappers are extracted, and headers/footers filter pure page numbers & catch wrong buyers."""
    base = tmp_path / "base_tbx.docx"
    d = docx.Document()
    d.add_paragraph("init")
    d.save(base)

    header_xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
    <w:hdr xmlns:w="{W_NS}">
      <w:p><w:r><w:t>某错误银行项目投标文件</w:t></w:r></w:p>
      <w:p><w:r><w:t>星辰信息科技有限公司</w:t></w:r></w:p>
      <w:p><w:r><w:t>智能客服中心项目响应文件</w:t></w:r></w:p>
      <w:p><w:r><w:t>总行数据中心建设项目技术方案</w:t></w:r></w:p>
      <w:p><w:r><w:t>数字化整体布局方案</w:t></w:r></w:p>
      <w:p><w:r><w:t>本公司技术响应文件</w:t></w:r></w:p>
      <w:p><w:r><w:t>第 1 页 共 10 页</w:t></w:r></w:p>
    </w:hdr>""".encode("utf-8")

    doc_xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
    <w:document xmlns:w="{W_NS}" xmlns:r="{R_NS}" xmlns:a="{A_NS}" xmlns:wp="{WP_NS}"
                xmlns:mc="{MC_NS}" xmlns:wps="{WPS_NS}" xmlns:v="{V_NS}">
      <w:body>
        <w:p><w:r><w:t>采购项目名称：南宁数字银行智能风控项目</w:t></w:r></w:p>
        <w:p><w:r><w:t>竞标人单位全称：星辰信息科技有限公司</w:t></w:r></w:p>
        <w:sdt>
          <w:sdtContent>
            <w:p>
              <w:pPr><w:pStyle w:val="Heading1"/></w:pPr>
              <w:r><w:t>技术方案</w:t></w:r>
            </w:p>
            <w:p>
              <w:r><w:t>本项目采用</w:t></w:r>
              <w:del w:id="1"><w:r><w:delText>已废弃架构</w:delText></w:r></w:del>
              <w:ins w:id="2"><w:r><w:t>云原生微服务架构</w:t></w:r></w:ins>
            </w:p>
            <w:p>
              <w:r>
                <mc:AlternateContent>
                  <mc:Choice Requires="wps">
                    <w:drawing>
                      <wp:inline>
                        <wp:extent cx="952500" cy="952500"/>
                        <a:graphic><a:graphicData>
                          <a:blip r:embed="rIdPic1"/>
                          <wps:txbx><w:txbxContent><w:p><w:r><w:t>文本框唯一声明内容</w:t></w:r></w:p></w:txbxContent></wps:txbx>
                        </a:graphicData></a:graphic>
                      </wp:inline>
                    </w:drawing>
                  </mc:Choice>
                  <mc:Fallback>
                    <w:pict>
                      <v:shape style="width:100pt;height:100pt">
                        <v:imagedata r:id="rIdPic1"/>
                        <v:textbox><w:txbxContent><w:p><w:r><w:t>文本框唯一声明内容</w:t></w:r></w:p></w:txbxContent></v:textbox>
                      </v:shape>
                    </w:pict>
                  </mc:Fallback>
                </mc:AlternateContent>
              </w:r>
            </w:p>
            <w:p>
              <w:r>
                <w:pict>
                  <v:shape style="width:120pt;height:90pt">
                    <v:imagedata r:id="rIdVml2"/>
                  </v:shape>
                </w:pict>
              </w:r>
            </w:p>
          </w:sdtContent>
        </w:sdt>
      </w:body>
    </w:document>""".encode("utf-8")

    out = _patch_docx_zip(
        base,
        tmp_path / "tbx_tracked.docx",
        document_xml=doc_xml,
        extra_files={
            "word/header1.xml": header_xml,
            "word/media/pic1.png": _make_png_bytes(),
            "word/media/vml2.png": _make_png_bytes(color=(180, 60, 60)),
        },
        rels_extra=[
            ("rIdPic1", "http://schemas.openxmlformats.org/officeDocument/2006/relationships/image", "media/pic1.png"),
            ("rIdVml2", "http://schemas.openxmlformats.org/officeDocument/2006/relationships/image", "media/vml2.png"),
        ],
    )
    ast = parse_docx(out, "response", "r_tbx")
    extract_document_metadata(ast)
    findings = run_deterministic_scanners(ast)

    # Pure page-number footer filtered out; real header kept
    assert all("第 1 页" not in hf for hf in ast.headers_footers)
    assert "某错误银行项目投标文件" in ast.headers_footers
    # Wrong buyer in header flagged as fatal; bidder name & ordinary non-org phrases NOT flagged
    wrong_buyer_findings = [f for f in findings if f.rule_type == "wrong_entity_or_lot"]
    assert any("某错误银行" in f.title for f in wrong_buyer_findings)
    assert len(wrong_buyer_findings) == 1, f"Unexpected false-positive header alerts: {wrong_buyer_findings}"

    sec = next(s for s in ast.sections if s.title == "技术方案")
    joined = "\n".join(sec.paragraphs)
    assert "云原生微服务架构" in joined
    assert "已废弃架构" not in joined
    assert joined.count("文本框唯一声明内容") == 1
    # 1 from mc:Choice DrawingML (mc:Fallback skipped) + 1 standalone VML picture = 2 total
    assert len(sec.media_ids) == 2


def test_docx_nested_tables_and_merged_cells(tmp_path: Path) -> None:
    """Verify horizontal gridSpan + vertical vMerge propagation, nested table row preservation,
    compact non-repeating markdown without premature truncation, and accurate empty-cell alerts."""
    base = tmp_path / "base_tbl.docx"
    d = docx.Document()
    d.add_paragraph("init")
    d.save(base)

    doc_xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
    <w:document xmlns:w="{W_NS}">
      <w:body>
        <w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>磋商报价表</w:t></w:r></w:p>
        <w:tbl>
          <w:tr>
            <w:tc><w:p><w:r><w:t>大类</w:t></w:r></w:p></w:tc>
            <w:tc><w:tcPr><w:gridSpan w:val="2"/></w:tcPr><w:p><w:r><w:t>分项名称</w:t></w:r></w:p></w:tc>
            <w:tc><w:p><w:r><w:t>报价(元)</w:t></w:r></w:p></w:tc>
          </w:tr>
          <w:tr>
            <w:tc><w:tcPr><w:vMerge w:val="restart"/></w:tcPr><w:p><w:r><w:t>软件建设</w:t></w:r></w:p></w:tc>
            <w:tc><w:tcPr><w:gridSpan w:val="2"/><w:vMerge w:val="restart"/></w:tcPr><w:p><w:r><w:t>核心引擎模块</w:t></w:r></w:p></w:tc>
            <w:tc><w:p><w:r><w:t>500000</w:t></w:r></w:p></w:tc>
          </w:tr>
          <w:tr>
            <w:tc><w:tcPr><w:vMerge/></w:tcPr><w:p/></w:tc>
            <w:tc><w:tcPr><w:gridSpan w:val="2"/><w:vMerge/></w:tcPr><w:p/></w:tc>
            <w:tc><w:p/></w:tc>
          </w:tr>
          <w:tr>
            <w:tc>
              <w:tcPr><w:gridSpan w:val="4"/></w:tcPr>
              <w:p><w:r><w:t>五年维保明细</w:t></w:r></w:p>
              <w:tbl>
                <w:tr><w:tc><w:p><w:r><w:t>第1年</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>免费</w:t></w:r></w:p></w:tc></w:tr>
                <w:tr><w:tc><w:p><w:r><w:t>第2年</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>8%×合同额</w:t></w:r></w:p></w:tc></w:tr>
                <w:tr><w:tc><w:p><w:r><w:t>第3年</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>8%×合同额</w:t></w:r></w:p></w:tc></w:tr>
                <w:tr><w:tc><w:p><w:r><w:t>第4年</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>9%×合同额</w:t></w:r></w:p></w:tc></w:tr>
                <w:tr><w:tc><w:p><w:r><w:t>第5年</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>10%×合同额</w:t></w:r></w:p></w:tc></w:tr>
              </w:tbl>
            </w:tc>
          </w:tr>
          <w:tr>
            <w:tc><w:p><w:r><w:t>合计</w:t></w:r></w:p></w:tc>
            <w:tc><w:p/></w:tc>
            <w:tc><w:p/></w:tc>
            <w:tc><w:p><w:r><w:t>500000</w:t></w:r></w:p></w:tc>
          </w:tr>
        </w:tbl>
      </w:body>
    </w:document>""".encode("utf-8")

    out = _patch_docx_zip(base, tmp_path / "nested_tbl.docx", document_xml=doc_xml)
    ast = parse_docx(out, "response", "r_tbl")
    tb = ast.sections[1].tables[0]

    assert tb.col_count == 4
    # vMerge + gridSpan propagated across ALL spanned columns in rows
    assert tb.rows[2][0] == "软件建设"
    assert tb.rows[2][1] == "核心引擎模块"
    assert tb.rows[2][2] == "核心引擎模块"
    assert tb.rows[2][3] == ""
    # Nested table preserves all 5 years and row separators, and does not repeat 4x in markdown
    assert "第1年" in tb.markdown and "第5年" in tb.markdown
    assert tb.markdown.count("五年维保明细") == 1
    assert "；" in tb.rows[3][0]
    # Empty cell alert flags row 3 col 4 ("报价(元)"), skips filled summary row "合计"
    assert len(tb.empty_cells) == 1
    assert tb.empty_cells[0].row_idx == 3 and tb.empty_cells[0].col_header == "报价(元)"


def test_docx_page_anchoring_stale_bookmarks_repeated_titles_and_interpolation(tmp_path: Path) -> None:
    """Verify stale TOC bookmarks on mismatched paragraphs are ignored, repeated section titles
    never jump backwards, and paragraph-level page anchoring pinpoints exact pages."""
    base = tmp_path / "base_pg.docx"
    d = docx.Document()
    d.add_paragraph("init")
    d.save(base)

    doc_xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
    <w:document xmlns:w="{W_NS}">
      <w:body>
        <w:p><w:r><w:t>目录</w:t></w:r></w:p>
        <w:p>
          <w:r><w:instrText> HYPERLINK \\l "_Toc1" </w:instrText><w:instrText> PAGEREF _Toc1 \\h </w:instrText></w:r>
          <w:r><w:t>第一章 项目概况</w:t><w:tab/><w:t>2</w:t></w:r>
        </w:p>
        <w:p>
          <w:r><w:instrText> HYPERLINK \\l "_Toc2" </w:instrText><w:instrText> PAGEREF _Toc2 \\h </w:instrText></w:r>
          <w:r><w:t>社保缴纳证明</w:t><w:tab/><w:t>5</w:t></w:r>
        </w:p>
        <w:p>
          <w:r><w:instrText> HYPERLINK \\l "_Toc3" </w:instrText><w:instrText> PAGEREF _Toc3 \\h </w:instrText></w:r>
          <w:r><w:t>第二章 团队简历</w:t><w:tab/><w:t>10</w:t></w:r>
        </w:p>
        <w:p>
          <w:pPr><w:pStyle w:val="Heading1"/><w:pageBreakBefore/></w:pPr>
          <w:bookmarkStart w:id="1" w:name="_Toc1"/>
          <w:r><w:t>第一章 项目概况</w:t></w:r>
        </w:p>
        <w:p>
          <w:bookmarkStart w:id="99" w:name="_Toc3"/>
          <w:r><w:t>这是一段被误贴了旧书签的普通正文</w:t></w:r>
        </w:p>
        <w:p><w:r><w:br w:type="page"/><w:t>分页后段落，包含待补充占位符</w:t></w:r></w:p>
        <w:p>
          <w:pPr><w:pStyle w:val="Heading2"/><w:pageBreakBefore/></w:pPr>
          <w:r><w:t>社保缴纳证明</w:t></w:r>
        </w:p>
        <w:p><w:r><w:t>公司社保证明正文</w:t></w:r></w:p>
        <w:p>
          <w:pPr><w:pStyle w:val="Heading1"/><w:pageBreakBefore/></w:pPr>
          <w:r><w:t>第二章 团队简历</w:t></w:r>
        </w:p>
        <w:p><w:r><w:t>成员一：张三</w:t></w:r></w:p>
        <w:p>
          <w:pPr><w:pStyle w:val="Heading2"/><w:pageBreakBefore/></w:pPr>
          <w:r><w:t>社保缴纳证明</w:t></w:r>
        </w:p>
        <w:p><w:r><w:t>张三个人社保记录</w:t></w:r></w:p>
      </w:body>
    </w:document>""".encode("utf-8")

    app_xml = b"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
    <Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties">
      <Pages>14</Pages>
    </Properties>"""

    out = _patch_docx_zip(
        base,
        tmp_path / "page_anchors.docx",
        document_xml=doc_xml,
        extra_files={"docProps/app.xml": app_xml},
    )
    ast = parse_docx(out, "response", "r_pg")
    extract_document_metadata(ast)
    findings = run_deterministic_scanners(ast)

    ch1 = next(s for s in ast.sections if s.title == "第一章 项目概况")
    ch2 = next(s for s in ast.sections if s.title == "第二章 团队简历")
    ss_secs = [s for s in ast.sections if s.title == "社保缴纳证明"]

    assert ch1.page_start == 2
    assert len(ss_secs) == 2
    assert ss_secs[0].page_start == 5
    # Stale bookmark _Toc3 on mismatched Ch1 paragraph must NOT pull Ch1 body to P10; Ch2 matches P10 by TOC order
    assert ch2.page_start == 10
    # Second "社保缴纳证明" under Ch2 must NOT jump backwards to P5!
    assert ss_secs[1].page_start is not None and ss_secs[1].page_start >= 10

    # Paragraph-level page anchoring tracks page breaks inside Ch1
    assert len(ch1.paragraph_pages) == len(ch1.paragraphs)
    assert ch1.paragraph_pages[0] == 2
    assert ch1.paragraph_pages[1] >= 3
    # Deterministic placeholder finding uses exact paragraph page rather than section span
    ph_finding = next(f for f in findings if f.rule_type == "placeholder_text")
    assert ph_finding.page_hint == f"P{ch1.paragraph_pages[1]}"


def test_docx_unstyled_response_heading_hierarchy(tmp_path: Path) -> None:
    """An unstyled response .docx using Chinese/decimal headings should build a multi-level SectionNode tree."""
    doc = docx.Document()
    doc.add_paragraph("项目名称：某市智慧政务平台")
    doc.add_paragraph("第一章 资格响应文件")
    doc.add_paragraph("一、营业执照说明")
    doc.add_paragraph("本单位具有独立法人资格。")
    doc.add_paragraph("1.1 资质清单")
    doc.add_paragraph("已具备信息安全服务资质。")
    doc.add_paragraph("1.1.1 证书详情")
    doc.add_paragraph("有效期至2028年。")
    doc.add_paragraph("附件1：承诺函")
    doc.add_paragraph("我方承诺完全响应招标要求。")
    p = tmp_path / "unstyled_resp.docx"
    doc.save(p)

    ast = parse_docx(p, "response", "r_unstyled")
    titles = [(s.level, s.title) for s in ast.sections if s.level > 0]
    assert (1, "第一章 资格响应文件") in titles
    assert (2, "一、营业执照说明") in titles
    assert any(t == "1.1 资质清单" and lv >= 2 for lv, t in titles)
    assert any(t == "1.1.1 证书详情" and lv >= 3 for lv, t in titles)
    assert any(t == "附件1：承诺函" for _, t in titles)


def test_pdf_layout_bookmarks_font_headings_headers_footers_and_tables(tmp_path: Path) -> None:
    """Verify PDF parser Y-order interleaving of same-page bookmarks, table-cell deduplication &
    empty-cell alerts, plus multi-page header/footer stripping and font-size heading heuristics."""
    # --- PDF A: Two bookmarks on the same page + table with empty cell + image ---
    pdf_a = tmp_path / "bookmarked.pdf"
    doc_a = fitz.open()
    page = doc_a.new_page(width=595, height=842)
    page.insert_text((50, 80), "Section Alpha", fontsize=15)
    page.insert_text((50, 110), "Alpha body line one describing architecture.", fontsize=10)
    # Draw a 3x2 grid table inside Alpha region (y=140..230)
    for row_i, y in enumerate([140, 170, 200, 230]):
        page.draw_line((50, y), (450, y))
    for x in [50, 250, 450]:
        page.draw_line((x, 140), (x, 230))
    page.insert_text((60, 160), "Item", fontsize=10)
    page.insert_text((260, 160), "Price", fontsize=10)
    page.insert_text((60, 190), "License", fontsize=10)
    page.insert_text((260, 190), "10000", fontsize=10)
    page.insert_text((60, 220), "Support", fontsize=10)
    # Intentionally leave row 3 col 2 ("Price") blank!

    # Second bookmark mid-page
    page.insert_text((50, 420), "Section Beta", fontsize=15)
    page.insert_text((50, 450), "Beta body line belongs strictly to Beta.", fontsize=10)
    page.insert_image(fitz.Rect(50, 480, 210, 600), stream=_make_png_bytes(160, 120))

    doc_a.set_toc([
        [1, "Section Alpha", 1, {"kind": 1, "to": fitz.Point(50, 75)}],
        [1, "Section Beta", 1, {"kind": 1, "to": fitz.Point(50, 415)}],
    ])
    doc_a.save(pdf_a)
    doc_a.close()

    ast_a = parse_pdf(pdf_a, "response", "p_bm")
    alpha = next(s for s in ast_a.sections if s.title == "Section Alpha")
    beta = next(s for s in ast_a.sections if s.title == "Section Beta")

    assert any("Alpha body line" in p for p in alpha.paragraphs)
    assert not any("Beta body line" in p for p in alpha.paragraphs)
    assert any("Beta body line" in p for p in beta.paragraphs)
    assert not any("Alpha body line" in p for p in beta.paragraphs)
    # Table anchored to Alpha with empty-cell alert; image anchored to Beta
    assert len(alpha.tables) == 1
    assert len(alpha.tables[0].empty_cells) == 1
    assert alpha.tables[0].empty_cells[0].col_header == "Price"
    # Table cell text is not duplicated into raw paragraphs
    assert not any(p == "License" for p in alpha.paragraphs)
    assert len(beta.media_ids) == 1 and len(alpha.media_ids) == 0
    assert alpha.paragraph_pages == [1] * len(alpha.paragraphs)

    # --- PDF B: No bookmarks; 4 pages with repeated header/footer + font-size headings ---
    pdf_b = tmp_path / "unbookmarked.pdf"
    doc_b = fitz.open()
    for pno in range(1, 5):
        pg = doc_b.new_page(width=595, height=842)
        # Repeated header & footer across all 4 pages
        pg.insert_text((50, 35), "Confidential Bid Header ACME", fontsize=9)
        pg.insert_text((260, 815), f"- {pno} -", fontsize=9)
        if pno == 1:
            pg.insert_text((50, 120), "Project Proposal Cover", fontsize=16)
            pg.insert_text((50, 160), "Cover detail line.", fontsize=10)
        elif pno == 2:
            pg.insert_text((50, 120), "Overview Design", fontsize=16, fontname="hebo")
            pg.insert_text((50, 160), "Body paragraph on page two explaining design.", fontsize=10)
        elif pno == 3:
            pg.insert_text((50, 120), "1.1 Security Architecture", fontsize=13, fontname="hebo")
            pg.insert_text((50, 160), "Body paragraph on page three explaining security.", fontsize=10)
        else:
            pg.insert_text((50, 120), "Body continuation on page four.", fontsize=10)
    doc_b.save(pdf_b)
    doc_b.close()

    ast_b = parse_pdf(pdf_b, "response", "p_nobm")
    assert any("Confidential Bid Header ACME" in hf for hf in ast_b.headers_footers)
    # Repeated header & page footer stripped from body paragraphs
    all_paras = [p for s in ast_b.sections for p in s.paragraphs]
    assert not any("Confidential Bid Header ACME" in p for p in all_paras)
    assert not any(p in ("- 1 -", "- 2 -", "- 3 -", "- 4 -") for p in all_paras)
    # Font-size & decimal headings created proper sections with exact page spans
    ov = next(s for s in ast_b.sections if s.title == "Overview Design")
    sec_arch = next(s for s in ast_b.sections if s.title == "1.1 Security Architecture")
    assert ov.page_start == 2 and ov.page_end == 2
    assert sec_arch.page_start == 3 and sec_arch.page_end == 4
    assert sec_arch.paragraph_pages == [3, 4]


def test_retriever_bm25f_deep_paragraphs_normalization_and_passages() -> None:
    """Verify full-section indexing (no 60-para/1200-char blind spot), BM25F length normalization,
    NFKC + ISO zero-for-O typo handling, negation guard on body & breadcrumb, and passage ranking."""
    deep_paras = [f"第{i}条常规说明：通用系统运维与基础配置说明内容。" for i in range(1, 95)]
    deep_paras.append("第95条核心指标：支持国产密评SM4国密算法全链路加密与审计溯源。")
    deep_pages = [10 + i // 15 for i in range(len(deep_paras))]

    bloated_paras = ["通用项目实施方案内容包含管理流程与沟通机制。" * 20 for _ in range(25)]
    bloated_paras.append("本项目提及了等保三级。")

    ast = DocumentAST(
        ast_version=CURRENT_AST_VERSION,
        doc_id="ut_ret",
        filename="ret.docx",
        source_path="/tmp/ret.docx",
        file_type="docx",
        doc_role="response",
        total_pages=40,
        sections=[
            SectionNode(
                section_id="sec_0001",
                order_index=1,
                level=1,
                title="质量管理体系认证证书IS09001",  # zero '0' typo instead of 'O'
                breadcrumb="资质文件 > 质量管理体系认证证书IS09001",
                page_start=5,
                page_end=6,
                paragraphs=["认证证书有效期内，覆盖软件研发与技术服务。"],
                paragraph_pages=[5],
            ),
            SectionNode(
                section_id="sec_0002",
                order_index=2,
                level=1,
                title="长篇非功能需求说明",
                breadcrumb="第三章 采购需求 > 非功能需求",
                page_start=10,
                page_end=17,
                paragraphs=deep_paras,
                paragraph_pages=deep_pages,
            ),
            SectionNode(
                section_id="sec_0003",
                order_index=3,
                level=1,
                title="C标段功能需求响应",
                breadcrumb="第三章 采购需求 > 功能需求 > C标段功能需求响应",
                page_start=18,
                page_end=20,
                paragraphs=["完整响应C标段核心业务功能需求，含智能报告生成。"],
                paragraph_pages=[18],
            ),
            SectionNode(
                section_id="sec_0004",
                order_index=4,
                level=1,
                title="冗长综合介绍",
                breadcrumb="冗长综合介绍",
                page_start=21,
                page_end=35,
                paragraphs=bloated_paras,
                paragraph_pages=[21] * len(bloated_paras),
            ),
            SectionNode(
                section_id="sec_0005",
                order_index=5,
                level=1,
                title="信息安全合规说明",
                breadcrumb="信息安全合规说明",
                page_start=36,
                page_end=36,
                paragraphs=["系统通过国家等保三级测评，满足金融行业信息安全合规要求。"],
                paragraph_pages=[36],
            ),
            # Container parent + children
            SectionNode(
                section_id="sec_0006",
                order_index=6,
                level=1,
                title="资质证书汇总",
                breadcrumb="资质证书汇总",
                page_start=37,
                page_end=40,
                paragraphs=["本节汇总企业相关资质证书。"],
                char_count=13,
            ),
            SectionNode(
                section_id="sec_0007",
                order_index=7,
                level=2,
                parent_id="sec_0006",
                title="高新技术企业证书",
                breadcrumb="资质证书汇总 > 高新技术企业证书",
                page_start=38,
                page_end=38,
                paragraphs=["高新证书复印件"],
            ),
            SectionNode(
                section_id="sec_0008",
                order_index=8,
                level=2,
                parent_id="sec_0006",
                title="软件企业证书",
                breadcrumb="资质证书汇总 > 软件企业证书",
                page_start=39,
                page_end=39,
                paragraphs=["双软认证"],
            ),
        ],
    )

    retriever = SectionRetriever(ast)

    # 1. Deep paragraph #95 (previously invisible past [:60]) is ranked #1
    hits_deep = retriever.search("SM4国密算法全链路加密审计溯源", ["SM4", "国密算法"], top_k=3)
    assert hits_deep[0].section_id == "sec_0002"
    passages = retriever.find_best_passages("sec_0002", "SM4国密算法全链路加密", ["SM4"])
    assert passages and passages[0]["paragraph_index"] == 94
    assert passages[0]["page_hint"] == f"P{deep_pages[94]}"

    # 2. ISO9001 full-width and canonical spelling match IS09001 typo at rank #1
    hits_iso = retriever.search("质量管理体系认证证书ＩＳＯ９００１", ["ISO9001"], top_k=3)
    assert hits_iso[0].section_id == "sec_0001"

    # 3. BM25F length normalization ranks concise focused section above bloated distractor
    hits_sec = retriever.search("等保三级", ["等保三级"], top_k=3)
    assert hits_sec[0].section_id == "sec_0005"

    # 4. Negation guard: querying "功能需求" ranks 功能需求 above 非功能需求
    hits_func = retriever.search("C标段功能需求", ["功能需求"], top_k=3)
    assert hits_func[0].section_id == "sec_0003"
    assert "c标" in _tokenize_cn("Ｃ标段功能需求")

    # 5. Container parent with short intro pulls children too
    hits_parent = retriever.search("资质证书汇总", ["资质证书"], top_k=4)
    hit_ids = {h.section_id for h in hits_parent}
    assert "sec_0006" in hit_ids and "sec_0007" in hit_ids


def test_lot_filtering_variants_and_shared_lot_preservation() -> None:
    """Lot exclusion handles multiple Chinese lot label formats, normalizes target_lot, cleans LOT_DEF_RE,
    and preserves sections shared across the target lot and another lot."""
    ast = DocumentAST(
        ast_version=CURRENT_AST_VERSION,
        doc_id="ut_lot",
        filename="项目标号：C响应文件.docx",
        source_path="/tmp/lot.docx",
        file_type="docx",
        doc_role="tender",
        cover_lines=[
            "项目名称：测试银行大模型项目",
            "A标段：反洗钱助手；B标段：审计助手；C标段：风险报告助手/项目编号：202601]附加文字",
        ],
        sections=[
            SectionNode(section_id="s0", level=0, title="封面", breadcrumb="封面"),
            SectionNode(section_id="s1", level=2, title="A标段需求", breadcrumb="第三章 > A标段需求"),
            SectionNode(section_id="s2", level=2, title="分标B需求", breadcrumb="第三章 > 分标B需求"),
            SectionNode(section_id="s3", level=2, title="C标段需求", breadcrumb="第三章 > C标段需求"),
            SectionNode(section_id="s4", level=2, title="A标段与C标段通用接口", breadcrumb="第三章 > A标段与C标段通用接口"),
            SectionNode(section_id="s5", level=1, title="第五章 合同格式", breadcrumb="第五章 合同格式"),
            SectionNode(section_id="s6", level=2, title="第一标段要求", breadcrumb="第三章 > 第一标段要求"),
            SectionNode(section_id="s7", level=2, title="第二标段要求", breadcrumb="第三章 > 第二标段要求"),
            SectionNode(section_id="s8", level=2, title="Java包依赖说明", breadcrumb="第三章 > Java包依赖说明"),
            SectionNode(section_id="s9", level=2, title="Web包部署架构", breadcrumb="第三章 > Web包部署架构"),
            SectionNode(section_id="s10", level=2, title="第11标段要求", breadcrumb="第三章 > 第11标段要求"),
            SectionNode(section_id="s11", level=2, title="第12包需求", breadcrumb="第三章 > 第12包需求"),
        ],
    )
    extract_document_metadata(ast)
    # Clean LOT_DEF_RE stops at '/' and ']'
    assert any(l == "C标段：风险报告助手" for l in ast.detected_lots)

    excl_c = build_lot_excluded_section_ids(ast, target_lot="C标段", skip_contract=True)
    assert "s1" in excl_c and "s2" in excl_c and "s5" in excl_c
    assert "s3" not in excl_c
    assert "s4" not in excl_c, "Shared section mentioning both A标段 and C标段 must NOT be excluded"
    assert "s8" not in excl_c, "'Java包' must NOT falsely match 'A包'"
    assert "s9" not in excl_c, "'Web包' must NOT falsely match 'B包'"

    # Numeric/Chinese-numeral lot filtering respects digit boundaries ('第11标段' != '1标段', '12包' != '2包')
    ast_num = DocumentAST(
        ast_version=CURRENT_AST_VERSION,
        doc_id="ut_lot_num",
        filename="t.docx",
        source_path="/tmp/t.docx",
        file_type="docx",
        doc_role="tender",
        detected_lots=["1标段：一标", "2标段：二标", "11标段：十一标", "12标段：十二标"],
        sections=[ast.sections[6], ast.sections[7], ast.sections[10], ast.sections[11]],
    )
    excl_1 = build_lot_excluded_section_ids(ast_num, target_lot="第1标段")
    assert "s7" in excl_1 and "s10" in excl_1 and "s11" in excl_1 and "s6" not in excl_1
    excl_11 = build_lot_excluded_section_ids(ast_num, target_lot="第11标段")
    assert "s6" in excl_11 and "s7" in excl_11 and "s11" in excl_11 and "s10" not in excl_11


def test_mandatory_clause_extraction_and_lossless_tender_digest() -> None:
    """★/▲/invalidation clauses placed past per-section (8500) and total (55000) truncation limits
    must be extracted with exact page anchors and preserved in build_tender_digest."""
    long_filler = "一般性技术描述说明条款内容，满足常规业务处理需求。" * 250  # ~6000 chars each
    late_star = "★系统必须支持金融级双活容灾架构，RTO小于5分钟，否则作无效投标处理。"
    late_tri = "▲核心接口平均响应延迟应低于500ms，重要技术指标。"
    tail_inv = "未按要求加盖公章及法定代表人签字的响应文件将被判定为磋商无效。"

    ast = DocumentAST(
        ast_version=CURRENT_AST_VERSION,
        doc_id="ut_mand",
        filename="tender.docx",
        source_path="/tmp/tender.docx",
        file_type="docx",
        doc_role="tender",
        detected_lots=["A标段：反洗钱", "C标段：风险报告"],
        sections=[
            SectionNode(
                section_id="sec_a",
                order_index=1,
                level=2,
                title="A标段专属要求",
                breadcrumb="第三章 采购需求 > A标段专属要求",
                page_start=5,
                page_end=6,
                paragraphs=["★A标段专属反洗钱模型要求（不应出现在C标段清单中）。"],
                paragraph_pages=[5],
            ),
            SectionNode(
                section_id="sec_c_long",
                order_index=2,
                level=2,
                title="C标段技术要求",
                breadcrumb="第三章 采购需求 > C标段技术要求",
                page_start=10,
                page_end=18,
                paragraphs=[long_filler, long_filler, late_star, late_tri],
                paragraph_pages=[10, 14, 17, 18],
            ),
            # Push total digest size past 55,000 chars with filler sections
            *[
                SectionNode(
                    section_id=f"sec_pad_{i}",
                    order_index=3 + i,
                    level=2,
                    title=f"扩展说明节{i}",
                    breadcrumb=f"第三章 采购需求 > 扩展说明节{i}",
                    page_start=20 + i,
                    page_end=20 + i,
                    paragraphs=[long_filler],
                    paragraph_pages=[20 + i],
                )
                for i in range(9)
            ],
            SectionNode(
                section_id="sec_tail_fmt",
                order_index=20,
                level=2,
                title="第四章 签章与封装要求",
                breadcrumb="第四章 磋商响应文件基本格式 > 签章与封装要求",
                page_start=45,
                page_end=45,
                paragraphs=[
                    "注：标注★的条款为实质性要求，标注▲的条款为重要技术指标。",
                    tail_inv,
                ],
                paragraph_pages=[45, 45],
                tables=[
                    TableBlock(
                        table_id="tbl_1",
                        section_id="sec_tail_fmt",
                        row_count=2,
                        col_count=2,
                        headers=["★/▲标识", "条款要求"],
                        rows=[["★/▲标识", "条款要求"], ["★资质红线", "必须提供有效营业执照复印件"]],
                        markdown="| ★/▲标识 | 条款要求 |\n| --- | --- |\n| ★资质红线 | 必须提供有效营业执照复印件 |",
                        page_hint="P45",
                    )
                ],
                embedded_spreadsheets=["xls_banner"],
            ),
            SectionNode(
                section_id="sec_ch5",
                order_index=21,
                level=1,
                title="第五章 合同格式",
                breadcrumb="第五章 合同格式",
                page_start=60,
                page_end=80,
                paragraphs=["★合同样本中的星号条款不应污染核查规划。"],
                paragraph_pages=[60],
            ),
        ],
        embedded_spreadsheets=[
            EmbeddedSpreadsheet(
                attachment_id="xls_banner",
                filename="技术参数表.xlsx",
                section_id="sec_tail_fmt",
                page_hint="P45",
                sheets=[
                    EmbeddedSpreadsheetSheet(
                        sheet_name="参数要求",
                        row_count=3,
                        col_count=3,
                        header_row_idx=1,
                        headers=["序号", "★/▲标识", "指标说明"],
                        rows=[
                            ["某项目技术参数要求表", "", ""],
                            ["序号", "★/▲标识", "指标说明"],
                            ["1", "★核心加密", "必须支持SM2/SM3/SM4国密算法"],
                        ],
                    )
                ],
            )
        ],
    )

    clauses = extract_mandatory_clauses(ast, target_lot="C")
    texts = "\n".join(c.text for c in clauses)
    assert "双活容灾架构" in texts
    assert "500ms" in texts
    assert "磋商无效" in texts
    assert "有效营业执照复印件" in texts
    assert "SM2/SM3/SM4国密算法" in texts
    assert "反洗钱模型" not in texts
    assert "合同样本中的星号" not in texts
    assert "标注★的条款为实质性要求" not in texts
    assert "★/▲标识" not in texts

    star_clause = next(c for c in clauses if "双活容灾架构" in c.text)
    assert star_clause.severity == "fatal" and star_clause.page_hint == "P17"
    tri_clause = next(c for c in clauses if "500ms" in c.text)
    assert tri_clause.severity == "important" and tri_clause.page_hint == "P18"

    digest = build_tender_digest(ast, target_lot="C")
    assert len(digest) <= 55_000
    assert "A标段专属" not in digest
    assert "合同样本中的星号" not in digest
    # All late-section and past-55k-tail mandatory clauses survive truncation!
    assert "双活容灾架构" in digest
    assert "500ms" in digest
    assert "磋商无效" in digest
    assert "有效营业执照复印件" in digest
