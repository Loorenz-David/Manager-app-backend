"""seed_execution_task_retention_scheduler

Runs `EXECUTION_TASK_RETENTION` once a day at 03:00 UTC, clear of the midnight shift
safeguard. Retention windows live in
`services/tasks/execution/prune_finished_execution_tasks.py`.

Hand-written.

Revision ID: e1a7c3d5f6b8
Revises: d9f6b2c4e5a7
Create Date: 2026-12-11 16:00:01.000000
"""

from typing import Sequence, Union

from alembic import op

revision: str = "e1a7c3d5f6b8"
down_revision: Union[str, Sequence[str], None] = "d9f6b2c4e5a7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEDULER_ID = "rsch_01KZ5RETENT000000000000000"


def upgrade() -> None:
    op.execute(
        f"""
        INSERT INTO recurring_schedulers (
            client_id, type, state, origin_source, origin_id, event_client_id,
            interval, interval_value, last_interval, payload_snapshot, last_error, created_at
        ) VALUES (
            '{SCHEDULER_ID}', 'execution_task_retention', 'active', 'worker', NULL, NULL,
            1, 'days', NULL, '{{}}'::json, NULL,
            date_trunc('day', CURRENT_TIMESTAMP) + interval '3 hours'
        )
        ON CONFLICT (client_id) DO NOTHING
        """
    )


def downgrade() -> None:
    op.execute(f"DELETE FROM recurring_schedulers WHERE client_id = '{SCHEDULER_ID}'")
