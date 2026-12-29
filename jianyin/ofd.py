from __future__ import annotations

import io
import math
import posixpath
import re
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import pymupdf as fitz
from PIL import Image

from .models import check_cancel

_MM_TO_PT = 72.0 / 25.4
_MAX_XML_BYTES = 16 * 1024 * 1024
_MAX_IMAGE_BYTES = 64 * 1024 * 1024


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _find_child(elem: ET.Element, name: str) -> ET.Element | None:
    for child in elem:
        if _local(child.tag) == name:
            return child
    return None


def _find_all(elem: ET.Element, name: str) -> list[ET.Element]:
    return [node for node in elem.iter() if _local(node.tag) == name]


def _safe_join(base_dir: str, rel: str) -> str:
    rel = rel.replace("\\", "/").strip()
    if rel.startswith("/"):
        joined = posixpath.normpath(rel.lstrip("/"))
    elif base_dir:
        joined = posixpath.normpath(posixpath.join(base_dir, rel))
    else:
        joined = posixpath.normpath(rel)
    if joined.startswith("..") or joined.startswith("/"):
        raise ValueError("OFD 内部路径不安全。")
    return joined


def _read_member(zf: zipfile.ZipFile, member: str, max_bytes: int) -> bytes:
    try:
        info = zf.getinfo(member)
    except KeyError:
        # 部分 OFD 存在大小写差异，做一次无大小写回退匹配
        lower = member.lower()
        found = next((i for i in zf.infolist() if i.filename.lower() == lower), None)
        if found is None:
            raise KeyError(member)
        info = found
    if info.file_size > max_bytes:
        raise ValueError(f"OFD 内部资源过大：{member}")
    with zf.open(info, "r") as stream:
        data = stream.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError(f"OFD 内部资源过大：{member}")
    return data


def _read_xml(zf: zipfile.ZipFile, member: str) -> ET.Element:
    return ET.fromstring(_read_member(zf, member, _MAX_XML_BYTES))


def _parse_box(text: str | None) -> tuple[float, float, float, float] | None:
    if not text:
        return None
    parts = text.strip().split()
    if len(parts) < 4:
        return None
    try:
        return float(parts[0]), float(parts[1]), float(parts[2]), float(parts[3])
    except ValueError:
        return None


def _parse_color(elem: ET.Element | None) -> tuple[float, float, float] | None:
    if elem is None:
        return None
    raw = elem.attrib.get("Value", "").strip()
    if not raw:
        return None
    parts = raw.split()
    try:
        nums = [float(p) for p in parts]
    except ValueError:
        return None
    if len(nums) == 1:
        g = max(0.0, min(1.0, nums[0] / 255.0))
        return (g, g, g)
    if len(nums) >= 3:
        return (
            max(0.0, min(1.0, nums[0] / 255.0)),
            max(0.0, min(1.0, nums[1] / 255.0)),
            max(0.0, min(1.0, nums[2] / 255.0)),
        )
    return None


def _parse_ctm(text: str | None) -> tuple[float, float, float, float, float, float]:
    if not text:
        return (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
    parts = text.strip().split()
    if len(parts) != 6:
        return (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
    try:
        return tuple(float(p) for p in parts)  # type: ignore[return-value]
    except ValueError:
        return (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)


def _apply_ctm(ctm: tuple[float, float, float, float, float, float], x: float, y: float) -> tuple[float, float]:
    a, b, c, d, e, f = ctm
    return a * x + c * y + e, b * x + d * y + f


def _parse_delta(text: str | None) -> list[float]:
    if not text:
        return []
    tokens = text.strip().split()
    result: list[float] = []
    i = 0
    while i < len(tokens):
        if tokens[i] == "g" and i + 2 < len(tokens):
            try:
                count = int(tokens[i + 1])
                step = float(tokens[i + 2])
                result.extend([step] * max(0, min(count, 4096)))
            except ValueError:
                pass
            i += 3
        else:
            try:
                result.append(float(tokens[i]))
            except ValueError:
                pass
            i += 1
    return result


def _prepare_image_bytes(raw: bytes) -> bytes:
    with Image.open(io.BytesIO(raw)) as img:
        if img.mode == "RGB" and img.format == "JPEG":
            return raw
        if img.mode in ("RGBA", "LA", "PA") or "transparency" in img.info:
            rgba = img.convert("RGBA")
            rgb = Image.new("RGB", rgba.size, "white")
            rgb.paste(rgba, mask=rgba.getchannel("A"))
        else:
            rgb = img.convert("RGB")
        out = io.BytesIO()
        rgb.save(out, "PNG")
        return out.getvalue()


def _draw_path_object(
    page: fitz.Page,
    obj: ET.Element,
    ox: float,
    oy: float,
) -> None:
    boundary = _parse_box(obj.attrib.get("Boundary"))
    if boundary is None:
        return
    bx, by, _, _ = boundary
    ctm = _parse_ctm(obj.attrib.get("CTM"))
    abbr = _find_child(obj, "AbbreviatedData")
    if abbr is None or not abbr.text:
        return
    tokens = re.findall(r"[SMLQBCA]|-?\d+(?:\.\d+)?", abbr.text)
    if not tokens:
        return
    stroke = obj.attrib.get("Stroke", "true").lower() != "false"
    fill = obj.attrib.get("Fill", "false").lower() == "true"
    stroke_color = _parse_color(_find_child(obj, "StrokeColor")) if stroke else None
    fill_color = _parse_color(_find_child(obj, "FillColor")) if fill else None
    if stroke and stroke_color is None:
        stroke_color = (0.0, 0.0, 0.0)
    if fill and fill_color is None:
        fill_color = (0.0, 0.0, 0.0)
    try:
        line_width = float(obj.attrib.get("LineWidth", "0.353")) * _MM_TO_PT
    except ValueError:
        line_width = 1.0
    line_width = max(0.2, line_width)

    def to_pt(lx: float, ly: float) -> fitz.Point:
        tx, ty = _apply_ctm(ctm, lx, ly)
        return fitz.Point((ox + bx + tx) * _MM_TO_PT, (oy + by + ty) * _MM_TO_PT)

    shape = page.new_shape()
    cur = to_pt(0.0, 0.0)
    start = cur
    i = 0
    has_segment = False
    while i < len(tokens):
        cmd = tokens[i]
        i += 1
        if cmd in ("S", "M") and i + 1 < len(tokens):
            cur = to_pt(float(tokens[i]), float(tokens[i + 1]))
            start = cur
            i += 2
        elif cmd == "L" and i + 1 < len(tokens):
            nxt = to_pt(float(tokens[i]), float(tokens[i + 1]))
            shape.draw_line(cur, nxt)
            cur = nxt
            has_segment = True
            i += 2
        elif cmd == "Q" and i + 3 < len(tokens):
            p1 = to_pt(float(tokens[i]), float(tokens[i + 1]))
            p2 = to_pt(float(tokens[i + 2]), float(tokens[i + 3]))
            shape.draw_quad_bezier(cur, p1, p2)
            cur = p2
            has_segment = True
            i += 4
        elif cmd == "B" and i + 5 < len(tokens):
            p1 = to_pt(float(tokens[i]), float(tokens[i + 1]))
            p2 = to_pt(float(tokens[i + 2]), float(tokens[i + 3]))
            p3 = to_pt(float(tokens[i + 4]), float(tokens[i + 5]))
            shape.draw_bezier(cur, p1, p2, p3)
            cur = p3
            has_segment = True
            i += 6
        elif cmd == "A" and i + 6 < len(tokens):
            nxt = to_pt(float(tokens[i + 5]), float(tokens[i + 6]))
            shape.draw_line(cur, nxt)
            cur = nxt
            has_segment = True
            i += 7
        elif cmd == "C":
            if has_segment:
                shape.draw_line(cur, start)
                cur = start
    if has_segment:
        shape.finish(color=stroke_color if stroke else None, fill=fill_color if fill else None, width=line_width)
        shape.commit()


def _draw_text_object(page: fitz.Page, obj: ET.Element, ox: float, oy: float) -> None:
    boundary = _parse_box(obj.attrib.get("Boundary"))
    if boundary is None:
        return
    bx, by, _, _ = boundary
    ctm = _parse_ctm(obj.attrib.get("CTM"))
    try:
        size_mm = float(obj.attrib.get("Size", "3.5"))
    except ValueError:
        size_mm = 3.5
    scale_y = math.hypot(ctm[2], ctm[3]) or 1.0
    fontsize = max(3.0, size_mm * scale_y * _MM_TO_PT)
    color = _parse_color(_find_child(obj, "FillColor")) or (0.0, 0.0, 0.0)

    for code in obj:
        if _local(code.tag) != "TextCode":
            continue
        text = code.text or ""
        if not text:
            continue
        try:
            tx0 = float(code.attrib.get("X", "0"))
            ty0 = float(code.attrib.get("Y", "0"))
        except ValueError:
            tx0, ty0 = 0.0, 0.0
        dx_list = _parse_delta(code.attrib.get("DeltaX"))
        dy_list = _parse_delta(code.attrib.get("DeltaY"))
        has_cjk = any("\u4e00" <= ch <= "\u9fff" or ord(ch) > 127 for ch in text)
        fontname = "china-s" if has_cjk else "helv"

        if not dx_list and not dy_list:
            px, py = _apply_ctm(ctm, tx0, ty0)
            pt = fitz.Point((ox + bx + px) * _MM_TO_PT, (oy + by + py) * _MM_TO_PT)
            try:
                page.insert_text(pt, text, fontsize=fontsize, fontname=fontname, color=color)
            except Exception:
                page.insert_text(pt, text, fontsize=fontsize, fontname="helv", color=color)
        else:
            cx, cy = tx0, ty0
            for idx, ch in enumerate(text):
                px, py = _apply_ctm(ctm, cx, cy)
                pt = fitz.Point((ox + bx + px) * _MM_TO_PT, (oy + by + py) * _MM_TO_PT)
                ch_font = "china-s" if ord(ch) > 127 else "helv"
                try:
                    page.insert_text(pt, ch, fontsize=fontsize, fontname=ch_font, color=color)
                except Exception:
                    page.insert_text(pt, ch, fontsize=fontsize, fontname="helv", color=color)
                if idx < len(dx_list):
                    cx += dx_list[idx]
                if idx < len(dy_list):
                    cy += dy_list[idx]


def _draw_image_object(
    page: fitz.Page,
    obj: ET.Element,
    zf: zipfile.ZipFile,
    media_map: dict[str, str],
    ox: float,
    oy: float,
) -> None:
    boundary = _parse_box(obj.attrib.get("Boundary"))
    res_id = obj.attrib.get("ResourceID")
    if boundary is None or not res_id or res_id not in media_map:
        return
    bx, by, bw, bh = boundary
    if bw <= 0 or bh <= 0:
        return
    try:
        raw = _read_member(zf, media_map[res_id], _MAX_IMAGE_BYTES)
        stream = _prepare_image_bytes(raw)
    except Exception:
        return
    rect = fitz.Rect(
        (ox + bx) * _MM_TO_PT,
        (oy + by) * _MM_TO_PT,
        (ox + bx + bw) * _MM_TO_PT,
        (oy + by + bh) * _MM_TO_PT,
    )
    if rect.width > 0 and rect.height > 0:
        page.insert_image(rect, stream=stream, keep_proportion=False)


def _render_layer(
    page: fitz.Page,
    layer: ET.Element,
    zf: zipfile.ZipFile,
    media_map: dict[str, str],
    ox: float = 0.0,
    oy: float = 0.0,
) -> None:
    for child in layer:
        name = _local(child.tag)
        if name == "PathObject":
            _draw_path_object(page, child, ox, oy)
        elif name == "TextObject":
            _draw_text_object(page, child, ox, oy)
        elif name == "ImageObject":
            _draw_image_object(page, child, zf, media_map, ox, oy)
        elif name == "PageBlock":
            box = _parse_box(child.attrib.get("Boundary"))
            dx, dy = (box[0], box[1]) if box else (0.0, 0.0)
            _render_layer(page, child, zf, media_map, ox + dx, oy + dy)


def _collect_media(zf: zipfile.ZipFile, doc_dir: str, doc_root: ET.Element) -> dict[str, str]:
    media: dict[str, str] = {}
    common = _find_child(doc_root, "CommonData")
    if common is None:
        return media
    for tag_name in ("PublicRes", "DocumentRes"):
        for res_ref in common:
            if _local(res_ref.tag) != tag_name or not res_ref.text:
                continue
            res_path = _safe_join(doc_dir, res_ref.text)
            try:
                res_root = _read_xml(zf, res_path)
            except Exception:
                continue
            res_dir = posixpath.dirname(res_path)
            base_loc = res_root.attrib.get("BaseLoc", "")
            media_base = _safe_join(res_dir, base_loc) if base_loc else res_dir
            for item in _find_all(res_root, "MultiMedia"):
                res_id = item.attrib.get("ID")
                file_node = _find_child(item, "MediaFile")
                if res_id and file_node is not None and file_node.text:
                    media[res_id] = _safe_join(media_base, file_node.text)
    return media


def _collect_templates(zf: zipfile.ZipFile, doc_dir: str, doc_root: ET.Element) -> dict[str, ET.Element]:
    templates: dict[str, ET.Element] = {}
    common = _find_child(doc_root, "CommonData")
    if common is None:
        return templates
    for node in common:
        if _local(node.tag) != "TemplatePage":
            continue
        tid = node.attrib.get("ID")
        base_loc = node.attrib.get("BaseLoc")
        if tid and base_loc:
            try:
                templates[tid] = _read_xml(zf, _safe_join(doc_dir, base_loc))
            except Exception:
                pass
    return templates


def open_ofd_document(path: str | Path, cancel=None) -> fitz.Document:
    """将标准 OFD 电子发票转换为矢量/文本 PDF 文档（调用方负责关闭）。"""
    check_cancel(cancel)
    output = fitz.open()
    try:
        with zipfile.ZipFile(path, "r") as zf:
            ofd_root = _read_xml(zf, "OFD.xml")
            doc_bodies = [n for n in ofd_root if _local(n.tag) == "DocBody"]
            if not doc_bodies:
                raise ValueError("无效的 OFD 文件：缺少 DocBody。")
            for body in doc_bodies:
                check_cancel(cancel)
                doc_root_node = _find_child(body, "DocRoot")
                if doc_root_node is None or not doc_root_node.text:
                    continue
                doc_xml_path = _safe_join("", doc_root_node.text)
                doc_dir = posixpath.dirname(doc_xml_path)
                doc_root = _read_xml(zf, doc_xml_path)
                media_map = _collect_media(zf, doc_dir, doc_root)
                templates = _collect_templates(zf, doc_dir, doc_root)

                default_box = (0.0, 0.0, 210.0, 140.0)
                common = _find_child(doc_root, "CommonData")
                if common is not None:
                    area = _find_child(common, "PageArea")
                    if area is not None:
                        pbox_node = _find_child(area, "PhysicalBox")
                        pbox = _parse_box(pbox_node.text if pbox_node is not None else None)
                        if pbox:
                            default_box = pbox

                pages_node = _find_child(doc_root, "Pages")
                if pages_node is None:
                    continue
                for page_ref in pages_node:
                    if _local(page_ref.tag) != "Page":
                        continue
                    check_cancel(cancel)
                    base_loc = page_ref.attrib.get("BaseLoc")
                    if not base_loc:
                        continue
                    page_root = _read_xml(zf, _safe_join(doc_dir, base_loc))
                    page_box = default_box
                    area = _find_child(page_root, "Area")
                    if area is not None:
                        pbox_node = _find_child(area, "PhysicalBox")
                        pbox = _parse_box(pbox_node.text if pbox_node is not None else None)
                        if pbox:
                            page_box = pbox
                    width_pt = max(72.0, page_box[2] * _MM_TO_PT)
                    height_pt = max(72.0, page_box[3] * _MM_TO_PT)
                    pdf_page = output.new_page(width=width_pt, height=height_pt)

                    # 渲染背景模板 -> 正文图层 -> 前景模板
                    bg_templates: list[ET.Element] = []
                    fg_templates: list[ET.Element] = []
                    for tpl_ref in page_root:
                        if _local(tpl_ref.tag) == "Template":
                            tid = tpl_ref.attrib.get("TemplateID")
                            zorder = tpl_ref.attrib.get("ZOrder", "Background")
                            if tid and tid in templates:
                                (fg_templates if zorder == "Foreground" else bg_templates).append(templates[tid])

                    for tpl in bg_templates:
                        content = _find_child(tpl, "Content")
                        if content is not None:
                            for layer in content:
                                if _local(layer.tag) == "Layer":
                                    _render_layer(pdf_page, layer, zf, media_map)

                    content = _find_child(page_root, "Content")
                    if content is not None:
                        for layer in content:
                            if _local(layer.tag) == "Layer":
                                _render_layer(pdf_page, layer, zf, media_map)

                    for tpl in fg_templates:
                        content = _find_child(tpl, "Content")
                        if content is not None:
                            for layer in content:
                                if _local(layer.tag) == "Layer":
                                    _render_layer(pdf_page, layer, zf, media_map)
        if output.page_count == 0:
            raise ValueError("OFD 文件中未找到可显示的页面。")
        return output
    except (zipfile.BadZipFile, ET.ParseError, KeyError) as exc:
        output.close()
        raise ValueError(f"无法解析 OFD 文件：{exc}") from None
    except BaseException:
        output.close()
        raise
