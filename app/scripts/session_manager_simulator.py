"""Session Manager simulator: contract v2 conformance against a real Manager server.

Master plan E1 stage 6. Plays Session Manager over HTTP, exactly as the contract
(`docs/handoff/to_session_manager/SESSION_MANAGER_INTEGRATION_v2_20261211.md`) tells it to
behave, through the worked flows of §8 and the scenarios of §9, and checks both what the
API answers and what Manager ends up recording.

It is self-contained and touches nothing of yours:
- it creates its own database (`beyo_sm_simulator`) on the local Postgres from
  `DATABASE_URL`, migrates it to head, and seeds a workspace, photographers and items;
- it starts its own server (and, with `--with-workers`, the recurring scheduler, task
  router and tasks worker) pointed at that database, with its own Session Manager key and
  its own Redis key prefix;
- it drops the database afterwards unless `--keep-db`.
It refuses to run unless `DATABASE_URL` points at localhost.

Usage, from `app/`:

    python -m scripts.session_manager_simulator                 # every fast scenario
    python -m scripts.session_manager_simulator --only canonical_flow
    python -m scripts.session_manager_simulator --crash         # + crash: waits ~3.5 min
    python -m scripts.session_manager_simulator --crash --with-workers   # crash via the sweeper (~5 min)

Exit code 0 when every check passed.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import traceback
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import asyncpg
import httpx
from dotenv import dotenv_values
from sqlalchemy.engine import make_url

APP_ROOT = Path(__file__).resolve().parents[1]
SIM_DB = "beyo_sm_simulator"
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
PREFIX = "SIM"


# --------------------------------------------------------------------------- environment


def _configure_environment() -> tuple[str, str]:
    """Point this process (and every child) at the simulator's own database, key and Redis
    prefix. Must run before anything from `beyo_manager` is imported: settings are read on
    import. Returns (admin DSN, Session Manager key)."""
    configured = os.environ.get("DATABASE_URL") or dotenv_values(APP_ROOT / ".env").get("DATABASE_URL")
    if not configured:
        sys.exit("DATABASE_URL is not set (environment or app/.env).")
    url = make_url(configured)
    if url.host not in LOCAL_HOSTS:
        sys.exit(f"Refusing to run: DATABASE_URL host is {url.host!r}, not localhost.")
    host = "127.0.0.1" if url.host == "localhost" else url.host
    sim_url = url.set(host=host, database=SIM_DB).render_as_string(hide_password=False)
    admin = url.set(drivername="postgresql", host=host, database="postgres").render_as_string(hide_password=False)
    key = f"sm-sim-{secrets.token_hex(16)}"
    os.environ.update({
        "DATABASE_URL": sim_url,
        "ENVIRONMENT": "testing",  # no SQL echo, no rate limiting
        "REDIS_KEY_PREFIX": f"sm_sim_{os.getpid()}",
        "MANAGER_API_KEY_TO_SESSION_MANAGER_APP": key,
        "OUTBOUND_INTEGRATIONS_ENABLED": "false",
        "SLEEP_MODE_ENABLED": "false",
        "PYTHONPATH": str(APP_ROOT),
    })
    return admin, key


async def _recreate_database(admin_dsn: str) -> None:
    conn = await asyncpg.connect(admin_dsn, timeout=10)
    try:
        await conn.execute(f'DROP DATABASE IF EXISTS "{SIM_DB}" WITH (FORCE)')
        await conn.execute(f'CREATE DATABASE "{SIM_DB}"')
    finally:
        await conn.close()


async def _drop_database(admin_dsn: str) -> None:
    conn = await asyncpg.connect(admin_dsn, timeout=10)
    try:
        await conn.execute(f'DROP DATABASE IF EXISTS "{SIM_DB}" WITH (FORCE)')
    finally:
        await conn.close()


def _migrate() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=APP_ROOT, env=os.environ.copy(), capture_output=True, text=True, check=False,
    )
    if result.returncode != 0:
        sys.exit(f"Migration of {SIM_DB} failed:\n{result.stderr[-3000:]}")


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@dataclass
class Processes:
    log_dir: Path
    running: list[tuple[str, subprocess.Popen]] = field(default_factory=list)

    def start(self, name: str, argv: list[str], env: dict) -> None:
        log = open(self.log_dir / f"{name}.log", "w")
        self.running.append((name, subprocess.Popen(argv, cwd=APP_ROOT, env=env, stdout=log, stderr=subprocess.STDOUT)))

    def stop(self) -> None:
        for _, proc in self.running:
            proc.terminate()
        for _, proc in self.running:
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()

    def check_alive(self) -> None:
        for name, proc in self.running:
            if proc.poll() is not None:
                raise RuntimeError(f"{name} exited with {proc.returncode}; see {self.log_dir / (name + '.log')}")


# --------------------------------------------------------------------------- the seeded world


@dataclass
class Seed:
    workspace_id: str
    reason_id: str
    photography_id: str
    photographers: dict[str, str] = field(default_factory=dict)  # scenario -> usr_
    items: dict[str, dict] = field(default_factory=dict)  # key -> {item_id, sku, article, task_id, steps}


async def _seed() -> Seed:
    from beyo_manager.domain.pause_reasons.enums import PauseTypeEnum
    from beyo_manager.domain.roles.enums import RoleNameEnum
    from beyo_manager.domain.task_steps.enums import TaskStepStateEnum as SS
    from beyo_manager.domain.tasks.enums import TaskItemRoleEnum, TaskStateEnum as TS, TaskTypeEnum
    from beyo_manager.models.database import get_db_session
    from beyo_manager.models.tables.items.item import Item
    from beyo_manager.models.tables.pause_reasons.pause_reason import PauseReason
    from beyo_manager.models.tables.roles.role import Role
    from beyo_manager.models.tables.roles.workspace_role import WorkspaceRole
    from beyo_manager.models.tables.tasks.step_state_record import StepStateRecord
    from beyo_manager.models.tables.tasks.task import Task
    from beyo_manager.models.tables.tasks.task_item import TaskItem
    from beyo_manager.models.tables.tasks.task_step import TaskStep
    from beyo_manager.models.tables.users.user import User
    from beyo_manager.models.tables.working_sections.working_section import WorkingSection
    from beyo_manager.models.tables.working_sections.working_section_membership import WorkingSectionMembership
    from beyo_manager.models.tables.workspaces.workspace import Workspace
    from beyo_manager.models.tables.workspaces.workspace_membership import WorkspaceMembership
    from sqlalchemy import select

    now = datetime.now(timezone.utc)
    async for session in get_db_session():
        async with session.begin():
            admin = User(username="sim-admin", email=f"sim-admin-{uuid4().hex[:6]}@example.com", password="x")
            workspace = Workspace(name="session-manager-simulator")
            session.add_all([admin, workspace])
            await session.flush()
            ws = workspace.client_id
            photography = WorkingSection(workspace_id=ws, name="Photography", created_by_id=admin.client_id)
            restoration = WorkingSection(workspace_id=ws, name="Restoration", created_by_id=admin.client_id)
            reason = PauseReason(
                workspace_id=ws, name="Product photos", pause_type=PauseTypeEnum.PERSONAL,
                requires_description=False, created_by_id=admin.client_id,
            )
            session.add_all([photography, restoration, reason])
            role = await session.scalar(select(Role).where(Role.name == RoleNameEnum.WORKER))
            if role is None:
                role = Role(name=RoleNameEnum.WORKER)
                session.add(role)
            await session.flush()
            workspace_role = WorkspaceRole(workspace_id=ws, role_id=role.client_id)
            session.add(workspace_role)
            await session.flush()
            seed = Seed(workspace_id=ws, reason_id=reason.client_id, photography_id=photography.client_id)

            async def photographer(name: str) -> str:
                user = User(username=f"sim-{name}", email=f"sim-{name}-{uuid4().hex[:6]}@example.com", password="x")
                session.add(user)
                await session.flush()
                session.add(WorkspaceMembership(
                    user_id=user.client_id, workspace_id=ws, workspace_role_id=workspace_role.client_id, is_active=True,
                ))
                session.add(WorkingSectionMembership(
                    workspace_id=ws, working_section_id=photography.client_id, user_id=user.client_id,
                    assigned_at=now, assigned_by_id=admin.client_id,
                ))
                await session.flush()
                seed.photographers[name] = user.client_id
                return user.client_id

            async def item(key: str, *, task_state=None, steps=()) -> None:
                sku, article = f"{PREFIX}-{key.upper()}", f"A-{PREFIX}-{key.upper()}"
                row = Item(workspace_id=ws, sku=sku, article_number=article)
                session.add(row)
                await session.flush()
                entry = {"item_id": row.client_id, "sku": sku, "article": article, "task_id": None, "steps": []}
                if task_state is not None:
                    task = Task(
                        workspace_id=ws, task_scalar_id=int(uuid4().hex[:7], 16), task_type=TaskTypeEnum.INTERNAL,
                        state=task_state, created_by_id=admin.client_id,
                    )
                    session.add(task)
                    await session.flush()
                    session.add(TaskItem(
                        workspace_id=ws, task_id=task.client_id, item_id=row.client_id,
                        role=TaskItemRoleEnum.PRIMARY, created_by_id=admin.client_id,
                    ))
                    entry["task_id"] = task.client_id
                    for section, state, worker in steps:
                        section_row = photography if section == "photography" else restoration
                        step = TaskStep(
                            workspace_id=ws, task_id=task.client_id, working_section_id=section_row.client_id,
                            working_section_name_snapshot=section_row.name, state=state,
                            created_by_id=admin.client_id, assigned_worker_id=worker,
                        )
                        session.add(step)
                        await session.flush()
                        if state not in (SS.COMPLETED, SS.SKIPPED):
                            actor = worker or admin.client_id
                            record = StepStateRecord(
                                workspace_id=ws, step_id=step.client_id, state=state,
                                entered_at=now - timedelta(hours=1), created_by_id=actor, credited_user_id=actor,
                            )
                            session.add(record)
                            await session.flush()
                            step.latest_state_record_id = record.client_id
                        entry["steps"].append(step.client_id)
                await session.flush()
                seed.items[key] = entry

            for name in (
                "discovery", "canonical", "switch", "ready", "published", "retry", "tablets",
                "fallback", "history", "managerwork", "identifiers", "unknown", "close", "mark", "crash",
            ):
                await photographer(name)
            await item("canon-a", task_state=TS.WORKING)
            await item("canon-b", task_state=TS.WORKING)
            await item("switch-x", task_state=TS.WORKING)
            await item("switch-y")  # published, no task
            await item("ready", task_state=TS.READY)
            await item("pub-open", task_state=TS.WORKING, steps=[("photography", SS.PENDING, None)])
            await item("retry-a", task_state=TS.WORKING)
            await item("retry-b", task_state=TS.WORKING)
            await item("tab-a", task_state=TS.WORKING)
            await item("tab-b", task_state=TS.WORKING)
            await item("no-task")
            await item(
                "history", task_state=TS.WORKING,
                steps=[("photography", SS.COMPLETED, None), ("photography", SS.PENDING, None)],
            )
            await item(
                "mgr-other", task_state=TS.WORKING,
                steps=[("restoration", SS.WORKING, seed.photographers["managerwork"])],
            )
            await item("mgr-photo", task_state=TS.WORKING)
            await item("case-mixed", task_state=TS.WORKING)
            await item("close", task_state=TS.WORKING)
            await item("mark", task_state=TS.WORKING)
            await item("crash", task_state=TS.WORKING)
            await item("discovery", task_state=TS.WORKING)
    return seed


# --------------------------------------------------------------------------- reading what Manager recorded


async def _query(statement):
    from beyo_manager.models.database import get_db_session

    async for session in get_db_session():
        return (await session.execute(statement)).all()


async def _step_states(task_id: str) -> dict[str, str]:
    from beyo_manager.models.tables.tasks.task_step import TaskStep
    from sqlalchemy import select

    rows = await _query(select(TaskStep.client_id, TaskStep.state).where(TaskStep.task_id == task_id))
    return {step_id: state.value for step_id, state in rows}


async def _task_state(task_id: str) -> str:
    from beyo_manager.models.tables.tasks.task import Task
    from sqlalchemy import select

    return (await _query(select(Task.state).where(Task.client_id == task_id)))[0][0].value


async def _open_declaration(worker_id: str):
    from beyo_manager.models.tables.users.user_declared_state_record import UserDeclaredStateRecord
    from sqlalchemy import select

    rows = await _query(
        select(UserDeclaredStateRecord.pause_reason_id, UserDeclaredStateRecord.description).where(
            UserDeclaredStateRecord.user_id == worker_id, UserDeclaredStateRecord.exited_at.is_(None)
        )
    )
    return rows[0] if rows else None


async def _working_records(step_id: str) -> list[tuple]:
    from beyo_manager.domain.task_steps.enums import TaskStepStateEnum
    from beyo_manager.models.tables.tasks.step_state_record import StepStateRecord
    from sqlalchemy import select

    rows = await _query(
        select(StepStateRecord.entered_at, StepStateRecord.exited_at).where(
            StepStateRecord.step_id == step_id, StepStateRecord.state == TaskStepStateEnum.WORKING
        )
    )
    return sorted(rows)


async def _last_heartbeat(worker_id: str) -> datetime:
    from beyo_manager.models.tables.photography.photography_worker_activity import PhotographyWorkerActivity
    from sqlalchemy import select

    return (await _query(
        select(PhotographyWorkerActivity.last_heartbeat_at).where(PhotographyWorkerActivity.worker_id == worker_id)
    ))[0][0]


# --------------------------------------------------------------------------- Session Manager, as a client


@dataclass
class Response:
    status: int
    body: dict

    @property
    def data(self) -> dict:
        return self.body.get("data") or {}

    @property
    def code(self) -> str | None:
        error = self.body.get("error")
        return error.split(": ", 1)[0] if isinstance(error, str) else None

    def __repr__(self) -> str:
        return f"HTTP {self.status} {self.body}"


class SessionManager:
    """One Session Manager instance for one photographer: numbers its own requests."""

    def __init__(self, http: httpx.AsyncClient, worker_id: str, instance_id: str = "sm-sim-1"):
        self.http, self.worker_id, self.instance_id, self.sequence = http, worker_id, instance_id, 0

    async def _call(self, method: str, path: str, **kwargs) -> Response:
        response = await self.http.request(method, path, **kwargs)
        try:
            body = response.json()
        except ValueError:
            body = {"raw": response.text}
        return Response(response.status_code, body)

    async def set(self, activity, *, take_over=False, intent="set", sequence=None) -> Response:
        if sequence is None:
            self.sequence += 1
            sequence = self.sequence
        body = {
            "instanceId": self.instance_id, "sequence": sequence, "intent": intent,
            "takeOver": take_over, "activity": activity, "sessionRef": "sim-session",
        }
        return await self._call("PUT", f"/photography/workers/{self.worker_id}/activity", json=body)

    async def heartbeat(self, activity) -> Response:
        return await self.set(activity, intent="heartbeat")

    async def get(self) -> Response:
        return await self._call("GET", f"/photography/workers/{self.worker_id}/activity")

    async def complete(self, item: dict, **extra) -> Response:
        return await self._call("POST", "/photography/items/complete", json={"workerId": self.worker_id, "item": item, **extra})

    async def mark(self, item: dict, **extra) -> Response:
        return await self._call(
            "POST", "/photography/items/mark-time-inaccurate", json={"workerId": self.worker_id, "item": item, **extra}
        )

    async def read(self, path: str, **params) -> Response:
        return await self._call("GET", path, params=params)


def photo(entry: dict) -> dict:
    return {"kind": "photography_task", "item": {"sku": entry["sku"]}}


def non_task(seed: Seed, entry: dict | None = None, **extra) -> dict:
    activity = {"kind": "non_task", "pauseReasonId": seed.reason_id, **extra}
    if entry is not None:
        activity["item"] = {"sku": entry["sku"]}
    return activity


# --------------------------------------------------------------------------- checks and scenarios


@dataclass
class Report:
    current: str = ""
    results: list[tuple[str, str, bool, str]] = field(default_factory=list)

    def check(self, label: str, ok: bool, detail: object = "") -> bool:
        self.results.append((self.current, label, bool(ok), "" if ok else str(detail)))
        return bool(ok)


SCENARIOS: dict[str, tuple[str, object]] = {}


def scenario(name: str, reference: str):
    def register(fn):
        SCENARIOS[name] = (reference, fn)
        return fn
    return register


@scenario("discovery", "§3, §5.1–§5.4")
async def _discovery(http, seed: Seed, r: Report, key: str) -> None:
    worker = seed.photographers["discovery"]
    sm = SessionManager(http, worker)
    wrong = await http.get("/photography/workers", headers={"X-API-KEY": "not-the-key"})
    r.check("wrong key → 401 with the fixed body", (wrong.status_code, wrong.json()) == (401, {"ok": False, "error": "Unauthorized."}), wrong.text)
    found = await sm.read("/session-manager/items/search", sku=f"{PREFIX.lower()}-case-")
    items = found.data.get("items", [])
    r.check("search is a case-insensitive prefix", [i["sku"] for i in items] == [seed.items["case-mixed"]["sku"]], found)
    r.check("search reports how it matched", items and items[0]["match"] == {"field": "sku", "kind": "prefix"}, found)
    workers = await sm.read("/photography/workers")
    r.check("photographers are listed", worker in {w["workerId"] for w in workers.data.get("workers", [])}, workers)
    reasons = await sm.read("/photography/pause-reasons", workerId=worker)
    r.check("the configured pause reason is offered", seed.reason_id in {p["pauseReasonId"] for p in reasons.data.get("pauseReasons", [])}, reasons)
    status = lambda key: sm.read("/photography/items/status", sku=seed.items[key]["sku"])  # noqa: E731
    r.check("status: READY task → addable", (await status("ready")).data.get("photography", {}).get("status") == "addable")
    r.check("status: no task → unavailable", (await status("no-task")).data.get("photography", {}).get("status") == "unavailable")
    opened = (await status("pub-open")).data.get("photography", {})
    r.check("status: open step → open, with its ref", (opened.get("status"), opened.get("photographyRef")) == ("open", seed.items["pub-open"]["steps"][0]), opened)


@scenario("canonical_flow", "§8 intention §8")
async def _canonical(http, seed: Seed, r: Report, key: str) -> None:
    sm = SessionManager(http, seed.photographers["canonical"])
    a, b = seed.items["canon-a"], seed.items["canon-b"]
    started = await sm.set(photo(a), take_over=True)
    r.check("1 open A → started", started.data.get("applied") == "started", started)
    ref_a = started.data.get("activity", {}).get("current", {}).get("photographyRef")
    beat = await sm.heartbeat(photo(a))
    r.check("2 heartbeat → unchanged", beat.data.get("applied") == "unchanged", beat)
    left = await sm.set(None)
    r.check("3 leave A → paused", left.data.get("applied") == "paused", left)
    r.check("3 A's step is paused", (await _step_states(a["task_id"])).get(ref_a) == "paused")
    opened_b = await sm.set(photo(b))
    r.check("4 open B → started", opened_b.data.get("applied") == "started", opened_b)
    back = await sm.set(photo(a))
    r.check("5 back to A → switched", back.data.get("applied") == "switched", back)
    ref_b = opened_b.data.get("activity", {}).get("current", {}).get("photographyRef")
    r.check("5 B paused, A working", ((await _step_states(b["task_id"])).get(ref_b), (await _step_states(a["task_id"])).get(ref_a)) == ("paused", "working"))
    done = await sm.complete({"sku": a["sku"]}, photographyRef=ref_a, markTimeInaccurate=False)
    r.check("6 publish A → completed, task READY", (done.data.get("result"), done.data.get("task")) == ("completed", {"state": "ready"}), done)
    after = await sm.get()
    r.check("6 the activity ended: completed", (after.data.get("activity") or {}).get("ended", {}).get("reason") == "completed", after)
    keep = await sm.set(non_task(seed, a))
    r.check("7 keep working on A → non_task started", keep.data.get("applied") == "started", keep)
    r.check("7 a declaration under the configured reason", (await _open_declaration(sm.worker_id) or (None,))[0] == seed.reason_id)
    again = await sm.complete({"sku": a["sku"]})
    r.check("8 republish A → already_completed", again.data.get("result") == "already_completed", again)
    await sm.set(None)


@scenario("switch_to_published", "§8 published while unpublished")
async def _switch(http, seed: Seed, r: Report, key: str) -> None:
    sm = SessionManager(http, seed.photographers["switch"])
    x, y = seed.items["switch-x"], seed.items["switch-y"]
    started = await sm.set(photo(x), take_over=True)
    ref_x = started.data.get("activity", {}).get("current", {}).get("photographyRef")
    switched = await sm.set(non_task(seed, y))
    r.check("photography X → non_task Y → switched", switched.data.get("applied") == "switched", switched)
    r.check("X's step is paused", (await _step_states(x["task_id"])).get(ref_x) == "paused")
    r.check("Y is described by its identifier", ((await _open_declaration(sm.worker_id)) or (None, ""))[1] == f"photographing {y['article']}")
    await sm.set(None)


@scenario("ready_item", "§9 #2, §7.5")
async def _ready(http, seed: Seed, r: Report, key: str) -> None:
    sm = SessionManager(http, seed.photographers["ready"])
    item = seed.items["ready"]
    started = await sm.set(photo(item), take_over=True)
    r.check("a READY task takes a Photography step → started", started.data.get("applied") == "started", started)
    r.check("the task went back to work", await _task_state(item["task_id"]) == "working")
    done = await sm.complete({"sku": item["sku"]})
    r.check("complete → READY again", (done.data.get("result"), done.data.get("task")) == ("completed", {"state": "ready"}), done)


@scenario("published_with_open_step", "§9 #3, D9, D17, D18")
async def _published(http, seed: Seed, r: Report, key: str) -> None:
    sm = SessionManager(http, seed.photographers["published"])
    item = seed.items["pub-open"]
    step_id = item["steps"][0]
    working = await sm.set(non_task(seed, item), take_over=True)
    r.check("non_task on a published item → started", working.data.get("applied") == "started", working)
    r.check("the open step is left alone", (await _step_states(item["task_id"])).get(step_id) == "pending")
    done = await sm.complete({"sku": item["sku"]}, markTimeInaccurate=True)
    r.check("republish with markTimeInaccurate → completed and marked", (done.data.get("result"), done.data.get("timeMarkedInaccurate")) == ("completed", True), done)
    still = await sm.get()
    r.check("the non_task time keeps running", (still.data.get("activity") or {}).get("current", {}).get("kind") == "non_task", still)
    marked = await sm.mark({"sku": item["sku"]})
    r.check("mark-time-inaccurate afterwards → already_marked", marked.data.get("result") == "already_marked", marked)
    await sm.set(None)


@scenario("retry_after_timeout", "§8 retry, §6.2 ordering")
async def _retry(http, seed: Seed, r: Report, key: str) -> None:
    sm = SessionManager(http, seed.photographers["retry"])
    a, b = seed.items["retry-a"], seed.items["retry-b"]
    await sm.set(photo(a), take_over=True)
    first = await sm.set(photo(b))
    replay = await sm.set(photo(b), sequence=sm.sequence)
    r.check("a re-sent sequence → stale_ignored", replay.data.get("applied") == "stale_ignored", replay)
    r.check("…with B already running", (replay.data.get("activity") or {}).get("current", {}).get("itemId") == b["item_id"], replay)
    r.check("the first attempt had switched", first.data.get("applied") == "switched", first)
    await sm.set(None)


@scenario("second_tablet", "§8 second tablet, §6.6, §9 #8")
async def _tablets(http, seed: Seed, r: Report, key: str) -> None:
    worker = seed.photographers["tablets"]
    one, two = SessionManager(http, worker, "sm-sim-tablet-1"), SessionManager(http, worker, "sm-sim-tablet-2")
    a, b = seed.items["tab-a"], seed.items["tab-b"]
    await one.set(photo(a), take_over=True)
    quiet = await two.set(photo(b))
    r.check("a non-owner set without takeOver → 409 INSTANCE_SUPERSEDED", (quiet.status, quiet.code) == (409, "INSTANCE_SUPERSEDED"), quiet)
    took = await two.set(photo(b), take_over=True)
    r.check("takeOver from the second tablet → switched", took.data.get("applied") == "switched", took)
    stale = await one.heartbeat(photo(a))
    r.check("the first tablet's heartbeat → 409 INSTANCE_SUPERSEDED", (stale.status, stale.code) == (409, "INSTANCE_SUPERSEDED"), stale)
    await two.set(None)


@scenario("no_task_fallback", "§9 #1, D6")
async def _fallback(http, seed: Seed, r: Report, key: str) -> None:
    sm = SessionManager(http, seed.photographers["fallback"])
    item = seed.items["no-task"]
    refused = await sm.set(photo(item), take_over=True)
    r.check("photography_task without a task → 409 NO_PHOTOGRAPHY_TASK", (refused.status, refused.code) == (409, "NO_PHOTOGRAPHY_TASK"), refused)
    fallback = await sm.set(non_task(seed, item))
    r.check("…and the non_task fallback → started", fallback.data.get("applied") == "started", fallback)
    nothing = await sm.complete({"sku": item["sku"]})
    r.check("complete → 409 NO_PHOTOGRAPHY_TASK (nothing to complete)", (nothing.status, nothing.code) == (409, "NO_PHOTOGRAPHY_TASK"), nothing)
    await sm.set(None)


@scenario("historical_steps", "§9 #4")
async def _history(http, seed: Seed, r: Report, key: str) -> None:
    sm = SessionManager(http, seed.photographers["history"])
    item = seed.items["history"]
    started = await sm.set(photo(item), take_over=True)
    ref = (started.data.get("activity") or {}).get("current", {}).get("photographyRef")
    r.check("the open step is used, completed history ignored", ref == item["steps"][1], started)
    await sm.set(None)


@scenario("manager_work_running", "§9 #5")
async def _manager_work(http, seed: Seed, r: Report, key: str) -> None:
    sm = SessionManager(http, seed.photographers["managerwork"])
    other, photo_item = seed.items["mgr-other"], seed.items["mgr-photo"]
    started = await sm.set(photo(photo_item), take_over=True)
    r.check("set while worker-app work runs → started", started.data.get("applied") == "started", started)
    r.check("the worker-app step was auto-paused", (await _step_states(other["task_id"])).get(other["steps"][0]) == "paused")
    await sm.set(None)


@scenario("identifiers", "§4.1, §9 #11")
async def _identifiers(http, seed: Seed, r: Report, key: str) -> None:
    sm = SessionManager(http, seed.photographers["identifiers"])
    item = seed.items["case-mixed"]
    by_article = await sm.set({"kind": "photography_task", "item": {"articleNumber": item["article"]}}, take_over=True)
    r.check("found by articleNumber alone", (by_article.data.get("activity") or {}).get("current", {}).get("itemId") == item["item_id"], by_article)
    lowered = await sm.set({"kind": "photography_task", "item": {"sku": item["sku"].lower()}})
    r.check("a sku differing only in case is the same item → unchanged", lowered.data.get("applied") == "unchanged", lowered)
    conflict = await sm.set({"kind": "photography_task", "item": {"sku": item["sku"], "articleNumber": seed.items["close"]["article"]}})
    r.check("identifiers naming two items → 409 ITEM_REF_CONFLICT", (conflict.status, conflict.code) == (409, "ITEM_REF_CONFLICT"), conflict)
    await sm.set(None)


@scenario("unknown_item", "§9 #12")
async def _unknown(http, seed: Seed, r: Report, key: str) -> None:
    sm = SessionManager(http, seed.photographers["unknown"])
    ghost = {"sku": f"{PREFIX}-GHOST-{uuid4().hex[:6]}"}
    refused = await sm.set({"kind": "photography_task", "item": ghost}, take_over=True)
    r.check("photography_task for an unknown item → 404 ITEM_NOT_FOUND", (refused.status, refused.code) == (404, "ITEM_NOT_FOUND"), refused)
    accepted = await sm.set({"kind": "non_task", "pauseReasonId": seed.reason_id, "item": ghost})
    r.check("non_task for it is accepted → started", accepted.data.get("applied") == "started", accepted)
    r.check("described by the raw reference", ((await _open_declaration(sm.worker_id)) or (None, ""))[1] == f"photographing {ghost['sku']}")
    await sm.set(None)


@scenario("normal_close", "§6.5, §9 #6 (normal close)")
async def _close(http, seed: Seed, r: Report, key: str) -> None:
    sm = SessionManager(http, seed.photographers["close"])
    item = seed.items["close"]
    started = await sm.set(photo(item), take_over=True)
    ref = (started.data.get("activity") or {}).get("current", {}).get("photographyRef")
    closed = await sm.set(None)
    r.check("closing the app → paused", closed.data.get("applied") == "paused", closed)
    state = await sm.get()
    r.check("GET after restart: nothing current, nothing ended", ((state.data.get("activity") or {}).get("current"), (state.data.get("activity") or {}).get("ended")) == (None, None), state)
    r.check("the step is paused", (await _step_states(item["task_id"])).get(ref) == "paused")


@scenario("mark_after_complete", "§7a, D18")
async def _mark(http, seed: Seed, r: Report, key: str) -> None:
    sm = SessionManager(http, seed.photographers["mark"])
    item = seed.items["mark"]
    started = await sm.set(photo(item), take_over=True)
    ref = (started.data.get("activity") or {}).get("current", {}).get("photographyRef")
    await sm.complete({"sku": item["sku"]}, photographyRef=ref)
    marked = await sm.mark({"sku": item["sku"]}, photographyRef=ref)
    r.check("mark after completion → marked", marked.data.get("result") == "marked", marked)
    again = await sm.mark({"sku": item["sku"]}, photographyRef=ref)
    r.check("again → already_marked", again.data.get("result") == "already_marked", again)
    retried = await sm.complete({"sku": item["sku"]}, photographyRef=ref)
    r.check("a complete retry reports the mark", (retried.data.get("result"), retried.data.get("timeMarkedInaccurate")) == ("already_completed", True), retried)


async def _crash(http, seed: Seed, r: Report, with_workers: bool) -> None:
    sm = SessionManager(http, seed.photographers["crash"])
    item = seed.items["crash"]
    started = await sm.set(photo(item), take_over=True)
    ref = (started.data.get("activity") or {}).get("current", {}).get("photographyRef")
    await sm.heartbeat(photo(item))
    last_beat = await _last_heartbeat(sm.worker_id)
    print(f"  crash: the app goes silent; last heartbeat {last_beat.isoformat()}", flush=True)
    if with_workers:
        deadline = time.monotonic() + 330
        state = None
        while time.monotonic() < deadline:
            await asyncio.sleep(15)
            state = await sm.get()
            if (state.data.get("activity") or {}).get("ended"):
                break
        ended = (state.data.get("activity") or {}).get("ended") if state else None
        r.check("the sweeper ended it: connection_lost", (ended or {}).get("reason") == "connection_lost", state)
    else:
        await asyncio.sleep(190)
        beat = await sm.heartbeat(photo(item))
        r.check("the late heartbeat → ended: connection_lost", ((beat.data.get("activity") or {}).get("ended") or {}).get("reason") == "connection_lost", beat)
    records = await _working_records(ref)
    r.check("time is cut at the last heartbeat", records and records[-1][1] == last_beat, records)
    resumed = await sm.set(photo(item))
    r.check("the photographer reopens → resumed", resumed.data.get("applied") == "resumed", resumed)
    await sm.set(None)


# --------------------------------------------------------------------------- main


async def _wait_until_ready(http: httpx.AsyncClient, processes: Processes) -> None:
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        processes.check_alive()
        try:
            if (await http.get("/photography/workers")).status_code == 200:
                return
        except httpx.TransportError:
            pass
        await asyncio.sleep(0.5)
    raise RuntimeError("the server did not become ready within 60 s")


async def _run(args, admin_dsn: str, key: str) -> int:
    print(f"Creating {SIM_DB} and migrating it to head…", flush=True)
    await _recreate_database(admin_dsn)
    log_dir = Path(tempfile.mkdtemp(prefix="sm-simulator-"))
    processes = Processes(log_dir)
    report = Report()
    try:
        _migrate()
        from beyo_manager.models.database import init_db

        await init_db()
        seed = await _seed()
        env = {**os.environ, "SESSION_MANAGER_WORKSPACE_ID": seed.workspace_id}
        port = _free_port()
        processes.start(
            "server",
            [sys.executable, "-m", "uvicorn", "beyo_manager.asgi:app", "--host", "127.0.0.1", "--port", str(port),
             "--log-level", "warning"],
            env,
        )
        if args.with_workers:
            for name in ("recurring_scheduler_runner", "task_router_process", "tasks_worker"):
                # `-m`, as production runs them: started as a file path, the workers folder
                # leads sys.path and its `logging.py` shadows the standard library.
                processes.start(name, [sys.executable, "-m", f"beyo_manager.workers.{name}"], env)
        print(f"Server on 127.0.0.1:{port}; process logs in {log_dir}", flush=True)
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}/api/v1", headers={"X-API-KEY": key}, timeout=30,
        ) as http:
            await _wait_until_ready(http, processes)
            selected = [(n, s) for n, s in SCENARIOS.items() if not args.only or n in args.only]
            for name, (reference, fn) in selected:
                report.current = name
                print(f"- {name} ({reference})", flush=True)
                try:
                    await fn(http, seed, report, key)
                except Exception:
                    report.check("ran to the end", False, traceback.format_exc(limit=3))
            if args.crash:
                report.current = "crash"
                print(f"- crash (§8 crash, §6.5, §9 #6–#7){' with workers' if args.with_workers else ''}", flush=True)
                try:
                    await _crash(http, seed, report, args.with_workers)
                except Exception:
                    report.check("ran to the end", False, traceback.format_exc(limit=3))
    finally:
        processes.stop()
        if not args.keep_db:
            await _drop_database(admin_dsn)

    failed = [row for row in report.results if not row[2]]
    print()
    for scenario_name, label, ok, detail in report.results:
        print(f"  {'PASS' if ok else 'FAIL'}  {scenario_name}: {label}")
        if not ok:
            print(f"        {detail[:600]}")
    print(f"\n{len(report.results) - len(failed)} passed, {len(failed)} failed")
    return 1 if failed else 0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--only", nargs="*", help=f"scenarios to run: {', '.join(SCENARIOS)}")
    parser.add_argument("--crash", action="store_true", help="also run the crash scenario (waits ~3.5 min)")
    parser.add_argument("--with-workers", action="store_true", help="start the scheduler, router and tasks worker")
    parser.add_argument("--keep-db", action="store_true", help=f"keep {SIM_DB} afterwards")
    args = parser.parse_args()
    admin_dsn, key = _configure_environment()
    sys.exit(asyncio.run(_run(args, admin_dsn, key)))


if __name__ == "__main__":
    main()
