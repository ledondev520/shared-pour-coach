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
from shared_pour_coach.hal.display import (Box, HEIGHT, WIDTH, FileDisplay, FramebufferDisplay, HudView, Label, layout, open_display, render, to_html, to_raster,
                                           to_svg)
from shared_pour_coach.hal.pixels import Raster, read_ppm, rgb, text_width
from shared_pour_coach.models import BeanCard, BedReport, Phase

LONG = BeanCard("一支名字特别特别长的埃塞俄比亚古吉罕贝拉日晒原生种竞标批次 <b>&", "埃塞俄比亚 古吉 罕贝拉 某某处理站", "厌氧日晒低温慢干", "2026-12-18",
                freshness="黄金赏味峰 · 还能冲 12 杯，趁新鲜快点喝完", recipe=THREE)
PHOTO = render_scene({"kind": "bag", "text": ZH}, 0)
VIEWS = {
    "idle": HudView(Phase.IDLE, "说“开始冲煮”", bean=BEAN3, recipe=THREE, status="秤在线 60%"),
    "idle_empty": HudView(Phase.IDLE, "点屏幕开始", status="秤未连接"),
    "idle_long": HudView(Phase.IDLE, "已经开始注水，粉量不能再改，这句话长到放不下两行所以要截断", "warn", bean=LONG, recipe=replace(TEN, temp_c="91-92.5°C/90"), status="秤在线 100%"),
    "scan": HudView(Phase.BEAN_SCAN, "把豆袋正面放进框里", photo=PHOTO, status="秤在线 60%"),
    "scan_long": HudView(Phase.BEAN_SCAN, "认出来了", photo=PHOTO, bean=LONG, status="秤在线 60%"),
    "dose": HudView(Phase.PREP_DOSE, "放好粉，稳住一秒", recipe=THREE, weight_g=12.34, lock=0.4, status="秤在线 60%"),
    "dose_locked": HudView(Phase.PREP_DOSE, "粉 45 克，水 720 克", recipe=replace(TEN, water_g=719.9, grind="EK43 刻度 9.5，中细偏粗一点"), dose_g=44.9, status="秤断开"),
    "pour": HudView(Phase.BREWING, "水流偏外，收回中心", "warn", recipe=THREE, weight_g=101.2, flow_gps=4.6, timer_s=48, stage=1),
    "fast": HudView(Phase.BREWING, "停，水多了", "stop", recipe=TEN, weight_g=612.0, flow_gps=19.6, timer_s=599, stage=9),
    "rest": HudView(Phase.BREWING, "停水，等下一段", recipe=TEN, weight_g=114, timer_s=70, stage=4, state="rest", wait_s=12),
    "hold": HudView(Phase.BREWING, "液面还高，先等等", "warn", recipe=THREE, weight_g=139, timer_s=75, stage=2, state="hold", wait_s=2),
    "drain": HudView(Phase.BREWING, "等它滴完", recipe=THREE, weight_g=240, timer_s=130, stage=2, state="drain"),
    "blind": HudView(Phase.BREWING, "秤断开了，先按时间走", "warn", recipe=THREE, timer_s=20),
    "review": HudView(Phase.POST_BREW_REVIEW, "下杯研磨细半格，水流收在中心", recipe=THREE, weight_g=240, timer_s=151, scores=(5, 2, 1),
                      bed=BedReport("tilted", "high", "clogged", confidence=0.9)),
    "review_plain": HudView(Phase.POST_BREW_REVIEW, "正在看粉床", recipe=THREE, weight_g=240, timer_s=151),
}


def _contrast_ratio(first: str, second: str) -> float:
    def luminance(color: str) -> float:
        channels = []
        for c in rgb(color):
            s = c / 255.0
            channels.append(s / 12.92 if s <= 0.04045 else ((s + 0.055) / 1.055) ** 2.4)
        return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]

    hi, lo = sorted((luminance(first), luminance(second)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def _is_background_box(op: Box) -> bool:
    if op.x == 0 and op.y == 0 and op.w == WIDTH and op.h == HEIGHT and op.color == display.PAPER:
        return True
    if op.x == 0 and op.y == display.BANNER_Y and op.w == WIDTH and op.h == HEIGHT - display.BANNER_Y:
        return True
    return op.color == display.CARD


class LayoutTest(unittest.TestCase):
    def test_every_screen_fits_and_nothing_overlaps(self):
        self.assertEqual({v.phase for v in VIEWS.values()}, set(Phase))
        for name, view in VIEWS.items():
            texts, fg_boxes = [], []
            for op in layout(view):
                if isinstance(op, Label):
                    left = display._left(op, text_width(op.text, op.size))
                    box = (left, op.y, left + text_width(op.text, op.size), op.y + op.size, op.text)
                    texts.append(box)
                    self.assertGreaterEqual(op.size, 24, (name, op.text))  # readable from arm's length
                else:
                    box = (op.x, op.y, op.x + op.w, op.y + op.h, None)
                    if isinstance(op, Box) and not _is_background_box(op):
                        fg_boxes.append((box, op))
                x0, y0, x1, y1, _ = box
                self.assertTrue(0 <= x0 <= x1 <= WIDTH and 0 <= y0 <= y1 <= HEIGHT, (name, box))
            for i, a in enumerate(texts):
                for b in texts[i + 1:]:
                    self.assertFalse(a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3], (name, a, b))
            for text_box in texts:
                for fg_box, op in fg_boxes:
                    self.assertFalse(text_box[0] < fg_box[2] and fg_box[0] < text_box[2] and text_box[1] < fg_box[3] and fg_box[1] < text_box[3],
                                     (name, text_box, op))

    def test_fast_flow_needle_clears_two_digit_readout(self):
        cases = [("fast", VIEWS["fast"], "19.6"), ("extreme", replace(VIEWS["fast"], flow_gps=99.9), "99.9")]
        for name, view, expected_text in cases:
            ops = layout(view)
            needle = next(op for op in ops if isinstance(op, Box) and op.y == 272 and op.h == 48)
            readout = next(op for op in ops if isinstance(op, Label) and op.text == expected_text)
            readout_left = display._left(readout, text_width(readout.text, readout.size))
            clearance = readout_left - (needle.x + needle.w)
            self.assertGreaterEqual(clearance, 16, (name, needle, readout, clearance))

    def test_stage_ticks_stay_distinct_on_filled_and_unfilled_segments(self):
        ops = layout(VIEWS["pour"])
        filled_ticks = [op for op in ops if isinstance(op, Box) and op.w == 4 and op.y == 212 and op.h == 24 and op.color == display.PAPER]
        all_ticks = [op for op in ops if isinstance(op, Box) and op.w == 4 and op.y == 204 and op.h == 40 and op.color == display.OLIVE]
        self.assertEqual(len(all_ticks), 2)
        self.assertEqual(len(filled_ticks), 1)

    def test_non_text_ui_indicators_meet_wcag_1_4_11(self):
        pairs = [
            ("flow target band on track", display.SAGE, display.LINE),
            ("flow target band on paper", display.SAGE, display.PAPER),
            ("track border on paper", display.MUTED, display.PAPER),
            ("track border on track", display.MUTED, display.LINE),
            ("filled stage tick on green bar", display.PAPER, display.GREEN),
            ("unfilled stage tick on track", display.OLIVE, display.LINE),
            ("stage tick caps on paper", display.OLIVE, display.PAPER),
            ("amber bar on track", display.AMBER, display.LINE),
            ("amber bar on paper", display.AMBER, display.PAPER),
            ("green bar on track", display.GREEN, display.LINE),
            ("green bar on paper", display.GREEN, display.PAPER),
            ("red needle on track", display.RED, display.LINE),
            ("red needle on paper", display.RED, display.PAPER),
        ]
        for label, fg, bg in pairs:
            ratio = _contrast_ratio(fg, bg)
            self.assertGreaterEqual(ratio, 3.0, f"{label}: {fg} on {bg} = {ratio:.2f}:1")
        for level, (fill, ink) in display.BANNER.items():
            ratio = _contrast_ratio(ink, fill)
            self.assertGreaterEqual(ratio, 4.5, f"banner {level}: {ink} on {fill} = {ratio:.2f}:1")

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
