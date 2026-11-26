"""normalize phone numbers into phone_e164 and index email -- the one-shot version

This is how the change tends to get written first, and every line of it works on an empty dev
database. On a large table under traffic, each line is an outage (see shiftless-lint and
experiments/RESULTS.md):

  ADD COLUMN        ACCESS EXCLUSIVE lock, held until the migration commits
  UPDATE (all rows) runs while holding that lock: reads and writes wait the whole time
  SET NOT NULL      full table scan, still under ACCESS EXCLUSIVE
  CREATE INDEX      builds the whole index, still inside the same transaction

Revision ID: 0002
Revises: 0001
"""

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE OR REPLACE FUNCTION normalize_phone(raw text) RETURNS text
        LANGUAGE sql IMMUTABLE STRICT AS $$
            SELECT CASE WHEN length(d) = 10 THEN '+91' || d ELSE '+' || d END
            FROM (SELECT regexp_replace(raw, '\\D', '', 'g') AS d) s
        $$
        """
    )
    op.add_column("patients", sa.Column("phone_e164", sa.Text(), nullable=True))
    op.execute("UPDATE patients SET phone_e164 = normalize_phone(phone)")
    op.alter_column("patients", "phone_e164", nullable=False)
    op.create_index("ix_patients_email", "patients", ["email"])


def downgrade() -> None:
    op.drop_index("ix_patients_email", "patients")
    op.drop_column("patients", "phone_e164")
