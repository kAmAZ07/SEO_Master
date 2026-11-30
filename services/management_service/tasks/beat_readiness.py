"""Expose recent progress by the Celery beat scheduler."""

from pathlib import Path
import time

from celery.beat import PersistentScheduler


HEARTBEAT = Path("/tmp/management-beat-heartbeat")


class ReadyScheduler(PersistentScheduler):
    def tick(self) -> float:
        delay = super().tick()
        replacement = HEARTBEAT.with_suffix(".next")
        replacement.write_text(str(time.monotonic()), encoding="ascii")
        replacement.replace(HEARTBEAT)
        return float(delay)


def is_ready() -> bool:
    try:
        age = time.monotonic() - float(HEARTBEAT.read_text(encoding="ascii"))
    except (OSError, ValueError):
        return False
    return 0 <= age < 35


if __name__ == "__main__":
    raise SystemExit(0 if is_ready() else 1)
