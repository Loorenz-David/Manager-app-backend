"""create_photography_worker_activities

Session Manager integration, stage 2 (master plan B3 #4, E2): one additive table, the
per-photographer activity pointer. No existing table changes; the two new
`transition_reason` values fit the existing `String(32)` columns, so they need no
migration. The downgrade drops this table only — every record the integration wrote is an
ordinary step or declared-state record and stays valid.

Hand-written.

Revision ID: a6c3e9f1d2b4
Revises: f2c8d4a6b9e1
Create Date: 2026-12-11 12:00:00.000000
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "a6c3e9f1d2b4"
down_revision: Union[str, Sequence[str], None] = "f2c8d4a6b9e1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "photography_worker_activities"


def _fk(name: str, target: str, *, nullable: bool = True) -> sa.Column:
    return sa.Column(
        name, sa.String(64), sa.ForeignKey(f"{target}.client_id", ondelete="RESTRICT"), nullable=nullable
    )


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("client_id", sa.String(64), primary_key=True),
        _fk("workspace_id", "workspaces", nullable=False),
        _fk("worker_id", "users", nullable=False),
        sa.Column("owner_instance_id", sa.String(64), nullable=True),
        sa.Column("last_sequence", sa.BigInteger(), nullable=True),
        sa.Column("kind", sa.String(32), nullable=True),
        _fk("item_id", "items"),
        sa.Column("item_ref_snapshot", postgresql.JSONB(), nullable=True),
        _fk("step_id", "task_steps"),
        _fk("declared_record_id", "user_declared_state_records"),
        _fk("pause_reason_id", "pause_reasons"),
        sa.Column("session_ref", sa.String(128), nullable=True),
        sa.Column("activated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_heartbeat_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ended_reason", sa.String(32), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("workspace_id", "worker_id", name="uq_photography_worker_activities_worker"),
    )
    op.create_index(
        "ix_photography_worker_activities_live_heartbeat",
        TABLE,
        ["workspace_id", "last_heartbeat_at"],
        postgresql_where=sa.text("kind IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_photography_worker_activities_live_heartbeat", table_name=TABLE)
    op.drop_table(TABLE)
