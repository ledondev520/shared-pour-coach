"""The coach as tools that a model can call.

SKILL    for a Skill caller, one process per call: `skill/cli.py`
HARNESS  for MiniCPM-o 5 inside the board's O5 Harness: HTTP on 127.0.0.1, see `harness/o5_config.coffee.json`

A tool never raises for a bad argument. Whatever it returns is read by a model, so an error is a sentence.
"""
from __future__ import annotations

import http.client
import json
import os
import threading
from collections.abc import Callable
from dataclasses import asdict, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import recipe as recipes
from . import sync
from .engine.coach import CoachEngine
from .engine.fusion import MIN_CONFIDENCE
from .engine.jobs import ReplayJobs
from .engine.review import Score, next_cup
from .hal import clock_ms
from .hal.camera import render_scene
from .hal.scale import STALE_MS, STOP_TIMER, TARE, BarStatus, ScaleSource, StatusPoller
from .models import BeanCard, BrewObservation, Cue, FramePacket, Recipe, ScaleFrame, Stage
from .providers import Provider, ProviderError, parse
from .store import BrewStore

PORT = 8765
MAX_PICTURE, MAX_BODY = 10_000_000, 64_000
MAGIC = {b"\xff\xd8\xff": "image/jpeg", b"\x89PNG": "image/png", b"P6": "image/x-portable-pixmap"}

_PICTURE = {"type": "string", "description": "图片路径：JPEG、PNG 或 PPM；没有相机时可用 eval/fixtures 里的 .json 合成画面"}
_READING = {"timer_s": {"type": "number", "minimum": 0, "maximum": 900, "description": "秤上的计时，秒"},
            "weight_g": {"type": "number", "minimum": -1000, "maximum": 3000, "description": "秤上的重量，克"},
            "flow_gps": {"type": "number", "minimum": -100, "maximum": 100, "description": "水流，克每秒"}}
_PLAN = {"dose_g": {"type": "number", "minimum": 5, "maximum": 45, "description": "粉量，克，默认 15"},
         "water_g": {"type": "number", "minimum": 60, "maximum": 800, "description": "总水量，克，默认粉量的 16 倍"},
         "stages": {"type": "integer", "minimum": 1, "maximum": recipes.MAX_STAGES, "description": "分几段注水，默认 3"}}
_SEEN = {"type": "object", "description": "自己看过画面时直接给判断，不必再传图片",
         "properties": {**{key: {"type": "string", "enum": list(words)} for key, words in parse.OBSERVATION.items()},
                        "confidence": {"type": "number", "minimum": 0, "maximum": 1}}}


def _tool(description: str, required: tuple[str, ...] = (), **properties: dict) -> dict:
    return {"description": description, "parameters": {"type": "object", "properties": properties, "required": list(required)}}


SKILL = {
    "scan_bean": _tool("识别咖啡豆袋或烘焙卡片，返回豆名、产地、处理法、烘焙日期、风味，以及建议配方。", ("image_path",), image_path=_PICTURE),
    "coach_step": _tool("手冲进行中，给出此刻该对冲煮者说的话。每隔几秒调用一次；一次误看不会出声，画面上的问题要连续两次看到才提醒。不传秤读数时读吧台状态接口。",
                        **_READING, image_path=_PICTURE, observation=_SEEN, **_PLAN),
    "review_bed": _tool("看冲完后的粉床，判断平整度、挂壁和细粉堵塞，给出下一杯怎么改。", ("image_path",), image_path=_PICTURE,
                        timer_s=_READING["timer_s"], weight_g=_READING["weight_g"], **_PLAN),
    "ask_coach": _tool("回答冲煮者的一句话。如果那句话其实是命令，例如改水量，就返回动作和数值。", ("question",),
                       question={"type": "string", "description": "冲煮者的原话"}, image_path=_PICTURE, **_READING, **_PLAN),
    "fetch_bar_status": _tool("读吧台状态接口：秤的最新读数、正在冲的是哪一杯、当前豆子和配方。只读。"),
}
HARNESS = {
    "get_scale_live": _tool("读电子秤此刻的重量、水流和计时。回答和重量、流速、时间有关的问题前先调用。"),
    "tare_scale": _tool("把电子秤去皮归零。只在对方明确要求去皮、归零时调用，注水过程中不要调用。"),
    "stop_timer": _tool("停止电子秤的计时。只在对方说冲完了、停表时调用。"),
    "get_active_bean_recipe": _tool("读吧台当前的豆子和冲煮配方：粉量、总水量、水温、每一段几秒开始注到多少克。"),
    "save_taste_feedback": _tool("冲煮者说完这杯的口感后，记下来。", ("verdict",),
                                 verdict={"type": "string", "enum": list(sync.VERDICTS), "description": "sour_weak 偏酸偏淡，balanced 刚好，bitter_astringent 偏苦偏涩"},
                                 words={"type": "string", "description": "对方的原话"}),
}
KINDS = {"string": str, "integer": int, "number": (int, float), "object": dict}


def problem(schema: dict, args: object) -> str:
    """The first thing wrong with a model's arguments, or ""."""
    if not isinstance(args, dict):
        return "参数要是一个 JSON 对象"
    for name in schema["required"]:
        if name not in args:
            return f"缺少 {name}"
    for name, value in args.items():
        if name not in schema["properties"]:
            return f"没有 {name} 这个参数"
        rule = schema["properties"][name]
        if not isinstance(value, KINDS[rule["type"]]) or isinstance(value, bool):
            return f"{name} 的类型要是 {rule['type']}"
        if value not in rule.get("enum", (value,)):
            return f"{name} 只能是 {'、'.join(rule['enum'])}"
        if "minimum" in rule and not rule["minimum"] <= value <= rule["maximum"]:
            return f"{name} 要在 {rule['minimum']} 到 {rule['maximum']} 之间"
    return ""


def picture(path: str) -> FramePacket:
    file = Path(path)
    if file.stat().st_size > MAX_PICTURE:
        raise RuntimeError(f"{file.name} 超过 10 MB")
    data = file.read_bytes()
    if file.suffix == ".json":
        try:
            return render_scene(json.loads(data), 0)
        except (ValueError, KeyError, TypeError, AttributeError):
            raise RuntimeError(f"{file.name} 不是合成画面") from None
    mime = next((mime for magic, mime in MAGIC.items() if data.startswith(magic)), None)
    if mime is None:
        raise RuntimeError(f"{file.name} 不是 JPEG、PNG 或 PPM 图片")
    return FramePacket(0, data, mime, source="file")


def describe_bean(bean: BeanCard | None) -> dict | None:
    return {k: v for k in ("name", "origin", "process", "variety", "roast_date", "notes", "freshness") if (v := getattr(bean, k))} if bean else None


def describe_recipe(plan: Recipe | None) -> dict | None:
    return {"dose_g": plan.dose_g, "water_g": plan.water_g, "ratio": round(plan.ratio, 1), "temp_c": plan.temp_c, "grind": plan.grind, "total_s": plan.total_s,
            "tip": plan.tip, "stages": [{"name": s.label, "start_s": s.start_s, "pour_to_g": s.target_g} for s in plan.stages]} if plan else None


def describe_reading(frame: ScaleFrame | None, age_ms: int | None, why: str = "") -> dict:
    if frame is None or age_ms is None or age_ms > STALE_MS:
        return {"online": False, "reason": why or "秤没有新读数，可能关机了"}
    return {"online": True, "weight_g": round(frame.weight_cg / 100, 1), "flow_gps": round(frame.flow_cgps / 100, 1), "timer_s": round(frame.timer_ms / 1000, 1),
            "battery_pct": frame.battery_pct, "age_s": round(age_ms / 1000, 1)}


def describe_status(status: BarStatus) -> dict:
    return {"scale": describe_reading(status.latest, status.age_ms), "running_brew_id": status.running_brew_id, "weighed_dose_g": status.pending_dose_g,
            "brews_recorded": status.brew_total, "bean": describe_bean(status.bean), "recipe": describe_recipe(status.bean.recipe if status.bean else None)}


class Toolbox:
    """`scale` is the live source for the Harness tools; `bar` answers what only the bar's website knows, and may be the same object."""

    def __init__(self, provider: Provider | None = None, *, scale: ScaleSource | None = None, bar: StatusPoller | None = None, dry_run: bool = True,
                 outbox: Path = sync.OUTBOX, session: Path | None = None, store: BrewStore | None = None) -> None:
        self.provider, self.scale, self.bar, self.store = provider, scale, bar or StatusPoller(), store
        self._dry_run, self._outbox = dry_run, outbox
        self._lock, self._newest, self._ticking = threading.Lock(), None, False
        self._session, self._steps, self._engine = session, [], None
        if session and session.exists():
            for step in map(json.loads, session.read_text(encoding="utf-8").splitlines()):
                plan = step["recipe"]
                self._feed(step["reading"], Recipe(**plan | {"stages": tuple(Stage(**s) for s in plan["stages"])}))
                self._conclude(step)

    def call(self, name: str, args: object) -> dict:
        spec = SKILL.get(name) or HARNESS.get(name)
        if spec is None:
            return {"error": f"没有 {name} 这个工具"}
        if wrong := problem(spec["parameters"], args):
            return {"error": wrong}
        try:
            return getattr(self, name)(args)
        except (RuntimeError, OSError) as e:  # includes ProviderError
            return {"error": str(e)}

    def _status(self) -> BarStatus:
        try:
            return self.bar.status or self.bar.fetch()
        except (OSError, http.client.HTTPException, ValueError) as e:
            raise RuntimeError(f"吧台状态接口不可用: {type(e).__name__}") from None

    # --- Skill

    def _plan(self, args: dict) -> Recipe:
        dose = args.get("dose_g", 15.0)
        plan = recipes.default_recipe(dose, args.get("water_g", 16 * dose) / dose)
        return replace(plan, stages=recipes.plan(dose, plan.water_g, args.get("stages", 3), plan.total_s))

    def _reading(self, args: dict) -> tuple[ScaleFrame, Recipe]:
        given = [name in args for name in _READING]
        if all(given):
            return ScaleFrame("weight", timer_ms=round(args["timer_s"] * 1000), weight_cg=round(args["weight_g"] * 100),
                              flow_cgps=round(args["flow_gps"] * 100)), self._plan(args)
        if any(given):
            raise RuntimeError("timer_s、weight_g、flow_gps 要一起给")
        status = self._status()
        if status.latest is None:
            raise RuntimeError("秤不在线；也可以直接传 timer_s、weight_g、flow_gps")
        return status.latest, status.bean and status.bean.recipe or self._plan(args)

    @staticmethod
    def _follow(plan: Recipe) -> CoachEngine:
        """An engine whose clock is the scale's timer, about to see the first reading of a cup."""
        engine = CoachEngine(None, ReplayJobs(), bean=BeanCard(recipe=plan))
        engine.on_scale(ScaleFrame("weight", timer_ms=0, weight_cg=0, flow_cgps=0), 0)
        return engine

    def _feed(self, reading: dict, plan: Recipe) -> None:
        now = reading["timer_ms"]
        if not self._steps or now < self._steps[-1]["reading"]["timer_ms"]:  # the timer went back: a new cup
            self._steps, self._engine = [], self._follow(plan)
        self._engine.on_scale(ScaleFrame("weight", **reading), now)

    def _conclude(self, step: dict) -> list[Cue]:
        now = step["reading"]["timer_ms"]
        if step["seen"]:
            self._engine.on_observation(BrewObservation(**step["seen"]), now, now)
        self._steps.append(step)
        return self._engine.tick(now)

    def scan_bean(self, args: dict) -> dict:
        card = self.provider.scan_bean(picture(args["image_path"]))
        if card.confidence < MIN_CONFIDENCE:
            return {"clear": False, "confidence": card.confidence, "hint": "没看清，把豆袋正面放平、靠近一点再拍"}
        return {"clear": True, "confidence": card.confidence, "bean": describe_bean(card), "recipe": describe_recipe(recipes.default_recipe(process=card.process))}

    def coach_step(self, args: dict) -> dict:
        frame, plan = self._reading(args)
        if not frame.timer_ms:
            raise RuntimeError("秤还没开始计时，开始注水后再问")
        now, reading = frame.timer_ms, {"timer_ms": frame.timer_ms, "weight_cg": frame.weight_cg, "flow_cgps": frame.flow_cgps}
        seen = parse.observation(json.dumps(args["observation"])) if "observation" in args else None
        shot = picture(args["image_path"]) if "image_path" in args and not seen else None
        self._feed(reading, plan)
        out = {}
        if shot:
            try:
                seen = self.provider.observe(shot, self._engine.context(now))
            except ProviderError as e:  # the scale alone can still coach
                out["vision_error"] = str(e)
        cues = self._conclude({"reading": reading, "seen": seen and asdict(seen), "recipe": asdict(plan)})
        if self._session:
            self._session.parent.mkdir(parents=True, exist_ok=True)
            self._session.write_text("".join(json.dumps(step, ensure_ascii=False) + "\n" for step in self._steps), encoding="utf-8")
        engine = self._engine
        return {"say": [cue.text for cue in cues if cue.spoken], "cues": [{"code": c.code, "text": c.text, "level": c.level, "spoken": c.spoken} for c in cues],
                "screen": engine.view(now).banner, "look_again": engine.guard.wants_confirm, "seen": seen and asdict(seen), "facts": engine.context(now)} | out

    def review_bed(self, args: dict) -> dict:
        cup = self._engine  # the one `coach_step` followed, if it did
        plan = cup.recipe if cup and not any(name in args for name in _PLAN) else self._plan(args)
        facts = {"weight_g": args.get("weight_g", plan.water_g), "timer_s": args.get("timer_s", plan.total_s), "total_s": plan.total_s}
        bed = self.provider.review_bed(picture(args["image_path"]), facts)
        if bed.confidence < MIN_CONFIDENCE:
            return {"clear": False, "confidence": bed.confidence, "hint": "粉床没看清，正对滤杯、避开蒸汽再拍"}
        return {"clear": True, "bed": asdict(bed), "next_cup": next_cup(plan, facts["timer_s"], bed, None, cup.seen if cup else set(), Score(5, 5, 5, ()))}

    def ask_coach(self, args: dict) -> dict:
        if any(name in args for name in _READING):
            frame, plan = self._reading(args)
            engine, now = self._follow(plan), frame.timer_ms
            engine.on_scale(frame, now)
        elif self._engine:
            engine, now = self._engine, self._steps[-1]["reading"]["timer_ms"]
        else:
            engine, now = self._follow(self._plan(args)), 0
        facts = engine.context(now)
        action = self.provider.route(args["question"], facts)
        if action.name != "ask":
            return {"action": action.name, "value": action.value}
        shot = picture(args["image_path"]) if "image_path" in args else None
        return {"answer": self.provider.answer(args["question"], shot, facts).text}

    def fetch_bar_status(self, args: dict) -> dict:
        return describe_status(self._status())

    # --- O5 Harness

    def get_scale_live(self, args: dict) -> dict:
        if self.scale is None:
            return describe_reading(None, None, "没有接秤")
        with self._lock:
            while item := self.scale.read(0):
                if item[1].kind == "weight":
                    self._ticking = self._newest is not None and item[1].timer_ms > self._newest[1].timer_ms
                    self._newest = item
        stamp, frame = self._newest or (0, None)
        reading = describe_reading(frame, clock_ms() - stamp, self.scale.error)
        return reading | {"timer_running": self._ticking} if reading["online"] else reading

    def _command(self, command: bytes) -> dict:
        if self.scale is None:
            raise RuntimeError("没有接秤")
        return {"done": True} if self.scale.send(command) else {"done": False, "reason": "演练模式：命令没有发给秤", "would_send": command.hex(" ")}

    def tare_scale(self, args: dict) -> dict:
        reading = self.get_scale_live({})
        with self._lock:
            frame = self._newest[1] if self._newest else None
        if reading["online"] and (reading.get("timer_running") or (frame is not None and frame.timer_ms > 0)):  # a misheard word must not cost the cup its weight
            raise RuntimeError("计时还在走，去皮会丢掉这杯的水量；先停止计时")
        return self._command(TARE)

    def health(self) -> dict:
        return {
            "tools": list(HARNESS),
            "scale": self.scale.mode if self.scale else "none",
            "dry_run": self._dry_run,
            "sync_write_armed": not self._dry_run and os.environ.get(sync.SWITCH) == "1",
            "scale_online": self.get_scale_live({})["online"],
            "scale_error": self.scale.error if self.scale else "",
        }

    def stop_timer(self, args: dict) -> dict:
        return self._command(STOP_TIMER)

    def get_active_bean_recipe(self, args: dict) -> dict:
        bean = self._status().bean
        return {"bean": describe_bean(bean), "recipe": describe_recipe(bean and bean.recipe)}

    def save_taste_feedback(self, args: dict) -> dict:
        verdict, words = args["verdict"], args.get("words", "")[:200]
        brew_id = self.bar.last_brew_id if self.bar is self.scale else None  # otherwise the website saw some other cup, or none
        if brew_id:
            state = sync.send(sync.taste_write(brew_id, verdict, words), dry_run=self._dry_run, outbox=self._outbox)
        else:
            state = "local"
            sync.keep(sync.Write("", {"taste_feedback": verdict}, f"吧台笔记里没有对应的一杯；原话：{words}"), state, self._outbox)
        # Only a bean the poller already knows: a model waiting for this answer must not wait for the website as well.
        cup = self.store and self.store.add_taste(verdict, words, self.bar.status and self.bar.status.bean)
        return {"saved": True, "where": f"吧台笔记第 {brew_id} 杯" if state == "sent" else f"只记在本机 {self._outbox}", "state": state} | (
            {"next_cup": cup["next_cup"]} if cup else {})


# --- HTTP ----------------------------------------------------------------------------------------

class _Handler(BaseHTTPRequestHandler):
    timeout = 10  # a client that never finishes its request must not hold a thread for ever

    def do_POST(self) -> None:
        name = self.path.strip("/")
        size = self.headers.get("Content-Length") or "0"
        if not self._local():
            return self._reply(403, {"error": "只接受本机程序的请求"})
        if name not in HARNESS:
            return self._reply(404, {"error": f"没有 {name} 这个工具"})
        if not size.isdecimal() or int(size) > MAX_BODY:
            return self._reply(413, {"error": "请求太大"})
        try:
            args = json.loads(self.rfile.read(int(size)) or b"{}")
        except ValueError:
            return self._reply(400, {"error": "请求正文不是 JSON"})
        result = self.server.toolbox.call(name, args)
        self.server.log(f"[工具] {name} {json.dumps(args, ensure_ascii=False)} → {json.dumps(result, ensure_ascii=False)}")
        self._reply(200, result)  # also for an error: the model should hear why

    def do_GET(self) -> None:
        if not self._local():
            return self._reply(403, {"error": "只接受本机程序的请求"})
        self._reply(200, self.server.toolbox.health())

    def _local(self) -> bool:
        """The socket only listens on 127.0.0.1, but a web page open on this machine can reach that too. Browsers name themselves in these headers."""
        host = (self.headers.get("Host") or "").rpartition(":")[0]
        return host in ("127.0.0.1", "localhost") and "Origin" not in self.headers

    def _reply(self, status: int, body: dict) -> None:
        data = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args) -> None:
        pass


class ToolServer(ThreadingHTTPServer):
    def __init__(self, toolbox: Toolbox, port: int = PORT, log: Callable[[str], None] = print) -> None:
        super().__init__(("127.0.0.1", port), _Handler)
        self.toolbox, self.log = toolbox, log


TASK_PROMPT = """你是手冲咖啡的吧台教练，看得到滤杯，听得到冲煮者。对方双手都在忙，只能听：每次只说一句，不超过 20 个字，先说现在该做什么。
看画面：水柱冲到滤纸，提醒收回中心；液面接近滤纸上沿，提醒停水；粉床冲出坑，提醒绕小圈放细；看不清就说看不清。
说重量、流速、时间之前先调用 get_scale_live，不报没查过的数字；问配方或这一段注到多少，先调用 get_active_bean_recipe。
只有对方开口要求时才调用 tare_scale 和 stop_timer；返回里 done 是 false 或有 error 时，如实说没有执行。
冲完后问一句口感，听到回答就调用 save_taste_feedback。没有问题就保持安静，不要一直说话。"""


def o5_config(base: dict, port: int = PORT) -> dict:
    """The O5 Harness settings with our persona and tools added. Whatever else `base` holds stays: the Harness needs the complete file."""
    foreground, tools = base.get("foreground", {}), base.get("tools", {})
    custom = tools.get("custom", {})
    ours = [{"name": name, "description": spec["description"], "url": f"http://127.0.0.1:{port}/{name}", "parameters": spec["parameters"],
             "foreground": True, "background": False} for name, spec in HARNESS.items()]
    others = [tool for tool in custom.get("http", []) if tool.get("name") not in HARNESS]
    return base | {
        "foreground": {"voice": "builtin:zh-female-calm"} | foreground | {"protocolVersion": "5", "mode": "omni", "omniMode": "video", "taskPrompt": TASK_PROMPT},
        "tools": tools | {"custom": custom | {"http": others + ours}}}
