"""Turn model text into checked values. Model output is untrusted: unknown words become neutral ones."""
from __future__ import annotations

import html
import json
import re
from dataclasses import replace
from datetime import date

from ..models import Action, BeanCard, BedReport, BrewObservation, TasteNote
from . import ProviderError

OBSERVATION = {"view": ("clear", "steam", "blocked", "dark"), "pour": ("none", "center", "ring", "wall"),
               "slurry": ("ok", "low", "high"), "bloom": ("none", "active", "weak", "dry_patch"),
               "channeling": ("none", "suspected", "clear")}  # first value = neutral
BED = {"flatness": ("unknown", "flat", "tilted", "crater"), "wall": ("unknown", "low", "medium", "high"),
       "fines": ("unknown", "none", "some", "clogged"), "grind": ("same", "finer", "coarser")}
ACTIONS = ("ask", "set_water", "set_stages", "set_temp", "set_dose", "start", "cancel", "next", "taste")
VERDICTS = ("", "sour_weak", "balanced", "bitter_astringent")
SENSES = ("aroma", "acidity", "sweetness", "body", "aftertaste")


def extract_json(text: str) -> dict:
    """First JSON object in a reply that may also hold reasoning, prose or a code fence."""
    text = re.sub(r"<think>.*?</think>", "", text[:20_000], flags=re.S)
    decoder = json.JSONDecoder()
    for brace in re.finditer(r"\{", text):
        try:
            return decoder.raw_decode(text, brace.start())[0]
        except ValueError:
            continue
    raise ProviderError("模型没有返回 JSON")


def _unit(value: object) -> float:
    """Confidence as 0..1. Missing or odd values count as no confidence."""
    if type(value) not in (int, float) or not 0 <= value <= 100:
        return 0.0
    return round(value / 100 if value > 1 else float(value), 3)


def _words(raw: dict, allowed: dict[str, tuple[str, ...]]) -> dict[str, str]:
    return {key: raw[key] if isinstance(raw.get(key), str) and raw[key] in options else options[0] for key, options in allowed.items()}


def _line(value: object, size: int) -> str:
    return re.sub(r"\s+", " ", value).strip()[:size] if isinstance(value, str) else ""


def observation(text: str) -> BrewObservation:
    raw = extract_json(text)
    return BrewObservation(**_words(raw, OBSERVATION), confidence=_unit(raw.get("confidence")), note=_line(raw.get("note"), 40))


def bed_report(text: str) -> BedReport:
    raw = extract_json(text)
    return BedReport(**_words(raw, BED), pour_fix=_line(raw.get("pour_fix"), 40), confidence=_unit(raw.get("confidence")))


def action(text: str) -> Action:
    raw = extract_json(text)
    name, value = raw.get("action"), raw.get("value")
    if name not in ACTIONS:
        return Action("ask")
    return Action(name, float(value) if type(value) in (int, float) and abs(value) < 10_000 else None)


def taste(text: str, said: str) -> TasteNote:
    raw = extract_json(text)
    senses = raw.get("sensory")
    senses = {k: senses[k] for k in SENSES if type(senses.get(k)) is int and 1 <= senses[k] <= 5} if isinstance(senses, dict) else {}
    return TasteNote(raw["taste"] if raw.get("taste") in VERDICTS else "", senses, said.strip()[:200])


# --- bean labels -------------------------------------------------------------------------------

_FIELDS = {  # Chinese words, English words that may stand without a colon, English words that need one
    "name": (r"产品名称|品名|名称|豆名", None, r"product|name|coffee"),
    "origin": (r"产地|产区|国家", r"origin|country|region", None),
    "process": (r"处理法|处理方式|处理", r"process(?:ing)?", r"method"),
    "variety": (r"品种|豆种", r"variety|varietal|cultivar", None),
    "roast_date": (r"烘焙日期|烘焙日|烘焙", r"roast(?:ed)?\s*(?:date|on)?", None),
    "notes": (r"风味描述|风味|杯测", r"(?:tasting|cupping|flavou?r)?\s*notes?|flavou?rs?", None),
}
_LABELS = {key: re.compile("|".join(f"^(?:{words}){gap}(?P<v{i}>\\S.*)$" for i, (words, gap) in enumerate(
    zip(group, (r"\s*[:：]?\s*", r"(?:\s*[:：]\s*|\s+)", r"\s*[:：]\s*"))) if words), re.I) for key, group in _FIELDS.items()}
_PROCESSES = ((r"厌氧.{0,4}日晒|anaerobic.{0,4}natural", "厌氧日晒"), (r"厌氧.{0,4}水洗|anaerobic.{0,4}washed", "厌氧水洗"),
              (r"厌氧|anaerobic", "厌氧"), (r"蜜处理|honey", "蜜处理"), (r"湿刨|wet[- ]hulled", "湿刨"),
              (r"日晒|\bnatural\b", "日晒"), (r"水洗|\bwashed\b", "水洗"))
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_NOISE = re.compile(r"^\W*$|^\W*\d+\s*(?:g|克|kg|oz)\W*$|单一产地|single origin|specialty|精品咖啡|净含量|net\s*w|roaster|烘焙坊|烘焙工坊", re.I)


def iso_date(text: str) -> str:
    """Year-first, compact or month-name dates. 03/04/2026 stays empty: it reads two ways."""
    month = "|".join(_MONTHS)
    for pattern, order in ((r"(20\d\d)\s*[-./年]\s*(\d{1,2})\s*[-./月]\s*(\d{1,2})", "ymd"), (r"\b(20\d\d)(\d\d)(\d\d)\b", "ymd"),
                           (rf"(\d{{1,2}})(?:st|nd|rd|th)?[\s.-]*({month})[a-z]*[\s.,-]*(20\d\d)", "dmy"),
                           (rf"({month})[a-z]*[\s.-]*(\d{{1,2}})(?:st|nd|rd|th)?[\s.,-]*(20\d\d)", "mdy")):
        if found := re.search(pattern, text, re.I):
            part = dict(zip(order, found.groups()))
            m = _MONTHS.index(part["m"].lower()) + 1 if part["m"].lower() in _MONTHS else int(part["m"])
            try:
                return date(int(part["y"]), m, int(part["d"])).isoformat()
            except ValueError:
                return ""
    return ""


def _process(text: str) -> str:
    return next((name for pattern, name in _PROCESSES if re.search(pattern, text, re.I)), "")


def _label_lines(text: str) -> list[str]:
    """OCR models answer in plain text, Markdown or HTML tables; reduce all three to lines."""
    text = re.sub(r"</t[dh]>\s*<t[dh][^>]*>", " ", text, flags=re.I)
    text = html.unescape(re.sub(r"<[^>]+>", "\n", text))
    lines = (re.sub(r"[|*#`]+", " ", line).strip(" \t-·•") for line in text.splitlines())
    return [re.sub(r"\s+", " ", line) for line in lines if line]


def bean_text(text: str) -> BeanCard:
    """Accept the JSON we asked for or any transcript of the label."""
    try:
        raw = extract_json(text)
    except ProviderError:
        raw = {}
        lines = _label_lines(text)
        for line in lines:
            hits = {key: m[m.lastgroup] for key, label in _LABELS.items() if (m := label.match(line))}
            if "roast_date" in hits and not iso_date(hits["roast_date"]):
                hits = {"": ""}  # 烘焙度, 烘焙商, "Roasted by": labelled, but not a date
            for key, value in hits.items():
                raw[key] = f"{raw[key]} {value}" if key == "origin" and key in raw else raw.get(key, value)
            if not hits and "name" not in raw and len(line) <= 40 and not _NOISE.search(line) and not iso_date(line):
                raw["name"] = line
        raw.setdefault("process", next(filter(None, map(_process, lines)), ""))
        raw.setdefault("roast_date", next(filter(None, map(iso_date, lines)), ""))
        raw["confidence"] = 1.0
    process = _line(raw.get("process"), 24)
    card = BeanCard(_line(raw.get("name"), 40), _line(raw.get("origin"), 40), _process(process) or process,
                    iso_date(_line(raw.get("roast_date"), 40)), _line(raw.get("notes"), 80), variety=_line(raw.get("variety"), 40))
    found = sum(map(bool, (card.origin, card.process, card.roast_date, card.notes)))
    # A model may claim certainty about an almost empty label; completeness caps the claim.
    return replace(card, confidence=min(_unit(raw.get("confidence")), round(0.4 + 0.14 * found, 2)) if card.name else 0.0)
