"""Additive-only product and hardware redline tests for shared-pour-coach.

Listed in `ADDITIVE_ONLY_FILES` inside `.github/workflows/ci.yml`: automated
Stitch Loop PRs may only add assertions here, never delete or edit existing lines.
"""
from __future__ import annotations

import ast
import inspect
import re
import sys
import types
import unittest
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:
    tomllib = None

from shared_pour_coach import cli, harness, net, sync
from shared_pour_coach import web_server
from shared_pour_coach.hal import board, display, scale
from shared_pour_coach.providers import minicpm_openai

ROOT = Path(__file__).resolve().parent.parent

_TABLE_HEADER_RE = re.compile(r"^\s*\[([^\[\]]+)\]\s*(?:#.*)?$")
_PROJECT_DEPS_RE = re.compile(r"^\s*dependencies\s*=\s*(.*)$")


def _extract_toml_array(text: str, start: int) -> str:
    """Extract a balanced [...] TOML array literal starting at text[start]."""
    if start >= len(text) or text[start] != "[":
        raise ValueError("Expected TOML array starting with '[' for [project].dependencies")
    depth = 0
    in_quote: str | None = None
    escaped = False
    i = start
    while i < len(text):
        ch = text[i]
        if in_quote is not None:
            if in_quote == '"' and escaped:
                escaped = False
            elif in_quote == '"' and ch == "\\":
                escaped = True
            elif ch == in_quote:
                in_quote = None
        else:
            if ch == "#":
                nl = text.find("\n", i)
                if nl == -1:
                    break
                i = nl + 1
                continue
            if ch in ('"', "'"):
                in_quote = ch
            elif ch == "[":
                depth += 1
            elif ch == "]":
                depth -= 1
                if depth == 0:
                    return text[start : i + 1]
        i += 1
    raise ValueError("Unterminated TOML array for [project].dependencies")


def _parse_project_dependencies(text: str) -> list[str]:
    """Zero-dependency stdlib fallback for reading [project].dependencies on Python 3.10."""
    in_project = False
    saw_project = False
    deps: list[str] | None = None
    offset = 0
    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            offset += len(line)
            continue
        header = _TABLE_HEADER_RE.match(line)
        if header:
            table_name = header.group(1).strip()
            in_project = table_name == "project"
            if in_project:
                saw_project = True
            offset += len(line)
            continue
        if in_project:
            match = _PROJECT_DEPS_RE.match(line)
            if match:
                if deps is not None:
                    raise ValueError("Duplicate 'dependencies' key in [project]")
                rhs_start = offset + match.start(1)
                array_src = _extract_toml_array(text, rhs_start)
                parsed = ast.literal_eval(array_src)
                if not isinstance(parsed, list):
                    raise ValueError("Expected list for [project].dependencies")
                deps = parsed
        offset += len(line)
    if not saw_project:
        raise KeyError("project")
    if deps is None:
        raise KeyError("dependencies")
    return deps


def _load_project_dependencies(text: str) -> list[str]:
    if isinstance(tomllib, types.ModuleType):
        return tomllib.loads(text)["project"]["dependencies"]
    return _parse_project_dependencies(text)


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
        dependencies = _load_project_dependencies((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(dependencies, [])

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

    def test_pyproject_dependencies_fallback_parses_project_table_strictly(self):
        self.assertEqual(_parse_project_dependencies((ROOT / "pyproject.toml").read_text(encoding="utf-8")), [])
        self.assertEqual(
            _parse_project_dependencies('[tool.other]\ndependencies = []\n[project]\ndependencies = ["requests[socks]>=2.0"] # comment\n'),
            ["requests[socks]>=2.0"],
        )
        self.assertEqual(
            _parse_project_dependencies(
                "[project]\ndependencies = [\n  # [ignored comment]\n  'tomli>=2.0',\n  \"click\",\n]\n[project.optional-dependencies]\nble = [\"bleak\"]\n"
            ),
            ["tomli>=2.0", "click"],
        )
        with self.assertRaises(KeyError):
            _parse_project_dependencies("[tool.other]\ndependencies = []\n")
        with self.assertRaises(KeyError):
            _parse_project_dependencies('[project]\nname = "demo"\n')


if __name__ == "__main__":
    unittest.main()
