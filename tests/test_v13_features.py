import io
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pymupdf as fitz
import win32con
from PIL import Image

from invoice_printer import (
    InvoicePage,
    Settings,
    build_summary_csv,
    clear_document_cache,
    compose_pdf,
    effective_rotation,
    extract_amount,
    extract_invoice_number,
    find_duplicate_orders,
    format_summary_text,
    layout_slots,
    load_preferences_full,
    open_invoice_document,
    print_pdf_bytes,
    printer_devmode,
    read_invoice_paths,
)
from ui_helpers import AppTestCase


def create_synthetic_ofd(path: Path, amount_text: str = "价税合计（小写）¥88.50", invoice_no: str = "24112000000123456789") -> Path:
    img_buf = io.BytesIO()
    with Image.new("RGB", (80, 40), (30, 90, 200)) as img:
        img.save(img_buf, "PNG")
    ofd_xml = """<?xml version="1.0" encoding="UTF-8"?>
<ofd:OFD xmlns:ofd="http://www.ofdspec.org/2016" DocType="OFD" Version="1.1">
  <ofd:DocBody>
    <ofd:DocRoot>Doc_0/Document.xml</ofd:DocRoot>
  </ofd:DocBody>
</ofd:OFD>"""
    doc_xml = """<?xml version="1.0" encoding="UTF-8"?>
<ofd:Document xmlns:ofd="http://www.ofdspec.org/2016">
  <ofd:CommonData>
    <ofd:PageArea><ofd:PhysicalBox>0 0 210 140</ofd:PhysicalBox></ofd:PageArea>
    <ofd:PublicRes>PublicRes.xml</ofd:PublicRes>
  </ofd:CommonData>
  <ofd:Pages>
    <ofd:Page ID="1" BaseLoc="Pages/Page_0/Content.xml"/>
  </ofd:Pages>
</ofd:Document>"""
    res_xml = """<?xml version="1.0" encoding="UTF-8"?>
<ofd:Res xmlns:ofd="http://www.ofdspec.org/2016" BaseLoc="Res">
  <ofd:MultiMedias>
    <ofd:MultiMedia ID="10" Type="Image"><ofd:MediaFile>logo.png</ofd:MediaFile></ofd:MultiMedia>
  </ofd:MultiMedias>
</ofd:Res>"""
    page_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<ofd:Page xmlns:ofd="http://www.ofdspec.org/2016">
  <ofd:Content>
    <ofd:Layer ID="2">
      <ofd:PathObject ID="3" Boundary="10 10 190 120" Stroke="true" LineWidth="0.5">
        <ofd:StrokeColor Value="49 89 201"/>
        <ofd:AbbreviatedData>M 0 0 L 190 0 L 190 120 L 0 120 C</ofd:AbbreviatedData>
      </ofd:PathObject>
      <ofd:ImageObject ID="4" Boundary="15 15 30 15" ResourceID="10"/>
      <ofd:TextObject ID="5" Boundary="15 45 180 20" Size="4.5">
        <ofd:TextCode X="0" Y="5">电子发票 发票号码：{invoice_no}</ofd:TextCode>
      </ofd:TextObject>
      <ofd:TextObject ID="6" Boundary="15 75 180 20" Size="5.0">
        <ofd:TextCode X="0" Y="5">{amount_text}</ofd:TextCode>
      </ofd:TextObject>
    </ofd:Layer>
  </ofd:Content>
</ofd:Page>"""
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("OFD.xml", ofd_xml)
        zf.writestr("Doc_0/Document.xml", doc_xml)
        zf.writestr("Doc_0/PublicRes.xml", res_xml)
        zf.writestr("Doc_0/Pages/Page_0/Content.xml", page_xml)
        zf.writestr("Doc_0/Res/logo.png", img_buf.getvalue())
    return path


class CoreEnhancementTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)
        clear_document_cache()

    def make_pdf(self, name: str, size=(600, 300), texts=("CNY 10.00",)) -> Path:
        path = self.root / name
        with fitz.open() as doc:
            for t in texts:
                doc.new_page(width=size[0], height=size[1]).insert_text((20, 40), t)
            doc.save(path)
        return path

    def test_crop_marks_stay_within_bounds_and_never_intrude_neighbor_slots(self):
        # 刚好填满槽位的发票（正方形或同比例）最容易触发裁剪线越界/侵入相邻槽位
        src = self.make_pdf("full.pdf", size=(500, 350), texts=("A 10.00", "B 20.00", "C 30.00", "D 40.00"))
        items = [InvoicePage(str(src), i, f"p{i}", None, b"") for i in range(4)]
        for layout in ("single", "vertical", "horizontal", "grid4"):
            for margin_mm in (0.0, 8.0):
                for style in ("corner", "dashed"):
                    with self.subTest(layout=layout, margin=margin_mm, style=style):
                        settings = Settings(layout=layout, crop_marks=True, margin_mm=margin_mm, crop_mark_style=style)
                        data = compose_pdf(items, settings)
                        slots = layout_slots(settings)
                        with fitz.open(stream=data, filetype="pdf") as doc:
                            page = doc[0]
                            drawings = page.get_drawings()
                            self.assertTrue(drawings)
                            for d in drawings:
                                r = d["rect"]
                                self.assertGreaterEqual(r.x0, -0.5)
                                self.assertGreaterEqual(r.y0, -0.5)
                                self.assertLessEqual(r.x1, page.rect.width + 0.5)
                                self.assertLessEqual(r.y1, page.rect.height + 0.5)
                                # 裁剪线段不能侵入任意槽位内部（允许紧贴槽位边界）
                                for slot in slots:
                                    inner = fitz.Rect(slot.x0 + 1.0, slot.y0 + 1.0, slot.x1 - 1.0, slot.y1 - 1.0)
                                    self.assertFalse(r.intersects(inner), f"Crop mark {r} intruded slot {slot}")

    def test_grid4_layout_manual_rotation_and_auto_rotate(self):
        src = self.make_pdf("wide.pdf", size=(600, 300), texts=("1", "2", "3", "4", "5"))
        items = [InvoicePage(str(src), i, f"p{i}", None, b"") for i in range(5)]
        data = compose_pdf(items, Settings(layout="grid4"))
        with fitz.open(stream=data, filetype="pdf") as doc:
            self.assertEqual(doc.page_count, 2)
        # 竖向 A4 的左右 2 张槽位是瘦高矩形，横版发票开启 auto_rotate 应自动旋转 90°
        slot = layout_slots(Settings(paper="A4", landscape=False, layout="horizontal"))[0]
        self.assertEqual(effective_rotation(fitz.Rect(0, 0, 600, 300), slot, 0, auto_rotate=True), 90)
        self.assertEqual(effective_rotation(fitz.Rect(0, 0, 600, 300), slot, 0, auto_rotate=False), 0)
        # 手动旋转 90°
        items[0].rotation = 90
        rotated_pdf = compose_pdf(items[:1], Settings(layout="single"))
        with fitz.open(stream=rotated_pdf, filetype="pdf") as doc:
            self.assertEqual(doc.page_count, 1)

    def test_extract_amount_long_digital_invoice_and_invoice_number(self):
        # 模拟数电票超长大写金额（超过旧版 20 字符限制）
        long_text = "电子发票 发票号码：24112000000987654321 合计 ¥10000.00 ¥1300.00 价税合计（大写）壹万壹仟叁佰元零角零分（小写）¥11,300.00"
        page = SimpleNamespace(get_text=lambda _: long_text)
        self.assertEqual(extract_amount(page), 11300.00)
        self.assertEqual(extract_invoice_number(page), "24112000000987654321")

        # 多个 ¥ 且无价税合计关键字时，应取绝对值最大金额而非首个较小金额
        multi_yen = SimpleNamespace(get_text=lambda _: "单价 ¥10.00 金额 ¥100.00 税额 ¥13.00 总额 ¥113.00")
        self.assertEqual(extract_amount(multi_yen), 113.00)

        # 传统发票代码 + 号码
        trad = SimpleNamespace(get_text=lambda _: "发票代码：011002300111 发票号码：12345678 实付金额 99.80")
        self.assertEqual(extract_invoice_number(trad), "011002300111-12345678")
        self.assertEqual(extract_amount(trad), 99.80)

        # 超出一亿元的误识别数字不应通过优先正则返回
        huge = SimpleNamespace(get_text=lambda _: "价税合计 ¥999999999.00")
        self.assertIsNone(extract_amount(huge))

    def test_ofd_import_amount_invoice_no_and_compose(self):
        ofd_path = create_synthetic_ofd(self.root / "digital_invoice.ofd")
        items, errors, duplicates, cancelled = read_invoice_paths([ofd_path], set(), threading.Event(), lambda _: None)
        self.assertEqual((len(items), errors, duplicates, cancelled), (1, [], 0, False))
        self.assertEqual(items[0].amount, 88.50)
        self.assertEqual(items[0].invoice_no, "24112000000123456789")
        pdf_bytes = compose_pdf(items, Settings(layout="vertical", copies=2))
        with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
            self.assertEqual(doc.page_count, 1)
            self.assertIn("88.50", doc[0].get_text())
            self.assertGreaterEqual(len(doc[0].get_image_info()), 1)

        # 损坏的 OFD 应清晰报错
        bad_ofd = self.root / "bad.ofd"
        bad_ofd.write_bytes(b"not a zip")
        with self.assertRaises(ValueError):
            open_invoice_document(bad_ofd)

    def test_jpeg_passthrough_and_document_cache_respects_file_deletion(self):
        jpg = self.root / "photo.jpg"
        with Image.new("RGB", (800, 600), (40, 120, 220)) as img:
            img.save(jpg, "JPEG", quality=85)
        raw_size = jpg.stat().st_size
        with open_invoice_document(jpg) as doc:
            self.assertEqual(doc.page_count, 1)
            # 零转码 JPEG 嵌入体积应远小于无损 PNG 膨胀后的体积
            pdf_bytes = doc.tobytes()
            self.assertLess(len(pdf_bytes), raw_size * 3 + 20_000)
        # 第二次打开命中缓存
        with open_invoice_document(jpg) as doc2:
            self.assertEqual(doc2.page_count, 1)
        # 删除源文件后即使有缓存也必须立即报错，不能返回陈旧缓存
        jpg.unlink()
        with self.assertRaises(FileNotFoundError):
            open_invoice_document(jpg)

    def test_printer_simplex_only_driver_duplex_and_nonsquare_dpi(self):
        # 仅支持单面的驱动：DocumentProperties 清除 DM_DUPLEX 并将 Duplex 置为 0，应允许单面打印
        mode = SimpleNamespace(Fields=0, Orientation=1, PaperSize=9, Duplex=0, Copies=1)

        def simplex_only_driver(*_args):
            mode.Fields &= ~win32con.DM_DUPLEX
            mode.Duplex = 0
            return 1

        with patch("invoice_printer.win32print.OpenPrinter", return_value=object()), \
             patch("invoice_printer.win32print.GetPrinter", return_value={"pDevMode": mode}), \
             patch("invoice_printer.win32print.DocumentProperties", side_effect=simplex_only_driver), \
             patch("invoice_printer.win32print.ClosePrinter"):
            result = printer_devmode("simplex-printer", Settings(duplex="simplex"))
        self.assertIs(result, mode)

        # 请求双面长边翻转但驱动拒绝时应报错
        mode2 = SimpleNamespace(Fields=0, Orientation=1, PaperSize=9, Duplex=1, Copies=1)

        def reject_duplex(*_args):
            mode2.Duplex = win32con.DMDUP_SIMPLEX
            return 1

        with patch("invoice_printer.win32print.OpenPrinter", return_value=object()), \
             patch("invoice_printer.win32print.GetPrinter", return_value={"pDevMode": mode2}), \
             patch("invoice_printer.win32print.DocumentProperties", side_effect=reject_duplex), \
             patch("invoice_printer.win32print.ClosePrinter"):
            with self.assertRaises(RuntimeError):
                printer_devmode("simplex-printer", Settings(duplex="long_edge"))

        # 非等比 DPI（600 x 300）打印时，正方形页在设备像素上应呈 2:1 比例
        with fitz.open() as doc:
            doc.new_page(width=200, height=200).insert_text((20, 40), "DPI check")
            data = doc.tobytes()
        dc = MagicMock()
        caps = {
            win32con.PHYSICALWIDTH: 4960,   # 600 DPI ~ 8.27 in
            win32con.PHYSICALHEIGHT: 3508,  # 300 DPI ~ 11.69 in (landscape false -> wait physical_w > physical_h!)
            win32con.PHYSICALOFFSETX: 0,
            win32con.PHYSICALOFFSETY: 0,
            win32con.LOGPIXELSX: 600,
            win32con.LOGPIXELSY: 300,
        }
        # 使用横向纸张满足 physical_w > physical_h
        dc.GetDeviceCaps.side_effect = caps.__getitem__
        drawn_rects = []

        class FakeDib:
            def __init__(self, _img):
                pass

            def draw(self, _hdc, rect):
                drawn_rects.append(rect)

        with patch("invoice_printer.printer_devmode", return_value=object()), \
             patch("invoice_printer.win32gui.CreateDC", return_value=123), \
             patch("invoice_printer.win32ui.CreateDCFromHandle", return_value=dc), \
             patch("invoice_printer.ImageWin.Dib", side_effect=FakeDib):
            print_pdf_bytes(data, "asym-printer", Settings(landscape=True))
        x0, y0, x1, y1 = drawn_rects[0]
        self.assertAlmostEqual((x1 - x0) / (y1 - y0), 2.0, delta=0.05)

    def test_duplicate_detection_and_summary_csv_export(self):
        a = InvoicePage("a.pdf", 0, "a.pdf", 100.10, b"", import_order=0, invoice_no="24110000000000000001", content_hash="h1")
        b = InvoicePage("b.pdf", 0, "b.pdf", 100.10, b"", import_order=1, invoice_no="24110000000000000001", content_hash="h2")
        c = InvoicePage("c.pdf", 0, "c.pdf", 20.20, b"", import_order=2, invoice_no="24110000000000000002", content_hash="h3")
        dups = find_duplicate_orders([a, b, c])
        self.assertEqual(dups, {0, 1})
        csv_bytes = build_summary_csv([a, b, c])
        self.assertTrue(csv_bytes.startswith(b"\xef\xbb\xbf"))
        csv_text = csv_bytes.decode("utf-8-sig")
        self.assertIn("疑似重复", csv_text)
        self.assertIn("220.40", csv_text)
        summary = format_summary_text([a, b, c])
        self.assertIn("220.40", summary)
        self.assertIn("疑似重复", summary)


class WorkflowV13Tests(AppTestCase):
    def test_zip_import_and_recursive_folder_option(self):
        # 创建包含 PDF、图片和恶意路径条目的 ZIP
        pdf = self.make_pdf("inside.pdf", (55.00,))
        img_path = self.root / "inside.png"
        with Image.new("RGB", (100, 60), "green") as img:
            img.save(img_path)
        zip_path = self.root / "invoices.zip"
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.write(pdf, "sub/inside.pdf")
            zf.write(img_path, "inside.png")
            zf.writestr("__MACOSX/._inside.pdf", b"junk")
        self.app.add_paths([str(zip_path)])
        self.wait_idle()
        self.assertEqual(len(self.app.items), 2)

        # 开启递归子目录选项后，拖入目录应读取嵌套文件
        folder = self.root / "nested_root"
        sub = folder / "level1"
        sub.mkdir(parents=True)
        deep_pdf = self.make_pdf("deep.pdf", (77.00,))
        deep_pdf.rename(sub / "deep.pdf")
        self.app.recursive_var.set(True)
        event = SimpleNamespace(data=self.app.tk.call("list", str(folder)), action="copy")
        self.app._drop_files(event)
        self.wait_idle()
        self.assertEqual(len(self.app.items), 3)

    def test_rotate_item_multi_copy_highlight_duplicate_filter_and_about_dialog(self):
        p1 = self.make_pdf("dup1.pdf", (42.00,))
        p2 = self.root / "dup2.pdf"
        p2.write_bytes(p1.read_bytes())
        self.app.add_paths([str(p1), str(p2)])
        self.wait_idle()
        # 同内容文件在不同路径下应触发疑似重复标记
        self.assertEqual(len(self.app._duplicate_orders), 2)
        self.app.filter_var.set("疑似重复")
        self.assertEqual(len(self.app._visible_items()), 2)
        self.app.filter_var.set("全部")

        # 旋转第一张发票 90°
        self.app.rotate_item(0)
        self.assertEqual(self.app.items[0].rotation, 90)
        self.wait_idle()

        # 多份高亮：copies=2 在上下双拼下应高亮该页上的全部 2 个槽位
        self.app.deiconify()
        self.app.geometry("1100x720")
        self.app.layout_var.set("vertical")
        self.app.copies_var.set("2")
        self.app._settings_changed()
        self.wait_idle()
        self.app._jump_to_item(0)
        self.wait_idle()
        highlights = [
            i
            for i in self.app.preview_canvas.find_all()
            if self.app.preview_canvas.type(i) == "rectangle" and self.app.preview_canvas.itemcget(i, "dash")
        ]
        self.assertEqual(len(highlights), 2)

        # 复制汇总与关于对话框
        self.app.copy_summary()
        self.assertIn("84.00", self.app.clipboard_get())
        self.app.show_about()
        dialogs = [x for x in self.app.winfo_children() if x.winfo_class() == "Toplevel"]
        self.assertEqual(len(dialogs), 1)
        dialogs[0].destroy()

    def test_new_preferences_roundtrip(self):
        self.app.layout_var.set("grid4")
        self.app.auto_rotate_var.set(True)
        self.app.duplex_var.set("双面（长边翻转）")
        self.app.crop_style_var.set("中缝虚线 + 角标")
        self.app.recursive_var.set(True)
        self.app._settings_changed()
        self.wait_idle()
        settings, _printer, _compact, recursive = load_preferences_full(self.app.preferences_path)
        self.assertEqual(settings.layout, "grid4")
        self.assertTrue(settings.auto_rotate)
        self.assertEqual(settings.duplex, "long_edge")
        self.assertEqual(settings.crop_mark_style, "dashed")
        self.assertTrue(recursive)


if __name__ == "__main__":
    unittest.main()
