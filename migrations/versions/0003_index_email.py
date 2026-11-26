"""index patients.email for lookups, built CONCURRENTLY so writes continue

Revision ID: 0003
Revises: 0002
"""

from alembic import op

from shiftless.ddl import create_index_concurrently

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    create_index_concurrently("ix_patients_email", "patients", ["email"])


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute('DROP INDEX CONCURRENTLY IF EXISTS "ix_patients_email"')
