"""add_photography_activity_sweep_enum_values

Session Manager integration, stage 5: the recurring heartbeat sweeper's scheduler type and
task type. Postgres forbids USING a new enum value until the transaction that added it
has committed, so the scheduler row is seeded by the next migration (`env.py` commits per
migration, as for `759ed2d573c2` → `b4074f2e26c4`).

Hand-written.

Revision ID: b7d4f0a2c3e5
Revises: a6c3e9f1d2b4
Create Date: 2026-12-11 15:00:00.000000
"""

from typing import Sequence, Union

from alembic import op

revision: str = "b7d4f0a2c3e5"
down_revision: Union[str, Sequence[str], None] = "a6c3e9f1d2b4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        "ALTER TYPE recurring_scheduler_type_enum "
        "ADD VALUE IF NOT EXISTS 'photography_activity_sweep'"
    )
    op.execute("ALTER TYPE task_type_enum ADD VALUE IF NOT EXISTS 'photography_activity_sweep'")


def downgrade() -> None:
    # PostgreSQL cannot safely remove enum values; they stay after a downgrade.
    pass
