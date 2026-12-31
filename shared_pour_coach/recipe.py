"""Pour plans: read shared-pour recipes, build defaults, apply bounded voice adjustments."""
from __future__ import annotations

import re
from dataclasses import replace

from .models import Recipe, Stage

DRAWDOWN_S = 30.0  # the last pour should end about this long before the target time
FLOW_GPS = 4.0
MAX_STAGES = 12
OVERSHOOT_G = 6.0  # landing this far past a target still belongs to that pour

_CLOCK = re.compile(r"(\d{1,2}):(\d{2})")
_RANGE = re.compile(r"第\s*(\d+)\s*(?:段)?\s*(?:至|到|-|–|~)\s*第?\s*(\d+)\s*段")
_TOTAL = re.compile(r"(?:累计|至|到|to)\s*(?:累计)?\s*约?\s*(\d+(?:\.\d+)?)\s*(?:克|g)(?!\s*/?\s*(?:s|秒))", re.I)
_FLOW = re.compile(r"每秒[^\d]{0,4}(\d+(?:\.\d+)?)\s*(?:克|g)|(\d+(?:\.\d+)?)\s*(?:克|g)\s*/\s*(?:s|秒)", re.I)
_PAUSE = re.compile(r"(?:停顿|停留|等待|闷蒸|静置)[^\d，。；]{0,8}(\d+)\s*(?:秒|s)", re.I)


def label(i: int, n: int) -> str:
    return "闷蒸" if i == 0 and n > 1 else f"第 {i + 1} 段"


def _build(points: list[tuple[float | None, float, float]], total_s: float) -> tuple[Stage, ...]:
    """Turn (start or None, cumulative target, flow) into stages, spreading unknown starts evenly."""
    starts = [p[0] for p in points] + [total_s - DRAWDOWN_S]
    starts[0] = starts[0] or 0.0
    for i in range(1, len(points)):
        if starts[i] is None:
            nxt = next(j for j in range(i, len(starts)) if starts[j] is not None)
            starts[i] = starts[i - 1] + (starts[nxt] - starts[i - 1]) / (nxt - i + 1)
    out, prev = [], 0.0
    for i, (_, target, flow) in enumerate(points):
        if target <= prev or (i and starts[i] <= starts[i - 1]):
            raise ValueError("stage times and targets must increase")
        out.append(Stage(round(starts[i], 1), round(target, 1), round((target - prev) / flow, 1), label(i, len(points))))
        prev = target
    return tuple(out)


def parse_steps(steps: list[str], total_s: float) -> tuple[Stage, ...]:
    """Read upstream's prose steps, including ranges such as 第 2 至第 4 段…至累计 114 克."""
    points: list[tuple[float | None, float, float]] = []
    resume_s = None
    for step in steps:
        grams = _TOTAL.findall(step)
        if not grams:
            continue
        target, prev = float(grams[-1]), points[-1][1] if points else 0.0
        span = _RANGE.search(step)
        count = int(span[2]) - int(span[1]) + 1 if span else 1
        if not 1 <= count <= MAX_STAGES:
            raise ValueError("bad stage range")
        clock = _CLOCK.search(step)
        start = int(clock[1]) * 60.0 + int(clock[2]) if clock else resume_s
        flow_m = _FLOW.search(step)
        flow = min(10.0, max(1.0, float(flow_m[1] or flow_m[2]))) if flow_m else FLOW_GPS
        for k in range(1, count + 1):
            points.append((start if k == 1 else None, prev + (target - prev) * k / count, flow))
        pause = _PAUSE.search(step)
        begin = 0.0 if len(points) == 1 else start
        resume_s = begin + (target - prev) / flow + float(pause[1]) if pause and count == 1 and begin is not None else None
    if not 1 <= len(points) <= MAX_STAGES:
        raise ValueError("no usable pour steps")
    return _build(points, total_s)


def plan(dose_g: float, water_g: float, count: int = 3, total_s: float = 150.0) -> tuple[Stage, ...]:
    """Default plan: a 2.5x bloom for 30 s, then equal pours."""
    if count == 1:
        return _build([(0.0, water_g, FLOW_GPS)], total_s)
    bloom = min(max(2.5 * dose_g, 25.0), 45.0, water_g / 3)
    step = (water_g - bloom) / (count - 1)
    return _build([(0.0, bloom, FLOW_GPS), (30.0, bloom + step, FLOW_GPS)]
                  + [(None, bloom + step * k, FLOW_GPS) for k in range(2, count)], total_s)


def default_recipe(dose_g: float = 15.0, ratio: float = 16.0, process: str = "") -> Recipe:
    """For beans without a recipe of their own. Natural and anaerobic lots get cooler water, the usual bar rule against ferment notes."""
    water = round(dose_g * ratio)
    return Recipe(dose_g, water, plan(dose_g, water), 150.0, "90°C" if re.search("日晒|厌氧", process) else "92°C")


def _seconds(text: str) -> float | None:
    marks = [int(m) * 60 + int(s) for m, s in _CLOCK.findall(text)]
    return sum(marks) / len(marks) if marks else None


def from_status(raw: dict | None) -> Recipe | None:
    """Build a Recipe from `active_bean.recipe`; unusable steps fall back to the default plan."""
    try:
        dose, water = float(raw["dose_g"]), float(raw["water_g"])
    except (TypeError, KeyError, ValueError):
        return None
    if not (5 <= dose <= 45 and 60 <= water <= 1000 and 8 <= water / dose <= 25):
        return None
    total = _seconds(str(raw.get("target_time") or "")) or 150.0
    total = min(max(total, 90.0), 420.0)
    steps = raw.get("steps")
    try:
        stages = parse_steps([str(s) for s in steps], total) if isinstance(steps, list) else ()
        if not stages or abs(stages[-1].target_g - water) > 0.05 * water:
            raise ValueError("steps do not add up to the recipe water")
    except ValueError:
        stages = plan(dose, water, 3, total)
    return Recipe(dose, water, stages, total, str(raw.get("temp_c") or "92°C")[:12],
                  str(raw.get("grind") or "中细")[:40], str(raw.get("tip") or "")[:120])


def with_dose(recipe: Recipe, dose_g: float) -> Recipe:
    """Keep the ratio and the timing, scale the water to what was actually weighed."""
    k = dose_g / recipe.dose_g
    stages = tuple(replace(s, target_g=round(s.target_g * k, 1), pour_s=round(s.pour_s * k, 1)) for s in recipe.stages)
    return replace(recipe, dose_g=dose_g, water_g=round(recipe.water_g * k, 1), stages=stages)


def _validate_stages(stages: tuple[Stage, ...]) -> None:
    if not stages:
        raise ValueError("当前配方暂时改不了")
    prev_target, prev_start = 0.0, 0.0
    for i, s in enumerate(stages):
        if s.target_g <= prev_target or s.pour_s <= 0 or s.start_s < (prev_start if i else 0.0):
            raise ValueError("当前配方暂时改不了")
        prev_target, prev_start = s.target_g, s.start_s


def adjust(recipe: Recipe, name: str, value: float | None, poured_g: float = 0.0, elapsed_s: float = 0.0) -> Recipe:
    """Apply one routed voice command. Raises ValueError with a sentence the coach can say."""
    limits = {"set_water": (60, 800, "水量"), "set_stages": (1, MAX_STAGES, "段数"),
              "set_temp": (80, 100, "水温"), "set_dose": (5, 45, "粉量")}
    if name not in limits:
        raise ValueError("这个参数暂时改不了")
    lo, hi, noun = limits[name]
    if value is None or not lo <= value <= hi:
        raise ValueError(f"{noun}要在 {lo} 到 {hi} 之间")
    if name == "set_temp":
        updated = replace(recipe, temp_c=f"{value:g}°C")
        _validate_stages(updated.stages)
        return updated
    if name == "set_dose":
        if poured_g > 5:
            raise ValueError("已经开始注水，粉量不能再改")
        updated = with_dose(recipe, value)
        _validate_stages(updated.stages)
        return updated
    base = poured_g if poured_g > OVERSHOOT_G else 0.0
    done = sum(s.target_g <= poured_g + 2 for s in recipe.stages) if base else 0
    if name == "set_water":
        floor_g = max(base, recipe.stages[done - 1].target_g if done else 0.0)
        if value <= floor_g:
            raise ValueError(f"已经注了 {floor_g:.0f} 克，不能改少")
        planned_end = recipe.stages[-1].target_g if recipe.stages else recipe.water_g
        if done == len(recipe.stages) or planned_end <= base:
            raise ValueError("水已经注完了，下一杯再改")
        k = (value - base) / (planned_end - base)
        left = tuple(replace(s, target_g=round(base + (s.target_g - base) * k, 1), pour_s=round(s.pour_s * k, 1))
                     for s in recipe.stages[done:])
        updated = replace(recipe, water_g=float(value), stages=recipe.stages[:done] + left)
        _validate_stages(updated.stages)
        return updated
    count = int(value)
    if not base:
        updated = replace(recipe, stages=plan(recipe.dose_g, recipe.water_g, count, recipe.total_s))
        _validate_stages(updated.stages)
        return updated
    if poured_g > (recipe.stages[done - 1].target_g if done else 0) + OVERSHOOT_G and done < len(recipe.stages):
        done += 1  # the pour in progress keeps its target
    rest = count - done
    if done == 0 or done == len(recipe.stages) or rest < 1:
        raise ValueError(f"已到第{done}段，改不成 {count} 段")
    kept, first = recipe.stages[:done], recipe.stages[done].start_s
    remaining_g = recipe.stages[-1].target_g - kept[-1].target_g
    step = remaining_g / rest
    if remaining_g <= 0 or round(step / FLOW_GPS, 1) <= 0:
        raise ValueError(f"剩余水量不够，改不成 {count} 段")
    gap = max((recipe.total_s - DRAWDOWN_S - first) / rest, 12.0)
    tail = tuple(Stage(round(first + gap * k, 1), round(kept[-1].target_g + step * (k + 1), 1), round(step / FLOW_GPS, 1),
                       label(done + k, count)) for k in range(rest))
    updated = replace(recipe, stages=kept + tail)
    _validate_stages(updated.stages)
    return updated
