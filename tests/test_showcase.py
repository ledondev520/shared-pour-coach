"""docs/sample/index.html, docs/hud/ and the script that checks the whole demo."""
import base64
import contextlib
import io
import json
import re
import struct
import unittest
import zlib
from collections import Counter
from html.parser import HTMLParser

import support  # noqa: F401  (puts tools/ on the path)

import build_showcase
import check_demo
from shared_pour_coach.hal.pixels import Raster
from shared_pour_coach.providers.minicpm_openai import MODELS

VOID = {"meta", "link", "br", "img", "input", "hr"}


class Page(HTMLParser):
    """Checks that tags close in order, and collects attributes."""

    def __init__(self, text: str) -> None:
        super().__init__()
        self.open, self.seen = [], []
        self.feed(text)
        self.close()

    def handle_starttag(self, tag, attrs):
        self.seen.append((tag, dict(attrs)))
        if tag not in VOID:
            self.open.append(tag)

    def handle_startendtag(self, tag, attrs):
        self.seen.append((tag, dict(attrs)))

    def handle_endtag(self, tag):
        if self.open.pop() != tag:
            raise AssertionError(f"</{tag}> at {self.getpos()}")

    def values(self, name: str) -> list[str]:
        return [attrs[name] for _, attrs in self.seen if name in attrs]


class ShowcaseTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = build_showcase.PAGE.read_text(encoding="utf-8")
        cls.page = Page(cls.text)

    def test_up_to_date(self):
        self.assertEqual(build_showcase.stale(), [], "python3 tools/build_showcase.py")

    def test_it_stands_alone(self):
        self.assertEqual(self.page.open, [])
        for link in self.page.values("src") + self.page.values("href"):
            self.assertRegex(link, r"^(#cup$|data:image/png;base64,)")
        self.assertNotRegex(self.text, r"@import|url\(|\bfetch\(")
        self.assertNotIn("{{", self.text)
        self.assertEqual([name for name, n in Counter(self.page.values("id")).items() if n > 1], [])

    def test_every_cue_has_its_screen_and_its_reason(self):
        data = json.loads(re.search(r'id="data">(.*?)</script>', self.text)[1])
        moments = [str(i) for i in range(len(data["cues"]))]
        self.assertEqual(sorted(self.page.values("data-moment"), key=int), [i for i in moments for _ in range(2)])
        self.assertEqual([a["data-show"] for tag, a in self.page.seen if tag == "button"], moments)
        self.assertLessEqual(set(self.page.values("data-show")), set(moments))
        shown = [a["data-moment"] for _, a in self.page.seen if "data-moment" in a and "hidden" not in a]
        self.assertEqual(shown, [a["data-show"] for _, a in self.page.seen if a.get("aria-pressed") == "true"] * 2)

    def test_it_says_what_it_is(self):
        for claim in ("都是合成的", "固定规则代答", "No live model and no PineaCAM hardware was involved", "没指出"):
            self.assertIn(claim, self.text)
        for role in ("ocr", "vision", "bed", "omni", "router", "tts"):
            self.assertIn(MODELS[role], self.text)

    def test_pictures_are_compared_by_their_pixels(self):
        def page(raster: Raster, level: int) -> str:
            png = raster.png()
            size = int.from_bytes(png[33:37], "big")
            body = zlib.compress(zlib.decompress(png[41:41 + size]), level)
            packed = png[:33] + struct.pack(">I", len(body)) + b"IDAT" + body + png[41 + size:]
            return f'<img src="data:image/png;base64,{base64.b64encode(packed).decode()}">'

        one, other = Raster(8, 8, (1, 2, 3)), Raster(8, 8, (1, 2, 4))
        self.assertNotEqual(page(one, 9), page(one, 1))
        self.assertEqual(build_showcase._unpacked(page(one, 9)), build_showcase._unpacked(page(one, 1)))
        self.assertNotEqual(build_showcase._unpacked(page(one, 9)), build_showcase._unpacked(page(other, 9)))

    def test_baseline_diff_is_embedded(self):
        data = json.loads(re.search(r'id="data">(.*?)</script>', self.text)[1])
        self.assertEqual(len(data["cues"]), 19)
        self.assertEqual(len(data["baseline_cues"]), 8)
        for phrase in ("90°C", "92°C", "243.2 g", "220 g", "9.4 秒", "90000 ms", "这杯很稳，照着再来一次", "下杯研磨细半格，水流收在中心"):
            self.assertIn(phrase, self.text)

    def test_benchmark_skills_and_filters_are_rendered(self):
        for skill in ("advice", "answer", "bed", "command", "decision", "fallback", "ocr", "taste"):
            self.assertIn(f"<code>{skill}</code>", self.text)
        rows = [a for tag, a in self.page.seen if tag == "tr" and "data-group" in a]
        self.assertEqual(len(rows), 42)
        for attrs in rows:
            self.assertIn("data-sensor", attrs)
            self.assertIn("data-fault", attrs)
        for control_id in ("toggle-baseline", "filter-group", "filter-sensor", "filter-fault", "filter-count"):
            self.assertIn(control_id, self.page.values("id"))


class CheckDemoTest(unittest.TestCase):
    def test_one_failure_fails_the_check(self):
        def step(ok: bool):
            return lambda folder: (ok, "一项", "原因")

        for steps, code, reason in (((step(True), step(True)), 0, False), ((step(False), step(True)), 1, True)):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(check_demo.main(steps), code)
            self.assertEqual("原因" in out.getvalue(), reason)
            self.assertEqual("全部通过" in out.getvalue(), not code)

    def test_a_key_in_the_shell_is_not_passed_on(self):
        self.assertEqual([name for name in check_demo.ENV if name.startswith(("MAP_", "SHARED_POUR_"))], [])


if __name__ == "__main__":
    unittest.main()
