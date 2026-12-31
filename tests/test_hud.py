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
from shared_pour_coach import net, recipe as recipes
from shared_pour_coach.engine.coach import CoachEngine, stage_line
from shared_pour_coach.engine.fusion import POLICIES
from shared_pour_coach.engine.jobs import ReplayJobs
from shared_pour_coach.engine.review import Score, next_cup
from shared_pour_coach.hal import display
from shared_pour_coach.hal.camera import render_scene
from shared_pour_coach.hal.display import (Box, HEIGHT, WIDTH, FileDisplay, FramebufferDisplay, HudView, Label, button_at, layout, open_display, render, to_html,
                                           to_raster, to_svg, touch_buttons)
from shared_pour_coach.hal.pixels import Raster, read_ppm, rgb, text_width
from shared_pour_coach.models import TASTE_WORDS, Action, BeanCard, BedReport, BrewObservation, Phase, TasteNote
from shared_pour_coach.providers import minicpm_openai
from shared_pour_coach.providers.offline import OfflineProvider, _reply

LONG = BeanCard("一支名字特别特别长的埃塞俄比亚古吉罕贝拉日晒原生种竞标批次 <b>&", "埃塞俄比亚 古吉 罕贝拉 某某处理站", "厌氧日晒低温慢干", "2026-12-18",
                freshness="黄金赏味峰 · 还能冲 12 杯，趁新鲜快点喝完", recipe=THREE)
EN_BEAN = BeanCard("ETHIOPIA GUJI HAMBELA", "ETHIOPIA GUJI", "ANAEROBIC NATURAL", "2026-12-18",
                   freshness="PEAK WINDOW · 12 CUPS LEFT", recipe=THREE)
PHOTO = render_scene({"kind": "bag", "text": ZH}, 0)
BATCH_1000 = replace(THREE, dose_g=40.0, water_g=1000.0,
                     stages=tuple(replace(s, target_g=round(s.target_g * 1000.0 / THREE.water_g)) for s in THREE.stages))
BATCH_1125 = recipes.with_dose(BATCH_1000, 45.0)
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
    "dose_1000": HudView(Phase.PREP_DOSE, "放好粉，稳住一秒", recipe=BATCH_1000, weight_g=1000.0, lock=0.5, status="秤在线 60%"),
    "dose_1050": HudView(Phase.PREP_DOSE, "放好粉，稳住一秒", recipe=BATCH_1125, weight_g=1050.5, lock=0.5, status="秤在线 60%"),
    "pour": HudView(Phase.BREWING, "水流偏外，收回中心", "warn", recipe=THREE, weight_g=101.2, flow_gps=4.6, timer_s=48, stage=1),
    "pour_en_warn": HudView(Phase.BREWING, "SLOW DOWN! FLOW RATE TOO", "warn", recipe=THREE, weight_g=101.2, flow_gps=8.5, timer_s=48, stage=1),
    "pour_1000": HudView(Phase.BREWING, "保持稳流，收在中心", recipe=BATCH_1000, weight_g=1000.0, flow_gps=4.8, timer_s=125, stage=2),
    "pour_1125": HudView(Phase.BREWING, "保持稳流，收在中心", recipe=BATCH_1125, weight_g=1125.0, flow_gps=4.5, timer_s=140, stage=2),
    "fast": HudView(Phase.BREWING, "停，水多了", "stop", recipe=TEN, weight_g=612.0, flow_gps=19.6, timer_s=599, stage=9),
    "rest": HudView(Phase.BREWING, "停水，等下一段", recipe=TEN, weight_g=114, timer_s=70, stage=4, state="rest", wait_s=12),
    "hold": HudView(Phase.BREWING, "液面还高，先等等", "warn", recipe=THREE, weight_g=139, timer_s=75, stage=2, state="hold", wait_s=2),
    "hold_1000": HudView(Phase.BREWING, "液面还高，先等等", "warn", recipe=BATCH_1000, weight_g=1000.0, timer_s=125, stage=2, state="hold", wait_s=2),
    "hold_1125": HudView(Phase.BREWING, "液面还高，先等等", "warn", recipe=BATCH_1125, weight_g=1125.0, timer_s=140, stage=2, state="hold", wait_s=2),
    "hold_blind": HudView(Phase.BREWING, "液面还高，先等等", "warn", recipe=THREE, weight_g=None, timer_s=75, stage=2, state="hold", wait_s=2),
    "drain": HudView(Phase.BREWING, "等它滴完", recipe=THREE, weight_g=240, timer_s=130, stage=2, state="drain"),
    "drain_1000": HudView(Phase.BREWING, "等它滴完", recipe=BATCH_1000, weight_g=1000.0, timer_s=160, stage=2, state="drain"),
    "drain_1125": HudView(Phase.BREWING, "等它滴完", recipe=BATCH_1125, weight_g=1125.0, timer_s=175, stage=2, state="drain"),
    "blind": HudView(Phase.BREWING, "秤断开了，先按时间走", "warn", recipe=THREE, timer_s=20),
    "review": HudView(Phase.POST_BREW_REVIEW, "下杯研磨细半格，水流收在中心", recipe=THREE, weight_g=240, timer_s=151, scores=(5, 2, 1),
                      bed=BedReport("tilted", "high", "clogged", confidence=0.9)),
    "review_plain": HudView(Phase.POST_BREW_REVIEW, "正在看粉床", recipe=THREE, weight_g=240, timer_s=151),
}
# The same screens as the engine fills them on a machine with a touch panel, a microphone and a camera.
CREDIT = "离线代 MiniCPM-V-4.7-1B · 液面高，推迟 12 秒"
VIEWS |= {f"{name}_touch": replace(VIEWS[name], buttons=touch_buttons(VIEWS[name].phase, can_listen=True), history="上次偏酸，研磨细半格 · 最佳 13/15", credit=credit)
          for name, credit in (("idle", ""), ("idle_long", ""), ("idle_empty", ""), ("scan", ""), ("scan_long", "离线代 MiniCPM-OCR-1.0"),
                               ("dose", ""), ("dose_locked", "离线代 MiniCPM-OCR-1.0 · 按处理法选配方"), ("dose_max", ""),
                               ("review", "离线代 MiniCPM-V-4.7-35B-A3B · 看过粉床"), ("review_plain", ""))}
VIEWS |= {f"{name}_eye": replace(VIEWS[name], eye=eye, eye_level=level, credit=CREDIT if level != "off" else "")
          for name, eye, level in (("pour", "冲壁纠偏", "act"), ("fast", "视觉正常", "ok"), ("rest", "仅按秤走", "off"), ("hold", "高液面停", "act"), ("blind", "仅按秤走", "off"))}
VIEWS["review_sour"] = replace(VIEWS["review_touch"], taste="sour_weak")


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
    if op.color == display.AMBER and op.x == 504 and op.y == 136 and op.w == 112 and op.h == 48:
        return True
    return op.color == display.CARD


def _holds_its_own_text(op: Box, text: tuple, view: HudView) -> bool:
    """A button or the badge may carry a label, but only entirely inside its border."""
    plates = [Box(b.x, b.y, b.w, b.h, "") for b in view.buttons] + ([display.EYE] if view.eye else [])
    return (any((op.x, op.y, op.w, op.h) == (p.x, p.y, p.w, p.h) for p in plates)
            and op.x + 4 <= text[0] and text[2] <= op.x + op.w - 4 and op.y + 4 <= text[1] and text[3] <= op.y + op.h - 4)


class LayoutTest(unittest.TestCase):
    def test_every_screen_fits_and_nothing_overlaps(self):
        self.assertEqual({v.phase for v in VIEWS.values()}, set(Phase))
        for name, view in VIEWS.items():
            texts, fg_boxes = [], []
            for op in layout(view, measure=display.stdlib_measure):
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
                    if _holds_its_own_text(op, text_box, view):
                        continue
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
        for label, fg, bg, least in (("button border on paper", display.OLIVE, display.PAPER, 3.0), ("button border on card", display.OLIVE, display.CARD, 3.0),
                                     ("main button on paper", display.GREEN, display.PAPER, 3.0), ("button text", display.INK, display.CARD, 4.5),
                                     ("main button text", display.WHITE, display.GREEN, 4.5), ("credit line", display.MUTED, display.PAPER, 4.5),
                                     ("last cup's lesson", display.AMBER, display.CARD, 4.5),
                                     *((f"badge {k}", display.WHITE, v, 4.5) for k, v in display.EYE_COLORS.items()),
                                     *((f"badge {k} on paper", v, display.PAPER, 3.0) for k, v in display.EYE_COLORS.items())):
            self.assertGreaterEqual(_contrast_ratio(fg, bg), least, label)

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
        cases = (
            ("dose", 128, "12.3"),
            ("dose_locked", 128, "44.9"),
            ("dose_heavy", 96, "102.5"),
            ("dose_heavy_locked", 96, "120.0"),
            ("dose_max", 96, "999.9"),
            ("dose_1000", 80, "1000.0"),
            ("dose_1050", 80, "1050.5"),
        )
        for name, expected_size, expected_text in cases:
            for measure in (None, display.stdlib_measure):
                ops = layout(VIEWS[name], measure=measure)
                dose = next(op for op in ops if isinstance(op, Label) and op.x == 304 and op.anchor == "end")
                self.assertEqual(dose.text, expected_text, (name, measure))
                self.assertNotIn("…", dose.text, (name, measure))
                if measure is display.stdlib_measure:
                    self.assertEqual(dose.size, expected_size, (name, measure))
                else:
                    active = display.default_measure()
                    self.assertEqual(dose.size, display.fit_number(expected_text, 280, measure=active)[1], (name, measure))
                    self.assertLessEqual(active(dose.text, dose.size, True), 280, (name, dose))
                self.assertEqual(dose.y, 68 + round((128 - dose.size) * 0.86), (name, measure))
                left = display._left(dose, text_width(dose.text, dose.size))
                self.assertGreaterEqual(left, 24, (name, dose))
                unit = next(op for op in ops if isinstance(op, Label) and op.text == "g" and op.y == 136)
                self.assertEqual(unit.x, 320, (name, measure))
                svg = ElementTree.fromstring(to_svg(ops))
                svg_dose = next(el for el in svg.iter("{http://www.w3.org/2000/svg}text") if el.text == dose.text)
                self.assertEqual(svg_dose.get("font-size"), str(dose.size), name)
                self.assertEqual(svg_dose.get("font-weight"), "700", name)
            raster = to_raster(layout(VIEWS[name], measure=display.stdlib_measure))
            paper = bytes((0xF3, 0xF1, 0xE9))
            for y in range(68, 200):
                row = bytes(raster.px[y * WIDTH * 3:(y * WIDTH + 24) * 3])
                self.assertEqual(row, paper * 24, (name, y))

    def test_four_digit_brewing_weights_fit_without_clipping(self):
        cases = (
            ("pour_1000", "1000"),
            ("pour_1125", "1125"),
            ("hold_1000", "1000"),
            ("hold_1125", "1125"),
            ("drain_1000", "1000"),
            ("drain_1125", "1125"),
        )
        for name, expected_text in cases:
            for measure in (None, display.stdlib_measure):
                ops = layout(VIEWS[name], measure=measure)
                hero = next(op for op in ops if isinstance(op, Label) and op.x == 264 and op.anchor == "end")
                self.assertEqual(hero.text, expected_text, (name, measure))
                self.assertNotIn("…", hero.text, (name, measure))
                if measure is display.stdlib_measure:
                    self.assertEqual(hero.size, 96, (name, measure))
                else:
                    active = display.default_measure()
                    self.assertEqual(hero.size, display.fit_number(expected_text, 240, measure=active)[1], (name, measure))
                    self.assertIn(hero.size, (96, 80), (name, measure))
                    self.assertLessEqual(active(hero.text, hero.size, True), 240, (name, hero))
                self.assertEqual(hero.y, 68 + round((128 - hero.size) * 0.86), (name, measure))
                left = display._left(hero, text_width(hero.text, hero.size))
                self.assertGreaterEqual(left, 24, (name, hero))
                unit = next(op for op in ops if isinstance(op, Label) and op.x == 280 and op.y == 136)
                self.assertEqual(unit.size, 48, (name, measure))
                svg = ElementTree.fromstring(to_svg(ops))
                svg_hero = next(el for el in svg.iter("{http://www.w3.org/2000/svg}text") if el.text == hero.text)
                self.assertEqual(svg_hero.get("font-size"), str(hero.size), name)
                self.assertEqual(svg_hero.get("font-weight"), "700", name)
            raster = to_raster(layout(VIEWS[name], measure=display.stdlib_measure))
            paper = bytes((0xF3, 0xF1, 0xE9))
            for y in range(68, 200):
                row = bytes(raster.px[y * WIDTH * 3:(y * WIDTH + 24) * 3])
                self.assertEqual(row, paper * 24, (name, y))

    def test_fit_number_ladder_and_floor(self):
        # Exact Unifont stdlib ladder expectations
        stdlib_cases = (
            ("999", 240, 128),
            ("1000", 240, 96),
            ("1125", 240, 96),
            ("10000", 240, 80),
            ("999.9", 280, 96),
            ("1000.0", 280, 80),
            ("1050.5", 280, 80),
            ("10000.0", 280, 64),
        )
        for text, max_w, expected_size in stdlib_cases:
            self.assertEqual(display.fit_number(text, max_w, measure=display.stdlib_measure), (text, expected_size))

        measures = [display.stdlib_measure]
        if find_spec("PIL") and (font := display.find_font()):
            measures.append(display.pillow_measure(font))
        for measure in measures:
            for text, max_w, _ in stdlib_cases:
                shown, size = display.fit_number(text, max_w, measure=measure)
                self.assertEqual(shown, text)
                self.assertIn(size, display.HERO_SIZES)
                self.assertLessEqual(measure(shown, size, True), max_w)
                idx = display.HERO_SIZES.index(size)
                if idx > 0:
                    self.assertGreater(measure(shown, display.HERO_SIZES[idx - 1], True), max_w)
            # Beyond the last ladder step (48 px): continues scaling down to 24 px floor without ellipsis
            long_num = "1234567890"
            shown, size = display.fit_number(long_num, 240, measure=measure)
            self.assertEqual(shown, long_num)
            self.assertNotIn("…", shown)
            self.assertGreaterEqual(size, 24)
            self.assertLess(size, 48)
            self.assertLessEqual(measure(shown, size, True), 240)
            # Extreme value hits 24 px legibility floor without dropping characters
            huge_num = "12345678901234567890"
            shown_huge, size_huge = display.fit_number(huge_num, 240, measure=measure)
            self.assertEqual(shown_huge, huge_num)
            self.assertEqual(size_huge, 24)
            # Rendering extreme 5-digit weight in stdlib raster succeeds with zero clipping
            extreme_dose = HudView(Phase.PREP_DOSE, "放好粉，稳住一秒", recipe=BATCH_1125, weight_g=10000.0, lock=0.5)
            ops = layout(extreme_dose, measure=measure)
            hero = next(op for op in ops if isinstance(op, Label) and op.x == 304 and op.anchor == "end")
            self.assertEqual(hero.text, "10000.0")
            if measure is display.stdlib_measure:
                self.assertEqual(hero.size, 64)
            else:
                self.assertEqual(hero.size, display.fit_number("10000.0", 280, measure=measure)[1])
                self.assertLessEqual(measure(hero.text, hero.size, True), 280)
            to_raster(ops)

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
        for measure in (None,):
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
                    if name in ("dose_heavy", "dose_heavy_locked", "dose_max", "dose_1000", "dose_1050") and op.x == 304 and op.anchor == "end":
                        self.assertTrue(24 <= x0 and x1 < 320, (name, op.text, (x0, x1)))
                        self.assertNotIn("…", op.text, (name, op.text))
                    if name in ("pour_1000", "pour_1125", "hold_1000", "hold_1125", "drain_1000", "drain_1125") and op.x == 264 and op.anchor == "end":
                        self.assertTrue(24 <= x0 and x1 < 280, (name, op.text, (x0, x1)))
                        self.assertNotIn("…", op.text, (name, op.text))
                    boxes.append((x0, y0, x1, y1, op.text))
                for i, a in enumerate(boxes):
                    for b in boxes[i + 1:]:
                        self.assertFalse(a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3], (name, measure, a, b))
        boundary_views = (
            ("banner_punct", HudView(Phase.BREWING, "一二三四五六七八九十十一。", recipe=THREE)),
            ("banner_early_comma", HudView(Phase.BREWING, "停，水柱太大快收回中心稳住别动", recipe=THREE)),
            ("idle_punct", HudView(Phase.IDLE, "开始", bean=BeanCard("一二三四五六七八九十十。"), recipe=THREE)),
            ("scan_punct", HudView(Phase.BEAN_SCAN, "扫豆袋", bean=BeanCard("一二三四五六七。"))),
        )
        for name, view in boundary_views:
            for op in layout(view):
                if not isinstance(op, Label) or not op.text:
                    continue
                anchor = {"start": "l", "middle": "m", "end": "r"}[op.anchor] + "s"
                sw = display._stroke_width(op.size, op.bold)
                x0, y0, x1, y1 = draw.textbbox((op.x, op.y + op.size * 0.86), op.text, font=display._typeface(font, op.size),
                                               anchor=anchor, stroke_width=sw)
                self.assertTrue(0 <= x0 <= x1 <= WIDTH and 0 <= y0 <= y1 <= HEIGHT, (name, op, (x0, y0, x1, y1)))
                if name.startswith("banner_") and op.y >= display.BANNER_Y:
                    self.assertTrue(24 <= x0 and x1 <= 616, (name, op.text, (x0, x1)))
                if name == "idle_punct" and op.x == 48 and op.size == 48:
                    self.assertTrue(48 - sw <= x0 and x1 <= 616, (name, op.text, (x0, x1)))
                if name == "scan_punct" and op.x == 392:
                    self.assertTrue(392 - sw <= x0 and x1 <= 616 + sw, (name, op.text, (x0, x1)))

    def test_banner_carries_the_message(self):
        for name in ("pour", "fast", "review", "hold"):
            view = VIEWS[name]
            self.assertEqual("".join(op.text for op in layout(view) if isinstance(op, Label) and op.y >= display.BANNER_Y), view.banner)
        cut = [op.text for op in layout(VIEWS["idle_long"]) if isinstance(op, Label) and op.y >= display.BANNER_Y]
        self.assertTrue(len(cut) == 2 and cut[1].endswith("…"), cut)

    def test_lines_break_where_a_reader_would(self):
        measures = [("stdlib", display.stdlib_measure)]
        if find_spec("PIL") and (font := display.find_font()):
            measures.append(("pillow", display.pillow_measure(font)))

        for backend, measure in measures:
            self.assertEqual(display.wrap("下杯研磨细半格，水流收在中心", 592, 48, 2, measure=measure), ["下杯研磨细半格，", "水流收在中心"], backend)
            pulled = display.wrap("一二三四。", 32 * 4, 32, 2, measure=measure)
            self.assertEqual(pulled, ["一二三", "四。"], backend)
            self.assertTrue(all(measure(line, 32, False) <= 128 for line in pulled), (backend, pulled))

            for cue in ("停，水柱太大快收回中心稳住别动", "停，不要再倒水了液面已经快溢出来", "对，现在就可以开始第二段注水了。"):
                wrapped = display.wrap(cue, 592, 48, 2, bold=True, measure=measure)
                self.assertEqual(len(wrapped), 2, (backend, cue, wrapped))
                self.assertFalse(any(line.endswith("…") for line in wrapped), (backend, cue, wrapped))
                self.assertEqual("".join(wrapped), cue, (backend, cue, wrapped))
                self.assertTrue(all(measure(line, 48, True) <= 592 for line in wrapped), (backend, cue, wrapped))

            for text, width, size, lines in (
                    ("一二三四五六七八九十十一。", 592, 48, 2),
                    ("一二三四五六七八九十十。", 544, 48, 2),
                    ("一二三四五六七。", 224, 32, 3),
            ):
                wrapped = display.wrap(text, width, size, lines, bold=True, measure=measure)
                self.assertEqual(len(wrapped), 2, (backend, text, wrapped))
                self.assertEqual("".join(wrapped), text, (backend, text, wrapped))
                self.assertFalse(wrapped[1].startswith("。"), (backend, text, wrapped))
                self.assertTrue(all(measure(line, size, True) <= width for line in wrapped), (backend, text, wrapped))

            # Consecutive closing punctuation pulls the preceding character; repeated punctuation / narrow widths still terminate.
            self.assertEqual(display.wrap("一二三四）。”", 32 * 4, 32, 2, measure=measure), ["一二三", "四）。”"], backend)
            self.assertEqual(display.wrap("。。。。", 32 * 2, 32, 2, measure=measure), ["。。", "。。"], backend)
            self.assertEqual(display.wrap("一。", 32, 32, 2, measure=measure), ["一", "。"], backend)

    def test_fit_truncates_by_character_on_single_line(self):
        live = "1:14 · 91-92°C · 10 段 · 中细均匀（稳流前提下略细半格增浓度）"
        shown, size = display.fit(live, 592, (32, 24), measure=display.stdlib_measure)
        self.assertEqual(size, 24)
        self.assertLessEqual(display.stdlib_measure(shown, size), 592)
        self.assertTrue(shown.endswith("…"))
        self.assertIn("中细均匀（稳流前提", shown)

        # Trailing whitespace before the ellipsis is trimmed.
        trimmed, _ = display.fit("甲乙丙 丁戊己", text_width("甲乙丙 …", 24), (24,), measure=display.stdlib_measure)
        self.assertEqual(trimmed, "甲乙丙…")
        self.assertEqual(display.fit("甲乙丙", 0, (24,), measure=display.stdlib_measure), ("…", 24))

    def test_single_line_metadata_retains_trailing_cjk_across_screens(self):
        # _idle(): idle_long retains characters from the process string instead of ending at "· …"
        idle_meta = next(op for op in layout(VIEWS["idle_long"], measure=display.stdlib_measure) if isinstance(op, Label) and op.text.startswith("埃塞俄比亚"))
        self.assertEqual(idle_meta.size, 24)
        self.assertLessEqual(display.stdlib_measure(idle_meta.text, idle_meta.size), 544)
        self.assertTrue(idle_meta.text.endswith("…"))
        self.assertIn("· 厌氧", idle_meta.text)

        # _bean_scan(): overflowing trailing CJK segment fills sidebar width before "…"
        scan_view = HudView(Phase.BEAN_SCAN, "认出来了", bean=BeanCard("豆", "埃塞俄比亚 · 厌氧日晒低温慢干", "水洗 · 细长说明文字内容", "2026-12-18"))
        scan_origin = next(op for op in layout(scan_view, measure=display.stdlib_measure) if isinstance(op, Label) and op.text.startswith("埃塞俄比亚"))
        self.assertEqual(scan_origin.size, 24)
        self.assertLessEqual(display.stdlib_measure(scan_origin.text, scan_origin.size), 224)
        self.assertTrue(scan_origin.text.endswith("…"))
        self.assertIn("· 厌", scan_origin.text)

        # _prep_dose(): live bar grind instruction retains leading grind characters
        live_recipe = replace(TEN, dose_g=15, water_g=210, temp_c="91-92°C", grind="中细均匀（稳流前提下略细半格增浓度）")
        dose_view = HudView(Phase.PREP_DOSE, "粉 15 克，水 210 克", recipe=live_recipe, dose_g=15.0, status="秤在线 60%")
        dose_line = next(op for op in layout(dose_view, measure=display.stdlib_measure) if isinstance(op, Label) and op.y == 270)
        self.assertEqual(dose_line.size, 24)
        self.assertLessEqual(display.stdlib_measure(dose_line.text, dose_line.size), 592)
        self.assertTrue(dose_line.text.endswith("…"))
        self.assertIn("中细均匀（稳流前提", dose_line.text)

        # _review(): overflowing trailing CJK bed summary retains leading characters
        long_bed = "粉床偏斜 · 挂壁多 · 细粉堵塞导致尾段滴滤显著变慢并偏苦"
        with mock.patch.object(display, "bed_line", return_value=long_bed):
            review_bed = next(op for op in layout(VIEWS["review"], measure=display.stdlib_measure) if isinstance(op, Label) and op.y == 290)
        self.assertEqual(review_bed.size, 24)
        self.assertLessEqual(display.stdlib_measure(review_bed.text, review_bed.size), 592)
        self.assertTrue(review_bed.text.endswith("…"))
        self.assertIn("· 细粉堵塞", review_bed.text)

    def test_hold_shows_live_weight_and_amber_badge(self):
        for name, expected in (("hold", "139"), ("hold_blind", "--")):
            stdlib_ops = layout(VIEWS[name], measure=display.stdlib_measure)
            stdlib_hero = [op for op in stdlib_ops if isinstance(op, Label) and op.y < display.BANNER_Y]
            self.assertIn(Label(264, 68, expected, 128, display.INK, "end", True), stdlib_hero, name)
            ops = layout(VIEWS[name])
            hero = [op for op in ops if isinstance(op, Label) and op.y < display.BANNER_Y]
            hero_texts = [op.text for op in hero]
            _, expected_size = display.fit_number(expected, 240, measure=display.default_measure())
            expected_y = 68 + round((128 - expected_size) * 0.86)
            self.assertIn(Label(264, expected_y, expected, expected_size, display.INK, "end", True), hero, name)
            self.assertIn("g", hero_texts, name)
            self.assertIn("到 240 g", hero_texts, name)
            self.assertNotIn("2", hero_texts, name)
            self.assertNotIn("先等等", hero_texts, name)
            amber_boxes = [op for op in ops if isinstance(op, display.Box) and op.y < display.BANNER_Y and op.color == display.AMBER]
            self.assertEqual(len(amber_boxes), 1, name)
            badge = [op for op in hero if op.text == "暂停"]
            self.assertEqual(len(badge), 1, name)
            self.assertEqual(badge[0].color, display.BANNER["warn"][1], name)

    def test_rest_keeps_wait_countdown(self):
        ops = layout(VIEWS["rest"])
        hero = [op for op in ops if isinstance(op, Label) and op.y < display.BANNER_Y]
        self.assertIn(Label(264, 68, "12", 128, display.INK, "end", True), hero)
        self.assertIn("秒后注水", [op.text for op in hero])

    def test_the_brew_needs_a_plan(self):
        with self.assertRaises(ValueError):
            layout(HudView(Phase.BREWING))

    def test_all_audited_cues_fit_within_16_chars_without_clipping(self):
        cues: list[tuple[str, str]] = []

        # 1. Static policy cues
        for code, policy in POLICIES.items():
            if policy.text:
                cues.append((f"policy:{code}", policy.text))

        # 2. Bean scan confirmations (typical, long name, and long temp_c)
        for label_name, card, base in (
                ("typical", BeanCard("古吉 罕贝拉", process="日晒", confidence=0.95), None),
                ("long", replace(LONG, confidence=0.95), None),
                ("long_temp", BeanCard("罕贝拉", process="日晒", confidence=0.95),
                 BeanCard("罕贝拉", process="日晒", recipe=replace(TEN, temp_c="91-92.5°C/90"))),
        ):
            engine = CoachEngine(OfflineProvider(), ReplayJobs(), bean=base)
            engine._enter(Phase.BEAN_SCAN, 0)
            engine._scanned(card, 1000)
            emitted = engine.tick(1000)
            self.assertTrue(emitted, label_name)
            cues.append((f"scan:{label_name}", emitted[0].text))

        # 3. Dose lock cues (normal and unusual, small and large)
        for label_name, base_recipe, dose_g in (
                ("normal", THREE, 15.2),
                ("large_normal", replace(THREE, dose_g=40.0, water_g=1000.0), 44.9),
                ("unusual_low", THREE, 5.5),
                ("unusual_high", THREE, 30.0),
                ("unusual_max", replace(THREE, dose_g=15.0, water_g=375.0), 44.9),
        ):
            engine = CoachEngine(OfflineProvider(), ReplayJobs(), bean=BeanCard("豆", recipe=base_recipe))
            engine.dose.dose_g = dose_g
            engine._dose_locked(1000)
            emitted = engine.tick(1000)
            self.assertTrue(emitted, label_name)
            cues.append((f"dose:{label_name}", emitted[0].text))

        # 4. Stage lines and voice adjustment confirmations/refusals
        for stage in TEN.stages + (replace(TEN.stages[-1], target_g=800.0, label="第 12 段"),):
            cues.append((f"stage:{stage.label}", stage_line(stage)))
        for action in (Action("set_water", 800.0), Action("set_stages", 12.0), Action("set_temp", 100.0), Action("set_dose", 44.9)):
            engine = CoachEngine(OfflineProvider(), ReplayJobs(), bean=BEAN3)
            engine._adjust(action, 1000)
            emitted = engine.tick(1000)
            self.assertTrue(emitted, action.name)
            cues.append((f"adjust:{action.name}", emitted[0].text))
        for args in (("set_water", 900), ("set_temp", 20), ("set_stages", 0), ("set_dose", 50),
                     ("set_water", 120, 140), ("set_water", 120, 800), ("set_dose", 18, 50),
                     ("set_water", 300, 240), ("set_stages", 1, 139)):
            with self.assertRaises(ValueError) as caught:
                recipes.adjust(THREE, *args)
            cues.append((f"recipe_err:{args}", str(caught.exception)))
        with self.assertRaises(ValueError) as caught:
            recipes.adjust(TEN, "set_stages", 9, poured_g=260.0)
        cues.append(("recipe_err:ten_stages", str(caught.exception)))

        # 5. All review.next_cup combinations across taste, drift, bed, issues, and flow score
        beds = (None, BedReport("flat", "low", "none"), BedReport("tilted", "low", "none"),
                BedReport("crater", "low", "none"), BedReport("flat", "high", "clogged", "coarser"),
                BedReport("tilted", "high", "clogged", "coarser"),
                BedReport("flat", "low", "none", pour_fix="水柱放细，别只冲中心"),
                BedReport("flat", "low", "none", pour_fix="绕圈走匀，粉床先拍平，注意不要挂壁"))
        for verdict in ("", "sour_weak", "bitter_astringent", "balanced"):
            taste = TasteNote(verdict) if verdict else None
            for end_s in (110.0, 150.0, 190.0):
                for bed in beds:
                    for issues in (set(), {"wall_pour"}, {"channeling"}, {"bloom_dry"}):
                        for flow_score in (5, 2):
                            text = next_cup(THREE, end_s, bed, taste, issues, Score(5, flow_score, 5, ()))
                            cues.append((f"next_cup:{verdict}:{end_s}:{bed and bed.flatness}:{sorted(issues)}:{flow_score}", text))

        # 6. All offline voice reply branches
        for slurry in (None, "high", "low", "ok"):
            seen = BrewObservation(slurry=slurry, confidence=0.9) if slurry else None
            cues.append((f"offline:level:{slurry}", _reply("液面高吗", seen, {})))
        for bloom in ("", "active", "weak", "dry_patch"):
            seen = BrewObservation(bloom=bloom, confidence=0.9) if bloom else None
            cues.append((f"offline:bloom:{bloom}", _reply("鼓泡怎么样", seen, {})))
        for flow in (0.0, 2.5, 4.5, 10.5):
            cues.append((f"offline:flow:{flow}", _reply("水流快吗", None, {"flow_gps": flow})))
        for state in ("pour", "rest", "hold", "drain"):
            cues.append((f"offline:next:{state}", _reply("下一段什么时候", None, {"state": state, "wait_s": 120, "target_g": 800})))
        cues.append(("offline:amount", _reply("注到多少克", None, {"target_g": 800, "weight_g": 100})))
        cues.append(("offline:fallback", _reply("今天天气", None, {})))

        # 7. Online _spoken fallback ceiling and urgent early-comma cues
        for sample in (
                "液面正常，照这个节奏继续稳稳注水，到点就停。",
                "没听清。先停水，等液面降下去再继续注水。",
                "这是一个没有任何标点符号的超级长句子用来测试硬上限",
        ):
            cues.append((f"spoken:{sample[:6]}", minicpm_openai._spoken(sample)))
        for sample in (
                "停，水柱太大快收回中心稳住别动",
                "停，不要再倒水了液面已经快溢出来",
                "对，现在就可以开始第二段注水了。",
        ):
            cues.append((f"early_comma:{sample[:6]}", sample))

        measures = [("stdlib", display.stdlib_measure)]
        if find_spec("PIL") and (font := display.find_font()):
            measures.append(("pillow", display.pillow_measure(font)))

        for source, text in cues:
            self.assertLessEqual(len(text), 16, (source, len(text), text))
            for backend, measure in measures:
                banner_ops = [op for op in layout(HudView(Phase.BREWING, text, recipe=THREE), measure=measure)
                              if isinstance(op, Label) and op.y >= display.BANNER_Y]
                banner_lines = [op.text for op in banner_ops]
                self.assertFalse(any(line.endswith("…") for line in banner_lines), (backend, source, text, banner_lines))
                self.assertEqual("".join(banner_lines), text, (backend, source, text, banner_lines))
                for op in banner_ops:
                    self.assertLessEqual(measure(op.text, op.size, op.bold), 592, (backend, source, op))


class TouchButtonsTest(unittest.TestCase):
    def test_buttons_are_big_enough_apart_and_above_the_banner(self):
        for phase in Phase:
            for scan in (True, False):
                for listen in (True, False):
                    buttons = touch_buttons(phase, can_scan=scan, can_listen=listen)
                    self.assertEqual(bool(buttons), phase is not Phase.BREWING, phase)  # a splash must not steer a brew
                    actions = [b.action for b in buttons]
                    self.assertTrue(scan or phase is Phase.BEAN_SCAN or "scan" not in actions, phase)  # no model, no label reading
                    self.assertEqual("listen" in actions, listen and phase is Phase.IDLE)
                    for b in buttons:
                        self.assertTrue(2 <= len(b.text) <= 4 and b.w >= 100 and b.h >= 60, b)  # 13 px are a millimetre
                        self.assertTrue(24 <= b.x and b.x + b.w <= 616 and b.y + b.h <= display.BANNER_Y - 12, b)
                    for a, b in zip(buttons, buttons[1:]):
                        self.assertGreaterEqual(b.x - (a.x + a.w), 16)

    def test_taste_buttons_leave_no_dead_strip_between_them(self):
        """Beside a taste button a tap would mean "next cup" and throw the review away."""
        buttons = touch_buttons(Phase.POST_BREW_REVIEW)
        self.assertEqual([(b.action, b.text) for b in buttons], [(f"taste:{k}", v) for k, v in TASTE_WORDS.items()])
        self.assertTrue(all(b.w >= 180 and b.h >= 120 for b in buttons))
        for y in (buttons[0].y - 8, buttons[0].y + buttons[0].h // 2, buttons[0].y + buttons[0].h + 8):
            hits = [button_at(buttons, x, y).action for x in range(4, 636)]
            self.assertEqual(sorted(set(hits), key=hits.index), [b.action for b in buttons])
        for x, y in ((320, 100), (320, 300), (320, 400)):
            self.assertIsNone(button_at(buttons, x, y))

    def test_the_chosen_taste_lights_up(self):
        def filled(view: HudView) -> list[str]:
            ops = layout(view)
            return [b.text for b in view.buttons if Box(b.x, b.y, b.w, b.h, display.GREEN, 16) in ops]
        self.assertEqual((filled(VIEWS["review_touch"]), filled(VIEWS["review_sour"])), ([], ["偏酸"]))
        self.assertEqual(filled(VIEWS["idle_touch"]), ["开始"])

    def test_the_last_cups_lesson_replaces_the_freshness_label(self):
        texts = [op.text for op in layout(replace(VIEWS["idle_touch"], bean=replace(BEAN3, freshness="黄金赏味峰"))) if isinstance(op, Label)]
        self.assertIn("上次偏酸，研磨细半格 · 最佳 13/15", texts)
        self.assertNotIn("黄金赏味峰", texts)

    def test_the_badge_tells_what_the_camera_is_worth(self):
        for name, color in (("pour_eye", display.RED), ("fast_eye", display.GREEN), ("rest_eye", display.MUTED), ("hold_eye", display.RED)):
            ops = layout(VIEWS[name])
            self.assertIn(replace(display.EYE, color=color), ops, name)
            self.assertIn(VIEWS[name].eye, [op.text for op in ops if isinstance(op, Label)], name)
        ambers = [op for op in layout(VIEWS["hold_eye"]) if isinstance(op, Box) and op.y < display.BANNER_Y and op.color == display.AMBER]
        self.assertEqual(len(ambers), 1)  # still only the hold badge
        self.assertIn(CREDIT, [op.text for op in layout(VIEWS["pour_eye"], measure=display.stdlib_measure) if isinstance(op, Label)])  # not cut short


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
