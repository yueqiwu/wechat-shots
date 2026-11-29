# -*- coding: utf-8 -*-
"""交易明细：解析微信支付 / 支付宝交易明细证明 PDF，并按模板导出 DOCX。

解析思路：PDF 是文字型表格，按「文字片段坐标」还原表格：
1. 每页用 pypdf 的 visitor 收集 (文字, x, y)；
2. 在第一页找到表头行，记录各列锚点 x；
3. 每页用「交易时间」列里的日期作为行锚点，把落在该行范围内的片段归到最近列；
4. 拼接被换行拆开的单元格文字，得到结构化明细。

导出思路：模板本身是一个 .docx（默认模板随应用附带，可自定义上传）：
- 含 {{序号}} 的段落 = 每条明细重复一次的行模板；
- 其余段落只渲染一次；
- 兼容 {{笔数}} {{总金额}} {{平台}} {{时间}} {{金额}} {{交易对方}} {{交易单号}} {{商品说明}} {{交易方式}} {{交易类型}} {{开始日期}} {{结束日期}} 占位符。
渲染时直接改写模板 docx 的 word/document.xml（其余部件原样保留），因此自定义模板的字体、字号、页边距都会被完整保留。
"""
from __future__ import annotations

import copy
import os
import re
import shutil
import time
import zipfile
from datetime import datetime
from decimal import Decimal, InvalidOperation
from io import BytesIO

import pypdf
from lxml import etree

from . import paths, settings

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
W = "{%s}" % W_NS
XML_NS = "http://www.w3.org/XML/1998/namespace"

PLATFORM_WECHAT = "微信支付"
PLATFORM_ALIPAY = "支付宝"

DIR_INCOME = "income"
DIR_EXPENSE = "expense"
DIR_OTHER = "other"

TEMPLATE_KINDS = {
    DIR_INCOME: "收入明细模板.docx",
    DIR_EXPENSE: "支出明细模板.docx",
}

PLATFORM_KINDS = {PLATFORM_WECHAT: "wechat", PLATFORM_ALIPAY: "alipay"}
KIND_PLATFORMS = {"wechat": PLATFORM_WECHAT, "alipay": PLATFORM_ALIPAY}
TEMPLATE_PLATFORM_LABELS = {"wechat": "微信支付", "alipay": "支付宝"}
TEMPLATE_DIRECTIONS = (DIR_EXPENSE, DIR_INCOME)
TEMPLATE_FILES = {
    ("wechat", DIR_EXPENSE): "微信支付_支出明细模板.docx",
    ("wechat", DIR_INCOME): "微信支付_收入明细模板.docx",
    ("alipay", DIR_EXPENSE): "支付宝_支出明细模板.docx",
    ("alipay", DIR_INCOME): "支付宝_收入明细模板.docx",
}
DEFAULT_PLATFORM_TEXTS = {
    ("wechat", DIR_EXPENSE): [
        "我微信一共转账{{笔数}}笔，共计{{总金额}}元；",
        "{{序号}}、{{时间}}，我通过微信向对方转账{{金额}}元，交易对方：{{交易对方}}，交易单号：{{交易单号}}。",
    ],
    ("alipay", DIR_EXPENSE): [
        "我支付宝一共转账{{笔数}}笔，共计{{总金额}}元；",
        "{{序号}}、{{时间}}，我通过支付宝向对方转账{{金额}}元，交易对方：{{交易对方}}，交易单号：{{交易单号}}，商品说明：{{商品说明}}。",
    ],
    ("wechat", DIR_INCOME): [
        "我微信一共收到{{笔数}}笔，共计{{总金额}}元；",
        "{{序号}}、{{时间}}，对方向我微信转账{{金额}}元，交易对方：{{交易对方}}，交易单号：{{交易单号}}。",
    ],
    ("alipay", DIR_INCOME): [
        "我支付宝一共收到{{笔数}}笔，共计{{总金额}}元；",
        "{{序号}}、{{时间}}，对方向我支付宝转账{{金额}}元，交易对方：{{交易对方}}，交易单号：{{交易单号}}，商品说明：{{商品说明}}。",
    ],
}


def _check_platform_direction(platform, direction):
    platform = (platform or "").strip().lower()
    if platform not in TEMPLATE_PLATFORM_LABELS:
        raise BillError("未知的模板平台，请选择微信或支付宝。")
    if direction not in TEMPLATE_DIRECTIONS:
        raise BillError("未知的模板类型，请选择收入或支出。")
    return platform, direction


DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
TIME_RE = re.compile(r"^(\d{2}):(\d{2}):(\d{2})$")
FOOTER_RE = re.compile(r"^第\s*\d+\s*页\s*/\s*共\s*\d+\s*页$")
# 表格下方的说明/备注段落：出现在明细之后、通常从最左列开始的长句
NOTE_STRONG_RE = re.compile(r"^(?:说明|注[:：]|特别提示|备注[:：])")
NOTE_WEAK_RE = re.compile(r"^\d{1,2}[.、]\s*\S")
NOTE_MIN_LEN = 15


class BillError(Exception):
    """可展示给用户的错误。"""


# --------------------------------------------------------------------------
# 表头定义
# --------------------------------------------------------------------------

FORMATS = {
    "wechat": {
        "markers": ("微信支付交易明细证明", "交易单号"),
        "headers": [
            "交易单号", "交易时间", "交易类型", "收/支/其他",
            "交易方式", "金额(元)", "交易对方", "商户单号",
        ],
        "date_col": "交易时间",
        "fields": {
            "order_id": "交易单号",
            "time": "交易时间",
            "type": "交易类型",
            "direction": "收/支/其他",
            "method": "交易方式",
            "amount": "金额(元)",
            "counterparty": "交易对方",
            "merchant_order": "商户单号",
        },
    },
    "alipay": {
        "markers": ("交易流水证明", "收/付款方式"),
        "headers": [
            "收/支", "交易对方", "商品说明", "收/付款方式",
            "金额", "交易订单号", "商家订单号", "交易时间",
        ],
        "date_col": "交易时间",
        "fields": {
            "direction": "收/支",
            "counterparty": "交易对方",
            "product": "商品说明",
            "method": "收/付款方式",
            "amount": "金额",
            "order_id": "交易订单号",
            "merchant_order": "商家订单号",
            "time": "交易时间",
        },
    },
}


# --------------------------------------------------------------------------
# PDF 还原为表格
# --------------------------------------------------------------------------

def _page_fragments(page):
    out = []

    def visitor(text, cm, tm, font_dict, font_size):
        text = text.strip()
        if not text:
            return
        try:
            x = float(tm[4])
            y = float(tm[5])
        except (TypeError, IndexError):
            return
        out.append({"text": text, "x": x, "y": y})

    page.extract_text(visitor_text=visitor)
    return out


def _detect_format(pages_text):
    for key, spec in FORMATS.items():
        if all(marker in pages_text for marker in spec["markers"]):
            return key
    raise BillError("无法识别该 PDF：请上传「微信支付交易明细证明」或「支付宝交易流水证明」原文件。")


def _find_header(fragments, spec):
    """找到表头行，返回 (header_y, {列名: x})。"""
    by_y = {}
    for frag in fragments:
        key = round(frag["y"], 1)
        by_y.setdefault(key, []).append(frag)
    wanted = set(spec["headers"])
    for y in sorted(by_y, reverse=True):
        texts = {f["text"] for f in by_y[y]}
        if len(wanted & texts) >= len(wanted) - 1:
            anchors = {}
            for frag in by_y[y]:
                if frag["text"] in wanted:
                    anchors[frag["text"]] = frag["x"]
            missing = wanted - set(anchors)
            if missing:
                raise BillError("表头解析失败，缺少列：%s" % "、".join(sorted(missing)))
            return y, anchors
    raise BillError("PDF 中没有找到明细表头，可能不是受支持的交易明细证明。")


def _nearest_anchor(x, anchors):
    return min(anchors, key=lambda label: abs(anchors[label] - x))


def _join_cell(parts):
    """把换行拆开的单元格片段拼起来（按行从上到下、同一行从左到右）。"""
    if not parts:
        return ""
    parts = sorted(parts, key=lambda p: (-p["y"], p["x"]))
    return "".join(p["text"] for p in parts).strip()


def _to_amount(text):
    cleaned = text.replace(",", "").replace("￥", "").replace("元", "").strip()
    if not cleaned:
        return Decimal("0")
    try:
        return Decimal(cleaned)
    except InvalidOperation:
        raise BillError("金额格式无法识别：%r" % text)


def _split_datetime(text):
    """从交易时间单元格里拆出日期与时间（PDF 换行后两段会直接拼在一起）。"""
    m = re.search(r"(\d{4}-\d{2}-\d{2})", text)
    if not m:
        raise BillError("交易时间解析失败：%r" % text)
    date = m.group(1)
    m2 = re.search(r"(\d{2}:\d{2}:\d{2})", text)
    time = m2.group(1) if m2 else "00:00:00"
    return "%s %s" % (date, time)


def _page_rows(page, spec, anchors):
    fragments = _page_fragments(page)
    header_y = None
    if anchors is None:
        header_y, anchors = _find_header(fragments, spec)
    bottom = None
    for frag in fragments:
        if FOOTER_RE.match(frag["text"]):
            bottom = frag["y"] if bottom is None else max(bottom, frag["y"])
    date_col = spec["date_col"]

    usable = []
    for frag in fragments:
        if header_y is not None and frag["y"] >= header_y - 1.5:
            continue
        if bottom is not None and frag["y"] <= bottom + 1e-6:
            continue
        frag["col"] = _nearest_anchor(frag["x"], anchors)
        usable.append(frag)

    # 表格底部：明细之后若出现「说明：…」「1. 本证明…」等长段落，则整段不算表格内容
    note_top = None
    for frag in usable:
        text = frag["text"]
        matched = NOTE_STRONG_RE.match(text) or (len(text) >= NOTE_MIN_LEN and NOTE_WEAK_RE.match(text))
        if matched:
            if note_top is None or frag["y"] > note_top:
                note_top = frag["y"]
    if note_top is not None:
        usable = [frag for frag in usable if frag["y"] > note_top + 0.5]

    date_anchors = sorted(
        (f["y"] for f in usable if f["col"] == date_col and DATE_RE.match(f["text"])),
        reverse=True,
    )
    rows = []
    for idx, y0 in enumerate(date_anchors):
        y1 = date_anchors[idx + 1] if idx + 1 < len(date_anchors) else float("-inf")
        cells = {}
        for frag in usable:
            if y1 < frag["y"] <= y0 + 1.0:
                cells.setdefault(frag["col"], []).append(frag)
        rows.append({label: _join_cell(parts) for label, parts in cells.items()})
    return anchors, rows


def parse_pdf(path, platform=None):
    """解析单个 PDF，返回 (平台, 行列表)。"""
    try:
        reader = pypdf.PdfReader(path)
    except Exception as exc:  # noqa: BLE001
        raise BillError("PDF 打开失败：%s" % exc)
    if not reader.pages:
        raise BillError("PDF 内容为空。")
    first_text = reader.pages[0].extract_text() or ""
    fmt = platform or _detect_format(first_text)
    spec = FORMATS[fmt]
    anchors = None
    raw_rows = []
    for page in reader.pages:
        anchors, page_rows = _page_rows(page, spec, anchors)
        raw_rows.extend(page_rows)

    rows = []
    f = spec["fields"]
    for raw in raw_rows:
        direction = normalize_direction(raw.get(f["direction"], ""))
        time_text = _split_datetime(raw.get(f["time"], ""))
        amount = _to_amount(raw.get(f["amount"], ""))
        row = {
            "platform": PLATFORM_WECHAT if fmt == "wechat" else PLATFORM_ALIPAY,
            "time": time_text,
            "direction": direction,
            "amount": amount,
            "counterparty": raw.get(f["counterparty"], "").strip(),
            "method": raw.get(f["method"], "").strip(),
            "order_id": raw.get(f["order_id"], "").strip(),
            "merchant_order": raw.get(f["merchant_order"], "").strip(),
            "product": raw.get(f.get("product", ""), "").strip(),
            "type": raw.get(f.get("type", ""), "").strip(),
        }
        if not row["counterparty"] and not row["order_id"]:
            continue
        rows.append(row)
    rows.sort(key=lambda r: r["time"])
    deduped = []
    seen = set()
    for row in rows:
        key = (row["platform"], row["order_id"] or "%s|%s|%s" % (row["time"], row["amount"], row["counterparty"]))
        if key in seen:
            continue
        seen.add(key)
        deduped.append(row)
    return fmt, deduped


def normalize_direction(text):
    t = (text or "").replace(" ", "")
    if t in ("收入", "收"):
        return DIR_INCOME
    if t in ("支出", "支"):
        return DIR_EXPENSE
    if "不计" in t or t in ("其他", "不计收支"):
        return DIR_OTHER
    if not t:
        return DIR_OTHER
    return DIR_OTHER


def direction_label(direction):
    return {DIR_INCOME: "收入", DIR_EXPENSE: "支出", DIR_OTHER: "不计收支"}[direction]


# --------------------------------------------------------------------------
# 会话：解析结果（预览 / 导出）
# --------------------------------------------------------------------------

class BillSession:
    """当前会话里导入的明细：按来源（微信/支付宝）分别保存，重新导入会替换旧来源。"""

    def __init__(self):
        self.sources = {}  # kind -> {"name": str, "format": str, "rows": [row]}

    def clear(self):
        self.sources = {}

    def set_source(self, kind, name, fmt, rows):
        self.sources[kind] = {"name": name, "format": fmt, "rows": rows}

    def remove_source(self, kind):
        self.sources.pop(kind, None)

    @property
    def rows(self):
        merged = []
        for kind in ("wechat", "alipay"):
            source = self.sources.get(kind)
            if source:
                merged.extend(source["rows"])
        merged.sort(key=lambda r: r["time"])
        return merged

    def source_list(self):
        out = []
        for kind in ("wechat", "alipay"):
            source = self.sources.get(kind)
            if not source:
                continue
            out.append({
                "kind": kind,
                "name": source["name"],
                "format": source["format"],
                "rows": len(source["rows"]),
            })
        return out

    def summary(self):
        income = [r for r in self.rows if r["direction"] == DIR_INCOME]
        expense = [r for r in self.rows if r["direction"] == DIR_EXPENSE]
        other = [r for r in self.rows if r["direction"] == DIR_OTHER]
        return {
            "total": len(self.rows),
            "incomeCount": len(income),
            "incomeAmount": str(sum((r["amount"] for r in income), Decimal("0"))),
            "expenseCount": len(expense),
            "expenseAmount": str(sum((r["amount"] for r in expense), Decimal("0"))),
            "otherCount": len(other),
        }

    def preview(self):
        rows = []
        for idx, row in enumerate(self.rows):
            item = dict(row)
            item["id"] = idx
            item["amount"] = format_amount(row["amount"])
            item["directionLabel"] = direction_label(row["direction"])
            item["timeDisplay"] = format_time_display(row["time"])
            rows.append(item)
        return rows


SESSION = BillSession()


def format_amount(value):
    amount = value if isinstance(value, Decimal) else Decimal(str(value))
    text = format(amount, "f")
    if "." not in text:
        text += ".00"
    return text


def format_time_display(text):
    try:
        dt = datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return text
    return "%d年%d月%d日%02d:%02d:%02d" % (dt.year, dt.month, dt.day, dt.hour, dt.minute, dt.second)


def format_time_cn(text):
    try:
        dt = datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return text
    return "%d年%d月%d日%02d时%02d分%02d秒" % (dt.year, dt.month, dt.day, dt.hour, dt.minute, dt.second)


# --------------------------------------------------------------------------
# DOCX 模板渲染
# --------------------------------------------------------------------------

def _read_paragraph_text(p):
    chunks = []
    for node in p.iter(W + "t"):
        chunks.append(node.text or "")
    return "".join(chunks)


def _set_paragraph_text(p, text):
    """保留段落属性与第一个 run 的样式，把文字整体替换掉。"""
    runs = p.findall(W + "r")
    rpr = None
    if runs:
        first_rpr = runs[0].find(W + "rPr")
        if first_rpr is not None:
            rpr = copy.deepcopy(first_rpr)
        for run in runs:
            p.remove(run)
    for child in list(p):
        if child.tag in (W + "hyperlink", W + "fldSimple"):
            p.remove(child)
    run = etree.SubElement(p, W + "r")
    if rpr is not None:
        run.append(rpr)
    t = etree.SubElement(run, W + "t")
    if text.startswith(" ") or text.endswith(" "):
        t.set("{%s}space" % XML_NS, "preserve")
    t.text = text


def _load_template(template_path):
    with zipfile.ZipFile(template_path) as zf:
        try:
            doc_xml = zf.read("word/document.xml")
        except KeyError:
            raise BillError("模板不是有效的 DOCX 文件：缺少 word/document.xml")
    root = etree.fromstring(doc_xml)
    body = root.find(W + "body")
    if body is None:
        raise BillError("模板 DOCX 结构异常：缺少 w:body")
    children = list(body)
    sect_pr = children[-1] if children and children[-1].tag == W + "sectPr" else None
    paragraphs = [c for c in children if c.tag == W + "p"]
    return root, body, paragraphs, sect_pr


def _split_template(paragraphs):
    """把模板切成：正文段（表头） / 明细行模板 / 结尾段。

    明细行模板可以有多段（用 {{序号}} 区分）：含 {{商品说明}} 的那段用于支付宝，
    不含的那段用于微信；只有一段时两端通用（兼容旧模板）。
    """
    item_indices = [idx for idx, p in enumerate(paragraphs) if "{{序号}}" in _read_paragraph_text(p)]
    if not item_indices:
        raise BillError("模板里缺少明细行占位符：请在模板中放一行包含 {{序号}} 的段落，用于逐条生成明细。")
    first, last = item_indices[0], item_indices[-1]
    if last - first + 1 != len(item_indices):
        # 占位行不连续：只把最后一段当作明细行，前面的占位段按正文处理（兼容旧模板）
        first = last = item_indices[-1]
    item_templates = []
    for p in paragraphs[first:last + 1]:
        text = _read_paragraph_text(p)
        if "{{序号}}" in text:
            item_templates.append({"p": p, "text": text})
    return paragraphs[:first], item_templates, paragraphs[last + 1:]


def _pick_item_template(item_templates, want_product):
    if len(item_templates) <= 1:
        return item_templates[0]
    for item in item_templates:
        if ("{{商品说明}}" in item["text"]) == bool(want_product):
            return item
    return item_templates[0]


def _fill_template_content(template_path, sections):
    """按「段」渲染模板：每个 section 会重复一遍表头 + 各自明细行。

    sections = [{"header": {...}, "items": [{"values": {...}, "want_product": bool}, ...]}, ...]
    合并导出时一个文档里放两个 section（支付宝、微信），表头数字各自独立。
    """
    root, body, paragraphs, sect_pr = _load_template(template_path)
    header_paras, item_templates, footer_paras = _split_template(paragraphs)
    new_body = etree.Element(W + "body")
    nsmap = body.nsmap
    for s_index, section in enumerate(sections):
        if s_index:
            new_body.append(etree.Element(W + "p"))
        header_values = section.get("header") or {}
        for p in header_paras:
            text = _read_paragraph_text(p)
            clone = copy.deepcopy(p)
            new_body.append(clone)
            rendered = _render_text(text, header_values)
            if rendered != text:
                _set_paragraph_text(clone, rendered)
        for item in section.get("items") or []:
            item_t = _pick_item_template(item_templates, item.get("want_product"))
            clone = copy.deepcopy(item_t["p"])
            new_body.append(clone)
            _set_paragraph_text(clone, _render_text(item_t["text"], item.get("values") or {}))
    if footer_paras:
        header_values = (sections[0].get("header") if sections else {}) or {}
        for p in footer_paras:
            text = _read_paragraph_text(p)
            clone = copy.deepcopy(p)
            new_body.append(clone)
            rendered = _render_text(text, header_values)
            if rendered != text:
                _set_paragraph_text(clone, rendered)
    if sect_pr is not None:
        new_body.append(copy.deepcopy(sect_pr))
    for key, value in nsmap.items():
        if key is not None:
            pass
    root.replace(body, new_body)
    new_doc = etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)

    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as out:
        with zipfile.ZipFile(template_path) as src:
            for info in src.infolist():
                data = src.read(info.filename)
                if info.filename == "word/document.xml":
                    data = new_doc
                out.writestr(info, data)
    return buffer.getvalue()


def _render_text(text, values):
    rendered = text
    for key, value in values.items():
        rendered = rendered.replace("{{%s}}" % key, value)
    return rendered


def _header_values(rows):
    total = sum((r["amount"] for r in rows), Decimal("0"))
    return {
        "笔数": str(len(rows)),
        "总金额": format_amount(total),
        "开始日期": format_time_display(rows[0]["time"]).split(" ")[0] if rows else "",
        "结束日期": format_time_display(rows[-1]["time"]).split(" ")[0] if rows else "",
    }


def _item_values(row, idx):
    return {
        "序号": str(idx),
        "平台": row["platform"],
        "平台简称": PLATFORM_SHORT.get(row["platform"], row["platform"]),
        "时间": format_time_cn(row["time"]),
        "时间日期": row["time"][:10],
        "金额": format_amount(row["amount"]),
        "交易对方": row["counterparty"],
        "交易单号": row["order_id"],
        "商品说明": row["product"] or row["type"] or "—",
        "交易方式": row["method"],
        "交易类型": row["type"],
    }


def _sections_payload(sections):
    """把 [{"rows": [...]}, ...] 渲染成模板段落数据。"""
    payload = []
    for section in sections:
        rows = section.get("rows") or []
        items = []
        for idx, row in enumerate(rows, start=1):
            items.append({
                "values": _item_values(row, idx),
                "want_product": row.get("platform") == PLATFORM_ALIPAY,
            })
        payload.append({"header": _header_values(rows), "items": items})
    return payload


def build_docx_sections(template_path, sections, out_path):
    """sections: [{"rows": [...]}, ...]，每个 section 独立表头（用于合并文档）。"""
    data = _fill_template_content(template_path, _sections_payload(sections))
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "wb") as fh:
        fh.write(data)
    return out_path


def _sections_text(template_path, sections):
    """按模板把同一批明细渲染成纯文本（与 DOCX 文案一致，一行一段）。"""
    payload = _sections_payload(sections)
    _root, _body, paragraphs, _sect_pr = _load_template(template_path)
    header_paras, item_templates, footer_paras = _split_template(paragraphs)
    lines = []
    for s_index, section in enumerate(payload):
        if s_index:
            lines.append("")
        header_values = section.get("header") or {}
        for p in header_paras:
            lines.append(_render_text(_read_paragraph_text(p), header_values))
        for item in section.get("items") or []:
            item_t = _pick_item_template(item_templates, item.get("want_product"))
            lines.append(_render_text(item_t["text"], item.get("values") or {}))
    if footer_paras:
        header_values = (payload[0].get("header") if payload else {}) or {}
        for p in footer_paras:
            lines.append(_render_text(_read_paragraph_text(p), header_values))
    return "\r\n".join(line.rstrip() for line in lines) + "\r\n"


def build_txt_sections(template_path, sections, out_path):
    """生成 UTF-8（带 BOM）纯文本，Windows 记事本可直接打开。"""
    text = _sections_text(template_path, sections)
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "w", encoding="utf-8-sig", newline="") as fh:
        fh.write(text)
    return out_path


def build_docx(template_path, direction, rows, out_path, platform=None):
    """单段文档（分开导出）：rows 已按方向/平台过滤好。"""
    return build_docx_sections(template_path, [{"rows": rows}], out_path)


# --------------------------------------------------------------------------
# 模板路径管理
# --------------------------------------------------------------------------
# --------------------------------------------------------------------------
# 模板与导出（给 api.py / 前端用）
# --------------------------------------------------------------------------

def _assets_template_dir():
    return os.path.join(paths.resource_path("assets"), "bill-templates")


def _custom_template_dir():
    return os.path.join(paths.data_dir(), "bill-templates")


def ensure_templates():
    """确保微信/支付宝各自的默认模板存在（旧版按方向合一的模板会被新模板取代）。"""
    target = _assets_template_dir()
    os.makedirs(target, exist_ok=True)
    for key, filename in TEMPLATE_FILES.items():
        path = os.path.join(target, filename)
        outdated = True
        if os.path.isfile(path):
            try:
                texts = read_template_text(path)
                first = (texts[0] if texts else "")
                outdated = "一共" not in first
            except Exception:  # noqa: BLE001 - 模板损坏时直接重建
                outdated = True
        if outdated:
            write_text_template(path, list(DEFAULT_PLATFORM_TEXTS[key]))
    for legacy in TEMPLATE_KINDS.values():
        legacy_path = os.path.join(target, legacy)
        if os.path.isfile(legacy_path):
            try:
                os.remove(legacy_path)
            except OSError:
                pass
    return target


def _validate_template(path):
    try:
        with zipfile.ZipFile(path) as zf:
            data = zf.read("word/document.xml")
    except (KeyError, zipfile.BadZipFile):
        raise BillError("模板不是有效的 DOCX 文件，请上传 .docx 模板。")
    try:
        root = etree.fromstring(data)
    except etree.XMLSyntaxError:
        raise BillError("模板 DOCX 结构异常。")
    body = root.find(W + "body")
    if body is None:
        raise BillError("模板 DOCX 结构异常：缺少 w:body")
    for p in body.iter(W + "p"):
        if "{{序号}}" in _read_paragraph_text(p):
            return True
    raise BillError("模板里缺少明细行占位符 {{序号}}，请参考默认模板修改后再上传。")


def template_state():
    ensure_templates()
    out = {}
    for platform in TEMPLATE_PLATFORM_LABELS:
        out[platform] = {}
        for direction in TEMPLATE_DIRECTIONS:
            filename = TEMPLATE_FILES[(platform, direction)]
            builtin_path = os.path.join(_assets_template_dir(), filename)
            custom_path = os.path.join(_custom_template_dir(), filename)
            legacy_custom = os.path.join(_custom_template_dir(), TEMPLATE_KINDS[direction])
            custom = os.path.isfile(custom_path)
            legacy = False
            if not custom and os.path.isfile(legacy_custom):
                custom = True
                legacy = True
                custom_path = legacy_custom
            out[platform][direction] = {
                "builtin": os.path.isfile(builtin_path),
                "custom": custom,
                "legacy": legacy,
                "path": custom_path if custom else builtin_path,
                "updatedAt": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(os.path.getmtime(custom_path))) if custom else "",
            }
    return out


def resolve_template(platform, direction):
    platform, direction = _check_platform_direction(platform, direction)
    ensure_templates()
    custom_path = os.path.join(_custom_template_dir(), TEMPLATE_FILES[(platform, direction)])
    if os.path.isfile(custom_path):
        return custom_path, True
    legacy_custom = os.path.join(_custom_template_dir(), TEMPLATE_KINDS[direction])
    if os.path.isfile(legacy_custom):
        return legacy_custom, True
    builtin = os.path.join(_assets_template_dir(), TEMPLATE_FILES[(platform, direction)])
    if os.path.isfile(builtin):
        return builtin, False
    legacy_builtin = os.path.join(_assets_template_dir(), TEMPLATE_KINDS[direction])
    if os.path.isfile(legacy_builtin):
        return legacy_builtin, False
    raise BillError("默认模板缺失，请重新安装或恢复默认模板")


def install_custom_template(platform, direction, src_path):
    platform, direction = _check_platform_direction(platform, direction)
    if not src_path or not os.path.isfile(src_path):
        raise BillError("模板文件不存在或已被移动")
    _validate_template(src_path)
    os.makedirs(_custom_template_dir(), exist_ok=True)
    shutil.copyfile(src_path, os.path.join(_custom_template_dir(), TEMPLATE_FILES[(platform, direction)]))
    return template_state()[platform][direction]


def reset_custom_template(platform, direction):
    platform, direction = _check_platform_direction(platform, direction)
    for filename in (TEMPLATE_FILES[(platform, direction)], TEMPLATE_KINDS[direction]):
        path = os.path.join(_custom_template_dir(), filename)
        if os.path.isfile(path):
            try:
                os.remove(path)
            except OSError as exc:
                raise BillError("恢复默认模板失败：%s" % exc)
    return template_state()[platform][direction]


def custom_template_dir():
    os.makedirs(_custom_template_dir(), exist_ok=True)
    return _custom_template_dir()


def copy_builtin_template(platform, direction, target_dir):
    platform, direction = _check_platform_direction(platform, direction)
    ensure_templates()
    os.makedirs(target_dir, exist_ok=True)
    filename = TEMPLATE_FILES[(platform, direction)]
    src = os.path.join(_assets_template_dir(), filename)
    if not os.path.isfile(src):
        raise BillError("默认模板缺失，请重新安装或恢复默认模板")
    dst = os.path.join(target_dir, filename)
    shutil.copyfile(src, dst)
    return dst


def template_text_payload(platform, direction):
    platform, direction = _check_platform_direction(platform, direction)
    path, is_custom = resolve_template(platform, direction)
    texts = read_template_text(path)
    info = template_state()[platform][direction]
    return {
        "ok": True,
        "platform": platform,
        "direction": direction,
        "custom": bool(is_custom),
        "texts": texts,
        "text": "\n".join(texts),
        "updatedAt": info.get("updatedAt", ""),
        "placeholders": state()["placeholders"],
        "templateTip": state()["templateTip"],
    }


_ALLOWED_PLACEHOLDER_RE = re.compile(r"\{\{[^{}]{1,24}\}\}")


def save_template_text_payload(platform, direction, text):
    """把页面上直接编辑的模板文本保存为自定义模板（DOCX 默认排版）。"""
    platform, direction = _check_platform_direction(platform, direction)
    raw = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = [line.strip() for line in raw.split("\n")]
    lines = [line for line in lines if line]
    if len(lines) < 2:
        raise BillError("模板至少要有一行说明和一行明细行，请参考模板说明。")
    if not any("{{序号}}" in line for line in lines):
        raise BillError("模板里缺少明细行占位符 {{序号}}，请至少保留一行含 {{序号}} 的明细行。")
    allowed = set(state()["placeholders"])
    found = set(_ALLOWED_PLACEHOLDER_RE.findall("\n".join(lines)))
    unknown = sorted(found - allowed)
    if unknown:
        raise BillError("模板里有不认识的占位符：%s（可用占位符见页面提示）" % "、".join(unknown))
    ensure_templates()
    os.makedirs(_custom_template_dir(), exist_ok=True)
    path = os.path.join(_custom_template_dir(), TEMPLATE_FILES[(platform, direction)])
    write_text_template(path, lines)
    return {
        "ok": True,
        "platform": platform,
        "direction": direction,
        "template": template_state()[platform][direction],
        "state": state(),
        "message": "模板已保存",
    }


def _output_dir(payload):
    explicit = (payload.get("dir") or "").strip()
    if explicit and os.path.isdir(explicit):
        return explicit
    configured = (settings.load().get("output_dir") or "").strip()
    if configured and os.path.isdir(configured):
        return configured
    default_dir = paths.default_export_dir()
    if default_dir and os.path.isdir(default_dir):
        return default_dir
    default_dir = paths.default_export_dir()
    if default_dir and os.path.isdir(default_dir):
        return default_dir
    fallback = os.path.join(paths.data_dir(), "exports")
    os.makedirs(fallback, exist_ok=True)
    return fallback


def import_pdf(path, name, kind=None):
    """解析一份 PDF 并放进会话；kind=wechat/alipay 用于覆盖同来源的旧数据。"""
    fmt, rows = parse_pdf(path)
    if kind is None:
        kind = fmt
    if kind not in ("wechat", "alipay"):
        raise BillError("无法识别该 PDF：请上传微信支付或支付宝的交易明细证明。")
    if fmt != kind:
        raise BillError("上传的文件与所选来源不一致：这是「%s」的明细。" % (
            "微信支付" if fmt == "wechat" else "支付宝"))
    SESSION.set_source(kind, name or os.path.basename(path), fmt, rows)
    return {"kind": kind, "format": fmt, "name": name or os.path.basename(path), "rows": len(rows)}


def _platform_summary():
    rows = SESSION.rows
    out = []
    for platform in (PLATFORM_WECHAT, PLATFORM_ALIPAY):
        subset = [row for row in rows if row["platform"] == platform]
        expense = [row for row in subset if row["direction"] == DIR_EXPENSE]
        income = [row for row in subset if row["direction"] == DIR_INCOME]
        out.append({
            "platform": platform,
            "label": PLATFORM_SHORT.get(platform, platform),
            "total": len(subset),
            "expenseCount": len(expense),
            "expenseAmount": format_amount(sum((row["amount"] for row in expense), Decimal("0"))),
            "incomeCount": len(income),
            "incomeAmount": format_amount(sum((row["amount"] for row in income), Decimal("0"))),
        })
    return out


def state():
    ensure_templates()
    rows = SESSION.preview()
    return {
        "ok": True,
        "hasData": bool(rows),
        "sources": SESSION.source_list(),
        "summary": SESSION.summary(),
        "rows": rows,
        "templates": template_state(),
        "templatePlatforms": [
            {"key": key, "label": TEMPLATE_PLATFORM_LABELS[key]} for key in ("wechat", "alipay")
        ],
        "outputDir": _output_dir({}),
        "placeholders": [
            "{{笔数}}", "{{总金额}}", "{{开始日期}}", "{{结束日期}}", "{{序号}}", "{{平台}}", "{{平台简称}}",
            "{{时间}}", "{{时间日期}}", "{{金额}}", "{{交易对方}}", "{{交易单号}}",
            "{{商品说明}}", "{{交易方式}}", "{{交易类型}}",
        ],
        "platforms": _platform_summary(),
        "exportTip": "分开导出：微信、支付宝各自一个文档；合并导出：同一方向合成一个文档，文档内按支付宝、微信分段。",
        "templateTip": "微信、支付宝模板分开设置，各有「收入」「支出」两份；含 {{序号}} 的段落会按每条明细重复。微信模板不用写 {{商品说明}}，支付宝模板可包含它。",
    }


def _section_paragraphs(template_path, rows, want_product):
    """按模板生成一个平台段的段落 XML（表头 + 每条明细 + 结尾）。"""
    _root, _body, paragraphs, _sect = _load_template(template_path)
    header_paras, item_templates, footer_paras = _split_template(paragraphs)
    header_values = _header_values(rows)
    out = []
    for p in header_paras:
        clone = copy.deepcopy(p)
        text = _read_paragraph_text(p)
        rendered = _render_text(text, header_values)
        if rendered != text:
            _set_paragraph_text(clone, rendered)
        out.append(clone)
    for idx, row in enumerate(rows, start=1):
        item = _pick_item_template(item_templates, want_product)
        clone = copy.deepcopy(item["p"])
        _set_paragraph_text(clone, _render_text(item["text"], _item_values(row, idx)))
        out.append(clone)
    for p in footer_paras:
        clone = copy.deepcopy(p)
        text = _read_paragraph_text(p)
        rendered = _render_text(text, header_values)
        if rendered != text:
            _set_paragraph_text(clone, rendered)
        out.append(clone)
    return out


def _docx_bytes_multi(specs):
    """specs=[{template, rows, want_product}]；按顺序拼接成同一个 DOCX。"""
    base_root = base_body = sect_pr = None
    paras = []
    for index, spec in enumerate(specs):
        root, body, _paragraphs, sect = _load_template(spec["template"])
        if base_root is None:
            base_root, base_body, sect_pr = root, body, sect
        if index:
            paras.append(etree.Element(W + "p"))
        paras.extend(_section_paragraphs(spec["template"], spec["rows"], spec.get("want_product", False)))
    new_body = etree.Element(W + "body")
    for p in paras:
        new_body.append(p)
    if sect_pr is not None:
        new_body.append(copy.deepcopy(sect_pr))
    base_root.replace(base_body, new_body)
    new_doc = etree.tostring(base_root, xml_declaration=True, encoding="UTF-8", standalone=True)
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as out:
        with zipfile.ZipFile(specs[0]["template"]) as src_zip:
            for info in src_zip.infolist():
                data = src_zip.read(info.filename)
                if info.filename == "word/document.xml":
                    data = new_doc
                out.writestr(info, data)
    return buffer.getvalue()


def build_docx_multi(specs, out_path):
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "wb") as fh:
        fh.write(_docx_bytes_multi(specs))
    return out_path


def build_txt_multi(specs, out_path):
    blocks = []
    for spec in specs:
        _root, _body, paragraphs, _sect = _load_template(spec["template"])
        header_paras, item_templates, footer_paras = _split_template(paragraphs)
        header_values = _header_values(spec["rows"])
        lines = []
        for p in header_paras:
            lines.append(_render_text(_read_paragraph_text(p), header_values))
        for idx, row in enumerate(spec["rows"], start=1):
            item = _pick_item_template(item_templates, spec.get("want_product", False))
            lines.append(_render_text(item["text"], _item_values(row, idx)))
        for p in footer_paras:
            lines.append(_render_text(_read_paragraph_text(p), header_values))
        blocks.append("\r\n".join(line.rstrip() for line in lines))
    text = "\r\n\r\n".join(blocks) + "\r\n"
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "w", encoding="utf-8-sig", newline="") as fh:
        fh.write(text)
    return out_path


def export(payload):
    rows = SESSION.rows
    if not rows:
        raise BillError("还没有导入交易明细，请先上传微信/支付宝的明细证明 PDF。")
    exclude_ids = set()
    for value in payload.get("excludeIds") or []:
        try:
            exclude_ids.add(int(value))
        except (TypeError, ValueError):
            continue
    kept = [row for idx, row in enumerate(rows) if idx not in exclude_ids]
    directions = payload.get("directions") or [DIR_EXPENSE, DIR_INCOME]
    mode = payload.get("mode") or "split"
    if mode not in ("split", "merge"):
        mode = "split"
    fmt = str(payload.get("format") or "docx").lower()
    if fmt not in ("docx", "txt"):
        fmt = "docx"
    ext = "docx" if fmt == "docx" else "txt"
    out_dir = _output_dir(payload)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    files = []
    custom_used = False

    def unique_target(name):
        target = os.path.join(out_dir, name)
        index = 1
        base_name, base_ext = os.path.splitext(name)
        while os.path.exists(target):
            index += 1
            target = os.path.join(out_dir, "%s_%d%s" % (base_name, index, base_ext))
        return target, os.path.basename(target)

    def build_specs(platform_rows, direction):
        nonlocal custom_used
        specs = []
        for kind in ("alipay", "wechat"):
            platform = KIND_PLATFORMS[kind]
            subset_rows = [row for row in platform_rows if row["platform"] == platform]
            if not subset_rows:
                continue
            template_path, is_custom = resolve_template(kind, direction)
            custom_used = custom_used or is_custom
            specs.append({
                "template": template_path,
                "rows": subset_rows,
                "want_product": kind == "alipay",
                "platform": platform,
                "kind": kind,
            })
        return specs

    def write_specs(specs, target):
        if fmt == "txt":
            return build_txt_multi(specs, target)
        return build_docx_multi(specs, target)

    for direction in directions:
        if direction not in (DIR_INCOME, DIR_EXPENSE):
            continue
        label = "收入" if direction == DIR_INCOME else "支出"
        subset = [row for row in kept if row["direction"] == direction]
        if not subset:
            files.append({
                "direction": direction, "label": label, "count": 0, "amount": "0.00",
                "path": "", "name": "", "skipped": True, "mode": mode, "format": fmt,
            })
            continue
        specs = build_specs(subset, direction)
        if not specs:
            continue
        if mode == "merge":
            name = "微信支付宝合并_%s明细_%s.%s" % (label, stamp, ext)
            target, name = unique_target(name)
            write_specs(specs, target)
            files.append({
                "direction": direction,
                "label": label,
                "count": len(subset),
                "amount": format_amount(sum((row["amount"] for row in subset), Decimal("0"))),
                "path": target,
                "name": name,
                "skipped": False,
                "mode": mode, "format": fmt,
                "platform": "merged",
                "platformLabel": "微信+支付宝",
            })
            continue
        for spec in specs:
            platform = spec["platform"]
            platform_rows = spec["rows"]
            platform_label = PLATFORM_FILE_LABEL[platform]
            name = "%s_%s明细_%s.%s" % (platform_label, label, stamp, ext)
            target, name = unique_target(name)
            write_specs([spec], target)
            files.append({
                "direction": direction,
                "label": label,
                "count": len(platform_rows),
                "amount": format_amount(sum((row["amount"] for row in platform_rows), Decimal("0"))),
                "path": target,
                "name": name,
                "skipped": False,
                "mode": mode, "format": fmt,
                "platform": platform,
                "platformLabel": platform_label,
            })
    if not files:
        raise BillError("没有可导出的明细。")
    opened = False
    if not payload.get("noOpen"):
        opened = paths.open_in_explorer(out_dir)
    exported = [item for item in files if not item["skipped"]]
    return {
        "ok": True,
        "dir": out_dir,
        "files": files,
        "opened": opened,
        "mode": mode,
        "template": "custom" if custom_used else "builtin",
        "message": "已导出 %d 个文档" % len(exported),
    }


def read_template_text(path):
    """读取模板段落文字（测试/预览用）。"""
    with zipfile.ZipFile(path) as zf:
        data = zf.read("word/document.xml")
    root = etree.fromstring(data)
    body = root.find(W + "body")
    if body is None:
        return []
    return [_read_paragraph_text(p) for p in body.iter(W + "p")]


# --------------------------------------------------------------------------
# 模板与导出结束
# --------------------------------------------------------------------------


def builtin_template_dir(assets_dir):
    return os.path.join(assets_dir, "bill-templates")


def custom_template_path(kind, custom_dir):
    return os.path.join(custom_dir, TEMPLATE_KINDS[kind])


def ensure_builtin_templates(assets_dir):
    """默认模板缺失时自动生成（正常发布包里应已附带）。"""
    target = builtin_template_dir(assets_dir)
    os.makedirs(target, exist_ok=True)
    for kind, filename in TEMPLATE_KINDS.items():
        path = os.path.join(target, filename)
        if not os.path.isfile(path):
            _write_default_template(kind, path)
    return target


DEFAULT_TEXTS = {
    DIR_INCOME: [
        "我一共收到{{笔数}}笔，共计{{总金额}}元。",
        "{{序号}}、{{时间}}，对方向我{{平台简称}}转账{{金额}}元，交易对方：{{交易对方}}，交易单号：{{交易单号}}，商品说明：{{商品说明}}。",
        "{{序号}}、{{时间}}，对方向我{{平台简称}}转账{{金额}}元，交易对方：{{交易对方}}，交易单号：{{交易单号}}。",
    ],
    DIR_EXPENSE: [
        "我一共转账{{笔数}}笔，共计{{总金额}}元。",
        "{{序号}}、{{时间}}，我通过{{平台简称}}向对方转账{{金额}}元，交易对方：{{交易对方}}，交易单号：{{交易单号}}，商品说明：{{商品说明}}。",
        "{{序号}}、{{时间}}，我通过{{平台简称}}向对方转账{{金额}}元，交易对方：{{交易对方}}，交易单号：{{交易单号}}。",
    ],
}

PLATFORM_FILE_LABEL = {
    PLATFORM_WECHAT: "微信支付",
    PLATFORM_ALIPAY: "支付宝",
}

PLATFORM_SHORT = {
    PLATFORM_WECHAT: "微信",
    PLATFORM_ALIPAY: "支付宝",
}


def write_text_template(path, texts):
    """用极简 docx（宋体小四、1.5 倍行距、首行缩进 2 字符）写出纯文本模板。"""
    paragraphs = []
    for text in texts:
        escaped = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        paragraphs.append(
            '<w:p><w:pPr><w:spacing w:line="360" w:lineRule="auto"/>'
            '<w:ind w:firstLineChars="200"/><w:jc w:val="both"/></w:pPr>'
            '<w:r><w:rPr><w:rFonts w:ascii="宋体" w:eastAsia="宋体" w:hAnsi="宋体"/>'
            '<w:sz w:val="24"/><w:szCs w:val="24"/></w:rPr>'
            '<w:t xml:space="preserve">%s</w:t></w:r></w:p>' % escaped
        )
    document = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="%s"><w:body>%s'
        '<w:sectPr><w:pgSz w:w="11906" w:h="16838"/>'
        '<w:pgMar w:top="1440" w:right="1800" w:bottom="1440" w:left="1800" '
        'w:header="851" w:footer="992" w:gutter="0"/></w:sectPr>'
        '</w:body></w:document>' % (W_NS, "".join(paragraphs))
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        '</Types>'
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="word/document.xml"/></Relationships>'
    )
    doc_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"/>'
    )
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", rels)
        zf.writestr("word/document.xml", document)
        zf.writestr("word/_rels/document.xml.rels", doc_rels)


def _write_default_template(kind, path):
    """用极简 docx（宋体小四、1.5 倍行距、首行缩进 2 字符）生成默认模板。"""
    write_text_template(path, DEFAULT_TEXTS[kind])
