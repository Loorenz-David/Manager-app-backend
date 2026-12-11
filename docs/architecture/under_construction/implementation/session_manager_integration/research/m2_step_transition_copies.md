# M2 — Why the step-transition code exists in three copies (read 2026-12-11)

Paths are relative to `app/beyo_manager/`. Read, not measured; anchors are path + symbol.

## The three copies

| # | Where | Used by | Calls the shared core? |
|---|---|---|---|
| 1 | `services/commands/task_steps/transition_step_state.py::transition_step_state` | The worker app / manager UI single-step endpoint (the hot path) | **No.** Its own inline body. |
| 2 | `services/commands/task_steps/_step_transition_core.py::_apply_step_transition` | `transition_step_state_batch`, `force_task_ready`, `_clock_worker_shift`, `declare_worker_state`, `_case_created_step_pause`, `_pause_task_working_steps` (delete/restore task) | It *is* the core |
| 3 | `services/tasks/task_steps/finalize_pending_step_completion.py::handle_finalize_pending_step_completion` | The delayed "undo window" completion. **Dormant**: the scheduling block in copy #1 is commented out. | No |

## How it happened

- **2026-06-23** (`9cd32fc6`, "batchable state transitions"): batch transitions needed the per-step body. The decision, recorded as "Option B" in both DRIFT NOTEs, was to **extract the body into a core for the new batch command, but leave the single-step endpoint untouched**, so the hot endpoint carried no refactor risk. The two copies were to be "kept in sync by convention".
- Every later per-step change was then applied **by hand to both copies**:
  - system transition reasons (2026-07-31);
  - fabric auto-advance (2026-08-21);
  - synchronous time settlement (2026-09-16);
  - the upholstery history fixes (2026-11-16).
- Copy #3 predates the core, was never fully maintained, and has been dormant since the undo window was disabled.

## What actually differs today

**Per-step body (copy #1 vs copy #2): identical.** The comparison covered:
- auto-pause of the worker's other WORKING step;
- record close and open;
- the inaccurate-time flag;
- `settle_closed_step_time`;
- `closed_at`;
- `maybe_advance_task_to_working`;
- `maybe_evaluate_task_ready`;
- `cascade_step_completion`;
- the upholstery-installation hook;
- the PROCESS_STEP_TRANSITION outbox;
- step-pin recipient resolution.

The convention has held. The only per-step differences are cosmetic:
- Copy #1 never sets `transition_reason` (worker transitions carry none).
- Copy #1 attaches `new_record.pause_reason` for its response serializer.
- Copy #1 calls a no-op stub, `_dispatch_section_side_effects`.

**Command-level work: by design, not drift.** The core leaves these to its caller, because a batch must run them **once per command, after the last write to `Task.state`** (MC-2 S1 placement rule):

| Command-level step | Copy #1 (endpoint) | Batch | `force_task_ready` | Pause-only drivers |
|---|---|---|---|---|
| `mark_step_obligations_acknowledged` on →WORKING | yes | yes | n/a (never starts work) | n/a |
| Step-pin `CREATE_NOTIFICATIONS` | yes | yes (coalesced) | yes | not emitted |
| Task-state-changed notification | yes | yes | yes | n/a |
| `sync_task_stock_assignments` on a task-state change | yes | yes | yes | n/a (a pause never changes task state) |
| `settle_finished_task_upholstery` on a task-state change | yes | yes | yes | n/a |

Every live caller does what it needs. **The earlier finding that "the core lacks three side effects" was true, but it is not a bug.** It means anything new that drives the core (the integration) must also do the command-level work. That is exactly where a fourth hand-written copy would start.

**Real drift: copy #3 only.** The dormant completion handler does **not** call `cascade_step_completion` or the upholstery-installation hook. If the undo window were re-enabled as it stands, completing a step through it would leave downstream steps blocked. It has no live effect today.

## Recommendation: reconcile first (stage 0), so there is one copy

1. **Copy #1 calls the core.** The endpoint becomes: validate → `_apply_step_transition` → command-level work → dispatch. The endpoint's response fields stay as they are:
   - `last_state_record` with `pause_reason`;
   - `was_final_step`;
   - `total_working_seconds`;
   - the notification texts.
2. **Extract the command-level work into one helper** that the endpoint, batch, `force_task_ready` and the integration all call. It covers acknowledgment on →WORKING, step-pin and task-state notifications, and stock sync + fabric settle on a task-state change. It returns events, so each caller dispatches after commit.
3. **Give the integration an in-session entry point.** It validates the transition with `_ALLOWED_TRANSITIONS`, then runs the core plus the helper, without opening its own transaction. The endpoint is its thin wrapper (D15).
4. **Copy #3:** delete it together with the commented-out undo block, or make it call the core. The undo window is the owner's call. Deleting is the honest state, since the feature is off and its copy is already wrong.
5. **Safety net:** 8 test files exercise the single-step endpoint, 4 the batch, 3 the dormant handler. Run them before and after, diff against the 23-ID baseline, and add outcome tests for any endpoint behaviour found unpinned while moving it.

After this, a future change to how a step transition behaves is made in one place and reaches the worker app, the batch board, force-ready, clock-in/out, declared pauses and Session Manager alike.
