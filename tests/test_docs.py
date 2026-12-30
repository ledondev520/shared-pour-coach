"""The documents link to things that exist and quote what the code produces."""
import json
import re
import unittest
from pathlib import Path

from support import ROOT

import benchmark
import build_showcase

README, ARCHITECTURE, STORYBOARD = PAGES = [ROOT / name for name in ("README.md", "docs/ARCHITECTURE.md", "docs/DEMO_STORYBOARD_90S.md")]


def anchors(page: Path) -> set[str]:
    """Heading anchors as GitHub makes them."""
    text = re.sub(r"```.*?```", "", page.read_text(encoding="utf-8"), flags=re.S)
    return {re.sub(r"[^\w\- ]", "", title.lower()).replace(" ", "-") for title in re.findall(r"^#+ (.+)$", text, re.M)}


class DocsTest(unittest.TestCase):
    def test_links_lead_somewhere(self):
        for page in PAGES:
            links = re.findall(r'(?:\]\(|src=")([^)"\s]+)', page.read_text(encoding="utf-8"))
            self.assertGreater(len(links), 3)
            for link in links:
                path, _, anchor = link.partition("#")
                if not path.startswith("https://"):
                    with self.subTest(page=page.name, link=link):
                        target = page.parent / path if path else page
                        self.assertTrue(target.exists())
                        self.assertTrue(not anchor or anchor in anchors(target))

    def test_benchmark_figures(self):
        result = json.loads(build_showcase.RESULT.read_text(encoding="utf-8"))
        gate, skills = (result["summary"]["coach"][key] for key in ("vision_gate", "skills"))
        readme = README.read_text(encoding="utf-8")
        for figures in [f"| {' | '.join(row)} |" for row in benchmark.rows(result)] + [
                f"{result['scenario_count']} 个合成场景，", f"{gate['frames']} 帧画面里只送出 {gate['calls']} 帧（{gate['share']:.0%}）"]:
            self.assertTrue(figures in readme, figures)  # assertIn would print the whole page
        checks = f"**功能检查** {sum(skill['total'] for skill in skills.values())} 项"
        self.assertTrue(checks in ARCHITECTURE.read_text(encoding="utf-8"), checks)

    def test_the_storyboard_quotes_the_demo_cup(self):
        """The showcase page holds every cue of the demo cup, and its own test keeps it current."""
        page, script = build_showcase.PAGE.read_text(encoding="utf-8"), STORYBOARD.read_text(encoding="utf-8")
        said = [line for part in re.findall(r"教练：((?:“[^”]+”)+)", script) for line in re.findall(r"“([^”]+)”", part)]
        self.assertGreater(len(said), 12)
        for line in said:
            self.assertTrue(line.rstrip("。") in page, line)


if __name__ == "__main__":
    unittest.main()
