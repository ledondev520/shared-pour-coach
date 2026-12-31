import json
import unittest
from unittest import mock

import support  # noqa: F401 - sets the import path

from scenarios import BEAN3, THREE, ZH, brew, pours
from shared_pour_coach import recipe as recipes
from shared_pour_coach.engine.coach import CoachEngine
from shared_pour_coach.engine.dose import TTL_MS
from shared_pour_coach.engine.jobs import ReplayJobs
from shared_pour_coach.hal.camera import render_scene
from shared_pour_coach.hal.scale import decode, encode_event, encode_weight
from shared_pour_coach.models import Action, BeanCard, BrewObservation, Phase
from shared_pour_coach.providers import Answer, ProviderError
from shared_pour_coach.providers.offline import OfflineProvider
from shared_pour_coach.session import run_replay


class Bench:
    """Drives one engine by hand, 100 ms at a time."""

    def __init__(self, provider="offline", bean: BeanCard | None = BEAN3) -> None:
        self.engine = CoachEngine(OfflineProvider() if provider == "offline" else provider, ReplayJobs(), bean=bean)
        self.now, self.cues, self.timer, self.grams = 0, [], None, 0.0
        self.scene: dict | None = None

    def run(self, seconds: float, flow: float = 0.0) -> "Bench":
        for _ in range(round(seconds * 10)):
            self.now += 100
            self.grams += flow / 10
            if self.timer is not None:
                self.timer += 100
            self.engine.on_scale(decode(encode_weight(self.timer or 0, round(self.grams * 100), round(flow * 100))), self.now)
            if self.scene and self.now % 500 == 0:
                self.engine.on_frame(render_scene(self.scene, self.now), self.now)
            self.cues += self.engine.tick(self.now)
        return self

    def say(self, text: str) -> "Bench":
        self.engine.on_voice(text, self.now)
        return self

    def touch(self, action: str) -> "Bench":
        self.engine.on_touch(action, self.now)
        return self

    def codes(self) -> list[str]:
        return [c.code for c in self.cues]

    def weigh(self, grams: float = 15.0) -> "Bench":
        self.run(1)
        self.grams = grams
        self.run(2)
        self.grams = 0.0
        return self.run(1)

    def start(self) -> "Bench":
        self.timer = 0
        return self


class PhasesTest(unittest.TestCase):
    def test_the_five_phases_in_order(self):
        bench = Bench(bean=None)
        engine, phases = bench.engine, []

        def note():
            phases.append(engine.phase.value)

        note()
        bench.touch("start")  # no bean yet, so the coach looks at one first
        note()
        bench.scene = {"kind": "bag", "text": ZH}
        bench.run(5)
        self.assertEqual((engine.phase, engine.view(bench.now).bean.name), (Phase.BEAN_SCAN, "古吉 罕贝拉"))  # the card, next to its picture
        bench.run(2)
        note()
        self.assertEqual((engine.bean.name, engine.bean.roast_date, engine.recipe.temp_c), ("古吉 罕贝拉", "2026-12-18", "90°C"))
        bench.weigh(18).start()
        self.assertEqual((engine.recipe.dose_g, engine.recipe.water_g), (18, 288))
        bench.scene = {"kind": "brew", "level": 0.4, "bubbles": 0.9}
        bench.run(12, 4)
        note()
        bench.touch("next")
        note()
        bench.scene = {"kind": "bed"}
        bench.run(8).say("刚刚好，挺甜").run(10)
        bench.touch("next")
        note()
        self.assertEqual(phases, ["IDLE", "BEAN_SCAN", "PREP_DOSE", "BREWING", "POST_BREW_REVIEW", "IDLE"])
        audit, = engine.completed
        self.assertEqual((audit["bed"]["flatness"], audit["taste"]["verdict"], audit["dose"]), ("flat", "balanced", {"g": 18.0, "source": "scale"}))
        for code in ("scan_start", "bean", "dose", "stage", "review", "ask_taste", "result"):
            self.assertIn(code, bench.codes())

    def test_pouring_always_wins(self):
        for prepare in (lambda b: None, lambda b: b.touch("scan"), lambda b: b.touch("start")):
            bench = Bench().run(1)
            prepare(bench)
            bench.run(1).start().run(3, 4)
            self.assertEqual(bench.engine.phase, Phase.BREWING)
        event = Bench().run(1)
        event.engine.on_scale(decode(encode_event(1, 0)), event.now)
        self.assertEqual(event.engine.phase, Phase.BREWING)

    def test_cancel(self):
        for steps, kept in ((lambda b: b.touch("scan"), 0), (lambda b: b.touch("start"), 0), (lambda b: b.start().run(5, 4), 0), (lambda b: b.start().run(25, 4), 1),
                            (lambda b: b.start().run(25, 4).touch("next"), 1)):
            bench = Bench().run(1)
            steps(bench)
            bench.touch("cancel").run(1, 1)
            self.assertEqual((bench.engine.phase, len(bench.engine.completed)), (Phase.IDLE, kept))  # a poured cup leaves its record
            self.assertEqual(bench.codes()[-1], "cancelled")
        self.assertEqual(Bench().touch("cancel").run(1).codes(), [])

    def test_a_timer_that_is_still_running_does_not_start_another_cup(self):
        bench = Bench().run(1).start().run(25, 4).touch("next").touch("next").run(5)
        self.assertEqual(bench.engine.phase, Phase.IDLE)
        bench.timer, bench.grams = None, 0.0
        bench.run(1).start().run(1, 4)
        self.assertEqual(bench.engine.phase, Phase.BREWING)

    def test_a_timer_test_keeps_the_dose(self):
        bench = Bench().weigh(16).start().run(3)
        bench.engine.on_scale(decode(encode_event(0, 3000)), bench.now)
        bench.timer = None
        bench.run(4)
        self.assertEqual((bench.engine.phase, bench.engine.dose.dose_g, bench.engine.completed), (Phase.PREP_DOSE, 16, []))
        self.assertIn("aborted", bench.codes())

    def test_the_review_ends_by_itself(self):
        bench = Bench(provider=None).run(1).start().run(30, 4)
        bench.touch("next").run(181)
        self.assertEqual((bench.engine.phase, len(bench.engine.completed)), (Phase.IDLE, 1))

    def test_without_any_scale_the_brewer_starts_by_hand(self):
        engine = CoachEngine(None, ReplayJobs(), bean=BEAN3)
        engine.on_touch("start", 0)
        engine.on_touch("start", 100)
        self.assertEqual(engine.phase, Phase.BREWING)
        texts = [c.text for t in range(200, 80_000, 100) for c in engine.tick(t)]
        self.assertEqual([t for t in texts if "注到" in t], ["闷蒸，注到 38 克", "第 2 段，注到 139 克", "第 3 段，注到 240 克"])

    def test_bean_from_the_bar(self):
        bench, other = Bench().run(1), BeanCard("别的豆", process="日晒")
        self.assertTrue(bench.engine.use_bean(other))
        self.assertEqual(bench.engine.recipe.temp_c, "90°C")
        bench.touch("start")
        self.assertFalse(bench.engine.use_bean(BEAN3))  # not while a cup is being prepared

    def test_rinse_rollback_without_prior_dose_restores_base_recipe_and_withdraws_pending_cue(self):
        records, _ = brew(THREE, rinse=(22.0, 80.0))
        audit, = run_replay(records, OfflineProvider(), bean=BEAN3).completed
        self.assertEqual(audit["dose"], {"g": 15.0, "source": "recipe"})
        self.assertEqual((audit["recipe"]["dose_g"], audit["recipe"]["water_g"]), (15.0, 240.0))

        bench = Bench().run(0.5).touch("start").run(0.5)  # "prep" spoken; quiet window holds back a mistaken "dose" cue
        bench.grams = 22.0
        bench.run(1.5)
        self.assertEqual(bench.engine.dose.dose_g, 22.0)
        self.assertAlmostEqual(bench.engine.recipe.water_g, 352.0)
        bench.grams = 80.0
        bench.run(1.0)
        bench.grams = 0.0
        bench.run(3.0)
        self.assertIsNone(bench.engine.dose.dose_g)
        self.assertEqual((bench.engine.recipe.dose_g, bench.engine.recipe.water_g), (15.0, 240.0))
        self.assertNotIn("dose", bench.codes())

    def test_rinse_rollback_with_prior_dose_restores_real_dose_recipe(self):
        bench = Bench().weigh(15.0)
        self.assertEqual((bench.engine.dose.dose_g, bench.engine.dose.source), (15.0, "scale"))
        self.assertEqual((bench.engine.recipe.dose_g, bench.engine.recipe.water_g), (15.0, 240.0))
        bench.grams = 30.0
        bench.run(1.5)
        self.assertEqual((bench.engine.dose.dose_g, bench.engine.recipe.water_g), (30.0, 480.0))
        bench.grams = 80.0
        bench.run(1.0)
        bench.grams = 0.0
        bench.run(1.0)
        self.assertEqual((bench.engine.dose.dose_g, bench.engine.dose.source), (15.0, "scale"))
        self.assertEqual((bench.engine.recipe.dose_g, bench.engine.recipe.water_g), (15.0, 240.0))

    def test_dose_ttl_expiry_restores_base_recipe(self):
        bench = Bench().weigh(18.0)
        self.assertEqual((bench.engine.recipe.dose_g, bench.engine.recipe.water_g), (18.0, 288.0))
        bench.now += TTL_MS + 1000
        bench.engine.on_scale(decode(encode_weight(0, 0, 0)), bench.now)
        self.assertIsNone(bench.engine.dose.dose_g)
        self.assertEqual((bench.engine.recipe.dose_g, bench.engine.recipe.water_g), (15.0, 240.0))

    def test_voice_adjustments_survive_dose_lock_rollback_and_reset(self):
        bench = Bench().run(0.5)
        bench.say("总水量改成二百六十克").run(1.0)
        bench.say("帮我切换到四段式").run(1.0)
        bench.say("水温改成 90 度").run(1.0)
        self.assertEqual((bench.engine.recipe.water_g, len(bench.engine.recipe.stages), bench.engine.recipe.temp_c), (260.0, 4, "90°C"))

        bench.weigh(18.0)
        self.assertEqual((bench.engine.recipe.dose_g, bench.engine.recipe.water_g, len(bench.engine.recipe.stages), bench.engine.recipe.temp_c),
                         (18.0, 312.0, 4, "90°C"))
        bench.grams = 30.0
        bench.run(1.5)
        bench.grams = 80.0
        bench.run(1.0)
        self.assertEqual((bench.engine.dose.dose_g, bench.engine.recipe.dose_g, bench.engine.recipe.water_g, len(bench.engine.recipe.stages), bench.engine.recipe.temp_c),
                         (18.0, 18.0, 312.0, 4, "90°C"))

        bench.touch("cancel").run(0.5)
        self.assertIsNone(bench.engine.dose.dose_g)
        self.assertEqual((bench.engine.recipe.dose_g, bench.engine.recipe.water_g, len(bench.engine.recipe.stages), bench.engine.recipe.temp_c),
                         (15.0, 260.0, 4, "90°C"))

        dose_bench = Bench().run(0.5).say("粉量改成 18 克").run(1.0)
        self.assertEqual((dose_bench.engine.recipe.dose_g, dose_bench.engine.recipe.water_g), (18.0, 288.0))
        dose_bench.grams = 22.0
        dose_bench.run(1.5)
        dose_bench.grams = 80.0
        dose_bench.run(1.0)
        self.assertIsNone(dose_bench.engine.dose.dose_g)
        self.assertEqual((dose_bench.engine.recipe.dose_g, dose_bench.engine.recipe.water_g), (18.0, 288.0))


class ScanTest(unittest.TestCase):
    def test_label_nobody_can_read(self):
        bench = Bench(bean=None).touch("scan")
        bench.scene = {"kind": "bag", "text": ZH, "blur": 1}
        bench.run(25)
        self.assertEqual((bench.engine.phase, bench.engine.bean, bench.engine.recipe), (Phase.PREP_DOSE, None, THREE))
        self.assertIn("scan_failed", bench.codes())

    def test_a_known_bean_keeps_its_tuned_recipe(self):
        tuned = BeanCard("罕贝拉", process="日晒", bean_id=7, freshness="黄金赏味峰", recipe=THREE)
        bench = Bench(bean=tuned).touch("scan")
        self.assertIsNone(bench.engine.view(0).bean)  # nothing read yet, so no name next to the picture
        bench.scene = {"kind": "bag", "text": ZH}
        bench.run(5)
        self.assertEqual((bench.engine.bean.name, bench.engine.bean.bean_id, bench.engine.recipe), ("古吉 罕贝拉", 7, THREE))


class Scripted(OfflineProvider):
    """Offline rules, except for what a test replaces."""

    def __init__(self, **roles) -> None:
        for name, reply in roles.items():
            setattr(self, name, reply)


def fail(*_, **__):
    raise ProviderError("模拟断网")


class ModelsDecideTest(unittest.TestCase):
    def test_a_high_slurry_holds_the_next_pour_back(self):
        high = Scripted(observe=lambda frame, facts: BrewObservation(slurry="high", confidence=0.9))
        waits = {}
        for name, provider in (("high", high), ("ok", Scripted(observe=lambda frame, facts: BrewObservation(confidence=0.9)))):
            bench = Bench(provider)
            bench.scene = {"kind": "brew"}
            bench.start().run(9, 4.2).run(36)
            waits[name] = next(c.t_ms for c in bench.cues if c.text.startswith("第 2 段")) / 1000
            self.assertEqual("hold" in bench.codes(), name == "high")
        self.assertAlmostEqual(waits["ok"], 28, delta=0.3)
        self.assertAlmostEqual(waits["high"] - waits["ok"], 12, delta=1)  # and never longer than that

    def test_an_outage_leaves_the_scale(self):
        bench = Bench(Scripted(observe=fail, review_bed=fail, answer=fail, route=fail))
        bench.scene = {"kind": "brew"}
        bench.start().run(9, 4.2).say("到哪了？").run(23).run(24, 4.2).run(20)
        self.assertEqual(bench.codes().count("view_lost"), 1)
        self.assertEqual([c.text for c in bench.cues if c.code == "stage"], ["闷蒸，注到 38 克", "第 2 段，注到 139 克", "第 3 段，注到 240 克"])
        self.assertIn("没听清，再说一次", [c.text for c in bench.cues])
        bench.touch("next").run(40)
        self.assertIn("bed_unclear", bench.codes())
        self.assertIn("result", bench.codes())
        errors = [call for call in bench.engine.audit()["model_calls"] if call["error"]]
        self.assertTrue(errors and all(not call["used"] for call in errors))

    def test_an_answer_for_an_earlier_phase_is_ignored(self):
        bench = Bench()
        bench.scene = {"kind": "brew", "stream": 6, "level": 0.5}
        bench.start().run(25, 4)
        while not bench.engine.jobs._open:  # until a picture is on its way, and then the brewer ends the cup
            bench.run(0.1, 4)
        bench.scene = {"kind": "bed"}
        bench.touch("next").run(12)
        late = [c for c in bench.engine.audit()["model_calls"] if c["role"] == "vision" and not c["used"]]
        self.assertEqual(len(late), 1)
        self.assertNotIn("wall_pour", bench.codes()[-3:])

    def test_a_misheard_word_does_not_end_the_brew(self):
        bench = Bench(Scripted(route=lambda text, facts: Action("next"))).start().run(12, 4).say("什么？").run(3)
        self.assertEqual((bench.engine.phase, bench.cues[-1].text), (Phase.BREWING, "水还没注完，接着来"))

    def test_voice_changes_the_recipe_within_bounds(self):
        bench = Bench().run(1).say("总水量改成二百六十克").run(2).say("水量改成 900 克").run(2)
        self.assertEqual(bench.engine.recipe.water_g, 260)
        self.assertEqual([c.text for c in bench.cues], ["好，总水量 260 克", "水量要在 60 到 800 之间"])

    def test_voice_set_stages_during_early_bloom_does_not_crash(self):
        bench = Bench(Scripted(route=lambda text, facts: Action("set_stages", 4.0))).start().run(1.1, 5.0).run(0.5, 0.0)
        self.assertAlmostEqual(bench.engine.brew.peak_g, 5.5, delta=0.1)
        bench.say("改成四段").run(2)
        self.assertEqual(bench.engine.phase, Phase.BREWING)
        self.assertEqual(len(bench.engine.recipe.stages), 4)
        self.assertIn("adjusted", bench.codes())
        self.assertTrue(all(s.pour_s > 0 for s in bench.engine.recipe.stages))

    def test_voice_set_water_on_five_percent_tolerance_recipe_mid_brew(self):
        bar = recipes.from_status({
            "dose_g": 18,
            "water_g": 280,
            "target_time": "2:30",
            "steps": ["0:00 注水至 40 克", "0:40 注水至 160 克", "1:20 注水至 290 克"],
        })
        for poured_g in (280.0, 282.0):
            bench = Bench(Scripted(route=lambda text, facts: Action("set_water", 300.0)), bean=BeanCard("吧台豆", recipe=bar))
            bench.start().run(1.0, 4.0)
            bench.engine.brew.peak_g = poured_g
            bench.engine.brew.weight_g = poured_g
            bench.say("总水量改成三百克").run(2)
            self.assertEqual(bench.engine.phase, Phase.BREWING)
            self.assertEqual((bench.engine.recipe.water_g, bench.engine.recipe.stages[-1].target_g), (300.0, 300.0))
            self.assertTrue(all(s.pour_s > 0 for s in bench.engine.recipe.stages))
            self.assertIn("adjusted", bench.codes())

    def test_unknown_set_command_refuses_without_crashing(self):
        bench = Bench(Scripted(route=lambda text, facts: Action("set_grind", 5.0))).start().run(2, 4)
        before = bench.engine.recipe
        bench.say("研磨度改细一点").run(2)
        self.assertEqual(bench.engine.phase, Phase.BREWING)
        self.assertEqual(bench.engine.recipe, before)
        refused = [c for c in bench.cues if c.code == "refused"]
        self.assertTrue(refused)
        self.assertLessEqual(len(refused[-1].text), 16)

    def test_unexpected_adjust_error_is_isolated_in_coach_engine(self):
        bench = Bench(Scripted(route=lambda text, facts: Action("set_stages", 4.0))).start().run(2, 4)
        before = bench.engine.recipe
        with mock.patch("shared_pour_coach.engine.coach.recipes.adjust", side_effect=RuntimeError("unexpected")):
            bench.say("改成四段").run(2)
        self.assertEqual(bench.engine.phase, Phase.BREWING)
        self.assertEqual(bench.engine.recipe, before)
        refused = [c for c in bench.cues if c.code == "refused"]
        self.assertTrue(refused)
        self.assertLessEqual(len(refused[-1].text), 16)

    def test_a_spoken_command_from_the_omni_model(self):
        reply = Scripted(answer=lambda q, frame, facts, audio=None: Answer("", "加到二百六", Action("set_water", 260.0)))
        bench = Bench(reply).run(1)
        bench.engine.on_voice("", bench.now, iter([b"\0\0"]))
        self.assertEqual(bench.run(3).engine.recipe.water_g, 260)

    def test_the_timer_coach_has_no_ears_and_no_eyes(self):
        bench = Bench(provider=None)
        bench.scene = {"kind": "brew"}
        bench.say("总水量改成二百克").start().run(10, 4)
        self.assertEqual((bench.engine.recipe.water_g, bench.engine.audit()["model_calls"] if bench.engine.end else []), (240, []))


class ReplayTest(unittest.TestCase):
    def test_same_recording_same_audit(self):
        records, _ = brew(THREE, pours(THREE, p2={"flow": 10}), bed={"tilt": 1.0}, say=((158, "有点酸，水感比较重"),))
        first, second = (json.dumps(run_replay(records, OfflineProvider(), bean=BEAN3).completed, ensure_ascii=False) for _ in range(2))
        self.assertEqual(first, second)
        audit, = json.loads(first)
        self.assertEqual((audit["schema"], audit["provider"], audit["taste"]["verdict"]), ("shared-pour-coach/audit@1", "offline", "sour_weak"))
        fast = next(c for c in audit["cues"] if c["code"] == "flow_fast")
        self.assertGreater(fast["evidence"]["flow_gps"], 8)  # every correction says what it rests on
        self.assertNotIn("data", json.dumps(audit["model_calls"]))
        self.assertLess(len(first), 60_000)

    def test_corrupted_packets_change_nothing(self):
        records, _ = brew(THREE)
        noisy = sorted(records + [{"t": t, "scale": "ff" * 20} for t in range(0, 100_000, 700)], key=lambda r: r["t"])
        self.assertEqual(run_replay(noisy, None).completed, run_replay(records, None).completed)

    def test_nothing_at_all(self):
        self.assertEqual(run_replay([], OfflineProvider()).completed, [])

    def test_the_time_is_the_scales(self):
        audit = run_replay(brew(THREE)[0], None, bean=BEAN3).completed[0]
        self.assertEqual(audit["brew"]["reason"], "stop")
        self.assertAlmostEqual(audit["brew"]["timer_ms"], 150_000, delta=100)


if __name__ == "__main__":
    unittest.main()
