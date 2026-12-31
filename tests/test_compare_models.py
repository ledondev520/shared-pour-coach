"""tools/compare_models.py: the same pictures for two models."""
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from support import KEY, Reply, chat, environment, http_server

import compare_models
from shared_pour_coach.hal.camera import render_scene

SEEN = {"view": "clear", "pour": "ring", "slurry": "ok", "bloom": "none", "channeling": "none", "confidence": 0.9}


def run(*args) -> tuple[int | str, str]:
    with contextlib.redirect_stdout(io.StringIO()) as out:
        try:
            code = compare_models.main([str(a) for a in args])
        except SystemExit as e:
            code = e.code
    return code, out.getvalue()


class CompareTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def shots(self, count: int) -> Path:
        for i in range(count):
            (self.folder / f"{i}.ppm").write_bytes(render_scene({"kind": "brew", "level": 0.5}, 0).data)
        (self.folder / "notes.txt").write_text("not a picture")
        return self.folder

    def test_offline_runs_without_network_and_says_what_it_is(self):
        with environment(), mock.patch("socket.socket.connect", side_effect=AssertionError("network")):
            code, text = run("--offline", "--out", self.folder / "a.json")
            again = run("--offline", "--out", self.folder / "b.json")[1]
        self.assertEqual((code, text.replace("a.json", "b.json")), (0, again))
        self.assertIn("不是模型成绩", text)
        result = json.loads((self.folder / "a.json").read_text(encoding="utf-8"))
        self.assertEqual((self.folder / "a.json").read_bytes(), (self.folder / "b.json").read_bytes())
        self.assertEqual((result["offline"], result["pictures"], len(result["rows"])), (True, 36, 36))  # what FrameGate sends in the demo cup
        self.assertEqual({m: s["median_ms"] for m, s in result["models"].items()}, {"MiniCPM-V-4.7-1B": None, "MiniCPM-V-4.7-35B-A3B": None})
        self.assertEqual(result["agreement"]["warnings"], {"same": 36, "of": 36})
        self.assertIn(["wall_pour"], [a["warnings"] for r in result["rows"] for a in r["answers"].values()])

    def test_two_models_that_disagree(self):
        def answer(method, path, headers, body):
            if body["model"] == "MiniCPM-V-4.7-1B":
                return chat(json.dumps(SEEN | {"pour": "wall"}))
            return Reply({"error": "busy"}, 500) if sum(r[3]["model"] == body["model"] for r in requests) == 3 else chat(json.dumps(SEEN))

        with http_server(answer) as (url, requests), environment(MAP_API_KEY=KEY, SHARED_POUR_MAP_BASE_URL=url):
            code, text = run(self.shots(5), "--limit", 4, "--out", self.folder / "out.json")
        self.assertEqual(code, 0, text)
        self.assertEqual([r[3]["model"].endswith("1B") for r in requests], [True, False, False, True] * 2)  # taking turns to go first
        result = json.loads((self.folder / "out.json").read_text(encoding="utf-8"))
        self.assertEqual([r["picture"] for r in result["rows"]], ["0.ppm", "1.ppm", "2.ppm", "3.ppm"])
        self.assertEqual((result["agreement"]["pour"], result["agreement"]["slurry"], result["agreement"]["warnings"]), ({"same": 0, "of": 3}, {"same": 3, "of": 3}, {"same": 0, "of": 3}))
        self.assertEqual((result["models"]["MiniCPM-V-4.7-35B-A3B"]["answered"], result["models"]["MiniCPM-V-4.7-35B-A3B"]["asked"]), (3, 4))
        self.assertGreaterEqual(result["models"]["MiniCPM-V-4.7-1B"]["p90_ms"], result["models"]["MiniCPM-V-4.7-1B"]["median_ms"])
        for words in ("水流落点：wall / ring", "共 8 次联网调用", "HTTP 500", "不是谁对"):
            self.assertIn(words, text)
        self.assertNotIn(KEY, text + json.dumps(result))

    def test_an_unsure_answer_is_not_compared_word_for_word(self):
        self.assertEqual(compare_models.judge(compare_models.BrewObservation("steam", "wall", confidence=0.9), {}), {"usable": False, "warnings": []})
        self.assertNotIn("bloom", compare_models.judge(compare_models.BrewObservation(bloom="weak", confidence=0.9), {}))
        self.assertEqual(compare_models.judge(compare_models.BrewObservation(bloom="weak", confidence=0.9), {"bloom": True})["warnings"], ["bloom"])

    def test_no_credit_ends_it_at_once(self):
        with http_server(lambda *request: Reply({"error": "no credit"}, 402)) as (url, requests), environment(MAP_API_KEY=KEY, SHARED_POUR_MAP_BASE_URL=url):
            code, text = run(self.shots(5))
        self.assertEqual((code, len(requests)), (1, 2))
        self.assertIn("提前停了", text)

    def test_nothing_to_compare(self):
        with environment():
            self.assertIn("没有冲煮画面", run(self.folder, "--offline")[0])
            self.assertRegex(run(self.shots(1))[0], "MAP_API_KEY.*--offline")
            self.assertIn("No such file", run(self.folder / "gone.jsonl", "--offline")[0])


if __name__ == "__main__":
    unittest.main()
