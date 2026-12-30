import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from support import Reply, environment, http_server

from shared_pour_coach import sync
from shared_pour_coach.sync import SWITCH, plan, send, taste_write

AUDIT = {
    "bean": {"name": "示例日晒", "bean_id": 7}, "recipe": {"temp_c": "91-92°C"}, "dose": {"g": 15.0},
    "brew": {"timer_ms": 150_000, "drained_s": None, "water_g": 240.3, "points": [[0, 0, 0], [1000, 400, 420]]},
    "score": {"bloom": 5, "flow": 4, "finish": 3}, "next_cup": "下杯研磨细半格", "taste": {"verdict": "sour_weak", "raw": "有点酸"}}


class PlanTest(unittest.TestCase):
    def test_a_cup_the_notebook_has_recorded_only_gets_the_taste(self):
        write = plan(AUDIT, 27)
        self.assertEqual((write.path, write.body), ("/api/brews/27", {"taste_feedback": "sour_weak"}))  # above all no `notes`
        self.assertIsNone(plan(AUDIT | {"taste": None}, 27))
        with self.assertRaises(ValueError):
            taste_write(27, "")

    def test_a_cup_it_has_never_seen(self):
        write = plan(AUDIT)
        self.assertEqual(write.path, "/api/brews/manual")
        self.assertIs(write.body["analyze"], False)  # a review costs the owner money
        self.assertEqual({k: write.body[k] for k in ("source", "duration_s", "final_g", "dose_g", "temp_c", "bean_id")},
                         {"source": "web_ble", "duration_s": 150.0, "final_g": 240.3, "dose_g": 15.0, "temp_c": 91.5, "bean_id": 7})
        self.assertIn("有点酸", write.body["notes"])
        self.assertEqual(plan(AUDIT | {"bean": None, "taste": None}).body["bean"], "")
        for brew in ({"timer_ms": 9000}, {"water_g": 12}, {"timer_ms": 901_000}):  # the server would refuse it
            self.assertIsNone(plan(AUDIT | {"brew": AUDIT["brew"] | brew}))


class SendTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.outbox = Path(folder.name) / "runs/outbox.jsonl"

    def states(self) -> list[str]:
        return [json.loads(line)["state"] for line in self.outbox.read_text().splitlines()]

    def test_nothing_leaves_without_both_switches(self):
        with mock.patch.object(sync, "_post", side_effect=AssertionError("it went out")), mock.patch("socket.socket", side_effect=AssertionError("network")):
            for env, options in (({}, {}), ({SWITCH: "1"}, {}), ({}, {"dry_run": False}), ({SWITCH: "true"}, {"dry_run": False}), ({SWITCH: ""}, {"dry_run": False})):
                with environment(**env):
                    self.assertEqual(send(plan(AUDIT, 27), outbox=self.outbox, **options), "dry-run")
        self.assertEqual(self.states(), ["dry-run"] * 5)
        self.assertEqual(json.loads(self.outbox.read_text().splitlines()[0])["body"], {"taste_feedback": "sour_weak"})

    def test_sent_once_when_both_are_on(self):
        with http_server(lambda *_: Reply({"ok": True})) as (url, requests), environment(**{SWITCH: "1", "SHARED_POUR_URL": url + "/coffee"}):
            self.assertEqual(send(plan(AUDIT, 27), dry_run=False, outbox=self.outbox), "sent")
        method, path, headers, body = requests[0]
        self.assertEqual((len(requests), method, path, body), (1, "POST", "/coffee/api/brews/27", {"taste_feedback": "sour_weak"}))
        self.assertEqual((headers["X-Notebook"], headers["Content-Type"]), ("1", "application/json"))

    def test_a_failure_is_recorded_and_not_retried(self):
        with http_server(lambda *_: Reply({}, 500)) as (url, requests), environment(**{SWITCH: "1", "SHARED_POUR_URL": url}):
            self.assertEqual(send(plan(AUDIT), dry_run=False, outbox=self.outbox), "failed: HTTP 500")
        self.assertEqual(len(requests), 1)
        with http_server(lambda *_: Reply({}, 307, headers={"Location": "http://127.0.0.1:9/"})) as (url, _), environment(**{SWITCH: "1", "SHARED_POUR_URL": url}):
            self.assertEqual(send(plan(AUDIT), dry_run=False, outbox=self.outbox), "failed: HTTP 307")
        with environment(**{SWITCH: "1", "SHARED_POUR_URL": "http://127.0.0.1:9"}):
            self.assertRegex(send(plan(AUDIT), dry_run=False, outbox=self.outbox), "^failed: ")
        self.assertEqual(len(self.states()), 3)

    def test_only_two_kinds_of_address(self):
        for path in ("/api/beans/7", "/api/brews/27/comments", "/api/brews/0", "/api/brews/27?x=1", "/api/brews/../beans", "https://example.com/api/brews/27"):
            with self.assertRaises(ValueError):
                send(sync.Write(path, {}, ""), outbox=self.outbox)
        self.assertFalse(self.outbox.exists())


if __name__ == "__main__":
    unittest.main()
