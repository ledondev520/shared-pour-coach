"""Drive the engine: from a recording on a simulated clock, or live from real devices."""
from __future__ import annotations

import queue
import threading
import time
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path

from .engine.coach import CoachEngine, stage_line
from .engine.fusion import POLICIES
from .engine.jobs import ReplayJobs, ThreadJobs
from .hal import clock_ms
from .hal.audio import Microphone, Speaker
from .hal.board import TouchPanel, resolve_touch
from .hal.camera import FramePump, replay_frame
from .hal.display import layout, render
from .hal.scale import STOP_TIMER, ScaleSource, StatusPoller, decode
from .models import BeanCard, Phase
from .providers import Provider
from .store import BrewStore

REPO = Path(__file__).resolve().parents[1]
DEMO = REPO / "eval/fixtures/demo.jsonl"  # only in a source checkout
TICK_MS = 100
TAIL_MS = 6000  # let the last model answer arrive after the recording ends
HUD_GAP_S = 0.1  # at most 10 redraws a second
FIXED_LINES = [(policy.text, policy.level) for policy in POLICIES.values() if policy.text]


def play(engine: CoachEngine, record: dict, now_ms: int, folder: Path | None = None) -> None:
    """One line of a recording, as if it happened now."""
    if "scale" in record:
        try:
            engine.on_scale(decode(record["scale"]), now_ms)
        except ValueError:
            pass  # a corrupted packet, dropped here as it is on the live link
    elif "frame" in record and engine.provider:  # the baseline has no eyes, so save the decoding
        engine.on_frame(replay_frame(record["frame"], now_ms, folder), now_ms)
    elif "voice" in record:
        engine.on_voice(record["voice"], now_ms)
    elif "touch" in record:
        engine.on_touch(record["touch"], now_ms)


def run_replay(records: list[dict], provider: Provider | None, *, bean: BeanCard | None = None, session: str = "replay",
               folder: Path | None = None, store: BrewStore | None = None, on_tick: Callable[[int, CoachEngine, list], None] | None = None) -> CoachEngine:
    """Replay as fast as the CPU allows. The same records and provider always give the same cues and audit."""
    engine = CoachEngine(provider, ReplayJobs(), bean=bean, session=session, store=store)
    now, at = records[0]["t"] if records else 0, 0
    end = (records[-1]["t"] if records else 0) + TAIL_MS
    while now <= end:
        while at < len(records) and records[at]["t"] <= now:
            play(engine, records[at], records[at]["t"], folder)
            at += 1
        cues = engine.tick(now)
        if on_tick:
            on_tick(now, engine, cues)
        now += TICK_MS
    engine.close(now)
    return engine


class _Screen:
    """Draws only what changed, at most ten times a second, and never spends more than half the time on it."""

    def __init__(self, display) -> None:
        self._display, self._ops, self._next = display, None, 0.0

    def show(self, ops: list) -> None:
        began = time.monotonic()
        if ops == self._ops or began < self._next:
            return
        self._display.show(render(ops))
        self._ops, self._next = ops, began + max(HUD_GAP_S, 2 * (time.monotonic() - began))


def run_live(provider: Provider | None, *, stop: Callable[[], bool], scale: ScaleSource | None = None, camera=None, display=None,
             speaker: Speaker | None = None, mic: Microphone | None = None, touch: TouchPanel | None = None,
             typed: queue.SimpleQueue[str] | None = None, bar: StatusPoller | None = None, bean: BeanCard | None = None, hint: str = "",
             store: BrewStore | None = None, on_view: Callable[[int, CoachEngine], None] | None = None,
             on_brew: Callable[[dict, int | None], None] = lambda audit, brew_id: None, log: Callable[[str], None] = print,
             clock: Callable[[], int] = clock_ms, frame_gap_s: float = 0.5) -> CoachEngine:
    """The real-time loop, until `stop()` or until a signal ends the process. Owns and closes every device it is given.

    `bar` supplies the active bean; it may be the same object as `scale`. `typed` holds lines from a developer's
    keyboard or the web console: a touch command, `listen` to use the microphone, or anything else as if it had been said.
    `on_view` is called once per turn and must be quick: the web console takes its picture of the engine there.
    """
    engine = CoachEngine(provider, ThreadJobs(), bean=bean, session=time.strftime("%Y%m%d-%H%M%S"), hint=hint, store=store, can_listen=mic is not None)
    seen, brew_id, ended = bean, None, None
    problems: dict[str, str] = {}

    def deliver() -> None:
        nonlocal brew_id
        while engine.completed:
            on_brew(engine.completed.pop(0), brew_id)
            brew_id = None

    def finish() -> None:
        engine.close(clock())
        deliver()

    with ExitStack() as closing:  # runs every one of these, last first, whatever goes wrong in between
        closing.callback(finish)
        for device in {id(d): d for d in (bar, scale, mic, speaker) if d}.values():
            closing.callback(device.close)
        for source in {id(d): d for d in (bar, scale) if d}.values():
            source.start(clock)
        pump = FramePump(camera, clock, frame_gap_s) if camera else None
        if pump:
            closing.callback(pump.close)  # first of all: a sensor left open can hang the board
        screen = _Screen(display) if display else None
        if speaker:
            speaker.prewarm(FIXED_LINES + [(stage_line(s), "info") for s in engine.recipe.stages])
        recipe = engine.recipe
        while not stop():
            item = scale.read(0.05) if scale else time.sleep(0.05)
            while item:
                engine.on_scale(item[1], item[0])
                item = scale.read(0)
            now = clock()
            if pump and (packet := pump.take()):
                engine.on_frame(packet, now)
            if mic and (audio := mic.take()):
                engine.on_voice("", now, audio)
            if touch and (touched := touch.poll(now)):
                y, long_press = touched
                action = resolve_touch(engine.phase, getattr(touch, "x", None), y, long_press, can_listen=mic is not None, can_scan=provider is not None)
                if action == "listen":
                    mic.listen()
                elif action:
                    engine.on_touch(action, now)
            while typed and not typed.empty():
                line = typed.get()
                if line == "listen" and mic:
                    mic.listen()
                else:
                    (engine.on_touch if line in ("start", "scan", "next", "cancel") or line.startswith("taste:") else engine.on_voice)(line, now)
            for cue in engine.tick(now):
                if speaker:
                    speaker.say(cue)

            status = bar.status if bar else None
            if status and engine.phase is Phase.BREWING and bar is scale:  # otherwise the server watches some other cup
                brew_id = status.running_brew_id or brew_id
            if status and status.bean and status.bean != seen:
                changed = not seen or (status.bean.bean_id, status.bean.recipe) != (seen.bean_id, seen.recipe)
                if not changed and engine.bean is not seen or engine.use_bean(status.bean):  # a bean scanned here stays until the bar picks another
                    seen = status.bean
            if engine.recipe is not recipe:
                recipe = engine.recipe
                if speaker:
                    speaker.prewarm([(stage_line(s), "info") for s in recipe.stages])
            if engine.end is not ended:
                ended = engine.end
                if ended and ended["reason"] == "lift" and scale and scale.mode == "ble_direct":
                    threading.Thread(target=_stop_timer, args=(scale, log), daemon=True).start()
            deliver()
            if on_view:
                on_view(now, engine)
            if screen:
                view = engine.view(now)
                screen.show(layout(replace(view, banner="在听，请说", level="info") if mic and mic.active else view))
            for name, device in (("秤", scale), ("吧台", bar if bar is not scale else None), ("摄像头", pump), ("麦克风", mic), ("冲煮记忆", store)):
                if device and device.error != problems.get(name, ""):
                    problems[name] = device.error
                    log(f"[{name}] {device.error or '恢复正常'}")
    return engine


def _stop_timer(scale: ScaleSource, log: Callable[[str], None]) -> None:
    """The dripper has been off the scale for 1.2 s: stop the scale's own timer as the brewer would."""
    try:
        log("[秤] 已停止计时" if scale.send(STOP_TIMER) else "[秤 dry-run] 本来会停止计时：03 0a 05 00 00 0c → 0xFF12")
    except RuntimeError as e:
        log(f"[秤] {e}")
