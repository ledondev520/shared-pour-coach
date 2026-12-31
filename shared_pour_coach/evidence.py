"""Which model call was behind which sentence: read from an audit trail, for the web console, the showcase and the submission."""
from __future__ import annotations

from .hal.display import bed_line
from .models import BedReport

WORDS = {"pour": {"center": "水流在中心", "ring": "水流绕圈", "wall": "水流冲到滤纸", "none": "没有注水"},
         "slurry": {"low": "液面低", "ok": "液面正常", "high": "液面高"}}
VIEWS = {"steam": "蒸汽挡住了", "blocked": "被手或壶挡住了", "dark": "太暗"}
REASONS = {"scan": "扫豆袋", "motion": "画面变了", "cadence": "隔太久没看", "boundary": "快到下一段",
           "confirm": "再确认一次", "anomaly": "秤的读数反常", "voice": "语音指令", "question": "冲煮提问",
           "review": "冲完看粉床", "taste": "整理口感"}
_VISION = ("vision",)
BED_MARKS = ("细粉堵塞", "粉床不平", "挂壁多")  # reasons in engine/review.py that only the bed picture can give
BEHIND = {  # cue: the roles whose answer can cause it. Every other cue comes from the scale, the clock or a finger
    "scan_retry": ("ocr",), "bean": ("ocr",), "wall_pour": _VISION, "slurry_high": _VISION, "channeling": _VISION, "bloom_dry": _VISION, "bloom_weak": _VISION,
    "hold": _VISION, "drained": _VISION, "view_lost": _VISION, "ask_taste": ("bed",), "bed_unclear": ("bed",), "answer": ("omni", "router"),
    "adjusted": ("router", "omni"), "refused": ("router", "omni"), "result": ("router",)}


def looked(result: dict) -> str:
    if result.get("view", "clear") != "clear":
        return VIEWS.get(result["view"], "看不清")
    return "，".join(names[result[key]] for key, names in WORDS.items() if result.get(key) in names) or "看不清"


def summary(call: dict, said: dict[int, str]) -> str:
    """What the model answered. `said` holds the spoken sentences by the time they were heard."""
    role, result = call["role"], call["result"]
    if call.get("error"):
        return f"没有答案：{call['error']}"
    if role == "ocr":
        return f"{result['name']}，{result.get('process', '')}".rstrip("，") if result.get("name") else "什么都没认出来"
    if role == "vision":
        return looked(result)
    if role == "bed":
        return bed_line(BedReport(**result)) or "看不清"
    if role == "omni":
        return f"“{result.get('said', '')}” → {result.get('text', '')}"
    heard = result.get("raw") or said.get(call["t_ms"], "")
    if result.get("name") == "set_water":
        return f"“{heard}” → 改水量 {result['value']:.0f} 克"
    return f"“{heard}”" + "".join(f" → {word}" for word in (result.get("name") or result.get("verdict"),) if word)


def explain(trail: dict) -> list[dict]:
    """The model calls of an audit, or of `CoachEngine.trail()`, each with `saw` and, when it changed what the coach did, `changed`."""
    said = {v["t_ms"]: v["text"] for v in trail["voice"]}
    calls = [call | {"saw": summary(call, said), "changed": ""} for call in trail["model_calls"]]
    for cue in trail["cues"]:
        behind = next((c for c in reversed(calls) if c["used"] and c["role"] in BEHIND.get(cue["code"], ()) and c["t_ms"] + c["latency_ms"] <= cue["t_ms"]
                       and (cue["code"] != "result" or c["reason"] == "taste")), None)
        if behind and not behind["changed"]:
            behind["changed"] = cue["text"]
    lost = "；".join(why for why in trail.get("score", {}).get("reasons", ()) if why.endswith(BED_MARKS))
    bed = next((c for c in reversed(calls) if c["used"] and c["role"] == "bed"), None)
    if bed and lost:
        bed["changed"] = lost
    return calls
