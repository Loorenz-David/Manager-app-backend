"""seed_photography_activity_sweep_scheduler

Session Manager integration, stage 5: the heartbeat sweeper runs every minute on the
recurring scheduler (`recurring-scheduler` → `task-router` → `tasks-worker`). It only
decides how soon Manager *shows* a lost activity as stopped; the time is cut at the last
heartbeat whenever it runs. To change the cadence, update this row's `interval`.

Hand-written.

Revision ID: c8e5a1b3d4f6
Revises: b7d4f0a2c3e5
Create Date: 2026-12-11 15:00:01.000000
"""

from typing import Sequence, Union

from alembic import op

revision: str = "c8e5a1b3d4f6"
down_revision: Union[str, Sequence[str], None] = "b7d4f0a2c3e5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEDULER_ID = "rsch_01KZ5PHS0000000000000SWEEP"


def upgrade() -> None:
    op.execute(
        f"""
        INSERT INTO recurring_schedulers (
            client_id, type, state, origin_source, origin_id, event_client_id,
            interval, interval_value, last_interval, payload_snapshot, last_error, created_at
        ) VALUES (
            '{SCHEDULER_ID}', 'photography_activity_sweep', 'active', 'worker', NULL, NULL,
            1, 'minutes', NULL, '{{}}'::json, NULL, date_trunc('minute', CURRENT_TIMESTAMP)
        )
        ON CONFLICT (client_id) DO NOTHING
        """
    )


def downgrade() -> None:
    op.execute(f"DELETE FROM recurring_schedulers WHERE client_id = '{SCHEDULER_ID}'")
