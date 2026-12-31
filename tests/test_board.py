import os
import signal
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace

from support import ROOT, driver

from shared_pour_coach.hal.board import BUSY_FILE, BusyLock, exit_button, gesture, open_touch, resolve_touch
from shared_pour_coach.hal.display import BANNER_Y, touch_buttons
from shared_pour_coach.models import Phase


class BusyLockTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.flag = Path(folder.name) / "run/busy"

    def test_holds_our_pid_and_leaves_nothing(self):
        self.assertEqual(str(BUSY_FILE), "/maixapp/modelbest/run/busy")
        before = [signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)]
        with BusyLock(self.flag):
            self.assertEqual(self.flag.read_text(), str(os.getpid()))
            (self.flag.parent / "state.json").write_text("the board's own")
        self.assertEqual([p.name for p in self.flag.parent.iterdir()], ["state.json"])
        self.assertEqual([signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)], before)
        with self.assertRaises(ZeroDivisionError), BusyLock(self.flag):
            1 / 0
        self.assertFalse(self.flag.exists())

    def test_someone_else_is_using_the_board(self):
        self.flag.parent.mkdir()
        self.flag.write_text(str(os.getppid()))
        with self.assertRaisesRegex(RuntimeError, "设备忙"), BusyLock(self.flag):
            self.fail("must not start")
        self.assertEqual(self.flag.read_text(), str(os.getppid()))  # their flag stays

    def test_leftovers_of_a_dead_process_do_not_block(self):
        self.flag.parent.mkdir()
        gone = subprocess.Popen([sys.executable, "-c", ""])
        gone.wait()
        for text in (str(gone.pid), "", "junk", "0", "-1", "9" * 30):
            self.flag.write_text(text)
            with BusyLock(self.flag):
                self.assertEqual(self.flag.read_text(), str(os.getpid()), text)

    def test_a_flag_taken_over_by_someone_else_is_not_removed(self):
        with BusyLock(self.flag):
            self.flag.write_text("1")
        self.assertEqual(self.flag.read_text(), "1")

    def test_off_the_board_nothing_is_written(self):
        if BUSY_FILE.parents[1].is_dir():
            self.skipTest("this is a PineaCAM")
        with BusyLock():
            self.assertFalse(BUSY_FILE.exists())

    def test_signals_run_the_clean_up(self):
        script = ("import signal, sys, time\nfrom pathlib import Path\nfrom shared_pour_coach.hal.board import BusyLock\n"
                  "for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):\n    signal.signal(s, signal.SIG_DFL)\n"
                  "try:\n    with BusyLock(Path(sys.argv[1])):\n        print('ready', flush=True)\n        time.sleep(30)\n"
                  "finally:\n    print('closed', flush=True)\n")
        for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            with subprocess.Popen([sys.executable, "-c", script, str(self.flag)], cwd=ROOT, stdout=subprocess.PIPE, text=True) as process:
                self.assertEqual(process.stdout.readline(), "ready\n")
                self.assertEqual(self.flag.read_text(), str(process.pid))
                process.send_signal(number)
                self.assertEqual(process.stdout.read(), "closed\n")
            self.assertEqual(process.returncode, 128 + number)
            self.assertFalse(self.flag.exists())

    def test_works_outside_the_main_thread(self):
        seen = []

        def work():
            with BusyLock(self.flag):
                seen.append(self.flag.read_text())

        thread = threading.Thread(target=work)
        thread.start()
        thread.join()
        self.assertEqual((seen, self.flag.exists()), ([str(os.getpid())], False))


class TouchTest(unittest.TestCase):
    def test_taps_and_long_presses(self):
        readings = iter([(0, 0, 0), (9, 400, 1), (9, 400, 1), (9, 400, 0), (0, 0, 0), (5, 50, 1), (5, 50, 1), (5, 50, 1), (5, 50, 0), (0, 0, 0)])
        with driver("maix", touchscreen=SimpleNamespace(TouchScreen=lambda: SimpleNamespace(read=lambda: next(readings)))):
            panel = open_touch()
        got = [panel.poll(t * 500) for t in range(10)]
        self.assertEqual(got, [None, None, None, (400, False), None, None, None, (50, True), None, None])
        self.assertEqual(panel.x, 5)  # where the last touch began

    def test_no_panel_and_no_button_elsewhere(self):
        with driver("maix"):
            self.assertIsNone(open_touch())
            self.assertFalse(exit_button()())

    def test_the_button_raises_a_flag(self):
        pressed = []
        with driver("maix", app=SimpleNamespace(need_exit=lambda: bool(pressed))):
            leave = exit_button()
        self.assertFalse(leave())
        pressed.append(1)
        self.assertTrue(leave())

    def test_meaning(self):
        top, banner = 100, BANNER_Y + 10
        for phase, y, long, mic, wanted in (
                (Phase.IDLE, top, False, True, "start"), (Phase.IDLE, banner, False, True, "listen"), (Phase.IDLE, banner, False, False, "start"),
                (Phase.IDLE, top, True, True, "scan"), (Phase.PREP_DOSE, top, True, True, "scan"), (Phase.PREP_DOSE, top, False, True, "next"),
                (Phase.BREWING, top, False, True, ""), (Phase.BREWING, banner, False, True, "listen"), (Phase.BREWING, banner, False, False, ""),
                (Phase.BREWING, top, True, True, "next"), (Phase.BEAN_SCAN, top, True, True, "cancel"), (Phase.BEAN_SCAN, top, False, True, "next"),
                (Phase.POST_BREW_REVIEW, top, False, True, "next"), (Phase.POST_BREW_REVIEW, banner, False, True, "listen")):
            self.assertEqual(gesture(phase, y, long, mic), wanted, (phase, y, long, mic))
            self.assertEqual(resolve_touch(phase, None, y, long, mic), wanted)  # a panel that reports no x keeps the old meaning

    def test_a_finger_on_a_button_means_what_it_says(self):
        for phase in Phase:
            for button in touch_buttons(phase, can_listen=True):
                for x, y in ((button.x, button.y), (button.x + button.w - 1, button.y + button.h - 1), (button.x + button.w // 2, button.y + button.h + 6)):
                    for long in (False, True):  # a slow, careful press on 偏酸 must not cancel the review
                        self.assertEqual(resolve_touch(phase, x, y, long, can_listen=True), button.action, (phase, button, long))

    def test_beside_the_buttons_the_gestures_stay(self):
        for phase in Phase:
            for x, y in ((320, 30), (320, BANNER_Y + 40)):
                for long in (False, True):
                    for mic in (False, True):
                        self.assertEqual(resolve_touch(phase, x, y, long, can_listen=mic), gesture(phase, y, long, mic), (phase, y, long, mic))
        self.assertEqual(resolve_touch(Phase.IDLE, 560, 300, False, can_listen=False, can_scan=False), "start")  # nothing hidden answers


if __name__ == "__main__":
    unittest.main()
