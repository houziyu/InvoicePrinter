from __future__ import annotations

import os
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Iterable


@dataclass
class InvoicePage:
    path: str
    page_no: int
    label: str
    amount: float | None
    thumb_png: bytes
    import_order: int = -1
    selected: bool = True
    amount_verified: bool = False
    rotation: int = 0
    invoice_no: str | None = None
    content_hash: str | None = None


@dataclass
class Settings:
    paper: str = "A4"
    landscape: bool = False
    layout: str = "single"  # single / vertical / horizontal / grid4
    copies: int = 1
    crop_marks: bool = False
    margin_mm: float = 8.0
    auto_rotate: bool = False
    duplex: str = "simplex"  # simplex / long_edge / short_edge
    crop_mark_style: str = "corner"  # corner / dashed


class TaskCancelled(Exception):
    pass


def check_cancel(cancel) -> None:
    if cancel is not None and cancel.is_set():
        raise TaskCancelled()


def canonical_path(path: str | Path) -> str:
    return os.path.normcase(os.path.realpath(path))


def parse_amount(value: str) -> float | None:
    value = value.strip().replace(",", "").replace("，", "").replace("￥", "").replace("¥", "").strip()
    if not value:
        return None
    try:
        number = Decimal(value)
        if not number.is_finite() or number.copy_abs() >= 100_000_000 or number != number.quantize(Decimal("0.01")):
            raise ValueError
        return float(number)
    except (InvalidOperation, ValueError):
        raise ValueError("请输入有效金额，最多两位小数，绝对值小于一亿元；留空表示未识别。") from None


def sum_amounts(items: Iterable[InvoicePage]) -> Decimal:
    total = Decimal("0.00")
    for item in items:
        if item.amount is not None:
            total += Decimal(f"{item.amount:.2f}")
    return total


def find_duplicate_orders(items: Iterable[InvoicePage]) -> set[int]:
    """按发票号码或文件内容哈希识别潜在重复报销发票，返回涉及重复的 import_order 集合。"""
    by_invoice_no: dict[str, list[int]] = {}
    by_hash_page: dict[tuple[str, int], list[int]] = {}
    for item in items:
        if item.import_order < 0:
            continue
        if item.invoice_no:
            by_invoice_no.setdefault(item.invoice_no, []).append(item.import_order)
        if item.content_hash:
            by_hash_page.setdefault((item.content_hash, item.page_no), []).append(item.import_order)
    duplicates: set[int] = set()
    for group in by_invoice_no.values():
        if len(group) > 1:
            duplicates.update(group)
    for group in by_hash_page.values():
        if len(group) > 1:
            duplicates.update(group)
    return duplicates
