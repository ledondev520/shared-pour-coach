"""Compare a scale-and-timer coach with the full camera-and-voice coach on the synthetic scenarios.

    python3 eval/benchmark.py                    all scenarios, rewrites eval/benchmark_result.json
    python3 eval/benchmark.py --only fast_flow   one scenario with its cue timeline, writes nothing

Both systems are the same engine; the baseline just has no model provider. Everything is deterministic,
so the result file changes only when the code or the scenarios do.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from statistics import median

from scenarios import START_MS, Mistake, Scenario, all_scenarios

from shared_pour_coach.engine.fusion import POLICIES
from shared_pour_coach.providers import ProviderError
from shared_pour_coach.providers.offline import OfflineProvider
from shared_pour_coach.session import run_replay

RESULT = Path(__file__).with_name("benchmark_result.json")
NOTE = ("合成场景 + 离线规则 provider：只验证状态机、门控、融合和冷却这套离线流程，"
        "不代表真实 MiniCPM 的识别准确率，也不是松果 CAM 实机结果。"
        " Synthetic scenes and a rule-based stand-in: this checks the offline harness, not MiniCPM's accuracy and not live PineaCAM hardware.")
PROBLEMS = {"overpour", "hold", "flow_fast", "wall_pour", "slurry_high", "channeling", "bloom_dry", "bloom_weak", "late", "scale_lost"}
ACCEPTS = {"slurry_high": {"slurry_high", "hold"}}  # waiting is the same message, given before the pour
GRACE_S = 5.0  # model time plus the pause between two sentences
SYSTEMS = {"baseline": "计时器 + 秤", "coach": "多模态教练"}
assert PROBLEMS <= POLICIES.keys()


class Outage(OfflineProvider):
    def observe(self, frame, context):
        raise ProviderError("模拟视觉模型不可用")

    def review_bed(self, frame, context):
        raise ProviderError("模拟粉床模型不可用")

    def scan_bean(self, frame):
        raise ProviderError("模拟豆袋识别不可用")

    def route(self, text, context):
        raise ProviderError("模拟语音路由不可用")


def look_up(path: str, outcome: dict, cues: list) -> object:
    """`cue:CODE` is everything said under that code, `a.b` a field of the audit trail, `a.#` a length."""
    if path.startswith("cue:"):
        return " / ".join(c.text for c in cues if c.code == path[4:])
    value: object = outcome
    for key in path.split("."):
        value = len(value) if key == "#" else (value or {}).get(key)
    return value


def holds(got: object, wanted: object, path: str) -> bool:
    if isinstance(wanted, tuple):
        return got is not None and wanted[0] <= got <= wanted[1]
    if isinstance(wanted, str) and (path.startswith("cue:") or path == "next_cup"):
        return wanted in (got or "")
    return got == wanted


def run(scenario: Scenario, system: str) -> dict:
    provider = None if system == "baseline" else Outage() if scenario.outage else OfflineProvider()
    cues: list = []
    engine = run_replay(scenario.records, provider, bean=scenario.bean, session=scenario.id, on_tick=lambda now, _, new: cues.extend(new))
    outcome = engine.completed[-1] if engine.completed else {"bean": vars(engine.bean) if engine.bean else None}
    said = [(c.code, (c.t_ms - START_MS) / 1000) for c in cues if c.code in PROBLEMS]

    def names(code: str, at_s: float, mistake: Mistake) -> bool:
        return code in ACCEPTS.get(mistake.code, {mistake.code}) and mistake.start_s <= at_s <= mistake.end_s + GRACE_S

    delays = [min((t - m.start_s for code, t in said if names(code, t, m)), default=None) for m in scenario.mistakes]
    minutes = outcome.get("brew", {}).get("timer_ms", 0) / 60_000
    unmatched = [f"{t:.1f}s {code}" for code, t in said if not any(names(code, t, m) for m in scenario.mistakes)]
    voice_drift = unmatched if system == "baseline" and scenario.voice_mutated else []
    result = {
        "said": [f"{t:.1f}s {code}" for code, t in said],
        "caught": [{"mistake": m.code, "seen_by": m.seen_by, "delay_s": None if d is None else round(d, 1)} for m, d in zip(scenario.mistakes, delays)],
        "false_alarms": [] if voice_drift else unmatched,
        "stages_announced": min(scenario.stages, sum(c.code == "stage" for c in cues)),
    }
    if voice_drift:
        result["voice_drift"] = voice_drift
    if minutes:
        during = [c for c in cues if c.spoken and START_MS <= c.t_ms <= START_MS + minutes * 60_000]
        result["spoken_per_min"] = round(len(during) / minutes, 1)
    if provider:
        result["checks"] = [{"skill": skill, "what": path, "ok": holds(look_up(path, outcome, cues), wanted, path)} for skill, path, wanted in scenario.checks]
        result["vision"] = {k: outcome["vision_gate"][k] for k in ("frames", "calls")} if "vision_gate" in outcome else None
    return result | {"_cues": cues}


def summarise(runs: list[tuple[Scenario, dict]]) -> dict:
    caught = [c for _, r in runs for c in r["caught"]]
    drift = sum(len(r.get("voice_drift", ())) for _, r in runs)
    alarms = sum(len(r["false_alarms"]) for _, r in runs)
    total = sum(len(r["said"]) - len(r.get("voice_drift", ())) for _, r in runs)
    rates = [r["spoken_per_min"] for _, r in runs if "spoken_per_min" in r]

    def sensor(name: str) -> dict:
        delays = [c["delay_s"] for c in caught if c["seen_by"] == name]
        named = [d for d in delays if d is not None]
        return {"caught": len(named), "total": len(delays), "median_delay_s": round(median(named), 1) if named else None}

    out = {"mistakes": {name: sensor(name) for name in ("scale", "camera")},
           "problem_cues": total, "false_alarms": alarms,
           **({"voice_drift": drift} if drift else {}),
           "stages_announced": {"done": sum(r["stages_announced"] for _, r in runs), "total": sum(s.stages for s, _ in runs)},
           "spoken_per_min": {"median": round(median(rates), 1), "max": max(rates)}}
    checks = [c for _, r in runs for c in r.get("checks", ())]
    if checks:
        out["skills"] = {skill: {"passed": sum(c["ok"] for c in checks if c["skill"] == skill), "total": sum(c["skill"] == skill for c in checks)}
                         for skill in sorted({c["skill"] for c in checks})}
        gates = [r["vision"] for _, r in runs if r.get("vision")]
        frames, calls = sum(g["frames"] for g in gates), sum(sum(g["calls"].values()) for g in gates)
        out["vision_gate"] = {"frames": frames, "calls": calls, "share": round(calls / frames, 3)}
        emitted = {c.code for _, r in runs for c in r["_cues"] if c.code in POLICIES}
        out["policy_coverage"] = {"emitted": len(emitted), "total": len(POLICIES), "missing": sorted(POLICIES.keys() - emitted)}
    return out


def benchmark(scenarios: list[Scenario]) -> dict:
    runs = {system: [(s, run(s, system)) for s in scenarios] for system in SYSTEMS}
    details = [{"id": s.id, "group": s.group, "title": s.title,
                **({"voice_mutated": True} if s.voice_mutated else {}),
                **{system: {k: v for k, v in runs[system][i][1].items() if k != "_cues"} for system in SYSTEMS}} for i, s in enumerate(scenarios)]
    return {"schema": "shared-pour-coach/benchmark@1", "note": NOTE, "synthetic": True, "live_hardware": False, "provider": "offline",
            "scenario_count": len(scenarios), "summary": {system: summarise(runs[system]) for system in SYSTEMS}, "scenarios": details}


def rows(result: dict) -> list[tuple[str, str, str]]:
    """(measure, baseline, coach), ready to print."""
    base, coach = (result["summary"][s] for s in SYSTEMS)

    def share(x: dict, done: str = "caught") -> str:
        return f"{x[done]}/{x['total']}"

    def named(sensor: str) -> list[str]:
        return [share(x["mistakes"][sensor]) + (f"，{d} s" if (d := x["mistakes"][sensor]["median_delay_s"]) is not None else "") for x in (base, coach)]

    return [("秤看得见的错误，指出，中位延迟", *named("scale")),
            ("只有画面看得见的错误，指出，中位延迟", *named("camera")),
            ("误报 / 全部纠错提示", *(f"{x['false_alarms']}/{x['problem_cues']}" for x in (base, coach))),
            ("分段播报", *(share(x["stages_announced"], "done") for x in (base, coach))),
            ("每分钟说话次数，中位 / 最高", *(f"{x['spoken_per_min']['median']} / {x['spoken_per_min']['max']}" for x in (base, coach)))]


def faults(item: dict, system: str) -> list[str]:
    """What went wrong in one scenario. The baseline is not blamed for what no scale can show or unheard voice recipe changes."""
    r = item[system]
    alarms = [] if system == "baseline" and item.get("voice_mutated") else r["false_alarms"]
    return ([f"漏报 {c['mistake']}" for c in r["caught"] if c["delay_s"] is None and (system == "coach" or c["seen_by"] == "scale")]
            + [f"误报 {x}" for x in alarms] + [f"未通过 {c['skill']}:{c['what']}" for c in r.get("checks", ()) if not c["ok"]])


def report(result: dict) -> str:
    coach = result["summary"]["coach"]
    gate, cov = coach["vision_gate"], coach["policy_coverage"]
    lines = ["\t".join(row) for row in [("指标", *SYSTEMS.values()), *rows(result)]]
    missing = f"（未触发：{', '.join(cov['missing'])}）" if cov["missing"] else ""
    lines += ["", f"视觉调用：{gate['frames']} 帧里送出 {gate['calls']} 帧（{gate['share']:.0%}）",
              f"策略覆盖：{cov['emitted']}/{cov['total']}{missing}",
              "功能检查：" + "，".join(f"{skill} {v['passed']}/{v['total']}" for skill, v in coach["skills"].items())]
    lines += [f"  {item['id']} [{title}] " + "，".join(bad) for item in result["scenarios"] for system, title in SYSTEMS.items() if (bad := faults(item, system))]
    return "\n".join([f"{result['scenario_count']} 个合成场景", *lines, "", result["note"]])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--only", metavar="ID", help="run one scenario and print its timeline")
    parser.add_argument("--output", type=Path, default=RESULT)
    args = parser.parse_args()
    scenarios = all_scenarios()
    if args.only:
        chosen = [s for s in scenarios if s.id == args.only]
        if not chosen:
            parser.error("没有这个场景，可选：" + " ".join(s.id for s in scenarios))
        for system, title in SYSTEMS.items():
            result = run(chosen[0], system)
            print(f"== {chosen[0].title} · {title}")
            for cue in result.pop("_cues"):
                print(f"{(cue.t_ms - START_MS) / 1000:7.1f}s {cue.code:12s} {'' if cue.spoken else '(只显示) '}{cue.text}")
            print(json.dumps(result, ensure_ascii=False))
        return 0
    result = benchmark(scenarios)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(report(result))
    print(f"\n写入 {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
