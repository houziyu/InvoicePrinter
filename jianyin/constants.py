from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, TypeVar

APP_VERSION = "1.3.0"
APP_NAME = "简印 · 发票打印"
IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff", ".webp", ".gif")
OFD_EXTENSIONS = (".ofd",)
ARCHIVE_EXTENSIONS = (".zip",)
SUPPORTED_EXTENSIONS = (".pdf", *OFD_EXTENSIONS, *IMAGE_EXTENSIONS)
IMPORT_FILETYPES = [
    ("全部支持格式 (PDF / OFD / 图片 / ZIP)", tuple(f"*{ext}" for ext in (*SUPPORTED_EXTENSIONS, *ARCHIVE_EXTENSIONS))),
    ("PDF 文件", "*.pdf"),
    ("OFD 电子发票", "*.ofd"),
    ("图片文件", tuple(f"*{ext}" for ext in IMAGE_EXTENSIONS)),
    ("ZIP 压缩包", "*.zip"),
]
COLORS = {
    "brand": "#3159C9",
    "brand_hover": "#2447AA",
    "brand_soft": "#EAF0FF",
    "canvas": "#F3F5F9",
    "sidebar": "#F9FAFD",
    "panel": "#FFFFFF",
    "border": "#E2E8F0",
    "text": "#1C2941",
    "muted": "#64748B",
    "danger": "#DC2626",
    "warning": "#B45309",
    "warning_soft": "#FEF3C7",
}
PAPER_SIZES: dict[str, tuple[float, float]] = {
    "A4": (595.276, 841.890),
    "A5": (419.528, 595.276),
    "Letter": (612.0, 792.0),
}
PAPER_CODES: dict[str, int] = {"A4": 9, "A5": 11, "Letter": 1}
LAYOUT_CHOICES = ("single", "vertical", "horizontal", "grid4")
DUPLEX_CHOICES = ("simplex", "long_edge", "short_edge")
CROP_MARK_STYLES = ("corner", "dashed")

_T = TypeVar("_T")


def resource_path(name: str) -> Path:
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
    return base / name


def resolve_hook(name: str, default: _T) -> _T:
    """允许测试通过 patch('invoice_printer.<name>') 拦截核心函数。"""
    facade = sys.modules.get("invoice_printer")
    if facade is not None and hasattr(facade, name):
        value: Any = getattr(facade, name)
        if value is not None:
            return value
    return default
