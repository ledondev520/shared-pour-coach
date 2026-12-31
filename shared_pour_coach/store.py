"""What earlier cups taught: one local SQLite file, so today's cup starts from the last one of the same bean.

A failing disk must never stop a brew. No method here raises for a database problem: it is put in `error`,
which the live loop prints the same way as a lost scale, and the coach goes on without its memory.
"""
from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path

from .engine.review import Score, next_cup
from .models import TASTE_WORDS, BeanCard, BedReport, Recipe, Stage, TasteNote

DB = Path("runs/coach.sqlite3")  # git-ignored, like the audit trails
FULL = 15  # three axes of five points
FRESH_S = 30 * 60  # a tasting note that comes later than this is about some other cup
UNFINISHED = ("cancelled", "closed")  # kept in the history, but nobody learns from half a cup
_COLUMNS = {
    "at_ms": "INTEGER NOT NULL", "session": "TEXT", "reason": "TEXT", "bean": "TEXT", "origin": "TEXT", "process": "TEXT", "roast_date": "TEXT",
    "dose_g": "REAL", "water_g": "REAL", "duration_ms": "INTEGER", "held_ms": "INTEGER", "recipe": "TEXT", "visual_issues": "TEXT", "bed": "TEXT",
    "taste": "TEXT", "taste_words": "TEXT", "bloom": "INTEGER", "flow": "INTEGER", "finish": "INTEGER", "next_cup": "TEXT"}
_JSON = ("recipe", "visual_issues", "bed")


def _alike(a: str, b: str) -> bool:
    a, b = (re.sub(r"\W", "", text).lower() for text in (a, b))
    return min(len(a), len(b)) >= 2 and (a in b or b in a)


def same_bean(name: str, process: str, other: str, other_process: str) -> bool:
    """A label and the bar's notebook rarely agree on spaces, case or a prefix such as the country."""
    return _alike(name, other) and (not process or not other_process or _alike(process, other_process))


def total(cup: dict) -> int | None:
    return None if cup["bloom"] is None else cup["bloom"] + cup["flow"] + cup["finish"]


def carry_over(cup: dict) -> str:
    """The one change the last cup asked for, in at most 16 characters so it fits the banner. "" when it asked for none."""
    advice, word = cup["next_cup"] or "", TASTE_WORDS.get(cup["taste"], "")
    if not advice.startswith("下杯"):
        return "上次均衡，照着再来" if cup["taste"] == "balanced" else ""
    before, change = f"上次{word}，" if word else "上次建议：", advice.removeprefix("下杯")
    return next((text for text in (before + change, before + change.split("，")[0]) if len(text) <= 16), advice[:16])


class BrewStore:
    """`BrewStore()` lives in memory only, which is what replays, tests and the web sandbox use."""

    def __init__(self, path: Path | str = ":memory:", clock: Callable[[], float] = time.time) -> None:
        self._clock, self._lock, self._unopened = clock, threading.Lock(), ""
        try:
            if path != ":memory:":
                Path(path).parent.mkdir(parents=True, exist_ok=True)
            self._db = self._open(path)
        except (OSError, sqlite3.Error) as e:
            self._unopened = f"打不开 {path}，这次只记在内存里: {type(e).__name__}"
            self._db = self._open(":memory:")
        self.error = self._unopened

    @staticmethod
    def _open(path: Path | str) -> sqlite3.Connection:
        # The live loop writes while the web console's threads read; half a second is the longest it may wait for another process.
        db = sqlite3.connect(path, timeout=0.5, check_same_thread=False)
        try:
            db.row_factory = sqlite3.Row
            db.execute(f"CREATE TABLE IF NOT EXISTS brews (id INTEGER PRIMARY KEY, {', '.join(f'{k} {v}' for k, v in _COLUMNS.items())})")
            db.commit()
        except sqlite3.Error:
            db.close()
            raise
        return db

    def _run(self, sql: str, values: tuple | dict = ()) -> tuple[list[dict], int | None]:
        with self._lock:
            try:
                with self._db:
                    cursor = self._db.execute(sql, values)
                    rows = [dict(row) for row in cursor.fetchall()]
                self.error = self._unopened
                return rows, cursor.lastrowid
            except sqlite3.Error as e:
                self.error = f"读写失败: {type(e).__name__}"
                return [], None

    def close(self) -> None:
        with self._lock:
            self._db.close()

    # --- writing

    def _put(self, row: dict, cup_id: int | None) -> int | None:
        row = {k: json.dumps(v, ensure_ascii=False) if k in _JSON else v for k, v in row.items()}
        if cup_id is None:
            row["at_ms"] = round(self._clock() * 1000)
            return self._run(f"INSERT INTO brews ({', '.join(row)}) VALUES ({', '.join(f':{k}' for k in row)})", row)[1]
        self._run(f"UPDATE brews SET {', '.join(f'{k} = :{k}' for k in row)} WHERE id = :id", row | {"id": cup_id})
        return cup_id

    def save(self, audit: dict, cup_id: int | None = None) -> int | None:
        """One finished cup from its audit trail; with the id from before, the same cup again (somebody has tasted it since)."""
        bean, brew, taste, score = audit["bean"] or {}, audit["brew"], audit["taste"] or {}, audit["score"]
        return self._put({
            "session": audit["session"], "reason": brew["reason"], **{to: bean.get(key, "") for to, key in
                                                                      (("bean", "name"), ("origin", "origin"), ("process", "process"), ("roast_date", "roast_date"))},
            "dose_g": audit["dose"]["g"], "water_g": brew["water_g"], "duration_ms": round((brew["drained_s"] or brew["timer_ms"] / 1000) * 1000),
            "held_ms": brew["held_ms"], "recipe": audit["recipe"], "visual_issues": audit["visual_issues"], "bed": audit["bed"],
            "taste": taste.get("verdict", ""), "taste_words": taste.get("raw", ""), "bloom": score["bloom"], "flow": score["flow"], "finish": score["finish"],
            "next_cup": audit["next_cup"]}, cup_id)

    def add_taste(self, verdict: str, words: str = "", bean: BeanCard | None = None) -> dict | None:
        """A tasting note from outside the engine. It belongs to the newest cup, or stands for a cup of `bean` nobody recorded."""
        newest = next(iter(self.history(1)), None)
        if newest and self._clock() * 1000 - newest["at_ms"] <= FRESH_S * 1000 and (
                not bean or not newest["bean"] or same_bean(bean.name, bean.process, newest["bean"], newest["process"])):
            plan, bed = newest["recipe"], newest["bed"]
            marks = Score(*(5 if newest[k] is None else newest[k] for k in ("bloom", "flow", "finish")), ())
            advice = next_cup(Recipe(**plan | {"stages": tuple(Stage(**s) for s in plan["stages"])}), newest["duration_ms"] / 1000,
                              BedReport(**bed) if bed else None, TasteNote(verdict), set(newest["visual_issues"]), marks)
            cup_id = self._put({"taste": verdict, "taste_words": words, "next_cup": advice}, newest["id"])
        elif bean and bean.recipe:
            advice = next_cup(bean.recipe, bean.recipe.total_s, None, TasteNote(verdict), set(), Score(5, 5, 5, ()))
            cup_id = self._put({
                "session": "taste-only", "reason": "taste-only", "bean": bean.name, "origin": bean.origin, "process": bean.process, "roast_date": bean.roast_date,
                "dose_g": bean.recipe.dose_g, "water_g": bean.recipe.water_g, "duration_ms": round(bean.recipe.total_s * 1000), "held_ms": 0,
                "recipe": asdict(bean.recipe), "visual_issues": [], "bed": None, "taste": verdict, "taste_words": words, "next_cup": advice}, None)
        else:
            return None
        return next((cup for cup in self.history(1) if cup["id"] == cup_id), None)

    # --- reading

    def history(self, limit: int = 50) -> list[dict]:
        """Newest first."""
        cups = self._run("SELECT * FROM brews ORDER BY id DESC LIMIT ?", (limit,))[0]
        for cup in cups:
            cup.update({k: json.loads(cup[k] or "null") for k in _JSON}, score=total(cup))
        return cups

    def brief_for_bean(self, name: str, process: str = "") -> dict | None:
        """What to know before brewing this bean again, or None for the first cup.

        shortcut: reads the last 500 cups and compares names here, move the match into SQL when a bar keeps more.
        """
        cups = [c for c in self.history(500) if c["reason"] not in UNFINISHED and same_bean(name, process, c["bean"] or "", c["process"] or "")]
        if not cups:
            return None
        last = cups[0]
        best = max((c for c in cups if c["score"] is not None), key=lambda c: (c["score"], c["taste"] == "balanced", c["id"]), default=None)
        top = f"最佳 {best['score']}/{FULL}" if best else ""
        cue = carry_over(last) or (f"同豆{top} 分" if best else "")
        return {"bean": last["bean"], "cups": len(cups), "last": _short(last), "best": best and _short(best), "cue": cue,
                "line": cue if not best or "最佳" in cue else f"{cue} · {top}"}

    def progress(self) -> list[dict]:
        """Every bean with its finished cups, oldest first, for the score curves."""
        beans: list[dict] = []
        for cup in reversed(self.history(500)):
            if cup["reason"] in UNFINISHED or not cup["bean"]:
                continue
            bean = next((b for b in beans if same_bean(b["bean"], b["process"], cup["bean"], cup["process"] or "")), None)
            if bean is None:
                beans.append(bean := {"bean": cup["bean"], "process": cup["process"] or "", "cups": []})
            bean["cups"].append(_short(cup))
        return beans


def _short(cup: dict) -> dict:
    plan = cup["recipe"]
    return {"id": cup["id"], "at_ms": cup["at_ms"], "score": cup["score"], "taste": cup["taste"], "taste_word": TASTE_WORDS.get(cup["taste"], ""),
            "next_cup": cup["next_cup"], "held_ms": cup["held_ms"], "visual_issues": cup["visual_issues"],
            "recipe": {k: plan[k] for k in ("dose_g", "water_g", "temp_c", "grind")} | {"stages": len(plan["stages"])}}
