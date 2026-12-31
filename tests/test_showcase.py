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
            self.assertRegex(link, r"^(#[\w-]+$|data:image/png;base64,)")
            self.assertTrue(link[0] != "#" or link[1:] in self.page.values("id"), link)
        self.assertNotRegex(self.text, r"@import|url\(|\bfetch\(")
        self.assertNotIn("{{", self.text)
        self.assertEqual([name for name, n in Counter(self.page.values("id")).items() if n > 1], [])

    def test_every_cue_has_its_screen_and_its_reason(self):
        data = json.loads(re.search(r'id="data">(.*?)</script>', self.text)[1])
        moments = [str(i) for i in range(len(data["cues"]))]
        self.assertEqual(sorted(self.page.values("data-moment"), key=int), [i for i in moments for _ in range(2)])
        self.assertEqual([a["data-show"] for tag, a in self.page.seen if tag == "button" and "data-show" in a], moments)
        self.assertLessEqual(set(self.page.values("data-show")), set(moments))
        shown = [a["data-moment"] for _, a in self.page.seen if "data-moment" in a and "hidden" not in a]
        self.assertEqual(shown, [a["data-show"] for _, a in self.page.seen if a.get("aria-pressed") == "true"] * 2)
        ids = {a["id"]: (tag, a) for tag, a in self.page.seen if "id" in a}
        self.assertEqual(ids["cup"][0], "section")
        self.assertEqual(ids["hud"][0], "figure")
        self.assertIn("screen", ids["hud"][1].get("class", "").split())
        jump_links = [a for tag, a in self.page.seen if tag == "a" and "data-show" in a]
        self.assertGreater(len(jump_links), 0)
        for link in jump_links:
            self.assertEqual(link.get("href"), "#hud")
        self.assertIn('<a href="#hud">回到上方屏幕 ↑</a>', self.text)
        for control_id in ("prev-moment", "next-moment", "why-toggle"):
            self.assertEqual(ids[control_id][0], "button")
        self.assertIn("step-pos", ids)
        self.assertEqual(ids["plot"][0], "svg")
        self.assertEqual(ids["plot"][1].get("role"), "group")
        for forbidden in ("tabindex", "aria-valuemin", "aria-valuemax", "aria-valuenow", "aria-valuetext"):
            self.assertNotIn(forbidden, ids["plot"][1])
        self.assertEqual(ids["plot-scrubber"][0], "rect")
        self.assertEqual(ids["plot-scrubber"][1].get("role"), "slider")
        self.assertEqual(ids["plot-scrubber"][1].get("tabindex"), "0")
        for attr in ("aria-label", "aria-valuemin", "aria-valuemax", "aria-valuenow", "aria-valuetext"):
            self.assertTrue(ids["plot-scrubber"][1].get(attr, "").strip(), attr)
        self.assertRegex(self.text, r'<rect id="plot-scrubber"[^>]*/>')
        scrubber_idx = next(i for i, (_, a) in enumerate(self.page.seen) if a.get("id") == "plot-scrubber")
        first_hit_idx = next(i for i, (tag, a) in enumerate(self.page.seen) if tag == "circle" and "hit" in a.get("class", "").split())
        self.assertLess(scrubber_idx, first_hit_idx)
        live_regions = [(tag, a) for tag, a in self.page.seen if "aria-live" in a]
        self.assertEqual(sorted(a.get("id") for _, a in live_regions), ["cue-live", "filter-count"])
        self.assertEqual(ids["cue-live"][1].get("aria-live"), "polite")
        self.assertEqual(ids["cue-live"][1].get("aria-atomic"), "true")
        self.assertEqual(ids["filter-count"][1].get("aria-live"), "polite")
        hits = [a for tag, a in self.page.seen if tag == "circle" and "hit" in a.get("class", "").split()]
        self.assertEqual(len(hits), sum(s is not None for s in data["cues"]))
        for hit in hits:
            self.assertEqual(hit.get("tabindex"), "0")
            self.assertEqual(hit.get("role"), "button")
            self.assertTrue(hit.get("aria-label", "").strip())
            self.assertIn(hit.get("data-show"), moments)

    def test_it_says_what_it_is(self):
        for claim in ("都是合成的", "固定规则代答", "No live model and no PineaCAM hardware was involved", "没指出"):
            self.assertIn(claim, self.text)
        for role in ("ocr", "vision", "bed", "omni", "router", "tts"):
            self.assertIn(MODELS[role], self.text)

    def test_cue_evidence_includes_ocr_frames_reasons_and_simulated_latencies(self):
        cup = build_showcase.Cup()
        why_section = re.search(r'<div class="why"[^>]*>(.*?)</div>\s*<div class="list">', self.text, re.S)[1]
        panels = {m[1]: m[2] for m in re.finditer(r'<div data-moment="(\d+)"[^>]*>(.*?)</div>', why_section, re.S)}

        for code, t_ms in (("scan_retry", 2000), ("bean", 5000)):
            panel = panels[str(cup.number(code))]
            self.assertIn(build_showcase._unpacked(cup.picture(t_ms)), build_showcase._unpacked(panel))
            self.assertIn("<code>scan</code>", panel)
            self.assertIn("1050 ms（离线模拟值）", panel)

        for code, reason in (("wall_pour", "confirm"), ("hold", "boundary"), ("drained", "confirm")):
            panel = panels[str(cup.number(code))]
            self.assertIn(f"<code>{reason}</code>", panel)
            self.assertIn("950 ms（离线模拟值）", panel)

        data = json.loads(re.search(r'id="data">(.*?)</script>', self.text)[1])
        for idx, info in enumerate(data["moments"]):
            self.assertEqual(info["hasImage"], "<img " in panels[str(idx)], f"moment {idx} hasImage mismatch")
        for code in ("scan_retry", "bean"):
            self.assertTrue(data["moments"][cup.number(code)]["hasImage"])

    def test_audit_tables_include_all_model_calls_and_telemetry_summary(self):
        telemetry = re.search(r'<dl class="telemetry">(.*?)</dl>', self.text, re.S)[1]
        for expected in ("共 275 帧", "送出 36 帧", "拦截 239 帧", "busy: 36", "unchanged: 203", "drain:limit: 1", "wall_pour:cooldown: 1", "共 45 次"):
            self.assertIn(expected, telemetry)

        calls_body = re.search(r'<table class="calls">.*?<tbody>(.*?)</tbody></table>', self.text, re.S)[1]
        rows = re.findall(r"<tr>(.*?)</tr>", calls_body, re.S)
        self.assertEqual(len(rows), 45)
        roles = Counter(re.search(r"<td><code>(\w+)</code></td>", row)[1] for row in rows)
        self.assertEqual(roles, {"vision": 36, "router": 4, "ocr": 3, "omni": 1, "bed": 1})
        latencies = [int(re.search(r"<td>(\d+) ms</td></tr>", row + "</tr>")[1]) for row in rows]
        self.assertEqual(min(latencies), 950)
        self.assertEqual(max(latencies), 1500)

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
        cup = build_showcase.Cup()
        base_water = f"{cup.baseline_audit['brew']['water_g']:.1f} 克"
        self.assertIn(f"仅按 {base_water} vs {cup.baseline_audit['recipe']['water_g']:.1f} 克扣分", self.text)
        self.assertNotIn("仅按 221 克", self.text)

    def test_the_competition_matrix_points_at_evidence(self):
        matrix = re.search(r'<section id="s2">(.*?)</section>', self.text, re.S)[1]
        for words in ("硬件参与，模型贡献明确", "模型的输出须参与后续行动或结果判断", "场景具体，任务结果可验证", "过程可查，材料可复现", "实机边界声明",
                      "模型相关性", "案例成熟度与质量", "传播价值", "案例创新性"):
            self.assertIn(words, matrix)
        rows = re.findall(r'<tr><th scope="row">(.*?)</tr>', matrix, re.S)
        self.assertEqual(len(rows), 9)
        for row in rows:
            self.assertRegex(row, r'href="#[\w-]+"')
            self.assertRegex(row, r'class="proof( todo)?">(离线可查|还要真机)<')
        self.assertIn("还要真机", rows[0])  # no board has run this yet
        self.assertIn("45 次模型调用里，9 次改变了教练的动作", matrix)

    def test_the_gallery_shows_every_phase_and_where_to_touch(self):
        gallery = re.search(r'<section id="gallery">(.*?)</section>', self.text, re.S)[1]
        figures = re.findall(r"<figure.*?</figure>", gallery, re.S)
        self.assertEqual([len(re.findall('class="zone"', figure)) for figure in figures], [2, 2, 2, 0, 3, 2])
        for figure, words in zip(figures, ("扫豆袋", "MiniCPM-OCR-1.0", "重扫", "冲壁纠偏", "偏酸、均衡、偏苦", "上次偏酸，研磨细半格")):
            self.assertIn(words, figure)
            self.assertIn("别处点一下", figure)
        for name in ("1-idle", "2-bean-scan", "3-prep-dose", "4-brewing", "5-review"):
            svg = (build_showcase.HUD / f"{name}.svg").read_text(encoding="utf-8")
            self.assertNotIn("zone", svg)  # the dashed lines belong to the page, not to the screen
            self.assertIn(build_showcase._unpacked(svg.strip().removesuffix("</svg>")), build_showcase._unpacked(gallery))

    def test_benchmark_skills_and_filters_are_rendered(self):
        result = json.loads(build_showcase.RESULT.read_text(encoding="utf-8"))
        benchmark_skills = set(result["summary"]["coach"]["skills"])
        self.assertLessEqual(benchmark_skills, set(build_showcase.SKILLS))
        for skill in ("advice", "answer", "bed", "command", "decision", "fallback", "ocr", "review", "taste"):
            self.assertIn(f"{build_showcase.SKILLS[skill]} <code>{skill}</code>", self.text)
        self.assertNotIn("review <code>review</code>", self.text)
        rows = [a for tag, a in self.page.seen if tag == "tr" and "data-group" in a]
        self.assertEqual(len(rows), 57)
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
