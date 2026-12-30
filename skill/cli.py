"""分杯教练 as a Skill: one tool per call, JSON in, JSON out.

    python3 skill/cli.py scan_bean --json '{"image_path": "eval/fixtures/bag.json"}'
    echo '{"timer_s": 41, "weight_g": 82, "flow_gps": 4.4}' | python3 skill/cli.py coach_step --session runs/cup.jsonl
    python3 skill/cli.py --manifest

Exit status: 0 with a result, 1 with {"error": …}. MiniCPM answers when MAP_API_KEY is set, otherwise the offline rules
do; the result names which one it was.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from shared_pour_coach import __version__  # noqa: E402
from shared_pour_coach.harness import SKILL, Toolbox  # noqa: E402
from shared_pour_coach.providers import get_provider  # noqa: E402


def manifest() -> dict:
    return {
        "name": "shared-pour-coach", "version": __version__, "title": "分杯 · AI 陪同手冲教练",
        "description": "看豆袋、看注水、看粉床的手冲咖啡教练：把电子秤读数和 MiniCPM 的画面判断合在一起，只在需要时说一句话。",
        "license": "MIT", "requires": "python>=3.10",
        "command": ["python3", "skill/cli.py", "{tool}", "--json", "{arguments}"],
        "environment": {"MAP_API_KEY": "可选，个人 MAP Key；没有就用离线规则", "SHARED_POUR_MAP_BASE_URL": "可选，默认 https://api.modelbest.cn"},
        "tools": [{"name": name, **spec} for name, spec in SKILL.items()]}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("tool", nargs="?", choices=SKILL)
    parser.add_argument("--json", metavar="ARGS", help="arguments as a JSON object; without it they are read from stdin")
    parser.add_argument("--provider", choices=("map", "offline"), default="map" if os.environ.get("MAP_API_KEY") else "offline")
    parser.add_argument("--session", type=Path, metavar="FILE", help="lets coach_step remember the cup between calls")
    parser.add_argument("--manifest", action="store_true", help="print skill.json and exit")
    options = parser.parse_args(argv)
    if options.manifest:
        print(json.dumps(manifest(), ensure_ascii=False, indent=2))
        return 0
    if not options.tool:
        parser.error("choose a tool: " + ", ".join(SKILL))
    text = options.json if options.json is not None else "" if sys.stdin.isatty() else sys.stdin.read()
    try:
        args = json.loads(text or "{}")
    except ValueError:
        result = {"error": "参数不是 JSON"}
    else:
        try:
            result = Toolbox(get_provider(options.provider), session=options.session).call(options.tool, args)
        except (RuntimeError, OSError, ValueError, KeyError, TypeError) as e:  # no key, or a session file that is not ours
            result = {"error": f"{type(e).__name__}: {e}"}
    print(json.dumps({"provider": options.provider} | result, ensure_ascii=False))
    return 1 if "error" in result else 0


if __name__ == "__main__":
    raise SystemExit(main())
