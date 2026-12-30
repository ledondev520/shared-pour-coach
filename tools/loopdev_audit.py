#!/usr/bin/env python3
"""Desensitized telemetry & benchmark audit snapshot for LoopDev -> Stitch Loop sync.

Python 3.10+ stdlib only. Outputs a compact JSON document to stdout with:
- git HEAD revision
- offline benchmark summary from eval/benchmark_result.json
- local real-board audit run statistics from runs/ (counts/errors only; no private notes)
- read-only live coffee bar summary from https://withkeya.com/coffee/api/status
  (gracefully degrades when offline; never includes guest names, cookies, or comments)
"""
from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from shared_pour_coach.hal import scale as scale_mod  # noqa: E402
from shared_pour_coach.harness import describe_status  # noqa: E402


def _git_head() -> str:
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "--short=12", "HEAD"],
            cwd=str(ROOT),
            text=True,
            timeout=10,
        ).strip()
    except Exception:
        return "unknown"


def _benchmark_summary() -> dict:
    path = ROOT / "eval/benchmark_result.json"
    if not path.is_file():
        return {"present": False}
    data = json.loads(path.read_text(encoding="utf-8"))
    summary = data.get("summary") or {}
    coach = summary.get("coach") or {}
    baseline = summary.get("baseline") or {}
    skills = coach.get("skills") or {}
    passed = sum(int(v.get("passed", 0)) for v in skills.values() if isinstance(v, dict))
    total = sum(int(v.get("total", 0)) for v in skills.values() if isinstance(v, dict))
    return {
        "present": True,
        "scenario_count": int(data.get("scenario_count", 0)),
        "coach_camera_caught": (coach.get("mistakes") or {}).get("camera", {}).get("caught"),
        "coach_camera_total": (coach.get("mistakes") or {}).get("camera", {}).get("total"),
        "baseline_camera_caught": (baseline.get("mistakes") or {}).get("camera", {}).get("caught"),
        "coach_false_alarms": coach.get("false_alarms"),
        "baseline_false_alarms": baseline.get("false_alarms"),
        "skills_passed": passed,
        "skills_total": total,
    }


def _live_runs_summary() -> dict:
    runs_dir = ROOT / "runs"
    if not runs_dir.is_dir():
        return {"count": 0, "model_errors": 0}
    files = sorted(runs_dir.glob("*.json"))
    model_errors = 0
    total_calls = 0
    for f in files[-20:]:
        try:
            payload = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        records = payload if isinstance(payload, list) else [payload]
        for rec in records:
            if not isinstance(rec, dict):
                continue
            for call in rec.get("model_calls") or []:
                if isinstance(call, dict):
                    total_calls += 1
                    if call.get("error"):
                        model_errors += 1
    return {"count": len(files), "recent_model_calls": total_calls, "model_errors": model_errors}


def _bar_snapshot() -> dict:
    try:
        described = describe_status(scale_mod.StatusPoller().fetch())
    except Exception:
        return {"reachable": False}
    bean = described.get("bean") or {}
    rec = described.get("recipe") or {}
    sc = described.get("scale") or {}
    return {
        "reachable": True,
        "brews_recorded": int(described.get("brews_recorded") or 0),
        "active_bean_name": str(bean.get("name") or "")[:40],
        "freshness": str(bean.get("freshness") or "")[:40],
        "recipe_stage_count": len(rec.get("stages") or []),
        "scale_online": bool(sc.get("online")),
    }


def main() -> int:
    payload = {
        "project": "shared-pour-coach",
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "git_head": _git_head(),
        "benchmark": _benchmark_summary(),
        "live_runs": _live_runs_summary(),
        "bar_snapshot": _bar_snapshot(),
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
