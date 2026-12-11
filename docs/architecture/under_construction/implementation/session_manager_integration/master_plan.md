# Master plan — Manager × Session Manager integration

```
date:      2026-12-10
status:    PLANNING — research complete, contract v2 PUBLISHED 2026-12-11 (v1 archived, never delivered),
           no code written (intention §13).
intention: planning/intention.md (RATIFIED 2026-12-11) + decision log D1–D18
research:  research/current_architecture_assessment.md (deliverable A; cited below as A1–A7)
contract:  docs/handoff/to_session_manager/SESSION_MANAGER_INTEGRATION_v2_20261211.md (deliverable C;
           cited below as "contract §n")
paths:     relative to app/beyo_manager/ unless they start with app/ or docs/.
```

This file holds deliverables **B** (architecture), **D** (lifecycle), the **scenario resolutions**, **E** (implementation plan) and **F** (open decisions).

> **Governing rule D15: wrap, never reimplement.** The integration translates Session Manager's request into calls to the services Manager already uses. It never writes task, step, step-state-record, declared-state or shift rows itself. Where a service cannot be called inside the integration's transaction as it stands (it opens and commits its own transaction, or dispatches events at the end), its body moves into an in-session function that **both** the existing endpoint and the integration call; the existing endpoint becomes a thin wrapper and its existing tests pin that nothing changed. A second copy of any rule is never acceptable. Services affected: `transition_step_state` (M2), `add_task_steps` (B3 #6), `declare_worker_state` (already split as `_declare_on_open_shift`), `mark_step_time_inaccurate` (D18). A guard test enforces it (E4).

---

## B. Proposed architecture

### B1. Two surfaces, kept apart

| | Item discovery | Photographer activity |
|---|---|---|
| Lifetime | **Transitional.** Deleted when Central Domain supplies items. | **Permanent** |
| Router | `routers/api_v1/session_manager_items.py` → `/api/v1/session-manager/items/search` | `routers/api_v1/photography_activity.py` → `/api/v1/photography/*` |
| Services | `services/queries/session_manager/search_items.py` | `services/commands/photography_activity/` (set activity, complete, sweep) and `services/queries/photography_activity/` (workers, pause reasons, item status, get activity) |
| Item knowledge | Returns Manager's `ItemSummary` | Accepts an `ItemRef` (`itemId` \| `articleNumber` \| `sku`) from **any** supplier (intention §9.3) |

**Coupling rule:** the two surfaces share only the leaf query `resolve_item_ref` (B3). Nothing in `photography_activity` imports from `session_manager`. Deleting discovery is therefore one router, one package and one `register_v1_routers` line. A Central Domain identifier becomes one additive `ItemRef` field, resolved by the same function.

### B2. Reused unchanged (intention §9.2)

| Capability | Where | Used for |
|---|---|---|
| Step transitions, including the one-active-step auto-pause | `_apply_step_transition` (`services/commands/task_steps/_step_transition_core.py`); validation rules as in `transition_step_state` | Start, pause, resume and complete |
| Entering READY | `maybe_evaluate_task_ready` (`services/commands/tasks/_task_state_transitions.py`) | Reached organically through the completing transition |
| Reopening READY | `add_task_steps` → `maybe_reopen_task_to_working` | §7.5 and scenario 1 |
| Assignment | `_assign_worker_to_step_in_session` (`services/commands/task_steps/assign_worker_to_step.py`) | Making the photographer the assignee |
| Non-task time | `declare_worker_state` / `close_declared_worker_state` (`services/commands/users/`) | `non_task` (D1) |
| Implicit clock-in | `clock_in_shift_for_user` (`services/commands/users/_clock_worker_shift.py`), and `reconcile_worker_shift_state` | `non_task` with no shift (D8) |
| Pause-reason eligibility | `assert_pause_reason_eligible` (`services/pause_reasons/eligibility.py`) | Validating Session Manager's configured reason |
| Item resolution | `_resolve_item`, `_latest_primary_task` (`services/queries/item_economics/get_item_costs_by_sku.py`) | Extracted into B3 |
| Image and upholstery serialisation | `_resolve_image_url` / `serialize_image` (`domain/images/serializers.py`); `list_item_upholstery_by_item_id` + `serialize_upholstery` | Discovery payload |
| Synthetic actor context | The Connecteam pattern (`ServiceContext(identity={"user_id", "workspace_id"})`) | Every write acts **as the photographer** |
| Key auth | The pricing verifier shape (`services/infra/pricing_api/auth.py`) | B3 |
| Recurring job | The `AUTO_CLOCK_OUT_OPEN_SHIFTS` wiring (A6) | The heartbeat sweeper |

**Every second of time** is written to the existing `step_state_records` and `user_declared_state_records`, through the existing commands. Analytics, worker timelines, budgets and daily aggregates read them unchanged. No parallel time system is introduced.

### B3. New components

1. **`services/infra/session_manager/auth.py`**
   - `verify_session_manager_request(headers) -> workspace_id` and `refuse_session_manager_auth(cause)`.
   - Copies the pricing verifier: compares bytes with `hmac.compare_digest`, then checks that the workspace exists.
   - Logs `session_manager.auth_refused`, and returns a new `SessionManagerAuthError` (401, "Unauthorized.").
   - Config: `manager_api_key_to_session_manager_app` (`MANAGER_API_KEY_TO_SESSION_MANAGER_APP`) and `session_manager_workspace_id` (`SESSION_MANAGER_WORKSPACE_ID`), both in `config.py` (D4, D13).
2. **`services/queries/items/resolve_item_ref.py`**
   - `resolve_item_ref(session, workspace_id, ref) -> Item | None` applies the precedence and cross-check rules of contract §4.1. It raises `ItemRefConflictError` / `ItemAmbiguousError`.
   - `photography_target_task(session, workspace_id, item_id) -> Task | None` picks the task the integration works on, among the non-terminal, non-deleted tasks holding the item as active PRIMARY:
     1. if any of them has an open Photography step → the newest task **that has one**;
     2. otherwise → the newest of them.
   - **Why not simply the newest task** (the original rule): production 2026-12-11 has 74 items PRIMARY on more than one unfinished task (mostly an old READY task plus a newer one), and where exactly one of those tasks holds the open Photography step, it is the **older** task 21 times and the newer 9 times. "Newest task" would add a second Photography step on the new task while the real one sat open on the old task. Contract v2 §6.3 says "the item's current, unfinished task" and §5.4 "open on the item's task", which this rule satisfies; Session Manager cannot observe the difference except through `photographyRef`, which names the step either way.
   - The pricing query keeps its own `_resolve_item` for now. A follow-up may fold it in, but this project does not refactor a published surface.
3. **`domain/photography/section.py`**
   - `is_photography_section_name(name)` normalises with `strip().lower() == "photography"`, following the upholstery-installation precedent (A2).
   - Resolving the section by name **must find exactly one live section** in the workspace. If it finds none or several, it logs `photography_section.unresolved` at ERROR and the request fails as a **plain 500** (a non-domain exception through `run_service`). Contract v2 tells Session Manager to retry 5xx with the same body, so its calls resume once an operator fixes the section, with no contract code needed. See F-4 R3.
4. **Table `photography_worker_activities`** (model `models/tables/photography/photography_worker_activity.py`, prefix `pwa`). Additive migration.

   | Column | Type | Notes |
   |---|---|---|
   | `workspace_id`, `worker_id` | String(64) FK | **unique (workspace_id, worker_id)**, one row per worker, created on first use |
   | `owner_instance_id` | String(64) null | contract §6.6 |
   | `last_sequence` | BigInteger null | Per-owner monotonic guard |
   | `kind` | String(32) null | `photography_task` \| `non_task`; null means no current activity |
   | `item_id` | String(64) FK null | |
   | `item_ref_snapshot` | JSONB null | What Session Manager sent (support and description) |
   | `step_id` | String(64) FK null | Set for `photography_task` |
   | `declared_record_id` | String(64) FK null | Set for `non_task` |
   | `pause_reason_id` | String(64) FK null | |
   | `session_ref` | String(128) null | |
   | `activated_at`, `last_heartbeat_at` | timestamptz null | |
   | `ended_at`, `ended_reason` | timestamptz / String(32) null | `connection_lost` \| `changed_in_manager` \| `completed` |
   | `updated_at` | timestamptz | |

   - It is a **pointer**, never a time record. If it is lost or wrong, no time is lost; the worst case is one heartbeat answered `ended`.
   - Index: `(workspace_id, last_heartbeat_at) WHERE kind IS NOT NULL`, for the sweeper.
5. **Two `TransitionReasonEnum` members** (`domain/transitions/enums.py`), each with an entry in `labels.py`:
   - `active_item_changed`, "Changed active item": every integration-driven pause (intention §7.4).
   - `session_connection_lost`, "Session connection lost": sweeper pauses.
   - Both are code-owned, so there is **no catalog row**. That honours D1's reasoning: integration *behaviour* must never depend on editable rows. Session Manager never sees or sends these values.
   - The label entries are specified in F-2 (D10). Both icons are uploaded and verified.
6. **`services/commands/task_steps/_add_task_steps_in_session.py`**: an in-session extraction of `add_task_steps`.
   - It returns the created steps plus the post-commit work (sockets, notification enqueue, acknowledgment signals). `add_task_steps` becomes a thin wrapper around it.
   - This is required because today's command dispatches after its own `maybe_begin` block. Run inside the integration's transaction, that would fire before the commit (A2).
7. **Recurring task `PHOTOGRAPHY_ACTIVITY_SWEEP`**, every 60 s (B6).

### B4. The activity reconciler (the heart of the integration)

`services/commands/photography_activity/set_worker_activity.py::set_worker_activity(ctx)` does the following in **one transaction**, run through `run_service`:

```
verify key → workspace                                     (401)
parse body (pydantic, after auth)                          (422 INVALID_REQUEST)
load worker; active WorkspaceMembership; live WorkingSectionMembership in the photography section
                                                           (404 / 422)
ctx' = ServiceContext(identity={user_id: worker, workspace_id: ws})
row = upsert-then-SELECT … FOR UPDATE photography_worker_activities(ws, worker)
ownership + sequence gate (contract §6.6; stale → return state, applied=stale_ignored)
observed = what Manager is actually recording for row's target:
           photography_task → step.state == WORKING with open record credited to worker
           non_task         → declared record still open
if observed diverged from row:                 # changed in Manager, clock-out, deletion, sweeper
     row.end(changed_in_manager)               # pointer only; Manager's own records stand
if intent == heartbeat:
     if row.kind and not diverged: row.last_heartbeat_at = now → unchanged
     else → ended
     return
desired = body.activity
if desired ≡ row target and not diverged: refresh heartbeat → unchanged
release(row target)     # photography_task: WORKING→PAUSED, transition_reason=active_item_changed
                        # non_task: close declared record (exited_at=now, closed_by=worker)
acquire(desired)        # §B5; any DomainError rolls back the whole transaction, release included
row := desired; activated_at = last_heartbeat_at = now; ended_* = null
commit; dispatch post-commit events (step sockets, add_task_steps events, shift realtime)
```

**Lock order:** `photography_worker_activities` row → (inside the reused commands) shift row → declared row. The transition commands take no step locks today (A3). This order must be checked against every other path that takes shift or declared locks; that is mechanism inventory item M1 (E0).

### B5. `acquire()`

**`photography_task`:**
1. `resolve_item_ref` → `photography_target_task`. If there is no task → 409 `NO_PHOTOGRAPHY_TASK` (D6).
2. Photography steps on that task: non-deleted, `is_photography_section_name(working_section_name_snapshot)`. Open = PENDING | WORKING | PAUSED. With several open, take the latest `created_at` and log `photography_activity.multiple_open_steps` (scenario 4).
   - **BLOCKED** steps have no exits; skip them.
3. No open step → `_add_task_steps_in_session(section=photography, worker_id=worker, reason="Photography started from Session Manager")`. A READY task goes back to WORKING (§7.5).
4. `step.assigned_worker_id != worker` → `_assign_worker_to_step_in_session`.
5. Transition PENDING|PAUSED → WORKING through `_apply_step_transition`, credited to the worker. The core's auto-pause handles any *other* non-batch WORKING step (`other_task_priority`, unchanged behaviour). The reconcile it triggers closes any declared state the worker opened in Manager.
   - **Code duplication:** `_apply_step_transition` already runs `maybe_advance_task_to_working`, `maybe_evaluate_task_ready` and `cascade_step_completion` (verified 2026-12-10). It does **not** run three things `transition_step_state` does:
     - `mark_step_obligations_acknowledged`
     - `sync_task_stock_assignments`
     - `settle_finished_task_upholstery`
   - **Settled by D15:** route the transition through an extracted in-session form of `transition_step_state`, which the existing endpoint also calls. Calling the three helpers by hand next to the core is ruled out, since it would be a second copy of the rule. M2 still inventories the exact difference so the extraction is proven behaviour-preserving. The drift note in `transition_step_state.py` already flags this hazard.
6. `applied` = `resumed` (same step was PAUSED), `switched` (something was released), or `started`.

**`non_task`:**
1. Load the reason: PERSONAL, not deleted, `assert_pause_reason_eligible(target_user_ids=[worker], target_working_section_ids={photography section})`. Otherwise → 422 `PAUSE_REASON_INVALID`.
2. Resolve the item if one is given; on a miss, keep the raw ref (scenario 12).
3. No open shift → `clock_in_shift_for_user`, the established clock-in action (D8).
4. Open the declaration through the in-session part of `declare_worker_state` (`_declare_on_open_shift`). The description defaults to `"photographing {articleNumber|sku|raw}"`. It also pauses any WORKING steps with the configured reason, which is the existing declared-state semantics.
5. Shift state derives as IN_PAUSE (accepted in D1).

### B6. Completion and the sweeper

**`complete_photography(ctx)`:**
1. Same auth, worker checks and row lock as B4. The row lock serialises it with a concurrent `set` from the same worker.
2. Resolve the step:
   - `photographyRef` given → it must belong to the item's task and be a photography step; otherwise 409 `PHOTOGRAPHY_REF_MISMATCH`.
   - Otherwise take the open photography step on `photography_target_task`.
   - If none is open: a COMPLETED photography step on the item's latest primary task (any state) → `already_completed`. Else → 409 `NO_PHOTOGRAPHY_TASK`.
3. Transitions by state:
   - COMPLETED → `already_completed`.
   - SKIPPED | CANCELLED | FAILED → 409 `STEP_NOT_OPEN`.
   - WORKING → COMPLETED.
   - PAUSED / PENDING → WORKING then COMPLETED at the same `now` (a zero-length WORKING record). This follows the existing illegal-transition rule instead of bypassing it.
   - The full completion side effects of `transition_step_state` must run. The core covers:
     - `maybe_evaluate_task_ready`
     - `cascade_step_completion`
     - the `PROCESS_STEP_TRANSITION` outbox
     - notifications
   - It does **not** cover:
     - `sync_task_stock_assignments` and `settle_finished_task_upholstery` on a task-state change
     - the upholstery-installation hook (inert for photography)
   - That again means an in-session extraction rather than a reimplementation (M2).
4. `markTimeInaccurate: true` (D18): in the same transaction, mark the step through the in-session form of `mark_step_time_inaccurate` (`services/commands/task_steps/mark_step_time_inaccurate.py`, `_apply_inaccurate_time_flag`), on the step's latest WORKING `StepStateRecord`; a completion from PAUSED/PENDING always leaves at least the zero-length one. Applied on `already_completed` too; idempotent; never cleared. Effect, verified 2026-12-11: `get_working_section_typical_times` drops steps with `recorded_time_marked_wrong`, and the item-cost query's `_is_inaccurate` substitutes the section typical. Both are read-time, so marking later (§7a) corrects them as well. The stored `ItemCostResult` (`process_item_cost_result`) sums raw `total_working_seconds` and ignores the flag, as it does for marks made in Manager's own app; unchanged.
5. If the row targets this step, end the pointer with `completed`.
6. D17: Session Manager now sends `complete` on **every** successful publication, so `NO_PHOTOGRAPHY_TASK` and `already_completed` are routine, not exceptional. Log them at INFO, not WARNING.

**`mark_photography_time_inaccurate(ctx)`** (contract §7a): same auth, worker checks and row lock. Step = `photographyRef`, else the open Photography step on `photography_target_task`, else the most recently closed COMPLETED one on the item's latest primary task. No WORKING record → 409 `NO_RECORDED_TIME`. Already flagged → `already_marked`. Otherwise the in-session mark, as above. Workers may already mark time inaccurate in Manager (`route_mark_step_time_inaccurate` admits WORKER), so this grants no new permission.

**`PHOTOGRAPHY_ACTIVITY_SWEEP`** (recurring, 60 s, `services/tasks/photography_activity/sweep_stale_activities.py`):
- For each row with `kind IS NOT NULL AND last_heartbeat_at < now − 180 s`, lock the row and check what Manager is actually recording:
  - `photography_task`, step still WORKING with its open record credited to the worker and `entered_at ≤ last_heartbeat_at` → PAUSED with `now := last_heartbeat_at` and `transition_reason=session_connection_lost`.
  - `non_task`, declared record still open and `entered_at ≤ last_heartbeat_at` → close it with `exited_at := last_heartbeat_at`.
  - Anything else → pointer only.
- End the pointer with `connection_lost`.
- **Backdating risk (M3):** `settle_closed_step_time`, the daily-analytics worker and `reconcile_worker_shift_state` all receive an explicit `now`. However, a reconcile at "now" after a backdated close may write a shift-state transition in the past relative to rows already written. Stage 5 starts with a measurement (E0) before the code is written.

### B7. Authentication and authorisation (intention §9.6)

- **Who:** Session Manager, by a key of its own (D4). A Scanner or pricing key cannot reach `/photography/*`, and vice versa.
- **What:** the key unlocks only the two new routers. No JWT route accepts it.
- **On whose behalf:** a `workerId` that must be an active workspace member **and** a current Photography-section member. Time therefore cannot be booked to a non-photographer even by a buggy client.
  - The remaining trust is that Session Manager names the logged-in photographer. That is inherent to app-to-app keys and is documented in contract §4.2.
  - Per-photographer tokens would close it; see F-4 R2.

### B8. Central Domain readiness

- **Discovery:** delete B1's left column when Central Domain supplies items.
- **Activity:** add `ItemRef.centralItemId` (additive), resolved through `resolve_item_ref`. Manager items will need a `central_item_id` column, or the mapping stays article-number based. That is Central Domain's project.
- Nothing in the activity contract assumes the item was discovered in Manager.

---

## D. Lifecycle and state transitions

### D1. Integration pointer (per worker)

```mermaid
stateDiagram-v2
    [*] --> Idle
    Idle --> Task: set photography_task
    Idle --> NonTask: set non_task
    Task --> Task: set photography_task (other item) / switched
    Task --> NonTask: set non_task / switched
    NonTask --> Task: set photography_task / switched
    NonTask --> NonTask: set non_task (other item or reason) / switched
    Task --> Idle: set null / paused
    NonTask --> Idle: set null / paused
    Task --> Idle: complete (this step) / ended=completed
    Task --> Idle: sweeper (3 min) / ended=connection_lost
    NonTask --> Idle: sweeper (3 min) / ended=connection_lost
    Task --> Idle: heartbeat observes divergence / ended=changed_in_manager
    NonTask --> Idle: heartbeat observes divergence / ended=changed_in_manager
```

`Task` and `NonTask` each map one-to-one onto exactly one open Manager record: the step's WORKING `StepStateRecord`, or the `UserDeclaredStateRecord`.

### D2. Photography step under the integration

| Trigger | Step before | Step after | Record written | Task effect |
|---|---|---|---|---|
| `set photography_task`, first time | PENDING | WORKING | WORKING ssr (credited: worker) | ASSIGNED→WORKING via `maybe_advance_task_to_working` (run by the core) |
| `set` on the same item after leaving | PAUSED | WORKING | WORKING ssr | — |
| `set null` / switch away | WORKING | PAUSED | PAUSED ssr, `transition_reason=active_item_changed` | — |
| Sweeper | WORKING | PAUSED | PAUSED ssr, `session_connection_lost`, `entered_at = last_heartbeat_at` | — |
| `complete` | WORKING | COMPLETED | COMPLETED ssr | `maybe_evaluate_task_ready` → READY if it was the last open step |
| `complete` | PAUSED / PENDING | WORKING → COMPLETED (same instant) | zero-length WORKING ssr + COMPLETED ssr | as above |
| Manager UI pauses or completes, clock-out, task deleted | any | as the UI did | the UI's own record | next heartbeat → `ended=changed_in_manager` |

### D3. Reassigning a READY item (intention §7.5)

```
Task READY (all steps terminal; photography absent, skipped, or done under the old flow)
  └─ set photography_task(item)
       └─ _add_task_steps_in_session(photography, worker)
            ├─ new step PENDING, assigned to worker; acknowledgments (actor pre-acked); notifications
            └─ maybe_reopen_task_to_working: READY → WORKING, completed_at := null
       └─ step PENDING → WORKING
  … photography …
  └─ complete
       └─ step → COMPLETED → maybe_evaluate_task_ready → READY, completed_at := now
            └─ reconcile_task_side_effects (idempotent) + PROCESS_ITEM_COST_RESULT
```

The item returns to ready **only** through `maybe_evaluate_task_ready`, the sole sanctioned entry. Nothing in the integration writes `task.state`.

### D4. First publication vs published-item activity

Session Manager decides (D2, D5). Manager's view:

```
unpublished (SM's knowledge) ── set photography_task ──► Photography step time
first successful publication ── complete ──────────────► step COMPLETED (+ task rules)
published / republished ─────── set non_task ──────────► declared-state time, no task touched
failed publication ──────────── (nothing sent) ─────────► step stays as it was
```

### D5. Interrupted communication

```
heartbeat every 60 s ──► last_heartbeat_at
no call for 180 s ──► sweeper: close the record at last_heartbeat_at; pointer ended=connection_lost
client returns:
   heartbeat ──► applied=ended (connection_lost) ──► client sends set ──► started / resumed
   set (takeOver=false, owner) ──► started / resumed
   set from another instance ──► needs takeOver (contract §6.6)
retry of an applied set ──► same sequence ──► stale_ignored + authoritative state
```

---

## Scenario resolutions (intention §11)

"Existing" is what happens today without the integration. **Decision?** marks what still needs the owner.

| # | Scenario | Existing | Proposed | Decision? |
|---|---|---|---|---|
| 1 | Unpublished item, no Photography task | The photographer must ask a manager to add a step, or works off-task | Unfinished task (READY or still in restoration) → add a Photography step (B5). No task, or a terminal one → 409 `NO_PHOTOGRAPHY_TASK`, and Session Manager falls back to `non_task`. | Settled: D6, D11 |
| 2 | Unpublished item marked ready | READY tasks accept work only through `add_task_steps` from the UI | D3: automatic add-step, reopen, complete, READY again | Settled (§7.5 + codebase) |
| 3 | Published item with an incomplete Photography task | n/a | Session Manager sends `non_task` because the item is published. The step stays open; the photographer handles it in Manager's worker app. | Settled: D9 |
| 4 | Several historical Photography assignments | Several photography steps per task are legal (reassignment) | Use the open one, the latest if several. Completed or skipped history is ignored. Log multiples. | Settled (codebase) |
| 5 | Session opened while another activity runs | One-active-step auto-pause for task work; a declared state closes on WORKING | Integration activity: atomic switch. Manager-UI task work: existing auto-pause. Manager-declared pause: existing close. Batch steps keep running (existing rule). | Settled (codebase) |
| 6 | Session Manager closed without pausing | Time runs until clock-out or the next action | Normal close → `set null`. Crash → sweeper at 3 min, backdated. | Settled: D7 |
| 7 | Network loss | n/a | As in 6. No offline replay; server time only. | Settled: D7 + contract §6.5 |
| 8 | Several Session Manager instances | n/a | Single owner per worker; `takeOver` on a user action; others get 409 `INSTANCE_SUPERSEDED` | Settled (proposal); see **F-4 R1** |
| 9 | Publication succeeded, `complete` failed | n/a | Session Manager's durable outbox plus state-idempotent `complete` (`already_completed`); `photographyRef` pins the step | Settled (contract §7) |
| 10 | Unpublished, then published again | n/a | Not a first publication, so no `complete`; `non_task` | Settled: D2 |
| 11 | Found through Shopify or Central Domain | n/a | `ItemRef` with `articleNumber` (= Shopify barcode) and `sku`; Central Domain id later, additive | Settled (B8) |
| 12 | Item not matched in Manager | n/a | `photography_task` → 404 `ITEM_NOT_FOUND`. `non_task` is accepted unlinked, with the raw ref in the description. | Settled (proposal) |

---

## E. Implementation plan

### E0. Before any code: mechanism inventory

Under this repo's pipeline, only a RATIFIED intention enters implementation planning. These three mechanisms carry the silent-failure risk and need contract-grade definitions first:
- **M1, lock order:** pointer row → shift row → declared row, against every other path that locks shift or declared rows: clock-out, the auto clock-out job, the Connecteam handlers, declare and close.
- **M2, transition side work:** exactly which side effects `transition_step_state` runs that `_apply_step_transition` does not, on →WORKING and →COMPLETED. Decide between extracting an in-session `transition_step_state` and calling the helpers. The deliberate recommendation is to **extract**; do not add a third copy.
- **M3, backdated closes:** measure what `reconcile_worker_shift_state`, `settle_closed_step_time` and `process_step_transition` do with an `exited_at` in the past, before the sweeper exists.

**Results (2026-12-11):**
- **M1:** `research/m1_lock_order.md`. Rule: pwa → shift → declared → step rows → task. One pre-existing deadlock (PE-1, verified) is in the analytics worker and is fixed in stage 0.
- **M2:** `research/m2_step_transition_copies.md`. The per-step bodies are identical; the "missing" side effects are command-level by design; the dormant undo-completion copy has really drifted. Decision pending with the owner: stage 0 reconciles to one copy.
- **M3:** `research/m3_backdated_closes.md`. Backdate with guards; the declared close needs a system-level in-session form that reconciles at the close time.

### E1. Stages

| Stage | Content | DB | Depends on | Independently testable result |
|---|---|---|---|---|
| **0** | **DONE 2026-12-11, commit `420ab4df`.** M2 reconciliation: `transition_step_state` is a thin wrapper over the new `transition_step_state_in_session` (`services/commands/task_steps/transition_step_state.py`), which runs the shared core plus the single-step command-level work and returns its events; the integration calls it. The dormant undo-after-complete feature was removed (handler, `DELETE …/pending-completion` route, cancel command; enum members kept as retired, since prod holds no rows). PE-1 fixed: `handle_process_step_transition` locks the credited worker's shift first. Tests: 7 new (endpoint inaccurate-flag, in-session contract, PE-1 referee test; both mutation-checked), full suite 27 failed / 4756 passed = the 27-ID HEAD baseline, no new failures. **Not in stage 0** (moved to its consumer): the system-level declared close (stage 3/5, M3); an explicit step lock in the endpoint (it would invert the SSR→TS order clock-out uses; the integration locks in M1 order itself). | none | — | One step-transition implementation |
| **1** | **DONE 2026-12-11 (uncommitted at time of writing).** Tests: 33 service-level integration tests (`tests/integration/services/queries/photography_activity/test_session_manager_read_endpoints.py`) + 10 router unit tests (`tests/unit/routers/api_v1/test_session_manager_routers.py`); 12 mutants armed and killed (auth compare, kind rank, truncation, target-task preference, ambiguity, section eligibility, workers' active/removed filters). One mutant is equivalent by design: dropping the `%`/`_` LIKE escape is unobservable because `_match_kind` re-checks the prefix in Python; the escape stays to keep the fetch small. `is_current_photographer`/`load_photographer` are written but first consumed (and tested) in stage 2. Full suite 27 failed / 4799 passed = the 27-ID HEAD baseline, no new failures. Config + `session_manager/auth.py`; `resolve_item_ref`; `domain/photography/section.py`; discovery search (contract §5.1: prefix `ILIKE 'value%'` on `sku`/`article_number` with `%`/`_` escaped, minimum 3 characters, 10 rows, `truncated`; D14); workers (§5.2); pause reasons (§5.3); item status (§5.4) | none | — | Session Manager can build discovery and configuration screens against prod |
| **2** | **DONE 2026-12-11 (uncommitted at time of writing).** Migration `a6c3e9f1d2b4` + model `PhotographyWorkerActivity` (`pwa`); `ACTIVE_ITEM_CHANGED` / `SESSION_CONNECTION_LOST` with D10 labels; in-session forms `add_task_steps_in_session` and `assign_worker_to_step_in_session`, **kept in the same files** as their commands (the stage 0 precedent, and the write-site registry stays path-stable; re-keyed add_task_steps.py 166→206, 190→230); `set_worker_activity` (`services/commands/photography_activity/`) and `get_worker_activity` for `photography_task` and `null`. Lock order as M1: activity row → shift (`load_open_worker_shift_for_update`) → the worker's WORKING step rows (clock-out's own `_load_open_working_step_rows`) → the reused services. The command opens its transaction **before** the key check, because the check reads the database and a read before `maybe_begin` would autobegin a transaction the block then only joins (no commit). **Owner-confirmed 2026-12-11:** a Photography step another worker is running in Manager is paused on *their* account (`active_item_changed`, "taken over from Session Manager") before the photographer's run starts. **Not done:** the scenario-4 `multiple_open_steps` log line. **Temporary until stage 3:** `non_task` answers 422 `INVALID_REQUEST`. Frontend: checked, no code reads raw `transition_reason`; labels render from the server-resolved objects, so no frontend note. Tests: 37 integration (incl. a referee-session concurrency test: two `set`s for one worker serialise on the row lock) + 5 router + 23 D15 guard; 17 mutants killed (stale gate, ownership, takeOver, heartbeat-never-transitions, divergence, credit check, release reason, release-on-switch, takeover pause, reassignment, unchanged, ended clearing, expiry, 404, row lock, planted direct write). Full suite 27 failed / 4864 passed = the 27-ID baseline. Migration for `photography_worker_activities`; the two `TransitionReasonEnum` members + labels; `_add_task_steps_in_session` extraction (with `add_task_steps` behaviour pinned by its existing tests); M2 extraction; `PUT`/`GET` activity for `photography_task` and `null`, including §7.5 | additive table | 1, M1, M2 | Task time from Session Manager |
| **3** | **DONE 2026-12-11 (uncommitted at time of writing).** `non_task` wraps `declare_worker_state`'s in-session body `_declare_on_open_shift` (which also pauses other task work under the configured reason), `close_declared_worker_state`'s `_close_open_declaration` for leaving it, and `clock_in_shift_for_user` when not clocked in (D8). The accepted reasons are exactly the §5.3 list: `eligible_photography_pause_reasons` is now the one definition both use (422 `PAUSE_REASON_INVALID` otherwise). Unmatched items are accepted unlinked, description `photographing <raw ref>` (scenario 12). A `set` first closes a shift left open past its work day (`close_stale_open_shift`, as every Manager shift command does); heartbeats stay read-only. A reason with `requiresDescription` and neither item nor description → 422 `INVALID_REQUEST`. **Bug found by the stage 2 concurrency test and fixed here:** `ctx.now` is stamped on arrival, so a request that waited behind another for the same worker closed that one's records before they began (check violation, 500). The command re-reads the clock once the row lock is held (`max(ctx.now, wall clock)`); a deterministic test pins it. The same shape exists in `declare_worker_state` (clock read before its shift lock); pre-existing, not changed. The system-level declared close (M3, `closed_by_id = None`) belongs to the sweeper and moves to stage 5. Tests: +24 (60 in the activity file), 11 mutants killed plus the clock re-read. Full suite 27 failed / 4888 passed = baseline. `non_task` through the in-session declare path; implicit clock-in (D8) | none | 2 | Published-item time |
| **4** | **DONE 2026-12-11 (uncommitted at time of writing).** `mark_step_time_inaccurate_in_session` extracted in the same file (the command is a thin wrapper, as stage 0). Shared request plumbing moved to `photography_activity/_request.py` (photographer context, M1-order `lock_worker` with the clock re-read, `end_pointer`); step choice to `_photography_step.py`: `photographyRef` must be a live Photography step on a live task holding the item as active PRIMARY (else 409 `PHOTOGRAPHY_REF_MISMATCH`); without it, the open step (§6.3 rule), else the step that entered COMPLETED last (by its COMPLETED record, not `updated_at`, which a mark moves). Stage 2's owner-confirmed takeover rule (reassign; pause a colleague's run on *their* account) is now one helper, `take_step_for_photographer`, used by both `set` and `complete`. `complete`: PAUSED/PENDING go WORKING→COMPLETED at the same instant through `transition_step_state_in_session`, with `mark_closing_record_inaccurate` for D18; `already_completed` applies a requested mark to the latest WORKING record, `false` never clears; SKIPPED/CANCELLED/FAILED/BLOCKED → 409 `STEP_NOT_OPEN` (reachable only through a ref; without one such a step is not a candidate, so `NO_PHOTOGRAPHY_TASK`). **Decided here, not in the contract:** completing item B while the integration records item A would pause A (one-active-step auto-pause); A is resumed at the same instant, so publishing never stops the time on the next item. A `non_task` declared state survives a `complete` (a zero-length WORKING record does not close it); tested. `mark-time-inaccurate`: 409 `NO_RECORDED_TIME` for a step with no WORKING record; the pointer row is untouched. Tests: 20 integration + 4 router; 19 mutants killed (one, "events never dispatched", first survived because the test's earlier `set` had filled the dispatch list; tightened). Full suite 27 failed / 4916 passed = baseline. `complete` with `markTimeInaccurate`, and `mark-time-inaccurate` (contract §7, §7a); in-session extraction of `mark_step_time_inaccurate` | none | 2 (M2) | Completion on publication, clean time statistics |
| **5** | **DONE 2026-12-11 (uncommitted at time of writing).** One stop, `stop_lost_activity` (`photography_activity/_connection_lost.py`), used by the sweeper **and** by `set` / `complete` whenever they find the pointer past its expiry, so the recorded time never depends on when the sweeper runs (a heartbeat 4 min late gets `ended: connection_lost`, and the gap is not booked). M3 guards as researched: M1 locks; Manager must still record what the pointer names, and the run must have begun by the last heartbeat; cut at `max(last heartbeat, record start, open shift row start)`; reconcile at the cut. Step path: `transition_step_state_in_session` PAUSED with `session_connection_lost`, as the photographer. Declared path: `_close_open_declaration(..., by_system=True)` (new keyword: `closed_by_id = None`, M3's system-level close). **Deviation from B6:** a pointer Manager no longer records ends `changed_in_manager`, not `connection_lost` (contract §6.5: `connection_lost` tells Session Manager to `set` again without asking, which would restart time a manager stopped); a run restarted in Manager after the last heartbeat counts as changed too. Sweeper `services/tasks/photography_activity/sweep_stale_activities.py`: scan, then one transaction per worker with the row taken `SKIP LOCKED`, expiry re-checked under the lock, a failing worker logged and skipped. Wiring: `RecurringSchedulerTypeEnum` / `TaskType.PHOTOGRAPHY_ACTIVITY_SWEEP`, internal task type, `queue:tasks`, tasks-worker handler; migrations `b7d4f0a2c3e5` (enum values) and `c8e5a1b3d4f6` (seeds the scheduler row, every 1 minute). **Volume, for the owner:** each fire writes an `execution_tasks` row; prod holds ~86k rows in total since 2026-06 and nothing prunes them; a 1-minute sweep adds ~525k/year. The cadence only changes how long Manager *shows* a lost activity as running, not the recorded time. Tests: 13 (sweeper, clamp, Manager-changed, restarted-in-Manager, non_task, scan isolation, SKIP LOCKED with a referee session, late heartbeat, late switch across midnight, late complete, wiring incl. the seeded row); 16 mutants killed, one equivalent (reloading the shift after the stop: `close_stale_open_shift` reads the start by user, so the closed row gives the same result; kept for its documented contract). Write-site registry re-keyed (outbound.py 85→86, task_router.py 166/190/209/232 → +1). Full suite 27 failed / 4932 passed = baseline. Sweeper (`RecurringSchedulerTypeEnum`, `TaskType`, task router, tasks worker, handler) | none | 2–4, M3 | Crash and network recovery |
| **6** | **DONE 2026-12-11 (uncommitted at time of writing).** `app/scripts/session_manager_simulator.py` plays Session Manager over HTTP through contract §8's worked flows and §9's scenarios, checking both the answers and what Manager records. Self-contained: its own database (`beyo_sm_simulator`, created, migrated to head, seeded, dropped afterwards unless `--keep-db`), its own server process with its own key and Redis prefix, and with `--with-workers` its own recurring scheduler, task router and tasks worker; refuses a non-localhost `DATABASE_URL`; never touches the dev database (which is 11 migrations behind). 14 scenarios, 55 checks, one photographer each so they cannot interfere; `--crash` adds the §8 crash (3 checks). Runs: 55/55; `--crash` via the late-heartbeat path 58/58; `--crash --with-workers` 58/58, the real chain (scheduler → router → worker) cutting at the last heartbeat 4 min after it, no ERROR in any process log. Shown to fail: with two server faults planted (switch reported as `started`; completion not ending the pointer) it reported exactly the 3 affected checks. **Found, not fixed:** `app/Procfile` starts workers as file paths (`python beyo_manager/workers/x.py`), which puts `beyo_manager/workers/` first on `sys.path`, where `logging.py` shadows the standard library: all three die on import. Production is unaffected (`managerbeyo-deployment/compose.yaml` uses `python -m`). The simulator uses `-m`. Not scripted: §9 #9 and #10 are Session Manager's own outbox and publication logic; the replayed `complete` they lead to is covered. End-to-end harness `app/scripts/session_manager_simulator.py`: scripts every §11 scenario against a local server with a seeded workspace | none | 1–5 | Contract conformance |

Stages 3 and 4 are independent of each other.

### E2. Database

- **One additive table** (B3 #4).
- The `transition_reason` column is already `String(32)`, so the new values fit without a migration.
- No change to existing tables.
- The downgrade drops the table only.

### E3. Backward compatibility and coexistence (intention §10)

- No existing endpoint, payload or table changes. The Shopify product flow, `GET /items/lookup` and the photography form keep working unchanged, so the Shopify-based photography workflow continues during the switch-over.
- The integration's records are ordinary step and declared records, so the existing frontend, timelines, analytics and budgets render them with no change. The two new transition reasons need **frontend label rendering**. The backend already resolves labels server-side through `labels.py`, so the risk is limited to any frontend switch on raw reason values. Check this in stage 2 with a to-frontend note.
- **Historical data is untouched.** Nothing is backfilled.

### E4. Testing strategy

- **Tests first, from the scenario table and contract §6.8 / §7.** Each row becomes input → outcome at the public boundary (the HTTP route): status, `applied`, and the resulting step / declared / task state. No internals are asserted (owner rule 2026-09-19).
- **Discriminating fixtures:**
  - a task with two photography steps (one COMPLETED, one PAUSED);
  - a READY task with no photography step;
  - a case-only SKU twin;
  - a declared state opened in the Manager UI;
  - a batch step running alongside.
- **Concurrency:** two `set`s for one worker in parallel sessions. Exactly one wins the row lock, and the other observes its result. No double WORKING record.
- **Sweeper:** freeze `now` and assert `exited_at == last_heartbeat_at` and the shift timeline (after M3 settles what is right).
- **Mutation checks** for each new guard: the sequence gate, the ownership gate, the heartbeat-never-transitions rule, and `photographyRef` pinning.
- **D15 guard test:** a static test that fails if any module under `services/commands/photography_activity/`, `services/queries/photography_activity/`, `services/queries/session_manager/` or `services/tasks/photography_activity/` assigns to an attribute of, or `session.add`s, a `Task`, `TaskStep`, `StepStateRecord`, `UserDeclaredStateRecord` or shift model. Writes to `photography_worker_activities` are the only ones allowed.
- **Search (D14):** prefix vs substring, case, the 3-character floor, literal `%`/`_`, ordering, `truncated` at 11 matches. The items table is scanned with `ILIKE` and no new index; measure the item count with `prod-db` before stage 1 ships, and add a `lower(...) text_pattern_ops` index only if it is needed.
- **Runner:** `cd app && BEYO_TEST_SLOT=<slot> python3 -m pytest -q`. Diff failure IDs against `docs/architecture/under_construction/implementation/stock_report/handoffs/implementer/2026-09-21_batch_D1_baseline_ids.txt`. Tests are workspace-scoped, with no global counts.
- **Integration:** the E1 stage 6 simulator runs against a local server (`cd app && python run.py`) *with* `recurring-scheduler`, `task-router` and `tasks-worker` running, because the sweeper and the transition outbox need them. Later it runs against Session Manager's staging build, using contract §8 as the script.

### E5. Deployment, migration and rollback

- **Order:** stage 1 can ship before Session Manager writes any code. Session Manager builds discovery first, then activity as stages 2–5 land (contract §10).
- **Env:** set `MANAGER_API_KEY_TO_SESSION_MANAGER_APP` and `SESSION_MANAGER_WORKSPACE_ID` on the web and worker processes.
- **Kill switch:** unset the key → 401 everywhere, and Session Manager degrades (contract §3).
- **Rollback:**
  - Routes are additive; revert the commit.
  - The migration downgrade drops the pointer table. Records already written stay valid, ordinary history.
  - **Never** remove the two `TransitionReasonEnum` members or labels while rows carry them, or timelines lose their labels.
  - Open activities at rollback time are closed by clock-out, or must be paused manually. List them first with a read-only `prod-db` query on the pointer table.
- **Production data checks before stage 2** (read-only `prod-db`):
  - exactly one live section named "photography";
  - how many tasks hold more than one open photography step;
  - how many items are PRIMARY on more than one non-terminal task.

  **Results, 2026-12-11** (one workspace, `ws_01KVX0G0T7Z6NE69YVRVMFAB98`):
  - exactly **one** live section named `photography`, no near-miss names, and **0** photography steps whose name snapshot differs from the live section name → name matching is safe today; F-4 R3 stays optional.
  - **0** tasks with more than one open Photography step.
  - Photography steps by state: 1131 completed, 280 pending, 2 skipped, **0 working or paused**: photographers do not run Photography time in Manager today.
  - **74** items PRIMARY on more than one unfinished task (tasks from 2026-06-24 to 2026-12-09; 31 of them READY+READY). This changed the task-selection rule; see B3 #2.
  - **1566** items, all live → the prefix search (D14) needs no new index.

### E6. Eventually obsolete (identify, do not remove)

See A7. Removal is a separate project, once Session Manager owns product creation in production.

---

## F. Open decisions

### F-1. Already established (no action)

| Source | Decision |
|---|---|
| Intention §3 | Manager keeps tasks, sections and time; Session Manager owns product creation; discovery is transitional |
| Intention §7.4 | One standardised reason for integration pauses, translated by Manager (B3 #5) |
| Intention §7.5 | Ready, unpublished items become photographable through Manager-internal reassignment (D3) |
| Intention §9.3 | Activity is supplier-independent (`ItemRef`) |
| D1 | Non-task = declared state under a reason **configured in Session Manager** |
| D2 | Manager does not know about publication |
| D3 | `workerId` = Manager user `client_id` |
| D4 | Dedicated key, same header |
| D5 | Session Manager declares `photography_task` / `non_task` |
| D6 | No usable task → 409; Session Manager falls back |
| D7 | 60 s heartbeat, 3 min expiry, backdated |

### F-2. Owner answers (second round, 2026-12-10)

| # | Question | Answer | Logged as |
|---|---|---|---|
| 1 | `non_task` with no open shift | **Clock in implicitly, through the established action.** Owner's principle: *"the external API is just the front layer that allows Session Manager to communicate with the already established actions of the Manager app."* So `clock_in_shift_for_user`; no new clock-in logic and no `SHIFT_NOT_OPEN` code. | D8 |
| 2 | Scenario 3, a published item with an open Photography step | **`non_task`. The step is left alone.** *"For those cases the photographer still has the worker app to use."* The photographer handles the stale step in Manager's worker app, not through the integration. | D9 |
| 3 | Labels and icons for the new transition reasons | **The planner defines the labels (below). The owner uploads the icons later.** | D10 |
| 4 | Add a Photography step to a non-READY task that has none | **Yes.** *"That plays the role workers have for reassigning tasks."* The integration does what a worker does in the app when they reassign a task to a section. | D11 |
| 5 | Acknowledgments and notifications when the integration adds the step | **Yes, keep the existing behaviour.** | D12 |
| 6 | `SESSION_MANAGER_WORKSPACE_ID` | **(a) A new, separate variable**, set to the same value as Scanner's today. See F-2a for the reasoning. | D13 |

**D10, the label entries.** These go in `domain/transitions/labels.py::_TRANSITION_REASONS`. The shape follows `other_task_priority`; there is no catalog row behind them, so the slug is the member's own value, as `forced_ready` and `task_deleted` do.

| Member (stored value) | `name` | `pause_type` | `slug` | `requires_description` | `image_url` |
|---|---|---|---|---|---|
| `active_item_changed` | "Changed active item" | `blocker` (parity with `other_task_priority`, the auto-pause it generalises) | `active_item_changed` | `false` | `f"{_IMAGE_BASE}/changed-active-item.webp"` |
| `session_connection_lost` | "Session connection lost" | `blocker` | `session_connection_lost` | `false` | `f"{_IMAGE_BASE}/session-connection-lost.webp"` |

**Icons: uploaded by the owner and verified on 2026-12-10** (both return HTTP 200, `image/webp`). They are in the same folder as the existing pause icons, so `_IMAGE_BASE` resolves them:
- `https://test-bootstrap-local.s3.eu-north-1.amazonaws.com/images/ws_workspace_test/pause_reasons/changed-active-item.webp`
- `https://test-bootstrap-local.s3.eu-north-1.amazonaws.com/images/ws_workspace_test/pause_reasons/session-connection-lost.webp`

The file name for `active_item_changed` is **`changed-active-item.webp`** (owner's spelling), which is not the member's value reversed. Copy it exactly.

The descriptions on these records carry the instance:
- `"switched to {articleNumber|sku}"`, or `"left session"` when `activity: null`.
- `"no heartbeat since {last_heartbeat_at}"`.

This follows the `"started working with {article_number}"` precedent.

### F-2a. The workspace setting (settled: option a, D13)

A key-authenticated request has no logged-in user, so nothing in it says which Manager **workspace** it belongs to. The existing integrations solve this with one env variable that names the workspace:
- Scanner and the pricing app both read `LOCATION_TRACKER_WEBHOOK_WORKSPACE_ID` (A6).
- Production has one workspace, so in practice that value is the shop's workspace.

The question is purely about configuration:
- **(a) A new variable `SESSION_MANAGER_WORKSPACE_ID`**, set to the same value today. **Recommended.** It costs one extra env line, and Session Manager stays configurable on its own (for example, pointed at a test workspace) without touching Scanner.
- **(b) Reuse `LOCATION_TRACKER_WEBHOOK_WORKSPACE_ID`.** No new setting, but a variable named after Scanner would silently decide Session Manager's workspace too.

**Owner chose (a).** Set `SESSION_MANAGER_WORKSPACE_ID` alongside the key on the web and worker processes (E5). The choice is invisible to Session Manager; the contract does not change.

### F-3. Resolved from the codebase

| Question | Answer | Evidence |
|---|---|---|
| Can a search return several items? | Yes, up to 2 (case twin, or SKU/article cross-match) | A1 |
| Stable identifier? | `items.client_id` | A1 |
| Item type vs category? | Only category exists; it is exposed as `itemType` with `majorCategory` | A1 |
| Does a "change of item" pause reason exist? | Only as the system reason `other_task_priority` (auto-pause); new code-owned member | A5 |
| Must a pause carry a reason? | Not in the backend | A5 |
| How does a READY task take new work? | `add_task_steps` → `maybe_reopen_task_to_working` | A2 |
| Overlap prevention? | One-active-step rule, plus the per-worker row lock for the integration | A3, B4 |
| Separate endpoints or a unified interface? | Unified declarative `PUT` (intention §6 asked) | B4 |

### F-4. Recommendations beyond the intention

- **R1.** Show "continued on another device" in Session Manager, and consider a per-worker activity panel in the Manager UI that reads `GET /photography/workers/{id}/activity`. Managers would then see integration-driven time live. It is optional.
- **R2.** Per-photographer authentication would remove the last trust gap in B7: Session Manager exchanging a photographer's Manager login, or a clock-in code, for a scoped token. That is a larger change; revisit it when Central Domain introduces shared identity.
- **R3.** Give working sections a stable `kind` (for example `photography`), so the integration and the upholstery-installation hook stop keying on names. It is a small migration and needs the owner's say. Until then, B3 #3 refuses loudly when the section cannot be resolved.
- **R4.** Fold the pricing API's `_resolve_item` into `resolve_item_ref` after this ships, so there is one resolver for every key-authenticated caller.
- **R5.** Commit to the **reverse** information flow later, if wanted. A `GET /photography/queue` listing items whose task is waiting on Photography would let Session Manager offer "next item to shoot". The intention does not ask for it.
