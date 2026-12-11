# A. Current architecture assessment — Session Manager integration

```
date:     2026-12-10
scope:    Manager backend as it stands at main 2c744aa8. Read-only research.
paths:    relative to app/beyo_manager/ unless they start with app/ or docs/.
anchors:  file + symbol. Line numbers are left out on purpose (see .archgraph/agent-operating-policy.md).
```

This is what exists today, and what in it helps or gets in the way. The design is in `../master_plan.md`.

---

## A1. Items — identity, classification, upholstery, images

### Model
`models/tables/items/item.py` — `Item`, table `items`, prefix `itm`.

| Field | What it is | Integration relevance |
|---|---|---|
| `client_id` | `itm_<ULID>`, from `IdentityMixin` (`models/base/identity.py`) | **The only stable identifier.** There is no integer id. |
| `sku` | String(128), nullable | Partial unique index `uix_items_workspace_sku` on `(workspace_id, sku) WHERE sku IS NOT NULL AND is_deleted = false` |
| `article_number` | String(128), nullable | Same shape: `uix_items_workspace_article_number`. The value comes from the purchase app and is sent to Shopify as the variant **barcode** (`domain/shopify/product_sync_payloads.py`). |
| `item_category_id` + `item_category_snapshot`, `item_major_category_snapshot` | Category FK plus name snapshots | The nearest thing to an "item type" |
| `can_have_upholstery` | bool | `false` means explicitly no upholstery, which is different from "not assigned yet" |
| `state` (`ItemStateEnum`) | PENDING / STALLED / FIXING / READY | **Dead.** It is set to PENDING at creation (`services/commands/items/_create_item_in_session.py`, `find_or_create_item.py`) and never moved. "Ready" is a task concept (A2). |
| `properties` JSONB | Externally owned attribute snapshot | Not needed by Session Manager (intention §4). |

**Where uniqueness breaks down:**
- Both identifiers are nullable.
- Soft-deleted rows may reuse a value.
- The indexes are **case-sensitive**, and the input is only `.strip()`-ed (`services/commands/items/requests/__init__.py`).
- Production has at least one SKU pair that differs only by case. `_resolve_item` in `services/queries/item_economics/get_item_costs_by_sku.py` handles that: exact match, then a *unique* case-insensitive match, otherwise 409 `ITEM_SKU_AMBIGUOUS`. **Reuse that resolver.**

So an exact search on live items returns at most 1 row. A case-insensitive search can return 2, and "sku = X OR article_number = X" can match two different items.

### Item ↔ task
`task_items` (`models/tables/tasks/task_item.py`) is many-to-many:
- `role` is PRIMARY or RELATED, and `removed_at` marks soft removal.
- A task has at most one active PRIMARY item (`uix_task_items_primary_active`).
- **Nothing stops one item from being the primary on several tasks.** Existing code picks the latest active primary link: `_latest_primary_task` (same file as `_resolve_item`).

### Item type and category
- There is **no "item type" concept.** `domain/stock_report/serializers.py` says so outright ("ahead of the Item Domain migration").
- `item_categories` (`models/tables/items/item_category.py`, prefix `itc`) has `name` (unique per workspace), `image_url` and `major_category` (`ItemMajorCategoryEnum` in `domain/items/enums.py`: `wood`, `seat`).
- Shopify's `productType` is filled from the category name today.
- **Normalisation:** none exists, and none is needed for this integration. Session Manager gets the category (id + name) and the major category. The contract calls it `itemType` and documents it as Manager's category until Central Domain defines types. No separate "category" field is necessary.

### Upholstery
- `item_upholsteries` (`models/tables/items/item_upholstery.py`, prefix `iup`):
  - `item_id`, nullable `upholstery_id` → catalog, snapshot `name` / `code`, `amount_meters`, `source` (`ItemUpholsterySourceEnum`: `internal`, `customer`).
  - One current row per item is the intent, but the enforcing unique index was **dropped** (migration `a7b8c9d0e1f2_remove_item_upholstery_uniqueness`). Readers must tolerate several rows.
- Catalog: `upholsteries` (`models/tables/upholstery/upholstery.py`: `name`, `code`, `image_url`, `page_link`).
- Read path to reuse: `list_item_upholstery_by_item_id` (`services/queries/items/items.py`) plus `serialize_upholstery` (`domain/tasks/serializers.py`), which prefers the snapshot and falls back to the catalog.

### Images
- `images` (`models/tables/images/image.py`) plus the polymorphic `image_links` (`entity_type`, `entity_client_id`, `display_order`). Entity types are listed in `domain/images/enums.py`. There is **no TASK type**; task screens show the primary item's images.
- `images.image_url` holds a storage key, or an absolute URL for Shopify / external sources. `_resolve_image_url` (`domain/images/serializers.py`) returns:
  - absolute URLs as they are;
  - `is_public` keys as a stable unsigned public URL (`services/infra/storage/s3_client.py`);
  - anything else as a 24 h presigned GET.
- Item images are uploaded public (`services/commands/images/confirm_upload.py`).
- No thumbnails exist. The established "preview" is **the first image by `display_order`** (`services/queries/tasks/tasks.py`, `lookup/internal_db.py`). `width_px` / `height_px` are on the row.

### Existing lookups (none fits as is)

| Endpoint | Function | Why it does not fit |
|---|---|---|
| `GET /api/v1/items/lookup` | `lookup_item_by_article_number` (`services/queries/items/lookup_item_by_article_number.py`) | JWT only. Its result has **no `client_id`**. It also calls the external purchase API. |
| `GET /api/v1/items?q=` | `list_items` (`services/queries/items/items.py`) | JWT only. It does an `ILIKE %q%` over six fields and returns no images. |
| `GET /api/v1/pricing/item-costs?sku=` | `get_item_costs_for_pricing_app` | **The template**: key-authenticated, exact then case-insensitive, 409 when ambiguous. |

---

## A2. Tasks, steps, the Photography section, readiness

### Task
`models/tables/tasks/task.py` — `Task`.
- `state` is a `TaskStateEnum` (`domain/tasks/enums.py`): PENDING, ASSIGNED, WORKING, STALLED, READY, RESOLVED, FAILED, CANCELLED.
- `TERMINAL_TASK_STATES` = RESOLVED, FAILED, CANCELLED (`domain/task_steps/constants.py`). **READY is not terminal.**
- Task transitions live in `services/commands/tasks/_task_state_transitions.py`:
  - `maybe_advance_task_to_working`: ASSIGNED → WORKING when the first step starts.
  - `maybe_evaluate_task_ready`: **the only entry into READY.** It requires every non-deleted step to be terminal. It runs `reconcile_task_side_effects` (idempotent, `_reconcile_task_side_effects.py`) and enqueues `PROCESS_ITEM_COST_RESULT`.
  - `maybe_reopen_task_to_working`: READY → WORKING, and clears `completed_at`. **Its only caller is `add_task_steps`.**
- READY → RESOLVED is a manual call: `services/commands/tasks/resolve_task.py`.

### Step
`models/tables/tasks/task_step.py` — `TaskStep`, prefix `tsp`. One unit of work in one working section.
- `state` is a `TaskStepStateEnum` (`domain/task_steps/enums.py`): PENDING, WORKING, PAUSED, BLOCKED, COMPLETED, SKIPPED, FAILED, CANCELLED.
- Other fields: `working_section_id`, `working_section_name_snapshot`, `assigned_worker_id`, `allows_batch_working`, `readiness_status`.
- A task can hold **several steps in the same section**; that is how reassignment is represented (`_detect_section_reassignments.py`).
- `readiness_status` (BLOCKED / PARTIAL / READY, from `domain/task_steps/readiness.py`) is **advisory**. Starting a step never checks it.
- Steps are wired into a dependency graph copied from `WorkingSectionDependency` (`_wire_new_step_dependencies.py`). Completion cascades through `cascade_step_completion` (`services/commands/task_steps/_cascade_completion.py`).

### The Photography section
- `models/tables/working_sections/working_section.py` — `WorkingSection`, prefix `wsec`. Fields: `name` (unique per workspace, live rows), `order_list`, `allows_batch_working`, `allows_shopify_product_modifications`.
- **There is no slug or type column.** Photography is identified **only by its name**, seeded as `"photography"` in `services/commands/bootstrap/phases/seed_working_sections.py`.
  - Its `order_list` is 1000 and it depends on every other section, so it is always the last step.
  - It is **not batch**.
  - It is the only section with `allows_shopify_product_modifications=True`. That flag does not *mean* "photography"; it is a product-form permission.
- Precedent for keying behaviour on a section name: `services/commands/task_steps/_upholstery_installation_side_effect.py` compares `working_section_name_snapshot.strip().lower()` to `"upholstery installation"`. Its docstring explains why: names are the only thing stable across workspaces.
- **Membership:** `WorkingSectionMembership` (`models/tables/working_sections/working_section_membership.py`), live while `removed_at IS NULL`. The seed puts one photographer in it (`seed_workers.py`).
- **Which sections a task needs:** nothing derives this. Clients send explicit `steps[]` to `create_task` or `add_task_steps`. **A task can therefore exist without any photography step.**

### "Ready"
- **Task READY** means every step is terminal. Because photography is normally the last step, a READY task usually means photography is *done*.
- A task also reaches READY **without** photography when:
  - it never had a photography step;
  - a manager used `force_task_ready` (`services/commands/tasks/force_task_ready.py`), which SKIPs open steps with `forced_ready`;
  - photography was completed under the old flow but publication never happened.
- Intention §7.5 covers all three cases.

### Reassignment and reopening
- **No command reopens a completed step.** COMPLETED has no exits.
- The sanctioned way back to work is **`add_task_steps`** (`services/commands/task_steps/add_task_steps.py`, `POST /api/v1/tasks/{task_id}/steps`). It:
  - creates a new PENDING step, with optional `worker_id`, `reason` and caller-supplied `client_id`;
  - moves a READY task back to WORKING (`maybe_reopen_task_to_working`);
  - creates `TaskStepAcknowledgment` rows for the section's members (the actor's own row is pre-acknowledged);
  - sends notifications.
- It **refuses terminal tasks** (409).
- **Mechanism gap:** `add_task_steps` opens its own `maybe_begin` block and sends sockets and notifications *after* that block closes. Called inside an outer transaction, those would fire before the commit. The integration needs an in-session form that returns the post-commit events instead (master plan stage 2).
- Assignment: `_assign_worker_to_step_in_session` (`services/commands/task_steps/assign_worker_to_step.py`) closes the previous `TaskStepAssignmentRecord` and opens a new one. **Starting a step does not require being its assignee.**

---

## A3. Worker time — task time

**One command:** `transition_step_state` (`services/commands/task_steps/transition_step_state.py`), behind `POST /api/v1/tasks/{task_id}/steps/{step_id}/transition`.
- Body: `{new_state, credited_user_id?, pause_reason_id?, description?, mark_closing_record_inaccurate?}`.
- Legal transitions (`_ALLOWED_TRANSITIONS`):
  - PENDING → WORKING
  - WORKING → PAUSED, COMPLETED, FAILED or CANCELLED
  - PAUSED → WORKING, FAILED or CANCELLED
  - **PAUSED → COMPLETED is illegal**; the step must be resumed first.
- **Repeats are errors, not no-ops:** WORKING→WORKING returns 422, and anything from a terminal state returns 409. Nothing in the module is idempotent.

**Time records:** `StepStateRecord` (`models/tables/tasks/step_state_record.py`, prefix `ssr`).
- One row per state interval: `state`, `entered_at` / `exited_at`, `pause_reason_id` **or** `transition_reason`, `description`, `created_by_id`, `credited_user_id`.
- A partial unique index allows one open record per step.
- Totals are settled in-transaction by `settle_closed_step_time` (`services/commands/task_steps/_settle_step_time.py`).
- The `PROCESS_STEP_TRANSITION` outbox task (`services/tasks/analytics/process_step_transition.py`) handles daily analytics and calls `reconcile_worker_shift_state`.

**One active step per worker** (the overlap rule):
- Starting a non-batch step looks up the worker's other open WORKING record (`fetch_open_user_working_record`, `services/commands/task_steps/_user_working_record.py`). It pauses that record in the same transaction with `transition_reason=other_task_priority` and the description `"started working with {article_number|sku}"`.
- This is **application-enforced only.** No row locks are taken; two concurrent transitions collide on the unique index.
- Batch steps are exempt.

**Shared core:** `_apply_step_transition` (`services/commands/task_steps/_step_transition_core.py`).
- It takes an explicit `now`, `transition_reason` and `credited_user_id`, and performs no validation of its own.
- Used by batch transitions, clock-out, declared states, case creation, force-ready and task delete.
- `transition_step_state` keeps its own hand-maintained copy of the logic; a drift note sits in that file.

---

## A4. Worker time — non-task activity (shifts and declared states)

| Table | Model | Meaning |
|---|---|---|
| `user_shift_state_records` | `UserShiftStateRecord` | A **derived** timeline: STARTED_SHIFT, WORKING, IN_PAUSE, IDLE, ENDED_SHIFT (`domain/users/enums.py`). One open row per user and workspace. |
| `user_declared_state_records` | `UserDeclaredStateRecord` (`models/tables/users/user_declared_state_record.py`, prefix `uds`) | A non-task activity the worker declared, tied to a **PERSONAL** pause reason, with an optional `description` (≤512). Partial unique index: **one open row per user and workspace**. |

**Endpoints:** `routers/api_v1/worker_shifts.py`, under `/api/v1/worker-shifts`:
- `GET /current`
- `POST /clock-in`, `/clock-out`, `/clock`
- `POST /declared-states`
- `POST /declared-states/close`

**`declare_worker_state`** (`services/commands/users/declare_worker_state.py`):
- **Requires an open shift** (otherwise 409).
- Requires a PERSONAL reason that is eligible for the worker (`assert_pause_reason_eligible`, `services/pause_reasons/eligibility.py`).
- Requires a description when the reason demands one.
- Closes any open declaration, then **pauses all the worker's open WORKING steps** with that `pause_reason_id`, opens the new declaration and reconciles.
- Lock order: shift row → declared row.

**`close_declared_worker_state`** (`services/commands/users/close_declared_worker_state.py`) closes the open declaration and reconciles.

**Shift-state derivation** (`domain/users/shift_state_machine.py::derive_target_state`):
- Any WORKING step makes the shift WORKING.
- Otherwise an open declaration or a paused step makes it **IN_PAUSE**.
- Otherwise it is IDLE.
- So time on a published item recorded as a declared state shows on the shift timeline as a named pause. **Owner accepted this in D1.** It follows the precedent of the seeded `"Photo editing"` reason.

**How it interacts with task time:**
- A step going WORKING closes an open declaration through reconcile, because WORKING wins.
- Starting a step without an open shift **clocks the worker in implicitly** (`reconcile_worker_shift_state._reconcile_once`).
- Clock-out pauses every WORKING step with `shift_ended` (`services/commands/users/_clock_worker_shift.py`).

---

## A5. Pause reasons

**Catalog:** `models/tables/pause_reasons/pause_reason.py` — `PauseReason`, prefix `par`.
- Fields: `name` (unique per workspace), `pause_type` (PERSONAL | BLOCKER), `requires_description`, `image_url`.
- User and section eligibility links are checked by `assert_pause_reason_eligible`.
- `slug` and `is_system_managed` are **inert** (see the model's comment). Nothing resolves a reason by slug, so the integration must not start doing so.

**The backend does not require a reason to pause.** `pause_reason_id` is optional on the transition; only the UI requires one (intention §7.4 describes UI behaviour).

**System pauses** use the **code-owned** `TransitionReasonEnum` (`domain/transitions/enums.py`):
- Members: `shift_ended`, `other_task_priority`, `worker_declared_state`, `case_created`, `forced_ready`, `task_deleted`.
- Labels and icons come from `domain/transitions/labels.py`, which must be kept in sync with `seed_pause_reasons.py` for the entries the two share.
- Storage is `step_state_records.transition_reason`, a `String(32)` column.

**Is there a "change of active item" reason?** Semantically, yes: `other_task_priority`, which the auto-pause writes when a worker starts another step. There is **no catalog row**; the old `pause_other_task_priority` row was retired. Intention §7.4 wants one standardised reason for integration-driven pauses, and the existing system-pause vocabulary is the place for it (master plan B3). That is **not** a catalog row, which matches the owner's reasoning in D1 that integration behaviour must not depend on editable rows.

---

## A6. Authentication and identity

### Key-authenticated routes
- The **key check runs inside the command**, not in a FastAPI dependency.
- Verifiers:
  - `verify_location_tracker_webhook` / `refuse_webhook_auth` (`services/infra/location_tracker/webhook_verifier.py`)
  - `verify_pricing_api_request` / `refuse_pricing_api_auth` (`services/infra/pricing_api/auth.py`)
- Both read `x-api-key` and compare with `hmac.compare_digest` on bytes. They return the workspace id from config.
- **Every refusal is the same 401 body.** The cause is logged (`stock_webhook.auth_refused`, `pricing_api.auth_refused`).
- **There is one shared key today** (`MANAGER_API_KEY_TO_LOCATION_TRACKER_APP`), used by Scanner and the pricing app, and one workspace (`LOCATION_TRACKER_WEBHOOK_WORKSPACE_ID`). Per D4, Session Manager gets its own key.

### Middleware
- `BackendPermissionMiddleware` ignores requests without a Bearer token.
- `ActivityMiddleware` ignores key-authenticated requests.
- **CORS does not allow `X-API-KEY`.** Only server-to-server callers work, so Session Manager must call from its backend.
- `TimeoutMiddleware` (30 s) applies to every route.
- No rate limit applies to key-authenticated routes.

### Acting as a worker without a JWT
The Connecteam path builds a synthetic `ServiceContext(identity={"user_id", "workspace_id"})` and calls domain helpers directly (`services/commands/users/_clock_worker_shift.py`, `services/tasks/connecteam/handle_connecteam_process_time_activity.py`).

### Worker identity
- `User` (`models/tables/users/user.py`): `client_id` (`usr_…`), `username` (unique) and `email` (unique). There is no display-name column.
- Per-workspace profile: `UserWorkProfile` (`connecteam_user_id`, `clock_in_code`).
- Workspace membership: `WorkspaceMembership.is_active`.
- **Precedent for an external identity mapping:** `resolve_connecteam_worker` (`services/queries/users/resolve_connecteam_worker.py`). Per D3, Session Manager sends the Manager `usr_…` id directly, so no mapping column is needed.

### Idempotency precedents
- `shopify_webhook_intake.dedupe_key` (a unique key with `on_conflict_do_nothing`).
- The Connecteam Redis `SET NX` dedupe.
- **State-based idempotency** in the Scanner webhooks: absolute "set" semantics, where a replay reads as a no-op outcome.
- Caller-supplied `client_id` (`services/commands/utils/client_id.py`; a reused id returns 409).

### Service conventions
- `run_service` (`services/run_service.py`) is the single error boundary.
- A `DomainError` (`errors/base.py`) becomes `{"ok": false, "error": message}` with its `http_status` (`routers/http/response.py::build_err`).
- Machine-readable error codes are passed as a **message prefix**, `"ITEM_SKU_AMBIGUOUS: …"`, as in pricing contract v3.
- Transactions go through `maybe_begin` (`services/commands/utils/transaction.py`).

### Periodic jobs
- The recurring scheduler (`app/Procfile` → `recurring-scheduler`, `services/infra/schedulers/recurring_scheduler_runner.py`) supports intervals in seconds and minutes.
- Pattern to copy: `AUTO_CLOCK_OUT_OPEN_SHIFTS`:
  - `domain/schedulers/enums.py`
  - `domain/execution/enums.py`
  - `services/infra/execution/task_router.py`
  - `workers/tasks_worker.py`
  - `services/tasks/users/auto_clock_out_open_shifts.py`

---

## A7. Product creation and publication dependencies

**Flow:** `POST /api/v1/shopify/products/process` → `process_shopify_products` (`services/commands/shopify/process_shopify_products.py`).
1. It writes the form's SKU onto an item **that has no SKU** (`_fill_empty_item_skus`).
2. It enqueues one `ShopifyProductSyncItem` per item and shop.
3. The worker (`services/tasks/shopify/_product_sync_orchestrator.py`) resolves the product: the known product first, then a match on the barcode (= `article_number`), and otherwise it creates one.

**The form** (`ShopifyProductSyncItemBody` in `routers/api_v1/shopify.py`):
- It carries the title, description, product category, price, weight, SKU, article number, image and free-form metafields.
- Dimensions and extensions are among those metafields: `custom.*` and `measurements.*` (`SHOPIFY_PRODUCT_METAFIELDS.md`, `domain/shopify/dimension_migration.py`).
- **None of these values are written back to the item** except the SKU.

**Publication state:**
- **Nothing tracks it.** Products are created as **DRAFT** (`DEFAULT_CREATE_PRODUCT_STATUS`); pre-orders are created UNLISTED.
- `shopify_product_sync_items` records sync operations (`status`, `stage`, `requested_operation`), not publication.
- The `products/*` webhooks are only recorded (`handle_shopify_process_webhook`: `no_business_processor_yet`).
- Per D2, Manager will continue **not** to track publication. Session Manager owns it.

**SKU suggestion for the photography form:** `GET /api/v1/items/sku-suggestion` (`domain/items/sku_prefixes.py`).

**What becomes obsolete once Session Manager creates products** (identified here, **not** removed):
- `POST /shopify/products/process` as the prerequisite for photography (it may still serve pre-orders and other syncs).
- `GET /items/sku-suggestion`.
- `shopify_metafield_preferences` and the product form's metafield configuration.
- The `allows_shopify_product_modifications` section flag, once the frontend photography form is retired.
- The frontend's Shopify product-creation screens. They live in the frontend repo and are out of scope here.
