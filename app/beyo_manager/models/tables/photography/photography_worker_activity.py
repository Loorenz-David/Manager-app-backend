"""`photography_worker_activities`: one pointer row per photographer (Session Manager integration).

A **pointer, never a time record.** It names what the Session Manager integration is
currently recording for the worker (a Photography step, or a declared state), plus the
ordering and ownership state of contract v2 §6.6. Every second of time lives in the
existing `step_state_records` / `user_declared_state_records`; if this row were lost, no
time would be lost.

The row is the **outermost lock** of every integration request for the worker (M1:
pwa → shift → declared → step rows → task), which serialises concurrent calls for one
photographer.

Plan: `docs/architecture/under_construction/implementation/session_manager_integration/master_plan.md` B3 #4.
"""

from datetime import datetime, timezone

from sqlalchemy import BigInteger, DateTime, ForeignKey, Index, String, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from beyo_manager.models.base.base import Base
from beyo_manager.models.base.identity import IdentityMixin


class PhotographyWorkerActivity(IdentityMixin, Base):
    CLIENT_ID_PREFIX = "pwa"
    __tablename__ = "photography_worker_activities"

    workspace_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("workspaces.client_id", ondelete="RESTRICT"), nullable=False
    )
    worker_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("users.client_id", ondelete="RESTRICT"), nullable=False
    )
    # Contract §6.6: the instance whose last accepted `set` owns the activity, and that
    # instance's last applied `sequence`.
    owner_instance_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_sequence: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # `photography_task` | `non_task`; NULL means no current activity.
    kind: Mapped[str | None] = mapped_column(String(32), nullable=True)
    item_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("items.client_id", ondelete="RESTRICT"), nullable=True
    )
    # What Session Manager sent, verbatim after trimming (support, and the description of
    # an unmatched `non_task`).
    item_ref_snapshot: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    step_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("task_steps.client_id", ondelete="RESTRICT"), nullable=True
    )
    declared_record_id: Mapped[str | None] = mapped_column(
        String(64),
        ForeignKey("user_declared_state_records.client_id", ondelete="RESTRICT"),
        nullable=True,
    )
    pause_reason_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("pause_reasons.client_id", ondelete="RESTRICT"), nullable=True
    )
    session_ref: Mapped[str | None] = mapped_column(String(128), nullable=True)
    activated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Set when the activity stopped without a `set` from Session Manager:
    # `connection_lost` | `changed_in_manager` | `completed` (contract §6.2 `ended`).
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ended_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )

    __table_args__ = (
        UniqueConstraint("workspace_id", "worker_id", name="uq_photography_worker_activities_worker"),
        # The sweeper's scan (stage 5): live activities by heartbeat age.
        Index(
            "ix_photography_worker_activities_live_heartbeat",
            "workspace_id",
            "last_heartbeat_at",
            postgresql_where=text("kind IS NOT NULL"),
        ),
    )
