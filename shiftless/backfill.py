"""Batched, resumable, throttled backfills: the part of a schema change that must NOT run inside a
migration.

One `UPDATE patients SET phone_e164 = ...` over a million rows is a single transaction: it locks
every row it touches until it commits (so every concurrent update of a patient waits), bloats the
table with a million dead tuples at once, and if it fails at 90% it all rolls back. Instead:

  - walk the primary key in fixed ranges (keyset pagination; no OFFSET, so each batch is an index
    range scan whatever its position)
  - one short transaction per batch, so row locks are held for milliseconds
  - checkpoint the last id in `backfill_progress`, so a killed run resumes where it stopped
  - sleep between batches and back off when a batch is slow (it's contending with live traffic)

  shiftless-backfill phone_e164 [--batch 5000] [--pause-ms 20]
"""

import argparse
import logging
import time
from dataclasses import dataclass

from sqlalchemy import Engine, create_engine, text

from shiftless.settings import get_settings

log = logging.getLogger("shiftless.backfill")


@dataclass(frozen=True)
class Backfill:
    name: str
    table: str
    set_sql: str  # SET clause
    pending_sql: str  # rows that still need it


BACKFILLS = {
    "phone_e164": Backfill(
        name="phone_e164",
        table="patients",
        set_sql="phone_e164 = normalize_phone(phone)",
        pending_sql="phone_e164 IS NULL AND phone IS NOT NULL",
    ),
}


@dataclass(frozen=True)
class Result:
    rows: int
    batches: int
    seconds: float


def run(
    engine: Engine,
    job: Backfill,
    batch: int = 5000,
    pause_ms: int = 20,
    slow_batch_ms: int = 250,
    max_batches: int | None = None,
) -> Result:
    started = time.perf_counter()
    with engine.begin() as conn:
        conn.execute(
            text("CREATE TABLE IF NOT EXISTS backfill_progress (name text PRIMARY KEY, last_id bigint NOT NULL)")
        )
        conn.execute(text("INSERT INTO backfill_progress VALUES (:n, 0) ON CONFLICT DO NOTHING"), {"n": job.name})
        last_id = conn.execute(text("SELECT last_id FROM backfill_progress WHERE name = :n"), {"n": job.name}).scalar()
        max_id = conn.execute(text(f"SELECT coalesce(max(id), 0) FROM {job.table}")).scalar()

    rows = batches = 0
    pause = pause_ms / 1000
    while last_id < max_id and (max_batches is None or batches < max_batches):
        upper = last_id + batch
        t0 = time.perf_counter()
        with engine.begin() as conn:
            conn.execute(text("SET LOCAL lock_timeout = '2s'"))
            result = conn.execute(
                text(f"UPDATE {job.table} SET {job.set_sql} WHERE id > :lo AND id <= :hi AND {job.pending_sql}"),
                {"lo": last_id, "hi": upper},
            )
            # Checkpoint in the same transaction as the batch: progress is never ahead of the data.
            conn.execute(
                text("UPDATE backfill_progress SET last_id = :hi WHERE name = :n"),
                {"hi": upper, "n": job.name},
            )
        rows += result.rowcount
        batches += 1
        last_id = upper
        elapsed_ms = (time.perf_counter() - t0) * 1000
        # Adaptive throttle: a slow batch means we're contending with traffic, so back off;
        # fast batches gradually return to the base pause.
        pause = min(pause * 2, 2.0) if elapsed_ms > slow_batch_ms else max(pause / 2, pause_ms / 1000)
        if batches % 20 == 0:
            log.info("%s: %d/%d ids, %d rows, last batch %.0f ms", job.name, last_id, max_id, rows, elapsed_ms)
        time.sleep(pause)
    return Result(rows, batches, time.perf_counter() - started)


def main() -> None:
    parser = argparse.ArgumentParser(prog="shiftless-backfill")
    parser.add_argument("name", choices=sorted(BACKFILLS))
    parser.add_argument("--batch", type=int, default=5000)
    parser.add_argument("--pause-ms", type=int, default=20)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    engine = create_engine(get_settings().database_url)
    result = run(engine, BACKFILLS[args.name], args.batch, args.pause_ms)
    log.info("done: %d rows in %d batches, %.1f s", result.rows, result.batches, result.seconds)


if __name__ == "__main__":
    main()
