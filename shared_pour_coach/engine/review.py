"""After the brew: 3-axis score with reasons, and one thing to change next time.

These are transparent rules, not the AI score the shared-pour web app shows for a brew.
"""
from __future__ import annotations

from dataclasses import dataclass
from statistics import mean, pstdev

from ..models import BedReport, Recipe, TasteNote
from .fusion import POURING_GPS


@dataclass(frozen=True)
class Pour:
    start_s: float
    end_s: float
    grams: float
    mean_gps: float
    fast_share: float  # part of the pour above 8 g/s
    wobble: float  # standard deviation / mean of the flow


def pours(points: list[tuple[int, int, int]]) -> list[Pour]:
    """Split the trace like shared-pour does: at least 0.9 g/s, gaps under 2.5 s joined, 8 g and 1 s minimum."""
    spans: list[list[int]] = []
    for i, (t, _, flow) in enumerate(points):
        if flow / 100 < POURING_GPS:
            continue
        if spans and t - points[spans[-1][1]][0] < 2500:
            spans[-1][1] = i
        else:
            spans.append([i, i])
    out = []
    for a, b in spans:
        seconds, grams = (points[b][0] - points[a][0]) / 1000, (points[b][1] - points[a][1]) / 100
        if grams < 8 or seconds < 1:
            continue
        flows = [p[2] / 100 for p in points[a:b + 1] if p[2] >= POURING_GPS * 100]
        out.append(Pour(points[a][0] / 1000, points[b][0] / 1000, grams, grams / seconds,
                        sum(f > 8 for f in flows) / len(flows), pstdev(flows) / mean(flows)))
    return out


@dataclass(frozen=True)
class Score:
    bloom: int
    flow: int
    finish: int
    reasons: tuple[str, ...]


def score(recipe: Recipe, trace: list[Pour], water_g: float, end_s: float, bed: BedReport | None, seen: set[str]) -> Score:
    """Each axis starts at 5 and loses points for a stated reason. `seen` holds confirmed visual issues."""
    marks, reasons = {"闷蒸": 5, "稳流": 5, "收尾": 5}, []

    def lose(axis: str, points: int, why: str) -> None:
        marks[axis] = max(1, marks[axis] - points)
        reasons.append(f"{axis} -{points}：{why}")

    if not trace:
        return Score(1, 1, 1, ("没有记录到有效注水",))
    first = trace[0]
    if len(recipe.stages) != 1:
        bloom_target = recipe.stages[0].target_g if recipe.stages else 0.0
        if bloom_target > 0:
            bloom_miss = abs(first.grams - bloom_target) / bloom_target
            if bloom_miss > 0.2:
                lose("闷蒸", 1 if bloom_miss <= 0.4 else 2, f"闷蒸水量 {first.grams:.0f} 克，计划 {bloom_target:.0f} 克")
        elif recipe.dose_g > 0:
            ratio = first.grams / recipe.dose_g
            if not 1.6 <= ratio <= 3.3:
                lose("闷蒸", 1 if 1.3 <= ratio <= 4 else 2, f"闷蒸水是粉量的 {ratio:.1f} 倍")
    if len(trace) > 1 and len(recipe.stages) > 1:
        rest, planned = trace[1].start_s - first.end_s, recipe.stages[1].start_s - recipe.stages[0].pour_s
        if abs(rest - planned) > 8:
            lose("闷蒸", 1 if abs(rest - planned) <= 15 else 2, f"闷蒸停了 {rest:.0f} 秒，计划 {planned:.0f} 秒")
    if "bloom_dry" in seen:
        lose("闷蒸", 1, "有干粉")
    weight = sum(p.grams for p in trace)
    flow = sum(p.mean_gps * p.grams for p in trace) / weight
    if not 3 <= flow <= 6:
        lose("稳流", 1 if 2 <= flow <= 7.5 else 2, f"平均流速 {flow:.1f} g/s")
    if sum(p.fast_share * p.grams for p in trace) / weight > 0.05:
        lose("稳流", 1, "有几段超过 8 g/s")
    if sum(p.wobble * p.grams for p in trace) / weight > 0.45:
        lose("稳流", 1, "水流忽大忽小")
    for issue, why in (("wall_pour", "水冲到滤纸"), ("channeling", "粉床冲出坑")):
        if issue in seen:
            lose("稳流", 1, why)
    miss = abs(water_g - recipe.water_g) / recipe.water_g
    if miss > 0.05:
        lose("收尾", 1 if miss <= 0.1 else 2, f"总水量 {water_g:.0f} 克，计划 {recipe.water_g:.0f} 克")
    drift = (end_s - recipe.total_s) / recipe.total_s
    if abs(drift) > 0.15:
        lose("收尾", 1 if abs(drift) <= 0.3 else 2, f"用时 {end_s:.0f} 秒，计划 {recipe.total_s:.0f} 秒")
    if bed and bed.fines == "clogged":
        lose("收尾", 2, "细粉堵塞")
    if bed and bed.flatness in ("tilted", "crater"):
        lose("收尾", 1, "粉床不平")
    if bed and bed.wall == "high":
        lose("收尾", 1, "挂壁多")
    return Score(marks["闷蒸"], marks["稳流"], marks["收尾"], tuple(reasons))


def next_cup(recipe: Recipe, end_s: float, bed: BedReport | None, taste: TasteNote | None, seen: set[str], result: Score) -> str:
    """At most one grind change and one pouring change: more than that and nobody learns what helped."""
    verdict = taste.verdict if taste else ""
    drift = (end_s - recipe.total_s) / recipe.total_s
    clogged = bool(bed) and (bed.fines == "clogged" or bed.grind == "coarser")
    grind = ""
    if verdict == "sour_weak":
        grind = "水温加 1 度，研磨先别动" if clogged or drift > 0.15 else "研磨细半格"
    elif verdict == "bitter_astringent" or clogged:
        grind = "研磨粗半格"
    elif not verdict and abs(drift) > 0.15:
        grind = "研磨粗半格" if drift > 0 else "研磨细半格"
    pour = ""
    if "wall_pour" in seen or (bed and bed.wall == "high"):
        pour = "水流收在中心"
    elif "channeling" in seen or (bed and bed.flatness == "crater"):
        pour = "水流放细绕小圈"
    elif bed and bed.flatness == "tilted":
        pour = "先拍平粉床再注水"
    elif bed and bed.pour_fix:
        pour = bed.pour_fix
    elif "bloom_dry" in seen:
        pour = "闷蒸先把粉浇透"
    elif result.flow <= 3:
        pour = "全程稳在每秒 4 克"
    if not grind and not pour:
        return "这杯很稳，照着再来一次"
    combined = "下杯" + "，".join(filter(None, (grind, pour)))
    if len(combined) <= 16:
        return combined
    primary = grind or pour
    if len(primary) > 14:
        cut = max((i for i, ch in enumerate(primary[:14]) if ch in "，。；、 "), default=-1)
        primary = primary[:cut] if cut > 0 else primary[:14]
    return "下杯" + primary
