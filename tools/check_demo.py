"""Check the whole offline demo with one command: no hardware, no network, no key, nothing to install.

    python3 tools/check_demo.py

Exit status 0 means that the tests pass, that the demo cup and the benchmark give the published results again,
and that docs/sample/ and docs/hud/ belong to this code. It says nothing about a real board or a real model.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import build_showcase

ROOT = build_showcase.ROOT
ENV = {k: v for k, v in os.environ.items() if not k.startswith(("MAP_", "SHARED_POUR_"))}  # a key in this shell must not make it a paid run


def python(*args: str) -> tuple[int, str]:
    done = subprocess.run([sys.executable, *args], cwd=ROOT, env=ENV, text=True, encoding="utf-8", stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    return done.returncode, done.stdout


def unit_tests(folder: Path) -> tuple[bool, str, str]:
    code, out = python("-m", "unittest", "discover", "-s", "tests")
    ran, skipped = re.search(r"^Ran (\d+) test", out, re.M), re.search(r"skipped=(\d+)", out)
    return code == 0, f"单元测试：跑了 {ran[1] if ran else 0} 个" + (f"，其中 {skipped[1]} 个跳过" if skipped else ""), out


def replay(folder: Path) -> tuple[bool, str, str]:
    """The same cup twice with the camera, then once without it: identical first, different second."""
    cups = []
    for name, provider in (("a", "offline"), ("b", "offline"), ("c", "none")):
        code, out = python("-m", "shared_pour_coach", "replay", "--provider", provider, "--audit", str(folder / name))
        if code:
            return False, "回放示例", out
        cups += json.loads((folder / name).read_text(encoding="utf-8"))
    first, again, blind = cups
    held, blind_held = (cup["brew"]["held_ms"] / 1000 for cup in (first, blind))
    ok = first == again and first["visual_issues"] == ["wall_pour"] and not blind["visual_issues"] and held > 0 and not blind_held
    return ok, f"回放示例：{len(first['cues'])} 句提示，两次相同；有画面时指出冲壁、第 3 段推迟 {held:.1f} 秒，拿掉画面就都没有", json.dumps([first, blind], ensure_ascii=False)


def evaluation(folder: Path) -> tuple[bool, str, str]:
    code, out = python("eval/benchmark.py", "--output", str(folder / "result.json"))
    same = code == 0 and (folder / "result.json").read_text(encoding="utf-8") == build_showcase.RESULT.read_text(encoding="utf-8")
    return same, "评测：重跑结果和 eval/benchmark_result.json 一致" if same else "评测：重跑结果和 eval/benchmark_result.json 不一致", out


def showcase(folder: Path) -> tuple[bool, str, str]:
    old = build_showcase.stale()
    return not old, "演示页和 HUD 图：由现在的代码生成", "过期：" + "、".join(old) + "，运行 python3 tools/build_showcase.py"


def main(steps=(unit_tests, replay, evaluation, showcase)) -> int:
    failed = 0
    with tempfile.TemporaryDirectory() as folder:
        for step in steps:
            ok, note, output = step(Path(folder))
            print(f"[{'通过' if ok else '失败'}] {note}", flush=True)
            if not ok:
                failed += 1
                print(output[-3000:])
    print(f"{failed} 项没通过" if failed else "全部通过。这只说明离线流程可以复现，不代表真机和真实模型的表现。")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
