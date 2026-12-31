"""Ask MiniCPM-V 1B and 35B about the same brewing pictures: how long each takes, and where they disagree.

    python3 tools/compare_models.py                 # the pictures the coach would send in the demo cup
    python3 tools/compare_models.py cup.jsonl       # the same for another recording
    python3 tools/compare_models.py pictures/       # every .jpg, .png and .ppm in a folder
    python3 tools/compare_models.py --offline       # no network and no key; checks this tool, not the models

Without --offline it needs MAP_API_KEY and sends every picture to MAP once per model. The pictures have no labels, so
this measures agreement, not accuracy: two models can be wrong together.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import time
from pathlib import Path
from statistics import median

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from shared_pour_coach.engine.fusion import trusted  # noqa: E402
from shared_pour_coach.hal.display import clock  # noqa: E402
from shared_pour_coach.hal.scale import load_replay  # noqa: E402
from shared_pour_coach.models import BrewObservation, FramePacket  # noqa: E402
from shared_pour_coach.providers import MODELS, Provider, ProviderError, get_provider  # noqa: E402
from shared_pour_coach.providers.offline import OfflineProvider  # noqa: E402
from shared_pour_coach.session import DEMO, run_replay  # noqa: E402

FAST, CAREFUL = MODELS["vision"], MODELS["bed"]
MIME = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".ppm": "image/x-portable-pixmap"}
HOPELESS = (401, 402, 403, 429)  # wrong key, no credit, too many requests: the next picture would fare no better
JUDGEMENTS = {"usable": "画面能不能用", "pour": "水流落点", "slurry": "液面高低", "channeling": "粉床冲坑", "bloom": "闷蒸状态", "warnings": "会提醒什么"}


class _Recorder(OfflineProvider):
    """Notes what FrameGate lets through, with the context that goes along."""

    def __init__(self) -> None:
        self.asked: list[tuple[str, FramePacket, dict]] = []

    def observe(self, frame: FramePacket, context: dict) -> BrewObservation:
        self.asked.append((clock(context.get("timer_s", 0)), frame, context))
        return super().observe(frame, context)

    def answer(self, *args, **kwargs):
        before = len(self.asked)
        said = super().answer(*args, **kwargs)
        del self.asked[before:]  # looking at the picture of a question is the omni role's work
        return said


def pictures(source: Path) -> list[tuple[str, FramePacket, dict]]:
    """(name, picture, context) from a recording or a folder."""
    if source.is_dir():
        files = sorted(p for p in source.iterdir() if p.suffix.lower() in MIME)
        return [(p.name, FramePacket(0, p.read_bytes(), MIME[p.suffix.lower()], source="file"), {}) for p in files]
    recorder = _Recorder()
    run_replay(load_replay(source), recorder, folder=source.parent)
    return recorder.asked


def judge(seen: BrewObservation, context: dict) -> dict:
    """What the coach takes from an answer. A picture it does not trust says nothing about the water."""
    if not trusted(seen):
        return {"usable": False, "warnings": []}
    bloom = {"bloom": seen.bloom} if context.get("bloom") else {}
    warnings = [name for name, found in (("wall_pour", seen.pour == "wall"), ("slurry_high", seen.slurry == "high"), ("channeling", seen.channeling == "clear"),
                                         ("bloom", bloom.get("bloom") in ("weak", "dry_patch"))) if found]
    return {"usable": True, "pour": seen.pour, "slurry": seen.slurry, "channeling": seen.channeling, **bloom, "warnings": warnings}


def compare(shots: list[tuple[str, FramePacket, dict]], models: dict[str, Provider], *, timed: bool = True) -> dict:
    """Ask everyone about every picture, taking turns to go first."""
    ids, rows, stopped = list(models), [], ""
    for i, (name, frame, context) in enumerate(shots):
        row = {"picture": name, "answers": {}, "ms": {}, "errors": {}}
        for model in ids if i % 2 == 0 else ids[::-1]:
            began = time.monotonic()
            try:
                row["answers"][model] = judge(models[model].observe(frame, context), context)
                row["ms"][model] = round((time.monotonic() - began) * 1000) if timed else None
            except ProviderError as e:
                row["errors"][model] = str(e)
                if e.status in HOPELESS:
                    stopped = f"{model}：{e}"
        rows.append(row)
        if stopped:
            break
    both = [r["answers"] for r in rows if len(r["answers"]) == len(ids)]
    agreement = {}
    for key in JUDGEMENTS:
        pairs = [[a[m][key] for m in ids] for a in both if all(key in a[m] for m in ids)]
        agreement[key] = {"same": sum(all(value == pair[0] for value in pair) for pair in pairs), "of": len(pairs)}
    speed = {}
    for model in ids:
        ms = sorted(r["ms"][model] for r in rows if r["ms"].get(model) is not None)
        speed[model] = {"answered": sum(model in r["answers"] for r in rows), "asked": sum(model in r["answers"] or model in r["errors"] for r in rows),
                        "median_ms": round(median(ms)) if ms else None, "p90_ms": ms[math.ceil(0.9 * len(ms)) - 1] if ms else None}
    return {"schema": "shared-pour-coach/compare@1", "pictures": len(shots), "models": speed, "agreement": agreement, "stopped": stopped, "rows": rows}


def report(result: dict) -> str:
    out = []
    for model, s in result["models"].items():
        pace = f"中位数 {s['median_ms']} ms，九成在 {s['p90_ms']} ms 以内" if s["median_ms"] is not None else "没有计时"
        out.append(f"{model}：答出 {s['answered']}/{s['asked']} 张，{pace}")
    out += ["", "两个模型说法相同："]
    out += [f"  {JUDGEMENTS[key]}  {n['same']}/{n['of']}" for key, n in result["agreement"].items() if n["of"]] or ["  没有一张图两边都答了"]
    split = [f"  {r['picture']}  {JUDGEMENTS[key]}：" + " / ".join(str(a[key]) for a in r["answers"].values() if key in a)
             for r in result["rows"] if len(r["answers"]) == len(result["models"]) for key in JUDGEMENTS
             if len({str(a[key]) for a in r["answers"].values() if key in a}) > 1]
    if split:
        out += ["", f"说法不同（{' / '.join(result['models'])}）：", *split[:20], *([f"  还有 {len(split) - 20} 处，用 --out 存下来看"] if len(split) > 20 else [])]
    failed = sorted({f"  {model}：{why}" for r in result["rows"] for model, why in r["errors"].items()})
    if failed:
        out += ["", "没答出来的原因：", *failed]
    if result["stopped"]:
        out += ["", f"提前停了，{result['stopped']}"]
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=f"同一批冲煮画面，比较 {FAST} 和 {CAREFUL} 的延迟与判断是否一致")
    parser.add_argument("source", type=Path, nargs="?", default=DEMO, help="回放 .jsonl，或一个装图片的文件夹；默认是仓库里的示例")
    parser.add_argument("--offline", action="store_true", help="不联网，两边都用固定规则作答，只检查这个工具能不能跑")
    parser.add_argument("--limit", type=int, metavar="张", help="最多问几张，均匀地挑")
    parser.add_argument("--out", type=Path, metavar="文件", help="把逐张结果存成 JSON")
    args = parser.parse_args(argv)
    if args.limit is not None and args.limit < 1:
        parser.error("--limit 至少是 1")
    try:
        shots = pictures(args.source)
        if args.limit and args.limit < len(shots):
            shots = [shots[i * len(shots) // args.limit] for i in range(args.limit)]
        if not shots:
            raise SystemExit(f"{args.source} 里没有冲煮画面")
        models = {name: get_provider("offline" if args.offline else "map") for name in (FAST, CAREFUL)}
    except (OSError, ValueError, ProviderError) as e:
        raise SystemExit(str(e).replace("--provider offline", "--offline")) from None
    if not args.offline:
        for name, provider in models.items():
            provider.models = provider.models | {"vision": name}
    print(f"{args.source.name}：{len(shots)} 张画面，每张问两个模型" + ("" if args.offline else f"，共 {2 * len(shots)} 次联网调用"))
    result = {"offline": args.offline} | compare(shots, models, timed=not args.offline)
    print(report(result))
    print("\n离线：两边是同一套固定规则，说法当然相同。这只说明工具能跑，不是模型成绩。" if args.offline else "\n图片没有标准答案：这里比的是两个模型像不像，不是谁对。")
    if args.out:
        args.out.write_text(json.dumps(result, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        print(f"写入 {args.out}")
    return 0 if any(n["of"] for n in result["agreement"].values()) and not result["stopped"] else 1


if __name__ == "__main__":
    sys.exit(main())
