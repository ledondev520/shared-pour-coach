"""Synthetic brews with known mistakes, as replay records. `python3 eval/scenarios.py` rewrites eval/fixtures/.

A scripted brewer pours in front of a simulated scale and camera. The scale only knows how much water
went in; the slurry, the bloom and the bed exist only in the picture. The brewer never reacts to a cue,
so these scenarios show what the coach notices, not that the coffee gets better.
"""
from __future__ import annotations

import json
import math
import random
import sys
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from shared_pour_coach import recipe as recipes  # noqa: E402
from shared_pour_coach.hal.scale import encode_event, encode_weight  # noqa: E402
from shared_pour_coach.models import BeanCard, Recipe  # noqa: E402

START_MS = 6000  # tare, weigh the dose, take it away; the pour starts here
FRAME_EVERY = 5  # scale ticks: 10 Hz scale, 2 Hz camera
RIM_G = 95.0  # water in the cone when it stands at the rim
HIGH = 0.875  # share of that which counts as too high


@dataclass(frozen=True)
class Mistake:
    code: str  # the cue that names it
    start_s: float  # brew time
    end_s: float
    seen_by: str  # "scale" or "camera": the only sensor that can show it


@dataclass(frozen=True)
class Scenario:
    id: str
    group: str
    title: str
    records: list[dict]
    bean: BeanCard | None = None
    mistakes: tuple[Mistake, ...] = ()
    checks: tuple[tuple[str, str, object], ...] = ()  # (skill, path in the outcome, expected)
    stages: int = 0  # pours that should be announced
    outage: bool = False  # every live vision call fails
    voice_mutated: bool = False  # a voice command changes the active recipe


def pours(recipe: Recipe, **changes: dict) -> list[tuple[float, float, float]]:
    """(start_s, grams, g/s) for each stage; `p2={"flow": 10, "extra": 25, "late": 14}` alters the second pour."""
    out, before = [], 0.0
    for i, stage in enumerate(recipe.stages, 1):
        change = changes.get(f"p{i}", {})
        grams, before = stage.target_g - before + change.get("extra", 0), stage.target_g + change.get("extra", 0)
        out.append((stage.start_s + change.get("late", 0), grams, change.get("flow", 4.5)))
    return out


def brew(recipe: Recipe, script: list[tuple[float, float, float]] | None = None, *, end_s: float | None = None, fresh: float = 0.95,
         drain: float = 1.0, during: tuple = (), gaps: tuple = (), lift: tuple = (), bed: dict | None = None, say: tuple = (),
         touch: tuple = (), dose_g: float | None = None, rinse: tuple[float, float] | None = None, bed_s: float = 12.0,
         seed: int = 1) -> tuple[list[dict], tuple[Mistake, ...]]:
    """One cup, and the times when its slurry really stood too high.

    `during` holds (from_s, to_s, scene changes); a stream of "wall" follows the edge of the slurry.
    """
    script, end_s, rng = script or pours(recipe), end_s or recipe.total_s, random.Random(seed)
    out: list[dict] = []

    def scale(t_ms: int, timer_ms: int, grams: float, flow: float) -> None:
        out.append({"t": t_ms, "scale": encode_weight(timer_ms, round(grams * 100 + rng.uniform(-6, 6)), round(flow * 100))})

    weighed = recipe.dose_g if dose_g is None else dose_g
    for t in range(0, START_MS, 100):
        if rinse is not None:
            grams = rinse[0] if 500 <= t < 2200 else rinse[1] if 2200 <= t < 3500 else 0.0
        else:
            grams = weighed if 1500 <= t < 4000 else 0.0
        scale(t, 0, grams, 0.0)
    water = cone = 0.0  # grams poured in total, and grams standing in the cone right now
    high: list[list[float]] = []
    for tick in range(round(end_s * 10)):
        now_s, t = tick / 10, START_MS + tick * 100
        pour = next(((start, flow) for start, grams, flow in script if start <= now_s < start + grams / flow), None)
        flow = pour[1] if pour else 0.0
        water += flow / 10
        cone = max(0.0, cone + flow / 10 - 0.035 * drain * math.sqrt(cone))
        if cone >= HIGH * RIM_G:
            if not high or now_s - high[-1][1] > 1:
                high.append([now_s, now_s])
            high[-1][1] = now_s
        if not any(a <= now_s < b for a, b in gaps):
            lifted = any(a <= now_s < b for a, b in lift)
            scale(t, tick * 100, water - 320 * lifted, flow)
        if tick % FRAME_EVERY == 0:
            scene = {"kind": "brew", "level": round(min(1.0, cone / RIM_G), 3), "bubbles": round(fresh * math.exp(-now_s / 60), 2)}
            if pour:
                scene["stream"] = 1
            for a, b, change in during:
                if a <= now_s < b:
                    scene |= change
            if scene.get("stream") == "wall":
                scene |= {"stream": min(6, math.ceil(2 + 4 * scene["level"]))} if pour else {"stream": None}
            out.append({"t": t + 30, "frame": scene})
    done = START_MS + round(end_s * 1000)
    out.append({"t": done, "scale": encode_event(0, round(end_s * 1000))})
    bed = {"kind": "bed", "wall": 0.1} | (bed or {})
    out += [{"t": done + t, "frame": bed} for t in range(500, round(bed_s * 1000) + 500, 500)]
    out += [{"t": START_MS + round(at_s * 1000), "voice": text} for at_s, text in say]
    out += [{"t": START_MS + round(at_s * 1000), "touch": action} for at_s, action in touch]
    return sorted(out, key=lambda r: r["t"]), tuple(Mistake("slurry_high", a, b, "camera") for a, b in high if b - a >= 4)


def label(*shots: dict) -> list[dict]:
    """Hold a bean bag in front of the camera: each shot stays for three seconds."""
    frames = [{"t": 1000 + 500 * i, "frame": {"kind": "bag"} | shots[i // 6]} for i in range(6 * len(shots))]
    return [{"t": 500, "touch": "scan"}] + frames


THREE = recipes.default_recipe()  # 15 g, 240 g: 38 g bloom at 0:00, 139 g at 0:30, 240 g at 1:15
TEN = recipes.from_status({  # the ten-stage plan the bar really uses, as the web app words it
    "dose_g": 20, "water_g": 280, "temp_c": "91-92°C", "target_time": "2:50 - 3:10", "steps": [
        "0:00 起，壶嘴压低贴近粉面，以每秒约 4 克柔水在中心小圈注至 30 克，停顿延长至约 20 秒充分闷蒸排气。",
        "第 2 至第 4 段每段柔和注水约 28 克至累计 114 克，水流稳在每秒 4 克左右，避开滤纸边缘防止挂壁走通道。",
        "第 5 至第 10 段继续每段注水约 28 克至累计 280 克，收窄在中心三分之一小圈低位稳流，不扫外壁，待滴滤结束总时长约 3 分钟。"]})
BEAN3 = BeanCard("示例豆 A", "埃塞俄比亚", "水洗", confidence=1.0, recipe=THREE)
BEAN10 = BeanCard("示例豆 B", "哥伦比亚", "水洗", confidence=1.0, recipe=TEN)

ZH = "古吉 罕贝拉\n产地：埃塞俄比亚 古吉\n处理法：日晒\n品种：原生种\n烘焙日期：2026-12-18\n风味：蓝莓、可可、红茶"
EN = "KIAMBU AA\nOrigin: Kenya Kiambu\nProcess: Washed\nVariety: SL28, SL34\nRoasted on: 12 Dec 2026\nNotes: blackcurrant, grapefruit"
TABLE = "| 品名 | 花月夜 |\n| 产区 | 哥伦比亚 慧兰 |\n| 处理方式 | 厌氧 水洗 |\n净含量 100g\n| 烘焙日 | 2026.12.05 |\n| 风味 | 玫瑰、荔枝 |"
VAGUE = "Finca El Paraiso\nColombia\nRoast date: 03/04/2026\nWashed\nNotes: peach"  # March or April? Must not guess.


def _fields(**truth: str) -> tuple:
    return tuple(("ocr", f"bean.{key}", value) for key, value in truth.items())


def aborted_recovery(recipe: Recipe, dose_g: float) -> list[dict]:
    """Weigh a dose, start and stop the timer after 3 s (aborted), then pour the full cup with the kept dose."""
    scaled = recipes.with_dose(recipe, dose_g)
    pre: list[dict] = []
    for t in range(0, 10_000, 100):
        if t < 3500:
            grams, timer = (dose_g if 500 <= t < 2500 else 0.0), 0
        elif t < 6500:
            grams, timer = 0.0, t - 3500
        else:
            grams, timer = 0.0, 0
        pre.append({"t": t, "scale": encode_weight(timer, round(grams * 100), 0)})
    pre.append({"t": 6500, "scale": encode_event(0, 3000)})
    cup, _ = brew(scaled, pours(scaled))
    pour_only = [r | {"t": r["t"] - START_MS + 10_000} for r in cup if r["t"] >= START_MS]
    return sorted(pre + pour_only, key=lambda r: r["t"])


def all_scenarios() -> list[Scenario]:
    def cup(id: str, group: str, title: str, script=None, mistakes: tuple = (), checks: tuple = (), outage: bool = False,
            bean: BeanCard = BEAN3, stages: int = 3, voice_mutated: bool = False, **how) -> Scenario:
        records, high = brew(bean.recipe, script, **how)
        return Scenario(id, group, title, records, bean, mistakes + high, checks, stages, outage, voice_mutated)

    three, ten = cup, partial(cup, bean=BEAN10, stages=10)

    wall = {"stream": "wall"}
    p2, p3 = THREE.stages[1].start_s, THREE.stages[2].start_s
    s6, s8 = TEN.stages[5].start_s, TEN.stages[7].start_s
    scaled_18 = recipes.with_dose(THREE, 18.0)
    scaled_8 = recipes.with_dose(THREE, 8.0)
    restless_light = tuple((s, s + 3, {"light": 0.65 if (s // 3) % 2 else 1.0}) for s in range(0, 210, 3))
    return [
        three("normal_3_stage", "normal", "三段式，一切正常", bed={"wall": 0.05}),
        three("normal_light_steam", "normal", "三段式，薄蒸汽", during=((0, 150, {"steam": 0.2}),)),
        ten("normal_ten_stage", "normal", "吧台十段式，一切正常", checks=(("review", "score.bloom", 5),)),
        three("normal_dim_light", "normal", "三段式，灯光偏暗", during=((0, 150, {"light": 0.55}),)),

        three("fast_flow", "flow", "第二段流速 10 g/s", pours(THREE, p2={"flow": 10}), (Mistake("flow_fast", p2, p2 + 10, "scale"),)),
        three("fast_flow_channeling", "flow", "流速过快并冲出坑", pours(THREE, p2={"flow": 10}),
              (Mistake("flow_fast", p2, p2 + 10, "scale"), Mistake("channeling", p2 + 3, p2 + 20, "camera")),
              during=((p2 + 3, p2 + 20, {"crater": 0.9}),)),
        three("channeling_calm_flow", "flow", "流速正常但粉床有坑", None, (Mistake("channeling", p2 + 5, p2 + 25, "camera"),),
              during=((p2 + 5, p2 + 25, {"crater": 0.9}),)),
        three("overpour", "flow", "第二段多注 25 克", pours(THREE, p2={"extra": 25}), (Mistake("overpour", p2 + 23, p2 + 29, "scale"),)),
        three("late_pour", "flow", "第三段晚了 14 秒", pours(THREE, p3={"late": 14}), (Mistake("late", p3 + 7, p3 + 14, "scale"),), end_s=165),

        three("wall_pour", "wall", "第二段冲到滤纸", None, (Mistake("wall_pour", p2 + 2, p2 + 22, "camera"),),
              during=((p2 + 2, p2 + 22, wall),)),
        three("wall_pour_high_slurry", "wall", "冲壁并且液面太高", pours(THREE, p2={"flow": 6}),
              (Mistake("wall_pour", p2, p2 + 17, "camera"),), drain=0.25, during=((p2, p2 + 17, wall),)),
        three("wall_pour_in_steam", "wall", "蒸汽里冲壁", None, (Mistake("wall_pour", p3 + 2, p3 + 22, "camera"),),
              during=((p3, p3 + 25, {"steam": 0.35}), (p3 + 2, p3 + 22, wall))),
        ten("ten_stage_wall_pour", "wall", "十段式，第 6 到 8 段冲壁", None, (Mistake("wall_pour", s6, s8 + 6, "camera"),),
            during=((s6, s8 + 6, wall),)),
        three("slurry_still_high", "wall", "下水慢，下一段该注时液面还高", checks=(("decision", "brew.held_ms", (1000, 12_000)),), drain=0.12, end_s=170),

        three("hard_wall_in_fog", "hard", "浓雾里冲壁：看不清就不该硬说", None, (Mistake("wall_pour", p3 + 2, p3 + 22, "camera"),),
              during=((p3, p3 + 25, {"steam": 0.5}), (p3 + 2, p3 + 22, wall))),
        three("hard_short_wall", "hard", "只冲壁 2 秒", None, (Mistake("wall_pour", p2 + 8, p2 + 10, "camera"),), during=((p2 + 8, p2 + 10, wall),)),
        three("hard_faint_crater", "hard", "坑很浅", None, (Mistake("channeling", p2 + 5, p2 + 25, "camera"),), during=((p2 + 5, p2 + 25, {"crater": 0.4}),)),

        three("bloom_dry_patch", "bloom", "闷蒸有干粉", None, (Mistake("bloom_dry", 5, 30, "camera"),), during=((0, 30, {"dry": 3}),)),
        three("bloom_stale", "bloom", "豆子不新鲜，几乎不鼓泡", None, (Mistake("bloom_weak", 8, 30, "camera"),), fresh=0.15),

        three("steam_fog", "view", "浓蒸汽 25 秒", checks=(("fallback", "cue:view_lost", "先按秤走"),), during=((40, 65, {"steam": 0.75}),)),
        three("kettle_in_view", "view", "壶挡住镜头 20 秒", checks=(("fallback", "cue:view_lost", "先按秤走"),),
              during=((p2, p2 + 20, {"cover": 0.6}),)),
        three("hand_passes", "view", "手晃过 2 秒，不该出声", during=((50, 52, {"cover": 0.6}),)),
        three("lights_out", "view", "关灯，画面全黑", checks=(("fallback", "cue:view_lost", "先按秤走"),), during=((60, 150, {"light": 0.04}),)),
        three("one_bad_frame", "view", "单帧误判，不该出声", during=((45, 45.5, wall | {"crater": 0.9}), (20, 20.5, {"dry": 4}))),
        three("model_outage", "view", "模型全线不可用",
              checks=(("fallback", "cue:view_lost", "先按秤走"), ("fallback", "cue:bed_unclear", "按秤复盘"),
                      ("fallback", "cue:answer", "没听清")),
              outage=True, say=((45, "现在到哪了？"),)),
        Scenario("scan_outage", "view", "豆袋识别不可用，退回默认配方",
                 label(*({"text": ZH} for _ in range(7))), outage=True,
                 checks=(("fallback", "cue:scan_failed", "默认配方"),)),
        ten("vision_budget_cap", "view", "画面频繁变化，触发单杯 60 次调用上限",
            checks=(("fallback", "vision_gate.rejected.budget", (1, 1000)),),
            during=restless_light, end_s=210),

        three("scale_dropout", "scale", "第三段前秤断开 12 秒", None, (Mistake("scale_lost", 68, 82, "scale"),), gaps=((68, 82),)),
        three("swirl", "scale", "中途提起滤杯晃 3 秒，不算结束", checks=(("fallback", "brew.timer_ms", (149_000, 151_000)),), lift=((57, 60),)),
        three("prep_prompt", "scale", "点开始进入称粉，再称粉冲煮",
              checks=(("decision", "cue:prep", "放好粉"), ("decision", "dose.g", 15.0)),
              touch=((-5.5, "start"),)),
        three("dose_scaled", "scale", "称粉 18 克，按比例换算水量", pours(scaled_18),
              checks=(("decision", "dose.g", 18.0), ("decision", "recipe.water_g", 288.0), ("decision", "cue:dose", "粉 18 克，水 288 克")),
              dose_g=18.0),
        three("dose_unusual", "scale", "粉量偏离配方，口头确认", pours(scaled_8),
              checks=(("decision", "dose.g", 8.0), ("decision", "cue:dose", "确认：")),
              dose_g=8.0),
        three("rinse_rollback", "scale", "冲滤纸超过 55 克，撤销误锁粉量",
              checks=(("decision", "dose.source", "recipe"), ("decision", "dose.g", 15.0),
                      ("decision", "recipe.dose_g", 15.0), ("decision", "recipe.water_g", 240.0)),
              rinse=(22.0, 80.0)),
        three("lift_finish", "scale", "滴完提起滤杯，自动结束",
              checks=(("decision", "brew.reason", "lift"), ("decision", "brew.timer_ms", (135_000, 138_000))),
              lift=((135, 140),)),
        Scenario("aborted_timer_recovery", "scale", "误触计时 3 秒停表，保留粉量重来",
                 aborted_recovery(THREE, 16.0), BEAN3, stages=3,
                 checks=(("fallback", "cue:aborted", "准备好再开始"), ("decision", "dose.g", 16.0), ("decision", "recipe.water_g", 256.0))),
        three("cancel_mid_brew", "scale", "冲到一半取消，保留审计记录",
              checks=(("decision", "brew.reason", "cancelled"), ("command", "cue:cancelled", "已取消")),
              touch=((45, "cancel"),), end_s=50, stages=2),

        Scenario("label_zh", "label", "中文豆袋", label({"text": ZH}), checks=_fields(
            name="古吉 罕贝拉", origin="埃塞俄比亚 古吉", process="日晒", roast_date="2026-12-18", notes="蓝莓、可可、红茶")),
        Scenario("label_en", "label", "英文豆袋", label({"text": EN}), checks=_fields(
            name="KIAMBU AA", origin="Kenya Kiambu", process="水洗", roast_date="2026-12-12", notes="blackcurrant, grapefruit")),
        Scenario("label_table", "label", "OCR 输出成表格", label({"text": TABLE}), checks=_fields(
            name="花月夜", origin="哥伦比亚 慧兰", process="厌氧水洗", roast_date="2026-12-05", notes="玫瑰、荔枝")),
        Scenario("label_blurred", "label", "先糊后清", label({"text": ZH, "blur": 1}, {"text": ZH, "blur": 1}, {"text": ZH}), checks=(
            ("ocr", "bean.name", "古吉 罕贝拉"), ("ocr", "cue:scan_retry", "靠近一点"))),
        Scenario("label_vague_date", "label", "日期有歧义，必须留空", label({"text": VAGUE}), checks=_fields(
            name="Finca El Paraiso", process="水洗", roast_date="", notes="peach")),

        three("bed_tilted", "bed", "粉床偏斜", checks=(("bed", "bed.flatness", "tilted"), ("advice", "next_cup", "拍平")), bed={"tilt": 1.0}),
        three("bed_clogged", "bed", "细粉堵塞，下水慢", checks=(("bed", "bed.fines", "clogged"), ("advice", "next_cup", "粗半格")),
              drain=0.6, bed={"mud": 0.95}, end_s=185),
        three("bed_crater", "bed", "中心被冲出坑", checks=(("bed", "bed.flatness", "crater"), ("advice", "next_cup", "绕小圈")), bed={"crater": 0.9}),
        three("bed_high_wall", "bed", "挂壁多", checks=(("bed", "bed.wall", "high"), ("advice", "next_cup", "收在中心")), bed={"wall": 0.9}),
        three("silent_review", "bed", "冲完不说话，25 秒后自动给建议",
              checks=(("advice", "cue:ask_taste", "酸、苦还是刚好"), ("advice", "cue:result", "拍平")),
              bed={"tilt": 1.0}, bed_s=32.0),

        three("ask_amount", "voice", "问这段注到多少", checks=(("answer", "cue:answer", "139"),), say=((p2 + 5, "教练，这段要注到多少克？"),)),
        three("ask_level", "voice", "问液面，必须看画面", pours(THREE, p2={"flow": 6}), checks=(("answer", "cue:answer", "偏高"),), drain=0.25, say=((p2 + 14, "液面是不是太高了？"),)),
        three("set_water", "voice", "冲到一半改总水量", pours(replace(THREE, stages=THREE.stages[:2] + (replace(THREE.stages[2], target_g=220.0),))),
              checks=(("command", "recipe.water_g", 220.0), ("command", "cue:stage", "220 克")), voice_mutated=True, say=((50, "总水量改成二百二十克"),)),
        ten("set_stages", "voice", "开始前把十段改成三段", pours(replace(TEN, stages=recipes.plan(20, 280, 3, TEN.total_s))),
            checks=(("command", "cue:stage", "第 3 段"), ("command", "brew.pours.#", 3)), stages=3, voice_mutated=True, say=((-1.5, "帮我切换到三段式"),)),
        three("refuse_bad_water", "voice", "离谱的水量要拒绝", checks=(("command", "recipe.water_g", 240.0), ("command", "cue:refused", "60 到 800")),
              say=((12, "把水量改成 900 克"),)),
        three("refuse_mid_brew_dose", "voice", "冲煮中拒绝改粉量",
              checks=(("command", "recipe.dose_g", 15.0), ("command", "cue:refused", "粉量不能再改")),
              say=((45, "粉量改成 18 克"),)),
        three("refuse_early_next", "voice", "水没注完拒绝语音结束",
              checks=(("command", "cue:refused", "水还没注完"), ("decision", "brew.reason", "stop")),
              say=((45, "下一步"),)),
        three("taste_sour", "voice", "说出口感，得到下一杯建议", checks=(("taste", "taste.verdict", "sour_weak"), ("advice", "next_cup", "细半格")),
              say=((158, "有点酸，水感比较重"),)),
        three("taste_sour_clogged", "voice", "细粉堵塞又偏酸，改水温不改研磨",
              checks=(("bed", "bed.fines", "clogged"), ("taste", "taste.verdict", "sour_weak"),
                      ("advice", "next_cup", "水温加 1 度，研磨先别动"), ("advice", "cue:result", "水温加 1 度")),
              drain=0.6, bed={"mud": 0.95}, end_s=185, say=((193, "有点酸，水感比较重"),)),
        three("taste_negated_balanced", "voice", "否定词口感：不酸不苦挺甜的",
              checks=(("taste", "taste.verdict", "balanced"), ("advice", "next_cup", "照着再来一次")),
              say=((158, "不酸不苦，挺甜的"),)),
        three("taste_negated_bitter", "voice", "否定词加苦涩：不太酸有点苦涩",
              checks=(("taste", "taste.verdict", "bitter_astringent"), ("advice", "next_cup", "粗半格")),
              say=((158, "不太酸，有点苦涩"),)),
    ]


def demo() -> list[dict]:
    """The storyboard's cup, from the bean bag to the advice for the next one. This brewer does what the coach says."""
    recipe = recipes.with_dose(recipes.default_recipe(process="日晒"), 15.2)
    bloom, second, third = recipe.stages
    script = [(0.0, bloom.target_g, 4.2), (second.start_s, second.target_g - bloom.target_g, 4.5), (82.0, 220 - second.target_g, 4.5)]
    cup, _ = brew(recipe, script, end_s=138, bed={"tilt": 1.0}, during=((36, 46, {"stream": "wall"}), (68, 80.5, {"level": 0.93})),
                  say=((12, "鼓泡正常吗？"), (60, "总水量改成二百二十克"), (152, "有点酸，水感比较重")))
    scan_ms = 11_000  # long enough for both sentences before the pour starts
    waiting = [{"t": t, "scale": encode_weight(0, 0, 0)} for t in range(0, scan_ms, 100)]
    before = sorted(waiting + label({"text": ZH, "blur": 1}, {"text": ZH}), key=lambda r: r["t"])
    return before + [r | {"t": r["t"] + scan_ms} for r in cup]


FIXTURES = {
    "demo.jsonl": demo,
    "bag.json": lambda: {"kind": "bag", "text": ZH},
    "wall_pour.json": lambda: {"kind": "brew", "level": 0.5, "stream": 4},
    "bed_tilted.json": lambda: {"kind": "bed", "tilt": 1.0},
}


def fixture(name: str) -> str:
    made = FIXTURES[name]()
    return "".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n" for r in (made if isinstance(made, list) else [made]))


if __name__ == "__main__":
    for name in FIXTURES:
        Path(__file__).with_name("fixtures").joinpath(name).write_text(fixture(name), encoding="utf-8")
