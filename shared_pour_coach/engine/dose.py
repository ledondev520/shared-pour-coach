"""Find the coffee dose before the brew. Same rules and limits as shared-pour's own server."""
from __future__ import annotations

from ..models import ScaleFrame

MIN_CG, MAX_CG = 500, 4500
ZERO_CG = 150  # an empty, tared scale
OVERFLOW_CG = 5500  # a server or rinse water, never a dose
STABLE_MS, JITTER_CG, MAX_FLOW_CGPS = 1200, 40, 100
TTL_MS = 15 * 60_000


class DoseLock:
    """Locks a 5-45 g plateau that follows a tare and holds still for 1.2 s.

    Rinsing the paper either moves too fast to be a plateau or goes past 55 g. In that case a lock made
    on the way up is undone and the earlier dose comes back.
    """

    def __init__(self) -> None:
        self.dose_g: float | None = None
        self.source = ""
        self.progress = 0.0
        self._at_ms = 0
        self._armed = self._locked = False
        self._before: tuple[float | None, str] = (None, "")
        self._plateau: tuple[int, int, int] | None = None  # since_ms, low, high

    def feed(self, frame: ScaleFrame, now_ms: int) -> bool:
        """Return True when a new dose has just been locked."""
        if frame.kind == "powder" and frame.powder_cg is not None and MIN_CG <= frame.powder_cg <= MAX_CG:
            changed = self.dose_g != round(frame.powder_cg / 100, 1)
            self._lock(frame.powder_cg, "powder", now_ms)
            return changed
        if frame.kind != "weight" or frame.timer_ms or frame.weight_cg is None:
            return False
        if self.dose_g is not None and now_ms - self._at_ms > TTL_MS:
            self.dose_g, self.source = None, ""
        weight = frame.weight_cg
        if abs(weight) <= ZERO_CG or weight < 0 or weight >= OVERFLOW_CG:
            if weight >= OVERFLOW_CG and self._locked:
                self.dose_g, self.source = self._before
            self._armed, self._locked = abs(weight) <= ZERO_CG, False
            self._plateau, self.progress = None, 0.0
            return False
        if not self._armed or not MIN_CG <= weight <= MAX_CG or abs(frame.flow_cgps or 0) > MAX_FLOW_CGPS:
            self._plateau, self.progress = None, 0.0
            return False
        since, low, high = self._plateau or (now_ms, weight, weight)
        low, high = min(low, weight), max(high, weight)
        if high - low > JITTER_CG:
            since, low, high = now_ms, weight, weight
        self._plateau = since, low, high
        self.progress = min(1.0, (now_ms - since) / STABLE_MS)
        if self.progress < 1:
            return False
        first = not self._locked
        if first:
            self._before = self.dose_g, self.source
        self._lock(weight, "scale", now_ms)
        self._locked = True
        return first

    def _lock(self, weight_cg: int, source: str, now_ms: int) -> None:
        self.dose_g, self.source, self._at_ms, self.progress = round(weight_cg / 100, 1), source, now_ms, 1.0
