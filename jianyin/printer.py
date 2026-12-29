from __future__ import annotations

from typing import Callable

import pymupdf as fitz
from PIL import Image, ImageWin

from .constants import APP_NAME, DUPLEX_CHOICES, PAPER_CODES, resolve_hook
from .models import Settings, check_cancel

try:
    import win32con
    import win32gui
    import win32print
    import win32ui
except ImportError:  # 便于在非 Windows 环境中预览界面
    win32con = win32gui = win32print = win32ui = None


def _duplex_code(duplex: str) -> int:
    if win32con is None:
        return 1
    return {
        "simplex": win32con.DMDUP_SIMPLEX,
        "long_edge": win32con.DMDUP_VERTICAL,
        "short_edge": win32con.DMDUP_HORIZONTAL,
    }[duplex]


def printer_devmode(printer_name: str, settings: Settings):
    """为单个任务设置纸型、方向、单双面和单份；不修改打印机默认值。"""
    if settings.duplex not in DUPLEX_CHOICES:
        raise ValueError("未知的单双面打印方式。")
    handle = win32print.OpenPrinter(printer_name)
    try:
        devmode = win32print.GetPrinter(handle, 2).get("pDevMode")
        if devmode is None:
            raise RuntimeError("打印机驱动未提供纸张设置，无法保证打印方向。")
        target_orientation = (
            win32con.DMORIENT_LANDSCAPE if settings.landscape else win32con.DMORIENT_PORTRAIT
        )
        target_duplex = _duplex_code(settings.duplex)
        devmode.Fields |= (
            win32con.DM_ORIENTATION
            | win32con.DM_PAPERSIZE
            | win32con.DM_DUPLEX
            | win32con.DM_COPIES
        )
        devmode.Orientation = target_orientation
        devmode.PaperSize = PAPER_CODES[settings.paper]
        devmode.Duplex = target_duplex
        devmode.Copies = 1  # PDF 已按每张发票的份数排好，驱动不可再复制。
        result = win32print.DocumentProperties(
            0,
            handle,
            printer_name,
            devmode,
            devmode,
            win32con.DM_IN_BUFFER | win32con.DM_OUT_BUFFER,
        )
        if result <= 0:
            raise RuntimeError("打印机驱动未接受所选纸张与方向。")
        if devmode.PaperSize != PAPER_CODES[settings.paper] or devmode.Orientation != target_orientation:
            raise RuntimeError("打印机驱动不支持所选纸张或方向，请检查打印机属性。")
        if devmode.Copies != 1:
            raise RuntimeError("打印机驱动未接受单份设置，请检查打印机属性。")
        if settings.duplex == "simplex":
            # 仅支持单面的打印机可能清除 DM_DUPLEX 并将 Duplex 置为 0，应视为兼容单面。
            simplex_driver_unsupported = devmode.Duplex == 0 and not (devmode.Fields & win32con.DM_DUPLEX)
            if devmode.Duplex != win32con.DMDUP_SIMPLEX and not simplex_driver_unsupported:
                raise RuntimeError("打印机驱动未接受单面设置，请检查打印机属性。")
        elif devmode.Duplex != target_duplex:
            raise RuntimeError("打印机驱动不支持所选双面打印方式，请改用单面或检查打印机属性。")
        return devmode
    finally:
        win32print.ClosePrinter(handle)


def print_pdf_bytes(
    data: bytes,
    printer_name: str,
    settings: Settings,
    cancel=None,
    progress: Callable[[str], None] | None = None,
) -> None:
    """将排版后的每一页渲染到所选 Windows 打印机，兼容非等比 DPI 驱动。"""
    doc = fitz.open(stream=data, filetype="pdf")
    dc = None
    devmode_fn = resolve_hook("printer_devmode", printer_devmode)
    try:
        check_cancel(cancel)
        devmode = devmode_fn(printer_name, settings)
        hdc = win32gui.CreateDC("WINSPOOL", printer_name, devmode)
        if not hdc:
            raise RuntimeError("无法创建打印机设备上下文，请检查打印机连接状态。")
        dc = win32ui.CreateDCFromHandle(hdc)
        physical_w = dc.GetDeviceCaps(win32con.PHYSICALWIDTH)
        physical_h = dc.GetDeviceCaps(win32con.PHYSICALHEIGHT)
        offset_x = dc.GetDeviceCaps(win32con.PHYSICALOFFSETX)
        offset_y = dc.GetDeviceCaps(win32con.PHYSICALOFFSETY)
        try:
            dpi_x = int(dc.GetDeviceCaps(win32con.LOGPIXELSX))
            dpi_y = int(dc.GetDeviceCaps(win32con.LOGPIXELSY))
        except Exception:
            dpi_x = dpi_y = 0
        if (physical_w > physical_h) != settings.landscape:
            raise RuntimeError("打印机驱动没有切换到所选方向，请检查打印机属性。")
        dc.StartDoc(APP_NAME)
        for index, page in enumerate(doc):
            check_cancel(cancel)
            if progress:
                progress(f"正在提交打印：{index + 1} / {doc.page_count} 页")
            dc.StartPage()
            if dpi_x > 0 and dpi_y > 0 and dpi_x != dpi_y:
                # 非等比 DPI 设备：按真实物理英寸比例换算设备像素，避免画面拉伸。
                page_px_w = page.rect.width * dpi_x / 72.0
                page_px_h = page.rect.height * dpi_y / 72.0
                fit_ratio = min(physical_w / page_px_w, physical_h / page_px_h)
                target_w = int(page_px_w * fit_ratio)
                target_h = int(page_px_h * fit_ratio)
                render_scale = min(max(dpi_x, dpi_y) / 72.0, 300.0 / 72.0)
            else:
                target_scale = min(physical_w / page.rect.width, physical_h / page.rect.height)
                # 以最高 300 DPI 渲染，随后由 GDI 映射到打印设备，避免高 DPI 打印机占用过多内存。
                render_scale = min(target_scale, 300.0 / 72.0)
                target_w = int(page.rect.width * target_scale)
                target_h = int(page.rect.height * target_scale)
            pix = page.get_pixmap(matrix=fitz.Matrix(render_scale, render_scale), alpha=False)
            image = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
            dib = ImageWin.Dib(image)
            left = (physical_w - target_w) // 2 - offset_x
            top = (physical_h - target_h) // 2 - offset_y
            dib.draw(dc.GetHandleOutput(), (left, top, left + target_w, top + target_h))
            dc.EndPage()
        check_cancel(cancel)
        dc.EndDoc()
    except Exception:
        try:
            if dc is not None:
                dc.AbortDoc()
        except Exception:
            pass
        raise
    finally:
        doc.close()
        if dc is not None:
            dc.DeleteDC()
