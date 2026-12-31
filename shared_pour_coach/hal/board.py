"""PineaCAM housekeeping: the OTA busy flag, a clean way out, and the touch panel."""
from __future__ import annotations

import os
import signal
import threading
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path

from ..models import Phase
from .display import BANNER_Y, button_at, touch_buttons

BUSY_FILE = Path("/maixapp/modelbest/run/busy")  # the only path under /maixapp/modelbest an app may touch
SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
LONG_MS = 1000


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, OverflowError):
        return False
    except PermissionError:
        pass
    return True


class BusyLock:
    """Holds our process id in the busy file while the block runs, so an OTA update does not start mid-brew.

    Also turns SIGTERM and SIGHUP into a normal exit: Python would otherwise die without running any
    `finally`, leaving the flag behind and the camera open.
    """

    def __init__(self, path: Path = BUSY_FILE) -> None:
        self.path, self._handlers = path, {}

    def _owner(self) -> int:
        try:
            return int(self.path.read_text().strip() or 0)
        except (OSError, ValueError):
            return 0

    def __enter__(self) -> BusyLock:
        if threading.current_thread() is threading.main_thread():
            with suppress(ImportError):
                import maix  # noqa: F401 - its first import installs a SIGINT handler, so ours has to come after it
            wanted = [s for s in SIGNALS if signal.getsignal(s) != signal.SIG_IGN]  # nohup means it
            self._handlers = {s: signal.signal(s, self._leave) for s in wanted}
        try:
            if self.path != BUSY_FILE or self.path.parents[1].is_dir():  # elsewhere there is no OTA to hold off
                self._claim()
        except BaseException:
            self._restore()
            raise
        return self

    def _claim(self) -> None:
        self.path.parent.mkdir(exist_ok=True)
        for _ in range(2):
            try:
                with open(self.path, "x") as flag:
                    flag.write(str(os.getpid()))
                return
            except FileExistsError:
                owner = self._owner()
                if owner > 0 and owner != os.getpid() and _alive(owner):
                    raise RuntimeError(f"设备忙：进程 {owner} 正在用摄像头和屏幕，先退出它") from None
                self.path.unlink(missing_ok=True)  # left behind by a process that no longer runs
        raise RuntimeError("设备忙：另一个程序刚刚占用")

    @staticmethod
    def _leave(number: int, _frame) -> None:
        for s in SIGNALS:
            signal.signal(s, signal.SIG_IGN)  # a second Ctrl-C must not interrupt the clean-up
        raise SystemExit(128 + number)

    def _restore(self) -> None:
        for number, handler in self._handlers.items():
            signal.signal(number, handler)

    def __exit__(self, *exc) -> None:
        if self._owner() == os.getpid():
            self.path.unlink(missing_ok=True)
        self._restore()


def exit_button() -> Callable[[], bool]:
    """Tells whether the board's button was pressed. MaixPy only raises a flag; the app has to look at it."""
    try:
        from maix import app
    except ImportError:
        return lambda: False
    return app.need_exit


class TouchPanel:
    """Turns the panel's readings into one tap or one long press each."""

    def __init__(self) -> None:
        from maix import touchscreen

        self._panel = touchscreen.TouchScreen()
        self._since: int | None = None
        self.x, self._y = 0, 0  # where the last touch began

    def poll(self, now_ms: int) -> tuple[int, bool] | None:
        """(y, long) once per touch: a tap when the finger leaves, a long press as soon as it is long enough."""
        x, y, pressed = self._panel.read()
        if pressed and self._since is None:
            self._since, self.x, self._y = now_ms, x, y
        elif pressed and self._since >= 0 and now_ms - self._since >= LONG_MS:
            self._since = -1  # told already; wait for the finger to leave
            return self._y, True
        elif not pressed and self._since is not None:
            tapped, self._since = self._since >= 0, None
            return (self._y, False) if tapped else None
        return None


def open_touch() -> TouchPanel | None:
    try:
        return TouchPanel()
    except ImportError:
        return None


def gesture(phase: Phase, y: int, long: bool, can_listen: bool) -> str:
    """What a touch means: "listen", one of the coach's own commands, or "" for nothing.

    A tap never ends a brew: with wet hands over the scale it is too easy to touch the screen by accident.
    """
    if long:
        return {Phase.IDLE: "scan", Phase.PREP_DOSE: "scan", Phase.BREWING: "next"}.get(phase, "cancel")
    if can_listen and y >= BANNER_Y:
        return "listen"
    return {Phase.IDLE: "start", Phase.BREWING: ""}.get(phase, "next")


def resolve_touch(phase: Phase, x: int | None, y: int, long_press: bool, can_listen: bool = False, can_scan: bool = True) -> str:
    """A finger on a button means what the button says, however long it rests there. Anywhere else, or with no x, `gesture` decides."""
    button = None if x is None else button_at(touch_buttons(phase, can_scan=can_scan, can_listen=can_listen), x, y)
    return button.action if button else gesture(phase, y, long_press, can_listen)
