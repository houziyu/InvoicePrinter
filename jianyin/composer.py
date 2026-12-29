from __future__ import annotations

import math
import threading
from typing import Callable, Sequence

import pymupdf as fitz

from .constants import CROP_MARK_STYLES, LAYOUT_CHOICES, PAPER_SIZES
from .document import open_invoice_document
from .models import InvoicePage, Settings, check_cancel

SLOT_GAP = 8.0


class _PreviewDocCache:
    """缓存当前预览 PDF 的已解析 fitz.Document，避免每次缩放/翻页重复从字节解析。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._data_ref: bytes | None = None
        self._doc: fitz.Document | None = None

    def get(self, data: bytes) -> fitz.Document:
        with self._lock:
            if self._data_ref is data and self._doc is not None and not self._doc.is_closed:
                return self._doc
            if self._doc is not None and not self._doc.is_closed:
                self._doc.close()
            self._doc = fitz.open(stream=data, filetype="pdf")
            self._data_ref = data
            return self._doc

    def clear(self) -> None:
        with self._lock:
            if self._doc is not None and not self._doc.is_closed:
                self._doc.close()
            self._doc = None
            self._data_ref = None


_PREVIEW_CACHE = _PreviewDocCache()


def clear_preview_cache() -> None:
    _PREVIEW_CACHE.clear()


def page_size(settings: Settings) -> tuple[float, float]:
    w, h = PAPER_SIZES[settings.paper]
    return (h, w) if settings.landscape else (w, h)


def layout_slots(settings: Settings) -> list[fitz.Rect]:
    w, h = page_size(settings)
    margin = settings.margin_mm * 72 / 25.4
    gap = SLOT_GAP
    usable = fitz.Rect(margin, margin, w - margin, h - margin)
    if settings.layout == "vertical":
        mid = (usable.y0 + usable.y1) / 2
        return [
            fitz.Rect(usable.x0, usable.y0, usable.x1, mid - gap / 2),
            fitz.Rect(usable.x0, mid + gap / 2, usable.x1, usable.y1),
        ]
    if settings.layout == "horizontal":
        mid = (usable.x0 + usable.x1) / 2
        return [
            fitz.Rect(usable.x0, usable.y0, mid - gap / 2, usable.y1),
            fitz.Rect(mid + gap / 2, usable.y0, usable.x1, usable.y1),
        ]
    if settings.layout == "grid4":
        mid_x = (usable.x0 + usable.x1) / 2
        mid_y = (usable.y0 + usable.y1) / 2
        return [
            fitz.Rect(usable.x0, usable.y0, mid_x - gap / 2, mid_y - gap / 2),
            fitz.Rect(mid_x + gap / 2, usable.y0, usable.x1, mid_y - gap / 2),
            fitz.Rect(usable.x0, mid_y + gap / 2, mid_x - gap / 2, usable.y1),
            fitz.Rect(mid_x + gap / 2, mid_y + gap / 2, usable.x1, usable.y1),
        ]
    return [usable]


def effective_rotation(source: fitz.Rect, target: fitz.Rect, item_rotation: int = 0, auto_rotate: bool = False) -> int:
    rot = int(item_rotation) % 360
    if rot not in (0, 90, 180, 270):
        rot = 0
    if not auto_rotate:
        return rot
    sw, sh = (source.height, source.width) if rot in (90, 270) else (source.width, source.height)
    if sw <= 0 or sh <= 0 or target.width <= 0 or target.height <= 0:
        return rot
    scale_normal = min(target.width / sw, target.height / sh)
    scale_rotated = min(target.width / sh, target.height / sw)
    if scale_rotated > scale_normal * 1.05:
        return (rot + 90) % 360
    return rot


def fit_rect(source: fitz.Rect, target: fitz.Rect, rotation: int = 0) -> fitz.Rect:
    rot = int(rotation) % 360
    sw, sh = (source.height, source.width) if rot in (90, 270) else (source.width, source.height)
    scale = min(target.width / sw, target.height / sh)
    w, h = sw * scale, sh * scale
    x = target.x0 + (target.width - w) / 2
    y = target.y0 + (target.height - h) / 2
    return fitz.Rect(x, y, x + w, y + h)


def draw_crop_marks(
    page: fitz.Page,
    rect: fitz.Rect,
    slot: fitz.Rect | None = None,
    layout: str = "single",
    style: str = "corner",
) -> None:
    """绘制防侵入、防越界的裁剪标记，确保双拼/四拼时不覆盖相邻发票内容。"""
    pw, ph = page.rect.width, page.rect.height
    half_gap = SLOT_GAP / 2.0
    # 计算四边允许向外延伸的安全上限（不越过页面边界，也不越过相邻槽位中线）
    if slot is not None and layout != "single":
        min_x = max(0.0, slot.x0 - half_gap) if slot.x0 > page.rect.width * 0.25 else 0.0
        max_x = min(pw, slot.x1 + half_gap) if slot.x1 < page.rect.width * 0.75 else pw
        min_y = max(0.0, slot.y0 - half_gap) if slot.y0 > page.rect.height * 0.25 else 0.0
        max_y = min(ph, slot.y1 + half_gap) if slot.y1 < page.rect.height * 0.75 else ph
    else:
        min_x, max_x, min_y, max_y = 0.0, pw, 0.0, ph

    desired_len, desired_off = 8.0, 3.0

    def draw_seg(x1: float, y1: float, x2: float, y2: float) -> None:
        if math.hypot(x2 - x1, y2 - y1) >= 1.0:
            page.draw_line((x1, y1), (x2, y2), color=(0.25, 0.25, 0.25), width=0.5)

    def horiz_left(y: float) -> None:
        avail = rect.x0 - min_x
        if avail >= 2.0:
            off = min(desired_off, avail * 0.3)
            end = max(min_x, rect.x0 - off - desired_len)
            draw_seg(end, y, rect.x0 - off, y)

    def horiz_right(y: float) -> None:
        avail = max_x - rect.x1
        if avail >= 2.0:
            off = min(desired_off, avail * 0.3)
            end = min(max_x, rect.x1 + off + desired_len)
            draw_seg(rect.x1 + off, y, end, y)

    def vert_top(x: float) -> None:
        avail = rect.y0 - min_y
        if avail >= 2.0:
            off = min(desired_off, avail * 0.3)
            end = max(min_y, rect.y0 - off - desired_len)
            draw_seg(x, end, x, rect.y0 - off)

    def vert_bottom(x: float) -> None:
        avail = max_y - rect.y1
        if avail >= 2.0:
            off = min(desired_off, avail * 0.3)
            end = min(max_y, rect.y1 + off + desired_len)
            draw_seg(x, rect.y1 + off, x, end)

    # 无论 corner 还是 dashed，均绘制四角安全角标
    horiz_left(rect.y0)
    vert_top(rect.x0)
    horiz_right(rect.y0)
    vert_top(rect.x1)
    horiz_left(rect.y1)
    vert_bottom(rect.x0)
    horiz_right(rect.y1)
    vert_bottom(rect.x1)


def draw_layout_dividers(page: fitz.Page, settings: Settings) -> None:
    """在多拼版式且启用虚线分割模式时，沿槽位中缝绘制贯通虚线裁剪线。"""
    if settings.crop_mark_style != "dashed" or settings.layout == "single":
        return
    w, h = page.rect.width, page.rect.height
    margin = settings.margin_mm * 72 / 25.4
    dashes = "[4 3] 0"
    if settings.layout in ("vertical", "grid4"):
        mid_y = h / 2.0
        page.draw_line((margin, mid_y), (w - margin, mid_y), color=(0.35, 0.35, 0.35), width=0.5, dashes=dashes)
    if settings.layout in ("horizontal", "grid4"):
        mid_x = w / 2.0
        page.draw_line((mid_x, margin), (mid_x, h - margin), color=(0.35, 0.35, 0.35), width=0.5, dashes=dashes)


def compose_pdf(
    items: list[InvoicePage],
    settings: Settings,
    copies: int | None = None,
    cancel=None,
    progress: Callable[[str], None] | None = None,
    compress: bool = True,
) -> bytes:
    copy_count = settings.copies if copies is None else copies
    if not items:
        raise ValueError("请先勾选至少一张发票。")
    if not isinstance(copy_count, int) or isinstance(copy_count, bool) or not 1 <= copy_count <= 99:
        raise ValueError("每张发票份数必须是 1 到 99 的整数。")
    if not math.isfinite(settings.margin_mm) or not 0 <= settings.margin_mm <= 50:
        raise ValueError("页边距必须在 0 到 50 毫米之间。")
    if settings.layout not in LAYOUT_CHOICES:
        raise ValueError("未知的排版方式。")
    if settings.crop_mark_style not in CROP_MARK_STYLES:
        raise ValueError("未知的裁剪线样式。")
    check_cancel(cancel)
    output = fitz.open()
    opened: dict[str, fitz.Document] = {}
    slots = layout_slots(settings)
    # “份数”属于每张发票：A、B 各 2 份应排成 A、A、B、B。
    repeated = [item for item in items for _ in range(copy_count)]
    total_pages = (len(repeated) + len(slots) - 1) // len(slots)
    try:
        for start in range(0, len(repeated), len(slots)):
            check_cancel(cancel)
            w, h = page_size(settings)
            target_page = output.new_page(width=w, height=h)
            for slot, item in zip(slots, repeated[start : start + len(slots)]):
                check_cancel(cancel)
                source_doc = opened.get(item.path)
                if source_doc is None:
                    source_doc = open_invoice_document(item.path, cancel)
                    opened[item.path] = source_doc
                source_page = source_doc[item.page_no]
                rot = effective_rotation(source_page.rect, slot, item.rotation, settings.auto_rotate)
                dest = fit_rect(source_page.rect, slot, rotation=rot)
                target_page.show_pdf_page(dest, source_doc, item.page_no, keep_proportion=True, rotate=rot)
                if settings.crop_marks:
                    draw_crop_marks(target_page, dest, slot=slot, layout=settings.layout, style=settings.crop_mark_style)
            if settings.crop_marks:
                draw_layout_dividers(target_page, settings)
            if progress:
                progress(f"正在排版：{output.page_count} / {total_pages} 页")
        if compress:
            return output.tobytes(garbage=4, deflate=True)
        return output.tobytes(garbage=0, deflate=False)
    finally:
        output.close()
        for doc in opened.values():
            doc.close()


def render_pdf_preview(
    data: bytes,
    page_no: int,
    canvas_size: tuple[int, int],
    mode: str,
    zoom: float,
    highlight: int | Sequence[int] | None,
    settings: Settings,
    cancel,
) -> tuple[bytes, int, int, float, list[tuple[float, float, float, float]]]:
    check_cancel(cancel)
    with _PREVIEW_CACHE._lock:
        if _PREVIEW_CACHE._data_ref is not data or _PREVIEW_CACHE._doc is None or _PREVIEW_CACHE._doc.is_closed:
            if _PREVIEW_CACHE._doc is not None and not _PREVIEW_CACHE._doc.is_closed:
                _PREVIEW_CACHE._doc.close()
            _PREVIEW_CACHE._doc = fitz.open(stream=data, filetype="pdf")
            _PREVIEW_CACHE._data_ref = data
        doc = _PREVIEW_CACHE._doc
        page_count = doc.page_count
        page_no = max(0, min(page_no, page_count - 1))
        page = doc[page_no]
        width, height = canvas_size
        fit_scale = min(width / page.rect.width, height / page.rect.height)
        scale = width / page.rect.width if mode == "width" else fit_scale
        scale = max(0.1, min(4.0, scale * zoom))
        # 限制极端超宽显示器下的预览内存，实际 PDF 保持矢量。
        scale = min(scale, 3500 / max(page.rect.width, page.rect.height))
        pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
    slots = layout_slots(settings)
    boxes: list[tuple[float, float, float, float]] = []
    if highlight is not None:
        indices = [highlight] if isinstance(highlight, int) else list(highlight)
        page_start = page_no * len(slots)
        for idx in indices:
            slot_index = idx - page_start
            if 0 <= slot_index < len(slots):
                rect = slots[slot_index]
                boxes.append(tuple(v * scale for v in rect))  # type: ignore[arg-type]
    check_cancel(cancel)
    return pix.tobytes("png"), page_count, page_no, scale, boxes
