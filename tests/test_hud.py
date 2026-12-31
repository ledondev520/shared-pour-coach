import os
import ssl
import struct
import tempfile
import unittest
import zlib
from dataclasses import replace
from importlib.util import find_spec
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from xml.etree import ElementTree

from support import driver

from scenarios import BEAN3, TEN, THREE, ZH
from shared_pour_coach import net
from shared_pour_coach.hal import display
from shared_pour_coach.hal.camera import render_scene
from shared_pour_coach.hal.display import (HEIGHT, WIDTH, FileDisplay, FramebufferDisplay, HudView, Label, layout, open_display, render, to_html, to_raster,
                                           to_svg)
from shared_pour_coach.hal.pixels import Raster, read_ppm, text_width
from shared_pour_coach.models import BeanCard, BedReport, Phase

LONG = BeanCard("一支名字特别特别长的埃塞俄比亚古吉罕贝拉日晒原生种竞标批次 <b>&", "埃塞俄比亚 古吉 罕贝拉 某某处理站", "厌氧日晒低温慢干", "2026-12-18",
                freshness="黄金赏味峰 · 还能冲 12 杯，趁新鲜快点喝完", recipe=THREE)
EN_BEAN = BeanCard("ETHIOPIA GUJI HAMBELA", "ETHIOPIA GUJI", "ANAEROBIC NATURAL", "2026-12-18",
                   freshness="PEAK WINDOW · 12 CUPS LEFT", recipe=THREE)
PHOTO = render_scene({"kind": "bag", "text": ZH}, 0)
VIEWS = {
    "idle": HudView(Phase.IDLE, "说“开始冲煮”", bean=BEAN3, recipe=THREE, status="秤在线 60%"),
    "idle_empty": HudView(Phase.IDLE, "点屏幕开始", status="秤未连接"),
    "idle_long": HudView(Phase.IDLE, "已经开始注水，粉量不能再改，这句话长到放不下两行所以要截断", "warn", bean=LONG, recipe=replace(TEN, temp_c="91-92.5°C/90"), status="秤在线 100%"),
    "idle_en": HudView(Phase.IDLE, "SLOW DOWN! FLOW RATE TOO", "warn", bean=EN_BEAN, recipe=THREE, status="Scale 60%"),
    "scan": HudView(Phase.BEAN_SCAN, "把豆袋正面放进框里", photo=PHOTO, status="秤在线 60%"),
    "scan_long": HudView(Phase.BEAN_SCAN, "认出来了", photo=PHOTO, bean=LONG, status="秤在线 60%"),
    "scan_en": HudView(Phase.BEAN_SCAN, "SCAN BAG LABEL", photo=PHOTO, bean=EN_BEAN, status="Scale 60%"),
    "dose": HudView(Phase.PREP_DOSE, "放好粉，稳住一秒", recipe=THREE, weight_g=12.34, lock=0.4, status="秤在线 60%"),
    "dose_locked": HudView(Phase.PREP_DOSE, "粉 45 克，水 720 克", recipe=replace(TEN, water_g=719.9, grind="EK43 刻度 9.5，中细偏粗一点"), dose_g=44.9, status="秤断开"),
    "dose_heavy": HudView(Phase.PREP_DOSE, "HOLD STEADY", recipe=replace(TEN, dose_g=102.5, water_g=1640), weight_g=102.5, lock=0.6, status="Scale 60%"),
    "dose_heavy_locked": HudView(Phase.PREP_DOSE, "DOSE LOCKED 120.0 g", recipe=replace(TEN, dose_g=120.0, water_g=1920), dose_g=120.0, status="Scale 60%"),
    "dose_max": HudView(Phase.PREP_DOSE, "BATCH DOSE", recipe=replace(TEN, dose_g=999.9, water_g=15998), dose_g=999.9, status="Scale 60%"),
    "pour": HudView(Phase.BREWING, "水流偏外，收回中心", "warn", recipe=THREE, weight_g=101.2, flow_gps=4.6, timer_s=48, stage=1),
    "pour_en_warn": HudView(Phase.BREWING, "SLOW DOWN! FLOW RATE TOO", "warn", recipe=THREE, weight_g=101.2, flow_gps=8.5, timer_s=48, stage=1),
    "fast": HudView(Phase.BREWING, "停，水多了", "stop", recipe=TEN, weight_g=612.0, flow_gps=19.6, timer_s=599, stage=9),
    "rest": HudView(Phase.BREWING, "停水，等下一段", recipe=TEN, weight_g=114, timer_s=70, stage=4, state="rest", wait_s=12),
    "hold": HudView(Phase.BREWING, "液面还高，先等等", "warn", recipe=THREE, weight_g=139, timer_s=75, stage=2, state="hold", wait_s=2),
    "drain": HudView(Phase.BREWING, "等它滴完", recipe=THREE, weight_g=240, timer_s=130, stage=2, state="drain"),
    "blind": HudView(Phase.BREWING, "秤断开了，先按时间走", "warn", recipe=THREE, timer_s=20),
    "review": HudView(Phase.POST_BREW_REVIEW, "下杯研磨细半格，水流收在中心", recipe=THREE, weight_g=240, timer_s=151, scores=(5, 2, 1),
                      bed=BedReport("tilted", "high", "clogged", confidence=0.9)),
    "review_plain": HudView(Phase.POST_BREW_REVIEW, "正在看粉床", recipe=THREE, weight_g=240, timer_s=151),
}


class LayoutTest(unittest.TestCase):
    def test_every_screen_fits_and_nothing_overlaps(self):
        self.assertEqual({v.phase for v in VIEWS.values()}, set(Phase))
        for name, view in VIEWS.items():
            boxes = []
            for op in layout(view, measure=display.stdlib_measure):
                if isinstance(op, Label):
                    left = display._left(op, text_width(op.text, op.size))
                    boxes.append((left, op.y, left + text_width(op.text, op.size), op.y + op.size, op.text))
                    self.assertGreaterEqual(op.size, 24, (name, op.text))  # readable from arm's length
                else:
                    boxes.append((op.x, op.y, op.x + op.w, op.y + op.h, None))
                x0, y0, x1, y1, _ = boxes[-1]
                self.assertTrue(0 <= x0 <= x1 <= WIDTH and 0 <= y0 <= y1 <= HEIGHT, (name, boxes[-1]))
            texts = [b for b in boxes if b[4]]
            for i, a in enumerate(texts):
                for b in texts[i + 1:]:
                    self.assertFalse(a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3], (name, a, b))

    def test_stdlib_measure_preserves_cjk_and_pads_latin(self):
        self.assertEqual(display.stdlib_measure("埃塞俄比亚古吉", 32), text_width("埃塞俄比亚古吉", 32))
        self.assertGreater(display.stdlib_measure("ETHIOPIA GUJI HAMBELA", 48, True), text_width("ETHIOPIA GUJI HAMBELA", 48))
        self.assertGreater(display.stdlib_measure("ANAEROBIC NATURAL", 24), text_width("ANAEROBIC NATURAL", 24))
        self.assertGreater(display.stdlib_measure("SLOW DOWN! FLOW RATE TOO", 48, True), 592)
        with mock.patch.object(display, "find_font", return_value=None):
            self.assertIs(display.default_measure(), display.stdlib_measure)
        with mock.patch.object(display, "find_font", return_value="/some/font.otf"), driver("PIL"):
            self.assertIs(display.default_measure(), display.stdlib_measure)

    def test_heavy_dose_fits_inside_left_margin(self):
        for name, expected_size in (("dose", 128), ("dose_locked", 128), ("dose_heavy", 96), ("dose_heavy_locked", 96), ("dose_max", 96)):
            for measure in (None, display.stdlib_measure):
                ops = layout(VIEWS[name], measure=measure)
                dose = next(op for op in ops if isinstance(op, Label) and op.x == 304 and op.anchor == "end")
                self.assertEqual(dose.size, expected_size, (name, measure))
                left = display._left(dose, text_width(dose.text, dose.size))
                self.assertGreaterEqual(left, 24, (name, dose))
                svg = ElementTree.fromstring(to_svg(ops))
                svg_dose = next(el for el in svg.iter("{http://www.w3.org/2000/svg}text") if el.text == dose.text)
                self.assertEqual(svg_dose.get("font-size"), str(expected_size), name)
                self.assertEqual(svg_dose.get("font-weight"), "700", name)
            raster = to_raster(layout(VIEWS[name], measure=display.stdlib_measure))
            paper = bytes((0xF3, 0xF1, 0xE9))
            for y in range(68, 200):
                row = bytes(raster.px[y * WIDTH * 3:(y * WIDTH + 24) * 3])
                self.assertEqual(row, paper * 24, (name, y))

    def test_pillow_bold_stroke_minimum(self):
        for size in (24, 32, 48, 64, 96, 128):
            self.assertGreaterEqual(display._stroke_width(size, True), 1, size)
            self.assertEqual(display._stroke_width(size, False), 0, size)
        if find_spec("PIL") and (font := display.find_font()):
            from PIL import ImageDraw

            strokes = []
            orig = ImageDraw.ImageDraw.text

            def spy(self_draw, xy, text, *args, **kwargs):
                strokes.append((text, kwargs.get("stroke_width", 0)))
                return orig(self_draw, xy, text, *args, **kwargs)

            ops = layout(VIEWS["scan_en"])
            labels = [op for op in ops if isinstance(op, Label)]
            self.assertTrue(any(op.bold and op.size == 32 for op in labels))
            with mock.patch.object(ImageDraw.ImageDraw, "text", spy):
                display.to_pillow(ops, font)
            self.assertEqual(len(strokes), len(labels))
            for op, (text, sw) in zip(labels, strokes):
                self.assertEqual(text, op.text)
                if op.bold:
                    self.assertGreaterEqual(sw, 1, op)
                else:
                    self.assertEqual(sw, 0, op)

    @unittest.skipUnless(find_spec("PIL") and display.find_font(), "Pillow is an optional extra")
    def test_pillow_textbbox_bounds_and_no_overlap(self):
        from PIL import Image, ImageDraw

        font = display.find_font()
        draw = ImageDraw.Draw(Image.new("RGB", (WIDTH, HEIGHT)))
        for measure in (None, display.stdlib_measure):
            for name, view in VIEWS.items():
                ops = layout(view, measure=measure)
                boxes = []
                for op in ops:
                    if not isinstance(op, Label) or not op.text:
                        continue
                    anchor = {"start": "l", "middle": "m", "end": "r"}[op.anchor] + "s"
                    sw = display._stroke_width(op.size, op.bold)
                    x0, y0, x1, y1 = draw.textbbox((op.x, op.y + op.size * 0.86), op.text, font=display._typeface(font, op.size),
                                                   anchor=anchor, stroke_width=sw)
                    self.assertTrue(0 <= x0 <= x1 <= WIDTH and 0 <= y0 <= y1 <= HEIGHT, (name, measure, op, (x0, y0, x1, y1)))
                    if name in ("idle_en", "pour_en_warn") and op.y >= display.BANNER_Y:
                        self.assertTrue(24 - sw <= x0 and x1 <= 616 + sw, (name, op.text, (x0, x1)))
                    if name == "idle_en" and op.x == 48 and op.size == 48:
                        self.assertTrue(48 - sw <= x0 and x1 <= 592 + sw, (name, op.text, (x0, x1)))
                    if name == "scan_en" and op.x == 392:
                        self.assertTrue(392 - sw <= x0 and x1 <= 616 + sw, (name, op.text, (x0, x1)))
                    if name in ("dose_heavy", "dose_heavy_locked", "dose_max") and op.x == 304 and op.anchor == "end":
                        self.assertTrue(24 <= x0 and x1 < 320, (name, op.text, (x0, x1)))
                    boxes.append((x0, y0, x1, y1, op.text))
                for i, a in enumerate(boxes):
                    for b in boxes[i + 1:]:
                        self.assertFalse(a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3], (name, measure, a, b))

    def test_banner_carries_the_message(self):
        for name in ("pour", "fast", "review", "hold"):
            view = VIEWS[name]
            self.assertEqual("".join(op.text for op in layout(view) if isinstance(op, Label) and op.y >= display.BANNER_Y), view.banner)
        cut = [op.text for op in layout(VIEWS["idle_long"]) if isinstance(op, Label) and op.y >= display.BANNER_Y]
        self.assertTrue(len(cut) == 2 and cut[1].endswith("…"), cut)

    def test_lines_break_where_a_reader_would(self):
        self.assertEqual(display.wrap("下杯研磨细半格，水流收在中心", 592, 48, 2), ["下杯研磨细半格，", "水流收在中心"])
        self.assertEqual(display.wrap("一二三四。", 32 * 4, 32, 2), ["一二三四。"])  # a full stop never starts a line

    def test_the_brew_needs_a_plan(self):
        with self.assertRaises(ValueError):
            layout(HudView(Phase.BREWING))


class BackendsTest(unittest.TestCase):
    def test_ppm_and_png(self):
        for name, view in VIEWS.items():
            raster = to_raster(layout(view))
            ppm = raster.ppm()
            self.assertEqual((ppm[:15], len(ppm)), (b"P6\n640 480\n255\n", 15 + 640 * 480 * 3), name)
            self.assertGreater(len(set(bytes(raster.px[i:i + 3]) for i in range(0, len(raster.px), 3003))), 3, name)
        self.assertEqual(read_ppm(ppm).px, raster.px)
        png = raster.png()
        self.assertEqual((png[:8], struct.unpack(">II", png[16:24])), (b"\x89PNG\r\n\x1a\n", (640, 480)))
        size = struct.unpack(">I", png[33:37])[0]
        rows = zlib.decompress(png[41:41 + size])
        self.assertEqual(rows[1:1921], bytes(raster.px[:1920]))
        for junk in (b"", b"P5\n1 1\n255\n\0", b"P6\n9 9\n255\nxx"):
            with self.assertRaises(ValueError):
                read_ppm(junk)

    def test_svg_and_page_stand_alone(self):
        for name, view in VIEWS.items():
            tree = ElementTree.fromstring(to_svg(layout(view)))
            self.assertEqual((tree.get("width"), tree.get("height"), tree.get("viewBox")), ("640", "480", "0 0 640 480"), name)
        page = to_html({name: layout(view) for name, view in VIEWS.items()})
        self.assertEqual(page.count("<svg"), len(VIEWS))
        self.assertNotIn("<b>", page)  # a bean's name is text, whatever is printed on the bag
        self.assertNotIn("http", page.replace("http://www.w3.org/2000/svg", ""))

    def test_without_a_font_the_stdlib_draws(self):
        ops = layout(VIEWS["pour"])
        with mock.patch.object(display, "find_font", return_value=None):
            self.assertEqual(render(ops).px, to_raster(ops).px)
        with mock.patch.object(display, "find_font", return_value="/some/font.otf"), driver("PIL"):
            self.assertEqual(render(ops).px, to_raster(ops).px)

    @unittest.skipUnless(find_spec("PIL") and display.find_font(), "Pillow is an optional extra")
    def test_pillow_draws_the_same_layout(self):
        for name, view in VIEWS.items():
            ours, theirs = to_raster(layout(view)), render(layout(view))
            self.assertEqual((theirs.width, theirs.height), (640, 480))
            apart = sum(abs(a - b) for a, b in zip(ours.px[::97], theirs.px[::97])) / len(ours.px[::97])
            self.assertTrue(0 < apart < 25, (name, apart))

    def test_photo_that_cannot_be_decoded_leaves_a_blank(self):
        jpeg = replace(PHOTO, data=b"\xff\xd8", mime="image/jpeg")
        with driver("PIL"):
            self.assertEqual(len(layout(replace(VIEWS["scan"], photo=jpeg))), len(layout(VIEWS["scan"])) - 1)


class ScreensTest(unittest.TestCase):
    def test_framebuffer_formats(self):
        raster = Raster(640, 480, (255, 128, 8))
        for bits, pixel in ((32, bytes((8, 128, 255, 0))), (16, (0xF800 | 128 >> 2 << 5 | 8 >> 3).to_bytes(2, "little"))):
            with tempfile.TemporaryDirectory() as folder:
                stride = 800 * bits // 8
                for name, text in (("virtual_size", "800,480"), ("bits_per_pixel", str(bits)), ("stride", str(stride))):
                    Path(folder, name).write_text(text + "\n")
                memory = Path(folder, "fb")
                memory.write_bytes(bytes(stride * 480))
                FramebufferDisplay(str(memory), folder).show(raster)
                got = memory.read_bytes()
            self.assertEqual(len(got), stride * 480)
            for row in (0, 479):
                self.assertEqual(got[row * stride:(row + 1) * stride], (pixel * 640).ljust(stride, b"\0"), bits)

    def test_framebuffer_that_is_too_small(self):
        with tempfile.TemporaryDirectory() as folder:
            for name, text in (("virtual_size", "320,240"), ("bits_per_pixel", "32"), ("stride", "1280")):
                Path(folder, name).write_text(text)
            with self.assertRaisesRegex(RuntimeError, "放不下"):
                FramebufferDisplay("/dev/null", folder)

    def test_choice(self):
        self.assertIsNone(open_display("none"))
        with driver("maix"):
            self.assertIsNone(open_display("auto"))  # above all not /dev/fb0
        with tempfile.TemporaryDirectory() as folder:
            screen = open_display(os.path.join(folder, "hud"))
            self.assertIsInstance(screen, FileDisplay)
            screen.show(Raster(640, 480))
            self.assertEqual(sorted(os.listdir(screen.folder)), ["hud.png", "index.html"])

    def test_the_boards_panel(self):
        shown = []
        image = SimpleNamespace(Format=SimpleNamespace(FMT_RGB888=3), from_bytes=lambda *a, **k: (*a, k))
        with driver("maix", image=image, display=SimpleNamespace(Display=lambda: SimpleNamespace(show=shown.append))):
            open_display("auto").show(Raster(640, 480))
        width, height, form, data, options = shown[0]
        self.assertEqual((width, height, form, len(data), options), (640, 480, 3, 921_600, {"copy": True}))


class CertificatesTest(unittest.TestCase):
    def test_the_systems_bundle_is_named_when_it_exists(self):
        self.assertEqual(str(net.CA_FILE), "/etc/ssl/certs/ca-certificates.crt")
        for exists in (True, False):
            with tempfile.TemporaryDirectory() as folder:
                bundle = Path(folder, "ca.crt")
                if exists:
                    bundle.write_text("")
                with mock.patch.object(net, "CA_FILE", bundle), mock.patch.object(ssl, "create_default_context") as create:
                    net.tls_context.cache_clear()
                    net.tls_context()
                    net.tls_context()
                create.assert_called_once_with(cafile=str(bundle) if exists else None)
        net.tls_context.cache_clear()
        self.addCleanup(net.tls_context.cache_clear)
        self.assertEqual(net.tls_context().verify_mode, ssl.CERT_REQUIRED)

    def test_nobody_opens_a_connection_past_it(self):
        for path in sorted(Path(net.__file__).parent.rglob("*.py")):
            source = path.read_text()
            if path.name != "net.py":
                self.assertNotRegex(source, r"urlopen\(|create_default_context|_create_unverified|HTTPSConnection", path)


if __name__ == "__main__":
    unittest.main()
