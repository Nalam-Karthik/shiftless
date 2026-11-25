import os

ADMIN = "postgresql://shiftless:shiftless@localhost:5548/shiftless"
DSN = "postgresql://shiftless:shiftless@localhost:5548/shiftless_test"
URL = DSN.replace("postgresql://", "postgresql+psycopg://")
os.environ["SHIFTLESS_DATABASE_URL"] = URL

import psycopg  # noqa: E402
import pytest  # noqa: E402
from alembic import command  # noqa: E402
from alembic.config import Config  # noqa: E402

from shiftless.settings import get_settings  # noqa: E402

get_settings.cache_clear()


def alembic(section: str = "alembic") -> Config:
    cfg = Config("alembic.ini", ini_section=section)
    cfg.set_main_option("sqlalchemy.url", URL)
    return cfg


def seed(conn: psycopg.Connection, rows: int) -> None:
    conn.execute(
        "INSERT INTO patients (mrn, full_name, phone, email) "
        "SELECT 'MRN' || g, 'P ' || g, CASE WHEN g %% 2 = 0 THEN '98' || lpad(g::text, 8, '0') "
        "ELSE '+91-98' || lpad(g::text, 8, '0') END, 'p' || g || '@x.org' FROM generate_series(1, %s) g",
        (rows,),
    )


@pytest.fixture
def db():
    """A fresh database at revision 0001 with 2,000 patients."""
    with psycopg.connect(ADMIN, autocommit=True) as conn:
        conn.execute("DROP DATABASE IF EXISTS shiftless_test WITH (FORCE)")
        conn.execute("CREATE DATABASE shiftless_test")
    command.upgrade(alembic(), "0001")
    with psycopg.connect(DSN, autocommit=True) as conn:
        seed(conn, 2000)
    return DSN
