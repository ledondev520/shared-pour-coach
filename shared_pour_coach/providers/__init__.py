"""MiniCPM roles behind one interface, so replay, tests and the live coach run the same engine."""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from ..models import Action, BeanCard, BedReport, BrewObservation, FramePacket, TasteNote

MODELS = {
    "ocr": "MiniCPM-OCR-1.0",
    "ocr_assist": "MiniCPM-V-4.7-1B",  # reads a label again when the OCR model was unsure; "none" turns it off
    "vision": "MiniCPM-V-4.7-1B",
    "bed": "MiniCPM-V-4.7-35B-A3B",
    "omni": "minicpm-o5-realtime",
    "router": "MiniCPM5-2B",
    "tts": "VoxCPM2",
}


class ProviderError(RuntimeError):
    """No usable answer. The engine logs it and keeps coaching by scale."""

    def __init__(self, message: str, status: int = 0) -> None:
        super().__init__(message)
        self.status = status  # HTTP status, 0 when the request never got one


@dataclass(frozen=True)
class Answer:
    text: str
    said: str = ""  # what the user said, as far as the model told us
    action: Action | None = None  # the spoken sentence was a command
    by: str = ""  # the model that answered, when it was not the omni role's own
    fallback: str = ""  # and why


class Provider:
    """One method per role. `context` holds plain telemetry facts, see CoachEngine.context()."""

    name = ""
    models: dict[str, str] = {}
    latency_ms: dict[str, int] = {}  # simulated model time; only the replay clock uses it

    def credit(self, role: str) -> str:
        """Who did this, the way the screen names it."""
        return self.models.get(role, "")

    def scan_bean(self, frame: FramePacket) -> BeanCard:
        """MiniCPM-OCR: bean bag or roast card to structured fields."""
        raise NotImplementedError

    def observe(self, frame: FramePacket, context: dict) -> BrewObservation:
        """MiniCPM-V: one live brewing frame."""
        raise NotImplementedError

    def review_bed(self, frame: FramePacket, context: dict) -> BedReport:
        """MiniCPM-V: the spent bed after the brew."""
        raise NotImplementedError

    def answer(self, question: str, frame: FramePacket | None, context: dict, audio: Iterable[bytes] | None = None) -> Answer:
        """MiniCPM-o: a spoken question plus the live frame plus telemetry.

        `audio` is 16 kHz mono S16 PCM that may still be arriving while the person speaks.
        """
        raise NotImplementedError

    def route(self, text: str, context: dict) -> Action:
        """MiniCPM5: is this a command, tasting feedback, or a question?"""
        raise NotImplementedError

    def taste(self, text: str) -> TasteNote:
        """MiniCPM5: tasting feedback to structured values."""
        raise NotImplementedError

    def speak(self, text: str, mood: str = "") -> bytes:
        """VoxCPM2: one sentence to a WAV file, e.g. in the mood 沉稳温和."""
        raise NotImplementedError


def get_provider(name: str) -> Provider | None:
    """`offline`, `map`, or `none` for the scale-and-timer baseline."""
    if name == "none":
        return None
    if name == "offline":
        from .offline import OfflineProvider

        return OfflineProvider()
    if name == "map":
        from .minicpm_openai import MiniCPMProvider

        return MiniCPMProvider()
    raise ValueError(f"unknown provider: {name}")
