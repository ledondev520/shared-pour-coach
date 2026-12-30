"""Hardware layer. Every optional driver is imported lazily, so the core runs on the stdlib."""
import time


def clock_ms() -> int:
    """Milliseconds that only go forward; every live device stamps its data with it."""
    return time.monotonic_ns() // 1_000_000
