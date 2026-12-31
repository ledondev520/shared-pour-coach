"""Shared value types.

Times are integer milliseconds and scale values keep BOOKOO's centi-units, so nothing is rounded
before a rule has looked at it. Model output only enters the engine through these types.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class Phase(str, Enum):
    IDLE = "IDLE"
    BEAN_SCAN = "BEAN_SCAN"
    PREP_DOSE = "PREP_DOSE"
    BREWING = "BREWING"
    POST_BREW_REVIEW = "POST_BREW_REVIEW"


@dataclass(frozen=True)
class ScaleFrame:
    """One BOOKOO frame, or the same facts read from the shared-pour status API."""

    kind: str  # weight | event | powder | unknown
    raw: str = ""
    timer_ms: int | None = None
    weight_cg: int | None = None
    flow_cgps: int | None = None
    battery_pct: int | None = None
    event: int | None = None  # 0 stop, 1 start
    result_centi: int | None = None
    powder_cg: int | None = None


@dataclass(frozen=True)
class FramePacket:
    """One camera frame. `luma` is a 32x24 grayscale thumbnail, the only thing FrameGate looks at."""

    t_ms: int
    data: bytes
    mime: str
    luma: bytes = b""
    roi: tuple[float, float, float, float] = (0.0, 0.0, 1.0, 1.0)
    source: str = ""
    text: str = ""  # transcript carried by synthetic bean-bag frames, never set by a real camera

    @property
    def light(self) -> float:
        return sum(self.luma) / len(self.luma) / 255 if self.luma else 0.5


@dataclass(frozen=True)
class Stage:
    start_s: float
    target_g: float  # cumulative water
    pour_s: float  # planned pour duration
    label: str = ""


@dataclass(frozen=True)
class Recipe:
    dose_g: float
    water_g: float
    stages: tuple[Stage, ...]
    total_s: float
    temp_c: str = "92°C"
    grind: str = "中细"
    tip: str = ""

    @property
    def ratio(self) -> float:
        return self.water_g / self.dose_g


@dataclass(frozen=True)
class BeanCard:
    name: str = ""
    origin: str = ""
    process: str = ""
    roast_date: str = ""  # ISO date, or "" when the label is ambiguous
    notes: str = ""
    confidence: float = 0.0
    variety: str = ""
    freshness: str = ""
    bean_id: int | None = None
    recipe: Recipe | None = None
    by: str = ""  # the model that read the label, when it was not the OCR role's own


@dataclass(frozen=True)
class BrewObservation:
    """What MiniCPM-V says about one live frame."""

    view: str = "clear"  # clear | steam | blocked | dark
    pour: str = "none"  # center | ring | wall | none
    slurry: str = "ok"  # low | ok | high
    bloom: str = "none"  # active | weak | dry_patch | none
    channeling: str = "none"  # none | suspected | clear
    confidence: float = 0.0
    note: str = ""


@dataclass(frozen=True)
class BedReport:
    """What MiniCPM-V says about the spent coffee bed."""

    flatness: str = "unknown"  # flat | tilted | crater | unknown
    wall: str = "unknown"  # low | medium | high | unknown
    fines: str = "unknown"  # none | some | clogged | unknown
    grind: str = "same"  # finer | same | coarser
    pour_fix: str = ""
    confidence: float = 0.0


TASTE_WORDS = {"sour_weak": "偏酸", "balanced": "均衡", "bitter_astringent": "偏苦"}  # shared-pour's verdicts, as the buttons say them


@dataclass(frozen=True)
class TasteNote:
    verdict: str = ""  # "" | sour_weak | balanced | bitter_astringent (shared-pour's own values)
    sensory: dict[str, int] = field(default_factory=dict)  # aroma/acidity/sweetness/body/aftertaste, 1-5
    raw: str = ""


@dataclass(frozen=True)
class Action:
    """A routed voice command. `ask` means: not a command, answer it."""

    name: str  # set_water | set_stages | set_temp | set_dose | start | cancel | next | taste | ask
    value: float | None = None


@dataclass(frozen=True)
class Cue:
    t_ms: int
    code: str
    text: str
    level: str = "info"  # info | warn | stop
    spoken: bool = True
    evidence: dict = field(default_factory=dict)
