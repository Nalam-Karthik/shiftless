"""expand: add phone_e164 (nullable) and keep it in sync with a trigger

Safe to run under traffic: ADD COLUMN without a default only touches the catalog, and the trigger
means the current app version (which only knows `phone`) keeps phone_e164 correct for every row
it writes from now on. Existing rows are filled by `shiftless-backfill phone_e164`, outside
any migration.

Revision ID: 0002
Revises: 0001
"""

from alembic import op

from shiftless.ddl import locked_ddl

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

NORMALIZE = """
CREATE OR REPLACE FUNCTION normalize_phone(raw text) RETURNS text
LANGUAGE sql IMMUTABLE STRICT AS $$
    SELECT CASE WHEN length(d) = 10 THEN '+91' || d ELSE '+' || d END
    FROM (SELECT regexp_replace(raw, '\\D', '', 'g') AS d) s
$$
"""

SYNC = """
CREATE OR REPLACE FUNCTION patients_sync_phone_e164() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    NEW.phone_e164 := normalize_phone(NEW.phone);
    RETURN NEW;
END
$$
"""


def upgrade() -> None:
    op.execute(NORMALIZE)
    op.execute(SYNC)
    locked_ddl("ALTER TABLE patients ADD COLUMN phone_e164 text")
    locked_ddl(
        "CREATE TRIGGER patients_sync_phone_e164 BEFORE INSERT OR UPDATE OF phone ON patients "
        "FOR EACH ROW WHEN (NEW.phone IS NOT NULL) EXECUTE FUNCTION patients_sync_phone_e164()"
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS patients_sync_phone_e164 ON patients")
    op.execute("ALTER TABLE patients DROP COLUMN IF EXISTS phone_e164")
    op.execute("DROP FUNCTION IF EXISTS patients_sync_phone_e164()")
    op.execute("DROP FUNCTION IF EXISTS normalize_phone(text)")
