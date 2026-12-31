"""Deterministic stand-in for every MiniCPM role: no network, no key, no randomness.

Vision is simple colour analysis calibrated to the synthetic V60 in hal/camera.py. It really looks at
the pixels, so fog and occlusion hurt it, but it knows nothing about real photographs: those come
back with zero confidence and the engine coaches by scale alone.
"""
from __future__ import annotations

import json
import re
from collections.abc import Iterable
from functools import lru_cache
from statistics import fmean as mean

from ..hal.camera import CRATER, FOG, RINGS, SCENE_H, SCENE_W, SECTORS, region_map
from ..hal.pixels import read_ppm
from ..models import Action, BeanCard, BedReport, BrewObservation, FramePacket, TasteNote
from . import MODELS, Answer, Provider, ProviderError, parse

SAMPLES = 24  # pixels per region
_CN = {c: i for i, c in enumerate("零一二三四五六七八九")} | {"两": 2, "〇": 0}
_NUM = r"(\d+(?:\.\d+)?|[零〇一二两三四五六七八九十百]+)"
_CHANGE = r"(?:改|调|换|设|变|切|adjust|change|set|switch)"
_QUESTION = re.compile(r"[?？吗呢]|怎么|为什么|多少|什么|是不是|能不能|可以.*了|how|why|what|when|should|is it", re.I)
_TASTES = (("sour_weak", r"酸|寡|淡|水感|sour|weak|thin"), ("bitter_astringent", r"苦|涩|焦|bitter|astringent|harsh"),
           ("balanced", r"平衡|刚好|好喝|甜|均衡|balanced|sweet|good"))
_SENSES = (("aroma", r"花香|香气|香"), ("acidity", r"酸"), ("sweetness", r"甜"), ("body", r"厚|醇"), ("aftertaste", r"余韵|回甘"))


def number(text: str) -> float:
    """Arabic digits or spoken Chinese up to 999, e.g. 二百四十 and 两百四."""
    if text[0].isdigit():
        return float(text)
    total = digit = 0
    unit = 0
    for char in text:
        if char in _CN:
            digit = _CN[char]
        else:
            unit = 100 if char == "百" else 10
            total, digit = total + (digit or 1) * unit, 0
    return float(total + digit * (10 if unit == 100 and text[-2:-1] == "百" else 1))


class OfflineProvider(Provider):
    name = "offline"
    models = {role: "offline-rules" for role in ("ocr", "vision", "bed", "omni", "router")}
    # Simulated. OCR and vision follow a community measurement of MAP from a real PineaCAM; the rest are guesses.
    latency_ms = {"ocr": 1050, "vision": 950, "bed": 1500, "omni": 1500, "router": 1000}

    def credit(self, role: str) -> str:
        return f"离线代 {MODELS[role]}"  # never pass the rules off as the model they stand in for

    def scan_bean(self, frame: FramePacket) -> BeanCard:
        """Field extraction only: the glyphs were never recognised, the transcript came with the frame."""
        return parse.bean_text(frame.text) if frame.text else BeanCard()

    def observe(self, frame: FramePacket, context: dict) -> BrewObservation:
        return parse.observation(json.dumps(look(frame, bool(context.get("bloom")))))

    def review_bed(self, frame: FramePacket, context: dict) -> BedReport:
        return parse.bed_report(json.dumps(look_at_bed(frame), ensure_ascii=False))

    def answer(self, question: str, frame: FramePacket | None, context: dict, audio: Iterable[bytes] | None = None) -> Answer:
        if audio is not None:
            raise ProviderError("离线规则听不懂录音")
        seen = self.observe(frame, context) if frame else BrewObservation()
        return Answer(_reply(question, seen if seen.confidence >= 0.6 else None, context), question)

    def route(self, text: str, context: dict) -> Action:
        for name, pattern in (("set_water", rf"{_CHANGE}.*?{_NUM}\s*(?:克|g|毫升|ml)|水量?{_CHANGE}\D*?{_NUM}"),
                              ("set_stages", rf"{_CHANGE}\D*?{_NUM}\s*(?:段|-?\s*stage)"), ("set_temp", rf"水温\D*?{_CHANGE}\D*?{_NUM}"),
                              ("set_dose", rf"粉量?\D*?{_CHANGE}\D*?{_NUM}")):
            found = re.search(pattern, text, re.I)
            if found and (name != "set_water" or not re.search(r"粉|水温|temp|dose", text, re.I)):
                return Action(name, number(next(filter(None, found.groups()))))
        if not _QUESTION.search(text):
            if context.get("phase") == "POST_BREW_REVIEW" and any(re.search(words, text, re.I) for _, words in _TASTES):
                return Action("taste")
            for name, words in (("cancel", r"取消|算了|重来|cancel"), ("next", r"下一步|完成|好了|继续|next|done"), ("start", r"开始|start")):
                if re.search(words, text, re.I):
                    return Action(name)
        return Action("ask")

    def taste(self, text: str) -> TasteNote:
        kept = re.sub(r"(?:不太|不怎么|没有|没什么|不|没|no|not)\s*(?:酸|苦|涩|淡|焦|bitter|sour)", "", text, flags=re.I)
        hits = [verdict for verdict, words in _TASTES if re.search(words, kept, re.I)]
        flaws = [h for h in hits if h != "balanced"]
        verdict = flaws[0] if len(flaws) == 1 else "" if flaws else hits[0] if hits else ""
        strong, weak = r"(?:很|非常|特别|太)\S{0,2}", r"(?:有点|微微?|一点|略)\S{0,2}"
        senses = {sense: 5 if re.search(strong + f"(?:{words})", kept) else 3 if re.search(weak + f"(?:{words})", kept) else 4
                  for sense, words in _SENSES if re.search(words, kept)}
        return parse.taste(json.dumps({"taste": verdict, "sensory": senses}), text)

    def speak(self, text: str, mood: str = "") -> bytes:
        raise ProviderError("离线没有语音合成")  # the speaker then uses its own fallback


def _reply(question: str, seen: BrewObservation | None, ctx: dict) -> str:
    def asks(words: str) -> bool:
        return re.search(words, question, re.I) is not None

    left = max(0, round(ctx.get("target_g", 0) - ctx.get("weight_g", 0)))
    if ctx.get("next_cup") and asks(r"下杯|下一杯|下次|怎么改|next cup"):
        return ctx["next_cup"]
    if asks(r"液面|水位|太高|level"):
        return {None: "画面看不清，先别急着加水。", "high": "偏高了，停一停再注。", "low": "偏低，可以接着注。", "ok": "液面正常，照这个节奏走。"}[seen and seen.slurry]
    if asks(r"鼓|冒泡|新鲜|bloom"):
        return {"active": "鼓泡很足，豆子新鲜。", "weak": "鼓泡弱，豆子偏陈，到点就注。", "dry_patch": "还有干粉，轻轻补湿。"}.get(
            seen.bloom if seen else "", "现在看不出鼓泡。")
    if asks(r"快|慢|水流|流速|flow"):
        flow = ctx.get("flow_gps", 0.0)
        return f"每秒{flow:.1f}克，" + ("快了，放细点。" if flow > 6 else "偏细，放开点。" if 0.5 < flow < 3 else "很稳。" if flow >= 3 else "没在注水。")
    if asks(r"下一段|什么时候|能注|可以注|等多久|when|next"):
        if ctx.get("state") in ("rest", "hold"):
            return f"再等{ctx.get('wait_s', 0):.0f}秒，注到{ctx.get('target_g', 0):.0f}克。"
        return "水注完了，等滴滤。" if ctx.get("state") == "drain" else f"现在就注，到 {ctx.get('target_g', 0):.0f} 克。"
    if asks(r"多少|几克|注到|how much|how many"):
        return f"注到{ctx.get('target_g', 0):.0f}克，还差{left}克。"
    return "需联网才能答，先按节奏走。"


# --- colour analysis ---------------------------------------------------------------------------

@lru_cache(1)
def _offsets() -> list[list[int]]:
    """Up to SAMPLES pixel positions for each of the 64 regions."""
    found: list[list[int]] = [[] for _ in range(RINGS * SECTORS)]
    for i, value in enumerate(region_map()):
        found[value >> 2].append(i * 3)
    return [spots[::max(1, len(spots) // SAMPLES)][:SAMPLES] for spots in found]


def _luma(c: tuple[float, float, float]) -> float:
    return 0.3 * c[0] + 0.6 * c[1] + 0.1 * c[2]


def _survey(frame: FramePacket) -> dict | None:
    """Mean colour and grain per region with light and fog removed, or None if this is not our scene."""
    if frame.mime != "image/x-portable-pixmap":
        return None
    raster = read_ppm(frame.data)
    if (raster.width, raster.height) != (SCENE_W, SCENE_H):
        return None
    px, colors, grains = raster.px, [], []
    for spots in _offsets():
        color = tuple(mean(px[i + c] for i in spots) for c in range(3))
        colors.append(color)
        grains.append(mean(abs(px[i + 1] - color[1]) for i in spots))
    lumas = [_luma(c) for c in colors]
    light = max(sorted(lumas)[-6] / 227, 0.01)  # paper is the brightest large area
    counter = min(lumas[-SECTORS:]) / light
    fog = min(0.95, max(0.0, (counter - 78) / 150))
    keep = max(1 - fog, 0.05)
    clean = [tuple((v / light - haze * fog) / keep for v, haze in zip(c, FOG)) for c in colors]
    return {"light": light, "fog": fog, "colors": clean, "grains": [g / light / keep for g in grains]}


def _is_metal(color: tuple[float, float, float]) -> bool:
    return max(color) - min(color) < 24 and 95 < _luma(color) < 150


def look(frame: FramePacket, bloom: bool) -> dict:
    """One live frame to MiniCPM-V's answer format."""
    survey = _survey(frame)
    if survey is None:
        return {"view": "clear", "confidence": 0.0, "note": "离线规则看不懂真实照片"}
    if survey["light"] < 0.2:
        return {"view": "dark", "confidence": 0.9}
    inner = range((RINGS - 1) * SECTORS)
    colors, grains = survey["colors"], survey["grains"]
    covered = mean(_is_metal(colors[i]) for i in inner)
    if covered > 0.3:
        return {"view": "blocked", "confidence": 0.9}
    if survey["fog"] > 0.45:
        return {"view": "steam", "confidence": 0.9}
    water = [i // SECTORS for i in inner if colors[i][2] >= colors[i][0] and _luma(colors[i]) > 180]
    wet = [i for i in inner if colors[i][0] - colors[i][2] > 25 and _luma(colors[i]) < 165 or _luma(colors[i]) < 60]
    edge = mean(max((i // SECTORS + 1 for i in wet if i % SECTORS == s), default=0) for s in range(SECTORS))
    dark = sum(_luma(colors[i]) < 45 for i in range(2 * SECTORS))
    grain = mean([grains[i] for i in wet] or [0.0])
    dry = sum(_luma(colors[i]) > 125 and grains[i] < 6 for i in wet if i // SECTORS + 1 < edge)
    return {
        "view": "clear",
        "pour": "none" if not water else "wall" if max(water) >= edge else "center" if max(water) <= 2 else "ring",
        "slurry": "high" if edge >= 5.5 else "low" if edge < 2.6 else "ok",
        "bloom": "none" if not bloom else "dry_patch" if dry >= 3 else "active" if grain > 13 else "weak",
        "channeling": "clear" if dark >= 12 else "suspected" if dark >= 6 else "none",
        "confidence": round(0.95 * (1 - survey["fog"]) ** 0.8 * (1 - covered), 2),
    }


def look_at_bed(frame: FramePacket) -> dict:
    survey = _survey(frame)
    if survey is None or survey["light"] < 0.2 or survey["fog"] > 0.45:
        return {"confidence": 0.0}
    colors, grains = survey["colors"], survey["grains"]
    inner = range((RINGS - 1) * SECTORS)
    if mean(_is_metal(colors[i]) for i in inner) > 0.3:
        return {"confidence": 0.0}
    dark = [i for i in inner if _luma(colors[i]) < 85]
    edges = [max((i // SECTORS + 1 for i in dark if i % SECTORS == s), default=0) for s in range(SECTORS)]
    ring2 = sorted(_luma(colors[i]) for i in range(2 * SECTORS, 3 * SECTORS))
    pit = mean(_luma(colors[i]) for i in range(SECTORS)) < ring2[SECTORS // 4] - 12  # a tilted bed bares part of ring 2
    rim = mean(grains[6 * SECTORS:7 * SECTORS])
    ring = range(2 * SECTORS, 3 * SECTORS)
    surface = mean(grains[i] for i in [i for i in ring if i in dark] or ring)  # bare paper is smooth, but it is not mud
    flatness = "crater" if pit else "tilted" if max(edges) - min(edges) >= 2 else "flat"
    fines = "clogged" if surface < 4 else "some" if surface < 7 else "none"
    wall = "high" if rim > 12 else "medium" if rim > 8 else "low"
    grind = "coarser" if fines == "clogged" else "same"
    fix = {"crater": "水柱放细，别只冲中心", "tilted": "绕圈走匀，粉床先拍平", "flat": "末段收在中心" if wall != "low" else ""}[flatness]
    return {"flatness": flatness, "wall": wall, "fines": fines, "grind": grind, "pour_fix": fix,
            "confidence": round(0.95 * (1 - survey["fog"]) ** 0.8, 2)}


assert CRATER[0] < 45  # `look` separates craters from slurry by this darkness
