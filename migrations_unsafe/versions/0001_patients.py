"""patients table (phone stored as free-form text)

Revision ID: 0001
Revises:
"""

from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE patients (
            id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            mrn        text NOT NULL UNIQUE,
            full_name  text NOT NULL,
            phone      text,
            email      text NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now()
        )
        """
    )


def downgrade() -> None:
    op.drop_table("patients")
