# M1 — Lock order (read 2026-12-11)

Paths are relative to `app/beyo_manager/`. This is a read-only inventory done by a delegated agent. **PE-1 was re-verified by the planner** in `services/tasks/analytics/process_step_transition.py::handle_process_step_transition`: `_recompute_step_time_totals` (which writes the step) followed by `select(Task)` (autoflush) runs **before** `reconcile_worker_shift_state` (which locks the shift). The other rows are the agent's reading and are not independently re-checked. Abbreviations:
- **E**: explicit `FOR UPDATE`.
- **I**: implicit row lock from a write.
- **shift**: the open `user_shift_state_records` row.
- **decl**: the open `user_declared_state_records` row.
- **SSR / TS / T**: `step_state_records` / `task_steps` / `tasks`.

## Lock order per existing path

| Path | Order |
|---|---|
| `_step_transition_core._apply_step_transition` | auto-paused SSR, TS → this SSR, TS → T (only on ASSIGNED→WORKING or →READY) → upholstery. No explicit locks. |
| `transition_step_state` (worker app) | Same, then stock-report E → upholstery E. **No shift lock, no step lock.** |
| `add_task_steps` | **T first** (state edge) → new TS/SSR → sibling TS → assignments → stock → upholstery |
| clock-in / clock-out / Connecteam / `toggle_worker_shift` (`_close_open_shift`) | shift E → decl E → SSR+TS+T E (joined `with_for_update`, ordered by `entered_at`) → core. The code states it: "shift row -> declared row". |
| `auto_clock_out_open_shifts` | **All** stale shift rows E in one statement, held for the whole sweep in one transaction |
| `declare_worker_state` | shift E → SSR+TS+T E → decl E → core → reconcile |
| `close_declared_worker_state` | shift E → decl E → reconcile |
| `reconcile_worker_shift_state` | shift E → decl E → shift rows. Re-entrant when the caller already holds them. |
| `process_step_transition` (analytics outbox worker) | **TS I → then shift E** → decl E |
| `_case_created_step_pause` | SSR+TS+T E for every WORKING step on the task (any worker) |
| `delete_task` / `restore_task` | items E → **T E → SSR E** |

## Pre-existing deadlock risks (not caused by the integration; no deadlock retry exists anywhere)

- **PE-1 (verified).** The analytics worker locks a step and then the shift. Clock-out, Connecteam, the midnight job and declare lock the shift and then the steps. A clock-out landing while the worker processes that photographer's last transition can deadlock, and Postgres may kill the *HTTP* side.
- **PE-2.** Delete/restore task locks task → step records. Completing the last step, or clock-out, locks step records → task.
- **PE-3 (inferred).** A case-created pause on a task versus a clock-out of a worker on the same task.
- **Races, not deadlocks:**
  - `maybe_evaluate_task_ready` reads sibling steps without a lock, so two workers finishing the last two steps at once can leave the task not READY.
  - Two concurrent transitions of one step: the loser hits the open-record unique index and returns 500.

## What it means for the integration

**Rule:**

**pwa(U) → shift(U) → decl(U) → U's step rows (`FOR UPDATE`, ordered by `entered_at, client_id`, re-read after locking) → new step / `add_task_steps` → T (implicitly, via the core) → stock / upholstery tails → reconcile last.**

- Lock shift **immediately after** pwa, before any write. `_close_open_declaration`, `reconcile_worker_shift_state` and `clock_in_shift_for_user` must never be the first thing to touch shift.
- Close the old activity before opening the new one.
- Never lock T up front.
- Never lock pwa after shift anywhere: pwa is the outermost lock.
- **Sweeper:**
  - one transaction **per worker**, not one for the whole sweep as `auto_clock_out_open_shifts` does;
  - pwa locked with `SKIP LOCKED`, so it never waits behind a live request.
- **`ctx.user_id` must be the photographer**, never a shared service user. `fetch_open_user_working_record` matches `created_by_id IN {ctx.user_id, credited}`, so a shared actor would auto-pause *other* photographers' work.
- **PE-1 hits the integration even with a correct order.** Session Manager sending "resume P" then quickly "switch P→Q" makes the analytics worker hold TS(P) and want shift(U) while the request holds shift(U) and wants TS(P). The fix belongs in stage 0: lock the shift at the top of `handle_process_step_transition`, before `_recompute_step_time_totals`. That also removes PE-1 for clock-out and Connecteam. A deadlock retry around integration transactions is the fallback.
- The worker app (`transition_step_state`) and the integration are **not** serialized against each other for the same photographer. There is no deadlock (both write the currently WORKING step first), but the existing unique-index race applies. Stage 0's shared entry point should take the step lock, so both paths get it.
