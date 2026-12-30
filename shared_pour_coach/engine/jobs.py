"""Run model calls beside the 10 Hz loop: on threads live, on a simulated clock in a replay."""
from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass
from queue import SimpleQueue
from typing import Any

from ..providers import ProviderError


@dataclass
class Job:
    role: str  # ocr | vision | bed | omni | router
    reason: str
    epoch: int  # results from an earlier phase are ignored
    started_ms: int
    info: Any = None  # whatever the handler needs back, e.g. the frame time
    ended_ms: int = 0
    value: Any = None
    error: str = ""


def _run(call: Callable[[], Any]) -> tuple[Any, str]:
    try:
        return call(), ""
    except ProviderError as e:
        return None, str(e)
    except Exception as e:  # one bad reply must not stop a brew; the type goes to the audit trail
        return None, f"{type(e).__name__}: {e}"[:200]


class ReplayJobs:
    """Results are computed at once and handed over after the role's simulated latency."""

    def __init__(self) -> None:
        self._open: list[Job] = []

    def submit(self, job: Job, call: Callable[[], Any], latency_ms: int) -> None:
        job.value, job.error = _run(call)
        job.ended_ms = job.started_ms + latency_ms
        self._open.append(job)

    def finished(self, now_ms: int) -> list[Job]:
        done = sorted((j for j in self._open if j.ended_ms <= now_ms), key=lambda j: j.ended_ms)
        self._open = [j for j in self._open if j.ended_ms > now_ms]
        return done

    def close(self) -> None:
        self._open.clear()


class ThreadJobs:
    """Live: a daemon thread per call, so voice never waits behind vision and a slow server never delays the exit."""

    def __init__(self) -> None:
        self._done: SimpleQueue[Job] = SimpleQueue()

    def submit(self, job: Job, call: Callable[[], Any], latency_ms: int) -> None:
        def work() -> None:
            job.value, job.error = _run(call)
            self._done.put(job)

        threading.Thread(target=work, name=f"minicpm-{job.role}", daemon=True).start()

    def finished(self, now_ms: int) -> list[Job]:
        done = []
        while not self._done.empty():
            done.append(self._done.get())
            done[-1].ended_ms = now_ms
        return done

    def close(self) -> None:
        pass  # whatever is still running answers into a queue nobody reads
