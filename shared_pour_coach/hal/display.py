"""640x480 HUD for the 2.4-inch panel (about 333 PPI, 49 x 37 mm).

The panel is read from arm's length with wet hands, so each screen has one big fact, 24 px is the
smallest type, and the strip along the bottom is the coaching banner. `layout()` returns a display list that
every backend draws: stdlib raster (PPM/PNG), SVG, HTML, and Pillow with a real font when installed.
"""
from __future__ import annotations

import base64
import html
import os
from collections.abc import Callable
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path

from ..models import TASTE_WORDS, BeanCard, BedReport, FramePacket, Phase, Recipe
from .pixels import Raster, read_ppm, rgb, text_width

WIDTH, HEIGHT = 640, 480
PAPER, CARD, LINE, SAGE = "#f3f1e9", "#fffef9", "#dbddd2", "#5c7a58"
INK, OLIVE, MUTED = "#292e25", "#4a5144", "#62665a"
GREEN, AMBER, RED, WHITE = "#385b43", "#9e5c16", "#a1462e", "#fffef9"
BANNER = {"info": (GREEN, WHITE), "warn": (AMBER, WHITE), "stop": (RED, WHITE)}
BANNER_Y = 348
FLOW_BAND = (3.0, 6.0)  # g/s that keeps the bed undisturbed
FLOW_MAX = 10.0

FONTS = ("/maixapp/share/font/SourceHanSansCN-Regular.otf", "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
         "/System/Library/Fonts/PingFang.ttc", "/System/Library/Fonts/Hiragino Sans GB.ttc")


@dataclass(frozen=True)
class Box:
    x: int
    y: int
    w: int
    h: int
    color: str
    radius: int = 0


@dataclass(frozen=True)
class Label:
    x: int  # left, centre or right edge, depending on anchor
    y: int  # top of a `size` px tall line
    text: str
    size: int
    color: str = INK
    anchor: str = "start"  # start | middle | end
    bold: bool = False


@dataclass(frozen=True)
class Picture:
    x: int
    y: int
    w: int
    h: int
    raster: Raster


@dataclass(frozen=True)
class TouchButton:
    """Drawn and hit-tested from this one record, so what a finger sees is what a finger gets."""

    action: str  # what `CoachEngine.on_touch` understands, or "listen"
    text: str
    x: int
    y: int
    w: int
    h: int


Op = Box | Label | Picture
Measure = Callable[[str, int, bool], float]

_WIDE_LATIN = frozenset("MWmw@%")
_UPPER_LATIN = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZ&")


@dataclass(frozen=True)
class HudView:
    """Everything the screen may show; the engine fills in what the current phase needs."""

    phase: Phase
    banner: str = ""
    level: str = "info"
    status: str = ""
    bean: BeanCard | None = None
    recipe: Recipe | None = None
    weight_g: float | None = None
    flow_gps: float = 0.0
    timer_s: float = 0.0
    stage: int = 0
    state: str = "pour"  # pour | rest | hold | drain
    wait_s: float = 0.0  # seconds until the next pour
    lock: float = 0.0  # dose-lock progress, 0..1
    dose_g: float | None = None
    photo: FramePacket | None = None
    scores: tuple[int, int, int] | None = None
    bed: BedReport | None = None
    buttons: tuple[TouchButton, ...] = ()
    taste: str = ""  # the verdict given for this cup, which lights its button
    history: str = ""  # what the last cup of this bean taught
    eye: str = ""  # what the camera is doing for this brew, in 4 or 5 characters
    eye_level: str = "off"  # ok | act | off
    credit: str = ""  # which model decided something, and what


# --- touch -------------------------------------------------------------------------------------

# 13 px are one millimetre here. A wet finger misses by a few, so a button also answers to touches this far outside its edge.
SLACK_X, SLACK_Y = 24, 12


def _row(actions: list[tuple[str, str]], x: int, y: int, w: int, h: int, gap: int = 16) -> tuple[TouchButton, ...]:
    each = (w - gap * (len(actions) - 1)) // len(actions)
    return tuple(TouchButton(action, text, x + i * (each + gap), y, each, h) for i, (action, text) in enumerate(actions))


def touch_buttons(phase: Phase, *, can_scan: bool = True, can_listen: bool = False) -> tuple[TouchButton, ...]:
    """What can be pressed in this phase. None while water runs: a splash must not steer a brew."""
    if phase is Phase.IDLE:
        return _row([("start", "开始"), *[("scan", "扫豆袋")] * can_scan, *[("listen", "问教练")] * can_listen], 24, 268, 592, 68)
    if phase is Phase.BEAN_SCAN:
        return _row([("scan", "重扫"), ("start", "开始")], 392, 268, 224, 68)
    if phase is Phase.PREP_DOSE:
        return _row([*[("scan", "重扫")] * can_scan, ("start", "开始")], 384, 144, 232, 60)
    if phase is Phase.POST_BREW_REVIEW:
        return _row([(f"taste:{verdict}", word) for verdict, word in TASTE_WORDS.items()], 24, 150, 592, 126)
    return ()


def button_at(buttons: tuple[TouchButton, ...], x: int, y: int) -> TouchButton | None:
    """The nearest button whose edge is within reach."""
    near = [b for b in buttons if b.x - SLACK_X <= x < b.x + b.w + SLACK_X and b.y - SLACK_Y <= y < b.y + b.h + SLACK_Y]
    return min(near, key=lambda b: abs(2 * x - 2 * b.x - b.w), default=None)


# --- layout ------------------------------------------------------------------------------------

def clock(seconds: float) -> str:
    return f"{int(seconds) // 60}:{int(seconds) % 60:02d}"


def _stroke_width(size: int, bold: bool) -> int:
    return max(1, size // 48) if bold else 0


def stdlib_measure(text: str, size: int, bold: bool = False) -> int:
    """Unifont width with exact CJK advances and a conservative margin for wide/uppercase Latin."""
    if not text:
        return 0
    extra = sum(6 if c in _WIDE_LATIN else 4 if c in _UPPER_LATIN else 0 for c in text)
    return text_width(text, size) + (extra * size + 15) // 16 + (2 * _stroke_width(size, True) if bold else 0)


def pillow_measure(font_path: str) -> Measure:
    """Measure rendered text width using Pillow's ImageFont.getbbox(), including bold stroke."""
    _typeface(font_path, 24)  # verify Pillow and the font file are usable now

    def measure(text: str, size: int, bold: bool = False) -> int:
        if not text:
            return 0
        box = _typeface(font_path, size).getbbox(text, anchor="ls", stroke_width=_stroke_width(size, bold))
        return (box[2] - box[0]) if box else 0

    return measure


def default_measure() -> Measure:
    """Active backend text measurer: Pillow when a font is available, else the stdlib fallback."""
    font = find_font()
    if font:
        try:
            return pillow_measure(font)
        except (ImportError, OSError):
            pass
    return stdlib_measure


_CLOSING_PUNCT = frozenset("，。、！？；：)）”%】》」』]")


def wrap(text: str, width: int, size: int, lines: int, *, bold: bool = False, measure: Measure | None = None) -> list[str]:
    """Break at a useful space or comma, pull closing punctuation with its preceding char; "…" marks lost text."""
    measure = measure or default_measure()
    out: list[str] = []
    line = ""
    for index, char in enumerate(text):
        if not line and char == " " and out:
            continue
        if line and measure(line + char, size, bold) > width:
            if char == " ":
                out.append(line)
                line = ""
                continue
            soft = max(line.rfind(" "), line.rfind("，")) + 1
            remaining = lines - len(out) - 1
            tail = line[soft:] + char
            if (soft > 0 and tail[0] not in _CLOSING_PUNCT and measure(tail, size, bold) <= width
                    and (measure(line[:soft], size, bold) >= width / 2
                         or (remaining > 0 and measure((line[soft:] + text[index:]).strip(), size, bold) <= width * remaining))):
                cut = soft
            elif char in _CLOSING_PUNCT:
                cut = len(line) - 1
                while cut > 1 and line[cut] in _CLOSING_PUNCT:
                    cut -= 1
                if cut == 0 or line[cut] in _CLOSING_PUNCT or line[cut] == " " or measure(line[cut:] + char, size, bold) > width:
                    cut = len(line)
            else:
                cut = len(line)
            out.append(line[:cut])
            line = line[cut:]
        line += char
    out.append(line)
    if len(out) > lines:
        out = out[:lines]
        while out[-1] and measure(out[-1].rstrip() + "…", size, bold) > width:
            out[-1] = out[-1][:-1]
        out[-1] = out[-1].rstrip() + "…"
    return [s.strip() for s in out]


HERO_SIZES = (128, 96, 80, 64, 48)
MIN_FONT_SIZE = 24


def fit_number(
    text: str,
    width: int,
    sizes: tuple[int, ...] = HERO_SIZES,
    *,
    bold: bool = True,
    measure: Measure | None = None,
    min_size: int = MIN_FONT_SIZE,
) -> tuple[str, int]:
    """Select the largest font size that fits `text` within `width` without ellipsis truncation."""
    measure = measure or default_measure()
    for size in sizes:
        if measure(text, size, bold) <= width:
            return text, max(min_size, size)
    size = max(min_size, sizes[-1])
    while size > min_size:
        size = max(min_size, size - 8)
        if measure(text, size, bold) <= width:
            return text, size
    return text, min_size


def fit(text: str, width: int, sizes: tuple[int, ...], *, bold: bool = False, measure: Measure | None = None) -> tuple[str, int]:
    measure = measure or default_measure()
    for size in sizes:
        if measure(text, size, bold) <= width:
            return text, size
    size = sizes[-1]
    cut = len(text)
    while cut and measure(text[:cut].rstrip() + "…", size, bold) > width:
        cut -= 1
    return text[:cut].rstrip() + "…", size


def _header(title: str, right: str) -> list[Op]:
    return [Label(24, 12, title, 48, INK, bold=True), Label(616, 20, right, 32, MUTED, "end")]


def _banner(view: HudView, measure: Measure) -> list[Op]:
    fill, ink = BANNER[view.level]
    ops: list[Op] = [Box(0, BANNER_Y, WIDTH, HEIGHT - BANNER_Y, fill)]
    size = next((s for s in (64, 48) if measure(view.banner, s, True) <= 592), 48)
    lines = wrap(view.banner, 592, size, 2, bold=True, measure=measure)
    top = BANNER_Y + (HEIGHT - BANNER_Y - len(lines) * (size + 8) + 8) // 2
    return ops + [Label(320, top + i * (size + 8), line, size, ink, "middle", True) for i, line in enumerate(lines)]


def _button(button: TouchButton, on: bool) -> list[Op]:
    """Filled when it is the main thing to press or the choice already made, outlined otherwise."""
    b, size = button, 48 if button.h > 100 else 32
    middle = b.x + b.w // 2, b.y + (b.h - size) // 2
    if on:
        return [Box(b.x, b.y, b.w, b.h, GREEN, 16), Label(*middle, b.text, size, WHITE, "middle", True)]
    return [Box(b.x, b.y, b.w, b.h, OLIVE, 16), Box(b.x + 3, b.y + 3, b.w - 6, b.h - 6, CARD, 13), Label(*middle, b.text, size, INK, "middle", True)]


def _credit(view: HudView, x: int, y: int, width: int, measure: Measure) -> list[Op]:
    return [Label(x, y, *fit(view.credit, width, (24,), measure=measure), MUTED)] if view.credit else []


def recipe_line(recipe: Recipe) -> str:
    return f"{recipe.dose_g:g} g · {recipe.water_g:g} g · 1:{recipe.ratio:.3g} · {recipe.temp_c}"


def _idle(view: HudView, measure: Measure) -> list[Op]:
    bean = view.bean or BeanCard(name="还没选豆子")
    name = wrap(bean.name, 544, 48, 2, bold=True, measure=measure)
    ops = _header("分杯教练", view.status) + [Box(24, 68, 592, 188, CARD, 20)]
    ops += [Label(48, 76 + 52 * i, line, 48, INK, bold=True) for i, line in enumerate(name)]
    y = 76 + 52 * len(name)
    # The last cup's lesson takes the place of the freshness label: it is the line that changes what the hands do next.
    for text, size, color in ((" · ".join(filter(None, (bean.origin, bean.process))), 32, OLIVE), (view.history or bean.freshness, 24, AMBER if view.history else MUTED)):
        if text and y + size <= 212:
            ops.append(Label(48, y, *fit(text, 544, (size, 24), measure=measure), color))
            y += size + 8
    if view.recipe:
        ops += [Box(48, 213, 544, 2, LINE), Label(48, 219, *fit(recipe_line(view.recipe), 544, (32, 24), measure=measure), GREEN)]
    return ops


def _bean_scan(view: HudView, measure: Measure) -> list[Op]:
    ops = _header("扫豆袋", view.status) + [Box(24, 72, 352, 224 if view.credit else 264, LINE, 12)]
    if view.photo and (raster := photo_raster(view.photo)):
        ops.append(Picture(24, 72, 352, 264, raster))
    if view.credit:  # read: nothing left to aim at
        ops += [Box(24, 296, 352, 40, CARD), *_credit(view, 36, 304, 328, measure)]
    else:
        for x, y in ((32, 80), (328, 80), (32, 288), (328, 288)):  # corner guides
            ops += [Box(x, y if y < 200 else y + 34, 40, 6, AMBER), Box(x if x < 200 else x + 34, y, 6, 40, AMBER)]
    bean, y = view.bean, 76
    if bean and bean.name:
        for line in wrap(bean.name, 224, 32, 3, bold=True, measure=measure):
            ops.append(Label(392, y, line, 32, INK, bold=True))
            y += 40
        for text in (bean.origin, bean.process, bean.roast_date and f"烘焙 {bean.roast_date[5:]}"):
            if text and y <= 230:
                ops.append(Label(392, y + 8, *fit(text, 224, (24,), measure=measure), OLIVE))
                y += 34
    return ops


def _prep_dose(view: HudView, measure: Measure) -> list[Op]:
    recipe, locked = view.recipe, view.dose_g is not None
    weight = view.dose_g if locked else max(view.weight_g or 0.0, 0.0)
    dose_text, dose_size = fit_number(f"{weight:.1f}", 280, bold=True, measure=measure)
    dose_y = 68 + round((128 - dose_size) * 0.86)
    ops = _header("称粉", view.status) + [
        Label(304, dose_y, dose_text, dose_size, GREEN if locked else INK, "end", True), Label(320, 136, "g", 48, MUTED),
        Box(24, 216, 592, 24, MUTED, 12), Box(25, 217, 590, 22, LINE, 11),
        Box(24, 216, max(24, round(592 * (1.0 if locked else view.lock))), 24, GREEN if locked else AMBER, 12)]
    if recipe:
        ops += [Label(616, 88, f"{recipe.water_g:g} g 水", 48, INK, "end"),
                Label(24, 270, *fit(f"1:{recipe.ratio:.3g} · {recipe.temp_c} · {len(recipe.stages)} 段 · {recipe.grind}", 592, (32, 24), measure=measure), OLIVE)]
    return ops + _credit(view, 24, 312, 592, measure)


EYE = Box(304, 12, 184, 48, GREEN, 12)  # between the stage and the clock, the only free place that is always in the picture
EYE_COLORS = {"ok": GREEN, "act": RED, "off": MUTED}


def _brewing(view: HudView, measure: Measure) -> list[Op]:
    recipe = view.recipe
    stages = recipe.stages
    stage = stages[min(view.stage, len(stages) - 1)]
    weight = max(view.weight_g or 0.0, 0.0)
    ops: list[Op] = [Label(24, 12, stage.label if stage.label == "闷蒸" else f"第 {view.stage + 1}/{len(stages)} 段", 48, INK, bold=True),
                     Label(616, 12, clock(view.timer_s), 48, INK, "end", True)]
    if view.eye:
        ops += [replace(EYE, color=EYE_COLORS[view.eye_level]), Label(EYE.x + EYE.w // 2, EYE.y + 8, view.eye, 32, WHITE, "middle", True)]
    if view.state == "rest":
        number, unit, note = f"{view.wait_s:.0f}", "秒后注水", f"到 {stage.target_g:.0f} g"
    elif view.state == "hold":
        number, unit, note = f"{weight:.0f}" if view.weight_g is not None else "--", "g", f"到 {stage.target_g:.0f} g"
    elif view.state == "drain":
        number, unit, note = f"{weight:.0f}", "g", "等滴滤"
    else:
        number, unit, note = f"{weight:.0f}" if view.weight_g is not None else "--", f"/ {stage.target_g:.0f} g", ""
    number_text, number_size = fit_number(number, 240, bold=True, measure=measure)
    number_y = 68 + round((128 - number_size) * 0.86)
    ops += [Label(264, number_y, number_text, number_size, INK, "end", True), Label(280, 136, unit, 48, MUTED)]  # the unit stays put while the digits change
    if note:
        ops.append(Label(616, 88, note, 32, OLIVE, "end"))
    if view.state == "hold":
        ops += [Box(504, 136, 112, 48, AMBER, 12), Label(560, 144, "暂停", 32, BANNER["warn"][1], "middle", True)]
    done = min(1.0, weight / recipe.water_g)
    fill_w = max(24, round(592 * done))
    ops += [Box(24, 212, 592, 24, MUTED, 12), Box(25, 213, 590, 22, LINE, 11), Box(24, 212, fill_w, 24, GREEN, 12)]
    for s in stages[:-1]:
        tick_x = 22 + round(592 * s.target_g / recipe.water_g)
        ops.append(Box(tick_x, 204, 4, 40, OLIVE))
        if tick_x + 2 <= 24 + fill_w:
            ops.append(Box(tick_x, 212, 4, 24, PAPER))
    flow = min(max(view.flow_gps, 0.0), FLOW_MAX)
    track_x, track_w = 120, 290
    low, high = (track_x + round(track_w * v / FLOW_MAX) for v in FLOW_BAND)
    fast = view.flow_gps > 8
    ops += [Label(24, 280, "水流", 32, OLIVE), Box(track_x, 286, track_w, 20, MUTED, 10), Box(track_x + 1, 287, track_w - 2, 18, LINE, 9),
            Box(low, 287, high - low, 18, SAGE),
            Box(track_x - 4 + round(track_w * flow / FLOW_MAX), 272, 8, 48, RED if fast else GREEN, 4),
            Label(550, 272, f"{max(view.flow_gps, 0.0):.1f}", 48, RED if fast else INK, "end", True), Label(562, 292, "g/s", 24, MUTED)]
    return ops + _credit(view, 24, 246, 592, measure)


WORDS = {"flat": "粉床平整", "tilted": "粉床偏斜", "crater": "粉床有坑", "low": "挂壁少", "medium": "挂壁中等",
         "high": "挂壁多", "none": "细粉正常", "some": "细粉偏多", "clogged": "细粉堵塞"}


def bed_line(bed: BedReport) -> str:
    return " · ".join(WORDS[v] for v in (bed.flatness, bed.wall, bed.fines) if v in WORDS)


def _review(view: HudView, measure: Measure) -> list[Op]:
    ops = _header("复盘", f"{max(view.weight_g or 0.0, 0.0):.0f} g · {clock(view.timer_s)}")
    for column, (name, score) in enumerate(zip(("闷蒸", "稳流", "收尾"), view.scores or (0, 0, 0))):  # above the button of the same width
        x = 24 + column * 202
        ops += [Label(x, 76, name, 32, INK), Label(x + 186, 66, str(score) if score else "–", 48, INK, "end", True)]
        color = {1: RED, 2: AMBER}.get(score, GREEN)
        for i in range(5):
            if i < score:
                ops.append(Box(x + i * 38, 118, 34, 18, color, 5))
            else:
                ops += [Box(x + i * 38, 118, 34, 18, MUTED, 5), Box(x + 1 + i * 38, 119, 32, 16, LINE, 4)]
    if view.bed and bed_line(view.bed):
        ops.append(Label(24, 290, *fit(bed_line(view.bed), 592, (32, 24), measure=measure), OLIVE))
    return ops + _credit(view, 24, 322, 592, measure)


def layout(view: HudView, *, measure: Measure | None = None) -> list[Op]:
    if view.phase is Phase.BREWING and view.recipe is None:
        raise ValueError("BREWING needs a recipe")
    measure = measure or default_measure()
    screen = {Phase.IDLE: _idle, Phase.BEAN_SCAN: _bean_scan, Phase.PREP_DOSE: _prep_dose, Phase.BREWING: _brewing,
              Phase.POST_BREW_REVIEW: _review}[view.phase]
    pressed = f"taste:{view.taste}" if view.phase is Phase.POST_BREW_REVIEW else "start"
    touch = [op for button in view.buttons for op in _button(button, button.action == pressed)]
    return [Box(0, 0, WIDTH, HEIGHT, PAPER)] + screen(view, measure) + touch + _banner(view, measure)


@lru_cache(2)  # the same picture stays the same object, so an unchanged screen compares equal
def photo_raster(photo: FramePacket) -> Raster | None:
    """Decode a preview. JPEG needs Pillow; without it the HUD shows an empty frame, not a crash."""
    if photo.mime == "image/x-portable-pixmap":
        return read_ppm(photo.data)
    try:
        import io

        from PIL import Image
    except ImportError:
        return None
    with Image.open(io.BytesIO(photo.data)) as image:
        small = image.convert("RGB").resize((352, 264))
    return Raster(352, 264, data=small.tobytes())


# --- backends ----------------------------------------------------------------------------------

def _left(op: Label, width: float) -> int:
    return round(op.x - {"start": 0.0, "middle": 0.5, "end": 1.0}[op.anchor] * width)


def to_raster(ops: list[Op]) -> Raster:
    canvas = Raster(WIDTH, HEIGHT)
    for op in ops:
        if isinstance(op, Box):
            canvas.rect(op.x, op.y, op.w, op.h, rgb(op.color), op.radius)
        elif isinstance(op, Label):
            canvas.text(_left(op, text_width(op.text, op.size)), op.y, op.text, op.size, rgb(op.color), op.bold)
        else:
            canvas.image(op.x, op.y, op.w, op.h, op.raster)
    return canvas


def to_svg(ops: list[Op]) -> str:
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {WIDTH} {HEIGHT}" width="{WIDTH}" height="{HEIGHT}" '
           'font-family="\'Noto Sans SC\',\'Source Han Sans SC\',\'Noto Sans CJK SC\',\'PingFang SC\',\'Microsoft YaHei\',sans-serif">']
    for op in ops:
        if isinstance(op, Box):
            out.append(f'<rect x="{op.x}" y="{op.y}" width="{op.w}" height="{op.h}" rx="{op.radius}" fill="{op.color}"/>')
        elif isinstance(op, Label):
            weight = ' font-weight="700"' if op.bold else ""
            out.append(f'<text x="{op.x}" y="{op.y + op.size * 0.86:g}" font-size="{op.size}" fill="{op.color}" '
                       f'text-anchor="{op.anchor}"{weight}>{html.escape(op.text)}</text>')
        else:
            data = base64.b64encode(op.raster.png()).decode()
            out.append(f'<image x="{op.x}" y="{op.y}" width="{op.w}" height="{op.h}" preserveAspectRatio="none" '
                       f'href="data:image/png;base64,{data}"/>')
    return "\n".join(out + ["</svg>"])


def to_html(screens: dict[str, list[Op]]) -> str:
    """One self-contained page with every screen, for a quick look on any computer."""
    cards = "\n".join(f"<figure>{to_svg(ops)}<figcaption>{html.escape(name)}</figcaption></figure>" for name, ops in screens.items())
    return ('<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
            "<title>分杯教练 · 640×480 HUD</title><style>body{margin:24px;background:#dcd9cf;font:16px sans-serif;color:#292e25;"
            "display:grid;gap:24px;grid-template-columns:repeat(auto-fit,minmax(min(100%,480px),1fr))}figure{margin:0}"
            "svg{width:100%;height:auto;border-radius:16px;display:block}figcaption{padding:8px 4px}</style>\n" + cards + "</html>\n")


def find_font() -> str | None:
    return next((p for p in (os.environ.get("SHARED_POUR_FONT", ""), *FONTS) if p and Path(p).is_file()), None)


@lru_cache(16)
def _typeface(path: str, size: int):
    from PIL import ImageFont

    return ImageFont.truetype(path, size)


def to_pillow(ops: list[Op], font_path: str):
    """Same list, drawn with a real CJK font. Returns a PIL image."""
    from PIL import Image, ImageDraw

    image = Image.new("RGB", (WIDTH, HEIGHT))
    draw = ImageDraw.Draw(image)
    for op in ops:
        if isinstance(op, Box):
            draw.rounded_rectangle((op.x, op.y, op.x + op.w - 1, op.y + op.h - 1), min(op.radius, op.w // 2, op.h // 2), fill=op.color)
        elif isinstance(op, Label):
            draw.text((op.x, op.y + op.size * 0.86), op.text, op.color, _typeface(font_path, op.size),
                      anchor={"start": "l", "middle": "m", "end": "r"}[op.anchor] + "s", stroke_width=_stroke_width(op.size, op.bold),
                      stroke_fill=op.color)
        else:
            source = Image.frombytes("RGB", (op.raster.width, op.raster.height), bytes(op.raster.px))
            image.paste(source.resize((op.w, op.h)), (op.x, op.y))
    return image


def render(ops: list[Op]) -> Raster:
    """Best available raster for a physical screen: Pillow plus a font if present, else the stdlib."""
    font = find_font()
    if font:
        try:
            return Raster(WIDTH, HEIGHT, data=to_pillow(ops, font).tobytes())
        except ImportError:
            pass
    return to_raster(ops)


# --- screens -----------------------------------------------------------------------------------

class FileDisplay:
    """Development screen: open index.html in a browser and it follows the HUD."""

    def __init__(self, folder: str) -> None:
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True)
        (self.folder / "index.html").write_text(
            '<!doctype html><meta charset="utf-8"><title>HUD</title><body style="margin:0;background:#222"><img id="h" src="hud.png">'
            '<script>setInterval(()=>{h.src="hud.png?"+Date.now()},500)</script>', encoding="utf-8")

    def show(self, raster: Raster) -> None:
        part = self.folder / "hud.png.part"
        part.write_bytes(raster.png())
        part.replace(self.folder / "hud.png")  # the browser never sees half a file


class FramebufferDisplay:
    """Linux framebuffer, 32-bit XRGB or 16-bit RGB565, top-left aligned."""

    def __init__(self, device: str = "/dev/fb0", sysfs: str | None = None) -> None:
        info = Path(sysfs or f"/sys/class/graphics/{Path(device).name}")
        self.width, self.height = map(int, (info / "virtual_size").read_text().split(","))
        self.bits, self.stride = int((info / "bits_per_pixel").read_text()), int((info / "stride").read_text())
        if self.bits not in (16, 32) or self.width < WIDTH or self.height < HEIGHT:
            raise RuntimeError(f"{device}: {self.width}x{self.height}@{self.bits} 放不下 640x480 的 HUD")
        self.device = device

    def show(self, raster: Raster) -> None:
        r, g, b = (bytes(raster.px[i::3]) for i in range(3))
        size, out = self.bits // 8, bytearray(len(r) * (self.bits // 8))
        if size == 4:
            out[0::4], out[1::4], out[2::4] = b, g, r
        else:
            def join(x: bytes, fx, y: bytes, fy) -> bytes:
                left, right = x.translate(bytes(map(fx, range(256)))), y.translate(bytes(map(fy, range(256))))
                return (int.from_bytes(left, "big") | int.from_bytes(right, "big")).to_bytes(len(x), "big")

            out[0::2] = join(g, lambda v: v << 3 & 0xE0, b, lambda v: v >> 3)
            out[1::2] = join(r, lambda v: v & 0xF8, g, lambda v: v >> 5)
        row = raster.width * size
        with open(self.device, "r+b", buffering=0) as fb:
            for y in range(raster.height):
                fb.seek(y * self.stride)
                fb.write(out[y * row:(y + 1) * row])


class MaixDisplay:
    """PineaCAM's panel through MaixPy, the way the board's own apps drive it."""

    def __init__(self) -> None:
        from maix import display, image

        self._image, self._display = image, display.Display()

    def show(self, raster: Raster) -> None:
        self._display.show(self._image.from_bytes(raster.width, raster.height, self._image.Format.FMT_RGB888, bytes(raster.px), copy=True))


def open_display(spec: str):
    """`auto` (MaixPy panel or none), `none`, `fb` / `/dev/fbN`, or a folder for FileDisplay.

    A framebuffer is only used when named: on a server or laptop /dev/fb0 is somebody's console.
    """
    if spec == "none":
        return None
    if spec == "auto":
        try:
            return MaixDisplay()
        except ImportError:
            return None
    if spec == "fb" or spec.startswith("/dev/"):
        return FramebufferDisplay("/dev/fb0" if spec == "fb" else spec)
    return FileDisplay(spec)
