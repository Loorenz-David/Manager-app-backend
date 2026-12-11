"""Owner decision D15: the Session Manager integration wraps Manager's services, never
reimplements them.

The integration modules may *read* tasks, steps and records, and may write exactly one
table of their own, `photography_worker_activities` (the pointer row). Every other write —
a task's or step's state, a step or declared-state record, a shift — must happen inside
an existing service (`transition_step_state_in_session`, `add_task_steps_in_session`,
`assign_worker_to_step_in_session`, …), so a future change to Manager's behaviour reaches
Session Manager through one central place.

This is a static check over the integration packages:
- no `session.add` / `add_all` / `merge` / `delete` of anything but the pointer row;
- no `insert` / `update` / `delete` statement on anything but the pointer row;
- no attribute assignment except on the pointer row, which the modules name `row`, and on
  `effects`, the command's own after-commit bookkeeping (events to dispatch);
- no `setattr`.

Master plan E4 ("D15 guard test").
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

APP = Path(__file__).resolve().parents[3]
PACKAGES = (
    "beyo_manager/services/commands/photography_activity",
    "beyo_manager/services/queries/photography_activity",
    "beyo_manager/services/queries/session_manager",
    "beyo_manager/services/tasks/photography_activity",
)
POINTER_MODEL = "PhotographyWorkerActivity"
POINTER_VARIABLE = "row"
# Plain in-memory objects the modules may mutate: the pointer row and the after-commit bookkeeping.
ASSIGNABLE_VARIABLES = {POINTER_VARIABLE, "effects"}
SESSION_WRITES = {"add", "add_all", "merge", "delete"}
STATEMENT_WRITES = {"insert", "update", "delete"}


def _modules() -> list[Path]:
    return sorted(path for package in PACKAGES for path in (APP / package).glob("*.py"))


def _is_pointer(node: ast.AST) -> bool:
    if isinstance(node, ast.Name):
        return node.id in {POINTER_MODEL, POINTER_VARIABLE}
    if isinstance(node, ast.Call):
        return isinstance(node.func, ast.Name) and node.func.id == POINTER_MODEL
    return False


def _base_name(node: ast.AST) -> str | None:
    while isinstance(node, ast.Attribute):
        node = node.value
    return node.id if isinstance(node, ast.Name) else None


def violations_in(source: str) -> list[str]:
    found: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name) and func.id == "setattr":
                found.append(f"line {node.lineno}: setattr")
            elif isinstance(func, ast.Attribute) and func.attr in SESSION_WRITES and "session" in ast.unparse(func.value):
                if not node.args or not all(_is_pointer(arg) for arg in node.args):
                    found.append(f"line {node.lineno}: session.{func.attr} of a non-pointer object")
            elif isinstance(func, ast.Name) and func.id in STATEMENT_WRITES:
                if not node.args or not _is_pointer(node.args[0]):
                    found.append(f"line {node.lineno}: {func.id}() statement on a non-pointer table")
        targets = []
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, (ast.AugAssign, ast.AnnAssign)):
            targets = [node.target]
        for target in targets:
            for element in (target.elts if isinstance(target, ast.Tuple) else [target]):
                if isinstance(element, ast.Attribute) and _base_name(element) not in ASSIGNABLE_VARIABLES:
                    found.append(f"line {node.lineno}: assigns {ast.unparse(element)}")
    return found


def test_the_guard_scans_the_integration_modules():
    names = {path.name for path in _modules()}
    assert {"set_worker_activity.py", "_activity_state.py", "search_items.py"} <= names


@pytest.mark.parametrize("path", _modules(), ids=lambda p: f"{p.parent.name}/{p.name}")
def test_integration_modules_write_only_the_pointer_row(path: Path):
    assert violations_in(path.read_text()) == [], (
        f"{path.relative_to(APP)} writes Manager state directly; route it through the existing "
        "service (D15: wrap, never reimplement)"
    )


@pytest.mark.parametrize(
    "snippet",
    [
        "step.state = TaskStepStateEnum.WORKING",
        "task.completed_at = now",
        "ctx.session.add(StepStateRecord(step_id=s))",
        "await ctx.session.execute(update(TaskStep).values(state='working'))",
        "setattr(step, 'state', 'working')",
        "record.exited_at, x = now, 1",
    ],
)
def test_the_guard_catches_each_shape_of_direct_write(snippet: str):
    assert violations_in(snippet), snippet


@pytest.mark.parametrize(
    "snippet",
    [
        "row.kind = None",
        "row.last_heartbeat_at = now",
        "await ctx.session.execute(insert(PhotographyWorkerActivity).values(worker_id=w))",
        "pending_events.extend(result.pending_events)",
        "worker_ctx = replace(ctx, identity={})",
        "effects.shift_changed = True",
    ],
)
def test_the_guard_allows_pointer_writes_and_plain_code(snippet: str):
    assert violations_in(snippet) == [], snippet
