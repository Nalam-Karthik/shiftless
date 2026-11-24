"""Helpers for writing Alembic migrations that don't stall production traffic."""

import logging
import time

from alembic import op
from sqlalchemy.exc import OperationalError

log = logging.getLogger("shiftless.ddl")

LOCK_NOT_AVAILABLE = "55P03"


def locked_ddl(sql: str, lock_timeout: str = "200ms", attempts: int = 15, backoff_s: float = 0.5) -> None:
    """Run DDL that needs a strong lock, waiting at most `lock_timeout` for it.

    Without this, an ALTER behind a long-running transaction waits indefinitely, and because
    Postgres grants locks in queue order, every SELECT that arrives after the ALTER queues behind
    it, so one slow report stalls the whole table. With a short lock_timeout the ALTER gives up,
    the queue drains, and we try again a little later.

    Each attempt runs in its own transaction (autocommit block + explicit BEGIN), so a failed
    attempt rolls back cleanly and we don't hold a half-applied migration open between retries.
    """
    if op.get_context().as_sql:  # `alembic upgrade --sql` (what shiftless-lint reads): no retries
        op.execute(f"SET lock_timeout = '{lock_timeout}'")
        op.execute(sql)
        return
    with op.get_context().autocommit_block():
        conn = op.get_bind()
        for attempt in range(1, attempts + 1):
            try:
                conn.exec_driver_sql("BEGIN")
                conn.exec_driver_sql(f"SET LOCAL lock_timeout = '{lock_timeout}'")
                conn.exec_driver_sql(sql)
                conn.exec_driver_sql("COMMIT")
                return
            except OperationalError as exc:
                conn.exec_driver_sql("ROLLBACK")
                if getattr(exc.orig, "sqlstate", None) != LOCK_NOT_AVAILABLE or attempt == attempts:
                    raise
                log.warning("lock not available (attempt %d/%d), retrying: %s", attempt, attempts, sql[:80])
                time.sleep(backoff_s * attempt)


def create_index_concurrently(name: str, table: str, columns: list[str], unique: bool = False) -> None:
    """CREATE INDEX CONCURRENTLY, recovering from an earlier failed attempt.

    A concurrent build that fails (deadlock, unique violation, a killed session) leaves an INVALID
    index behind: it slows down writes but is never used for reads, and IF NOT EXISTS would skip
    rebuilding it. So drop an invalid leftover first.
    """
    cols = ", ".join(f'"{c}"' for c in columns)
    create = f'CREATE {"UNIQUE INDEX" if unique else "INDEX"} CONCURRENTLY IF NOT EXISTS "{name}" ON "{table}" ({cols})'
    with op.get_context().autocommit_block():
        if op.get_context().as_sql:
            op.execute(create)
            return
        conn = op.get_bind()
        invalid = conn.exec_driver_sql(
            "SELECT 1 FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
            "WHERE c.relname = %(name)s AND NOT i.indisvalid",
            {"name": name},
        ).first()
        if invalid:
            log.warning("dropping invalid index %s left by a failed build", name)
            conn.exec_driver_sql(f'DROP INDEX CONCURRENTLY IF EXISTS "{name}"')
        conn.exec_driver_sql(create)
