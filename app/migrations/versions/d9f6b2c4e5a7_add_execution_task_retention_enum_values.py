"""add_execution_task_retention_enum_values

The daily retention job's scheduler type and task type. Postgres forbids USING a new enum
value until the transaction that added it has committed, so the scheduler row is seeded by
the next migration (`env.py` commits per migration).

Hand-written.

Revision ID: d9f6b2c4e5a7
Revises: c8e5a1b3d4f6
Create Date: 2026-12-11 16:00:00.000000
"""

from typing import Sequence, Union

from alembic import op

revision: str = "d9f6b2c4e5a7"
down_revision: Union[str, Sequence[str], None] = "c8e5a1b3d4f6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        "ALTER TYPE recurring_scheduler_type_enum "
        "ADD VALUE IF NOT EXISTS 'execution_task_retention'"
    )
    op.execute("ALTER TYPE task_type_enum ADD VALUE IF NOT EXISTS 'execution_task_retention'")


def downgrade() -> None:
    # PostgreSQL cannot safely remove enum values; they stay after a downgrade.
    pass
