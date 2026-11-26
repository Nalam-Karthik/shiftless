"""make phone_e164 NOT NULL without a table scan under ACCESS EXCLUSIVE

  1. ADD CONSTRAINT ... CHECK (...) NOT VALID   brief lock; existing rows are not checked
  2. VALIDATE CONSTRAINT                        scans the table, but under SHARE UPDATE
                                                EXCLUSIVE: reads and writes continue
  3. SET NOT NULL                               Postgres 12+ sees the valid CHECK and skips its scan
  4. DROP the CHECK                             redundant now

Requires the backfill to have finished; we check first so the failure says what to do.

Revision ID: 0004
Revises: 0003
"""

from alembic import op

from shiftless.ddl import locked_ddl

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if not op.get_context().as_sql:
        missing = (
            op.get_bind()
            .exec_driver_sql("SELECT 1 FROM patients WHERE phone_e164 IS NULL AND phone IS NOT NULL LIMIT 1")
            .first()
        )
        if missing:
            raise RuntimeError("phone_e164 has unfilled rows: run `shiftless-backfill phone_e164` first")
    locked_ddl(
        "ALTER TABLE patients ADD CONSTRAINT patients_phone_e164_not_null CHECK (phone_e164 IS NOT NULL) NOT VALID"
    )
    locked_ddl("ALTER TABLE patients VALIDATE CONSTRAINT patients_phone_e164_not_null")
    locked_ddl("ALTER TABLE patients ALTER COLUMN phone_e164 SET NOT NULL")
    locked_ddl("ALTER TABLE patients DROP CONSTRAINT patients_phone_e164_not_null")


def downgrade() -> None:
    op.execute("ALTER TABLE patients ALTER COLUMN phone_e164 DROP NOT NULL")
