"""Settle fabric still open on tasks that already finished.

One-off cleanup that applies the live ``settle_finished_task_upholstery`` rules to every
finished task whose items still hold an open requirement:

- READY / RESOLVED: ``available`` / ``in_use`` are completed (recorded as used; stored is
  decremented, floored at 0 with a ``stored_clamped_at_zero`` mark).
- every finished task: ``needs_ordering`` / ``ordered`` are cancelled; on CANCELLED / FAILED
  ``available`` / ``in_use`` are cancelled too.

History: 2026-11-16 (PRE-ORDER 29, needs_ordering/ordered only) and 2026-12-09 (drift
cleanup: 88 ``available`` requirements on finished tasks, mostly installed before the
2026-08-21 installation bridge or used outside the installation section). Items still on
another unfinished task are left alone. Ledger rows use trigger ``maintenance_script``.

Run it BEFORE the manual recount: it decrements stored, the count then sets the truth.

Dry-run by default: it performs the real settlement inside a transaction, prints one line
per fabric and per requirement, then rolls back. ``--execute`` commits.

    python -m scripts.backfill.settle_finished_task_upholstery settle-finished-task-upholstery
    python -m scripts.backfill.settle_finished_task_upholstery settle-finished-task-upholstery --execute
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal
from typing import Annotated

import typer
from sqlalchemy import select

from beyo_manager.domain.upholstery.enums import InventoryMovementTriggerEnum
from beyo_manager.models.database import close_db, get_db_session, init_db
from beyo_manager.models.tables.items.item_upholstery import ItemUpholstery
from beyo_manager.models.tables.items.item_upholstery_requirement import (
    ItemUpholsteryRequirement,
)
from beyo_manager.models.tables.tasks.task import Task
from beyo_manager.models.tables.tasks.task_item import TaskItem
from beyo_manager.models.tables.upholstery.upholstery import Upholstery
from beyo_manager.models.tables.upholstery.upholstery_inventory import UpholsteryInventory
from beyo_manager.models.tables.upholstery.upholstery_inventory_history_record import (
    UpholsteryInventoryHistoryRecord,
)
from beyo_manager.services.commands.items.settle_finished_task_upholstery import (
    FINISHED_TASK_STATES,
    SETTLEABLE_REQUIREMENT_STATES,
    SettleOutcome,
    settle_upholstery_for_task_ids,
)

app = typer.Typer(add_completion=False, no_args_is_help=True)
_NOTE = "drift cleanup 2026-12: fabric left open on a finished task"


async def collect_finished_task_ids(
    session, *, workspace_id: str | None, task_id: str | None
) -> dict[str, list[str]]:
    """workspace_id -> finished task ids that still link a settleable requirement."""
    statement = (
        select(Task.workspace_id, Task.client_id)
        .join(
            TaskItem,
            (TaskItem.task_id == Task.client_id)
            & (TaskItem.workspace_id == Task.workspace_id),
        )
        .join(
            ItemUpholstery,
            (ItemUpholstery.item_id == TaskItem.item_id)
            & (ItemUpholstery.workspace_id == Task.workspace_id),
        )
        .join(
            ItemUpholsteryRequirement,
            ItemUpholsteryRequirement.item_upholstery_id == ItemUpholstery.client_id,
        )
        .where(
            Task.is_deleted.is_(False),
            Task.state.in_(FINISHED_TASK_STATES),
            TaskItem.removed_at.is_(None),
            ItemUpholstery.is_deleted.is_(False),
            ItemUpholsteryRequirement.is_deleted.is_(False),
            ItemUpholsteryRequirement.state.in_(SETTLEABLE_REQUIREMENT_STATES),
        )
        .distinct()
        .order_by(Task.workspace_id.asc(), Task.client_id.asc())
    )
    if workspace_id is not None:
        statement = statement.where(Task.workspace_id == workspace_id)
    if task_id is not None:
        statement = statement.where(Task.client_id == task_id)

    by_workspace: dict[str, list[str]] = defaultdict(list)
    for row in (await session.execute(statement)).all():
        by_workspace[row.workspace_id].append(row.client_id)
    return dict(by_workspace)


async def settle_finished_tasks(
    session, *, workspace_id: str | None, task_id: str | None
) -> SettleOutcome:
    now = datetime.now(timezone.utc)
    total = SettleOutcome()
    candidates = await collect_finished_task_ids(
        session, workspace_id=workspace_id, task_id=task_id
    )
    for ws_id in sorted(candidates):
        outcome = await settle_upholstery_for_task_ids(
            session,
            candidates[ws_id],
            workspace_id=ws_id,
            actor_user_id=None,
            now=now,
            trigger=InventoryMovementTriggerEnum.MAINTENANCE_SCRIPT,
            note=_NOTE,
        )
        total.cancelled.extend(outcome.cancelled)
        total.completed.extend(outcome.completed)

    zero = Decimal("0")
    typer.echo(
        "settle_finished_task_upholstery | "
        f"workspaces={len(candidates)} "
        f"candidate_tasks={sum(len(ids) for ids in candidates.values())} "
        f"completed={len(total.completed)} "
        f"completed_meters={sum((r.amount_meters for r in total.completed), zero)} "
        f"cancelled={len(total.cancelled)} "
        f"cancelled_meters={sum((r.amount_meters for r in total.cancelled), zero)}"
    )
    await _echo_per_fabric(session, total)
    for kind, rows in (("completed", total.completed), ("cancelled", total.cancelled)):
        for row in rows:
            typer.echo(
                "settle_finished_task_upholstery_row | "
                f"{kind} requirement={row.requirement_id} "
                f"previous_state={row.previous_state.value} "
                f"meters={row.amount_meters} inventory={row.upholstery_inventory_id}"
            )
    return total


async def _echo_per_fabric(session, outcome: SettleOutcome) -> None:
    """One line per inventory: what was settled and stored before -> after."""
    inventory_ids = sorted(
        {
            row.upholstery_inventory_id
            for row in [*outcome.completed, *outcome.cancelled]
            if row.upholstery_inventory_id
        }
    )
    if not inventory_ids:
        return
    await session.flush()
    names = dict(
        (
            await session.execute(
                select(UpholsteryInventory.client_id, Upholstery.name)
                .join(Upholstery, Upholstery.client_id == UpholsteryInventory.upholstery_id)
                .where(UpholsteryInventory.client_id.in_(inventory_ids))
            )
        ).all()
    )
    for inventory_id in inventory_ids:
        records = (
            await session.execute(
                select(UpholsteryInventoryHistoryRecord)
                .where(
                    UpholsteryInventoryHistoryRecord.upholstery_inventory_id == inventory_id,
                    UpholsteryInventoryHistoryRecord.parent_record_id.is_(None),
                    UpholsteryInventoryHistoryRecord.note == _NOTE,
                )
                .order_by(
                    UpholsteryInventoryHistoryRecord.created_at.asc(),
                    UpholsteryInventoryHistoryRecord.client_id.asc(),
                )
            )
        ).scalars().all()
        completed = [r for r in outcome.completed if r.upholstery_inventory_id == inventory_id]
        cancelled = [r for r in outcome.cancelled if r.upholstery_inventory_id == inventory_id]
        stored_before = records[0].before_stored_meters if records else None
        stored_after = records[-1].after_stored_meters if records else None
        clamped = any(r.anomaly for r in records)
        typer.echo(
            "settle_finished_task_upholstery_fabric | "
            f"{names.get(inventory_id, inventory_id)!r} inventory={inventory_id} "
            f"completed={len(completed)} ({sum((r.amount_meters for r in completed), Decimal('0'))} m) "
            f"cancelled={len(cancelled)} ({sum((r.amount_meters for r in cancelled), Decimal('0'))} m) "
            f"stored {stored_before} -> {stored_after}"
            f"{' CLAMPED' if clamped else ''}"
        )


async def _run(*, dry_run: bool, workspace_id: str | None, task_id: str | None) -> None:
    await init_db()
    try:
        async for session in get_db_session():
            await settle_finished_tasks(session, workspace_id=workspace_id, task_id=task_id)
            if dry_run:
                await session.rollback()
                typer.echo("[dry-run] rolled back, nothing committed")
                return
            await session.commit()
            typer.echo("settle_finished_task_upholstery | committed")
    finally:
        await close_db()


@app.command("settle-finished-task-upholstery")
def main(
    dry_run: Annotated[bool, typer.Option("--dry-run/--execute")] = True,
    workspace_id: Annotated[str | None, typer.Option("--workspace-id")] = None,
    task_id: Annotated[str | None, typer.Option("--task-id")] = None,
) -> None:
    """Settle open requirements on already-finished tasks (see the module docstring)."""
    asyncio.run(_run(dry_run=dry_run, workspace_id=workspace_id, task_id=task_id))


if __name__ == "__main__":
    app()
