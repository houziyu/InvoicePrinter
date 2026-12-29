from __future__ import annotations

import ctypes
import io
import json
import os
import queue
import re
import subprocess
import tempfile
import threading
import time
import tkinter as tk
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk
from typing import Any

from PIL import Image, ImageTk
from tkinterdnd2 import DND_FILES, TkinterDnD

from ..composer import clear_preview_cache, compose_pdf, layout_slots, render_pdf_preview
from ..constants import (
    APP_NAME,
    APP_VERSION,
    ARCHIVE_EXTENSIONS,
    COLORS,
    IMPORT_FILETYPES,
    PAPER_SIZES,
    SUPPORTED_EXTENSIONS,
    resolve_hook,
    resource_path,
)
from ..document import collect_import_paths, read_invoice_paths
from ..models import (
    InvoicePage,
    Settings,
    TaskCancelled,
    canonical_path,
    check_cancel,
    find_duplicate_orders,
    parse_amount,
    sum_amounts,
)
from ..printer import print_pdf_bytes, win32print, win32ui
from ..storage import build_summary_csv, format_summary_text, load_preferences_full, write_export
from .dialogs import AboutDialog, ImportErrorsDialog, MarginDialog

_DUPLEX_LABELS = {
    "simplex": "单面",
    "long_edge": "双面（长边翻转）",
    "short_edge": "双面（短边翻转）",
}
_DUPLEX_BY_LABEL = {v: k for k, v in _DUPLEX_LABELS.items()}

_CROP_STYLE_LABELS = {
    "corner": "四角标记",
    "dashed": "中缝虚线 + 角标",
}
_CROP_STYLE_BY_LABEL = {v: k for k, v in _CROP_STYLE_LABELS.items()}


def enable_dpi_awareness() -> None:
    """在 Windows 高分屏环境下启用系统 DPI 感知，避免界面和 PDF 预览被位图拉伸发虚。"""
    if os.name != "nt":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


class InvoicePrinterApp(TkinterDnD.Tk):
    def __init__(self, preferences_path: str | Path | None = None):
        super().__init__()
        self.title(f"{APP_NAME} v{APP_VERSION}")
        self.geometry(f"{min(1380, self.winfo_screenwidth() - 60)}x{min(850, self.winfo_screenheight() - 90)}")
        self.minsize(1050, 640)
        self.configure(bg=COLORS["canvas"])
        self._apply_window_icon()

        self.preferences_path = (
            Path(preferences_path)
            if preferences_path
            else Path(os.environ.get("LOCALAPPDATA", Path.home())) / "InvoicePrinter" / "settings.json"
        )
        self.settings, self._saved_printer, self._saved_compact, self._saved_recursive = load_preferences_full(
            self.preferences_path
        )
        self.items: list[InvoicePage] = []
        self.preview_data: bytes | None = None
        self.preview_count = 0
        self.preview_image: ImageTk.PhotoImage | None = None
        self.thumb_images: list[ImageTk.PhotoImage] = []
        self._thumb_photo_cache: dict[tuple[int, int], ImageTk.PhotoImage] = {}
        self._card_widgets: dict[int, tk.Frame] = {}
        self._duplicate_orders: set[int] = set()
        self.preview_page = 0
        self.zoom = 1.0
        self.zoom_mode = "page"
        self._render_job = None
        self._save_job = None
        self._closed = False
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="invoice")
        self._events: queue.Queue[tuple[str, str, int, Any, Exception | None]] = queue.Queue()
        self._jobs: dict[str, tuple[int, threading.Event, Any]] = {}
        self._job_serial = 0
        self._undo_stack: list[list[tuple[int, InvoicePage]]] = []
        self._next_order = 0
        self._highlight_order: int | None = None
        self.import_errors: list[str] = []
        self._pending_paths: list[str] = []
        self._preview_job = None
        self._thumb_reset_job = None
        self._preview_dirty = False
        self._preview_settings: Settings = replace(self.settings)
        self._preview_orders: list[int] = []
        self._zip_temp_dir: tempfile.TemporaryDirectory[str] | None = None

        self.status = tk.StringVar(value="添加 PDF、OFD、图片或 ZIP 压缩包后即可预览和打印")
        self.count_var = tk.StringVar(value="0 张")
        self.output_var = tk.StringVar(value="A4 · 纵向 · 每页 1 张")
        self._configure_style()
        self._build_ui()
        self._setup_drag_and_drop()
        self._bind_shortcuts()
        self._load_printers()
        self._refresh_thumbnails()
        self._update_summary()
        self._schedule_preview()
        self._poll_job = self.after(50, self._poll_tasks)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    def _apply_window_icon(self) -> None:
        icon_path = resource_path("app.ico")
        if icon_path.is_file():
            try:
                self.iconbitmap(default=str(icon_path))
            except tk.TclError:
                pass

    def _bind_shortcuts(self) -> None:
        self.bind("<Control-o>", lambda _: self.add_files())
        self.bind("<Control-z>", lambda _: self.undo_remove())
        self.bind("<Control-p>", lambda _: self.print_document())
        self.bind("<Control-s>", lambda _: self.export_pdf())
        self.bind("<Control-a>", self._on_shortcut_select_all)
        self.bind("<Delete>", self._on_shortcut_delete)
        self.bind("<Left>", lambda e: self._on_shortcut_page(e, -1))
        self.bind("<Right>", lambda e: self._on_shortcut_page(e, 1))
        self.bind("<Prior>", lambda e: self._on_shortcut_page(e, -1))
        self.bind("<Next>", lambda e: self._on_shortcut_page(e, 1))
        self.bind("<Control-plus>", lambda _: self._zoom(0.1))
        self.bind("<Control-equal>", lambda _: self._zoom(0.1))
        self.bind("<Control-minus>", lambda _: self._zoom(-0.1))
        self.bind("<Control-0>", lambda _: self.fit_preview("page"))

    def _is_text_input_focused(self) -> bool:
        widget = self.focus_get()
        if widget is None:
            return False
        return widget.winfo_class() in ("Entry", "TEntry", "TSpinbox", "Spinbox", "Text", "TCombobox")

    def _on_shortcut_select_all(self, _event) -> str | None:
        if self._is_text_input_focused():
            return None
        self.select_all(True)
        return "break"

    def _on_shortcut_delete(self, _event) -> str | None:
        if self._is_text_input_focused():
            return None
        self.remove_selected()
        return "break"

    def _on_shortcut_page(self, _event, delta: int) -> str | None:
        if self._is_text_input_focused():
            return None
        self._go_page(self.preview_page + delta)
        return "break"

    def _configure_style(self) -> None:
        style = ttk.Style(self)
        style.theme_use("clam")
        style.configure("TFrame", background=COLORS["panel"])
        style.configure("TLabel", background=COLORS["panel"], foreground=COLORS["text"], font=("Microsoft YaHei UI", 10))
        style.configure("Title.TLabel", font=("Microsoft YaHei UI", 12, "bold"), foreground=COLORS["text"])
        style.configure("Section.TLabel", font=("Microsoft YaHei UI", 9, "bold"), foreground="#475569")
        style.configure("Muted.TLabel", foreground=COLORS["muted"], font=("Microsoft YaHei UI", 9))
        style.configure(
            "Primary.TButton",
            background=COLORS["brand"],
            foreground="white",
            padding=(16, 9),
            borderwidth=0,
            font=("Microsoft YaHei UI", 10, "bold"),
        )
        style.map("Primary.TButton", background=[("active", COLORS["brand_hover"]), ("disabled", "#AFC4EC")])
        style.configure(
            "Secondary.TButton",
            background="#FFFFFF",
            foreground="#334155",
            padding=(12, 8),
            borderwidth=1,
            relief="solid",
            font=("Microsoft YaHei UI", 9),
        )
        style.map("Secondary.TButton", background=[("active", "#F1F5F9")])
        style.configure(
            "Tool.TButton",
            background="#FFFFFF",
            foreground="#475569",
            padding=(7, 5),
            borderwidth=0,
            font=("Microsoft YaHei UI", 10),
        )
        style.map("Tool.TButton", background=[("active", COLORS["brand_soft"])], foreground=[("active", COLORS["brand"])])
        style.configure("Compact.Tool.TButton", padding=(3, 4), font=("Microsoft YaHei UI", 9))
        style.configure("TButton", padding=(10, 7), font=("Microsoft YaHei UI", 9), borderwidth=1)
        style.configure("TRadiobutton", background=COLORS["panel"], font=("Microsoft YaHei UI", 9))
        style.configure("TCheckbutton", background=COLORS["panel"], font=("Microsoft YaHei UI", 9))
        style.configure(
            "TCombobox",
            padding=6,
            fieldbackground="#FFFFFF",
            background="#FFFFFF",
            bordercolor=COLORS["border"],
            lightcolor=COLORS["border"],
            darkcolor=COLORS["border"],
        )
        style.configure(
            "TSpinbox",
            padding=6,
            fieldbackground="#FFFFFF",
            bordercolor=COLORS["border"],
            lightcolor=COLORS["border"],
            darkcolor=COLORS["border"],
        )
        style.configure("Vertical.TScrollbar", background="#CBD5E1", troughcolor=COLORS["sidebar"], borderwidth=0, arrowsize=0)

    def _build_ui(self) -> None:
        header = tk.Frame(self, bg=COLORS["panel"], height=64, highlightthickness=0)
        header.pack(fill="x")
        header.pack_propagate(False)
        logo = tk.Frame(header, bg=COLORS["brand"], width=36, height=36)
        logo.pack(side="left", padx=(20, 11))
        logo.pack_propagate(False)
        tk.Label(logo, text="▣", fg="white", bg=COLORS["brand"], font=("Segoe UI Symbol", 17)).pack(expand=True)
        title_box = tk.Frame(header, bg=COLORS["panel"])
        title_box.pack(side="left")
        tk.Label(
            title_box, text="简印发票打印", fg=COLORS["text"], bg=COLORS["panel"], font=("Microsoft YaHei UI", 13, "bold")
        ).pack(anchor="w")
        tk.Label(
            title_box,
            text="PDF / OFD / 图片批量排版与打印",
            fg=COLORS["muted"],
            bg=COLORS["panel"],
            font=("Microsoft YaHei UI", 8),
        ).pack(anchor="w")

        ttk.Button(header, text="关于与许可", style="Tool.TButton", command=self.show_about).pack(side="right", padx=(0, 16))
        badge = tk.Label(
            header, text="●  本地离线", fg="#15803D", bg="#ECFDF3", font=("Microsoft YaHei UI", 9), padx=12, pady=5
        )
        badge.pack(side="right", padx=(0, 8))
        tk.Frame(self, bg=COLORS["border"], height=1).pack(fill="x")

        body = tk.Frame(self, bg=COLORS["canvas"])
        body.pack(fill="both", expand=True)
        body.grid_rowconfigure(0, weight=1)
        body.grid_columnconfigure(1, weight=1)
        self.left = tk.Frame(body, width=278, bg=COLORS["sidebar"])
        self.center = tk.Frame(body, bg=COLORS["canvas"])
        self.right = tk.Frame(body, width=384, bg=COLORS["panel"])
        self.left.grid(row=0, column=0, sticky="nsew")
        tk.Frame(body, width=1, bg=COLORS["border"]).grid(row=0, column=0, sticky="nse")
        self.center.grid(row=0, column=1, sticky="nsew")
        tk.Frame(body, width=1, bg=COLORS["border"]).grid(row=0, column=2, sticky="nsw")
        self.right.grid(row=0, column=2, sticky="nsew")
        self.left.grid_propagate(False)
        self.right.grid_propagate(False)
        self.left.pack_propagate(False)
        self.right.pack_propagate(False)
        self._build_left()
        self._build_center()
        self._build_right()

        task_bar = tk.Frame(self, bg=COLORS["panel"])
        task_bar.pack(fill="x")
        self.progress_var = tk.StringVar(value="就绪")
        tk.Label(
            task_bar,
            textvariable=self.progress_var,
            anchor="w",
            bg=COLORS["panel"],
            fg=COLORS["muted"],
            font=("Microsoft YaHei UI", 9),
        ).pack(side="left", padx=16, pady=6)
        self.cancel_btn = ttk.Button(task_bar, text="取消任务", command=self.cancel_task, state="disabled")
        self.cancel_btn.pack(side="right", padx=12, pady=4)

    def _setup_drag_and_drop(self) -> None:
        """允许从资源管理器拖入 PDF、OFD、图片、ZIP 或文件夹（含空格和中文路径）。"""
        targets = (self, self.left, self.center, self.thumb_canvas, self.preview_canvas)
        for widget in targets:
            widget.drop_target_register(DND_FILES)
            widget.dnd_bind("<<DropEnter>>", self._drop_enter)
            widget.dnd_bind("<<DropLeave>>", self._drop_leave)
            widget.dnd_bind("<<Drop>>", self._drop_files)

    def _drop_enter(self, event):
        if self.status.get() != "松开鼠标即可添加 PDF、OFD、图片或 ZIP 发票":
            self._status_before_drop = self.status.get()
        self.status.set("松开鼠标即可添加 PDF、OFD、图片或 ZIP 发票")
        return event.action

    def _drop_leave(self, event):
        if self.status.get() == "松开鼠标即可添加 PDF、OFD、图片或 ZIP 发票":
            self.status.set(getattr(self, "_status_before_drop", "就绪"))
        return event.action

    def _ensure_zip_temp_dir(self) -> Path:
        if self._zip_temp_dir is None:
            self._zip_temp_dir = tempfile.TemporaryDirectory(prefix="invoice-printer-zip-")
        return Path(self._zip_temp_dir.name)

    def _drop_files(self, event):
        try:
            paths = list(self.tk.splitlist(event.data))
        except (tk.TclError, TypeError):
            paths = [event.data]
        recursive = self.recursive_var.get()
        has_supported = False
        valid_inputs: list[str] = []
        for raw in paths:
            p = Path(raw)
            if p.is_dir():
                iterator = p.rglob("*") if recursive else p.glob("*")
                for child in sorted(iterator):
                    if child.is_file() and child.suffix.lower() in (*SUPPORTED_EXTENSIONS, *ARCHIVE_EXTENSIONS):
                        valid_inputs.append(str(child))
                        has_supported = True
            elif p.is_file() and p.suffix.lower() in (*SUPPORTED_EXTENSIONS, *ARCHIVE_EXTENSIONS):
                valid_inputs.append(str(p))
                has_supported = True
        if not has_supported:
            self.status.set("拖入的文件中没有支持的 PDF、OFD、图片或 ZIP")
            messagebox.showinfo(
                "拖放文件",
                "请拖入 PDF、OFD、PNG/JPG/BMP/TIFF/WebP/GIF 图片、ZIP 压缩包或文件夹。",
                parent=self,
            )
            return event.action
        self.add_paths(valid_inputs)
        return event.action

    def _build_left(self) -> None:
        top = tk.Frame(self.left, bg=COLORS["sidebar"])
        top.pack(fill="x", padx=14, pady=(14, 8))
        tk.Label(top, text="发票列表", bg=COLORS["sidebar"], fg=COLORS["text"], font=("Microsoft YaHei UI", 11, "bold")).pack(
            side="left"
        )
        tk.Label(
            top,
            textvariable=self.count_var,
            bg=COLORS["brand_soft"],
            fg=COLORS["brand"],
            font=("Microsoft YaHei UI", 8, "bold"),
            padx=8,
            pady=3,
        ).pack(side="right")

        sort_row = tk.Frame(self.left, bg=COLORS["sidebar"])
        sort_row.pack(fill="x", padx=14, pady=(0, 6))
        tk.Label(sort_row, text="排序", bg=COLORS["sidebar"], fg=COLORS["muted"], font=("Microsoft YaHei UI", 8)).pack(
            side="left"
        )
        self.sort_var = tk.StringVar(value="添加顺序")
        sort = ttk.Combobox(
            sort_row,
            textvariable=self.sort_var,
            values=("添加顺序", "文件名", "金额从高到低", "手动顺序"),
            state="readonly",
            width=13,
        )
        sort.pack(side="right")
        sort.bind("<<ComboboxSelected>>", lambda _: self._sort_items())

        options = tk.Frame(self.left, bg=COLORS["sidebar"])
        options.pack(fill="x", padx=14, pady=(0, 4))
        self.compact_var = tk.BooleanVar(value=self._saved_compact)
        ttk.Checkbutton(options, text="紧凑列表", variable=self.compact_var, command=self._list_view_changed).pack(side="left")
        self.filter_var = tk.StringVar(value="全部")
        filter_box = ttk.Combobox(
            options,
            textvariable=self.filter_var,
            values=("全部", "金额未识别", "金额待核对", "疑似重复"),
            state="readonly",
            width=10,
        )
        filter_box.pack(side="right")
        filter_box.bind("<<ComboboxSelected>>", lambda _: self._refresh_thumbnails())

        opt_row2 = tk.Frame(self.left, bg=COLORS["sidebar"])
        opt_row2.pack(fill="x", padx=14, pady=(0, 2))
        self.recursive_var = tk.BooleanVar(value=self._saved_recursive)
        ttk.Checkbutton(
            opt_row2, text="拖入目录包含子文件夹", variable=self.recursive_var, command=self._schedule_save
        ).pack(side="left")

        selection = tk.Frame(self.left, bg=COLORS["sidebar"])
        selection.pack(fill="x", padx=10, pady=(0, 4))
        ttk.Button(
            selection, text="全选当前", width=0, style="Compact.Tool.TButton", command=lambda: self.select_all(True)
        ).pack(side="left")
        ttk.Button(
            selection, text="取消当前", width=0, style="Compact.Tool.TButton", command=lambda: self.select_all(False)
        ).pack(side="left")
        self.undo_btn = ttk.Button(
            selection, text="撤销移除", width=0, style="Compact.Tool.TButton", command=self.undo_remove, state="disabled"
        )
        self.undo_btn.pack(side="right")

        self.thumb_canvas = tk.Canvas(self.left, bg=COLORS["sidebar"], highlightthickness=0, bd=0)
        scrollbar = ttk.Scrollbar(self.left, orient="vertical", command=self.thumb_canvas.yview)
        self.thumb_canvas.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        self.thumb_canvas.pack(fill="both", expand=True, padx=(10, 0))
        self.thumb_inner = tk.Frame(self.thumb_canvas, bg=COLORS["sidebar"])
        self.thumb_window = self.thumb_canvas.create_window((0, 0), window=self.thumb_inner, anchor="nw")
        self.thumb_inner.bind("<Configure>", lambda _: self.thumb_canvas.configure(scrollregion=self.thumb_canvas.bbox("all")))
        self.thumb_canvas.bind("<Configure>", lambda e: self.thumb_canvas.itemconfigure(self.thumb_window, width=e.width))
        self.thumb_canvas.bind_all("<MouseWheel>", self._on_thumb_wheel)

        buttons = tk.Frame(self.left, bg=COLORS["sidebar"])
        buttons.pack(fill="x", padx=14, pady=12)
        self.add_btn = ttk.Button(buttons, text="＋  添加 PDF / OFD / 图片", style="Primary.TButton", command=self.add_files)
        self.add_btn.pack(fill="x", pady=(0, 6))
        manage = ttk.Frame(buttons)
        manage.pack(fill="x")
        ttk.Button(manage, text="移除已选", style="Secondary.TButton", command=self.remove_selected).pack(
            side="left", expand=True, fill="x", padx=(0, 6)
        )
        ttk.Button(manage, text="清空列表", style="Secondary.TButton", command=self.clear_items).pack(
            side="left", expand=True, fill="x"
        )
        self.errors_btn = ttk.Button(buttons, text="查看导入问题", command=self.show_import_errors)
        self.errors_btn.pack(fill="x", pady=(6, 0))
        self.errors_btn.state(["disabled"])
        tk.Label(
            buttons,
            text="移除只影响清单，原文件会保留",
            bg=COLORS["sidebar"],
            fg=COLORS["muted"],
            font=("Microsoft YaHei UI", 8),
        ).pack(pady=(6, 0))

    def _build_center(self) -> None:
        bar = tk.Frame(self.center, bg=COLORS["canvas"], height=40)
        bar.pack(fill="x", padx=24, pady=(8, 0))
        bar.pack_propagate(False)
        tk.Label(bar, text="打印预览", bg=COLORS["canvas"], fg=COLORS["text"], font=("Microsoft YaHei UI", 12, "bold")).pack(
            side="left", pady=8
        )
        self.status_label = tk.Label(
            self.center,
            textvariable=self.status,
            bg="#E2E8F0",
            fg=COLORS["muted"],
            font=("Microsoft YaHei UI", 8),
            padx=10,
            pady=4,
            wraplength=300,
            justify="left",
            anchor="w",
        )
        self.status_label.pack(fill="x", padx=24, pady=(0, 6))
        self.center.bind("<Configure>", lambda e: self.status_label.configure(wraplength=max(120, e.width - 68)))
        tk.Label(
            self.center, textvariable=self.output_var, bg=COLORS["canvas"], fg=COLORS["muted"], font=("Microsoft YaHei UI", 9), justify="left"
        ).pack(anchor="w", padx=24, pady=(0, 2))

        preview_wrap = tk.Frame(self.center, bg=COLORS["canvas"])
        preview_wrap.pack(fill="both", expand=True, padx=24)
        preview_wrap.rowconfigure(0, weight=1)
        preview_wrap.columnconfigure(0, weight=1)
        self.preview_canvas = tk.Canvas(preview_wrap, bg=COLORS["canvas"], highlightthickness=0, bd=0, cursor="fleur")
        hscroll = ttk.Scrollbar(preview_wrap, orient="horizontal", command=self.preview_canvas.xview)
        vscroll = ttk.Scrollbar(preview_wrap, orient="vertical", command=self.preview_canvas.yview)
        self.preview_canvas.grid(row=0, column=0, sticky="nsew")
        vscroll.grid(row=0, column=1, sticky="ns")
        hscroll.grid(row=1, column=0, sticky="ew")
        self.preview_canvas.configure(xscrollcommand=hscroll.set, yscrollcommand=vscroll.set)
        self.preview_canvas.bind("<Configure>", lambda _: self._render_preview())
        self.preview_canvas.bind("<ButtonPress-1>", lambda e: self.preview_canvas.scan_mark(e.x, e.y))
        self.preview_canvas.bind("<B1-Motion>", lambda e: self.preview_canvas.scan_dragto(e.x, e.y, gain=1))
        self.preview_canvas.bind("<MouseWheel>", self._on_preview_wheel)

        view_bar = tk.Frame(self.center, bg=COLORS["canvas"])
        view_bar.pack(fill="x", padx=24, pady=(4, 0))
        ttk.Button(view_bar, text="适合整页", style="Tool.TButton", command=lambda: self.fit_preview("page")).pack(side="left")
        ttk.Button(view_bar, text="适合宽度", style="Tool.TButton", command=lambda: self.fit_preview("width")).pack(side="left")
        self.zoom_var = tk.StringVar(value="整页")
        tk.Label(view_bar, textvariable=self.zoom_var, bg=COLORS["canvas"], fg=COLORS["muted"], font=("Microsoft YaHei UI", 8)).pack(
            side="right"
        )

        nav = tk.Frame(self.center, bg=COLORS["panel"], height=52, highlightthickness=1, highlightbackground=COLORS["border"])
        nav.pack(fill="x", padx=24, pady=(8, 16))
        nav.pack_propagate(False)
        inner = tk.Frame(nav, bg=COLORS["panel"])
        inner.pack(anchor="center", pady=6)
        ttk.Button(inner, text="|‹", style="Tool.TButton", width=3, command=lambda: self._go_page(0)).pack(side="left")
        ttk.Button(inner, text="‹", style="Tool.TButton", width=3, command=lambda: self._go_page(self.preview_page - 1)).pack(
            side="left"
        )
        self.page_label = ttk.Label(inner, text="0 / 0", width=9, anchor="center")
        self.page_label.pack(side="left", padx=5)
        ttk.Button(inner, text="›", style="Tool.TButton", width=3, command=lambda: self._go_page(self.preview_page + 1)).pack(
            side="left"
        )
        ttk.Button(inner, text="›|", style="Tool.TButton", width=3, command=self._go_last).pack(side="left")
        ttk.Separator(inner, orient="vertical").pack(side="left", fill="y", padx=10)
        ttk.Button(inner, text="−", style="Tool.TButton", width=3, command=lambda: self._zoom(-0.1)).pack(side="left")
        ttk.Button(inner, text="＋", style="Tool.TButton", width=3, command=lambda: self._zoom(0.1)).pack(side="left")

    def _build_right(self) -> None:
        setting_wrap = ttk.Frame(self.right)
        setting_wrap.pack(fill="both", expand=True, padx=16, pady=(12, 4))
        setting_canvas = tk.Canvas(setting_wrap, bg=COLORS["panel"], highlightthickness=0)
        setting_scroll = ttk.Scrollbar(setting_wrap, orient="vertical", command=setting_canvas.yview)
        setting_canvas.configure(yscrollcommand=setting_scroll.set)
        setting_scroll.pack(side="right", fill="y")
        setting_canvas.pack(side="left", fill="both", expand=True)
        pane = ttk.Frame(setting_canvas)
        pane_window = setting_canvas.create_window((0, 0), window=pane, anchor="nw")
        pane.bind("<Configure>", lambda _: setting_canvas.configure(scrollregion=setting_canvas.bbox("all")))
        setting_canvas.bind("<Configure>", lambda e: setting_canvas.itemconfigure(pane_window, width=e.width))
        self.setting_canvas = setting_canvas

        ttk.Label(pane, text="打印设置", style="Title.TLabel").grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 3))
        ttk.Label(pane, text="选择设备并调整输出方式", style="Muted.TLabel").grid(
            row=1, column=0, columnspan=3, sticky="w", pady=(0, 12)
        )

        ttk.Label(pane, text="打印机").grid(row=2, column=0, sticky="w", pady=5)
        self.printer_var = tk.StringVar()
        self.printer_box = ttk.Combobox(pane, textvariable=self.printer_var, state="readonly", width=12)
        self.printer_box.grid(row=2, column=1, sticky="ew", padx=(10, 6), pady=5)
        ttk.Button(pane, text="属性", style="Secondary.TButton", width=6, command=self.printer_properties).grid(
            row=2, column=2, pady=5
        )
        self.printer_box.bind("<<ComboboxSelected>>", lambda _: self._schedule_save())

        ttk.Label(pane, text="打印方式").grid(row=3, column=0, sticky="w", pady=5)
        self.duplex_var = tk.StringVar(value=_DUPLEX_LABELS.get(self.settings.duplex, "单面"))
        duplex_box = ttk.Combobox(
            pane, textvariable=self.duplex_var, values=tuple(_DUPLEX_LABELS.values()), state="readonly", width=12
        )
        duplex_box.grid(row=3, column=1, sticky="ew", padx=(10, 6), pady=5)
        duplex_box.bind("<<ComboboxSelected>>", lambda _: self._settings_changed())
        printer_tools = ttk.Frame(pane)
        printer_tools.grid(row=3, column=2, sticky="e", pady=5)
        ttk.Button(printer_tools, text="刷新", style="Compact.Tool.TButton", command=self._load_printers).pack(side="right")
        ttk.Button(printer_tools, text="队列", style="Compact.Tool.TButton", command=self.open_print_queue).pack(side="right")

        self.copies_var = tk.StringVar(value="1")
        copies = ttk.Spinbox(pane, from_=1, to=99, textvariable=self.copies_var, width=12, command=self._settings_changed)
        copies.grid(row=4, column=1, columnspan=2, sticky="ew", padx=(10, 0), pady=5)
        copies.bind("<KeyRelease>", lambda _: self._settings_changed())
        copies.bind("<FocusOut>", lambda _: self._validate_copies())
        copies.bind("<Return>", lambda _: self._validate_copies())
        self.copies_error = tk.StringVar()
        ttk.Label(pane, text="每张份数").grid(row=4, column=0, sticky="w", pady=5)

        ttk.Label(pane, text="纸张").grid(row=5, column=0, sticky="w", pady=5)
        self.paper_var = tk.StringVar(value=self.settings.paper)
        paper = ttk.Combobox(pane, textvariable=self.paper_var, values=tuple(PAPER_SIZES), state="readonly")
        paper.grid(row=5, column=1, sticky="ew", padx=(10, 6), pady=5)
        paper.bind("<<ComboboxSelected>>", lambda _: self._settings_changed())
        self.margin_var = tk.StringVar(value=f"边距 {self.settings.margin_mm:g}mm")
        ttk.Button(pane, textvariable=self.margin_var, style="Secondary.TButton", width=9, command=self.change_margin).grid(
            row=5, column=2, pady=5
        )

        ttk.Separator(pane).grid(row=6, column=0, columnspan=3, sticky="ew", pady=12)
        ttk.Label(pane, text="打印排版", style="Section.TLabel").grid(row=7, column=0, columnspan=3, sticky="w", pady=(0, 8))

        ttk.Label(pane, text="方向").grid(row=8, column=0, sticky="w", pady=5)
        self.orientation_var = tk.StringVar(value="landscape" if self.settings.landscape else "portrait")
        orient = ttk.Frame(pane)
        orient.grid(row=8, column=1, columnspan=2, sticky="w", padx=(10, 0), pady=5)
        ttk.Radiobutton(orient, text="纵向", variable=self.orientation_var, value="portrait", command=self._settings_changed).pack(
            side="left"
        )
        ttk.Radiobutton(
            orient, text="横向", variable=self.orientation_var, value="landscape", command=self._settings_changed
        ).pack(side="left", padx=16)

        ttk.Label(pane, text="版式").grid(row=9, column=0, sticky="nw", pady=8)
        self.layout_var = tk.StringVar(value=self.settings.layout)
        layout = ttk.Frame(pane)
        layout.grid(row=9, column=1, columnspan=2, sticky="ew", padx=(10, 0), pady=4)
        layout_cards = (
            ("single", "每页 1 张", "▭", 0, 0),
            ("vertical", "上下 2 张", "▭\n▭", 0, 1),
            ("horizontal", "左右 2 张", "▯ ▯", 1, 0),
            ("grid4", "四合一 2×2", "▯▯\n▯▯", 1, 1),
        )
        for col in (0, 1):
            layout.columnconfigure(col, weight=1)
        for value, title, glyph, r, c in layout_cards:
            card = tk.Radiobutton(
                layout,
                text=f"{glyph}\n{title}",
                variable=self.layout_var,
                value=value,
                command=self._settings_changed,
                indicatoron=False,
                relief="solid",
                bd=1,
                selectcolor=COLORS["brand_soft"],
                bg="#ffffff",
                activebackground="#F3F6FB",
                font=("Microsoft YaHei UI", 8),
                padx=6,
                pady=6,
                cursor="hand2",
            )
            card.grid(row=r, column=c, sticky="nsew", padx=(0, 5 if c == 0 else 0), pady=(0, 5 if r == 0 else 0))

        self.layout_hint = tk.StringVar()
        ttk.Label(pane, textvariable=self.layout_hint, style="Muted.TLabel", wraplength=260).grid(
            row=10, column=1, columnspan=2, sticky="w", padx=(10, 0), pady=(0, 4)
        )

        self.auto_rotate_var = tk.BooleanVar(value=self.settings.auto_rotate)
        ttk.Checkbutton(
            pane, text="自动旋转发票以适配版位", variable=self.auto_rotate_var, command=self._settings_changed
        ).grid(row=11, column=1, columnspan=2, sticky="w", padx=(10, 0), pady=(4, 2))

        crop_row = ttk.Frame(pane)
        crop_row.grid(row=12, column=1, columnspan=2, sticky="ew", padx=(10, 0), pady=(4, 6))
        self.crop_var = tk.BooleanVar(value=self.settings.crop_marks)
        ttk.Checkbutton(crop_row, text="添加裁剪线", variable=self.crop_var, command=self._settings_changed).pack(side="left")
        self.crop_style_var = tk.StringVar(value=_CROP_STYLE_LABELS.get(self.settings.crop_mark_style, "四角标记"))
        crop_style_box = ttk.Combobox(
            crop_row, textvariable=self.crop_style_var, values=tuple(_CROP_STYLE_LABELS.values()), state="readonly", width=13
        )
        crop_style_box.pack(side="right")
        crop_style_box.bind("<<ComboboxSelected>>", lambda _: self._settings_changed())

        ttk.Label(pane, text="分页").grid(row=13, column=0, sticky="w", pady=4)
        ttk.Label(pane, text="按发票顺序自动分页", style="Muted.TLabel").grid(
            row=13, column=1, columnspan=2, sticky="w", padx=(10, 0), pady=4
        )
        ttk.Label(pane, textvariable=self.copies_error, foreground=COLORS["danger"], wraplength=290).grid(
            row=14, column=0, columnspan=3, sticky="w", pady=3
        )
        ttk.Label(
            pane,
            text="每张发票连续排入所选份数，例如两张各 2 份：A、A、B、B。",
            style="Muted.TLabel",
            wraplength=300,
        ).grid(row=15, column=0, columnspan=3, sticky="w", pady=3)
        pane.columnconfigure(1, weight=1)

        bottom = ttk.Frame(self.right)
        bottom.pack(fill="x", padx=20, pady=(0, 14))
        ttk.Separator(bottom).pack(fill="x", pady=(0, 8))
        summary_row = ttk.Frame(bottom)
        summary_row.pack(fill="x", pady=(0, 8))
        self.summary_var = tk.StringVar(value="共 0 张发票，发票金额合计：—")
        ttk.Label(summary_row, textvariable=self.summary_var, wraplength=245).pack(side="left", anchor="w")
        summary_tools = ttk.Frame(summary_row)
        summary_tools.pack(side="right", anchor="n")
        self.copy_summary_btn = ttk.Button(
            summary_tools, text="复制汇总", style="Compact.Tool.TButton", command=self.copy_summary
        )
        self.copy_summary_btn.pack(anchor="e")
        self.export_csv_btn = ttk.Button(
            summary_tools, text="导出清单", style="Compact.Tool.TButton", command=self.export_summary_csv
        )
        self.export_csv_btn.pack(anchor="e", pady=(2, 0))

        actions = ttk.Frame(bottom)
        actions.pack(fill="x")
        self.export_btn = ttk.Button(actions, text="导出 PDF", style="Secondary.TButton", command=self.export_pdf)
        self.export_btn.pack(side="left", fill="x", expand=True, padx=(0, 8))
        self.print_btn = ttk.Button(actions, text="开始打印", style="Primary.TButton", command=self.print_document)
        self.print_btn.pack(side="left", fill="x", expand=True)

    def show_about(self) -> None:
        AboutDialog(self)

    def _submit(self, kind: str, work, done) -> None:
        self._cancel_kind(kind)
        self._job_serial += 1
        token, cancel = self._job_serial, threading.Event()
        self._jobs[kind] = (token, cancel, done)
        events = self._events

        def run() -> None:
            last_progress = [0.0]

            def progress(message: str) -> None:
                now = time.monotonic()
                if now - last_progress[0] >= 0.08:
                    last_progress[0] = now
                    events.put(("progress", kind, token, message, None))

            try:
                check_cancel(cancel)
                result = work(cancel, progress)
                events.put(("done", kind, token, result, None))
            except Exception as exc:
                events.put(("done", kind, token, None, exc))

        self._executor.submit(run)
        self._refresh_action_states()

    def _cancel_kind(self, kind: str) -> None:
        job = self._jobs.pop(kind, None)
        if job:
            job[1].set()

    def _poll_tasks(self) -> None:
        if self._closed:
            return
        for _ in range(100):
            try:
                event, kind, token, result, error = self._events.get_nowait()
            except queue.Empty:
                break
            current = self._jobs.get(kind)
            if current is None or current[0] != token:
                continue
            if event == "progress":
                if kind in ("import", "export", "print"):
                    self.progress_var.set(result)
            else:
                del self._jobs[kind]
                if error:
                    if isinstance(error, TaskCancelled):
                        if kind in ("import", "export", "print"):
                            self.status.set(
                                "任务已取消；已进入打印队列的任务请在队列中检查。" if kind == "print" else "任务已取消"
                            )
                    else:
                        self.status.set(
                            {
                                "import": "导入失败",
                                "preview": "预览失败",
                                "render": "预览显示失败",
                                "export": "导出失败",
                                "print": "打印提交失败",
                            }.get(kind, "处理失败")
                        )
                        if kind in ("preview", "render"):
                            self.preview_data = None
                            self.preview_count = 0
                            self.preview_canvas.delete("all")
                            self._draw_empty("预览失败，请检查源文件是否仍可访问。")
                        messagebox.showerror("处理失败", str(error), parent=self)
                else:
                    current[2](result)
                if self._closed:
                    return
                self._refresh_action_states()
        if not self._closed:
            self._poll_job = self.after(50, self._poll_tasks)

    def _refresh_action_states(self) -> None:
        busy = any(k in self._jobs for k in ("import", "export", "print"))
        valid = self._copies_value() is not None and any(x.selected for x in self.items)
        has_items = bool(self.items)
        self.export_btn.state(["!disabled"] if valid and not busy else ["disabled"])
        self.print_btn.state(["!disabled"] if valid and not busy and self.printer_var.get() and win32ui else ["disabled"])
        self.cancel_btn.state(["!disabled"] if busy else ["disabled"])
        self.add_btn.state(["disabled"] if busy else ["!disabled"])
        self.undo_btn.state(["!disabled"] if self._undo_stack else ["disabled"])
        self.copy_summary_btn.state(["!disabled"] if has_items else ["disabled"])
        self.export_csv_btn.state(["!disabled"] if has_items and not busy else ["disabled"])
        if not busy:
            self.progress_var.set("就绪 · 仅输出已勾选发票")

    def cancel_task(self) -> None:
        for kind in ("print", "export", "import"):
            if kind in self._jobs:
                self._jobs[kind][1].set()
                self._pending_paths.clear()
                self.progress_var.set("正在取消，请稍候…")
                self.cancel_btn.state(["disabled"])
                return

    def _load_printers(self) -> None:
        previous = self.printer_var.get() or self._saved_printer
        names: list[str] = []
        default = ""
        if win32print:
            try:
                flags = win32print.PRINTER_ENUM_LOCAL | win32print.PRINTER_ENUM_CONNECTIONS
                names = sorted({p[2] for p in win32print.EnumPrinters(flags)})
                try:
                    default = win32print.GetDefaultPrinter()
                except Exception:
                    pass
            except Exception as exc:
                self.status.set(f"无法刷新打印机：{exc}")
        self.printer_box["values"] = names
        self.printer_var.set(previous if previous in names else default if default in names else names[0] if names else "")
        if not names:
            self.status.set("未找到打印机，仍可导出 PDF")
        if hasattr(self, "cancel_btn"):
            self._refresh_action_states()

    def open_print_queue(self) -> None:
        name = self.printer_var.get()
        if not name:
            messagebox.showinfo("打印队列", "请先选择打印机。", parent=self)
            return
        try:
            subprocess.Popen(["rundll32.exe", "printui.dll,PrintUIEntry", "/o", "/n", name])
        except OSError as exc:
            messagebox.showerror("打印队列", str(exc), parent=self)

    def add_files(self) -> None:
        paths = filedialog.askopenfilenames(title="选择 PDF、OFD、图片或 ZIP 发票", filetypes=IMPORT_FILETYPES)
        if paths:
            self.add_paths(paths)

    def add_paths(self, paths) -> None:
        paths = tuple(str(p) for p in paths)
        if not paths:
            return
        if "import" in self._jobs:
            self._pending_paths.extend(paths)
            self.status.set("文件已加入待导入队列")
            return
        if "print" in self._jobs or "export" in self._jobs:
            self.status.set("请等待当前输出任务完成后再导入")
            return
        existing = {(canonical_path(x.path), x.page_no) for x in self.items}
        recursive = self.recursive_var.get()
        has_zip = any(Path(p).suffix.lower() in ARCHIVE_EXTENSIONS or Path(p).is_dir() for p in paths)
        temp_dir = self._ensure_zip_temp_dir() if has_zip else None
        self.status.set("正在读取发票…")

        def work(cancel, progress):
            expanded, pre_errors = collect_import_paths(paths, recursive=recursive, temp_dir=temp_dir, cancel=cancel)
            items, errors, duplicates, cancelled = read_invoice_paths(expanded, existing, cancel, progress)
            return items, pre_errors + errors, duplicates, cancelled

        self._submit("import", work, self._import_done)

    def _import_done(self, result) -> None:
        items, errors, duplicates, cancelled = result
        existing = {(canonical_path(x.path), x.page_no) for x in self.items}
        added = 0
        for item in items:
            key = canonical_path(item.path), item.page_no
            if key not in existing:
                item.import_order = self._next_order
                self._next_order += 1
                self.items.append(item)
                existing.add(key)
                added += 1
        self.import_errors = errors
        self.errors_btn.configure(text=f"查看导入问题（{len(errors)}）" if errors else "查看导入问题")
        self.errors_btn.state(["!disabled"] if errors else ["disabled"])
        self._sort_items()
        dup_warn = f"，检测到 {len(self._duplicate_orders)} 张疑似重复发票" if self._duplicate_orders else ""
        detail = f"{'导入已取消，保留' if cancelled else '已添加'} {added} 张，跳过重复 {duplicates} 张{dup_warn}"
        if errors:
            detail += f"，{len(errors)} 个文件有问题（见左下角）"
        self.status.set(detail)
        if self._pending_paths and not cancelled:
            paths, self._pending_paths = self._pending_paths, []
            self.add_paths(paths)

    def show_import_errors(self) -> None:
        ImportErrorsDialog(self, self.import_errors)

    def _sort_items(self) -> None:
        for item in self.items:
            if item.import_order < 0:
                item.import_order = self._next_order
                self._next_order += 1
        mode = self.sort_var.get()
        if mode == "文件名":
            self.items.sort(key=lambda x: (Path(x.path).name.casefold(), x.page_no, x.import_order))
        elif mode == "金额从高到低":
            self.items.sort(key=lambda x: (x.amount is None, -(x.amount or 0), x.import_order))
        elif mode == "添加顺序":
            self.items.sort(key=lambda x: x.import_order)
        self._duplicate_orders = find_duplicate_orders(self.items)
        self._refresh_thumbnails()
        self._update_summary()
        self._schedule_preview()

    def _list_view_changed(self) -> None:
        self._refresh_thumbnails()
        self._schedule_save()

    def _visible_items(self) -> list[tuple[int, InvoicePage]]:
        mode = self.filter_var.get()
        return [
            (i, x)
            for i, x in enumerate(self.items)
            if mode == "全部"
            or (mode == "金额未识别" and x.amount is None)
            or (mode == "金额待核对" and x.amount is not None and not x.amount_verified)
            or (mode == "疑似重复" and x.import_order in self._duplicate_orders)
        ]

    def _get_thumb_photo(self, item: InvoicePage) -> ImageTk.PhotoImage:
        key = (item.import_order, item.rotation % 360)
        cached = self._thumb_photo_cache.get(key)
        if cached is not None:
            return cached
        with Image.open(io.BytesIO(item.thumb_png)) as img:
            if item.rotation % 360:
                # PyMuPDF 顺时针旋转角度对应 PIL 逆时针负角度
                rotated = img.rotate(-(item.rotation % 360), expand=True)
                rotated.thumbnail((112, 150), Image.Resampling.LANCZOS)
                photo = ImageTk.PhotoImage(rotated)
            else:
                photo = ImageTk.PhotoImage(img)
        self._thumb_photo_cache[key] = photo
        return photo

    def _card_border_color(self, order: int) -> str:
        if order == self._highlight_order:
            return COLORS["brand"]
        if order in self._duplicate_orders:
            return COLORS["warning"]
        return COLORS["border"]

    def _refresh_thumbnails(self, reset_scroll: bool = True) -> None:
        first = self.thumb_canvas.yview()[0]
        if self._thumb_reset_job:
            self.after_cancel(self._thumb_reset_job)
            self._thumb_reset_job = None
        for child in self.thumb_inner.winfo_children():
            child.destroy()
        self.thumb_images.clear()
        self._card_widgets.clear()
        self._selection_vars = []
        # 清理已不在列表中的缩略图缓存
        active_orders = {x.import_order for x in self.items}
        for key in list(self._thumb_photo_cache):
            if key[0] not in active_orders:
                del self._thumb_photo_cache[key]

        visible = self._visible_items()
        if not visible:
            empty = (
                "暂无发票\n拖入 PDF、OFD、图片、ZIP 或文件夹，\n或点击下方添加"
                if not self.items
                else "没有符合筛选条件的发票\n可切回“全部”查看"
            )
            tk.Label(
                self.thumb_inner,
                text=empty,
                bg=COLORS["sidebar"],
                fg=COLORS["muted"],
                font=("Microsoft YaHei UI", 9),
                wraplength=216,
            ).pack(padx=12, pady=30)

        for index, item in visible:
            is_dup = item.import_order in self._duplicate_orders
            card = tk.Frame(
                self.thumb_inner,
                bg="white",
                highlightthickness=2 if item.import_order == self._highlight_order else 1,
                highlightbackground=self._card_border_color(item.import_order),
            )
            card.pack(fill="x", padx=7, pady=4)
            card._invoice_order = item.import_order  # type: ignore[attr-defined]
            self._card_widgets[item.import_order] = card

            top = tk.Frame(card, bg="white")
            top.pack(fill="x", padx=5, pady=4)
            selected = tk.BooleanVar(value=item.selected)
            self._selection_vars.append(selected)
            rot_suffix = f" ({item.rotation}°)" if item.rotation else ""
            ttk.Checkbutton(
                top,
                text=f"发票 {index + 1}{rot_suffix}",
                variable=selected,
                command=lambda i=index, v=selected: self.set_selected(i, v.get()),
            ).pack(side="left")
            ttk.Button(top, text="移除", style="Compact.Tool.TButton", command=lambda i=index: self.remove_item(i)).pack(
                side="right"
            )
            ttk.Button(
                top, text="↻", width=2, style="Compact.Tool.TButton", command=lambda i=index: self.rotate_item(i)
            ).pack(side="right", padx=(0, 2))

            if is_dup:
                tk.Label(
                    card,
                    text="⚠ 疑似重复发票（同内容或同发票号）",
                    bg=COLORS["warning_soft"],
                    fg=COLORS["warning"],
                    font=("Microsoft YaHei UI", 8),
                    padx=6,
                    pady=2,
                ).pack(fill="x", padx=6, pady=(0, 3))

            if not self.compact_var.get():
                image = self._get_thumb_photo(item)
                self.thumb_images.append(image)
                thumbnail = tk.Label(card, image=image, bg="#F8FAFC", cursor="hand2")
                thumbnail.pack(pady=(0, 4))
                self._bind_card_drag(thumbnail, item.import_order)

            label = tk.Label(
                card,
                text=item.label,
                bg="white",
                fg=COLORS["text"],
                font=("Microsoft YaHei UI", 8),
                wraplength=220,
                cursor="hand2",
            )
            label.pack(padx=6)
            self._bind_card_drag(label, item.import_order)

            amount = (
                "金额未识别 · 点击填写"
                if item.amount is None
                else f"¥ {item.amount:,.2f} · {'已核对' if item.amount_verified else '待核对'}"
            )
            tk.Button(
                card,
                text=amount,
                command=lambda i=index: self.edit_amount(i),
                relief="flat",
                bg="white",
                fg=COLORS["muted"] if item.amount is None else "#0F766E",
                font=("Microsoft YaHei UI", 8),
                cursor="hand2",
            ).pack(pady=(1, 4))

        self._thumb_reset_job = self.after_idle(lambda: self._restore_thumb_scroll(0 if reset_scroll else first))

    def _bind_card_drag(self, widget: tk.Widget, order: int) -> None:
        widget.bind("<ButtonPress-1>", lambda e: setattr(self, "_card_drag", (order, e.x_root, e.y_root)))
        widget.bind("<ButtonRelease-1>", self._finish_card_drag)

    def _finish_card_drag(self, event) -> None:
        drag = getattr(self, "_card_drag", None)
        self._card_drag = None
        if drag is None:
            return
        source, x, y = drag
        if abs(event.x_root - x) + abs(event.y_root - y) < 8:
            index = next((i for i, item in enumerate(self.items) if item.import_order == source), None)
            if index is not None:
                self._jump_to_item(index)
            return
        widget = self.winfo_containing(event.x_root, event.y_root)
        while widget is not None and not hasattr(widget, "_invoice_order"):
            widget = getattr(widget, "master", None)
        if widget is not None:
            after = event.y_root > widget.winfo_rooty() + widget.winfo_height() / 2
            self.move_item(source, widget._invoice_order, after)

    def move_item(self, source_order: int, target_order: int, after: bool = False) -> None:
        if source_order == target_order:
            return
        source = next((x for x in self.items if x.import_order == source_order), None)
        target = next((x for x in self.items if x.import_order == target_order), None)
        if source is None or target is None:
            return
        self.items.remove(source)
        self.items.insert(self.items.index(target) + int(after), source)
        self.sort_var.set("手动顺序")
        self._sort_items()
        self.status.set("已调整打印顺序；选择“添加顺序”可恢复导入顺序")

    def rotate_item(self, index: int, angle: int = 90) -> None:
        if not 0 <= index < len(self.items):
            return
        item = self.items[index]
        item.rotation = (item.rotation + angle) % 360
        self._refresh_thumbnails(reset_scroll=False)
        self._schedule_preview()
        self.status.set(f"已旋转“{item.label}”至 {item.rotation}°（不影响原文件）")

    def _restore_thumb_scroll(self, fraction: float) -> None:
        self._thumb_reset_job = None
        self.thumb_canvas.configure(scrollregion=self.thumb_canvas.bbox("all"))
        self.thumb_canvas.yview_moveto(fraction)

    def set_selected(self, index: int, selected: bool) -> None:
        if 0 <= index < len(self.items):
            self.items[index].selected = bool(selected)
            self._update_summary()
            self._schedule_preview()

    def select_all(self, selected: bool) -> None:
        for _, item in self._visible_items():
            item.selected = selected
        self._refresh_thumbnails(reset_scroll=False)
        self._update_summary()
        self._schedule_preview()
        self.status.set("已更新当前筛选结果的勾选状态")

    def edit_amount(self, index: int) -> None:
        if not 0 <= index < len(self.items):
            return
        item = self.items[index]
        initial = "" if item.amount is None else f"{item.amount:.2f}"
        while True:
            raw = simpledialog.askstring(
                "核对发票金额",
                f"{item.label}\n请输入原票价税合计；确认后标记为已核对。\n留空表示未识别。仅修改清单金额。",
                initialvalue=initial,
                parent=self,
            )
            if raw is None:
                return
            try:
                current = next((i for i, x in enumerate(self.items) if x.import_order == item.import_order), None)
                if current is None:
                    self.status.set("该发票已移除，请恢复后再核对金额")
                    return
                self.set_amount(current, raw)
                return
            except ValueError as exc:
                messagebox.showwarning("金额格式", str(exc), parent=self)
                initial = raw

    def set_amount(self, index: int, raw: str) -> None:
        value = parse_amount(raw)
        self.items[index].amount = value
        self.items[index].amount_verified = value is not None
        self._sort_items()
        self.status.set("清单金额已更新，原文件内容保留")

    def _remember_removal(self, indices) -> None:
        removed = [(i, self.items[i]) for i in sorted(set(indices)) if 0 <= i < len(self.items)]
        if not removed:
            return
        self._undo_stack.append(removed)
        self._undo_stack = self._undo_stack[-20:]
        for i, _ in reversed(removed):
            self.items.pop(i)
        self._duplicate_orders = find_duplicate_orders(self.items)
        self.preview_page = min(self.preview_page, max(0, self._preview_page_count() - 1))
        self._refresh_thumbnails(reset_scroll=False)
        self._update_summary()
        self._schedule_preview()
        self.status.set(f"已移除 {len(removed)} 张，可点击“撤销移除”恢复")

    def remove_item(self, item_index: int) -> None:
        self._remember_removal([item_index])

    def remove_selected(self) -> None:
        self._remember_removal([i for i, x in enumerate(self.items) if x.selected])

    def clear_items(self) -> None:
        self._remember_removal(range(len(self.items)))

    def undo_remove(self) -> None:
        if not self._undo_stack:
            return
        removed = self._undo_stack.pop()
        existing = {(canonical_path(x.path), x.page_no) for x in self.items}
        for position, item in removed:
            key = canonical_path(item.path), item.page_no
            if key not in existing:
                self.items.insert(min(position, len(self.items)), item)
                existing.add(key)
        self._sort_items()
        self.status.set("已恢复上一次移除的发票")

    def _selected_items(self) -> list[InvoicePage]:
        return [x for x in self.items if x.selected]

    def _copies_value(self) -> int | None:
        raw = str(self.copies_var.get()).strip()
        return int(raw) if re.fullmatch(r"[0-9]{1,2}", raw) and 1 <= int(raw) <= 99 else None

    def _validate_copies(self) -> bool:
        value = self._copies_value()
        if value is None:
            self.copies_error.set("每张份数请输入 1～99 的整数，修正后才能输出。")
        else:
            self.copies_var.set(str(value))
            self.copies_error.set("")
            if value != self.settings.copies:
                self._sync_settings()
                self._schedule_preview()
        self._refresh_action_states()
        return value is not None

    def _slots_per_page(self) -> int:
        layout = self.layout_var.get()
        if layout == "grid4":
            return 4
        if layout in ("vertical", "horizontal"):
            return 2
        return 1

    def _preview_page_count(self) -> int:
        count = self._copies_value()
        per_page = self._slots_per_page()
        return (len(self._selected_items()) * count + per_page - 1) // per_page if count else 0

    def _update_summary(self) -> None:
        selected = self._selected_items()
        has_amount = any(x.amount is not None for x in selected)
        total = sum_amounts(selected)
        unknown = sum(1 for x in selected if x.amount is None)
        pending = sum(1 for x in selected if x.amount is not None and not x.amount_verified)
        dup_count = sum(1 for x in selected if x.import_order in self._duplicate_orders)
        dup_text = f" · 疑似重复 {dup_count} 张" if dup_count else ""
        self.summary_var.set(
            f"已选 {len(selected)} / 共 {len(self.items)} 张\n"
            f"已识别金额合计：{'¥ ' + format(total, ',.2f') if has_amount else '—'}\n"
            f"未识别 {unknown} 张 · 待核对 {pending} 张{dup_text}"
        )
        self.count_var.set(f"{len(selected)}/{len(self.items)} 张")
        self._sync_settings()
        self._refresh_action_states()

    def _sync_settings(self) -> None:
        self.settings.paper = self.paper_var.get()
        self.settings.landscape = self.orientation_var.get() == "landscape"
        self.settings.layout = self.layout_var.get()
        self.settings.crop_marks = self.crop_var.get()
        self.settings.auto_rotate = self.auto_rotate_var.get()
        self.settings.duplex = _DUPLEX_BY_LABEL.get(self.duplex_var.get(), "simplex")
        self.settings.crop_mark_style = _CROP_STYLE_BY_LABEL.get(self.crop_style_var.get(), "corner")
        count = self._copies_value()
        if count is not None:
            self.settings.copies = count
        self.copies_error.set("" if count is not None else "每张份数请输入 1～99 的整数，修正后才能输出。")
        per_page = len(layout_slots(self.settings))
        selected = len(self._selected_items())
        pages = (selected * (count or 0) + per_page - 1) // per_page
        layout_name = {
            "single": "每页 1 张",
            "vertical": "上下 2 张",
            "horizontal": "左右 2 张",
            "grid4": "四合一 2×2",
        }[self.settings.layout]
        orientation = "横向" if self.settings.landscape else "纵向"
        detail = f"{selected} 张 × {count} 份，共 {selected * count} 张 · 使用 {pages} 页纸" if count else "份数无效，请修正"
        self.output_var.set(f"{self.settings.paper} · {orientation} · {layout_name}\n{detail}")
        self.layout_hint.set(
            {
                "horizontal": "左右排版可勾选“自动旋转”以充分利用纸张空间。",
                "vertical": "上下排版通常适合横版增值税电子发票。",
                "grid4": "四合一适合火车票、打车小票或定额小发票。",
                "single": "每页放置一张发票。",
            }[self.settings.layout]
        )

    def _settings_changed(self) -> None:
        self._sync_settings()
        self._refresh_action_states()
        self._schedule_preview()
        self._schedule_save()

    def change_margin(self) -> None:
        dialog = MarginDialog(self, self.settings.margin_mm)
        self.wait_window(dialog)
        if dialog.result is not None:
            self.settings.margin_mm = dialog.result
            self.margin_var.set(f"边距 {dialog.result:g}mm")
            self._schedule_preview()
            self._schedule_save()

    def _schedule_save(self) -> None:
        if self._save_job:
            self.after_cancel(self._save_job)
        self._save_job = self.after(400, self._save_preferences)

    def _save_preferences(self) -> None:
        self._save_job = None
        values = {
            k: getattr(self.settings, k)
            for k in ("paper", "landscape", "layout", "crop_marks", "crop_mark_style", "margin_mm", "auto_rotate", "duplex")
        }
        values.update(
            printer=self.printer_var.get(),
            compact=self.compact_var.get(),
            recursive_drop=self.recursive_var.get(),
        )
        try:
            self.preferences_path.parent.mkdir(parents=True, exist_ok=True)
            write_export(self.preferences_path, json.dumps(values, ensure_ascii=False, indent=2).encode("utf-8"), [])
        except OSError:
            self.status.set("本次设置无法保存，请检查设置目录权限")

    def _schedule_preview(self) -> None:
        self._cancel_kind("preview")
        self._cancel_kind("render")
        if self._preview_job:
            self.after_cancel(self._preview_job)
        if self._render_job:
            self.after_cancel(self._render_job)
            self._render_job = None
        self._preview_dirty = True
        self.zoom_var.set("预览更新中…")
        self._preview_job = self.after(130, self._rebuild_preview)

    def _draw_empty(self, message: str = "将 PDF、OFD、图片、ZIP 或文件夹拖到这里\n也可以点击左下角添加") -> None:
        self.preview_canvas.delete("all")
        width, height = self.preview_canvas.winfo_width(), self.preview_canvas.winfo_height()
        self.preview_canvas.configure(scrollregion=(0, 0, width, height))
        self.preview_canvas.create_text(
            width / 2,
            height / 2,
            text=message,
            fill=COLORS["muted"],
            font=("Microsoft YaHei UI", 10),
            width=max(120, width - 40),
            justify="center",
        )
        self.page_label.configure(text="0 / 0")
        self.zoom_var.set("整页")

    def _rebuild_preview(self) -> None:
        if self._preview_job:
            self.after_cancel(self._preview_job)
        self._preview_job = None
        self._sync_settings()
        items = [replace(x) for x in self._selected_items()]
        if not items or self._copies_value() is None:
            self.preview_data = None
            self.preview_count = 0
            self._preview_dirty = False
            self._draw_empty(
                "请勾选至少一张发票"
                if self.items and not items
                else "请修正每张份数"
                if items
                else "将 PDF、OFD、图片、ZIP 或文件夹拖到这里\n也可以点击左下角添加"
            )
            return
        settings = replace(self.settings)
        compose_fn = resolve_hook("compose_pdf", compose_pdf)

        def build(cancel, _progress):
            return compose_fn(items, settings, cancel=cancel, compress=False), settings, [x.import_order for x in items]

        self._submit("preview", build, self._preview_ready)

    def _preview_ready(self, result) -> None:
        self.preview_data, self._preview_settings, self._preview_orders = result
        slots_count = len(layout_slots(self._preview_settings))
        self.preview_count = (len(self._preview_orders) * self._preview_settings.copies + slots_count - 1) // slots_count
        self.preview_page = max(0, min(self.preview_page, self.preview_count - 1))
        self._preview_dirty = False
        self._reset_preview_view = True
        self._render_preview()

    def _render_preview(self) -> None:
        if self._closed:
            return
        if not self.preview_data or self._preview_dirty:
            if not self.items:
                self._draw_empty()
            return
        self._cancel_kind("render")
        if self._render_job:
            self.after_cancel(self._render_job)
        self._render_job = self.after(65, self._request_render)

    def _request_render(self) -> None:
        self._render_job = None
        if not self.preview_data or self._preview_dirty:
            return
        size = (
            max(120, self.preview_canvas.winfo_width() - 32),
            max(120, self.preview_canvas.winfo_height() - 32),
        )
        highlights: list[int] | None = None
        if self._highlight_order in self._preview_orders:
            start_idx = self._preview_orders.index(self._highlight_order) * self._preview_settings.copies
            highlights = list(range(start_idx, start_idx + self._preview_settings.copies))
        data, page, mode, zoom, settings = (
            self.preview_data,
            self.preview_page,
            self.zoom_mode,
            self.zoom,
            replace(self._preview_settings),
        )
        self._submit(
            "render",
            lambda cancel, _progress: render_pdf_preview(data, page, size, mode, zoom, highlights, settings, cancel),
            self._show_preview,
        )

    def _show_preview(self, result) -> None:
        png, self.preview_count, self.preview_page, scale, highlights = result
        image = Image.open(io.BytesIO(png))
        self.preview_image = ImageTk.PhotoImage(image)
        canvas = self.preview_canvas
        old_x, old_y = canvas.xview()[0], canvas.yview()[0]
        width, height = max(canvas.winfo_width(), image.width + 32), max(canvas.winfo_height(), image.height + 32)
        left, top = (width - image.width) / 2, (height - image.height) / 2
        canvas.delete("all")
        canvas.configure(scrollregion=(0, 0, width, height))
        canvas.create_rectangle(left + 5, top + 5, left + image.width + 5, top + image.height + 5, fill="#d8dbe0", outline="")
        canvas.create_image(left, top, anchor="nw", image=self.preview_image)
        for box in highlights or ():
            x0, y0, x1, y1 = box
            canvas.create_rectangle(
                left + x0, top + y0, left + x1, top + y1, outline=COLORS["brand"], width=2, dash=(5, 3)
            )
        reset = getattr(self, "_reset_preview_view", False)
        canvas.xview_moveto(0 if reset else old_x)
        canvas.yview_moveto(0 if reset else old_y)
        self._reset_preview_view = False
        self.page_label.configure(text=f"{self.preview_page + 1} / {self.preview_count}")
        self.zoom_var.set(f"{'整页' if self.zoom_mode == 'page' else '宽度'} · {scale * 100:.0f}% · 可拖动查看")

    def _go_page(self, page: int) -> None:
        if self.preview_count:
            self.preview_page = max(0, min(page, self.preview_count - 1))
            self._reset_preview_view = True
            self._render_preview()

    def _go_last(self) -> None:
        self._go_page(self.preview_count - 1)

    def _jump_to_item(self, item_index: int) -> None:
        if not 0 <= item_index < len(self.items):
            return
        item = self.items[item_index]
        if not item.selected:
            self.status.set("该发票未勾选，请先勾选后查看输出预览")
            return
        old_highlight = self._highlight_order
        self._highlight_order = item.import_order
        selected = self._selected_items()
        self.preview_page = selected.index(item) * (self._copies_value() or 1) // self._slots_per_page()
        # 增量更新高亮边框，避免重建整个缩略图列表导致卡顿
        if old_highlight is not None and old_highlight in self._card_widgets:
            self._card_widgets[old_highlight].configure(
                highlightthickness=1, highlightbackground=self._card_border_color(old_highlight)
            )
        if item.import_order in self._card_widgets:
            self._card_widgets[item.import_order].configure(
                highlightthickness=2, highlightbackground=self._card_border_color(item.import_order)
            )
        self._reset_preview_view = True
        self._render_preview()

    def fit_preview(self, mode: str) -> None:
        self.zoom_mode, self.zoom = mode, 1.0
        self._reset_preview_view = True
        self._render_preview()

    def _zoom(self, delta: float) -> None:
        self.zoom = max(0.4, min(4.0, round(self.zoom + delta, 2)))
        self._render_preview()

    def _on_preview_wheel(self, event) -> str:
        if event.state & 4:
            self._zoom(0.1 if event.delta > 0 else -0.1)
        else:
            steps = max(1, round(abs(event.delta) / 120 * 3))
            self.preview_canvas.yview_scroll(-steps if event.delta > 0 else steps, "units")
        return "break"

    def _on_thumb_wheel(self, event) -> str | None:
        widget = getattr(event, "widget", None) or self.winfo_containing(event.x_root, event.y_root)
        ancestors = []
        while widget is not None:
            ancestors.append(widget)
            widget = getattr(widget, "master", None)
        canvas = (
            self.thumb_canvas
            if self.thumb_canvas in ancestors or self.thumb_inner in ancestors
            else self.setting_canvas
            if self.setting_canvas in ancestors
            else None
        )
        if canvas is None:
            return None
        first, last = canvas.yview()
        steps = max(1, round(abs(event.delta) / 120 * 3))
        if event.delta > 0:
            if first <= 0.0001:
                canvas.yview_moveto(0)
            else:
                canvas.yview_scroll(-steps, "units")
        elif event.delta < 0:
            if last >= 0.9999:
                canvas.yview_moveto(max(0, 1 - (last - first)))
            else:
                canvas.yview_scroll(steps, "units")
        return "break"

    def copy_summary(self) -> None:
        if not self.items:
            return
        text = format_summary_text(self.items)
        self.clipboard_clear()
        self.clipboard_append(text)
        self.status.set("已复制已选发票金额汇总到剪贴板")

    def export_summary_csv(self) -> None:
        if not self.items:
            messagebox.showinfo("导出清单", "当前列表没有可导出的发票记录。", parent=self)
            return
        path = filedialog.asksaveasfilename(
            title="导出发票金额汇总清单",
            defaultextension=".csv",
            initialfile=f"发票汇总清单_{datetime.now():%Y%m%d_%H%M%S}.csv",
            filetypes=[("CSV 表格（Excel 可直接打开）", "*.csv")],
        )
        if not path:
            return
        try:
            data = build_summary_csv(self.items)
            write_export(path, data, [x.path for x in self.items])
            self.status.set(f"已导出汇总清单：{Path(path).name}")
        except Exception as exc:
            messagebox.showerror("导出清单失败", str(exc), parent=self)

    def _output_snapshot(self):
        if any(k in self._jobs for k in ("import", "export", "print")):
            self.status.set("请等待当前导入或输出任务完成")
            return None
        if not self._validate_copies():
            return None
        items = [replace(x) for x in self._selected_items()]
        if not items:
            messagebox.showinfo("输出发票", "请先添加并勾选至少一张发票。", parent=self)
            return None
        self._sync_settings()
        self._schedule_save()
        return items, replace(self.settings)

    def export_pdf(self) -> None:
        snapshot = self._output_snapshot()
        if snapshot is None:
            return
        path = filedialog.asksaveasfilename(
            title="导出排版后的 PDF",
            defaultextension=".pdf",
            initialfile=f"发票排版_{datetime.now():%Y%m%d_%H%M%S}.pdf",
            filetypes=[("PDF 文件", "*.pdf")],
        )
        if path:
            self.export_to_path(path, snapshot)

    def export_to_path(self, path, snapshot=None) -> bool:
        snapshot = snapshot or self._output_snapshot()
        if snapshot is None:
            return False
        sources = tuple(x.path for x in self.items)
        if canonical_path(path) in {canonical_path(p) for p in sources}:
            messagebox.showwarning("保护原始发票", "不能覆盖已导入的原始文件，请选择其他文件名。", parent=self)
            return False
        items, settings = snapshot
        compose_fn = resolve_hook("compose_pdf", compose_pdf)

        def export(cancel, progress):
            data = compose_fn(items, settings, cancel=cancel, progress=progress, compress=True)
            write_export(path, data, sources, cancel)
            return str(path)

        self.status.set("正在导出 PDF…")
        self._submit("export", export, self._export_done)
        return True

    def _export_done(self, path: str) -> None:
        self.status.set(f"已导出：{Path(path).name}")
        if messagebox.askyesno("导出完成", f"已保存到：\n{path}\n\n是否立即打开？", parent=self):
            try:
                os.startfile(path)
            except OSError as exc:
                messagebox.showerror("打开 PDF", f"文件已保存，但无法打开：\n{exc}", parent=self)

    def printer_properties(self) -> None:
        name = self.printer_var.get()
        if name:
            try:
                subprocess.Popen(["rundll32.exe", "printui.dll,PrintUIEntry", "/e", "/n", name])
            except OSError as exc:
                messagebox.showerror("打印机属性", str(exc), parent=self)

    def print_document(self) -> None:
        snapshot = self._output_snapshot()
        if snapshot is None:
            return
        printer = self.printer_var.get()
        if not printer or not win32ui:
            messagebox.showerror("开始打印", "未找到可用的 Windows 打印机，请刷新打印机列表。", parent=self)
            return
        items, settings = snapshot
        pages = (len(items) * settings.copies + len(layout_slots(settings)) - 1) // len(layout_slots(settings))
        direction = "横向" if settings.landscape else "纵向"
        duplex_label = _DUPLEX_LABELS.get(settings.duplex, "单面")
        if not messagebox.askokcancel(
            "确认打印",
            f"打印机：{printer}\n纸张：{settings.paper} · {direction} · {duplex_label}\n"
            f"已选发票：{len(items)} 张\n每张 {settings.copies} 份，共 {len(items) * settings.copies} 张，使用 {pages} 页纸\n\n"
            "确认提交打印任务？",
            parent=self,
        ):
            return
        compose_fn = resolve_hook("compose_pdf", compose_pdf)
        print_fn = resolve_hook("print_pdf_bytes", print_pdf_bytes)

        def output(cancel, progress):
            data = compose_fn(items, settings, cancel=cancel, progress=progress, compress=False)
            check_cancel(cancel)
            print_fn(data, printer, settings, cancel=cancel, progress=progress)

        self.status.set("正在生成并提交打印任务…")
        self._submit("print", output, self._print_done)

    def _print_done(self, _result=None) -> None:
        self.status.set("已提交打印任务，可通过“打印队列”检查状态")
        messagebox.showinfo(
            "已提交打印任务",
            "任务已提交到 Windows 打印队列。\n实际出纸状态请通过“打印队列”或打印机检查。",
            parent=self,
        )

    def _on_close(self) -> None:
        busy = any(k in self._jobs for k in ("import", "export", "print"))
        if busy and not messagebox.askokcancel(
            "任务仍在处理",
            "退出将取消尚未完成的导入、导出或打印提交。\n已进入打印队列的任务请在打印队列中检查。\n\n确定退出？",
            parent=self,
        ):
            return
        self._save_preferences()
        self.destroy()

    def destroy(self) -> None:
        if self._closed:
            return
        self._closed = True
        for _, cancel, _ in self._jobs.values():
            cancel.set()
        self._jobs.clear()
        for name in ("_preview_job", "_render_job", "_thumb_reset_job", "_save_job", "_poll_job"):
            job = getattr(self, name, None)
            if job:
                try:
                    self.after_cancel(job)
                except tk.TclError:
                    pass
                setattr(self, name, None)
        self._executor.shutdown(wait=False, cancel_futures=True)
        clear_preview_cache()
        self._thumb_photo_cache.clear()
        self.thumb_images.clear()
        self.preview_image = None
        self._card_widgets.clear()
        if self._zip_temp_dir is not None:
            try:
                self._zip_temp_dir.cleanup()
            except OSError:
                pass
            self._zip_temp_dir = None
        self.unbind_all("<MouseWheel>")
        super().destroy()


def main() -> None:
    enable_dpi_awareness()
    app = InvoicePrinterApp()
    app.mainloop()
