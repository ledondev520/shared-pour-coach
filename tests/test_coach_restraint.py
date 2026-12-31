"""Additive-only product and hardware redline tests for shared-pour-coach.

Listed in `ADDITIVE_ONLY_FILES` inside `.github/workflows/ci.yml`: automated
Stitch Loop PRs may only add assertions here, never delete or edit existing lines.
"""
from __future__ import annotations

import ast
import inspect
import re
import sys
import tomllib
import unittest
from pathlib import Path

from shared_pour_coach import cli, harness, net, sync
from shared_pour_coach import web_server
from shared_pour_coach.hal import board, display, scale
from shared_pour_coach.providers import minicpm_openai

ROOT = Path(__file__).resolve().parent.parent


class CoachProductRedlineTests(unittest.TestCase):
    def test_pineacam_hud_resolution_stays_640x480(self):
        self.assertEqual((display.WIDTH, display.HEIGHT), (640, 480))

    def test_pineacam_hardware_safety_constants_intact(self):
        self.assertEqual(board.BUSY_FILE, Path("/maixapp/modelbest/run/busy"))
        self.assertEqual(net.CA_FILE, Path("/etc/ssl/certs/ca-certificates.crt"))
        self.assertEqual(minicpm_openai.BASE_URL, "https://api.modelbest.cn")

    def test_notebook_sync_stays_dry_run_by_default(self):
        sig = inspect.signature(sync.send)
        self.assertIs(sig.parameters["dry_run"].default, True)
        self.assertEqual(sync.SWITCH, "SHARED_POUR_SYNC_WRITE")

    def test_no_hardcoded_api_keys_in_source(self):
        key_pat = re.compile(r"(?:sk-[A-Za-z0-9]{20,}|AIza[0-9A-Za-z\-_]{30,}|ghp_[A-Za-z0-9]{30,}|gho_[A-Za-z0-9]{30,})")
        for folder in ("shared_pour_coach", "tools", "eval", "harness", "skill", "packaging"):
            base = ROOT / folder
            if not base.is_dir():
                continue
            for path in base.rglob("*.py"):
                text = path.read_text(encoding="utf-8", errors="ignore")
                self.assertIsNone(key_pat.search(text), f"Possible secret pattern in {path.relative_to(ROOT)}")

    def test_offline_honesty_boundary_stays_explicit(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        showcase = (ROOT / "docs/sample/index.html").read_text(encoding="utf-8")
        self.assertIn("离线", readme)
        self.assertIn("离线", showcase)
        for svg_name in ("1-idle.svg", "2-bean-scan.svg", "3-prep-dose.svg", "4-brewing.svg", "5-review.svg"):
            svg_path = ROOT / "docs/hud" / svg_name
            self.assertTrue(svg_path.is_file(), f"Missing HUD preview {svg_name}")
            self.assertIn('viewBox="0 0 640 480"', svg_path.read_text(encoding="utf-8"))

    def test_core_has_zero_dependencies_and_stdlib_top_level_imports(self):
        pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(pyproject["project"]["dependencies"], [])

        core_files = sorted((ROOT / "shared_pour_coach").rglob("*.py"))
        self.assertGreater(len(core_files), 0)
        allowed_roots = sys.stdlib_module_names | {"shared_pour_coach"}
        for path in core_files:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for stmt in tree.body:
                if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    continue
                for node in ast.walk(stmt):
                    if isinstance(node, ast.Import):
                        for alias in node.names:
                            top = alias.name.split(".")[0]
                            self.assertIn(
                                top,
                                allowed_roots,
                                f"Non-stdlib top-level import {alias.name!r} in {path.relative_to(ROOT)}",
                            )
                    elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                        top = node.module.split(".")[0]
                        self.assertIn(
                            top,
                            allowed_roots,
                            f"Non-stdlib top-level import {node.module!r} in {path.relative_to(ROOT)}",
                        )

    def test_hardware_and_cli_stay_dry_run_by_default(self):
        self.assertIs(inspect.signature(scale.BleScale.__init__).parameters["dry_run"].default, True)
        self.assertIs(inspect.signature(scale.open_scale).parameters["dry_run"].default, True)
        self.assertIs(inspect.signature(harness.Toolbox.__init__).parameters["dry_run"].default, True)
        parser = cli._parser()
        self.assertIs(parser.parse_args(["live"]).dry_run, True)
        self.assertIs(parser.parse_args(["serve-tools"]).dry_run, True)

    def test_web_console_stays_on_this_machine_by_default(self):
        args = cli._parser().parse_args(["serve-web"])
        self.assertEqual((args.host, args.port), ("127.0.0.1", 8766))
        self.assertIsNone(cli._parser().parse_args(["live"]).web)
        self.assertEqual(inspect.signature(web_server.WebServer.__init__).parameters["host"].default, "127.0.0.1")
        self.assertIs(inspect.signature(web_server.LiveConsole.__init__).parameters["dry_run"].default, True)


if __name__ == "__main__":
    unittest.main()
