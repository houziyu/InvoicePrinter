from __future__ import annotations

import tkinter as tk
from tkinter import messagebox, ttk

from ..constants import APP_NAME, APP_VERSION, COLORS, resource_path


def center_window(dialog: tk.Toplevel, parent: tk.Misc) -> None:
    """将弹窗居中显示在父窗口上方，避免多显示器下跑偏到主屏左上角。"""
    dialog.update_idletasks()
    pw = parent.winfo_width()
    ph = parent.winfo_height()
    px = parent.winfo_rootx()
    py = parent.winfo_rooty()
    dw = dialog.winfo_width()
    dh = dialog.winfo_height()
    if pw > 1 and ph > 1:
        x = max(0, px + (pw - dw) // 2)
        y = max(0, py + (ph - dh) // 2)
        dialog.geometry(f"+{x}+{y}")


class MarginDialog(tk.Toplevel):
    def __init__(self, parent: tk.Misc, current: float):
        super().__init__(parent)
        self.result: float | None = None
        self.title("页边距")
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()
        ttk.Label(self, text="四周页边距（毫米）").grid(row=0, column=0, padx=18, pady=(18, 6), sticky="w")
        self.value = tk.DoubleVar(value=current)
        spin = ttk.Spinbox(self, from_=0, to=50, increment=1, textvariable=self.value, width=18)
        spin.grid(row=1, column=0, padx=18, sticky="ew")
        buttons = ttk.Frame(self)
        buttons.grid(row=2, column=0, padx=18, pady=18, sticky="e")
        ttk.Button(buttons, text="取消", command=self.destroy).pack(side="left", padx=(0, 8))
        ttk.Button(buttons, text="确定", command=self.ok).pack(side="left")
        self.bind("<Return>", lambda _: self.ok())
        self.bind("<Escape>", lambda _: self.destroy())
        center_window(self, parent)
        self.wait_visibility()
        spin.focus_set()

    def ok(self) -> None:
        try:
            value = float(self.value.get())
            if not 0 <= value <= 50:
                raise ValueError
        except (ValueError, tk.TclError):
            messagebox.showwarning("页边距", "请输入 0 到 50 之间的数字。", parent=self)
            return
        self.result = value
        self.destroy()


class ImportErrorsDialog(tk.Toplevel):
    def __init__(self, parent: tk.Misc, errors: list[str]):
        super().__init__(parent)
        self.title("导入问题 · 全部记录")
        self.geometry("640x380")
        self.transient(parent)
        text = tk.Text(self, wrap="word", font=("Microsoft YaHei UI", 10))
        scroll = ttk.Scrollbar(self, command=text.yview)
        text.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        text.pack(fill="both", expand=True, padx=12, pady=12)
        text.insert("1.0", "\n\n".join(errors) or "本批次没有导入问题。")
        text.configure(state="disabled")
        self.bind("<Escape>", lambda _: self.destroy())
        center_window(self, parent)


class AboutDialog(tk.Toplevel):
    """展示应用版本、本地隐私说明、快捷键与打包内置的开源许可声明。"""

    def __init__(self, parent: tk.Misc):
        super().__init__(parent)
        self.title(f"关于 {APP_NAME}")
        self.geometry("620x460")
        self.minsize(520, 380)
        self.transient(parent)
        self.configure(bg=COLORS["panel"])

        header = tk.Frame(self, bg=COLORS["panel"])
        header.pack(fill="x", padx=18, pady=(16, 10))
        tk.Label(
            header,
            text=f"{APP_NAME}  v{APP_VERSION}",
            bg=COLORS["panel"],
            fg=COLORS["text"],
            font=("Microsoft YaHei UI", 13, "bold"),
        ).pack(anchor="w")
        tk.Label(
            header,
            text="本地离线 PDF / OFD / 图片发票排版与打印工具 · 采用 AGPL-3.0-only 开源许可",
            bg=COLORS["panel"],
            fg=COLORS["muted"],
            font=("Microsoft YaHei UI", 9),
        ).pack(anchor="w", pady=(2, 0))

        notebook = ttk.Notebook(self)
        notebook.pack(fill="both", expand=True, padx=18, pady=(4, 12))

        shortcuts_text = (
            "常用快捷键\n"
            "──────────────────────────────\n"
            "Ctrl + O       添加 PDF / OFD / 图片 / ZIP\n"
            "Ctrl + Z       撤销最近一次移除\n"
            "Ctrl + P       开始打印\n"
            "Ctrl + S       导出排版 PDF\n"
            "Ctrl + A       全选当前列表\n"
            "Delete         移除已勾选发票\n"
            "← / → / PgUp / PgDn   切换预览页\n"
            "Ctrl + 滚轮 / Ctrl + +/- / Ctrl + 0   缩放与还原整页\n\n"
            "隐私与数据说明\n"
            "──────────────────────────────\n"
            "所有发票读取、OFD 解析、排版与金额识别均在本地完成，不上传任何网络服务。\n"
            "仅在本地保存打印偏好设置，不记录发票文件路径、金额或清单。"
        )
        self._add_tab(notebook, "说明与快捷键", shortcuts_text)
        self._add_tab(notebook, "开源协议 (AGPL-3.0)", self._read_notice("LICENSE"))
        self._add_tab(notebook, "第三方组件声明", self._read_notice("THIRD_PARTY_NOTICES.md"))

        footer = ttk.Frame(self)
        footer.pack(fill="x", padx=18, pady=(0, 14))
        ttk.Button(footer, text="关闭", command=self.destroy).pack(side="right")
        self.bind("<Escape>", lambda _: self.destroy())
        center_window(self, parent)

    @staticmethod
    def _read_notice(filename: str) -> str:
        path = resource_path(filename)
        try:
            return path.read_text(encoding="utf-8")
        except OSError:
            return f"未找到 {filename}（预期路径：{path}）。"

    @staticmethod
    def _add_tab(notebook: ttk.Notebook, title: str, content: str) -> None:
        frame = ttk.Frame(notebook)
        text = tk.Text(frame, wrap="word", font=("Microsoft YaHei UI", 9), padx=8, pady=8)
        scroll = ttk.Scrollbar(frame, command=text.yview)
        text.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        text.pack(fill="both", expand=True)
        text.insert("1.0", content)
        text.configure(state="disabled")
        notebook.add(frame, text=title)
