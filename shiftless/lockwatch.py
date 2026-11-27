"""Sample Postgres lock waits while something runs: how many sessions were blocked, for how long.

with LockWatch(url) as watch:
    run_migration()
watch.max_waiting, watch.longest_wait_s, watch.blocked_seconds
"""

import threading
import time
from dataclasses import dataclass, field

import psycopg

SAMPLE = """
SELECT count(*) FILTER (WHERE wait_event_type = 'Lock'),
       coalesce(extract(epoch FROM max(now() - query_start) FILTER (WHERE wait_event_type = 'Lock')), 0)
FROM pg_stat_activity
WHERE datname = current_database() AND pid <> pg_backend_pid()
"""


@dataclass
class LockWatch:
    dsn: str
    interval_s: float = 0.1
    samples: list[tuple[float, int, float]] = field(default_factory=list)  # (t, waiting, longest wait)
    _stop: threading.Event = field(default_factory=threading.Event)
    _thread: threading.Thread | None = None

    def __enter__(self) -> "LockWatch":
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(5)

    def _run(self) -> None:
        started = time.monotonic()
        with psycopg.connect(self.dsn, autocommit=True) as conn:
            while not self._stop.is_set():
                waiting, longest = conn.execute(SAMPLE).fetchone()
                self.samples.append((time.monotonic() - started, int(waiting), float(longest)))
                self._stop.wait(self.interval_s)

    @property
    def max_waiting(self) -> int:
        return max((s[1] for s in self.samples), default=0)

    @property
    def longest_wait_s(self) -> float:
        return max((s[2] for s in self.samples), default=0.0)

    @property
    def blocked_seconds(self) -> float:
        """Time during which at least one session was waiting on a lock."""
        return sum(self.interval_s for s in self.samples if s[1] > 0)
