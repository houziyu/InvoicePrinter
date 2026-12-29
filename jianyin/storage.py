from __future__ import annotations

import csv
import io
import json
import math
import os
import tempfile
from pathlib import Path
from typing import Iterable

from .constants import CROP_MARK_STYLES, DUPLEX_CHOICES, LAYOUT_CHOICES, PAPER_SIZES
from .models import InvoicePage, Settings, canonical_path, check_cancel, find_duplicate_orders, sum_amounts


def write_export(path: str | Path, data: bytes, source_paths: Iterable[str | Path], cancel=None) -> None:
    """同目录临时文件 + 原子替换，避免失败时留下半个文件。"""
    target = Path(path)
    if canonical_path(target) in {canonical_path(p) for p in source_paths}:
        raise ValueError("不能覆盖已导入的原始文件，请选择其他文件名。")
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".invoice-", suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(data)
        check_cancel(cancel)
        os.replace(temporary, target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def load_preferences_full(path: str | Path) -> tuple[Settings, str, bool, bool]:
    settings = Settings()
    try:
        values = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(values, dict):
            return settings, "", False, False
        if values.get("paper") in PAPER_SIZES:
            settings.paper = values["paper"]
        if values.get("layout") in LAYOUT_CHOICES:
            settings.layout = values["layout"]
        if values.get("duplex") in DUPLEX_CHOICES:
            settings.duplex = values["duplex"]
        if values.get("crop_mark_style") in CROP_MARK_STYLES:
            settings.crop_mark_style = values["crop_mark_style"]
        for name in ("landscape", "crop_marks", "auto_rotate"):
            if isinstance(values.get(name), bool):
                setattr(settings, name, values[name])
        margin = values.get("margin_mm", 8)
        if isinstance(margin, (int, float)) and not isinstance(margin, bool) and math.isfinite(margin) and 0 <= margin <= 50:
            settings.margin_mm = float(margin)
        return (
            settings,
            str(values.get("printer", "")),
            values.get("compact") is True,
            values.get("recursive_drop") is True,
        )
    except (OSError, ValueError, TypeError):
        return settings, "", False, False


def load_preferences(path: str | Path) -> tuple[Settings, str, bool]:
    """保持三元组返回值向后兼容。"""
    settings, printer, compact, _ = load_preferences_full(path)
    return settings, printer, compact


def build_summary_csv(items: list[InvoicePage]) -> bytes:
    """生成带 UTF-8 BOM 的 CSV 字节，便于 Windows Excel 直接双击打开无乱码。"""
    dup_orders = find_duplicate_orders(items)
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow(["序号", "文件名", "页码", "勾选打印", "发票号码", "金额", "核对状态", "重复提示", "旋转角度"])
    for idx, item in enumerate(items, start=1):
        status = "未识别" if item.amount is None else ("已核对" if item.amount_verified else "待核对")
        dup = "疑似重复" if item.import_order in dup_orders else ""
        writer.writerow([
            idx,
            item.label,
            item.page_no + 1,
            "是" if item.selected else "否",
            item.invoice_no or "",
            "" if item.amount is None else f"{item.amount:.2f}",
            status,
            dup,
            f"{item.rotation}°",
        ])
    selected = [x for x in items if x.selected]
    total_selected = sum_amounts(selected)
    total_all = sum_amounts(items)
    writer.writerow([])
    writer.writerow(["已选合计", f"共 {len(selected)} 张", "", "", "", f"{total_selected:.2f}", "", "", ""])
    writer.writerow(["全部合计", f"共 {len(items)} 张", "", "", "", f"{total_all:.2f}", "", "", ""])
    return buf.getvalue().encode("utf-8-sig")


def format_summary_text(items: list[InvoicePage]) -> str:
    """生成便于粘贴到报销单或微信/邮件的纯文本汇总。"""
    selected = [x for x in items if x.selected]
    dup_orders = find_duplicate_orders(items)
    total = sum_amounts(selected)
    unknown = sum(1 for x in selected if x.amount is None)
    pending = sum(1 for x in selected if x.amount is not None and not x.amount_verified)
    dup_count = sum(1 for x in selected if x.import_order in dup_orders)
    lines = [
        f"发票汇总（已选 {len(selected)} / 共 {len(items)} 张）",
        f"已识别金额合计：¥ {total:,.2f}",
        f"未识别：{unknown} 张 · 待核对：{pending} 张" + (f" · 疑似重复：{dup_count} 张" if dup_count else ""),
        "-" * 36,
    ]
    for idx, item in enumerate(selected, start=1):
        amt = "未识别" if item.amount is None else f"¥ {item.amount:,.2f}（{'已核对' if item.amount_verified else '待核对'}）"
        extra = f" [号码:{item.invoice_no}]" if item.invoice_no else ""
        dup_tag = " [疑似重复]" if item.import_order in dup_orders else ""
        lines.append(f"{idx}. {item.label}{extra} — {amt}{dup_tag}")
    return "\n".join(lines)
