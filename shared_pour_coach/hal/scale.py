"""BOOKOO Themis Ultra: frame codec and three interchangeable sources.

Mode A `ble_direct`        this machine holds the scale's Bluetooth link (needs `bleak`)
Mode B `shared_pour_poll`  read-only GET of the shared-pour status API while the ESP32 holds the scale
Mode C `replay`            recorded JSONL

The scale accepts one Bluetooth connection, so A and the ESP32 bridge exclude each other. Only mode A
can write, only the two commands below, and only when it was built with `dry_run=False`.
"""
from __future__ import annotations

import asyncio
import http.client
import http.cookiejar
import json
import queue
import threading
import time
import urllib.request
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from functools import reduce
from operator import xor
from pathlib import Path

from .. import recipe
from ..models import BeanCard, ScaleFrame
from ..net import BAR_URL, bar_url, opener
from . import clock_ms

DEVICE_PREFIX = "BOOKOO_SC_U"
SERVICE_UUID = "00000ffe-0000-1000-8000-00805f9b34fb"
WEIGHT_UUID = "0000ff11-0000-1000-8000-00805f9b34fb"
COMMAND_UUID = "0000ff12-0000-1000-8000-00805f9b34fb"
STOP_TIMER = bytes.fromhex("030a0500000c")  # both from the manufacturer's published protocol
TARE = bytes.fromhex("030a01000008")
COMMANDS = {STOP_TIMER: "停止计时", TARE: "去皮"}

STATUS_URL = f"{BAR_URL}/api/status"
STALE_MS = 30_000  # upstream calls the scale offline after this long
EVENT_STOP, EVENT_START = 0, 1


def status_url() -> str:
    return bar_url("/api/status")


# --- codec -------------------------------------------------------------------------------------

def _signed(b: bytes, sign: int, end: int) -> int:
    value = int.from_bytes(b[sign + 1:end], "big")
    if b[sign] == ord("+"):
        return value
    if b[sign] == ord("-"):
        return -value
    raise ValueError("bad sign byte")


def _optional_signed(b: bytes, sign: int, end: int) -> int | None:
    return _signed(b, sign, end) if any(b[sign:end]) else None


def decode(raw: bytes | str) -> ScaleFrame:
    """Decode one notification. ValueError means "not a BOOKOO frame".

    A frame with a valid checksum but unknown type or out-of-range fields is kept as `unknown`:
    firmware updates may add frames, and losing them would hide that.
    """
    b = bytes.fromhex(raw) if isinstance(raw, str) else bytes(raw)
    if len(b) != 20 or b[0] != 0x03 or reduce(xor, b) != 0:
        raise ValueError("not a 20-byte BOOKOO frame with a valid checksum")
    try:
        if b[1] == 0x0B and b[5] in (1, 2) and b[13] <= 100:
            return ScaleFrame("weight", b.hex(), timer_ms=int.from_bytes(b[2:5], "big"), weight_cg=_signed(b, 6, 10),
                              flow_cgps=_signed(b, 10, 13), battery_pct=b[13])
        if b[1] == 0x0D and b[2] <= 4:
            return ScaleFrame("event", b.hex(), event=b[2], timer_ms=int.from_bytes(b[3:6], "big"),
                              weight_cg=_optional_signed(b, 6, 10), result_centi=_optional_signed(b, 10, 13))
        if b[1] == 0x0F:
            return ScaleFrame("powder", b.hex(), powder_cg=_optional_signed(b, 2, 6))
    except ValueError:
        pass
    return ScaleFrame("unknown", b.hex())


def _seal(body: bytes) -> str:
    body = body.ljust(19, b"\0")
    return (body + bytes([reduce(xor, body)])).hex()


def _field(value: int, size: int) -> bytes:
    return (b"-" if value < 0 else b"+") + abs(value).to_bytes(size, "big")


def encode_weight(timer_ms: int, weight_cg: int, flow_cgps: int, battery_pct: int = 80) -> str:
    """Build a frame the way the scale does; used by the simulator and the tests."""
    return _seal(b"\x03\x0b" + timer_ms.to_bytes(3, "big") + b"\x01" + _field(weight_cg, 3) + _field(flow_cgps, 2)
                 + bytes([battery_pct]))


def encode_event(event: int, timer_ms: int) -> str:
    return _seal(bytes([0x03, 0x0D, event]) + timer_ms.to_bytes(3, "big"))


def encode_powder(powder_cg: int) -> str:
    return _seal(b"\x03\x0f" + _field(powder_cg, 3))


# --- sources -----------------------------------------------------------------------------------

class ScaleSource:
    """start(), then read() until close(). A background thread stamps and queues the frames, so a slow reader loses no time."""

    mode = ""

    def __init__(self) -> None:
        self._queue: queue.Queue[tuple[int, ScaleFrame]] = queue.Queue(maxsize=600)
        self._clock: Callable[[], int] = clock_ms
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.error = ""  # last connection problem, shown on the HUD

    def _run(self) -> None:
        raise NotImplementedError

    def _put(self, frame: ScaleFrame) -> None:
        item = self._clock(), frame
        try:
            self._queue.put_nowait(item)
        except queue.Full:  # reader stalled for a minute: old readings are worthless
            self._queue.get_nowait()
            self._queue.put_nowait(item)

    def start(self, clock: Callable[[], int] = clock_ms) -> None:
        self._clock = clock
        self._thread = threading.Thread(target=self._run, name=f"scale-{self.mode}", daemon=True)
        self._thread.start()

    def read(self, timeout_s: float = 0.1) -> tuple[int, ScaleFrame] | None:
        """The next frame with the time it arrived."""
        try:
            return self._queue.get(timeout=timeout_s)
        except queue.Empty:
            return None

    def send(self, command: bytes) -> bool:
        """Write STOP_TIMER or TARE. True when it went out, False in a dry run, RuntimeError when it cannot."""
        raise RuntimeError("只有蓝牙直连时才能控制秤；现在秤连在别处")

    def close(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)


class BleScale(ScaleSource):
    """Mode A. Reconnects by itself; the engine notices the gap through missing frames."""

    mode = "ble_direct"

    def __init__(self, address: str | None = None, dry_run: bool = True) -> None:
        super().__init__()
        self.address, self.dry_run = address, dry_run
        self._link: tuple | None = None  # (event loop, client) while connected
        try:
            import bleak
        except ImportError as e:
            raise RuntimeError("蓝牙直连需要 bleak: pip install bleak") from e
        self._bleak = bleak

    def send(self, command: bytes) -> bool:
        """Never queued for later: a tare that arrives after a reconnect would ruin the brew."""
        if command not in COMMANDS:
            raise ValueError("unknown scale command")
        if self.dry_run:
            return False
        link = self._link
        if link is None:
            raise RuntimeError("秤没有连上")
        loop, client = link
        try:
            asyncio.run_coroutine_threadsafe(client.write_gatt_char(COMMAND_UUID, command, response=False), loop).result(2)
        except Exception as e:  # the link may drop at any moment, and bleak's errors differ per backend
            raise RuntimeError(f"命令没有送到秤: {type(e).__name__}") from None
        return True

    def _run(self) -> None:
        asyncio.run(self._loop())

    async def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                device = self.address or await self._bleak.BleakScanner.find_device_by_filter(
                    lambda d, adv: is_scale_name(d.name or adv.local_name), timeout=8.0)
                if device is None:
                    self.error = "没找到 BOOKOO 秤（ESP32 是否还连着它？）"
                    continue
                async with self._bleak.BleakClient(device) as client:
                    await client.start_notify(WEIGHT_UUID, lambda _, data: self._on_notify(bytes(data)))
                    self.error, self._link = "", (asyncio.get_running_loop(), client)
                    while client.is_connected and not self._stop.is_set():
                        await asyncio.sleep(0.2)
                self.error = "" if self._stop.is_set() else "秤断开，正在重连"
            except Exception as e:  # bleak raises backend-specific errors; all mean "retry"
                self.error = f"蓝牙错误: {type(e).__name__}"
            finally:
                self._link = None
            if not self._stop.is_set():
                await asyncio.sleep(1.0)

    def _on_notify(self, data: bytes) -> None:
        try:
            self._put(decode(data))
        except ValueError:
            pass  # corrupted packet; the next one is 100 ms away


def is_scale_name(name: str | None) -> bool:
    return bool(name) and name.replace(" ", "_").upper().startswith(DEVICE_PREFIX)


@dataclass(frozen=True)
class BarStatus:
    """The part of `/api/status` the coach needs. Guest names, comments and space data are dropped here."""

    latest: ScaleFrame | None = None  # None when there is no reading or it is stale
    received_ms: int = 0
    age_ms: int | None = None
    running_brew_id: int | None = None
    pending_dose_g: float | None = None
    bean: BeanCard | None = None
    brew_total: int | None = None


def _int(value: object, lo: int, hi: int) -> int | None:
    return value if type(value) is int and lo <= value <= hi else None


def parse_status(payload: dict, now_ms: int | None = None) -> BarStatus:
    """Whitelist and range-check the status payload.

    `latest` survives for days after the scale went to sleep, so its age decides whether it counts.
    """
    if not isinstance(payload, dict):
        raise ValueError("status payload is not an object")
    now = _int(payload.get("now_ms"), 0, 2**53) or now_ms or time.time_ns() // 1_000_000
    raw, frame, received, age = payload.get("latest"), None, 0, None
    if isinstance(raw, dict):
        timer, weight = _int(raw.get("timer_ms"), 0, 0xFFFFFF), _int(raw.get("weight_cg"), -0xFFFFFF, 0xFFFFFF)
        flow, received = _int(raw.get("flow_cgps"), -0xFFFF, 0xFFFF), _int(raw.get("received_ms"), 0, 2**53) or 0
        age = max(0, now - received)
        if None not in (timer, weight) and age <= STALE_MS:
            frame = ScaleFrame("weight", timer_ms=timer, weight_cg=weight, flow_cgps=flow or 0,
                               battery_pct=_int(raw.get("battery_pct"), 0, 100))
    dose = payload.get("pending_dose")
    dose_g = dose.get("g") if isinstance(dose, dict) else None
    stats = payload.get("stats")
    return BarStatus(
        latest=frame, received_ms=received, age_ms=age,
        running_brew_id=_int(payload.get("running_brew_id"), 1, 2**53),
        pending_dose_g=float(dose_g) if type(dose_g) in (int, float) and 5 <= dose_g <= 45 else None,
        bean=_bean(payload.get("active_bean")),
        brew_total=_int(stats.get("total"), 0, 2**53) if isinstance(stats, dict) else None)


def _bean(raw: object) -> BeanCard | None:
    if not isinstance(raw, dict) or not raw.get("name"):
        return None

    def text(key: str, size: int = 40) -> str:
        return str(raw.get(key) or "").strip()[:size]

    cups = _int(raw.get("remaining_cups"), 0, 9999)
    fresh = text("freshness_label") + (f" · 还能冲 {cups} 杯" if cups is not None else "")
    return BeanCard(text("name"), text("origin"), text("process"), text("roast_date", 10), text("notes", 80), 1.0,
                    text("variety"), fresh, _int(raw.get("id"), 1, 2**53), recipe.from_status(raw.get("recipe")))


class StatusPoller(ScaleSource):
    """Mode B. GET only; the server refreshes about once a second during a brew."""

    mode = "shared_pour_poll"

    def __init__(self, url: str | None = None, interval_s: float = 1.0, max_backoff_s: float | None = None) -> None:
        super().__init__()
        self.url, self.interval_s = url or status_url(), interval_s
        default_cap = max(15.0, self.interval_s * 5.0)
        self.max_backoff_s = float(max(self.interval_s, default_cap if max_backoff_s is None else max_backoff_s))
        self.status: BarStatus | None = None
        self.last_brew_id: int | None = None  # the brew the server recorded last while we watched
        # The server hands out a guest cookie; keeping it makes one session one visitor.
        self._opener = opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

    def _wait_seconds(self, failures: int) -> float:
        return float(min(self.interval_s * 2 ** min(max(failures, 0), 4), self.max_backoff_s))

    def fetch(self) -> BarStatus:
        request = urllib.request.Request(self.url, headers={"Accept": "application/json"})
        with self._opener.open(request, timeout=8) as response:
            return parse_status(json.loads(response.read(1_000_000)))

    def _run(self) -> None:
        seen, seen_dose, failures = 0, None, 0
        while not self._stop.is_set():
            try:
                status = self.status = self.fetch()
                self.error, failures = "", 0
                self.last_brew_id = status.running_brew_id or self.last_brew_id
                if status.latest and status.received_ms != seen:
                    seen = status.received_ms
                    self._put(status.latest)
                if status.pending_dose_g and status.pending_dose_g != seen_dose:
                    self._put(ScaleFrame("powder", powder_cg=round(status.pending_dose_g * 100)))
                seen_dose = status.pending_dose_g
            except (OSError, http.client.HTTPException, ValueError) as e:
                failures += 1
                self.error = f"状态接口不可用: {type(e).__name__}"
            self._stop.wait(self._wait_seconds(failures))


def load_replay(path: str | Path) -> list[dict]:
    """Read a JSONL session. Each line has `t` in ms and one of: scale, frame, voice, touch."""
    records = []
    with open(path, encoding="utf-8") as lines:
        for number, line in enumerate(lines, 1):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
                if type(record["t"]) is not int or record["t"] < 0:
                    raise ValueError
            except (ValueError, KeyError, TypeError):
                raise ValueError(f"{path}:{number}: not a replay record") from None
            records.append(record)
    return sorted(records, key=lambda r: r["t"])


class ReplayScale(ScaleSource):
    """Mode C as a drop-in source: the scale half of a recording at its original pace, or `speed` times that."""

    mode = "replay"

    def __init__(self, records: Iterable[dict], speed: float = 1.0) -> None:
        super().__init__()
        self._records, self._speed = [r for r in records if "scale" in r], speed

    def _run(self) -> None:
        began = time.monotonic()
        for record in self._records:
            if self._stop.wait(max(0.0, began + record["t"] / 1000 / self._speed - time.monotonic())):
                return
            try:
                self._put(decode(record["scale"]))
            except ValueError:
                pass  # recorded noise, dropped here as it is on the live link


def open_scale(spec: str, dry_run: bool = True) -> ScaleSource | None:
    """`ble` or `ble:ADDRESS`, `poll` or `poll:URL`, `replay:FILE`, or `none`."""
    kind, _, rest = spec.partition(":")
    if kind == "none":
        return None
    if kind == "ble":
        return BleScale(rest or None, dry_run)
    if kind == "poll":
        return StatusPoller(rest or None)
    if kind == "replay" and rest:
        return ReplayScale(load_replay(rest))
    raise ValueError(f"不认识的秤：{spec}")
