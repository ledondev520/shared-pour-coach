"""Follow one brew from scale readings: weight, flow, current stage, and when it is over."""
from __future__ import annotations

from collections import deque
from statistics import median

from ..models import Recipe, ScaleFrame
from ..recipe import OVERSHOOT_G
from .fusion import POURING_GPS

NEAR_G = 3.0  # this close to a target counts as reached
LOST_MS = 3500  # no reading for this long; the 1 Hz status API must not trip it
FROZEN_MS = 2500
MIN_BREW_MS = 20_000
LIFT_G, LIFT_MS = 50.0, 1200  # the dripper came off the scale
SWIRL_MS = 8000  # before all the water is in, a short lift is a swirl, not the end
MAX_GPS = 30.0  # faster than any kettle: something was put on the scale or taken off


class BrewTracker:
    def __init__(self, recipe: Recipe, now_ms: int, timer_ms: int | None = None) -> None:
        """Without `timer_ms` the brew was started by voice or touch: our clock runs until the scale's does."""
        self.recipe = recipe
        self.points: list[tuple[int, int, int]] = []  # timer_ms, weight_cg, flow_cgps, at most 5 per second
        self.weight_g = self.flow_gps = self.peak_g = 0.0
        self.hold_ms = 0  # how long pours have been pushed back because the slurry was still high
        self._own_clock, self._stamp = timer_ms is None, None
        self._timer_ms, self._read_ms = timer_ms or 0, now_ms
        self._recent: deque[tuple[int, float]] = deque()  # last second of (now_ms, weight_g)
        self._moved_ms = now_ms  # when the scale's timer last advanced
        self._lift_ms: int | None = None
        self._stop = ""

    # --- input

    def feed(self, frame: ScaleFrame, now_ms: int) -> None:
        if frame.kind == "event" and frame.event == 0:
            self._stop = "stop"
        if frame.kind != "weight":
            return
        timer = frame.timer_ms
        if self._own_clock:
            running, self._stamp = self._stamp is not None and timer > self._stamp, timer
            if running:
                self._own_clock, self._timer_ms = False, 0
                self.points.clear()  # they were stamped by the other clock
            else:
                timer = self.timer_ms(now_ms)
        if timer < self._timer_ms - 1000:
            self._stop = self._stop or "reset"
            return
        if timer > self._timer_ms:
            self._moved_ms = now_ms
        elif now_ms - self._moved_ms >= FROZEN_MS:
            self._stop = self._stop or "frozen"
        self._timer_ms, self._read_ms = timer, now_ms
        raw = frame.weight_cg / 100
        self._recent.append((now_ms, raw))
        while now_ms - self._recent[0][0] > 1100:
            self._recent.popleft()
        # The median of half a second ignores a knock on the scale without lagging behind the pour.
        self.weight_g = median(w for t, w in self._recent if now_ms - t <= 500)
        first_ms, first = self._recent[0]
        flow = (raw - first) / (now_ms - first_ms) * 1000 if now_ms - first_ms >= 700 else frame.flow_cgps / 100
        self.flow_gps = flow if abs(flow) <= MAX_GPS else 0.0
        if self.weight_g > self.peak_g - LIFT_G:
            self._lift_ms = None
            self.peak_g = max(self.peak_g, self.weight_g)
        elif self._lift_ms is None:
            self._lift_ms = now_ms
        elif self.peak_g >= 60 and now_ms - self._lift_ms >= (LIFT_MS if self.peak_g >= self.recipe.water_g - NEAR_G else SWIRL_MS):
            self._stop = self._stop or "lift"
        if not self.points or timer - self.points[-1][0] >= 200:
            self.points.append((timer, frame.weight_cg, round(self.flow_gps * 100)))

    def stop(self, why: str, now_ms: int) -> None:
        self._timer_ms, self._stop = self.timer_ms(now_ms), self._stop or why

    # --- state

    def timer_ms(self, now_ms: int) -> int:
        """The scale's timer, carried on by our own clock while readings are missing."""
        return self._timer_ms if self._stop else self._timer_ms + max(0, now_ms - self._read_ms)

    def lost(self, now_ms: int) -> bool:
        return now_ms - self._read_ms > LOST_MS

    @property
    def pouring(self) -> bool:
        return self.flow_gps >= POURING_GPS

    def position(self, now_ms: int) -> tuple[int, str, float]:
        """(stage index, "pour" | "rest" | "drain", seconds until that stage may start)."""
        stages, now_s = self.recipe.stages, self.timer_ms(now_ms) / 1000
        if self.lost(now_ms):  # no weight: assume the plan was followed
            done = sum(now_s >= s.start_s + s.pour_s for s in stages)
        else:
            done = sum(self.peak_g >= s.target_g - NEAR_G for s in stages)
        if done == len(stages):
            return done - 1, "drain", 0.0
        wait = stages[done].start_s + self.hold_ms / 1000 - now_s
        return done, "rest" if wait > 0 and not self._early(done, wait) else "pour", max(0.0, wait)

    def _early(self, index: int, wait: float) -> bool:
        """A pour that starts a few seconds ahead of the plan is the next stage, not a mistake."""
        return index > 0 and wait <= 5 and self.pouring and self.peak_g > self.recipe.stages[index - 1].target_g + OVERSHOOT_G

    def overshoot(self, now_ms: int) -> float:
        """Grams poured past the last reached target while water still runs, else 0."""
        index, state, wait = self.position(now_ms)
        if not self.pouring or self.lost(now_ms) or state == "pour" or (state == "rest" and wait <= 5):
            return 0.0
        target = self.recipe.water_g if state == "drain" else self.recipe.stages[index - 1].target_g if index else 0.0
        extra = self.weight_g - target
        return extra if extra > OVERSHOOT_G else 0.0

    def began(self, now_ms: int) -> bool:
        """Long or heavy enough to be a cup of coffee rather than a test of the timer."""
        return self.timer_ms(now_ms) >= MIN_BREW_MS or self.peak_g >= 60

    def finished(self, now_ms: int) -> str:
        """Why the brew is over, or ""."""
        if self._stop:
            return self._stop if self.began(now_ms) else "aborted"
        return "timeout" if self.timer_ms(now_ms) > (self.recipe.total_s + 120) * 1000 else ""
