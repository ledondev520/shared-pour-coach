"""Decide on the device which camera frames are worth a MiniCPM-V call."""
from __future__ import annotations

from collections import Counter

from ..models import FramePacket

# Shortest pause since the last call, per reason, strongest reason first.
GAPS_MS = {"confirm": 800, "anomaly": 2000, "boundary": 1500, "motion": 3000, "cadence": 8000}
MOTION = 5.0  # mean grey-level change against the last frame that was sent
DARK, FLAT = 0.08, 3.0  # below these a picture has nothing to judge
MAX_CALLS = 60  # per brew; after that only confirm, anomaly and boundary still pass
STILL = 2.5


def difference(a: bytes, b: bytes) -> float:
    return sum(abs(x - y) for x, y in zip(a, b)) / len(a) if a and len(a) == len(b) else 255.0


class FrameGate:
    def __init__(self) -> None:
        self.frames = 0
        self.calls: Counter[str] = Counter()
        self.rejected: Counter[str] = Counter()
        self.still = False
        self.fault = ""  # why the newest picture is unusable
        self.fault_ms = 0  # and for how long that has been so
        self._fault_since = 0
        self._sent, self._sent_ms = b"", -(10**9)
        self._previous = b""

    def watch(self, packet: FramePacket) -> None:
        """Look at a frame in any phase: is it usable, and is it still?"""
        self.still = bool(self._previous) and difference(packet.luma, self._previous) < STILL
        self._previous = packet.luma
        mean = sum(packet.luma) / len(packet.luma) if packet.luma else 128
        spread = sum(abs(v - mean) for v in packet.luma) / len(packet.luma) if packet.luma else 255
        fault = "dark" if packet.light < DARK else "flat" if spread < FLAT else ""
        if not fault or not self.fault:
            self._fault_since = packet.t_ms
        self.fault, self.fault_ms = fault, packet.t_ms - self._fault_since

    def decide(self, packet: FramePacket, now_ms: int, *, busy: bool, confirm: bool, anomaly: bool, boundary: bool) -> str:
        """During a brew: return the reason to send the frame just watched, or ""."""
        self.frames += 1
        if self.fault or busy:
            self.rejected[self.fault or "busy"] += 1
            return ""
        waited = now_ms - self._sent_ms
        wants = {"confirm": confirm, "anomaly": anomaly, "boundary": boundary,
                 "motion": difference(packet.luma, self._sent) > MOTION, "cadence": True}
        for reason, wanted in wants.items():
            if wanted and waited >= GAPS_MS[reason]:
                if sum(self.calls.values()) >= MAX_CALLS and reason in ("motion", "cadence"):
                    self.rejected["budget"] += 1
                    return ""
                self.calls[reason] += 1
                self._sent, self._sent_ms = packet.luma, now_ms
                return reason
        self.rejected["unchanged"] += 1
        return ""
