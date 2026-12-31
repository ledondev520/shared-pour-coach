"""Local stand-ins: servers on 127.0.0.1, drivers that are not installed here, and commands on PATH."""
from __future__ import annotations

import ast
import base64
import hashlib
import io
import json
import os
import re
import socket
import sys
import threading
import time
import wave
from contextlib import contextmanager, suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "eval"), str(ROOT / "tools")]
KEY = "test-key-not-real"

if sys.version_info < (3, 11):  # no tomllib yet, and the redline tests read one list from pyproject.toml; unittest loads this file before them
    sys.modules.setdefault("tomllib", SimpleNamespace(loads=lambda text: {
        "project": {"dependencies": ast.literal_eval(re.search(r"^dependencies = (\[.*?\])", text, re.M | re.S)[1])}}))


def wav(pcm: bytes = b"\1\0" * 480, rate: int = 48_000, streamed: bool = False) -> bytes:
    """A 16-bit mono WAV; `streamed` puts 0xFFFFFFFF where VoxCPM2 does."""
    out = io.BytesIO()
    with wave.open(out, "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(rate)
        f.writeframes(pcm)
    data = bytearray(out.getvalue())
    if streamed:
        data[4:8] = data[40:44] = b"\xff" * 4
    return bytes(data)


def sse(audio: bytes, chunk: int = 100, done: bool = True, field: str = "audio") -> bytes:
    events = [{"type": "speech.audio.delta", field: base64.b64encode(audio[i:i + chunk]).decode()} for i in range(0, len(audio), chunk)]
    if done:
        events.append({"type": "speech.audio.done"})
    return b"".join(b"event: x\r\ndata: " + json.dumps(e).encode() + b"\r\n\r\n" for e in events)


class Reply:
    def __init__(self, body: bytes | dict, status: int = 200, kind: str = "application/json", headers: dict | None = None) -> None:
        self.body = json.dumps(body, ensure_ascii=False).encode() if isinstance(body, dict) else body
        self.status, self.kind, self.headers = status, kind, headers or {}


def chat(text: str) -> Reply:
    return Reply({"choices": [{"message": {"content": text}}]})


@contextmanager
def http_server(answer):
    """Serve `answer(method, path, headers, body) -> Reply`; yields (base url, list of requests)."""
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def _serve(self) -> None:
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            body = json.loads(raw) if raw else None
            requests.append((self.command, self.path, dict(self.headers), body))
            reply = answer(self.command, self.path, dict(self.headers), body)
            self.send_response(reply.status)
            self.send_header("Content-Type", reply.kind)
            self.send_header("Content-Length", str(len(reply.body)))
            for name, value in reply.headers.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(reply.body)

        do_GET = do_POST = _serve

        def log_message(self, *args) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", requests
    finally:
        server.shutdown()
        server.server_close()


class Peer:
    """The server side of one WebSocket connection."""

    def __init__(self, sock: socket.socket) -> None:
        self.sock, self.request, self.got = sock, "", []

    def upgrade(self, status: str = "101 Switching Protocols") -> None:
        data = b""
        while b"\r\n\r\n" not in data:
            data += self.sock.recv(4096)
        self.request = data.decode()
        nonce = next(line.split(": ")[1] for line in self.request.split("\r\n") if line.startswith("Sec-WebSocket-Key"))
        accept = base64.b64encode(hashlib.sha1((nonce + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
        self.sock.sendall(f"HTTP/1.1 {status}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: {accept}\r\n\r\n".encode())

    @staticmethod
    def frame(payload: bytes, opcode: int = 1, final: bool = True) -> bytes:
        size = len(payload)
        length = bytes([size]) if size < 126 else b"\x7e" + size.to_bytes(2, "big") if size < 65_536 else b"\x7f" + size.to_bytes(8, "big")
        return bytes([(0x80 if final else 0) | opcode]) + length + payload

    def send(self, *events: dict) -> None:
        for event in events:
            self.sock.sendall(self.frame(json.dumps(event, ensure_ascii=False).encode()))

    def _exactly(self, n: int) -> bytes:
        data = b""
        while len(data) < n:
            chunk = self.sock.recv(n - len(data))
            if not chunk:
                raise ConnectionError
            data += chunk
        return data

    def receive(self) -> dict:
        """The next JSON message; also proves that the client masks its frames correctly."""
        while True:
            head, size = self._exactly(2)
            assert size & 0x80, "client frames must be masked"
            size &= 0x7F
            size = int.from_bytes(self._exactly(2 if size == 126 else 8), "big") if size > 125 else size
            mask, body = self._exactly(4), self._exactly(size)
            text = bytes(b ^ mask[i % 4] for i, b in enumerate(body))
            if head & 0x0F == 1:
                self.got.append(json.loads(text))
                return self.got[-1]
            self.got.append({"opcode": head & 0x0F, "payload": text})


@contextmanager
def ws_server(script):
    """Run `script(peer)` for each connection; yields (ws url, list of peers). Errors in the script surface at the end."""
    listener, peers, errors, stopping = socket.create_server(("127.0.0.1", 0)), [], [], threading.Event()
    listener.settimeout(0.1)

    def serve() -> None:
        while not stopping.is_set():
            try:
                sock, _ = listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            with sock:
                peers.append(Peer(sock))
                try:
                    script(peers[-1])
                except (ConnectionError, OSError):
                    pass  # the client left, as it should
                except Exception as e:
                    errors.append(e)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield f"ws://127.0.0.1:{listener.getsockname()[1]}/v1/realtime", peers
    finally:
        stopping.set()
        with suppress(OSError):
            listener.shutdown(socket.SHUT_RDWR)
        listener.close()
        thread.join(5)
    if errors:
        raise errors[0]


def environment(**values: str):
    """Only these SHARED_POUR_* and MAP_* variables, whatever the developer has set."""
    kept = {k: v for k, v in os.environ.items() if not k.startswith(("SHARED_POUR_", "MAP_"))}
    return mock.patch.dict(os.environ, kept | values, clear=True)


def driver(name: str, **members):
    """Pretend that an optional module is installed; without members, that it is not."""
    return mock.patch.dict(sys.modules, {name: SimpleNamespace(**members) if members else None})


def commands(folder: Path, **scripts: str):
    """PATH holds only these shell scripts, plus the few tools they may use themselves."""
    folder.mkdir(parents=True, exist_ok=True)
    for name, body in scripts.items():
        (folder / name).write_text("#!/bin/sh\nPATH=/usr/bin:/bin\n" + body)
        (folder / name).chmod(0o755)
    return mock.patch.dict(os.environ, {"PATH": str(folder)})


def wait_until(condition, timeout_s: float = 5.0):
    """Threads are fast but not instant; returns what the condition returned, or fails the test."""
    deadline = time.monotonic() + timeout_s
    while not (value := condition()):
        if time.monotonic() > deadline:
            raise AssertionError("it never happened")
        time.sleep(0.002)
    return value


def status(**changes) -> dict:
    """The live status payload's shape with made-up values; the real one holds guests' names and notes."""
    return {
        "latest": {"timer_ms": 65_000, "weight_cg": 13_900, "flow_cgps": 430, "battery_pct": 60, "received_ms": 1_000_000},
        "has_hardware_scale": True, "stats": {"total": 26, "liked": 2, "beans": 7},
        "active_bean": {
            "id": 7, "name": "示例日晒", "roaster": "示例烘焙", "origin": "埃塞俄比亚", "variety": "原生种", "process": "日晒", "roast_date": "2026-12-12",
            "notes": "蓝莓、红茶", "remaining_g": 80.0, "remaining_cups": 4, "freshness_stage": "peak", "freshness_label": "黄金赏味峰",
            "recipe": {"dose_g": 15, "water_g": 240, "ratio": "1:16", "temp_c": "91-92°C", "grind": "中细", "target_time": "2:20 - 2:40",
                       "steps": ["0:00 注水至 38 克闷蒸", "0:30 注水至 140 克", "1:15 注水至 240 克"], "tip": "水流收在中心"},
            "recipe_note": "", "sensory_summary": {"notes": [{"name": "某位客人写的话", "count": 1}]}},
        "pending_dose": None, "running_brew_id": None, "now_ms": 1_000_500,
        "guest_name": "某位客人", "guest": {"client_id": "abc", "name": "某位客人"}, "space": {"id": 1, "owner_name": "某位店主"}} | changes
