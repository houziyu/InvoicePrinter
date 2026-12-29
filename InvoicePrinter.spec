# -*- mode: python ; coding: utf-8 -*-
import os
import platform
import tkinter
from PyInstaller.utils.hooks import collect_all, collect_submodules

BUILD_MODE = os.environ.get("INVOICEPRINTER_BUILD_MODE", "onefile").strip().lower()

datas = [
    ("app.ico", "."),
    ("LICENSE", "."),
    ("THIRD_PARTY_NOTICES.md", "."),
    ("licenses", "licenses"),
]
binaries = []
hiddenimports = ["win32timezone", *collect_submodules("jianyin")]

# PyMuPDF 运行组件
tmp_ret = collect_all("pymupdf")
datas += tmp_ret[0]
binaries += tmp_ret[1]
hiddenimports += tmp_ret[2]

# 仅保留当前 Windows 架构与当前 Tcl 主版本对应的 tkinterdnd2 二进制，剔除 macOS/Linux/其他架构文件
arch = platform.machine().lower()
tkdnd_target = "win-arm64" if "arm" in arch else ("win-x64" if "64" in arch else "win-x86")
if float(tkinter.TclVersion) >= 9.0:
    tkdnd_target = f"{tkdnd_target}-tcl9"

dnd_datas, dnd_bins, dnd_hidden = collect_all("tkinterdnd2")
hiddenimports += dnd_hidden


def _keep_tkdnd_entry(entry):
    src = str(entry[0]).replace("\\", "/")
    if "/tkdnd/" not in src:
        return True
    if src.endswith(".lib"):
        return False
    return f"/tkdnd/{tkdnd_target}/" in src


datas += [item for item in dnd_datas if _keep_tkdnd_entry(item)]
binaries += [item for item in dnd_bins if _keep_tkdnd_entry(item)]

excludes = [
    "matplotlib",
    "numpy",
    "scipy",
    "pandas",
    "pytest",
    "unittest",
    "pydoc",
    "doctest",
    "sqlite3",
    "xmlrpc",
    "lib2to3",
]

a = Analysis(
    ["invoice_printer.py"],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
    optimize=1,
)
pyz = PYZ(a.pure)

if BUILD_MODE == "onedir":
    exe = EXE(
        pyz,
        a.scripts,
        [],
        exclude_binaries=True,
        name="InvoicePrinter",
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=True,
        console=False,
        disable_windowed_traceback=False,
        argv_emulation=False,
        target_arch=None,
        codesign_identity=None,
        entitlements_file=None,
        icon=["app.ico"],
    )
    coll = COLLECT(
        exe,
        a.binaries,
        a.datas,
        strip=False,
        upx=True,
        upx_exclude=[],
        name="InvoicePrinter-portable",
    )
else:
    exe = EXE(
        pyz,
        a.scripts,
        a.binaries,
        a.datas,
        [],
        name="InvoicePrinter",
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=True,
        upx_exclude=[],
        runtime_tmpdir=None,
        console=False,
        disable_windowed_traceback=False,
        argv_emulation=False,
        target_arch=None,
        codesign_identity=None,
        entitlements_file=None,
        icon=["app.ico"],
    )
