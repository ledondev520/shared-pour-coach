"""Cross-cup memory: what is kept of a cup, and how it changes the next one."""
import json
import sqlite3
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import support  # noqa: F401 - sets the import path
from scenarios import BEAN3, START_MS, THREE, ZH, all_scenarios, brew, label, pours
from shared_pour_coach.engine.coach import CoachEngine
from shared_pour_coach.engine.jobs import ReplayJobs
from shared_pour_coach.hal.camera import render_scene
from shared_pour_coach.hal.scale import decode
from shared_pour_coach.models import BeanCard, Phase, TasteNote
from shared_pour_coach.providers.offline import OfflineProvider
from shared_pour_coach.session import run_replay
from shared_pour_coach.store import FRESH_S, BrewStore, carry_over, same_bean


class Clock:
    now = 1_800_000_000.0

    def __call__(self) -> float:
        return self.now


def cup(store: BrewStore, taste: str = "", *, bean: BeanCard = BEAN3, provider=None, **how) -> dict:
    """One replayed cup, tasted by tapping the button once the review is up."""
    records, _ = brew(bean.recipe or THREE, **how)
    done = max(r["t"] for r in records if "scale" in r)
    touch = [{"t": done + 9000, "touch": f"taste:{taste}"}] if taste else []
    return run_replay(sorted(records + touch, key=lambda r: r["t"]), provider or OfflineProvider(), bean=bean, store=store).completed[-1]


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.store = BrewStore(clock=self.clock)
        self.addCleanup(self.store.close)

    def test_a_cup_is_kept_once_with_everything_that_was_measured(self):
        audit = cup(self.store, "sour_weak")
        (kept,) = self.store.history()  # the tap and the end of the review wrote the same row
        self.assertEqual((kept["at_ms"], kept["bean"], kept["process"], kept["session"], kept["reason"]), (1_800_000_000_000, "示例豆 A", "水洗", "replay", "stop"))
        self.assertEqual((kept["dose_g"], kept["water_g"], kept["held_ms"]), (audit["dose"]["g"], audit["brew"]["water_g"], audit["brew"]["held_ms"]))
        self.assertEqual({k: kept[k] for k in ("bed", "visual_issues", "next_cup")}, {k: audit[k] for k in ("bed", "visual_issues", "next_cup")})
        self.assertEqual(kept["recipe"], json.loads(json.dumps(audit["recipe"])))
        self.assertEqual((kept["taste"], kept["taste_words"], kept["score"]), ("sour_weak", "屏幕点选：偏酸", sum(audit["score"][k] for k in ("bloom", "flow", "finish"))))

    def test_the_brief_for_a_bean(self):
        self.assertIsNone(self.store.brief_for_bean("示例豆 A", "水洗"))
        cup(self.store, "balanced", bed={"wall": 0.05})
        cup(self.store, "sour_weak", script=pours(THREE, p2={"flow": 10}))
        got = self.store.brief_for_bean("示例豆A", "水洗")
        self.assertEqual((got["cups"], got["last"]["taste_word"], got["best"]["taste"]), (2, "偏酸", "balanced"))
        self.assertGreater(got["best"]["score"], got["last"]["score"])
        self.assertTrue(got["cue"].startswith("上次偏酸，研磨细半格"), got)
        self.assertIn(f"最佳 {got['best']['score']}/15", got["line"])
        self.assertIsNone(self.store.brief_for_bean("别的豆子"))
        self.assertIsNone(self.store.brief_for_bean("示例豆 A", "日晒"))  # the same farm, another process
        self.assertIsNone(self.store.brief_for_bean(""))

    def test_cues_fit_the_banner(self):
        for taste in ("", "sour_weak", "balanced", "bitter_astringent"):
            for advice in ("这杯很稳，照着再来一次", "下杯研磨细半格", "下杯研磨细半格，水流收在中心", "下杯水温加 1 度，研磨先别动", "下杯先拍平粉床再注水", "下杯全程稳在每秒 4 克"):
                cue = carry_over({"taste": taste, "next_cup": advice})
                self.assertLessEqual(len(cue), 16, cue)
                self.assertFalse(cue.endswith("，"), cue)
        self.assertEqual(carry_over({"taste": "", "next_cup": "这杯很稳，照着再来一次"}), "")
        audit = cup(BrewStore(), bed={"wall": 0.05})
        self.store.save(audit | {"next_cup": "这杯很稳，照着再来一次"})
        got = self.store.brief_for_bean("示例豆 A")
        self.assertRegex(got["cue"], r"^同豆最佳 1\d/15 分$")
        self.assertEqual(got["line"], got["cue"])  # not the best score twice

    def test_half_a_cup_teaches_nothing(self):
        records, _ = brew(THREE, touch=((40, "cancel"),))
        run_replay([r for r in records if r["t"] < START_MS + 41_000], OfflineProvider(), bean=BEAN3, store=self.store)
        self.assertEqual([c["reason"] for c in self.store.history()], ["cancelled"])
        self.assertIsNone(self.store.brief_for_bean("示例豆 A"))
        self.assertEqual(self.store.progress(), [])

    def test_progress_groups_the_cups_of_a_bean(self):
        for taste in ("sour_weak", "balanced"):
            cup(self.store, taste)
        cup(self.store, bean=replace(BEAN3, name="花月夜"))
        got = self.store.progress()
        self.assertEqual([(b["bean"], [c["taste"] for c in b["cups"]]) for b in got], [("示例豆 A", ["sour_weak", "balanced"]), ("花月夜", [""])])

    def test_a_taste_from_outside_joins_the_newest_cup_while_it_is_fresh(self):
        cup(self.store)
        got = self.store.add_taste("bitter_astringent", "有点苦", BEAN3)
        self.assertEqual((got["taste"], got["taste_words"], got["next_cup"][:7], len(self.store.history())), ("bitter_astringent", "有点苦", "下杯研磨粗半格", 1))
        self.clock.now += FRESH_S + 1
        later = self.store.add_taste("sour_weak", "", BEAN3)  # nobody recorded that cup, but its taste still counts
        self.assertEqual((later["reason"], later["score"], later["next_cup"], len(self.store.history())), ("taste-only", None, "下杯研磨细半格", 2))
        self.assertEqual(self.store.brief_for_bean("示例豆 A")["cue"], "上次偏酸，研磨细半格")
        other = self.store.add_taste("sour_weak", "", replace(BEAN3, name="花月夜"))
        self.assertEqual((other["bean"], len(self.store.history())), ("花月夜", 3))
        self.clock.now += FRESH_S + 1
        self.assertIsNone(self.store.add_taste("sour_weak"))  # no cup and no bean: nothing to learn from

    def test_it_survives_a_restart(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "runs/coach.sqlite3"
            first = BrewStore(path)
            cup(first, "sour_weak")
            first.close()
            second = BrewStore(path)
            self.assertEqual((second.error, second.brief_for_bean("示例豆 A")["cups"]), ("", 1))
            second.close()

    def test_a_broken_disk_never_stops_a_brew(self):
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, "junk.sqlite3").write_bytes(b"not a database, but long enough to look at" * 40)
            Path(folder, "file").write_text("")
            for path in (Path(folder, "junk.sqlite3"), Path(folder, "file/coach.sqlite3")):
                store = BrewStore(path)
                self.assertIn("只记在内存里", store.error)
                cup(store, "balanced")
                self.assertEqual((len(store.history()), bool(store.error)), (1, True))
                store.close()
            self.assertTrue(Path(folder, "junk.sqlite3").read_bytes().startswith(b"not a database"))  # somebody else's file is left alone
        store = BrewStore()
        store._db.execute("DROP TABLE brews")
        audit = cup(store, "balanced")
        self.assertEqual((audit["taste"]["verdict"], store.brief_for_bean("示例豆 A")), ("balanced", None))
        self.assertIn(sqlite3.OperationalError.__name__, store.error)
        store.close()

    def test_same_bean(self):
        self.assertTrue(same_bean("古吉 罕贝拉", "日晒", "埃塞俄比亚 古吉罕贝拉", ""))
        self.assertFalse(same_bean("古吉 罕贝拉", "日晒", "古吉 罕贝拉", "水洗"))
        self.assertFalse(same_bean("", "", "", ""))


class LearningTest(unittest.TestCase):
    """The engine with a memory: the second cup starts where the first one ended."""

    def setUp(self):
        self.store = BrewStore(clock=Clock())
        self.addCleanup(self.store.close)

    def engine(self, **options) -> CoachEngine:
        return CoachEngine(OfflineProvider(), ReplayJobs(), store=self.store, **options)

    def test_a_scanned_bag_recalls_the_last_cup(self):
        bean = BeanCard("古吉 罕贝拉", "埃塞俄比亚 古吉", "日晒", recipe=THREE)
        cup(self.store, "sour_weak", bean=bean)
        said = {}

        def watch(now, engine, cues):
            for cue in cues:
                said.setdefault(cue.code, (cue.text, engine.phase, engine.view(now)))

        run_replay(label({"text": ZH}), OfflineProvider(), store=self.store, on_tick=watch)
        text, phase, view = said["bean"]
        self.assertEqual((text[:10], phase, view.banner), ("上次偏酸，研磨细半格", Phase.BEAN_SCAN, text))
        without = {}
        run_replay(label({"text": ZH}), OfflineProvider(), on_tick=lambda now, engine, cues: without.update({c.code: c.text for c in cues}))
        self.assertTrue(without["bean"].startswith("认出来了"))

    def test_the_active_bean_brings_its_lesson_to_the_idle_screen_and_the_dose(self):
        cup(self.store, "sour_weak")
        engine = self.engine(bean=BEAN3)
        self.assertIn("上次偏酸", engine.view(0).history)
        self.assertEqual({k: engine.context(0)["last_cup"][k] for k in ("taste", "cups", "of")}, {"taste": "偏酸", "cups": 1, "of": 15})
        engine.on_touch("start", 0)
        (cue,) = engine.tick(0)
        self.assertEqual((cue.code, cue.text[:10]), ("prep", "上次偏酸，研磨细半格"))  # said before the beans are ground
        engine = self.engine()
        self.assertNotIn("last_cup", engine.context(0))
        self.assertTrue(engine.use_bean(BEAN3))
        self.assertIn("上次偏酸", engine.view(0).history)

    def test_without_a_store_nothing_changes(self):
        engine = CoachEngine(OfflineProvider(), ReplayJobs(), bean=BEAN3)
        engine.on_touch("start", 0)
        self.assertEqual((engine.tick(0)[0].text, engine.view(0).history, engine.brief), ("放好粉，稳住一秒", "", None))


class TasteTapTest(unittest.TestCase):
    def reviewing(self, provider=None, store=None) -> tuple[CoachEngine, int]:
        """A finished cup, right after the scale has stopped."""
        engine = CoachEngine(provider, ReplayJobs(), bean=BEAN3, store=store)
        records, _ = brew(THREE)
        now = 0
        for record in records:
            now = record["t"]
            if "scale" in record:
                engine.on_scale(decode(record["scale"]), now)
            engine.tick(now)
            if engine.phase is Phase.POST_BREW_REVIEW:
                return engine, now
        self.fail("no review")

    def test_one_tap_records_the_taste_and_changes_the_advice(self):
        store = BrewStore()
        self.addCleanup(store.close)
        for provider in (OfflineProvider(), None):  # a button needs no model
            engine, now = self.reviewing(provider, store)
            before = engine.advice()[1]
            engine.on_touch("taste:sour_weak", now)
            cues = engine.tick(now) + engine.tick(now + 4000) + engine.tick(now + 8000)
            view = engine.view(now + 8000)
            self.assertNotEqual(engine.advice()[1], before)
            self.assertEqual((view.taste, view.banner, view.phase), ("sour_weak", "下杯研磨细半格", Phase.POST_BREW_REVIEW))
            self.assertIn("下杯研磨细半格", [c.text for c in cues])
            self.assertNotIn("ask_taste", [c.code for c in cues])  # it has been answered
            self.assertEqual(store.history(1)[0]["taste"], "sour_weak")  # kept before the review is closed
            engine.on_touch("taste:bitter_astringent", now + 9000)  # a second thought
            engine.tick(now + 9000), engine.tick(now + 13_000)
            self.assertEqual((engine.view(now + 13_000).banner, store.history(1)[0]["taste"]), ("下杯研磨粗半格", "bitter_astringent"))
            engine.on_touch("next", now + 14_000)
            self.assertEqual((engine.phase, engine.completed[-1]["taste"]["verdict"]), (Phase.IDLE, "bitter_astringent"))
        self.assertEqual(len(store.history()), 2)

    def test_a_taste_means_nothing_elsewhere(self):
        engine = CoachEngine(OfflineProvider(), ReplayJobs(), bean=BEAN3)
        for action in ("taste:sour_weak", "taste:", "taste:delicious"):
            engine.on_touch(action, 0)
        self.assertEqual((engine.phase, engine.taste), (Phase.IDLE, None))
        engine, now = self.reviewing(OfflineProvider())
        engine.on_touch("taste:delicious", now)
        self.assertEqual((engine.phase, engine.taste), (Phase.POST_BREW_REVIEW, None))

    def test_a_late_answer_is_not_pinned_on_the_next_cup(self):
        engine, now = self.reviewing(OfflineProvider())
        engine.on_touch("next", now)
        engine._collect(SimpleNamespace(role="router", epoch=-1, value=TasteNote("sour_weak"), error="", reason="taste", started_ms=now, ended_ms=now, info=None), now)
        self.assertIsNone(engine.taste)


class EyeTest(unittest.TestCase):
    def views(self, name: str, provider=None) -> list:
        scenario = next(s for s in all_scenarios() if s.id == name)
        out = []
        run_replay(scenario.records, provider, bean=scenario.bean, on_tick=lambda now, engine, cues: out.append(engine.view(now)))
        return [v for v in out if v.phase is Phase.BREWING]

    def test_the_badge_follows_what_the_camera_did(self):
        wall = self.views("wall_pour", OfflineProvider())
        self.assertEqual({v.eye for v in wall}, {"仅按秤走", "视觉正常", "冲壁纠偏"})
        self.assertEqual(wall[0].eye, "仅按秤走")  # nothing has been seen yet, so nothing is claimed
        acting = next(v for v in wall if v.eye == "冲壁纠偏")
        self.assertEqual((acting.eye_level, acting.banner, acting.credit), ("act", "水流偏外，收回中心", "离线代 MiniCPM-V-4.7-1B · 看到冲壁，叫你收回"))
        for view in self.views("wall_pour", None):
            self.assertEqual((view.eye, view.credit), ("仅按秤走", ""))

    def test_a_hold_names_the_seconds_it_added(self):
        found = {}
        for scenario in all_scenarios():
            def watch(now, engine, cues):
                view = engine.view(now)
                if view.state == "hold" and view.phase is Phase.BREWING:
                    found[scenario.id] = view
            if "high" in scenario.id:
                run_replay(scenario.records, OfflineProvider(), bean=scenario.bean, on_tick=watch)
        self.assertTrue(found)
        for view in found.values():
            self.assertEqual((view.eye, view.eye_level), ("高液面停", "act"))
            self.assertRegex(view.credit, r"MiniCPM-V-4\.7-1B · 液面高，推迟 [1-9]\d? 秒$")

    def test_steam_and_an_outage_leave_the_scale_alone(self):
        engine = CoachEngine(OfflineProvider(), ReplayJobs(), bean=BEAN3)
        engine.on_touch("start", 0)
        engine.dose.dose_g = 15.0
        engine.on_touch("start", 0)
        engine.on_frame(render_scene({"kind": "brew", "level": 0.4}, 0), 0)
        engine.tick(1000)
        self.assertEqual(engine.view(1000).eye, "视觉正常")
        self.assertEqual(engine.view(13_000).eye, "仅按秤走")  # the last good look is too old to count


if __name__ == "__main__":
    unittest.main()
