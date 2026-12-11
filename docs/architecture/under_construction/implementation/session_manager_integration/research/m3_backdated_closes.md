# M3 — Stopping time at the last heartbeat (backdated closes), 2026-12-11

Paths are relative to `app/beyo_manager/`. A delegated agent read the code and **measured** five scenarios with a throwaway probe on test slot `m3sweep`. The probe was deleted afterwards; the planner confirmed it is gone. The planner re-verified that `close_declared_worker_state` sets its own `now = datetime.now(...)`. T = last heartbeat.

## Verdict: backdate to the last heartbeat, with guards

| Consumer | Verdict | Evidence |
|---|---|---|
| Step-transition core `_apply_step_transition` | **SAFE** | Every domain timestamp comes from the `now` argument. Measured: a step WORKING from T−990 s and paused at T gave records at T and `total_working_seconds` = 990. |
| Step-time settlement `settle_step_time_totals` | **SAFE** | It recomputes from records. The core and the analytics worker both landed on 990. |
| Analytics outbox `handle_process_step_transition` | **SAFE** | It buckets by the record's `entered_at` date. Its own reconcile runs at real now, and is a no-op if the sweeper already reconciled. |
| Daily analytics | **SAFE** | Days are UTC dates (no workspace timezone exists). Backdating shortens a record and never moves it to another day. Measured across midnight: correct split. |
| `close_declared_worker_state` | **NEEDS CHANGE** | It cannot take a past time. It also runs an actor permission check and stamps `closed_by_id = ctx.user_id`. It needs a system-level in-session close: `(session, ws, user_id, exited_at)`, with `closed_by_id = None`. |
| Shift reconcile `reconcile_worker_shift_state` | **UNSAFE as-is** | Measured: reconcile at T while a shift row exists from after T raises a DB check violation. Measured: a declaration closed at T but reconciled at real now leaves the shift showing "in pause" for the extra ~3.5 min, and **clock-out does not heal it** (`reconstruct_shift_middle` reads the projection back as a legacy manual pause). |

## Guards the sweeper needs (stage 5)

1. **Lock order as in M1:** pwa → shift → declared → the open step record `FOR UPDATE`. This matters here too: measured, an unlocked sweeper racing a manual pause failed on the unique index. `remove_task_step` closes a record without opening one, so an unlocked race there would *not* be caught.
2. **Re-check after locking:** the record is still open, step and record are WORKING, the step is not deleted, the record is credited to this photographer, and `entered_at <= T`. Otherwise skip, and only end the pointer.
3. **Clamp:** `close_at = max(T, open record/declaration entered_at, current shift row entered_at)`, so nothing is written before something already recorded. In practice this is T.
4. **Declared path:** close at `close_at` **and reconcile at the same `close_at`**, before any stale-shift closure.
5. **Step path:** reconcile at `close_at` in the sweeper, so the live shift timeline is exact. Pause **before** any stale-shift closure (more accurate across midnight).
6. One transaction per worker; pwa with `SKIP LOCKED` (M1).

Closing at "now" instead would avoid guards 3–4, but credits 3–4 minutes of phantom time per disconnect. Not chosen.

## Findings outside M3 (for the owner / later)

- **Paused time after a disconnect: checked by the planner, not a cost issue.** The `session_connection_lost` PAUSED record stays open until the photographer resumes, like any paused step today (`active_item_changed`, `other_task_priority`). Item cost uses only `total_working_seconds` (`process_item_cost_result`; no pause seconds anywhere in `services/queries/item_economics`), so paused time never reaches item cost. It appears only in the worker stats as pause (`services/queries/worker_stats/`), exactly as a pause made in the worker app does.
- **Latent bug:** `reconstruct_shift_middle` treats declared-state projection rows as legacy manual pauses (its query lacks the `changed_by_id IS NOT NULL` test that `_drop_projections_from`'s `is_legacy_manual` has). Nothing triggers it today, because every writer closes a declaration and its projection at the same instant.
