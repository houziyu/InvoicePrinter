from __future__ import annotations

import re

import pymupdf as fitz

_MAX_AMOUNT = 100_000_000.0


def _valid_amount(raw: str) -> float | None:
    try:
        val = float(raw.replace(",", ""))
    except ValueError:
        return None
    if abs(val) < _MAX_AMOUNT:
        return val
    return None


def extract_amount(page: fitz.Page) -> float | None:
    """尽量从价税合计/小写附近提取金额；兼容数电票长中文大写与多种票据格式。"""
    text = page.get_text("text") or ""
    compact = re.sub(r"\s+", "", text)
    # 1. 强特征关键词（允许数电票价税合计与小写金额之间有较长的中文大写）
    priority_patterns = (
        r"价税合计[^¥￥\d-]{0,60}[¥￥]?(-?[0-9,]+\.\d{2})",
        r"小写[^¥￥\d-]{0,25}[¥￥]?(-?[0-9,]+\.\d{2})",
        r"(?:合计金额|实付金额|应付金额|总金额|票价)[^¥￥\d-]{0,20}[¥￥]?(-?[0-9,]+\.\d{2})",
    )
    for pattern in priority_patterns:
        match = re.search(pattern, compact)
        if match:
            val = _valid_amount(match.group(1))
            if val is not None:
                return val
    # 2. 货币符号匹配：在增值税发票中常出现多个 ¥（单价/金额/税额/价税合计），取绝对值最大者
    currency_values: list[float] = []
    for raw in re.findall(r"[¥￥]\s*(-?[0-9,]+\.\d{2})", compact):
        val = _valid_amount(raw)
        if val is not None:
            currency_values.append(val)
    if currency_values:
        return max(currency_values, key=abs)
    # 3. 兜底：取带两位小数的合理绝对值最大数字
    values: list[float] = []
    for raw in re.findall(r"(?<![\d.])(-?[0-9]{1,9}(?:,[0-9]{3})*\.\d{2})(?!\d)", text):
        val = _valid_amount(raw)
        if val is not None:
            values.append(val)
    return max(values, key=abs) if values else None


def extract_invoice_number(page: fitz.Page) -> str | None:
    """提取数电票 20 位发票号码，或传统增值税发票的代码+号码，用于重复报销检测。"""
    text = page.get_text("text") or ""
    compact = re.sub(r"\s+", "", text)
    # 数电票 20 位发票号码
    match_20 = re.search(r"发票号码[:：]?(\d{20})(?!\d)", compact)
    if match_20:
        return match_20.group(1)
    # 传统增值税发票：发票代码（10或12位）+ 发票号码（8位）
    code_match = re.search(r"发票代码[:：]?(\d{10,12})(?!\d)", compact)
    no_match = re.search(r"发票号码[:：]?(\d{8})(?!\d)", compact)
    if code_match and no_match:
        return f"{code_match.group(1)}-{no_match.group(1)}"
    if no_match:
        return no_match.group(1)
    return None
