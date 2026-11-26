import threading
import time

import psycopg
import pytest
from alembic import command
from sqlalchemy import create_engine

from shiftless import backfill
from shiftless.app import normalize_phone
from tests.conftest import URL, alembic


def q(dsn, sql, *args):
    with psycopg.connect(dsn) as conn:
        return conn.execute(sql, args).fetchone()


def run_backfill(**kw):
    engine = create_engine(URL)
    try:
        return backfill.run(engine, backfill.BACKFILLS["phone_e164"], pause_ms=0, **kw)
    finally:
        engine.dispose()


def test_full_safe_chain_then_downgrade(db):
    command.upgrade(alembic(), "0002")
    result = run_backfill(batch=500)
    assert result.rows == 2000
    command.upgrade(alembic(), "head")
    with psycopg.connect(db) as conn:
        cols = {
            r[0]: r[1]
            for r in conn.execute(
                "SELECT column_name, is_nullable FROM information_schema.columns WHERE table_name = 'patients'"
            )
        }
        assert "phone" not in cols and cols["phone_e164"] == "NO"
        assert conn.execute("SELECT count(*) FROM pg_indexes WHERE indexname = 'ix_patients_email'").fetchone()[0] == 1
    command.downgrade(alembic(), "0001")
    assert q(db, "SELECT count(*) FROM information_schema.columns WHERE column_name = 'phone_e164'")[0] == 0


def test_not_null_step_refuses_to_run_before_the_backfill(db):
    command.upgrade(alembic(), "0003")
    with pytest.raises(RuntimeError, match="shiftless-backfill"):
        command.upgrade(alembic(), "0004")


def test_trigger_keeps_new_writes_in_sync_during_expand(db):
    command.upgrade(alembic(), "0002")
    with psycopg.connect(db, autocommit=True) as conn:
        conn.execute("INSERT INTO patients (mrn, full_name, phone, email) VALUES ('N1', 'n', '98765 43210', 'n@x.org')")
        conn.execute("UPDATE patients SET phone = '(91) 99999-00000' WHERE id = 1")
        assert conn.execute("SELECT phone_e164 FROM patients WHERE mrn = 'N1'").fetchone()[0] == "+919876543210"
        assert conn.execute("SELECT phone_e164 FROM patients WHERE id = 1").fetchone()[0] == "+919999900000"


@pytest.mark.parametrize(
    "raw", ["9876543210", "+91 98765 43210", "(091) 9876-543210", "98-7654-3210", "+1 415 555 0100"]
)
def test_sql_and_python_normalization_agree(db, raw):
    command.upgrade(alembic(), "0002")
    assert q(db, "SELECT normalize_phone(%s)", raw)[0] == normalize_phone(raw)


def test_backfill_is_resumable_and_idempotent(db):
    command.upgrade(alembic(), "0002")
    first = run_backfill(batch=300, max_batches=2)
    assert (first.rows, first.batches) == (600, 2)
    assert q(db, "SELECT last_id FROM backfill_progress")[0] == 600
    rest = run_backfill(batch=300)
    assert rest.rows == 1400
    assert q(db, "SELECT count(*) FROM patients WHERE phone_e164 IS NULL")[0] == 0
    assert run_backfill(batch=300).rows == 0


def test_locked_ddl_retries_instead_of_blocking_traffic(db):
    """A long transaction holds the table; the migration must neither fail nor stall readers."""
    holder = psycopg.connect(db)
    holder.execute("SELECT count(*) FROM patients").fetchone()  # ACCESS SHARE until commit
    migration = threading.Thread(target=command.upgrade, args=(alembic(), "0002"))
    migration.start()

    read_times = []
    for _ in range(10):
        t0 = time.monotonic()
        q(db, "SELECT phone FROM patients WHERE id = 7")
        read_times.append(time.monotonic() - t0)
        time.sleep(0.1)
    holder.commit()  # the report finishes; the next retry gets its lock
    holder.close()
    migration.join(30)

    # Without lock_timeout, these reads would queue behind the waiting ALTER until the holder ends.
    assert max(read_times) < 0.6
    assert q(db, "SELECT count(*) FROM information_schema.columns WHERE column_name = 'phone_e164'")[0] == 1


def test_invalid_index_from_a_failed_build_is_rebuilt(db):
    command.upgrade(alembic(), "0002")
    with psycopg.connect(db, autocommit=True) as conn:
        conn.execute("CREATE INDEX ix_patients_email ON patients (email)")
        conn.execute("UPDATE pg_index SET indisvalid = false WHERE indexrelid = 'ix_patients_email'::regclass")
    command.upgrade(alembic(), "0003")
    assert q(db, "SELECT indisvalid FROM pg_index WHERE indexrelid = 'ix_patients_email'::regclass")[0] is True


def test_unsafe_chain_works_on_an_idle_database(db):
    # Which is exactly why it ships: nothing is wrong with it until there's traffic.
    command.upgrade(alembic("unsafe"), "head")
    assert q(db, "SELECT count(*) FROM patients WHERE phone_e164 IS NULL")[0] == 0
