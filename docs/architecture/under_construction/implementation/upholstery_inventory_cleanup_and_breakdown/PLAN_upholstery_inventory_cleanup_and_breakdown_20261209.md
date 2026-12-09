# PLAN_upholstery_inventory_cleanup_and_breakdown_20261209

## Metadata

- Plan ID: `PLAN_upholstery_inventory_cleanup_and_breakdown_20261209`
- Status: `implemented` (2026-12-09). D1–D4 owner-approved; D5–D8 taken as recommended while the owner was away (owner asked to finish, commit and release).
- Created at (UTC): `2026-12-09`
- Related: `settle_finished_task_upholstery` (PRE-ORDER 29 fix), `_upholstery_installation_side_effect` (2026-08-21 bridge), the inventory history ledger
- Repos touched: backend (`backend/app`) and frontend (`managers-app`)

## Why

On 2026-12-09 a prod investigation (Lillehammer 5/5 Cedar: 16 m stored, 16 m in need, "Out of stock") found the following:

- 88 requirements are still `available` on finished tasks. They hold 2,451.75 m across 39 fabrics.
- Fabric is consumed only when an **"upholstery installation"** step transitions. This covers two kinds of case:
  - Fabric used before the bridge existed (installed before 2026-08-21).
  - Fabric used in other sections, such as weaving (Danish Cord), or on tasks without an installation step. This leak is still live.
- Effects:
  - `stored` was never decremented.
  - `in_need` stays inflated forever.
  - `total_used` misses the consumption.
  - The "Out of stock" badge is wrong.

The owner will recount every fabric by hand (`stored_set`). This plan makes the counts hold and makes the screen readable.

## Owner decisions

- [x] **D1:** closing the leak at task finish is approved (2026-12-09).
- [x] **D2:** the one-time cleanup script is approved (2026-12-09).
- [x] **D3:** people do the recount by hand with the existing "set stored" action. No count feature is built.
- [x] **D4:** no drift alert for now.
- [x] **D5** (default, not yet confirmed): leftovers on READY/RESOLVED tasks are **completed** (counted as used), not released. This was recommended; please confirm.
- [x] **D6** (default, not yet confirmed): weaving and other non-installation sections are consumed **when the task finishes**, not at their own step. No new per-section rule.
- [x] **D7** (default, not yet confirmed): the Stored card keeps tap = edit (the count). Only Ordered / In need / In use / Total used open a list page.
- [x] **D8** (default, not yet confirmed): the Ordered pill lists the **open orders** for this fabric (the existing order cards / order detail), not items.

## Phase 1: settle on finish (backend)

Extend `services/commands/items/settle_finished_task_upholstery.py`:

| Task ends | `needs_ordering` / `ordered` | `available` | `in_use` |
|---|---|---|---|
| READY / RESOLVED | cancel (as today) | **complete**: `complete_available_direct` | **complete**: `finish_in_use` |
| CANCELLED / FAILED | cancel (as today) | **cancel**: need released | **cancel**: rolled back to stored |

- The cancel column is the existing `cancel_requirements_in_session`, which already handles `available` and `in_use`.
- The "item is still on another unfinished task" guard is unchanged, so a shared item keeps its demand.
- **Never block a finish.** `complete_available_direct` gets a keyword `allow_short_stock: bool = False`.
  - When it is true and `stored < quantity`, stored becomes 0.
  - The row is written with `anomaly = "stored_clamped_at_zero"`.
  - Settle passes `True`. Every other caller keeps the current raise.
- Trigger: `task_finished`, an existing string value, so there is no migration.
- Events are emitted for completed requirements too (`item:upholstery-requirement-state-changed`, new_state `completed`).
- Update the module docstring: the "available/in_use deliberately not touched" rule is reversed, and the reason recorded.
- The line-anchored write-site registry test will shift. Rebase it.

## Phase 2: one-time cleanup script (backend)

- Extend `scripts/backfill/settle_finished_task_upholstery.py` to use the Phase 1 rules over **all** finished tasks that still have open requirements.
  - Trigger: `maintenance_script`.
  - Note: `drift cleanup 2026-12`.
- The default is a dry run that rolls back. It prints one row per fabric: name, count of requirements, meters completed/cancelled, stored before → after, and clamped yes/no.
- `--execute` commits.
- Ordering for the owner: **run it before the recount**, so it decrements stored first and the count then sets the truth. If a fabric is counted first, its stored will drop below the count again when the script decrements it.
- The agent's prod-db is read-only, so the owner runs it.

## Phase 3: pill pages (frontend)

- Each pill (Ordered, In need, In use, Total used) becomes a button that opens a new slide surface, `upholstery-inventory-bucket-slide`, with props `{ inventoryId, upholsteryId, bucket, title }`.
- Data:
  - The item buckets reuse `GET /api/v1/upholstery-orders/items?upholstery_ids=<id>&requirement_states=…`, the same `OrderingItemCard` rows as the ordering screens, with tap → task.
  - **In need** uses `available,needs_ordering,ordered`, and each card shows its state.
  - **In use** uses `in_use`.
  - **Total used** uses `completed`.
  - **Ordered** reuses `GET /api/v1/upholstery-orders?upholstery_ids=…&states=ordered,partially_received` with the existing `OrderCard`; tap → existing order detail (D8).
- The header shows the bucket's total, the same number as the pill, so the list is visibly "what makes up this sum".
- If the endpoint's card has no per-item requirement amount, add `requirement_amount_meters` to the row serializer (small backend change).

## Phase 4: simple history (frontend)

There is one line per event and no delta chips. The pool/"resolved/still waiting" text is removed, and child requirement rows are hidden: the task link moves onto the parent line.

| Ledger movement | Line |
|---|---|
| `need_added` | **Needed** 2.5 m · #179 |
| `order_placed` | **Ordered** 2.5 m |
| `order_received` | **Received** 2.5 m |
| `reserved_for_use` | **In use** 2.5 m · #1214 |
| `use_finished` / `used_direct` | **Used** 2.5 m · #1214 |
| `stored_set` | **Counted** 12.5 m |
| `need_adjusted` (negative) / cancel | **Released** 2.5 m · #… |
| `use_rolled_back` | **Returned to stock** 2.5 m |
| `surplus_added` | **Surplus added** 1 m |
| `order_amount_changed` | **Order changed** +/−x m |
| `opening_balance` | **History starts**: 11.5 m stored |
| `allocation_run`, `requirement_state_changed`, `inventory_created` | hidden |

- Second line: `Betty · 9 Dec 11:43`.
- On the right of each line: the stored value after the event (e.g. `16 m`), so the stored history can be read top to bottom.
- An anomaly or chain break shows a small warning dot with the existing text on tap. The drift banner stays.

## Phase 5: pill design (frontend)

- Remove the `bg-muted/50` grey.
- Pills become white cards (`bg-card`) with a hairline ring (`ring-1 ring-border`), a small label, a large value and a chevron, plus a pressed state.
- The Stored card uses the same style, larger, with its pencil.
- Clamped history badge: add an `ANOMALY_LABELS` entry for `stored_clamped_at_zero`.

## Acceptance

- A READY task with an `available` requirement → requirement `completed`, stored −q (or clamped to 0 with anomaly), in_need −q, total_used +q, one ledger row with trigger `task_finished`.
- A CANCELLED task with `in_use` → requirement `failed`, in_use −q, stored +q.
- A finish never fails because of stock.
- The script dry-run on prod lists ~88 requirements / 39 fabrics and writes nothing.
- Each pill page's total equals the pill value, after cleanup.
- The history of Lillehammer reads as plain lines with stored-after values matching 11.5 → … → 16.
- Backend: the existing settle tests are extended, plus the write-site registry test. Frontend: vitest for the history mapping table and the bucket→states mapping.

## As built (deviations from the text above)

- The In need / In use / Total used pages use a new per-requirement endpoint, `GET /api/v1/upholstery-inventories/{id}/requirements?states=…`. It returns one row per requirement, with the item and its current task, plus `total_count` and `total_meters`.
  - The plan said to reuse `GET /upholstery-orders/items`. That endpoint is per task: an item on two tasks showed twice, and the rows didn't add up to the pill.
- `GET /api/v1/upholstery-orders` takes `upholstery_inventory_ids`, which the Ordered pill uses.
- History lines show "Stock N m" on the right (the stored value after the event). The task concerned comes from the row, or from its requirement-state children for order rows.
