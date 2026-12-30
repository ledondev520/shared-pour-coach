"""CoachFusionGuard: what is certain enough to say, and when the coach may open its mouth.

Two separate questions. `judge` weighs a MiniCPM-V observation against the scale. `offer`/`release`
is the anti-nag layer every cue goes through, whoever produced it.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass

from ..models import BrewObservation, Cue

MIN_CONFIDENCE = 0.6
FRESH_MS = 4000  # an older picture describes a pour that has moved on
CONFIRM_MS = 7000  # a second sighting must follow within this
BLIND_MS = 5000
POURING_GPS = 0.9
MIN_GAP_MS = 3500


@dataclass(frozen=True)
class Policy:
    text: str
    level: str = "info"
    priority: int = 3  # lower speaks first
    cooldown_ms: int = 0
    limit: int = 99  # per brew
    valid_ms: int = 4000  # how long it may wait for silence before it is out of date
    urgent: bool = False  # interrupts


POLICIES = {
    "overpour": Policy("停，水多了", "stop", 0, 12_000, 3, urgent=True),
    "answer": Policy("", priority=0, valid_ms=8000, urgent=True),
    "stage": Policy("", priority=1, valid_ms=6000),
    "near": Policy("快到了，准备收水", priority=1, valid_ms=1500),
    "hold": Policy("液面还高，先等等", "warn", 1, 12_000, 3),
    "flow_fast": Policy("水流快了，放细一点", "warn", 2, 12_000, 4),
    "wall_pour": Policy("水流偏外，收回中心", "warn", 2, 15_000, 3),
    "slurry_high": Policy("液面太高，先停一停", "warn", 2, 15_000, 3),
    "channeling": Policy("粉床冲出坑了，绕小圈放细", "warn", 2, 20_000, 2),
    "bloom_dry": Policy("还有干粉，轻轻补湿", "warn", 2, 15_000, 2),
    "bloom_weak": Policy("鼓泡弱，豆子偏陈，到点就注", priority=3, limit=1),
    "late": Policy("该注下一段了", priority=2, cooldown_ms=15_000, limit=3),
    "drain": Policy("水注完了，等它滴完", limit=1),
    "drained": Policy("滴完了，拿起滤杯", limit=1),
    "scale_lost": Policy("秤断开了，先按时间走", "warn", 1, 30_000, 3),
    "scale_back": Policy("秤恢复了", cooldown_ms=30_000, limit=3),
    "view_lost": Policy("看不清粉床，先按秤走", "warn", 3, 60_000, 2),
    "scan_start": Policy("把豆袋正面放进框里", cooldown_ms=5000),
    "scan_retry": Policy("没看清，靠近一点再试", "warn", cooldown_ms=8000),
    "scan_failed": Policy("没认出来，先用默认配方", "warn"),
    "bean": Policy(""),
    "prep": Policy("放好粉，稳住一秒", cooldown_ms=5000),
    "dose": Policy("", valid_ms=8000),
    "adjusted": Policy("", priority=1, valid_ms=8000, urgent=True),
    "refused": Policy("", "warn", 1, valid_ms=8000, urgent=True),
    "aborted": Policy("计时停了，准备好再开始", "warn"),
    "review": Policy("冲完了，把滤杯给镜头看看", valid_ms=8000),
    "bed_unclear": Policy("粉床没看清，先按秤复盘", "warn", valid_ms=10_000),
    "ask_taste": Policy("尝一口，酸、苦还是刚好？", valid_ms=15_000, limit=1),
    "result": Policy("", valid_ms=20_000),
    "cancelled": Policy("好，已取消", urgent=True),
}


def trusted(seen: BrewObservation) -> bool:
    """Through steam, past a hand or in the dark the model only guesses, however sure it says it is."""
    return seen.view == "clear" and seen.confidence >= MIN_CONFIDENCE


class CoachFusionGuard:
    def __init__(self) -> None:
        self.suppressed: Counter[str] = Counter()
        self.wants_confirm = False
        self._seen: dict[str, int] = {}  # issue -> time of the picture that first showed it
        self._blind_since: int | None = None
        self._last: dict[str, int] = {}
        self._count: Counter[str] = Counter()
        self._waiting: dict[str, tuple[int, str, dict, bool]] = {}
        self._quiet_until = 0
        self._noted: dict[str, int] = {}

    def _drop(self, why: str, now_ms: int) -> None:
        """Count a suppression once per episode, not once per tick."""
        if now_ms - self._noted.get(why, -(10**9)) > 1000:
            self.suppressed[why] += 1
        self._noted[why] = now_ms

    # --- evidence

    def judge(self, seen: BrewObservation, taken_ms: int, now_ms: int, *, flow_gps: float, bloom: bool, timer_s: float) -> list[str]:
        """Return the issues that picture and scale support together.

        A visual issue needs two pictures in a row, unless the scale already points the same way. Model
        confidence is self-reported, so agreement counts for more than a high number.
        """
        self.wants_confirm = False
        if now_ms - taken_ms > FRESH_MS:
            self._drop("vision:stale", now_ms)
            return []
        if self.blind(seen.view != "clear", taken_ms):
            return ["view_lost"]
        if not trusted(seen):
            self._drop(f"vision:{seen.view if seen.view != 'clear' else 'low_confidence'}", now_ms)
            return []
        pouring = flow_gps >= POURING_GPS
        found = {
            "wall_pour": seen.pour == "wall",
            "slurry_high": seen.slurry == "high" and pouring,
            "channeling": seen.channeling == "clear" or seen.channeling == "suspected" and flow_gps >= 6,
            "bloom_dry": bloom and seen.bloom == "dry_patch",
            "bloom_weak": bloom and seen.bloom == "weak" and 8 <= timer_s <= 25,  # later even a fresh bloom has calmed down
        }
        if found["wall_pour"] and not pouring:
            self._drop("wall_pour:scale_disagrees", now_ms)
            found["wall_pour"] = False
        if seen.channeling == "suspected" and not found["channeling"]:
            self._drop("channeling:weak_evidence", now_ms)
        supported = []
        for issue, present in found.items():
            if not present:
                self._seen.pop(issue, None)
            elif issue == "channeling" and flow_gps >= 7 or taken_ms > self._seen.get(issue, taken_ms) >= taken_ms - CONFIRM_MS:
                supported.append(issue)
            else:
                self._seen[issue] = taken_ms
                self.wants_confirm = True
        return supported

    def blind(self, bad: bool, taken_ms: int) -> bool:
        """Track an unusable view; True once it has lasted long enough to mention."""
        if not bad:
            self._blind_since = None
            return False
        self._blind_since = taken_ms if self._blind_since is None else self._blind_since
        return taken_ms - self._blind_since >= BLIND_MS

    # --- speaking

    def offer(self, code: str, now_ms: int, text: str = "", evidence: dict | None = None, spoken: bool = True) -> None:
        """Put a cue forward. Cooldown and per-brew limit drop it here; `release` decides when it is said."""
        policy = POLICIES[code]
        if self._count[code] >= policy.limit:
            self._drop(f"{code}:limit", now_ms)
        elif now_ms - self._last.get(code, -(10**9)) < policy.cooldown_ms:
            self._drop(f"{code}:cooldown", now_ms)
        else:
            self._waiting[code] = (now_ms + policy.valid_ms, text or policy.text, evidence or {}, spoken)

    def withdraw(self, *codes: str) -> None:
        for code in codes:
            self._waiting.pop(code, None)

    def release(self, now_ms: int, next_ms: int | None = None) -> list[Cue]:
        """Cues to deliver now, most important first, with silence between spoken ones.

        `next_ms` is when the next pour will be announced. A lesser remark that would still be talking then waits.
        """
        out = []
        for code in sorted(self._waiting, key=lambda c: POLICIES[c].priority):
            until, text, evidence, spoken = self._waiting[code]
            policy, length = POLICIES[code], max(MIN_GAP_MS, 220 * len(text) + 800)  # about 0.22 s per character, then a breath
            in_the_way = policy.priority > 1 and next_ms is not None and now_ms + length > next_ms
            if now_ms > until:
                self._drop(f"{code}:out_of_date", now_ms)
                del self._waiting[code]
            elif not spoken or policy.urgent or now_ms >= self._quiet_until and not in_the_way:
                del self._waiting[code]
                self._last[code] = now_ms
                self._count[code] += 1
                if spoken:
                    self._quiet_until = now_ms + length
                out.append(Cue(now_ms, code, text, policy.level, spoken, evidence))
        return out

    def new_brew(self) -> None:
        """Limits and statistics are per brew; cooldowns keep running."""
        for store in (self.suppressed, self._noted, self._count, self._seen, self._waiting):
            store.clear()
        self._blind_since, self.wants_confirm = None, False
