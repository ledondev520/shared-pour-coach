"""The live loop with real threads and a clock that runs faster than the wall."""
import itertools
import queue
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import support  # noqa: F401 - sets the import path
from scenarios import BEAN3, START_MS, THREE, brew
from shared_pour_coach import session
from shared_pour_coach.hal.camera import FramePump, ReplayCamera
from shared_pour_coach.hal.scale import STOP_TIMER, BarStatus, ReplayScale, encode_weight
from shared_pour_coach.models import BeanCard, Phase
from shared_pour_coach.providers.offline import OfflineProvider
from shared_pour_coach.session import run_live
from shared_pour_coach.store import BrewStore


class Clock:
    def __init__(self, speed: int) -> None:
        self.began, self.speed = time.monotonic(), speed

    def __call__(self) -> int:
        return round((time.monotonic() - self.began) * 1000 * self.speed)


class Voice:
    """Stands in for the speaker."""

    def __init__(self, events: list) -> None:
        self.events, self.said, self.prepared = events, [], []

    def prewarm(self, lines) -> None:
        self.prepared += lines

    def say(self, cue) -> None:
        self.said.append(cue)

    def close(self) -> None:
        self.events.append("speaker closed")


class Scale(ReplayScale):
    def __init__(self, records, events: list, mode: str, speed: int) -> None:
        super().__init__(records, speed)
        self.events, self.mode = events, mode

    def send(self, command):
        self.events.append(command)
        return True

    def close(self) -> None:
        super().close()
        self.events.append("scale closed")


class Camera(ReplayCamera):
    def __init__(self, records, events: list) -> None:
        super().__init__(records)
        self.events = events

    def close(self) -> None:
        self.events.append("camera closed")


def lifted() -> list[dict]:
    """A cup that ends when the dripper is taken off the scale, whose timer runs on."""
    records, _ = brew(THREE, lift=((148, 170),), end_s=150, bed={"tilt": 1.0})
    cup = [r for r in records if r["t"] != START_MS + 150_000]  # without the scale's stop event
    return cup + [{"t": START_MS + 150_000 + i * 100, "scale": encode_weight(150_000 + i * 100, -8000, 0)} for i in range(200)]


class LiveTest(unittest.TestCase):
    speed = 1  # raised by the tests that replay a cup

    def setUp(self):
        self.events, self.done, self.log = [], [], []
        self.voice = Voice(self.events)

    def live(self, records=(), *, until, provider=None, scale="ble_direct", camera=True, **options):
        """Run until `until()`; a test that waits for ever fails instead."""
        clock, deadline = Clock(self.speed), time.monotonic() + 30

        def stop() -> bool:
            self.assertLess(time.monotonic(), deadline, "never finished")
            return until()

        return run_live(provider, stop=stop, clock=clock, scale=Scale(records, self.events, scale, self.speed) if scale else None,
                        camera=Camera(records, self.events) if camera else None, speaker=self.voice, frame_gap_s=0.5 / self.speed,
                        on_brew=lambda audit, brew_id: self.done.append((audit, brew_id)), log=self.log.append, **options)

    def said(self) -> list[str]:
        return [cue.code for cue in self.voice.said]

    def test_a_whole_cup(self):
        self.speed = 40  # painting the synthetic pictures takes time
        engine = self.live(lifted(), provider=OfflineProvider(), bean=BEAN3, until=lambda: "result" in self.said())
        (audit, brew_id), = self.done
        self.assertEqual((audit["brew"]["reason"], brew_id), ("lift", None))
        self.assertAlmostEqual(audit["brew"]["water_g"], 240, delta=2)
        self.assertAlmostEqual(audit["dose"]["g"], 15, delta=0.2)
        self.assertEqual([c.text for c in self.voice.said if c.code == "stage"], ["闷蒸，注到 38 克", "第 2 段，注到 139 克", "第 3 段，注到 240 克"])
        self.assertEqual(audit["bed"]["flatness"], "tilted")
        self.assertIn("拍平", audit["next_cup"])
        self.assertGreater(audit["vision_gate"]["calls"]["cadence"] + audit["vision_gate"]["calls"].get("motion", 0), 3)
        self.assertEqual(engine.phase, Phase.IDLE)
        # The scale's own timer was stopped once, and the camera was let go before anything else.
        self.assertEqual(self.events, [STOP_TIMER, "camera closed", "speaker closed", "scale closed"])
        self.assertIn(("停，水多了", "stop"), self.voice.prepared)
        self.assertIn(("第 2 段，注到 139 克", "info"), self.voice.prepared)

    def test_a_tap_on_the_page_is_remembered(self):
        self.speed = 40
        store, typed, pictures = BrewStore(), queue.SimpleQueue(), []
        self.addCleanup(store.close)

        def look(now: int, engine) -> None:
            pictures.append(engine.phase)
            if "ask_taste" in self.said() and not engine.taste and typed.empty():
                typed.put("taste:bitter_astringent")

        self.live(lifted(), provider=OfflineProvider(), bean=BEAN3, store=store, typed=typed, on_view=look, until=lambda: "result" in self.said())
        (cup,) = store.history()
        self.assertEqual((cup["taste"], cup["bean"], cup["next_cup"]), ("bitter_astringent", BEAN3.name, self.done[0][0]["next_cup"]))
        self.assertLessEqual({Phase.PREP_DOSE, Phase.BREWING, Phase.POST_BREW_REVIEW}, set(pictures))

    def test_a_replayed_scale_gets_no_command(self):
        self.speed = 150
        self.live(lifted(), scale="replay", camera=False, until=lambda: "result" in self.said())
        self.assertEqual(self.done[0][0]["brew"]["reason"], "lift")
        self.assertEqual(self.events, ["speaker closed", "scale closed"])

    def test_leaving_in_the_middle_keeps_the_record(self):
        self.speed = 150
        records, _ = brew(THREE)
        self.live(records, camera=False, until=lambda: self.said().count("stage") >= 2)
        (audit, _), = self.done
        self.assertEqual(audit["brew"]["reason"], "closed")
        self.assertGreater(audit["brew"]["water_g"], 30)

    def test_a_crash_still_closes_every_device(self):
        self.speed = 40
        records, _ = brew(THREE)

        def crash() -> bool:
            if self.said():
                raise SystemExit(143)  # what a signal does
            return False

        with self.assertRaises(SystemExit):
            self.live(records, provider=OfflineProvider(), until=crash)
        self.assertEqual(self.events, ["camera closed", "speaker closed", "scale closed"])
        FramePump(SimpleNamespace(read=lambda t: None, close=lambda: None), lambda: 0).close()  # the camera is free again

    def test_typed_commands_without_any_hardware(self):
        typed: queue.SimpleQueue = queue.SimpleQueue()
        lines = iter(["start", "start", "水温改成 90 度"])
        shown = []
        display = SimpleNamespace(show=shown.append)

        def until() -> bool:
            time.sleep(0.01)
            if (line := next(lines, None)) is not None:
                typed.put(line)
            return "adjusted" in self.said()

        engine = self.live(scale=None, camera=False, provider=OfflineProvider(), bean=BEAN3, typed=typed, display=display, until=until)
        self.assertEqual(engine.phase, Phase.BREWING)  # started by hand on our own clock; two seconds are no cup yet
        self.assertEqual((engine.recipe.temp_c, self.done), ("90°C", []))
        self.assertEqual((shown[0].width, shown[0].height), (640, 480))

    def test_touch_and_microphone(self):
        touches, heard = iter([(10, False), None, (470, False)]), []
        touch = SimpleNamespace(poll=lambda now: next(touches, None))
        mic = SimpleNamespace(listen=lambda: heard.append("listen"), take=lambda: iter([b"\0\0"]) if heard == ["listen"] and not heard.append("asked") else None,
                              active=False, error="", close=lambda: self.events.append("mic closed"))
        engine = self.live(scale=None, camera=False, provider=OfflineProvider(), bean=BEAN3, touch=touch, mic=mic, until=lambda: "answer" in self.said())
        self.assertEqual((engine.phase, heard), (Phase.PREP_DOSE, ["listen", "asked"]))
        self.assertEqual(self.voice.said[-1].text, "没听清，再说一次")  # the offline rules cannot hear
        self.assertEqual(self.events, ["speaker closed", "mic closed"])

    def test_a_laptop_has_no_touch_panel_but_a_keyboard(self):
        typed: queue.SimpleQueue = queue.SimpleQueue()
        typed.put("listen")
        mic = SimpleNamespace(listen=lambda: self.events.append("listen"), take=lambda: None, active=False, error="", close=lambda: None)
        self.live(scale=None, camera=False, provider=OfflineProvider(), typed=typed, mic=mic, until=lambda: "listen" in self.events)
        self.assertEqual(self.said(), [])

    def test_the_bar_picks_the_bean(self):
        class Bar:
            error, status = "", None

            def start(self, clock) -> None:
                pass

            def close(self) -> None:
                pass

        first, second = BeanCard("甲", bean_id=1, recipe=THREE), BeanCard("乙", bean_id=2, process="日晒")
        bar, seen = Bar(), []

        def until() -> bool:
            bar.status = BarStatus(bean=first if len(seen) < 3 else second)
            seen.append(1)
            return len(seen) > 6

        engine = self.live(scale=None, camera=False, provider=OfflineProvider(), bar=bar, until=until)
        self.assertEqual((engine.bean.name, engine.recipe.temp_c), ("乙", "90°C"))

    def test_the_server_knows_the_brew(self):
        records, _ = brew(THREE)
        scale, clock = Scale(records, self.events, "shared_pour_poll", 150), Clock(150)
        scale.status = BarStatus(running_brew_id=27)
        run_live(None, stop=lambda: "result" in self.said(), clock=clock, scale=scale, bar=scale, speaker=self.voice,
                 on_brew=lambda audit, brew_id: self.done.append(brew_id), log=self.log.append)
        self.assertEqual(self.done, [27])
        self.assertEqual(self.events, ["speaker closed", "scale closed"])  # one object in two roles is closed once

    def test_problems_are_logged_once(self):
        scale = Scale([], self.events, "replay", 1)
        scale.error = "秤断开，正在重连"
        looks = []

        def stop() -> bool:
            looks.append(1)
            if len(looks) == 5:
                scale.error = ""
            return len(looks) > 8

        run_live(None, stop=stop, scale=scale, log=self.log.append)
        self.assertEqual(self.log, ["[秤] 秤断开，正在重连", "[秤] 恢复正常"])

    def test_separate_bar_errors_are_logged_on_transitions(self):
        class Bar:
            error, status = "状态接口不可用: URLError", None

            def start(self, clock) -> None:
                pass

            def close(self) -> None:
                pass

        scale, bar, looks = Scale([], self.events, "ble_direct", 1), Bar(), []

        def stop() -> bool:
            looks.append(1)
            if len(looks) == 5:
                bar.error = ""
            return len(looks) > 8

        run_live(None, stop=stop, scale=scale, bar=bar, log=self.log.append)
        self.assertEqual(self.log, ["[吧台] 状态接口不可用: URLError", "[吧台] 恢复正常"])

    def test_shared_scale_and_bar_is_not_double_logged(self):
        scale = Scale([], self.events, "shared_pour_poll", 1)
        scale.status = None
        scale.error = "状态接口不可用: URLError"
        looks = []

        def stop() -> bool:
            looks.append(1)
            if len(looks) == 5:
                scale.error = ""
            return len(looks) > 8

        run_live(None, stop=stop, scale=scale, bar=scale, log=self.log.append)
        self.assertEqual(self.log, ["[秤] 状态接口不可用: URLError", "[秤] 恢复正常"])


class ScreenTest(unittest.TestCase):
    def draws(self, cost_s: float, pictures) -> int:
        """Offer a picture every 20 ms for three seconds to a display that needs `cost_s` to draw one."""
        now, drawn = 0.0, []

        def show(picture) -> None:
            nonlocal now
            now += cost_s
            drawn.append(picture)

        with patch.multiple(session, render=lambda ops: ops, time=SimpleNamespace(monotonic=lambda: now)):
            screen = session._Screen(SimpleNamespace(show=show))
            while now < 3:
                screen.show([next(pictures)])
                now += 0.02
        return len(drawn)

    def test_draws_only_news_at_most_ten_times_a_second_and_half_the_time(self):
        self.assertEqual(self.draws(0.01, itertools.repeat("same")), 1)
        self.assertIn(self.draws(0.01, itertools.count()), range(20, 31))
        self.assertIn(self.draws(0.3, itertools.count()), range(4, 6))


if __name__ == "__main__":
    unittest.main()
