"""contract: drop the old `phone` column and the sync trigger

Deploy only after app version 2 (reads and writes phone_e164) is live everywhere: v1 still
selects `phone`. This is the one step that can't be undone with data intact, which is why
expand and contract are separate releases.

Revision ID: 0005
Revises: 0004
"""

from alembic import op

from shiftless.ddl import locked_ddl

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    locked_ddl("DROP TRIGGER IF EXISTS patients_sync_phone_e164 ON patients")
    locked_ddl("ALTER TABLE patients DROP COLUMN phone")


def downgrade() -> None:
    op.execute("ALTER TABLE patients ADD COLUMN phone text")
    op.execute("UPDATE patients SET phone = phone_e164")
