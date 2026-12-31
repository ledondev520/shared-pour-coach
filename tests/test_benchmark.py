"""Benchmark scoring fairness for voice-mutated recipe scenarios."""
import unittest

import support  # noqa: F401  (puts eval/ on the path)

import benchmark
from scenarios import BEAN3, Scenario, all_scenarios, brew, pours


class BenchmarkVoiceMutationTest(unittest.TestCase):
    def test_voice_mutated_scenarios_are_tagged(self):
        by_id = {s.id: s for s in all_scenarios()}
        self.assertTrue(by_id["set_stages"].voice_mutated)
        self.assertTrue(by_id["set_water"].voice_mutated)
        for scenario_id in ("ask_amount", "ask_level", "refuse_bad_water", "taste_sour", "normal_3_stage", "overpour"):
            self.assertFalse(by_id[scenario_id].voice_mutated, scenario_id)

    def test_set_stages_baseline_cues_are_voice_drift_not_false_alarms(self):
        set_stages = next(s for s in all_scenarios() if s.id == "set_stages")
        result = benchmark.benchmark([set_stages])
        item = result["scenarios"][0]
        base = item["baseline"]

        self.assertTrue(item["voice_mutated"])
        self.assertEqual(len(base["said"]), 3)
        self.assertEqual(base["voice_drift"], base["said"])
        self.assertEqual(base["false_alarms"], [])
        self.assertEqual(benchmark.faults(item, "baseline"), [])

        summary = result["summary"]["baseline"]
        self.assertEqual(summary["false_alarms"], 0)
        self.assertEqual(summary["problem_cues"], 0)
        self.assertEqual(summary["voice_drift"], 3)

    def test_genuine_scale_only_false_alarm_still_counts_for_baseline(self):
        # Script an overpour with no Mistake ground truth on a non-voice-mutated scenario.
        records, _ = brew(BEAN3.recipe, pours(BEAN3.recipe, p2={"extra": 25}))
        unmutated = Scenario("unmutated_overpour", "flow", "未标注的多注", records, BEAN3, mistakes=(), stages=3, voice_mutated=False)

        result = benchmark.benchmark([unmutated])
        item = result["scenarios"][0]
        base = item["baseline"]

        self.assertNotIn("voice_mutated", item)
        self.assertNotIn("voice_drift", base)
        self.assertGreater(len(base["false_alarms"]), 0)
        self.assertEqual(base["false_alarms"], base["said"])
        self.assertEqual(result["summary"]["baseline"]["false_alarms"], len(base["false_alarms"]))
        self.assertEqual(result["summary"]["baseline"]["problem_cues"], len(base["said"]))
        self.assertTrue(any(f.startswith("误报 ") for f in benchmark.faults(item, "baseline")))

    def test_coach_false_alarm_in_voice_mutated_scenario_is_not_exempt(self):
        # Coach hears voice commands, so an unexpected cue in a voice-mutated scenario is still a real false alarm.
        records, _ = brew(BEAN3.recipe, pours(BEAN3.recipe, p2={"extra": 25}))
        mutated = Scenario("mutated_coach_alarm", "voice", "语音改配方但教练误报", records,
                           BEAN3, mistakes=(), stages=3, voice_mutated=True)
        coach_run = benchmark.run(mutated, "coach")
        self.assertNotIn("voice_drift", coach_run)
        self.assertGreater(len(coach_run["false_alarms"]), 0)
        # Verify faults() only exempts baseline, never coach.
        item = {
            "id": mutated.id,
            "voice_mutated": True,
            "baseline": {"caught": [], "false_alarms": ["10.0s overpour"]},
            "coach": {"caught": [], "false_alarms": ["10.0s overpour"]},
        }
        self.assertEqual(benchmark.faults(item, "baseline"), [])
        self.assertEqual(benchmark.faults(item, "coach"), ["误报 10.0s overpour"])


if __name__ == "__main__":
    unittest.main()
