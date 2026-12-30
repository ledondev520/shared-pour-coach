"""Hand a finished cup to the shared-pour notebook. Without two separate switches it only writes down what it would send.

The live notebook accepts anonymous writes, so nothing on the server would stop an accident; the guard has to
be here. A request leaves this machine only if the caller passes `dry_run=False` AND the environment says
SHARED_POUR_SYNC_WRITE=1.

Never sent: `notes` of an existing brew (the server overwrites what somebody typed there) and comments (each
one starts a paid AI reply).
"""
from __future__ import annotations

import http.client
import json
import os
import re
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path

from .net import NoRedirect, opener

BASE_URL = "https://withkeya.com/coffee"
SWITCH = "SHARED_POUR_SYNC_WRITE"
OUTBOX = Path("runs/outbox.jsonl")
VERDICTS = ("sour_weak", "balanced", "bitter_astringent")
_ALLOWED = re.compile(r"/api/brews/(?:[1-9]\d*|manual)")


@dataclass(frozen=True)
class Write:
    path: str
    body: dict
    note: str  # what the request does, in plain words


def taste_write(brew_id: int, verdict: str, said: str = "") -> Write:
    if verdict not in VERDICTS:
        raise ValueError(f"口感只能是 {'、'.join(VERDICTS)}")
    return Write(f"/api/brews/{brew_id}", {"taste_feedback": verdict}, f"给第 {brew_id} 杯记口感" + (f"；原话只留在本机：{said}" if said else ""))


def plan(audit: dict, brew_id: int | None = None) -> Write | None:
    """With a brew id (the ESP32 recorded the cup) only the taste is new. Without one the notebook has never seen it."""
    verdict = (audit["taste"] or {}).get("verdict", "")
    if brew_id:
        return taste_write(brew_id, verdict) if verdict else None
    brew, bean, score = audit["brew"], audit["bean"] or {}, audit["score"]
    seconds, water = brew["drained_s"] or brew["timer_ms"] / 1000, brew["water_g"]
    if not (15 <= seconds <= 900 and 30 <= water <= 2000):  # the server's own limits
        return None
    temps = [float(t) for t in re.findall(r"\d+(?:\.\d+)?", audit["recipe"]["temp_c"])]
    said = (audit["taste"] or {}).get("raw", "")
    return Write("/api/brews/manual", {
        "source": "web_ble",  # the only source whose curve the server keeps
        "duration_s": round(seconds, 1), "final_g": water, "dose_g": audit["dose"]["g"], "temp_c": sum(temps) / len(temps) if temps else None,
        "bean": bean.get("name", "")[:100], "bean_id": bean.get("bean_id"), "points": brew["points"],
        "notes": f"分杯教练：闷蒸 {score['bloom']} / 稳流 {score['flow']} / 收尾 {score['finish']}。{audit['next_cup']}。" + (f"口感：{said}" if said else ""),
        "analyze": False,  # true would start a paid AI review
    }, "新建一杯；服务器会顺带刷新豆子建议")


def send(write: Write, *, dry_run: bool = True, outbox: Path = OUTBOX) -> str:
    """Returns "dry-run", "sent" or "failed: …". Every plan lands in the outbox with that state, so nothing is lost.

    Never retried: creating a brew twice makes two brews.
    """
    if not _ALLOWED.fullmatch(write.path):
        raise ValueError(f"不允许写入 {write.path}")
    state = "dry-run" if dry_run or os.environ.get(SWITCH) != "1" else _post(write)
    keep(write, state, outbox)
    return state


def keep(write: Write, state: str, outbox: Path = OUTBOX) -> None:
    outbox.parent.mkdir(parents=True, exist_ok=True)
    with open(outbox, "a", encoding="utf-8") as lines:
        lines.write(json.dumps({"state": state} | asdict(write), ensure_ascii=False) + "\n")


def _post(write: Write) -> str:
    base = os.environ.get("SHARED_POUR_URL", BASE_URL).rstrip("/")
    request = urllib.request.Request(base + write.path, json.dumps(write.body).encode(), {"Content-Type": "application/json", "X-Notebook": "1"})
    try:
        with opener(NoRedirect).open(request, timeout=10):
            return "sent"
    except urllib.error.HTTPError as e:
        e.close()
        return f"failed: HTTP {e.code}"
    except (OSError, http.client.HTTPException) as e:
        return f"failed: {type(e).__name__}"  # it may still have arrived; look before sending it again by hand
