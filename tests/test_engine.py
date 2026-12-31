from dataclasses import replace
import unittest

import support  # noqa: F401 - sets the import path

from scenarios import BEAN3, TEN, THREE
from shared_pour_coach.engine.brew import BrewTracker
from shared_pour_coach.engine.coach import CoachEngine
from shared_pour_coach.engine.dose import TTL_MS, DoseLock
from shared_pour_coach.engine.fusion import POLICIES, CoachFusionGuard
from shared_pour_coach.engine.gate import MAX_CALLS, FrameGate
from shared_pour_coach.engine.jobs import ReplayJobs
from shared_pour_coach.engine.review import next_cup, pours, score
from shared_pour_coach.models import BedReport, BrewObservation, FramePacket, Recipe, ScaleFrame, Stage, TasteNote


def weight(grams: float, timer_ms: int = 0, flow: float = 0.0) -> ScaleFrame:
    return ScaleFrame("weight", timer_ms=timer_ms, weight_cg=round(grams * 100), flow_cgps=round(flow * 100))


class DoseLockTest(unittest.TestCase):
    def feed(self, lock: DoseLock, *spans: tuple[float, float], start: int = 0) -> list[tuple[int, float]]:
        """Each span holds a weight for some seconds; returns (time, dose) of every lock."""
        locks, t = [], start
        for grams, seconds in spans:
            for _ in range(round(seconds * 10)):
                if lock.feed(weight(grams), t):
                    locks.append((t, lock.dose_g))
                t += 100
        return locks

    def test_locks_a_plateau_after_a_tare(self):
        lock = DoseLock()
        self.assertEqual(self.feed(lock, (0, 1), (15.2, 1.1)), [])
        self.assertAlmostEqual(lock.progress, 1.0, delta=0.2)
        self.assertEqual(self.feed(lock, (15.2, 3), start=2100), [(2200, 15.2)])  # 1.2 s after it settled, and only once

    def test_paper_rinse_is_not_a_dose(self):
        self.assertEqual(self.feed(DoseLock(), (0, 1), (90, 5), (0, 1)), [])
        climbing = DoseLock()
        self.feed(climbing, (0, 1))
        for i in range(80):  # rinse water runs in at 2 g/s straight through the dose range
            self.assertFalse(climbing.feed(weight(5 + i * 0.2, flow=2.0), 1000 + i * 100))

    def test_a_rinse_that_paused_in_the_range_gives_the_real_dose_back(self):
        lock = DoseLock()
        self.feed(lock, (0, 1), (15, 2), (0, 1))
        self.assertEqual(self.feed(lock, (30, 2), start=5000)[0][1], 30)
        self.feed(lock, (80, 1), (0, 1), start=8000)
        self.assertEqual(lock.dose_g, 15)

    def test_needs_an_empty_scale_first(self):
        self.assertEqual(self.feed(DoseLock(), (15, 5)), [])

    def test_shaking_and_range(self):
        lock, t = DoseLock(), 0
        self.feed(lock, (0, 1))
        for i in range(60):  # still being poured in
            self.assertFalse(lock.feed(weight(14 + i % 2), 1000 + i * 100))
        for grams in (4.9, 45.1):
            self.assertEqual(self.feed(DoseLock(), (0, 1), (grams, 3)), [])
        self.assertIsNone(lock.dose_g)

    def test_powder_mode_and_expiry(self):
        lock = DoseLock()
        self.assertTrue(lock.feed(ScaleFrame("powder", powder_cg=1530), 0))
        self.assertFalse(lock.feed(ScaleFrame("powder", powder_cg=1530), 100))
        self.assertEqual((lock.dose_g, lock.source), (15.3, "powder"))
        lock.feed(weight(0), 16 * 60_000)
        self.assertIsNone(lock.dose_g)

    def test_a_running_timer_means_brewing(self):
        lock = DoseLock()
        self.feed(lock, (0, 1))
        self.assertFalse(any(lock.feed(weight(15, timer_ms=1000 + i), 1000 + i * 100) for i in range(50)))

    def test_engine_recipe_stays_in_sync_on_rinse_rollback_and_expiry(self):
        engine = CoachEngine(None, ReplayJobs(), bean=BEAN3)
        t = 0
        for grams, seconds in ((0, 1), (15, 2), (0, 1), (30, 2), (80, 1), (0, 1)):
            for _ in range(round(seconds * 10)):
                engine.on_scale(weight(grams), t)
                t += 100
        self.assertEqual((engine.dose.dose_g, engine.dose.source), (15.0, "scale"))
        self.assertEqual((engine.recipe.dose_g, engine.recipe.water_g), (15.0, 240.0))

        engine.on_scale(weight(0), t + TTL_MS + 1000)
        self.assertIsNone(engine.dose.dose_g)
        self.assertEqual((engine.recipe.dose_g, engine.recipe.water_g), (15.0, 240.0))


class BrewTrackerTest(unittest.TestCase):
    def setUp(self):
        self.brew, self.t, self.grams = BrewTracker(THREE, 0, 0), 0, 0.0

    def pour(self, seconds: float, flow: float = 0.0) -> None:
        for _ in range(round(seconds * 10)):
            self.t += 100
            self.grams += flow / 10
            self.brew.feed(weight(self.grams, self.t, flow), self.t)

    def test_flow_and_position(self):
        self.pour(5, 4)
        self.assertAlmostEqual(self.brew.flow_gps, 4, delta=0.3)
        self.assertEqual(self.brew.position(self.t)[:2], (0, "pour"))
        self.pour(5, 4)
        index, state, wait = self.brew.position(self.t)
        self.assertEqual((index, state), (1, "rest"))
        self.assertAlmostEqual(wait, 20, delta=0.2)
        self.pour(16)
        self.pour(4, 4)  # three seconds ahead of the plan: the next stage, not a mistake
        self.assertEqual((self.brew.position(self.t)[:2], self.brew.overshoot(self.t)), ((1, "pour"), 0))

    def test_knock(self):
        self.pour(5, 4)
        self.brew.feed(weight(400, self.t + 100), self.t + 100)
        self.assertAlmostEqual(self.brew.weight_g, self.grams, delta=1)
        self.assertEqual(self.brew.flow_gps, 0)  # no kettle pours that fast

    def test_overshoot(self):
        self.pour(12, 4)
        self.assertAlmostEqual(self.brew.overshoot(self.t), 48 - 37.5, delta=1.5)
        self.pour(1.5)
        self.assertEqual(self.brew.overshoot(self.t), 0)  # the water has stopped

    def test_a_swirl_is_not_the_end_but_a_lift_is(self):
        self.pour(20, 5)
        self.grams -= 320
        self.pour(3)
        self.grams += 320
        self.pour(3)
        self.assertEqual(self.brew.finished(self.t), "")
        self.pour(28, 5)
        self.grams -= 320
        self.pour(1)
        self.assertEqual(self.brew.finished(self.t), "")
        self.pour(1)
        self.assertEqual(self.brew.finished(self.t), "lift")

    def test_other_endings(self):
        self.pour(30, 3)
        cases = {"stop": lambda b: b.feed(ScaleFrame("event", event=0, timer_ms=0), 30_100), "reset": lambda b: b.feed(weight(0, 0), 30_100),
                 "frozen": lambda b: [b.feed(weight(90, 30_000), 30_000 + i * 100) for i in range(30)]}
        for why, act in cases.items():
            self.brew._stop = ""
            act(self.brew)
            self.assertEqual(self.brew.finished(33_000), why)
        early = BrewTracker(THREE, 0, 0)
        early.feed(weight(5, 1000), 1000)
        early.feed(ScaleFrame("event", event=0, timer_ms=1000), 1100)
        self.assertEqual(early.finished(1200), "aborted")
        self.assertEqual(BrewTracker(THREE, 0, 0).finished(271_000), "timeout")

    def test_the_clock_goes_on_without_the_scale(self):
        self.pour(10, 4)
        self.assertFalse(self.brew.lost(self.t + 3000))
        self.assertTrue(self.brew.lost(self.t + 4000))
        self.assertEqual(self.brew.timer_ms(self.t + 25_000), 35_000)
        self.assertEqual(self.brew.position(self.t + 25_000)[:2], (1, "pour"))

    def test_started_by_hand_until_the_scales_timer_runs(self):
        brew = BrewTracker(THREE, 0)
        brew.feed(weight(0), 1000)
        self.assertEqual(brew.timer_ms(2000), 2000)
        brew.feed(weight(1, 100), 2100)
        brew.feed(weight(1, 200), 2200)
        self.assertEqual(brew.timer_ms(2200), 200)


def seen(**facts) -> BrewObservation:
    return BrewObservation(**{"confidence": 0.9} | facts)


class FusionGuardTest(unittest.TestCase):
    def setUp(self):
        self.guard = CoachFusionGuard()

    def judge(self, what: BrewObservation, t: int, flow: float = 4.0, late: int = 900, bloom: bool = False, timer_s: float = 40) -> list[str]:
        return self.guard.judge(what, t, t + late, flow_gps=flow, bloom=bloom, timer_s=timer_s)

    def test_one_picture_is_not_enough(self):
        self.assertEqual(self.judge(seen(pour="wall"), 1000), [])
        self.assertTrue(self.guard.wants_confirm)
        self.assertEqual(self.judge(seen(pour="wall"), 2000), ["wall_pour"])
        self.judge(seen(pour="center"), 3000)
        self.assertEqual(self.judge(seen(pour="wall"), 4000), [])  # counting starts again
        self.assertEqual(self.judge(seen(pour="wall"), 12_000), [])  # too long ago to be the same thing

    def test_the_scale_can_be_the_second_witness(self):
        self.assertEqual(self.judge(seen(channeling="clear"), 1000, flow=8), ["channeling"])
        self.assertEqual(self.judge(seen(channeling="clear"), 9000, flow=4), [])

    def test_the_scale_can_disagree(self):
        for t in (1000, 2000, 3000):
            self.assertEqual(self.judge(seen(pour="wall", slurry="high"), t, flow=0), [])
        self.assertEqual(self.guard.suppressed["wall_pour:scale_disagrees"], 1)  # one episode

    def test_doubt_steam_and_hands(self):
        for what, why in ((seen(pour="wall", confidence=0.5), "low_confidence"), (seen(pour="wall", view="steam"), "steam"), (seen(pour="wall", view="blocked"), "blocked")):
            self.setUp()
            self.assertEqual([self.judge(what, t) for t in (1000, 2000, 3000)], [[], [], []])
            self.assertGreater(self.guard.suppressed[f"vision:{why}"], 0)

    def test_a_long_blind_spell_is_mentioned(self):
        got = [self.judge(seen(view="steam"), t) for t in range(0, 7000, 1000)]
        self.assertEqual(got, [[]] * 5 + [["view_lost"]] * 2)

    def test_an_old_picture_says_nothing(self):
        self.judge(seen(pour="wall"), 1000)
        self.assertEqual(self.judge(seen(pour="wall"), 2000, late=4001), [])
        self.assertEqual(self.guard.suppressed["vision:stale"], 1)

    def test_bloom_only_counts_during_the_bloom(self):
        dry = seen(bloom="dry_patch")
        self.assertEqual([self.judge(dry, t, flow=0) for t in (1000, 2000)], [[], []])
        self.assertEqual([self.judge(dry, t, flow=0, bloom=True, timer_s=15) for t in (3000, 4000)], [[], ["bloom_dry"]])

    def texts(self, now: int, **options) -> list[str]:
        return [c.code for c in self.guard.release(now, **options)]

    def test_never_nags(self):
        spoken = []
        for t in range(0, 60_000, 100):  # one mistake that never goes away
            self.guard.offer("wall_pour", t)
            spoken += [t for _ in self.guard.release(t)]
        self.assertEqual(spoken, [0, 15_000, 30_000])  # cooldown, then the limit per brew
        self.assertGreater(self.guard.suppressed["wall_pour:cooldown"], 0)
        self.assertGreater(self.guard.suppressed["wall_pour:limit"], 0)

    def test_one_voice_at_a_time(self):
        for code in ("late", "wall_pour", "flow_fast"):
            self.guard.offer(code, 0)
        self.assertEqual(self.texts(0), ["late"])
        self.assertEqual((self.texts(3000), self.texts(3600)), ([], ["wall_pour"]))
        self.assertEqual(self.texts(7200), [])  # the third one waited too long
        self.assertEqual(self.guard.suppressed["flow_fast:out_of_date"], 1)

    def test_urgent_interrupts(self):
        self.guard.offer("stage", 0, "第 2 段，注到 139 克")
        self.assertEqual(self.texts(0), ["stage"])
        self.guard.offer("overpour", 500)
        self.assertEqual(self.texts(500), ["overpour"])

    def test_a_remark_waits_for_the_next_announcement(self):
        self.guard.offer("wall_pour", 0)
        self.assertEqual(self.texts(0, next_ms=2000), [])
        self.assertEqual(self.texts(100, next_ms=9000), ["wall_pour"])

    def test_a_new_brew_starts_from_zero(self):
        for t in (0, 15_000, 30_000):
            self.guard.offer("wall_pour", t)
            self.guard.release(t)
        self.guard.new_brew()
        self.assertEqual(self.guard.suppressed, {})
        self.guard.offer("wall_pour", 50_000)
        self.assertEqual(self.texts(50_000), ["wall_pour"])

    def test_fixed_sentences_are_short_enough_to_say(self):
        for code, policy in POLICIES.items():
            self.assertLessEqual(len(policy.text), 14, code)


def picture(t: int, value: int = 90, pattern: int = 60) -> FramePacket:
    return FramePacket(t, b"", "", bytes(value + (pattern if i % 7 == 0 else 0) for i in range(768)))


class FrameGateTest(unittest.TestCase):
    def run_gate(self, seconds: float, frame=picture, **flags) -> FrameGate:
        gate, options = FrameGate(), {"busy": False, "confirm": False, "anomaly": False, "boundary": False} | flags
        for t in range(0, round(seconds * 1000), 500):
            packet = frame(t)
            gate.watch(packet)
            gate.decide(packet, t, **options)
        return gate

    def test_a_still_scene_is_sent_rarely(self):
        gate = self.run_gate(60)
        self.assertEqual((gate.frames, dict(gate.calls)), (120, {"motion": 1, "cadence": 7}))
        self.assertEqual(gate.rejected["unchanged"], 112)

    def test_reasons_to_look_sooner(self):
        self.assertEqual(self.run_gate(12, lambda t: picture(t, 90 + t // 500 % 2 * 40)).calls["motion"], 4)
        self.assertEqual(self.run_gate(10, anomaly=True).calls["anomaly"], 5)
        self.assertEqual(self.run_gate(6, boundary=True).calls["boundary"], 4)
        self.assertEqual(self.run_gate(4, confirm=True).calls["confirm"], 4)

    def test_useless_pictures_stay_here(self):
        for frame, why in ((lambda t: picture(t, 3, 0), "dark"), (lambda t: picture(t, 200, 0), "flat")):
            gate = self.run_gate(10, frame, anomaly=True)
            self.assertEqual((sum(gate.calls.values()), gate.rejected[why], gate.fault), (0, 20, why))
            self.assertEqual(gate.fault_ms, 9500)
        self.assertEqual(sum(self.run_gate(10, busy=True, anomaly=True).calls.values()), 0)

    def test_budget_per_brew(self):
        restless = self.run_gate(1200, lambda t: picture(t, 60 + t // 500 % 2 * 60))
        self.assertEqual(sum(restless.calls.values()), MAX_CALLS)
        self.assertGreater(restless.rejected["budget"], 0)


class ReviewTest(unittest.TestCase):
    def trace(self, *spans: tuple[float, float, float]) -> list:
        """(start, seconds, g/s) to points at 5 Hz."""
        points, grams = [], 0.0
        for tick in range(5 * 160):
            t = tick / 5
            flow = next((f for start, long, f in spans if start <= t < start + long), 0.0)
            grams += flow / 5
            points.append((round(t * 1000), round(grams * 100), round(flow * 100)))
        return pours(points)

    def test_a_good_cup(self):
        trace = self.trace((0, 9, 4.2), (30, 24, 4.2), (75, 24, 4.2))
        self.assertEqual([round(p.grams) for p in trace], [37, 100, 100])
        result = score(THREE, trace, 239, 150, BedReport("flat", "low", "none", confidence=0.9), set())
        self.assertEqual((result.bloom, result.flow, result.finish, result.reasons), (5, 5, 5, ()))
        self.assertEqual(next_cup(THREE, 150, None, None, set(), result), "这杯很稳，照着再来一次")

    def test_every_lost_point_has_a_reason(self):
        result = score(THREE, self.trace((0, 3, 4), (12, 20, 10)), 212, 100, BedReport("crater", "high", "clogged"), {"wall_pour", "channeling", "bloom_dry"})
        self.assertEqual((result.bloom, result.flow, result.finish), (1, 1, 1))
        for word in ("闷蒸水量 11 克，计划 38 克", "闷蒸停了", "干粉", "平均流速", "超过 8 g/s", "冲到滤纸", "冲出坑", "总水量 212", "用时 100", "堵塞", "不平", "挂壁"):
            self.assertTrue(any(word in reason for reason in result.reasons), (word, result.reasons))
        self.assertEqual(score(THREE, [], 0, 0, None, set()).reasons, ("没有记录到有效注水",))

    def test_ten_stage_bloom_scores_against_planned_target(self):
        clean = score(TEN, self.trace((0, 7.6, 4.0), (27.5, 7.0, 4.0)), 280, 180, None, set())
        self.assertEqual(clean.bloom, 5)
        self.assertFalse(any("闷蒸" in reason for reason in clean.reasons), clean.reasons)

        moderate = score(TEN, self.trace((0, 5.2, 4.0), (27.5, 7.0, 4.0)), 280, 180, None, set())
        self.assertEqual(moderate.bloom, 4)
        self.assertTrue(any("闷蒸 -1：闷蒸水量 20 克，计划 30 克" in r for r in moderate.reasons), moderate.reasons)

        large = score(TEN, self.trace((0, 3.2, 4.0), (27.5, 7.0, 4.0)), 280, 180, None, set())
        self.assertEqual(large.bloom, 3)
        self.assertTrue(any("闷蒸 -2：闷蒸水量 12 克，计划 30 克" in r for r in large.reasons), large.reasons)

    def test_bloom_edge_cases(self):
        single = replace(THREE, stages=(Stage(0.0, 240.0, 60.0, "第 1 段"),))
        self.assertEqual(score(single, self.trace((0, 3.2, 4.0)), 240, 150, None, set()).bloom, 5)

        empty_stages = replace(THREE, stages=())
        fallback = score(empty_stages, self.trace((0, 5.2, 4.0)), 240, 150, None, set())
        self.assertEqual(fallback.bloom, 4)
        self.assertTrue(any("闷蒸水是粉量的" in r for r in fallback.reasons), fallback.reasons)

        zero_target = replace(THREE, stages=(Stage(0.0, 0.0, 0.0, "闷蒸"), THREE.stages[1]))
        fallback_zero = score(zero_target, self.trace((0, 5.2, 4.0)), 240, 150, None, set())
        self.assertEqual(fallback_zero.bloom, 4)
        self.assertTrue(any("闷蒸水是粉量的" in r for r in fallback_zero.reasons), fallback_zero.reasons)

        zero_dose = Recipe(0.0, 240.0, (), 150.0)
        self.assertEqual(score(zero_dose, self.trace((0, 5.2, 4.0)), 240, 150, None, set()).bloom, 5)

    def test_one_change_at_a_time(self):
        fine = score(THREE, self.trace((0, 9, 4.2), (30, 24, 4.2), (75, 24, 4.2)), 239, 150, None, set())
        clogged, tilted = BedReport("flat", "low", "clogged", "coarser"), BedReport("tilted", "low", "none")
        for end_s, bed, taste, issues, wanted in (
                (150, None, "sour_weak", set(), "下杯研磨细半格"), (150, None, "bitter_astringent", set(), "下杯研磨粗半格"),
                (190, clogged, "sour_weak", set(), "下杯水温加 1 度，研磨先别动"), (185, clogged, "", set(), "下杯研磨粗半格"),
                (110, None, "", set(), "下杯研磨细半格"), (150, tilted, "", set(), "下杯先拍平粉床再注水"), (150, tilted, "sour_weak", {"wall_pour"}, "下杯研磨细半格，水流收在中心")):
            self.assertEqual(next_cup(THREE, end_s, bed, TasteNote(taste) if taste else None, issues, fine), wanted)


if __name__ == "__main__":
    unittest.main()
