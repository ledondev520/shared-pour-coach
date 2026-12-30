"""One spoken question to MiniCPM-o over MAP's realtime WebSocket, with the standard library only.

Protocol version 5 as described by the official PineaCAM notes and by two public clients that ran against
the real service (visithink/device-bridge, thomas-yanxin/YRobot). This client has only met the mock server
in tests/, so the first session on real hardware is a bring-up step, see README.

The answer comes back as text and our own speaker says it: that keeps the half-duplex rule in one place.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import time
from array import array
from collections.abc import Iterable, Iterator
from itertools import count
from urllib.parse import quote, urlsplit

from ..net import tls_context
from . import Answer, ProviderError, parse

STEP_S = 1.0  # no sign of life for this long and the caller falls back
UNIT, UNIT_S = 16_000, 1.0  # samples and pace: the service wants exactly one second per second, silence included
WAIT_UNITS, REPLY_UNITS = 3, 12  # seconds after the question: for the first word, and for the whole reply
MAX_MESSAGE = 4_000_000
_GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

TOOL = {"type": "function", "function": {
    "name": "coach_action", "description": "对方要改配方、控制流程，或在描述咖啡喝起来的味道时调用；只是提问就直接回答。",
    "parameters": {"type": "object", "required": ["action", "said"], "properties": {
        "action": {"type": "string", "enum": [name for name in parse.ACTIONS if name != "ask"]},
        "value": {"type": "number", "description": "克、段数或摄氏度，没有就不填"},
        "said": {"type": "string", "description": "对方的原话"}}}}}


class WebSocket:
    """RFC 6455 from the client side, JSON messages only."""

    def __init__(self, url: str, key: str) -> None:
        target = urlsplit(url)
        secure = target.scheme == "wss"
        nonce = base64.b64encode(os.urandom(16))
        self._buffer, self._message = bytearray(), bytearray()
        self._sock = socket.create_connection((target.hostname, target.port or (443 if secure else 80)), STEP_S)
        try:
            if secure:
                self._sock = tls_context().wrap_socket(self._sock, server_hostname=target.hostname)
            self._sock.sendall((f"GET {target.path}?{target.query} HTTP/1.1\r\nHost: {target.netloc}\r\nUpgrade: websocket\r\n"
                                f"Connection: Upgrade\r\nSec-WebSocket-Version: 13\r\nSec-WebSocket-Key: {nonce.decode()}\r\n"
                                f"Authorization: Bearer {key}\r\n\r\n").encode("latin-1"))
            deadline = time.monotonic() + STEP_S
            while b"\r\n\r\n" not in self._buffer:
                if not self._fill(deadline):
                    raise ProviderError("语音服务没有响应")
            head, _, rest = bytes(self._buffer).partition(b"\r\n\r\n")
            self._buffer[:] = rest
            status = head.split(b" ", 2)[1].decode("latin-1") if head.startswith(b"HTTP/1.") else ""
            if status != "101":
                raise ProviderError(f"语音服务拒绝连接: HTTP {status[:3] or '?'}", int(status) if status.isdecimal() else 0)
            if base64.b64encode(hashlib.sha1(nonce + _GUID).digest()) not in head:
                raise ProviderError("语音服务的握手不对")
        except BaseException:
            self._sock.close()
            raise

    def _fill(self, deadline: float) -> bool:
        """Read what has arrived; False when the deadline passed first. Half a frame stays in the buffer."""
        left = deadline - time.monotonic()
        if left <= 0:
            return False
        self._sock.settimeout(left)
        try:
            chunk = self._sock.recv(65_536)
        except TimeoutError:
            return False
        if not chunk:
            raise ProviderError("语音连接断开")
        self._buffer += chunk
        return True

    def _frame(self) -> tuple[bool, int, bytes] | None:
        b, at = self._buffer, 2
        if len(b) < 2:
            return None
        size = b[1]  # a server never sets the mask bit, so anything above 127 is not a WebSocket frame
        if size in (126, 127):
            at = 4 if size == 126 else 10
            if len(b) < at:
                return None
            size = int.from_bytes(b[2:at], "big")
        elif size > 127:
            raise ProviderError("语音服务的数据帧不对")
        if size > MAX_MESSAGE:
            raise ProviderError("语音服务的消息太大")
        if len(b) < at + size:
            return None
        frame = bool(b[0] & 0x80), b[0] & 0x0F, bytes(b[at:at + size])
        del b[:at + size]
        return frame

    def receive(self, timeout_s: float) -> dict | None:
        """The next event, or None if no complete one arrived in time."""
        deadline = time.monotonic() + timeout_s
        while True:
            frame = self._frame()
            if frame is None:
                if not self._fill(deadline):
                    return None
                continue
            final, opcode, payload = frame
            if opcode == 0x8:
                raise ProviderError("语音服务结束了会话")
            if opcode == 0x9:
                self._send(0xA, payload)
            if opcode > 0x2:
                continue
            self._message += payload
            if len(self._message) > MAX_MESSAGE:
                raise ProviderError("语音服务的消息太大")
            if final:
                message, self._message = bytes(self._message), bytearray()
                try:
                    event = json.loads(message)
                except ValueError:
                    raise ProviderError("语音服务的消息不是 JSON") from None
                if isinstance(event, dict):
                    return event

    def send(self, event: dict) -> None:
        self._send(0x1, json.dumps(event, ensure_ascii=False).encode())

    def _send(self, opcode: int, payload: bytes) -> None:
        size, mask = len(payload), os.urandom(4)
        length = bytes([0x80 | size]) if size < 126 else b"\xfe" + size.to_bytes(2, "big") if size < 65_536 else b"\xff" + size.to_bytes(8, "big")
        # XOR over one big integer: masking 160 KB byte by byte would take the board's CPU a tenth of a second.
        masked = int.from_bytes(payload, "big") ^ int.from_bytes((mask * (size // 4 + 1))[:size], "big")
        self._sock.settimeout(STEP_S)
        self._sock.sendall(bytes([0x80 | opcode]) + length + mask + masked.to_bytes(size, "big"))

    def close(self) -> None:
        try:
            self.send({"type": "session.close", "reason": "user_stop"})
            self._send(0x8, b"\x03\xe8")
        except OSError:
            pass  # the other side is gone already
        self._sock.close()


def ask(url: str, key: str, model: str, prompt: str, audio: Iterable[bytes], picture: bytes | None = None) -> Answer:
    """Stream the question while it is being spoken and return the reply, or the action it asked for.

    `picture` is a JPEG. shortcut: picture and readings are those from when the question began; refresh
    them per second if questions about fast changes turn out to matter.
    """
    mode = "video" if picture else "audio"  # one picture per second or none at all; fixed for the whole session
    try:
        ws = WebSocket(f"{url}?model={quote(model)}&mode={mode}", key)
        try:
            _expect(ws, "session.queue_done")
            ws.send({"type": "session.init", "payload": {
                "fc_duplex": True, "protocol_version": "5", "generate_audio": False, "config": {"decoding_policy": "constrained_decoding"},
                "system": {"segments": [{"kind": "text", "text": prompt}], "tools": [TOOL]}}})
            _expect(ws, "session.created")
            return _converse(ws, _units(audio), picture)
        finally:
            ws.close()
    except OSError as e:
        raise ProviderError(f"连不上语音服务: {type(e).__name__}") from None


def _check(event: dict) -> str:
    kind = str(event.get("type"))
    if kind in ("error", "session.closed"):
        detail = event.get("error") if isinstance(event.get("error"), dict) else event
        raise ProviderError(f"语音服务报错: {str(detail.get('message') or detail.get('reason') or kind)[:120]}")
    return kind


def _expect(ws: WebSocket, wanted: str) -> None:
    deadline = time.monotonic() + STEP_S
    while (event := ws.receive(deadline - time.monotonic())) is not None:
        if _check(event) == wanted:
            return
    raise ProviderError(f"{STEP_S:g} 秒内没有等到 {wanted}")


def _units(audio: Iterable[bytes]) -> Iterator[bytes]:
    """Regroup S16 PCM into whole seconds; the last one is filled up with silence."""
    held = b""
    for chunk in audio:
        held += chunk
        while len(held) >= UNIT * 2:
            yield held[:UNIT * 2]
            held = held[UNIT * 2:]
    if held:
        yield held.ljust(UNIT * 2, b"\0")


def _float32(pcm: bytes) -> str:
    """S16 to the float32 the service wants. Both are little-endian, like every machine this runs on."""
    return base64.b64encode(array("f", (v / 32768 for v in array("h", pcm))).tobytes()).decode()


def _merge(heard: str, full: str) -> str:
    """`full_text` repeats either the whole reply or only its last second."""
    if full in heard:
        return heard
    overlap = next(n for n in range(min(len(heard), len(full)), -1, -1) if heard.endswith(full[:n]))
    return heard + full[overlap:]


def _converse(ws: WebSocket, units: Iterator[bytes], picture: bytes | None) -> Answer:
    extra = {"video_frames": [base64.b64encode(picture).decode()]} if picture else {}
    silence = _float32(bytes(UNIT * 2))
    heard, reply, silent, calling = "", "", 0, False
    for number in count(1):
        unit = next(units, None)
        if unit is None:
            silent += 1
        else:
            heard = reply = ""  # the question goes on, so what the model said so far was not the answer
        if reply and not calling:
            return Answer(reply)
        if silent > (REPLY_UNITS if heard or calling else WAIT_UNITS):
            raise ProviderError("没有等到回答")
        ws.send({"type": "input.append", "input": {"input_id": f"unit_{number:06d}", "sample_rate": UNIT,
                                                   "audio_base64": silence if unit is None else _float32(unit), **extra}})
        sent, alive = time.monotonic(), False
        while (event := ws.receive(sent + UNIT_S - time.monotonic())) is not None:
            kind, alive = _check(event), True
            if kind == "response.tool_call.done":
                return _tool_answer(event)
            if kind == "response.tool_call.begin":
                calling = True
            elif kind == "response.spoken.delta":
                heard += "".join(str(s.get("text") or "") for s in event.get("steps") or [] if s.get("kind") == "text")
            elif kind == "response.spoken.end" and event.get("reason") in ("turn_eos", "listen"):
                reply, heard = _merge(heard, str(event.get("full_text") or "")).strip() or reply, ""
            elif kind == "response.unit.committed" and reply and silent and not calling:
                return Answer(reply)  # not before the commit: a tool call of the same second would be lost, and the promise with it
        if not alive:
            raise ProviderError(f"语音服务 {STEP_S:g} 秒没有回应")
    raise AssertionError  # count() never ends


def _tool_answer(event: dict) -> Answer:
    call = event.get("call") if isinstance(event.get("call"), dict) else {}
    raw = call.get("arguments")
    try:
        raw = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        raw = None
    action = parse.action(json.dumps(raw)) if isinstance(raw, dict) else None
    if event.get("error") or action is None or action.name == "ask":  # "ask" stands for a command we do not have
        raise ProviderError("语音指令没听懂")
    return Answer("", str(raw.get("said") or "")[:200], action)
