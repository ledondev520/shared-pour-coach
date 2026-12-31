"""The web console: one page, a small JSON API and Server-Sent Events, for a phone or laptop next to the bar.

Two things can stand behind it. `Sandbox` plays the demo cup on a simulated clock, with the offline rules and a memory
that is gone afterwards, so anyone can click through a brew without hardware. `LiveConsole` watches the engine that
`live` or `serve-web` is running: the main loop hands it one picture of the engine per turn, and what is clicked goes
back into the loop's queue, so the engine still has a single owner.

It listens on 127.0.0.1 unless told otherwise. There is no login; what a web page elsewhere could reach through the
visitor's browser is refused by the Host, Origin and Content-Type checks. Nothing here can tare or stop the scale.
"""
from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import os
import queue
import re
import threading
import time
from contextlib import suppress
from dataclasses import asdict
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import submission, sync
from .engine.coach import CoachEngine
from .engine.jobs import ReplayJobs
from .evidence import explain
from .hal.board import resolve_touch
from .hal.display import HEIGHT, WIDTH, layout, stdlib_measure, to_svg
from .hal.scale import load_replay
from .harness import describe_bean, describe_reading, describe_recipe
from .models import TASTE_WORDS, Phase
from .providers import get_provider
from .session import DEMO, TICK_MS, play
from .store import BrewStore

PORT = 8766
PAGE = Path(__file__).with_name("web") / "index.html"
MAX_BODY, MAX_WORDS, MAX_STREAMS, MAX_AUDITS = 4_000, 200, 8, 20
SHOWN = 12  # the newest model calls and sentences in one state
PUBLISH_S = 0.2  # five pictures a second are enough for the page, and leave the 10 Hz scale loop alone
AUDIT_NAME = re.compile(r"\d{8}-\d{6}\.json")
PLAIN = ("scan", "start", "next", "cancel")
ACTIONS = (*PLAIN, "taste", "touch", "voice_text", "run_demo_step", "reset_sandbox")


def snapshot(engine: CoachEngine, now_ms: int, *, dry_run: bool = True) -> dict:
    """Everything the page shows. Plain values only: it is serialised on another thread."""
    view, trail = engine.view(now_ms), engine.trail()
    stamp, frame = engine.reading or (0, None)
    reading = describe_reading(frame, now_ms - stamp if frame else None)
    if engine.phase is Phase.POST_BREW_REVIEW:  # so that the coffee bed gets the points it cost, as in the saved audit
        trail["score"] = asdict(engine.advice()[0])
    calls = explain(trail)[-SHOWN:]
    return {
        "phase": view.phase.value, "banner": view.banner, "level": view.level, "stage": view.stage, "state": view.state, "eye": view.eye, "eye_level": view.eye_level,
        "credit": view.credit, "scores": view.scores, "taste": view.taste,
        "svg": to_svg(layout(view, measure=stdlib_measure)), "buttons": [{"action": b.action, "text": b.text, "x": b.x, "y": b.y, "w": b.w, "h": b.h} for b in view.buttons],
        "scale": reading, "bean": describe_bean(engine.bean), "recipe": describe_recipe(engine.recipe), "memory": engine.brief,
        "provider": engine.provider.name if engine.provider else "none",
        "model_calls": [{"role": c["role"], "model": engine.provider.credit(c["role"]) if engine.provider.name == "offline" else c["model"], "reason": c["reason"],
                         "t_ms": c["t_ms"], "latency_ms": c["latency_ms"], "saw": c["saw"], "changed": c["changed"], "error": c["error"]} for c in reversed(calls)],
        "cues": [{"t_ms": c["t_ms"], "timer_ms": c["timer_ms"], "text": c["text"], "level": c["level"]} for c in reversed(trail["cues"][-SHOWN:])],
        "safety": {"dry_run": dry_run, "sync_write": not dry_run and os.environ.get(sync.SWITCH) == "1"}}


class Console:
    """What the HTTP side needs from whatever is behind it."""

    mode = ""
    store: BrewStore | None = None

    def state(self) -> dict:
        raise NotImplementedError

    def act(self, action: str, args: dict) -> dict:
        """`{"did": …}`, or RuntimeError with a sentence for the person who clicked."""
        raise NotImplementedError

    def audits(self) -> dict[str, dict]:
        """Finished cups by name, newest first."""
        raise NotImplementedError

    def _translate(self, phase: Phase, action: str, args: dict, *, can_listen: bool, can_scan: bool) -> str:
        """A click on the picture of the screen goes through the same hit test as a finger on the real one."""
        if action == "touch":
            x, y = args.get("x"), args.get("y")
            if not all(type(v) in (int, float) and 0 <= v < limit for v, limit in ((x, WIDTH), (y, HEIGHT))):
                raise RuntimeError("触摸位置要在 640×480 之内")
            return resolve_touch(phase, int(x), int(y), args.get("long") is True, can_listen=can_listen, can_scan=can_scan)
        if action == "taste":
            if args.get("verdict") not in TASTE_WORDS:
                raise RuntimeError(f"口感只能是 {'、'.join(TASTE_WORDS)}")
            if phase is not Phase.POST_BREW_REVIEW:
                raise RuntimeError("冲完之后才能记口感")
            return f"taste:{args['verdict']}"
        return action


def _words(args: dict) -> str:
    text = args.get("text")
    if not isinstance(text, str) or not text.strip():
        raise RuntimeError("先写一句话")
    return " ".join(text.split())[:MAX_WORDS]


class Sandbox(Console):
    """The demo cup, one sentence at a time. A second run of it starts from what the first one learned."""

    mode = "sandbox"
    AFTER_MS = 4000  # simulated time a click may take until the coach answers

    def __init__(self) -> None:
        if not DEMO.exists():
            raise RuntimeError("沙盒用的示例记录只在源码仓库里，git clone 之后再运行")
        self._records, self._lock = load_replay(DEMO), threading.Lock()
        self._reset()

    def _reset(self) -> None:
        self.store = BrewStore()
        self._engine = CoachEngine(get_provider("offline"), ReplayJobs(), session="sandbox", store=self.store, can_listen=True)
        self._now, self._began, self._at, self._cups = 0, 0, 0, []
        self._state: dict | None = None  # drawn once per click, however many pages are open

    def _step(self) -> list:
        """A tenth of a second."""
        engine = self._engine
        while self._at < len(self._records) and self._began + self._records[self._at]["t"] <= self._now:
            record = self._records[self._at]
            self._at += 1
            settled = "touch" in record and engine.phase is not Phase.IDLE or "voice" in record and engine.phase is Phase.POST_BREW_REVIEW and engine.taste
            if not settled:  # what the visitor has done already is not done again by the recording
                play(engine, record, self._now, DEMO.parent)
        cues = engine.tick(self._now)
        self._now += TICK_MS
        if engine.completed:
            self._cups += engine.completed
            engine.completed.clear()
        return cues

    def _rewind(self) -> None:
        self._began, self._at = self._now, 0

    def _demo_step(self) -> dict:
        engine, over = self._engine, self._began + self._records[-1]["t"] + 6000
        if self._now > over:  # the recording has ended: put the cup away and take the next one
            engine.on_touch("next" if engine.phase is Phase.POST_BREW_REVIEW else "cancel", self._now)
            self._step()
            self._rewind()
            return {"did": "cup_done"}
        while self._now <= over:
            if self._step():
                return {"did": "cue"}
        return {"did": "end"}

    def state(self) -> dict:
        with self._lock:
            if self._state is None:
                total = self._records[-1]["t"]
                self._state = {"mode": self.mode, "now_ms": self._now, **snapshot(self._engine, self._now),
                               "demo": {"at_s": round(min(self._now - self._began, total) / 1000), "total_s": round(total / 1000), "cup": len(self._cups) + 1}}
            return self._state

    def act(self, action: str, args: dict) -> dict:
        with self._lock:
            engine, self._state = self._engine, None
            if action == "reset_sandbox":
                self.store.close()
                self._reset()
                return {"did": action}
            if action == "run_demo_step":
                return self._demo_step()
            if action == "voice_text":
                engine.on_voice(_words(args), self._now)
            else:
                action = self._translate(engine.phase, action, args, can_listen=True, can_scan=True)
                if action in ("", "listen"):
                    return {"did": action}
                engine.on_touch(action, self._now)
            for _ in range(self.AFTER_MS // TICK_MS):
                if self._step():
                    break
            if engine.phase is Phase.IDLE:
                self._rewind()
            return {"did": action}

    def audits(self) -> dict[str, dict]:
        with self._lock:
            return {f"sandbox-{i + 1}": cup for i, cup in reversed(list(enumerate(self._cups)))}


class LiveConsole(Console):
    """Watches the engine of `session.run_live`: `publish` is its `on_view`, `typed` is its keyboard."""

    mode = "live"

    def __init__(self, store: BrewStore | None, runs: Path, *, dry_run: bool = True, typed: queue.SimpleQueue[str] | None = None, can_listen: bool = False) -> None:
        self.store, self._runs, self._dry_run, self.typed, self._can_listen = store, runs, dry_run, typed or queue.SimpleQueue(), can_listen
        self._state: dict | None = None
        self._made = self._asked = -1e9
        self._fresh = threading.Event()
        self._phase, self._can_see = Phase.IDLE, False

    def publish(self, now_ms: int, engine: CoachEngine) -> None:
        self._phase, self._can_see = engine.phase, engine.provider is not None
        now = time.monotonic()
        if now - self._made >= PUBLISH_S and now - self._asked < 3:  # with no page open the brewing loop pays nothing
            self._state = {"mode": self.mode, "now_ms": now_ms, **snapshot(engine, now_ms, dry_run=self._dry_run)}
            self._made = time.monotonic()
            self._fresh.set()

    def state(self) -> dict:
        self._asked = time.monotonic()
        if self._asked - self._made > 1:
            self._fresh.clear()
            if not self._fresh.wait(3):
                raise RuntimeError("教练还没准备好，或者正忙")
        return self._state

    def act(self, action: str, args: dict) -> dict:
        if action in ("run_demo_step", "reset_sandbox"):
            raise RuntimeError("这是真实冲煮，只有沙盒能播放示例")
        if action == "voice_text":
            if not self._can_see:
                raise RuntimeError("没有接模型，听不懂文字")
            words = _words(args)
            self.typed.put(f"“{words}”" if words in (*PLAIN, "listen") or words.startswith("taste:") else words)  # said, not pressed
        elif action := self._translate(self._phase, action, args, can_listen=self._can_listen, can_scan=self._can_see):
            self.typed.put(action)
        return {"did": action}

    def audits(self) -> dict[str, dict]:
        found = {}
        for file in sorted((p for p in self._runs.glob("*.json") if AUDIT_NAME.fullmatch(p.name)), reverse=True)[:MAX_AUDITS]:
            with suppress(OSError, ValueError):  # half written, or not ours
                audit = json.loads(file.read_text(encoding="utf-8"))
                if isinstance(audit, dict) and str(audit.get("schema", "")).startswith("shared-pour-coach/audit@"):
                    found[file.stem] = audit
        return found


def _brief(name: str, audit: dict) -> dict:
    score = audit["score"]
    return {"name": name, "bean": (audit["bean"] or {}).get("name", ""), "provider": audit["provider"], "reason": audit["brew"]["reason"],
            "score": score["bloom"] + score["flow"] + score["finish"], "next_cup": audit["next_cup"], "calls": len(audit["model_calls"])}


def _inspect(name: str, audit: dict) -> dict:
    calls = [{k: c[k] for k in ("role", "model", "reason", "t_ms", "latency_ms", "saw", "changed", "error")} for c in explain(audit)]
    return _brief(name, audit) | {"reasons": audit["score"]["reasons"], "held_ms": audit["brew"]["held_ms"], "cues": audit["cues"], "model_calls": calls}


@lru_cache(1)
def _page() -> tuple[bytes, str]:
    """The page, and a policy that runs only the script inside it."""
    html = PAGE.read_bytes()
    script = base64.b64encode(hashlib.sha256(re.search(rb"<script>(.*?)</script>", html, re.S)[1]).digest()).decode()
    return html, (f"default-src 'none'; script-src 'sha256-{script}'; style-src 'unsafe-inline'; img-src data:; connect-src 'self'; "
                  "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


class _Handler(BaseHTTPRequestHandler):
    timeout = 10  # a client that never finishes its request must not hold a thread for ever

    def do_GET(self) -> None:
        if not self._ours():
            return self._reply(403, {"error": "只接受用本机地址打开的页面"})
        url, console = urlsplit(self.path), self.server.console
        try:
            if url.path == "/":
                html, policy = _page()
                return self._send(200, html, "text/html; charset=utf-8", {"Content-Security-Policy": policy})
            if url.path == "/api/state":
                return self._reply(200, console.state())
            if url.path == "/api/events":
                return self._stream()
            if url.path == "/api/history":
                return self._history(parse_qs(url.query).get("audit", [""])[0])
            if url.path == "/api/export-submission":
                return self._reply(200, submission.build(console.store if console.mode != "sandbox" else None))  # a made-up cup is no evidence
        except RuntimeError as e:
            return self._reply(503, {"error": str(e)})
        self._reply(404, {"error": "没有这个地址"})

    def do_POST(self) -> None:
        size = self.headers.get("Content-Length") or "0"
        if not self._ours() or not self._same_origin():
            return self._reply(403, {"error": "只接受这个页面自己发出的操作"})
        if self.path != "/api/action":
            return self._reply(404, {"error": "没有这个地址"})
        if self.headers.get_content_type() != "application/json":  # a form on another site cannot send this without asking first
            return self._reply(415, {"error": "请求要用 application/json"})
        if not size.isdecimal() or int(size) > MAX_BODY:
            return self._reply(413, {"error": "请求太大"})
        try:
            args = json.loads(self.rfile.read(int(size)))
        except ValueError:
            return self._reply(400, {"error": "请求正文不是 JSON"})
        if not isinstance(args, dict) or args.get("action") not in ACTIONS:
            return self._reply(400, {"error": f"action 只能是 {'、'.join(ACTIONS)}"})
        try:
            self._reply(200, self.server.console.act(args["action"], args))
        except RuntimeError as e:
            self._reply(409, {"error": str(e)})

    def _ours(self) -> bool:
        """Another site can point its own name at this address (DNS rebinding), but then that name is in `Host`."""
        try:
            host = urlsplit(f"//{self.headers.get('Host') or ''}").hostname or ""
            return host in ("localhost", self.server.host) or bool(ipaddress.ip_address(host))
        except ValueError:
            return False

    def _same_origin(self) -> bool:
        """Browsers name the page behind every POST. curl and scripts on this machine send neither header."""
        origin = self.headers.get("Origin")
        return (origin is None or origin == f"http://{self.headers['Host']}") and self.headers.get("Sec-Fetch-Site") in (None, "same-origin")

    def _history(self, name: str) -> None:
        audits, store = self.server.console.audits(), self.server.console.store
        if name:
            return self._reply(200, _inspect(name, audits[name])) if name in audits else self._reply(404, {"error": "没有这份审计记录"})
        cups = [{k: c[k] for k in ("id", "at_ms", "bean", "process", "dose_g", "water_g", "duration_ms", "held_ms", "score", "taste", "next_cup", "visual_issues")}
                for c in (store.history(50) if store else [])]
        self._reply(200, {"cups": cups, "beans": store.progress() if store else [], "audits": [_brief(n, a) for n, a in audits.items()],
                          "error": store.error if store else ""})

    def _stream(self) -> None:
        """The state again whenever it changes. The page asks for /api/state instead when all places are taken."""
        server = self.server
        if not server.streams.acquire(blocking=False):
            return self._reply(503, {"error": "同时打开的页面太多"})
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            last, sent = "", time.monotonic()
            while not server.closing.wait(PUBLISH_S):
                with suppress(RuntimeError):  # not ready yet
                    text = json.dumps(server.console.state(), ensure_ascii=False)
                    if text != last:
                        self.wfile.write(f"data: {text}\n\n".encode())
                        last, sent = text, time.monotonic()
                if time.monotonic() - sent > 10:  # otherwise a page that has been closed is never noticed
                    self.wfile.write(b": still here\n\n")
                    sent = time.monotonic()
        except OSError:
            pass  # the page was closed
        finally:
            server.streams.release()

    def _reply(self, status: int, body: dict) -> None:
        self._send(status, json.dumps(body, ensure_ascii=False).encode(), "application/json; charset=utf-8", {})

    def _send(self, status: int, data: bytes, kind: str, headers: dict[str, str]) -> None:
        with suppress(OSError):  # the page was closed before the answer
            self.send_response(status)
            for name, value in {"Content-Type": kind, "Content-Length": str(len(data)), "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
                                "Referrer-Policy": "no-referrer", **headers}.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(data)

    def log_message(self, *args) -> None:
        pass


class WebServer(ThreadingHTTPServer):
    daemon_threads, block_on_close = True, False  # an open event stream must not hold up the exit

    def __init__(self, console: Console, host: str = "127.0.0.1", port: int = PORT) -> None:
        self.console, self.host, self.closing, self.streams = console, host, threading.Event(), threading.BoundedSemaphore(MAX_STREAMS)
        super().__init__((host, port), _Handler)

    def start(self) -> WebServer:
        """Serve in the background, next to a loop that has the main thread."""
        threading.Thread(target=self.serve_forever, kwargs={"poll_interval": 0.1}, name="web", daemon=True).start()
        return self

    def close(self) -> None:
        self.closing.set()
        self.shutdown()
        with suppress(OSError):
            self.server_close()

    @property
    def url(self) -> str:
        return f"http://{'127.0.0.1' if self.host in ('', '0.0.0.0') else self.host}:{self.server_port}"
