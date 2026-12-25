"""Unified document loader, metadata/lot extractor, deterministic redline scanners, and hybrid section retriever."""

from __future__ import annotations

import math
import re
import unicodedata
from collections import Counter
from pathlib import Path
from typing import Any

from backend.config import AST_CACHE_DIR, ensure_data_dirs
from backend.parsers.docx_parser import extract_docx_media_jpeg, parse_docx
from backend.parsers.models import (
    CURRENT_AST_VERSION,
    DeterministicFinding,
    DocumentAST,
    MandatoryClause,
    MediaRef,
    SectionNode,
)
from backend.parsers.pdf_parser import extract_pdf_media_jpeg, parse_pdf
from backend.parsers.template_comparator import compare_embedded_excel_formats

PLACEHOLDER_PATTERNS = re.compile(
    r"(待补充|待填写|待提供|待完善|待确认|待更新|待粘贴|【待[^】]{0,8}】|\(待[^)]{0,8}\)|（待[^）]{0,8}）|TODO|TBD|XXXX+)",
    re.IGNORECASE,
)
COVER_KV_RE = re.compile(
    r"^(采购项目名称|项目名称|采购项目编号|项目编号|招标编号|分标号|标段号|标号|竞标人单位全称|投标人名称|供应商名称|竞标人地址|联系人|联系电话|授权代表)[^：:]*[：:]\s*(.*)$"
)
LOT_DEF_RE = re.compile(
    r"([A-Z0-9])\s*[标分][段包号]\s*[：:、—-]?\s*([^；;。，,\n/\\\[\]【】()（）]{2,28})"
)
TARGET_LOT_COVER_RE = re.compile(r"(?:分标号|标段号|标号|所投标段|标段)[：:\s]*([A-Z0-9]+)(?:\b|标|分|\s|$)")
OTHER_BUYER_SALUTATION_RE = re.compile(
    r"^\s*致\s*[：:]\s*([^\s：:，,。（(]{4,30}?(?:银行|分行|公司|局|中心|委员会|医院|大学|学院|集团))"
)
HEADER_ENTITY_RE = re.compile(
    r"([\u4e00-\u9fa5]{2,18}(?:银行|分行|有限责任公司|股份有限公司|集团|公司|局|中心|委员会|医院|大学|学院))"
)
_NON_ORG_ENTITY_SUFFIXES = (
    # Common IT / business "中心" terms that are not procurement entities
    "数据中心", "客服中心", "运营中心", "研发中心", "服务中心", "创新中心", "安全中心",
    "管理中心", "控制中心", "监控中心", "计算中心", "算力中心", "运维中心", "测试中心",
    "结算中心", "呼叫中心", "指挥中心", "调度中心", "技术中心", "能力中心", "知识中心",
    "交易中心", "灾备中心", "联络中心", "认证中心", "审批中心", "风控中心", "模型中心",
    "消息中心", "资源中心", "应用中心", "业务中心",
    # Common non-bureau "局" words
    "布局", "全局", "格局", "大局", "破局", "结局", "终局", "开局", "变局", "新局", "定局", "危局", "僵局",
    # Generic company pronouns / relational nouns
    "本公司", "贵公司", "我公司", "该公司", "子公司", "分公司", "母公司", "总公司", "关联公司",
)
MANDATORY_STAR_RE = re.compile(r"(?:★|▲|【\s*[★▲*]\s*】|(?:^|[\s\d.、)）])[*☆△](?=[\u4e00-\u9fa5]))")
MANDATORY_INVALIDATION_RE = re.compile(
    r"(实质性(?:要求|条款|响应)|否决(?:投标|磋商|性)|作无效(?:标|投标|响应)?|按无效(?:标|投标|响应)处理|"
    r"(?:投标|响应|磋商|竞标)无效|废标|否则[^。\n；;]{0,14}无效|必须提供[^。\n；;]{0,18}否则)"
)
_CN_LOT_NUM_TO_DIGIT = {
    "一": "1", "二": "2", "三": "3", "四": "4", "五": "5",
    "六": "6", "七": "7", "八": "8", "九": "9", "十": "10",
}
_PREFIX_LOT_LIST_RE = re.compile(
    r"(?<![A-Z0-9])第?\s*([A-Z]|\d{1,2})((?:\s*[/、,，及和与]\s*(?:[A-Z]|\d{1,2}))*)\s*(?:标段|分标|包)"
)
_CN_PREFIX_LOT_LIST_RE = re.compile(
    r"(?:第\s*([一二三四五六七八九十])((?:\s*[/、,，及和与]\s*[一二三四五六七八九十])*)\s*(?:标段|分标|包)"
    r"|(?<![一二三四五六七八九十])([一二三四五六七八九十])((?:\s*[/、,，及和与]\s*[一二三四五六七八九十])*)\s*(?:标段|分标))"
)
_SUFFIX_LOT_LIST_RE = re.compile(
    r"(?:标段|分标|(?<![打发承分外全红钱背礼书压缩软硬原])包)\s*[：:]?\s*([A-Z]|\d{1,2})((?:\s*[/、,，及和与]\s*(?:[A-Z]|\d{1,2}))*)(?![A-Z0-9])"
)
_LOT_DELIM_RE = re.compile(r"[\s/、,，及和与]+")
_ISO_TYPO_RE = re.compile(r"(?<![a-z0-9])is0(\d{4,5})(?![a-z0-9])")
_ALNUM_CN_COMPOUND_RE = re.compile(r"(?<![a-z0-9])([a-z0-9])([标包级类档期年])")

EXEMPT_CASE_KEYWORDS = ("业绩", "案例", "类似项目", "合同", "荣誉", "获奖", "简历", "证书", "著作权", "客户")
KEY_TABLE_SECTION_KEYWORDS = ("报价", "控股", "管理关系", "人员", "满足情况", "偏离", "授权", "业绩")
EMPTY_SECTION_FATAL_KEYWORDS = ("信用声明", "信用中国", "无违法", "报价", "资格证明", "营业执照", "授权书", "磋商书")
SEAL_REQUIRED_SECTIONS = (
    "磋商书",
    "投标函",
    "法定代表人身份证明",
    "授权书",
    "信用声明",
    "磋商报价表",
    "开标一览表",
    "控股",
    "承诺函",
    "无违法",
)
_OUTLINE_PREFIX_RE = re.compile(
    r"^\s*(?:第[一二三四五六七八九十\d]+[条款项章部分]\s*|"
    r"[（(][一二三四五六七八九十\d]+[)）]\s*|"
    r"(?!(?:19|20)\d{2}(?:[^\d]|$))\d+(?:\.\d+)+[、.．)）\s]*|"
    r"(?!(?:19|20)\d{2}(?:[^\d]|$))\d+[、.．)）]\s*|"
    r"[一二三四五六七八九十]+[、.．]\s*)"
)


def _normalize_lot_code(raw: str | None) -> str:
    """Normalize lot labels like 'C标段', '标段C', '分标C', '第一标段', '包2' into canonical code ('C', '1', '2')."""
    if not raw:
        return ""
    s = unicodedata.normalize("NFKC", raw).strip().upper()
    s = re.sub(r"^(?:第|标段|分标|标号|所投标段|包)\s*", "", s)
    s = re.sub(r"\s*(?:标段|分标|标号|标|包).*$", "", s).strip()
    if s in _CN_LOT_NUM_TO_DIGIT:
        return _CN_LOT_NUM_TO_DIGIT[s]
    m = re.match(r"^([A-Z]|\d{1,2})$", s)
    return m.group(1) if m else s


def extract_lot_codes_from_text(text: str) -> list[str]:
    """Extract normalized lot codes from text, including delimiter-joined shorthands like
    'A/B/E标段', 'A、B、E标段', '标段：A、B、E', '第一、二、三标段', while rejecting
    false substrings like 'Java包', 'Web包', '第11标段' vs '1标段', and '分包1'."""
    up = unicodedata.normalize("NFKC", text or "").upper()
    out: list[str] = []
    for pat in (_PREFIX_LOT_LIST_RE, _CN_PREFIX_LOT_LIST_RE, _SUFFIX_LOT_LIST_RE):
        for m in pat.finditer(up):
            groups = [g for g in m.groups() if g]
            raw_joined = "".join(groups)
            for tok in _LOT_DELIM_RE.split(raw_joined):
                tok = tok.strip()
                if not tok:
                    continue
                norm = _CN_LOT_NUM_TO_DIGIT.get(tok, tok)
                if norm and norm not in out:
                    out.append(norm)
    return out


def extract_media_jpeg(ast: DocumentAST, media_id: str, max_side: int = 1280, quality: int = 80) -> Path | None:
    media_ref: MediaRef | None = ast.media_index.get(media_id)
    if not media_ref:
        return None
    if ast.file_type == "docx":
        return extract_docx_media_jpeg(ast.source_path, ast.doc_id, media_ref, max_side=max_side, quality=quality)
    return extract_pdf_media_jpeg(ast.source_path, ast.doc_id, media_ref, max_side=max_side, quality=quality)


def extract_document_metadata(ast: DocumentAST) -> None:
    """Populate ast.metadata and ast.detected_lots from cover, filename, and early sections."""
    meta: dict[str, Any] = {}

    # Check filename for lot hints first (e.g. "标号：C" or "C标段")
    fn_lot = re.search(r"(?:标号|分标|标段)[：:\s]*([A-Z0-9])(?![A-Za-z0-9])", ast.filename)
    if not fn_lot:
        fn_lot = re.search(r"([A-Z])\s*[标分][段标包]", ast.filename)
    if fn_lot:
        meta["target_lot"] = fn_lot.group(1).upper()

    early_lines = list(ast.cover_lines)
    for sec in ast.sections[:8]:
        early_lines.append(sec.title)
        early_lines.extend(sec.paragraphs[:15])

    lots_map: dict[str, str] = {}
    for line in early_lines:
        m_kv = COVER_KV_RE.match(line.strip())
        if m_kv:
            key, val = m_kv.group(1), m_kv.group(2).strip().strip("_ ")
            if "名称" in key and "单位" not in key and "投标" not in key and "供应商" not in key and val:
                meta.setdefault("project_name", val)
            elif "编号" in key and val:
                meta.setdefault("project_code", val)
            elif key in ("分标号", "标段号", "标号") and val:
                m_c = re.match(r"^([A-Z0-9]+)", val.upper())
                if m_c:
                    meta["target_lot"] = m_c.group(1)
            elif ("单位全称" in key or "投标人" in key or "供应商" in key) and val:
                meta.setdefault("bidder_name", val)

        m_tlot = TARGET_LOT_COVER_RE.search(line)
        if m_tlot and ast.doc_role == "response":
            meta.setdefault("target_lot", m_tlot.group(1).upper())

        for m_lot in LOT_DEF_RE.finditer(line):
            lid = m_lot.group(1).upper()
            lname = m_lot.group(2).strip(" ：:()（）")
            if len(lname) >= 2 and lid not in lots_map:
                lots_map[lid] = f"{lid}标段：{lname}"

    # Scan section titles for lot definitions as well (critical for multi-lot tender docs)
    for sec in ast.sections:
        m_sec_lot = LOT_DEF_RE.match(sec.title)
        if m_sec_lot:
            lid = m_sec_lot.group(1).upper()
            lname = re.sub(r"(功能需求满足情况表|评分表)$", "", m_sec_lot.group(2)).strip(" ：:()（）")
            if len(lname) >= 2 and lid not in lots_map:
                lots_map[lid] = f"{lid}标段：{lname}"

    # Infer buyer name from project_name or filename (e.g. "广西北部湾银行大模型应用场景项目" -> "广西北部湾银行")
    proj_source = meta.get("project_name") or ast.filename
    m_buyer = re.match(r"^([\u4e00-\u9fa5]{3,20}?(?:银行|分行|有限责任公司|股份有限公司|集团|公司|局|中心|医院|大学))", proj_source)
    if m_buyer:
        meta["buyer_name"] = m_buyer.group(1)

    if not meta.get("project_code"):
        m_code = re.search(r"[（(](\d{6,14})[)）]", ast.filename)
        if m_code:
            meta["project_code"] = m_code.group(1)

    ast.detected_lots = [lots_map[k] for k in sorted(lots_map.keys())]
    ast.metadata = meta


def run_deterministic_scanners(
    response_ast: DocumentAST,
    tender_ast: DocumentAST | None = None,
    target_lot_override: str | None = None,
) -> list[DeterministicFinding]:
    """Zero-token built-in capability scanners for formal redlines, blanks, consistency & seal slots."""
    findings: list[DeterministicFinding] = []
    seen_finding_keys: set[tuple[str, str, str, str]] = set()
    f_counter = 0

    def _add(
        rule_type: str,
        severity: str,
        title: str,
        detail: str,
        sec: SectionNode | None = None,
        snippet: str = "",
        page_hint: str | None = None,
    ) -> None:
        nonlocal f_counter
        sid = sec.section_id if sec else "sec_0000"
        ph = page_hint or (sec.page_label if sec else "P1")
        dedup_key = (rule_type, sid, ph, re.sub(r"\s+", "", snippet)[:60])
        if dedup_key in seen_finding_keys:
            return
        seen_finding_keys.add(dedup_key)
        f_counter += 1
        findings.append(
            DeterministicFinding(
                finding_id=f"det_{f_counter:03d}",
                rule_type=rule_type,  # type: ignore[arg-type]
                severity=severity,  # type: ignore[arg-type]
                title=title,
                detail=detail,
                section_id=sid,
                breadcrumb=sec.breadcrumb if sec else "封面与前导页",
                page_hint=ph,
                snippet=snippet[:220],
            )
        )

    # 1. Cover unfilled fields check
    cover_sec = response_ast.sections[0] if response_ast.sections else None
    for line in response_ast.cover_lines:
        m_kv = COVER_KV_RE.match(line.strip())
        if m_kv:
            field_name = m_kv.group(1)
            val = m_kv.group(2).strip().strip("_—- \u3000")
            if not val or re.fullmatch(r"[（(\[【]\s*(?:请?填写|待填|空|此处填[^)）\]】]{0,6})\s*[)）\]】]", val):
                _add(
                    "cover_blank",
                    "fatal" if field_name in ("采购项目名称", "采购项目编号", "分标号", "竞标人单位全称") else "warning",
                    f"封面字段「{field_name}」留空未填",
                    f"响应文件封面检测到关键字段「{field_name}」后无内容，封标前必须补齐。",
                    cover_sec,
                    line,
                    page_hint="P1",
                )

    # Build parent set to identify leaf sections accurately
    parent_ids = {s.parent_id for s in response_ast.sections if s.parent_id}

    # Determine expected buyer, bidder & target lot from tender + response metadata
    expected_buyer = (
        (tender_ast.metadata.get("buyer_name") if tender_ast else None)
        or response_ast.metadata.get("buyer_name")
        or ""
    )
    expected_project_name = (
        (tender_ast.metadata.get("project_name") if tender_ast else None)
        or response_ast.metadata.get("project_name")
        or ""
    )
    bidder_name = response_ast.metadata.get("bidder_name") or ""
    expected_code = (
        (tender_ast.metadata.get("project_code") if tender_ast else None)
        or response_ast.metadata.get("project_code")
        or ""
    )
    target_lot = _normalize_lot_code(target_lot_override) or _normalize_lot_code(
        response_ast.metadata.get("target_lot", "")
    )
    other_lot_markers: list[tuple[str, str]] = []
    if tender_ast and target_lot:
        for lot_desc in tender_ast.detected_lots:
            m_l = re.match(r"^([A-Z0-9]+)标段[：:]*(.*)$", lot_desc)
            if m_l and _normalize_lot_code(m_l.group(1)) != target_lot:
                other_lot_markers.append((f"{m_l.group(1)}标段", m_l.group(2).strip()))

    # 2. Check headers & footers for wrong buyer / placeholder
    for hf in response_ast.headers_footers:
        if PLACEHOLDER_PATTERNS.search(hf):
            _add("placeholder_text", "warning", "页眉/页脚存在待补充占位符", f"页眉页脚包含未清理占位文字：{hf}", cover_sec, hf, page_hint="P1")
        if expected_buyer:
            for m_other in HEADER_ENTITY_RE.finditer(hf):
                ent = m_other.group(1)
                if ent in expected_buyer or expected_buyer in ent:
                    continue
                if expected_project_name and ent in expected_project_name:
                    continue
                if bidder_name and (ent in bidder_name or bidder_name in ent):
                    continue
                if ent.endswith(_NON_ORG_ENTITY_SUFFIXES):
                    continue
                if any(ok in ent for ok in ("代理", "咨询", "软件", "科技", "信息")):
                    continue
                _add(
                    "wrong_entity_or_lot",
                    "fatal",
                    f"页眉/页脚疑似残留其他采购人名称「{ent}」",
                    f"目标采购人为「{expected_buyer}」，但页眉/页脚出现「{ent}」，存在严重串标废标风险。",
                    cover_sec,
                    hf,
                    page_hint="P1",
                )

    # 3. Walk all sections for placeholders, empty leaf sections, empty key tables, wrong buyer/lot, and seal slots
    for sec in response_ast.sections:
        is_exempt_case = any(kw in sec.breadcrumb for kw in EXEMPT_CASE_KEYWORDS)

        # 3a. Placeholder in section title
        m_ph_title = PLACEHOLDER_PATTERNS.search(sec.title)
        if m_ph_title:
            _add(
                "placeholder_text",
                "fatal" if any(k in sec.title for k in ("报价", "磋商书", "授权", "控股", "资格")) else "warning",
                f"章节标题标记「{m_ph_title.group(0)}」：{sec.title}",
                f"章节「{sec.breadcrumb}」（{sec.page_label}）仍处于未完成占位状态。",
                sec,
                sec.title,
            )

        # 3b. Placeholder in paragraphs
        ph_hits_in_sec = 0
        for p_idx, p_txt in enumerate(sec.paragraphs):
            p_pg = sec.page_of_paragraph(p_idx)
            p_hint = f"P{p_pg}" if p_pg else sec.page_label
            m_ph = PLACEHOLDER_PATTERNS.search(p_txt)
            if m_ph and ph_hits_in_sec < 2:
                ph_hits_in_sec += 1
                _add(
                    "placeholder_text",
                    "warning",
                    f"正文存在未完成占位符「{m_ph.group(0)}」",
                    f"在「{sec.breadcrumb}」（{p_hint}）正文中发现待补充标记。",
                    sec,
                    p_txt,
                    page_hint=p_hint,
                )

            # Check salutation "致：XXX" for wrong buyer name!
            if not is_exempt_case and expected_buyer:
                for m_sal in OTHER_BUYER_SALUTATION_RE.finditer(p_txt):
                    sal_entity = m_sal.group(1)
                    if (
                        expected_buyer not in sal_entity
                        and sal_entity not in expected_buyer
                        and "代理" not in sal_entity
                        and "咨询" not in sal_entity
                    ):
                        _add(
                            "wrong_entity_or_lot",
                            "fatal",
                            f"函件抬头疑似写错采购人：「{sal_entity}」",
                            f"当前采购人为「{expected_buyer}」，但在「{sec.breadcrumb}」（{p_hint}）发现抬头「致：{sal_entity}」，极易导致直接废标！",
                            sec,
                            p_txt,
                            page_hint=p_hint,
                        )

            # Check accidental cross-lot leakage (e.g. writing A标段 反洗钱助手 in C标段 proposal)
            if not is_exempt_case and other_lot_markers:
                for lot_code, lot_topic in other_lot_markers:
                    if lot_topic and len(lot_topic) >= 5 and lot_topic in p_txt and target_lot:
                        _add(
                            "wrong_entity_or_lot",
                            "warning",
                            f"疑似混入其他标段内容（{lot_code}：{lot_topic}）",
                            f"当前响应标段为 {target_lot}，但在「{sec.breadcrumb}」（{p_hint}）正文中出现其他标段专属名称「{lot_topic}」。",
                            sec,
                            p_txt,
                            page_hint=p_hint,
                        )

        # 3c. Key Tables empty cells & placeholders
        is_key_table_sec = any(kw in sec.breadcrumb for kw in KEY_TABLE_SECTION_KEYWORDS)
        for tbl in sec.tables:
            t_hint = tbl.page_hint or sec.page_label
            m_tbl_ph = PLACEHOLDER_PATTERNS.search(tbl.markdown)
            if m_tbl_ph:
                _add(
                    "placeholder_text",
                    "fatal" if "报价" in sec.breadcrumb else "warning",
                    f"表格内含占位符「{m_tbl_ph.group(0)}」",
                    f"「{sec.breadcrumb}」（{t_hint}）表格 {tbl.table_id} 内存在未定稿内容。",
                    sec,
                    tbl.markdown[:200],
                    page_hint=t_hint,
                )
            if is_key_table_sec and tbl.empty_cells:
                sample_cols = "、".join(sorted({ec.col_header for ec in tbl.empty_cells[:5] if ec.col_header}))
                _add(
                    "empty_table_cell",
                    "fatal" if any(k in sec.breadcrumb for k in ("报价", "满足情况")) else "warning",
                    f"关键响应表格存在 {len(tbl.empty_cells)} 处空白单元格",
                    f"「{sec.breadcrumb}」（{t_hint}）表格中列【{sample_cols or '必填项'}】存在留空单元格，请核查是否漏填。",
                    sec,
                    f"示例空行上下文：{tbl.empty_cells[0].row_context}",
                    page_hint=t_hint,
                )

        # 3d. Empty leaf section check (no text, no tables, no images, no embedded Excel, and no child sections)
        all_tbl_imgs = sum(len(t.media_ids) for t in sec.tables)
        if (
            sec.level >= 1
            and sec.section_id not in parent_ids
            and len(sec.paragraphs) == 0
            and len(sec.tables) == 0
            and len(sec.embedded_spreadsheets) == 0
            and len(sec.media_ids) == 0
            and all_tbl_imgs == 0
        ):
            _add(
                "empty_section",
                "fatal" if any(k in sec.breadcrumb for k in EMPTY_SECTION_FATAL_KEYWORDS) else "warning",
                f"空章节无实质响应内容：{sec.title}",
                f"章节「{sec.breadcrumb}」（{sec.page_label}）标题下既无正文表格，也无内嵌扫描件图片。",
                sec,
                sec.title,
            )

        # 3e. Signature & seal slot check on formal declaration templates (L1 & L2)
        if 1 <= sec.level <= 2 and any(sk in sec.title for sk in SEAL_REQUIRED_SECTIONS):
            joined = " ".join(sec.paragraphs) + " " + " ".join(t.markdown for t in sec.tables)
            has_seal_anchor = any(w in joined for w in ("盖章", "公章", "签章", "签字"))
            total_sec_imgs = len(sec.media_ids) + all_tbl_imgs
            if not has_seal_anchor and len(joined.strip()) > 10:
                _add(
                    "seal_signature_slot",
                    "warning",
                    f"「{sec.title}」未检测到签字/盖章落款字样",
                    f"标准格式文书「{sec.title}」（{sec.page_label}）未见“盖章/签字”预留落款行，请核对第四章格式要求。",
                    sec,
                    joined[-160:],
                )
            elif has_seal_anchor and total_sec_imgs == 0 and "身份证明" not in sec.title:
                _add(
                    "seal_signature_slot",
                    "info",
                    f"「{sec.title}」已预留落款位（电子版未嵌印章图，请确认线下实体盖章或电子签章）",
                    f"文书「{sec.title}」（{sec.page_label}）落款结构存在，当前 Word 内无嵌入章图，出标封装/导出前请确保完成签章。",
                    sec,
                    joined[-140:],
                )

    # Check project code consistency if expected_code exists
    if expected_code and response_ast.cover_lines:
        cover_joined = " ".join(response_ast.cover_lines)
        if expected_code not in cover_joined:
            _add(
                "wrong_entity_or_lot",
                "fatal",
                f"响应文件封面未找到招标项目编号「{expected_code}」",
                f"招标文件项目编号为 {expected_code}，响应文件封面未匹配到该编号。",
                cover_sec,
                cover_joined[:180],
            )

    # 4. Compare Tender embedded Excel templates against Response tables/embedded Excels
    if tender_ast is not None and tender_ast.embedded_spreadsheets:
        tpl_comparisons, tpl_findings = compare_embedded_excel_formats(
            tender_ast, response_ast, target_lot=target_lot or None
        )
        response_ast.template_comparisons = tpl_comparisons
        findings.extend(tpl_findings)
    elif tender_ast is not None:
        response_ast.template_comparisons = []

    response_ast.deterministic_findings = findings
    return findings


def _norm_for_search(text: str) -> str:
    """NFKC + lowercase + canonical ISO zero-for-O normalization for Chinese/mixed bidding text."""
    norm = unicodedata.normalize("NFKC", text).lower()
    return _ISO_TYPO_RE.sub(r"iso\1", norm)


def _tokenize_cn(text: str) -> list[str]:
    """Hybrid tokenizer producing Chinese bigrams, ASCII/number tokens, lot compounds, and ★/▲ markers."""
    norm = _norm_for_search(text)
    tokens: list[str] = []
    # Preserve explicit mandatory clause markers
    if "★" in text:
        tokens.append("★")
    if "▲" in text:
        tokens.append("▲")

    # Preserve single-char alnum + Chinese unit/lot compounds (e.g. "c标", "1包", "3级")
    for m_comp in _ALNUM_CN_COMPOUND_RE.finditer(norm):
        tokens.append(m_comp.group(1) + m_comp.group(2))

    cleaned = re.sub(r"[^\u4e00-\u9fa5a-z0-9]+", " ", norm)
    for chunk in cleaned.split():
        if re.match(r"^[a-z0-9]+$", chunk):
            if len(chunk) >= 2:
                tokens.append(chunk)
        else:
            for asc in re.findall(r"[a-z0-9]{2,}", chunk):
                tokens.append(asc)
            cn_only = re.sub(r"[^\u4e00-\u9fa5]", "", chunk)
            if len(cn_only) == 1:
                tokens.append(cn_only)
            else:
                for i in range(len(cn_only) - 1):
                    tokens.append(cn_only[i : i + 2])
    return tokens


def build_lot_excluded_section_ids(
    ast: DocumentAST,
    target_lot: str | None = None,
    skip_contract: bool = True,
) -> set[str]:
    """Return section_ids belonging to non-target lots (or Chapter 5 contract boilerplate).

    Handles multi-format lot labels (A标段/标段A/分标A/A/B/E标段/A、B、E标段/标段：A、B、E/第1标段/第一标段)
    and preserves shared sections whose breadcrumb includes the target lot alongside other lots.
    """
    excluded: set[str] = set()
    eff_lot = _normalize_lot_code(target_lot)
    other_lot_codes: set[str] = set()
    if eff_lot and ast.detected_lots:
        for ld in ast.detected_lots:
            m = re.match(r"^([A-Z0-9一二三四五六七八九十]+)\s*[标分]?[段包号]?", ld)
            if m:
                code = _normalize_lot_code(m.group(1))
                if code and code != eff_lot:
                    other_lot_codes.add(code)

    for sec in ast.sections:
        if eff_lot:
            found_lots = extract_lot_codes_from_text(sec.breadcrumb)
            if found_lots and eff_lot not in found_lots:
                if not other_lot_codes or any(c in other_lot_codes for c in found_lots):
                    excluded.add(sec.section_id)
                    continue
        if skip_contract and "第五章" in sec.breadcrumb and "合同" in sec.breadcrumb:
            excluded.add(sec.section_id)
    return excluded


def _has_unnegated_phrase(haystack: str, phrase: str, query_lower: str) -> bool:
    if phrase not in haystack:
        return False
    neg = f"非{phrase}"
    if neg in haystack and neg not in query_lower:
        return phrase in haystack.replace(neg, "")
    return True


class SectionRetriever:
    """Length-normalized BM25F + Hierarchical Heading Boost retriever over full DocumentAST sections."""

    def __init__(self, ast: DocumentAST) -> None:
        self.ast = ast
        self.sec_by_id: dict[str, SectionNode] = {s.section_id: s for s in ast.sections}
        self.children_by_parent: dict[str, list[str]] = {}
        for s in ast.sections:
            if s.parent_id:
                self.children_by_parent.setdefault(s.parent_id, []).append(s.section_id)

        self.title_tf: dict[str, Counter[str]] = {}
        self.body_tf: dict[str, Counter[str]] = {}
        self.title_len: dict[str, int] = {}
        self.body_len: dict[str, int] = {}
        self.body_norm_text: dict[str, str] = {}
        self.has_mandatory_marker: dict[str, bool] = {}
        self.df: Counter[str] = Counter()
        self.N = max(1, len(ast.sections))

        xls_by_id = {x.attachment_id: x for x in ast.embedded_spreadsheets}
        total_t_len = 0
        total_b_len = 0
        non_empty_bodies = 0

        for s in ast.sections:
            t_toks = _tokenize_cn(f"{s.breadcrumb} {s.number_label} {s.title}")
            xls_samples: list[str] = []
            for xid in s.embedded_spreadsheets:
                xobj = xls_by_id.get(xid)
                if xobj:
                    xls_samples.append(f"{xobj.filename} {xobj.context_text}")
                    for sh in xobj.sheets:
                        xls_samples.append(f"{sh.sheet_name} {' '.join(sh.headers)} {sh.markdown}")
            body_parts: list[str] = []
            if s.paragraphs:
                body_parts.append("\n".join(s.paragraphs))
            for t in s.tables:
                body_parts.append(t.markdown)
            if xls_samples:
                body_parts.append("\n".join(xls_samples))
            body_full = "\n".join(body_parts)
            b_toks = _tokenize_cn(body_full)

            self.title_tf[s.section_id] = Counter(t_toks)
            self.body_tf[s.section_id] = Counter(b_toks)
            self.title_len[s.section_id] = len(t_toks)
            self.body_len[s.section_id] = len(b_toks)
            self.body_norm_text[s.section_id] = _norm_for_search(body_full)
            self.has_mandatory_marker[s.section_id] = ("★" in body_full or "▲" in body_full or "★" in s.title or "▲" in s.title)
            total_t_len += len(t_toks)
            if b_toks:
                total_b_len += len(b_toks)
                non_empty_bodies += 1
            for tok in set(t_toks) | set(b_toks):
                self.df[tok] += 1

        self.avg_title_len = max(1.0, total_t_len / self.N)
        self.avg_body_len = max(1.0, total_b_len / max(1, non_empty_bodies))

    def _score_section(
        self,
        s: SectionNode,
        q_counts: Counter[str],
        q_norm: str,
        exact_phrases: list[str],
        boosts: list[str],
        deprio: set[str],
        wants_mandatory: bool,
    ) -> float:
        sid = s.section_id
        t_tf = self.title_tf[sid]
        b_tf = self.body_tf[sid]
        t_dl_norm = 1.0 - 0.40 + 0.40 * (self.title_len[sid] / self.avg_title_len)
        b_dl_norm = 1.0 - 0.65 + 0.65 * (self.body_len[sid] / self.avg_body_len)
        k1_t = 1.2
        k1_b = 1.5

        score = 0.0
        for tok, qf in q_counts.items():
            df_val = self.df.get(tok, 0)
            if df_val == 0:
                continue
            idf = math.log(1.0 + (self.N - df_val + 0.5) / (df_val + 0.5))
            qw = math.sqrt(qf)
            tf_t = t_tf.get(tok, 0)
            if tf_t:
                bm_t = (tf_t * (k1_t + 1.0)) / (tf_t + k1_t * t_dl_norm)
                score += idf * 3.8 * bm_t * qw
            tf_b = b_tf.get(tok, 0)
            if tf_b:
                bm_b = (tf_b * (k1_b + 1.0)) / (tf_b + k1_b * b_dl_norm)
                score += idf * 1.4 * bm_b * qw

        bc_norm = _norm_for_search(s.breadcrumb)
        body_norm = self.body_norm_text[sid]
        for ph in exact_phrases:
            if _has_unnegated_phrase(bc_norm, ph, q_norm):
                score += 12.0
            elif body_norm and _has_unnegated_phrase(body_norm, ph, q_norm):
                score += 4.5
        for bm in boosts:
            if bm in bc_norm and score > 0:
                score += 5.0
        if wants_mandatory and self.has_mandatory_marker.get(sid) and score > 0:
            score += 2.5
        if sid in deprio:
            score *= 0.22
        return score

    def search(
        self,
        query: str,
        keywords: list[str] | None = None,
        top_k: int = 6,
        exclude_section_ids: set[str] | None = None,
        deprioritize_section_ids: set[str] | None = None,
        boost_markers: list[str] | None = None,
    ) -> list[SectionNode]:
        excl = exclude_section_ids or set()
        deprio = deprioritize_section_ids or set()
        boosts = [_norm_for_search(m.strip()) for m in (boost_markers or []) if m.strip()]

        kw_str = " ".join(keywords or [])
        full_q = f"{query} {kw_str}"
        q_tokens = _tokenize_cn(full_q)
        if not q_tokens:
            return [s for s in self.ast.sections if s.section_id not in excl][:top_k]

        q_counts = Counter(q_tokens)
        q_norm = _norm_for_search(full_q)
        exact_phrases = list(
            dict.fromkeys(
                _norm_for_search(k.strip())
                for k in (keywords or [])
                if len(k.strip()) >= 2
            )
        )
        wants_mandatory = any(m in full_q for m in ("★", "▲", "实质性", "废标", "否决", "无效"))

        score_by_id: dict[str, float] = {}
        scores: list[tuple[float, SectionNode]] = []
        for s in self.ast.sections:
            sid = s.section_id
            if sid in excl:
                continue
            sc = self._score_section(s, q_counts, q_norm, exact_phrases, boosts, deprio, wants_mandatory)
            if sc > 0:
                score_by_id[sid] = sc
                scores.append((sc, s))

        scores.sort(key=lambda x: x[0], reverse=True)
        selected: list[SectionNode] = []
        seen_ids: set[str] = set()
        primary_picked = 0

        for _, sec in scores:
            if sec.section_id in seen_ids:
                continue
            selected.append(sec)
            seen_ids.add(sec.section_id)
            primary_picked += 1

            # Expand container parent (empty or brief intro without tables/spreadsheets) by pulling
            # its best-matching children first while keeping room for other primary matches.
            is_container = (
                sec.section_id in self.children_by_parent
                and len(sec.tables) == 0
                and len(sec.embedded_spreadsheets) == 0
                and (len(sec.paragraphs) == 0 or (len(sec.paragraphs) <= 1 and sec.char_count < 100))
            )
            if is_container:
                child_ids = [cid for cid in self.children_by_parent[sec.section_id] if cid not in excl and cid not in seen_ids]
                child_ids.sort(key=lambda cid: score_by_id.get(cid, 0.0), reverse=True)
                max_pull = 6 if primary_picked == 1 else 4
                for cid in child_ids[:max_pull]:
                    if len(selected) >= top_k + 6:
                        break
                    selected.append(self.sec_by_id[cid])
                    seen_ids.add(cid)

            if primary_picked >= top_k or len(selected) >= top_k + 6:
                break

        return selected

    def find_best_passages(
        self,
        section_id: str,
        query: str,
        keywords: list[str] | None = None,
        max_passages: int = 5,
    ) -> list[dict[str, Any]]:
        """Rank individual paragraphs within a section so citations can anchor to exact page & snippet."""
        sec = self.sec_by_id.get(section_id)
        if sec is None or not sec.paragraphs:
            return []
        kw_str = " ".join(keywords or [])
        q_counts = Counter(_tokenize_cn(f"{query} {kw_str}"))
        if not q_counts:
            return []
        exact_phrases = [_norm_for_search(k.strip()) for k in (keywords or []) if len(k.strip()) >= 2]
        q_norm = _norm_for_search(f"{query} {kw_str}")

        scored: list[tuple[float, int, str]] = []
        for idx, p_txt in enumerate(sec.paragraphs):
            p_toks = Counter(_tokenize_cn(p_txt))
            sc = 0.0
            for tok, qf in q_counts.items():
                if tok in p_toks:
                    df_val = self.df.get(tok, 1)
                    idf = math.log(1.0 + (self.N - df_val + 0.5) / (df_val + 0.5))
                    sc += idf * math.log1p(p_toks[tok]) * math.sqrt(qf)
            p_norm = _norm_for_search(p_txt)
            for ph in exact_phrases:
                if _has_unnegated_phrase(p_norm, ph, q_norm):
                    sc += 6.0
            if sc > 0:
                scored.append((sc, idx, p_txt))
        scored.sort(key=lambda x: x[0], reverse=True)
        out: list[dict[str, Any]] = []
        for sc, idx, p_txt in scored[:max_passages]:
            pg = sec.page_of_paragraph(idx)
            out.append(
                {
                    "paragraph_index": idx,
                    "page_hint": f"P{pg}" if pg else sec.page_label,
                    "text": p_txt,
                    "score": round(sc, 3),
                }
            )
        return out


_MANDATORY_LEGEND_RE = re.compile(
    r"^(?:注[：:]?|说明[：:]?|备注[：:]?)?[^。\n]{0,16}(?:标注|带有?|含|加注|打)[“\"「【\s]*[★▲*☆△][”\"」】\s]*(?:号|的|条款|项|指标|要求)?[^。\n]{0,16}(?:表示|代表|指|为|属于|系)"
)
_TABLE_HEADER_HINTS = ("序号", "编号", "标识", "指标", "项", "名称", "类别", "内容", "要求", "说明", "备注", "偏离", "满足")


def _is_table_header_row(row: list[str]) -> bool:
    non_empty = [c.strip() for c in row if c.strip()]
    if not non_empty or len(non_empty) < 2:
        return False
    if any(len(c) > 28 for c in non_empty):
        return False
    hint_hits = sum(1 for c in non_empty if any(h in c for h in _TABLE_HEADER_HINTS))
    return hint_hits >= 2


def _classify_mandatory_line(text: str) -> tuple[str, str] | None:
    """Return (marker, severity) if a clause line represents a ★/▲/invalidation mandatory requirement."""
    s = text.strip()
    if len(s) < 4:
        return None
    if _MANDATORY_LEGEND_RE.search(s):
        return None
    if "★" in s or re.search(r"【\s*\*\s*】", s):
        return ("★", "fatal")
    if "▲" in s:
        return ("▲", "important")
    m_star = MANDATORY_STAR_RE.search(s)
    if m_star:
        tok = m_star.group(0).strip()
        return (tok, "fatal" if ("★" in tok or "*" in tok) else "important")
    m_inv = MANDATORY_INVALIDATION_RE.search(s)
    if m_inv:
        return (m_inv.group(1), "fatal")
    return None


def extract_mandatory_clauses(
    tender_ast: DocumentAST,
    target_lot: str | None = None,
    skip_contract: bool = True,
) -> list[MandatoryClause]:
    """Extract all ★ / ▲ / invalidation mandatory clauses from a tender AST with exact section & page anchors."""
    excluded = build_lot_excluded_section_ids(tender_ast, target_lot, skip_contract=skip_contract)
    xls_by_id = {x.attachment_id: x for x in tender_ast.embedded_spreadsheets}
    clauses: list[MandatoryClause] = []
    seen: set[tuple[str, str]] = set()
    counter = 0

    def _record(sec: SectionNode, page_hint: str, text: str) -> None:
        nonlocal counter
        res = _classify_mandatory_line(text)
        if not res:
            return
        marker, severity = res
        key = (sec.section_id, re.sub(r"\s+", "", text)[:90])
        if key in seen:
            return
        seen.add(key)
        counter += 1
        clauses.append(
            MandatoryClause(
                clause_id=f"mand_{counter:03d}",
                marker=marker,
                severity=severity,  # type: ignore[arg-type]
                section_id=sec.section_id,
                breadcrumb=sec.breadcrumb,
                page_hint=page_hint or sec.page_label,
                text=text.strip()[:360],
            )
        )

    for sec in tender_ast.sections:
        if sec.section_id in excluded:
            continue
        _record(sec, sec.page_label, sec.title)
        for p_idx, p_txt in enumerate(sec.paragraphs):
            pg = sec.page_of_paragraph(p_idx)
            _record(sec, f"P{pg}" if pg else sec.page_label, p_txt)
        for tbl in sec.tables:
            t_hint = tbl.page_hint or sec.page_label
            for r_idx, row in enumerate(tbl.rows):
                if r_idx == 0 and _is_table_header_row(row):
                    continue
                row_txt = " | ".join(c for c in row if c.strip())
                if row_txt:
                    _record(sec, t_hint, row_txt)
        for xid in sec.embedded_spreadsheets:
            xobj = xls_by_id.get(xid)
            if not xobj:
                continue
            x_hint = xobj.page_hint or sec.page_label
            for sh in xobj.sheets:
                for r_idx, row in enumerate(sh.rows):
                    if r_idx <= sh.header_row_idx and _is_table_header_row(row):
                        continue
                    row_txt = " | ".join(c for c in row if c.strip())
                    if row_txt:
                        _record(sec, x_hint, f"[{sh.sheet_name}] {row_txt}")

    return clauses


def _truncate_preserving_mandatory(text: str, limit: int) -> str:
    """Slice text to ``limit`` chars while rescuing any ★/▲/invalidation lines from the cut tail."""
    if len(text) <= limit:
        return text
    head = text[:limit]
    tail_lines = text[limit:].splitlines()
    rescued = [ln.strip() for ln in tail_lines if _classify_mandatory_line(ln)]
    if not rescued:
        return head
    rescue_block = "\n[以下为截断尾部保留的★/▲/废标关键条款]:\n" + "\n".join(rescued[:25])
    if len(rescue_block) > 1800:
        rescue_block = rescue_block[:1800]
    head_keep = max(400, limit - len(rescue_block))
    return text[:head_keep] + rescue_block


def build_tender_digest(tender_ast: DocumentAST, target_lot: str | None = None) -> str:
    """Build a comprehensive, lot-filtered structured text of the Tender Document for Master Agent planning.

    Skips lengthy contract boilerplate (Chapter 5 '合同格式'), filters out non-target lot sections/tables
    via ``build_lot_excluded_section_ids``, and ensures ★/▲/invalidation mandatory clauses are never lost
    to per-section or total-length truncation.
    """
    excluded = build_lot_excluded_section_ids(tender_ast, target_lot, skip_contract=True)
    xls_by_id = {x.attachment_id: x for x in tender_ast.embedded_spreadsheets}
    chunks: list[str] = []
    for sec in tender_ast.sections:
        if sec.section_id in excluded:
            continue

        sec_lines = [f"\n### [{sec.section_id} | {sec.page_label}] {sec.breadcrumb}"]
        if sec.paragraphs:
            p_joined = "\n".join(sec.paragraphs)
            sec_lines.append(_truncate_preserving_mandatory(p_joined, 8500))
        for tbl in sec.tables:
            sec_lines.append(
                f"\n[表格 {tbl.table_id} ({tbl.row_count}行×{tbl.col_count}列)]:\n"
                f"{_truncate_preserving_mandatory(tbl.markdown, 8500)}"
            )
        for xid in sec.embedded_spreadsheets:
            xobj = xls_by_id.get(xid)
            if xobj:
                for sh in xobj.sheets[:4]:
                    sec_lines.append(
                        f"\n[内嵌Excel附件 {xobj.filename} / {sh.sheet_name} ({sh.row_count}行×{sh.col_count}列)]:\n"
                        f"{_truncate_preserving_mandatory(sh.markdown, 4500)}"
                    )
        chunks.append("\n".join(sec_lines))

    full_text = "\n".join(chunks)
    max_budget = 55000
    if len(full_text) <= max_budget:
        return full_text

    # Rescue any mandatory clauses from sections truncated past max_budget
    head = full_text[:max_budget]
    tail_clauses = [
        mc
        for mc in extract_mandatory_clauses(tender_ast, target_lot, skip_contract=True)
        if mc.text[:28] not in head
    ]
    if not tail_clauses:
        return head
    rescue_lines = ["\n\n### 【截断尾部保留的★/▲/废标关键条款索引】"]
    for mc in tail_clauses[:40]:
        rescue_lines.append(f"- [{mc.marker} | {mc.page_hint} | {mc.breadcrumb}] {mc.text[:220]}")
    rescue_block = "\n".join(rescue_lines)[:6000]
    return full_text[: max_budget - len(rescue_block)] + rescue_block


def build_response_outline_summary(response_ast: DocumentAST, compact: bool = True) -> str:
    """Build a full-document outline map of the Bid Response Document (compact skeleton by default)."""
    lines: list[str] = []

    def _stats(sec: SectionNode) -> tuple[str, int]:
        tbl_img_cnt = sum(len(t.media_ids) for t in sec.tables)
        img_total = len(sec.media_ids) + tbl_img_cnt
        parts: list[str] = []
        if sec.char_count:
            parts.append(f"{sec.char_count}字")
        if sec.tables:
            parts.append(f"{len(sec.tables)}表")
        if sec.embedded_spreadsheets:
            parts.append(f"{len(sec.embedded_spreadsheets)}附件表")
        if img_total:
            parts.append(f"{img_total}图")
        return (" / ".join(parts) if parts else "空"), img_total

    if not compact:
        for sec in response_ast.sections:
            indent = "  " * max(0, sec.level - 1)
            stat_str, _ = _stats(sec)
            lines.append(f"{indent}- [{sec.section_id}] {sec.title} ({sec.page_label} | {stat_str})")
        return "\n".join(lines)

    sub_buf: list[SectionNode] = []

    def _flush_subs() -> None:
        if not sub_buf:
            return
        p_starts = [s.page_start for s in sub_buf if s.page_start]
        p_ends = [s.page_end for s in sub_buf if s.page_end]
        p_s = min(p_starts) if p_starts else None
        p_e = max(p_ends) if p_ends else p_s
        p_rng = f"P{p_s}-P{p_e}" if (p_s and p_e and p_s != p_e) else (f"P{p_s}" if p_s else "")

        tot_chars = sum(s.char_count for s in sub_buf)
        tot_tbls = sum(len(s.tables) for s in sub_buf)
        tot_imgs = sum(_stats(s)[1] for s in sub_buf)
        agg_parts: list[str] = []
        if tot_chars:
            agg_parts.append(f"{tot_chars}字")
        if tot_tbls:
            agg_parts.append(f"{tot_tbls}表")
        if tot_imgs:
            agg_parts.append(f"共{tot_imgs}图")
        agg_str = " / ".join(agg_parts) if agg_parts else "空"

        # Group repeated sibling titles (e.g. 7x 社保缴纳证明) while preserving distinct sibling categories & years
        distinct_counts: dict[str, int] = {}
        distinct_display: dict[str, str] = {}
        for s in sub_buf:
            raw_t = s.title.strip()
            clean_t = _OUTLINE_PREFIX_RE.sub("", raw_t).strip() or raw_t
            m_yr = re.search(r"(20\d{2})", s.breadcrumb)
            key = f"{m_yr.group(1)}:{clean_t}" if (m_yr and m_yr.group(1) not in clean_t) else clean_t
            if key not in distinct_counts:
                distinct_counts[key] = 0
                disp = f"{m_yr.group(1)}{clean_t}" if (m_yr and m_yr.group(1) not in clean_t) else clean_t
                distinct_display[key] = disp[:18]
            distinct_counts[key] += 1

        max_distinct = 9
        shown_parts: list[str] = []
        for k in list(distinct_counts.keys())[:max_distinct]:
            cnt = distinct_counts[k]
            lbl = distinct_display[k]
            shown_parts.append(f"{lbl}×{cnt}" if cnt > 1 else lbl)
        sample_names = "、".join(shown_parts)
        if len(distinct_counts) > max_distinct:
            sample_names += f"…等{len(distinct_counts)}类"
        loc_meta = " | ".join(x for x in (p_rng, agg_str) if x)
        lines.append(f"    ↳ 子节×{len(sub_buf)} ({loc_meta}): {sample_names}")

        for sub in sub_buf:
            if PLACEHOLDER_PATTERNS.search(sub.title):
                sub_stat, _ = _stats(sub)
                lines.append(f"      - [{sub.section_id}] {sub.title} ({sub.page_label} | {sub_stat})")
        sub_buf.clear()

    for sec in response_ast.sections:
        if sec.level <= 2:
            _flush_subs()
            indent = "  " * max(0, sec.level - 1)
            stat_str, _ = _stats(sec)
            lines.append(f"{indent}- [{sec.section_id}] {sec.title} ({sec.page_label} | {stat_str})")
        else:
            sub_buf.append(sec)

    _flush_subs()
    return "\n".join(lines)


def save_ast_cache(ast: DocumentAST) -> Path:
    """Persist an updated DocumentAST JSON snapshot to AST_CACHE_DIR."""
    ensure_data_dirs()
    cache_file = AST_CACHE_DIR / f"{ast.doc_id}.json"
    cache_file.write_text(ast.model_dump_json(), encoding="utf-8")
    return cache_file


def parse_and_cache_document(
    file_path: str | Path,
    doc_role: str,
    doc_id: str,
    tender_ast_for_response: DocumentAST | None = None,
    force_reparse: bool = False,
    target_lot_override: str | None = None,
) -> DocumentAST:
    """Parse .docx or .pdf into DocumentAST, run metadata + deterministic analysis, and cache JSON on disk."""
    ensure_data_dirs()
    cache_file = AST_CACHE_DIR / f"{doc_id}.json"
    path = Path(file_path)

    if cache_file.exists() and not force_reparse:
        try:
            ast = DocumentAST.model_validate_json(cache_file.read_text(encoding="utf-8"))
            if ast.ast_version == CURRENT_AST_VERSION:
                if doc_role == "response" and tender_ast_for_response is not None:
                    run_deterministic_scanners(
                        ast, tender_ast_for_response, target_lot_override=target_lot_override
                    )
                    save_ast_cache(ast)
                return ast
        except Exception:
            pass

    ext = path.suffix.lower()
    if ext == ".docx":
        ast = parse_docx(path, doc_role=doc_role, doc_id=doc_id)
    elif ext == ".pdf":
        ast = parse_pdf(path, doc_role=doc_role, doc_id=doc_id)
    else:
        raise ValueError(f"不支持的文件格式: {ext}（目前支持 .docx 与 .pdf，老旧 .doc 请先另存为 .docx）")

    extract_document_metadata(ast)
    if doc_role == "response":
        run_deterministic_scanners(
            ast, tender_ast_for_response, target_lot_override=target_lot_override
        )

    save_ast_cache(ast)
    return ast
