from __future__ import annotations

import hashlib
import io
import os
import threading
import zipfile
from collections import OrderedDict
from pathlib import Path
from typing import Callable, Iterable

import pymupdf as fitz
from PIL import Image, ImageOps

from .constants import (
    ARCHIVE_EXTENSIONS,
    IMAGE_EXTENSIONS,
    OFD_EXTENSIONS,
    SUPPORTED_EXTENSIONS,
    resolve_hook,
)
from .extractor import extract_amount, extract_invoice_number
from .models import InvoicePage, TaskCancelled, canonical_path, check_cancel
from .ofd import open_ofd_document

_MAX_CACHE_ENTRIES = 48
_MAX_CACHE_BYTES = 128 * 1024 * 1024
_MAX_ZIP_EXTRACT_BYTES = 256 * 1024 * 1024


class _DocumentBytesCache:
    """线程安全的有界 LRU 缓存，避免预览/打印/导出重复转码高清图片与 OFD。"""

    def __init__(self, max_entries: int = _MAX_CACHE_ENTRIES, max_bytes: int = _MAX_CACHE_BYTES):
        self._lock = threading.Lock()
        self._store: OrderedDict[tuple[str, int, int], bytes] = OrderedDict()
        self._total_bytes = 0
        self._max_entries = max_entries
        self._max_bytes = max_bytes

    def get(self, key: tuple[str, int, int]) -> bytes | None:
        with self._lock:
            data = self._store.get(key)
            if data is not None:
                self._store.move_to_end(key)
            return data

    def put(self, key: tuple[str, int, int], data: bytes) -> None:
        size = len(data)
        if size > self._max_bytes // 2:
            return
        with self._lock:
            old = self._store.pop(key, None)
            if old is not None:
                self._total_bytes -= len(old)
            self._store[key] = data
            self._total_bytes += size
            while len(self._store) > self._max_entries or self._total_bytes > self._max_bytes:
                _, evicted = self._store.popitem(last=False)
                self._total_bytes -= len(evicted)

    def clear(self) -> None:
        with self._lock:
            self._store.clear()
            self._total_bytes = 0


_DOC_CACHE = _DocumentBytesCache()


def clear_document_cache() -> None:
    _DOC_CACHE.clear()


def _has_transparency(image: Image.Image) -> bool:
    if image.mode in ("RGBA", "LA", "PA"):
        return True
    if "transparency" in image.info:
        return True
    return False


def _image_to_pdf_bytes(path: Path, cancel=None) -> bytes:
    document = fitz.open()
    try:
        with Image.open(path) as source:
            is_tiff = source.format == "TIFF"
            is_jpeg = source.format == "JPEG"
            page_count = getattr(source, "n_frames", 1) if is_tiff else 1
            for page_no in range(page_count):
                check_cancel(cancel)
                source.seek(page_no)
                # 无透明且无需 EXIF 旋转的 RGB JPEG 直接零转码嵌入，体积与速度最优。
                orientation = 1
                try:
                    orientation = int(source.getexif().get(274, 1))
                except Exception:
                    orientation = 1
                if is_jpeg and page_count == 1 and orientation == 1 and source.mode == "RGB":
                    raw_jpeg = path.read_bytes()
                    scale = 1000.0 / max(source.size)
                    page = document.new_page(width=source.width * scale, height=source.height * scale)
                    page.insert_image(page.rect, stream=raw_jpeg)
                    check_cancel(cancel)
                    continue

                with ImageOps.exif_transpose(source) as oriented:
                    if _has_transparency(oriented):
                        with oriented.convert("RGBA") as rgba, Image.new("RGB", oriented.size, "white") as rgb:
                            rgb.paste(rgba, mask=rgba.getchannel("A"))
                            with io.BytesIO() as stream:
                                rgb.save(stream, "PNG")
                                payload = stream.getvalue()
                            width, height = rgb.size
                    else:
                        rgb = oriented if oriented.mode == "RGB" else oriented.convert("RGB")
                        try:
                            with io.BytesIO() as stream:
                                if is_jpeg:
                                    rgb.save(stream, "JPEG", quality=95, subsampling=0)
                                else:
                                    rgb.save(stream, "PNG")
                                payload = stream.getvalue()
                            width, height = rgb.size
                        finally:
                            if rgb is not oriented:
                                rgb.close()
                    scale = 1000.0 / max(width, height)
                    page = document.new_page(width=width * scale, height=height * scale)
                    page.insert_image(page.rect, stream=payload)
                check_cancel(cancel)
        return document.tobytes(garbage=0, deflate=False)
    finally:
        document.close()


def open_invoice_document(path: str | Path, cancel=None) -> fitz.Document:
    """统一返回 PDF；支持 PDF、OFD 与常见图片格式，图片保留原始像素并缓存转换结果。"""
    target = Path(path)
    extension = target.suffix.lower()
    if extension == ".pdf":
        check_cancel(cancel)
        return fitz.open(str(target))
    if extension not in IMAGE_EXTENSIONS and extension not in OFD_EXTENSIONS:
        raise ValueError("不支持的文件格式，请选择 PDF、OFD 或 PNG、JPG、BMP、TIFF、WebP、GIF 图片。")

    # 始终先校验源文件存在与元数据，确保源文件删除或变更能立即感知。
    stat = os.stat(target)
    check_cancel(cancel)
    cache_key = (canonical_path(target), stat.st_mtime_ns, stat.st_size)
    cached = _DOC_CACHE.get(cache_key)
    if cached is not None:
        return fitz.open(stream=cached, filetype="pdf")

    if extension in OFD_EXTENSIONS:
        doc = open_ofd_document(target, cancel)
        try:
            data = doc.tobytes(garbage=0, deflate=False)
            _DOC_CACHE.put(cache_key, data)
        except Exception:
            pass
        return doc

    data = _image_to_pdf_bytes(target, cancel)
    _DOC_CACHE.put(cache_key, data)
    return fitz.open(stream=data, filetype="pdf")


def make_thumbnail(page: fitz.Page, max_size: tuple[int, int] = (112, 150)) -> bytes:
    """直接从 PyMuPDF 像素缓冲区生成抗锯齿缩略图，避免多余的 PNG 编解码往返。"""
    pw = max(1.0, page.rect.width)
    ph = max(1.0, page.rect.height)
    scale = min(max_size[0] / pw, max_size[1] / ph) * 2.0
    scale = max(0.1, min(2.0, scale))
    pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
    image = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    image.thumbnail(max_size, Image.Resampling.LANCZOS)
    out = io.BytesIO()
    image.save(out, "PNG")
    return out.getvalue()


def compute_file_hash(path: str | Path) -> str | None:
    try:
        digest = hashlib.sha256()
        with open(path, "rb") as stream:
            for chunk in iter(lambda: stream.read(65536), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


def extract_zip_invoices(zip_path: str | Path, dest_dir: Path, cancel=None) -> tuple[list[str], list[str]]:
    """安全解压 ZIP 压缩包内支持的发票文件到临时目录，防止 ZipSlip 与压缩炸弹。"""
    extracted: list[str] = []
    errors: list[str] = []
    target_root = dest_dir / f"zip_{abs(hash((str(zip_path), os.path.getmtime(zip_path))))}"
    target_root.mkdir(parents=True, exist_ok=True)
    total_written = 0
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            for idx, info in enumerate(zf.infolist()):
                check_cancel(cancel)
                if info.is_dir():
                    continue
                name = info.filename.replace("\\", "/")
                if name.startswith("__MACOSX/") or "/__MACOSX/" in name:
                    continue
                suffix = Path(name).suffix.lower()
                if suffix not in SUPPORTED_EXTENSIONS:
                    continue
                if total_written + info.file_size > _MAX_ZIP_EXTRACT_BYTES:
                    errors.append(f"{Path(zip_path).name}（压缩包解压体积超过限制）")
                    break
                # 仅取安全文件名并加上序号防冲突
                safe_name = Path(name).name or f"item_{idx}{suffix}"
                out_path = target_root / f"{idx:04d}_{safe_name}"
                with zf.open(info, "r") as src, open(out_path, "wb") as dst:
                    while True:
                        check_cancel(cancel)
                        chunk = src.read(65536)
                        if not chunk:
                            break
                        total_written += len(chunk)
                        if total_written > _MAX_ZIP_EXTRACT_BYTES:
                            raise ValueError("压缩包解压体积超过限制")
                        dst.write(chunk)
                extracted.append(str(out_path))
    except TaskCancelled:
        raise
    except Exception as exc:
        errors.append(f"{Path(zip_path).name}（ZIP 解压失败：{exc}）")
    return extracted, errors


def collect_import_paths(
    paths: Iterable[str | Path],
    recursive: bool = False,
    temp_dir: Path | None = None,
    cancel=None,
) -> tuple[list[str], list[str]]:
    """展开文件、文件夹（可选递归）与 ZIP 压缩包为待导入文件路径列表。"""
    files: list[str] = []
    errors: list[str] = []
    for raw in paths:
        check_cancel(cancel)
        p = Path(raw)
        if p.is_dir():
            iterator = p.rglob("*") if recursive else p.glob("*")
            for child in sorted(iterator):
                if child.is_file():
                    suffix = child.suffix.lower()
                    if suffix in SUPPORTED_EXTENSIONS:
                        files.append(str(child))
                    elif suffix in ARCHIVE_EXTENSIONS and temp_dir is not None:
                        zfiles, zerrs = extract_zip_invoices(child, temp_dir, cancel)
                        files.extend(zfiles)
                        errors.extend(zerrs)
        elif p.is_file():
            suffix = p.suffix.lower()
            if suffix in SUPPORTED_EXTENSIONS:
                files.append(str(p))
            elif suffix in ARCHIVE_EXTENSIONS and temp_dir is not None:
                zfiles, zerrs = extract_zip_invoices(p, temp_dir, cancel)
                files.extend(zfiles)
                errors.extend(zerrs)
            else:
                files.append(str(p))
    return files, errors


def read_invoice_paths(
    paths: Iterable[str | Path],
    existing: set[tuple[str, int]],
    cancel,
    progress: Callable[[str], None],
) -> tuple[list[InvoicePage], list[str], int, bool]:
    path_list = [str(p) for p in paths]
    items: list[InvoicePage] = []
    errors: list[str] = []
    duplicates = 0
    thumb_fn = resolve_hook("make_thumbnail", make_thumbnail)
    try:
        for file_index, path in enumerate(path_list):
            check_cancel(cancel)
            try:
                file_hash = compute_file_hash(path)
                with open_invoice_document(path, cancel) as doc:
                    if doc.needs_pass:
                        errors.append(f"{Path(path).name}（需要密码，未添加）")
                        continue
                    if not doc.is_pdf or doc.page_count == 0:
                        errors.append(f"{Path(path).name}（不是有效的 PDF、OFD 或图片）")
                        continue
                    for page_no in range(doc.page_count):
                        check_cancel(cancel)
                        progress(f"读取文件 {file_index + 1}/{len(path_list)}，第 {page_no + 1}/{doc.page_count} 页")
                        key = (canonical_path(path), page_no)
                        if key in existing:
                            duplicates += 1
                            continue
                        page = doc[page_no]
                        suffix = f" · 第 {page_no + 1} 页" if doc.page_count > 1 else ""
                        items.append(
                            InvoicePage(
                                path=str(Path(path).resolve()),
                                page_no=page_no,
                                label=Path(path).name + suffix,
                                amount=extract_amount(page),
                                thumb_png=thumb_fn(page),
                                invoice_no=extract_invoice_number(page),
                                content_hash=file_hash,
                            )
                        )
                        existing.add(key)
            except TaskCancelled:
                raise
            except Exception as exc:
                errors.append(f"{Path(path).name}（{exc}）")
    except TaskCancelled:
        return items, errors, duplicates, True
    return items, errors, duplicates, False
