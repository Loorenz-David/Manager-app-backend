# Handoff to Session Manager — Item discovery and photographer activity (v2)

```
from:       Manager backend (ManagerBeyo-app/backend)
to:         Session Manager backend (the implementation agent in the Session Manager repo)
version:    v2 — 2026-12-11
supersedes: v1 (2026-12-10, never delivered; kept in archived/). This file is complete: you do
            not need v1. What changed from v1 is listed in §12.
status:     PUBLISHED 2026-12-11 (owner-approved). This file is never edited; a later change
            ships as v3.
authority:  docs/architecture/under_construction/implementation/session_manager_integration/
            planning/intention.md (§4, §6–§9, §11) and its decision log D1–D18.
receiver:   Manager has NOT built this yet. Build against this contract; Manager ships the
            endpoints in the order of §10. Until then every path below returns 404 "Not Found".
```

This file is complete in itself. You should not need anything from Manager's codebase to implement against it.

---

## 0. Stable vs may still move

| Part | Status |
|---|---|
| Paths, methods, auth header, envelope, field names, enum values | **Stable** |
| Activity semantics: `set` / `heartbeat`, `sequence`, `takeOver`, the 60 s heartbeat and 3 min expiry | **Stable** (owner decision D7) |
| Who decides task vs non-task work (**you** do), and when `complete` is sent (on **every** successful publication, §7) | **Stable** (D2, D5, D17) |
| `non_task` when the photographer is not clocked in: Manager clocks them in (§6.4 step 4) | **Stable** (owner decision D8) |
| `photography_task` on a task that has no open Photography step, READY or still in restoration: Manager adds one (§6.3) | **Stable** (owner decision D11) |
| The two surfaces | `/session-manager/items/*` is **transitional** and goes away when Central Domain supplies items. `/photography/*` is **permanent**. |

---

## 1. What each side owns

| Session Manager | Manager |
|---|---|
| Finding items: from Manager (transitional), Shopify, or Central Domain later | Tasks, the Photography working section, assignments |
| Deciding which item the photographer is on **right now** | Turning that into step starts, pauses and resumes, and worker time records |
| Deciding whether the work is **first-time photography** (`photography_task`) or work on an **already published** item (`non_task`) | Finding or creating the Photography step, including putting a READY task back to work |
| Choosing the personal pause reason that non-task time is booked under (configured once in Session Manager, §5.2) | Validating that reason and recording the time against it |
| Calling `complete` after **every** successful publication, and saying whether the Photography time Manager holds is accurate | Completing the step if one is open, applying its own task rules (the task may become READY), and keeping inaccurate time out of its time statistics |
| Retrying with the same body until it gets a definitive answer | Making every call replay-safe |

**Manager does not know whether an item is published, and never asks.** It only knows whether the Photography step is open or complete.

---

## 2. Conventions

- **Base URL:** `https://<manager-host>/api/v1`.
- **Server to server only.** Manager's CORS rules do not allow `X-API-KEY`, so a browser calling directly fails its preflight. Call from the Session Manager backend.
- **JSON keys are camelCase.** Enum *values* are snake_case strings.
- **Timestamps** are ISO-8601 UTC, for example `"2026-12-10T09:15:02.481Z"`. Manager writes every time record **at its own receive time**. Your clock is never used for time accounting.
- **Ids are opaque strings.** Do not parse them. The prefixes shown (`itm_`, `usr_`, `par_`, `tsp_`, `itc_`) are only there to make the examples readable.

**Success envelope**, HTTP 200:
```json
{ "ok": true, "data": { … }, "warnings": [] }
```

**Error envelope:**
```json
{ "ok": false, "error": "NO_PHOTOGRAPHY_TASK: Item itm_01J… has no task that can take a Photography step." }
```
The machine-readable code is the text **before the first `": "`**. Branch on the HTTP status plus that code and never on the rest of the message. The one exception is 401, whose body is always exactly `{"ok": false, "error": "Unauthorized."}`.

A route Manager has not deployed yet returns `404 {"detail": "Not Found"}`. That is a different body from a domain 404. Treat it as "Manager is not ready" and do not retry in a loop.

---

## 3. Authentication

| | |
|---|---|
| Header | `X-API-KEY: <secret>` |
| Secret | A key **dedicated to Session Manager**. On Manager it is `MANAGER_API_KEY_TO_SESSION_MANAGER_APP`; you store the same value in your own secret store. It is **not** the key Scanner or the pricing app use. |
| Workspace | Implied by the key. You never send a workspace. |
| Refusal | `401 {"ok": false, "error": "Unauthorized."}`. A missing header, a wrong key or a server misconfiguration all give the identical body on purpose. Manager logs the real cause as `session_manager.auth_refused`. **Do not retry a 401**; alert an operator. |

**Kill switch:** if Manager unsets the key, every call returns 401. Session Manager must keep working without Manager:
- Discovery falls back to your other suppliers.
- Activity calls are dropped with a visible "time tracking unavailable" indicator.
- Photography itself is never blocked.

---

## 4. Identifiers

### 4.1 Item reference: `ItemRef`
Every `/photography/*` call names an item with an `ItemRef`, whichever supplier you found it through.

```json
{ "itemId": "itm_01JF…", "articleNumber": "A-104233", "sku": "T3-201126" }
```

| Field | Type | Notes |
|---|---|---|
| `itemId` | string, optional | Manager's id. You have it only if the item came from Manager's discovery (§5.1). The most precise field. |
| `articleNumber` | string ≤128, optional | The supplier article number. On Shopify it is the variant **barcode**. |
| `sku` | string ≤128, optional | |

**Rules:**
- At least one field is required (otherwise 422 `INVALID_REQUEST`).
- **Precedence:** `itemId` > `articleNumber` > `sku`.
- If you send several fields and they resolve to **different** items → 409 `ITEM_REF_CONFLICT`. Send every identifier you have; the cross-check catches mix-ups.
- Matching is exact first, then a *unique* case-insensitive match. If two items differ only by case → 409 `ITEM_AMBIGUOUS`. Send the exact spelling, or use `itemId`.
- Deleted items never match.

Items found through **Shopify**: send `sku` and `articleNumber` (the barcode). Items from **Central Domain** later: the same, plus a future additive field, which will not break existing callers.

### 4.2 Worker: `workerId`
The photographer is identified by **Manager's user id** (`usr_…`). Map each Session Manager user to one once, from `GET /photography/workers` (§5.2), and store it on your user record.

On every activity call Manager checks that the id:
- exists → otherwise 404 `WORKER_NOT_FOUND`;
- is an active member of the workspace and a **current member of the Photography section** → otherwise 422 `WORKER_NOT_PHOTOGRAPHER`.

Activity can therefore only ever be booked to a photographer. **Send the id of the person logged in to that Session Manager instance, never a default.** The key authorises Session Manager as a whole; Manager trusts you to name the right person.

### 4.3 Photography reference: `photographyRef`
This is an opaque id for **the specific Photography piece of work** Manager is tracking for an item. Activity and status responses return it. If you have it, pass it to `complete` so Manager completes exactly that one (§7). It is an internal id: do not display it or derive anything from it.

---

## 5. Discovery and configuration (read-only)

### 5.1 `GET /session-manager/items/search`: find items in Manager (TRANSITIONAL)

**Purpose:** let the photographer pick the physical item. This endpoint will be replaced by Central Domain. Keep your call to it behind your supplier abstraction, and **do not** carry its response into the activity calls other than through `ItemRef`.

**Query:** send **exactly one** of these.

| Param | Type | Matches |
|---|---|---|
| `sku` | string 3..128 | `sku` only |
| `articleNumber` | string 3..128 | `articleNumber` only |
| `q` | string 3..128 | `sku` **or** `articleNumber`. Use it when the photographer typed or scanned something and you don't know which. |

Values are trimmed. **Matching is by prefix and ignores case**: `T3-20` finds `T3-201126` and `t3-20577`. It is a prefix, not a substring: `201126` does not find `T3-201126`. The characters `%` and `_` in your value are matched literally; they are not wildcards. The minimum is 3 characters, so call this as the photographer types (debounced) once they have typed 3.

**Order and limit:** at most 10 items. Exact matches come first, then matches that differ only in case, then prefix matches, shortest value first and then alphabetical. If more than 10 matched, `truncated` is `true`: ask the photographer to type more.

**Response** `data`:
```json
{
  "items": [
    {
      "itemId": "itm_01JF8Q4M3Z…",
      "sku": "T3-201126",
      "articleNumber": "A-104233",
      "itemType": { "id": "itc_01H…", "name": "Armchair", "majorCategory": "seat" },
      "upholstery": { "name": "Velvet Moss", "code": "VM-22", "imageUrl": "https://…/vm22.webp", "source": "internal" },
      "canHaveUpholstery": true,
      "previewImage": { "url": "https://…/images/…/a1.jpg", "widthPx": 1600, "heightPx": 1200 },
      "match": { "field": "sku", "kind": "exact" }
    }
  ],
  "truncated": false
}
```

| Field | Type | Notes |
|---|---|---|
| `items` | array, 0..10 | **An empty array is a 200, not a 404.** Several rows are normal for a prefix. Order as above. Let the photographer choose. |
| `truncated` | boolean | `true` when more than 10 items matched; only the first 10 are returned |
| `itemId` | string | Stable. Use it in `ItemRef`. |
| `sku`, `articleNumber` | string \| null | Either may be null. Never both: an item with neither cannot be found. |
| `itemType` | object \| null | Manager's **item category**. Manager has no separate "type". `majorCategory` ∈ `wood`, `seat` (`seat` = seating furniture, where upholstery applies). `null` if not categorised. Treat it as a hint for classification; the shooting-template properties are yours to collect. |
| `upholstery` | object \| null | The item's current upholstery. `source` ∈ `internal`, `customer`. `imageUrl` may be null. `null` means none recorded yet. |
| `canHaveUpholstery` | boolean | `false` means explicitly no upholstery. If `upholstery` is null and this is `true`, the upholstery is not decided yet. |
| `previewImage` | object \| null | The item's first image. **For identification only; do not store it as a session asset.** The URL is stable and public. `widthPx` and `heightPx` may be null. |
| `match.field` | `sku` \| `articleNumber` | Which field matched |
| `match.kind` | `exact` \| `case_insensitive` \| `prefix` | `exact`: the whole value, same case. `case_insensitive`: the whole value, different case. `prefix`: the value starts with what was typed. With `q`, an item matched on both fields reports the better of the two. |

Dimensions, extension type and quantity, title, description and price are **not** returned. Collecting them is Session Manager's job.

**Errors:**
- 401.
- 422 `INVALID_REQUEST`: none, or more than one, of `sku`/`articleNumber`/`q`; or a value shorter than 3 or longer than 128 characters after trimming.

**Idempotency:** a pure read.

### 5.2 `GET /photography/workers`: photographers for your one-time user mapping

**Response** `data`:
```json
{ "workers": [ { "workerId": "usr_01H…", "username": "vitalii" } ] }
```
It lists active workspace members who are currently in the Photography section, sorted by `username`. Use it in your admin screen to link a Session Manager user to a `workerId`. Re-check the mapping if an activity call returns `WORKER_NOT_PHOTOGRAPHER`.

### 5.3 `GET /photography/pause-reasons?workerId=usr_…`: reasons for non-task time

**Response** `data`:
```json
{ "pauseReasons": [ { "pauseReasonId": "par_01H…", "name": "Photo editing", "requiresDescription": false, "imageUrl": "https://…" } ] }
```
These are the **personal** pause reasons this worker may use while in the Photography section. `workerId` is optional; without it, the list ignores per-worker restrictions.

**What you do with it:** an admin in Session Manager picks **one** reason and stores its `pauseReasonId` in Session Manager's configuration. You send that id in every `non_task` activity (§6). Pause reasons are editable data in Manager, which is exactly why the choice lives in your configuration and not in code (owner decision D1). If Manager later refuses the id (422 `PAUSE_REASON_INVALID`), surface it to an admin.

### 5.4 `GET /photography/items/status?itemId=…|articleNumber=…|sku=…`: what Manager would do with this item

The query parameters are the `ItemRef` fields (§4.1), with the same rules.

**Response** `data`:
```json
{
  "itemId": "itm_01JF…",
  "photography": {
    "status": "open",
    "completedBefore": false,
    "photographyRef": "tsp_01J…",
    "stepState": "paused",
    "taskState": "working"
  }
}
```

| `status` | Meaning | A `photography_task` activity would… |
|---|---|---|
| `open` | A Photography step is open on the item's task | start or resume it |
| `addable` | The item's task is not finished and has no open Photography step (including a task that is READY) | add a Photography step, then start it |
| `unavailable` | No task can take one (no task, or the task is closed) | fail with 409 `NO_PHOTOGRAPHY_TASK`, so send `non_task` |

- `completedBefore`: a Photography step on this task was completed earlier. **This is information only.** Whether the item is published is still your decision.
- `stepState` ∈ `pending`, `working`, `paused`, or null.
- `taskState` ∈ `pending`, `assigned`, `working`, `stalled`, `ready`, `resolved`, `failed`, `cancelled`, or null.
- `photographyRef` is set only when `status` is `open`.

This call is optional. The activity call works without it, but it lets you show the photographer what will happen before they open a session.

**Errors:** 401; 404 `ITEM_NOT_FOUND`; 409 `ITEM_REF_CONFLICT` | `ITEM_AMBIGUOUS`; 422 `INVALID_REQUEST`.

---

## 6. Photographer activity (the core)

### 6.1 Model: you send the state, not events

There is **one** write operation for start, pause, resume and switch. Each call says: *"right now, this photographer should be working on X"* (or on nothing). Manager compares that with what it is currently recording and makes the difference happen.

**Why:**
- A duplicate or retried call is harmless: it changes nothing.
- A lost call is repaired by the next one.
- Switching items is a single atomic call: Manager pauses A and starts B in one transaction. Time is never left running on two items, and never on neither.

Each worker has one **current activity** in Manager. It is either `null` or:
- `photography_task` on an item: time is recorded against the item's Photography step (unpublished items);
- `non_task` (optionally about an item): time is recorded as non-task work under your configured pause reason (published items).

### 6.2 `PUT /photography/workers/{workerId}/activity`

**Body:**
```json
{
  "instanceId": "sm-7f3c2a90-0f61-4d7e-b3a2-5b1e9c0d4a11",
  "sequence": 42,
  "intent": "set",
  "takeOver": true,
  "sessionRef": "session_8812",
  "observedAt": "2026-12-10T09:15:02.000Z",
  "activity": {
    "kind": "photography_task",
    "item": { "itemId": "itm_01JF…", "sku": "T3-201126", "articleNumber": "A-104233" }
  }
}
```

| Field | Type | Req. | Meaning |
|---|---|---|---|
| `instanceId` | string 1..64 | yes | Identifies **one running Session Manager client**, for example a UUID generated when the photographer's app instance starts. Use a new value on every launch. |
| `sequence` | integer ≥ 1 | yes | Strictly increasing **per `instanceId`**. Every new request, heartbeats included, takes the next number. **A retry re-sends the same body with the same number.** |
| `intent` | `set` \| `heartbeat` | yes | `set` asks for a change (see below). `heartbeat` only says "still here" and never changes anything (§6.5). |
| `takeOver` | boolean | no, default `false` | `true` only when the call comes **directly from a photographer's action** (opening, leaving or switching a session, or logging in). Lets this instance take over from another instance (§6.6). |
| `sessionRef` | string ≤128 \| null | no | Your session id. Stored and logged for support. Manager never interprets it. |
| `observedAt` | timestamp \| null | no | When the photographer acted, on your clock. **Logged only.** |
| `activity` | object \| null | yes (may be `null`) | The desired current activity. `null` means "working on nothing": the photographer left the session. |
| `activity.kind` | `photography_task` \| `non_task` | yes | **Your** decision (D5). Use `photography_task` while the item has never been published. Use `non_task` for already-published items, including republishing them. |
| `activity.item` | `ItemRef` | required for `photography_task`; optional for `non_task` | |
| `activity.pauseReasonId` | string | required for `non_task`; **must be absent** for `photography_task` | The id you configured from §5.3 |
| `activity.description` | string ≤512 \| null | no, `non_task` only | Shown in Manager's timeline. The default is `"photographing <articleNumber or sku>"`. |

**When to send `intent: "set"`:**
- The photographer opens a session (becomes active on that item).
- They leave the active session without opening another (`activity: null`).
- They switch to another session (one call naming the new item; **do not** send a `null` first).
- The item becomes published (switch `kind` to `non_task` after the `complete` call, §7).
- Your app starts, or reconnects after a network loss (re-send the current state, `takeOver: false` unless the photographer just acted).

**Response** `data`:
```json
{
  "applied": "switched",
  "activity": {
    "workerId": "usr_01H…",
    "ownerInstanceId": "sm-7f3c2a90-…",
    "lastSequence": 42,
    "current": {
      "kind": "photography_task",
      "itemId": "itm_01JF…",
      "item": { "sku": "T3-201126", "articleNumber": "A-104233" },
      "photographyRef": "tsp_01J…",
      "pauseReasonId": null,
      "since": "2026-12-10T09:15:02.913Z",
      "sessionRef": "session_8812"
    },
    "lastHeartbeatAt": "2026-12-10T09:15:02.913Z",
    "heartbeatExpiresAt": "2026-12-10T09:18:02.913Z",
    "ended": null
  }
}
```

`applied`:

| Value | Meaning |
|---|---|
| `started` | Nothing was running for this integration; the new activity began. For a step that was PENDING, this is its first start. |
| `resumed` | The same item's Photography step was paused and is now running again. |
| `switched` | The previous activity was paused or closed and the new one started, in one transaction. |
| `paused` | `activity: null`: the previous activity was paused or closed. |
| `unchanged` | Manager was already recording exactly this. The heartbeat clock was refreshed. |
| `stale_ignored` | `sequence` ≤ the last one seen from this instance: a late duplicate or retry. Nothing changed. `activity` shows the real current state. |
| `ended` | Heartbeat only: the activity had already stopped on Manager's side. See `activity.ended` (§6.5). |

`activity` (the **ActivityState**, also returned by §6.7):

| Field | Type | Meaning |
|---|---|---|
| `workerId` | string | |
| `ownerInstanceId` | string \| null | The instance that currently owns this worker's activity |
| `lastSequence` | integer \| null | The owner's last applied sequence |
| `current` | object \| null | What Manager is recording **now**. `null` means nothing. |
| `current.kind` | `photography_task` \| `non_task` | |
| `current.itemId` | string \| null | Null for a `non_task` whose item was not matched (§6.4) |
| `current.item` | `{sku, articleNumber}` \| null | Echo of the resolved item |
| `current.photographyRef` | string \| null | Set for `photography_task` |
| `current.pauseReasonId` | string \| null | Set for `non_task` |
| `current.since` | timestamp | When this activity was (re)started |
| `current.sessionRef` | string \| null | |
| `lastHeartbeatAt` | timestamp \| null | |
| `heartbeatExpiresAt` | timestamp \| null | If no call arrives before this instant, Manager stops the time at `lastHeartbeatAt` |
| `ended` | object \| null | Set when the last activity stopped **without** a `set` from you: `{ "reason": "connection_lost" \| "changed_in_manager" \| "completed", "at": timestamp }`. Cleared by the next successful `set`. |

**Always compare `activity.current` with what you believe is running.** If they differ, Manager is authoritative. Show it, and send a `set` if the photographer is still on the item.

### 6.3 What Manager does for `photography_task`

You do not have to implement any of this. It is here so you can predict the outcomes.

1. Resolve the `ItemRef` (§4.1). Errors: 404 `ITEM_NOT_FOUND`, 409 `ITEM_REF_CONFLICT` / `ITEM_AMBIGUOUS`.
2. Find the item's current, unfinished task. If there is none → **409 `NO_PHOTOGRAPHY_TASK`**. **Your fallback:** send the same `set` again with `kind: "non_task"` and your configured `pauseReasonId`, so the time is still recorded (D6).
3. Find the task's open Photography step. If there is none, add a new Photography step assigned to this photographer. If the task was READY ("all work done"), it goes back to work. This is how a READY but unpublished item becomes photographable (intention §7.5).
4. Assign the step to this photographer if it is assigned to someone else.
5. Pause whatever this integration was recording for the worker, with Manager's standard "changed active item" reason. You never send a pause reason for this (intention §7.4).
6. Start or resume the step.
   - Any other task work the photographer had running **in Manager itself** is paused automatically (Manager's one-active-task rule).
   - Any personal pause they had declared in Manager is closed.

The whole call is **one transaction**. If any step fails, nothing changes, and the previous activity keeps running.

### 6.4 What Manager does for `non_task`

1. Validate `pauseReasonId`: it must exist, be personal, and be allowed for this worker. Otherwise → 422 `PAUSE_REASON_INVALID`.
2. If `item` is given, try to resolve it. **An item Manager cannot match is accepted** (unmatched or not-yet-imported items, scenario 12). The time is recorded without an item link; your identifiers go into the description.
3. Pause the integration's current Photography step, if any, with "changed active item".
4. If the photographer is not clocked in, clock them in. This is Manager's ordinary clock-in, the same thing that happens implicitly when a worker starts a task. You never need a separate clock-in call.
5. Record non-task work under the pause reason, from now on. This also pauses any other task work they had running in Manager.

### 6.5 Heartbeats, crashes and network loss

While `activity.current` is not `null`, send **`intent: "heartbeat"` every 60 seconds**: a new `sequence`, `takeOver: false`, and the `activity` you believe is current.

- A heartbeat **never changes** what Manager records. It refreshes `heartbeatExpiresAt`.
- If Manager hears **nothing for 3 minutes**, its sweeper stops the activity **as of the last heartbeat** (so at most 3 minutes run on unrecorded time). It then sets `ended.reason = "connection_lost"`.
- If the step was changed in Manager directly (a manager paused or completed it, the photographer clocked out, the task was deleted), the next heartbeat returns `applied: "ended"` with `ended.reason = "changed_in_manager"`. Manager does **not** restart it on a heartbeat.

What you do:

| Situation | Your action |
|---|---|
| Heartbeat returns `ended`, reason `connection_lost` | The photographer is still in the session, so send a `set` with the current activity (`takeOver: false`). Time resumes from now. |
| Heartbeat returns `ended`, reason `changed_in_manager` | Tell the photographer that tracking was stopped in Manager. Send a `set` only after they confirm they are continuing (`takeOver: true`). |
| Heartbeat returns `ended`, reason `completed` | The Photography step is done. If they keep working, send `non_task`. |
| A heartbeat fails (network error, 5xx, timeout) | Keep trying on the normal 60 s rhythm. **Do not queue and replay old heartbeats.** On the first success, compare `activity.current` and send a `set` if it differs. |
| App restart or crash recovery | `GET` the activity (§6.7). Then either `set` the state the photographer is actually in, or `set` `activity: null` if no session is open. |
| App closing normally | Send `set` with `activity: null`. |

**Offline events are never replayed.** Manager records time from the moment it hears from you, by its own clock. While you were unreachable, the time is cut at your last heartbeat. Make sure the photographer can see "time tracking offline".

### 6.6 More than one Session Manager instance for the same photographer

The worker's activity is owned by one `instanceId`: whichever made the last accepted `set`.

| Call from a non-owner instance | Result |
|---|---|
| `set` with `takeOver: true` (the photographer acted here) | Accepted. This instance becomes the owner, and its activity replaces the old one. |
| `set` with `takeOver: false` (automatic re-sync), while the owner's activity is still running | **409 `INSTANCE_SUPERSEDED`**. Nothing changes. Show "continued on another device", and stop heartbeating. |
| `heartbeat` | **409 `INSTANCE_SUPERSEDED`**. Nothing changes. |
| `set` while nothing is running for the worker (`current` is null) | Accepted, and this instance becomes the owner, whatever `takeOver` says |

So the last place the photographer actually acted wins, and a forgotten tab cannot pull the time back.

### 6.7 `GET /photography/workers/{workerId}/activity`

**Response** `data`: `{ "activity": ActivityState }` (§6.2). A pure read, with no ownership check. Use it on startup and in support views.

**Errors:** 401; 404 `WORKER_NOT_FOUND`.

### 6.8 Activity errors

| HTTP | Code | When | Anything changed? | Retry? |
|---|---|---|---|---|
| 401 | — | Auth | no | **no**; alert an operator |
| 404 | `WORKER_NOT_FOUND` | Unknown `workerId` | no | no; fix the mapping |
| 404 | `ITEM_NOT_FOUND` | `photography_task` item not in Manager | no | no; send `non_task` (scenario 12) |
| 409 | `ITEM_REF_CONFLICT` | `ItemRef` fields point at different items | no | no; fix the reference |
| 409 | `ITEM_AMBIGUOUS` | Case-only twin | no | no; send the exact spelling or `itemId` |
| 409 | `NO_PHOTOGRAPHY_TASK` | No task can take Photography | no | no; **re-send as `non_task`** |
| 409 | `INSTANCE_SUPERSEDED` | §6.6 | no | no; show it to the photographer |
| 422 | `WORKER_NOT_PHOTOGRAPHER` | Not active, or not in the Photography section | no | no; fix the mapping |
| 422 | `PAUSE_REASON_INVALID` | Unknown, not personal, or not allowed for this worker | no | no; fix the configuration |
| 422 | `INVALID_REQUEST` | Body shape, missing fields, `pauseReasonId` on a `photography_task` | no | no |
| 5xx, timeout, network | — | | **unknown** | **yes, same body and same `sequence`** (see below) |

**Why a retry with the same body is always safe:**
- If the first attempt was applied, the retry gets `stale_ignored` and the current state.
- If it was not applied, the retry applies it.

Use a short backoff (1 s, 2 s, 4 s, capped at 30 s). Once a *newer* `set` exists, drop the old retry instead of sending it; the newer one already says everything.

---

## 7. `POST /photography/items/complete`: a publication succeeded

**Purpose:** say that the Photography work on an item is done. **Send it after every successful publication** of an item, the first one and every republish (D17). Never send it for a failed publication attempt.

You do not need to know whether Manager has anything to complete. Manager decides:
- an open Photography step on the item's task → it is completed;
- the step was already completed → `already_completed`;
- no task, or no Photography step at all → 409 `NO_PHOTOGRAPHY_TASK`, which means "nothing to complete". It is a final answer, not a failure.

**Accurate time (D18).** Manager uses each Photography step's recorded time for its typical times and item costs. If the photographer's work on this item was **not** recorded as `photography_task` time, the step holds no real Photography time, and completing it as-is would teach Manager that Photography takes zero minutes. That happens when:
- the item was worked on as `non_task` (it was published, scenario 3), or
- it was photographed without a tracked session.

In those cases send `markTimeInaccurate: true`. Manager then excludes that step's time from its statistics and uses the typical Photography time for the item's cost instead. This is the same "mark time inaccurate" action a worker has in Manager's own app. You can also do it later on its own (§7a).

**Body:**
```json
{
  "workerId": "usr_01H…",
  "item": { "itemId": "itm_01JF…", "sku": "T3-201126", "articleNumber": "A-104233" },
  "photographyRef": "tsp_01J…",
  "markTimeInaccurate": false,
  "instanceId": "sm-7f3c2a90-…",
  "sessionRef": "session_8812"
}
```

| Field | Type | Req. | Notes |
|---|---|---|---|
| `workerId` | string | yes | The photographer who did the work. The final time is credited to them. Same checks as §4.2. |
| `item` | `ItemRef` | yes | |
| `photographyRef` | string \| null | no, **recommended** | From the last activity or status response. Pins the exact step, so a retry arriving after a manager added a *new* Photography step cannot complete the wrong one. |
| `markTimeInaccurate` | boolean | no, default `false` | `true` when the work on this item was not tracked as `photography_task` (see above). Applied in the same transaction as the completion. Also applied on `already_completed`, so a retry or a later republish can still set it. `false` never clears a mark. |
| `instanceId`, `sessionRef` | string \| null | no | Logged |

**What Manager does:**
1. It finds the Photography step: the one `photographyRef` names, or else the open Photography step on the item's current task.
2. If that step is still open (pending, paused or working), Manager **completes it**. Any running time on it is closed and credited to `workerId`.
3. Manager then applies its own rules. If this was the task's last open step, the task becomes READY again. The item's "ready" state therefore comes back through Manager's normal completion rules (intention §7.3, §7.5).
4. With `markTimeInaccurate: true`, Manager marks the step's time inaccurate.
5. If the integration's current activity was this step, it ends with `ended.reason = "completed"`. If the photographer keeps working on the now-published item, send a `set` with `kind: "non_task"`.

**Response** `data`:
```json
{
  "result": "completed",
  "itemId": "itm_01JF…",
  "photographyRef": "tsp_01J…",
  "timeMarkedInaccurate": false,
  "task": { "state": "ready" }
}
```

| `result` | Meaning |
|---|---|
| `completed` | This call completed the step |
| `already_completed` | The step was already complete: a retry, a duplicate, a republish, or someone completed it in Manager. Nothing changed except, if asked, the inaccurate-time mark. **Treat it as success.** |

`timeMarkedInaccurate` is the step's mark **after** the call, whoever set it.

**Errors:**

| HTTP | Code | When | Retry? |
|---|---|---|---|
| 401 | — | | no |
| 404 | `WORKER_NOT_FOUND` / `ITEM_NOT_FOUND` | | no |
| 409 | `ITEM_REF_CONFLICT` / `ITEM_AMBIGUOUS` | | no |
| 409 | `NO_PHOTOGRAPHY_TASK` | No task, or no open or completed Photography step | no. Nothing to complete; record the call as done on your side. Expected for items that never had a task. |
| 409 | `PHOTOGRAPHY_REF_MISMATCH` | `photographyRef` does not belong to this item's Photography work | no; resend without it after checking the item |
| 409 | `STEP_NOT_OPEN` | The step was skipped or cancelled in Manager | no; nothing to do |
| 422 | `WORKER_NOT_PHOTOGRAPHER` / `INVALID_REQUEST` | | no |
| 5xx, timeout, network | — | | **yes, until a definitive answer** |

**Scenario 9 (published, but the call failed):** publishing and telling Manager cannot be atomic, so put the `complete` call in a **durable outbox** in the same database transaction that records the successful publication. Retry it from the outbox with backoff, across restarts, until you get 200 or one of the "no" codes above. Because a repeat returns `already_completed`, retrying forever is safe.

---

## 7a. `POST /photography/items/mark-time-inaccurate`: the recorded Photography time is wrong

**Purpose:** mark the Photography time Manager holds for an item as inaccurate after the fact, for example when the photographer realises a session was left running on the wrong item. Manager keeps the records (nothing is deleted) but leaves the step out of its typical times and uses the typical Photography time for the item's cost. It is the same action a worker has in Manager's own app. To do it together with completion, use `markTimeInaccurate` on §7 instead.

**Body:**
```json
{
  "workerId": "usr_01H…",
  "item": { "itemId": "itm_01JF…" },
  "photographyRef": "tsp_01J…"
}
```

| Field | Type | Req. | Notes |
|---|---|---|---|
| `workerId` | string | yes | The photographer making the correction. Same checks as §4.2. |
| `item` | `ItemRef` | yes | |
| `photographyRef` | string \| null | no, **recommended** | Pins the step. Without it Manager uses the item's open Photography step, or else its most recently completed one. |

**Response** `data`:
```json
{ "result": "marked", "itemId": "itm_01JF…", "photographyRef": "tsp_01J…" }
```

| `result` | Meaning |
|---|---|
| `marked` | This call marked the step |
| `already_marked` | It was marked already (a retry, or someone marked it in Manager). Treat it as success. |

There is no "unmark" through this integration; a manager does that in Manager if needed.

**Errors:**

| HTTP | Code | When | Retry? |
|---|---|---|---|
| 401 | — | | no |
| 404 | `WORKER_NOT_FOUND` / `ITEM_NOT_FOUND` | | no |
| 409 | `ITEM_REF_CONFLICT` / `ITEM_AMBIGUOUS` | | no |
| 409 | `NO_PHOTOGRAPHY_TASK` | The item has no Photography step | no; nothing to mark |
| 409 | `PHOTOGRAPHY_REF_MISMATCH` | `photographyRef` is not this item's Photography step | no |
| 409 | `NO_RECORDED_TIME` | The step has never been worked on, so there is no time to mark | no; nothing to mark |
| 422 | `WORKER_NOT_PHOTOGRAPHER` / `INVALID_REQUEST` | | no |
| 5xx, timeout, network | — | | yes, same body |

---

## 8. Worked flows

The photographer is `usr_P`; the instance is `I1` unless stated otherwise.

**Intention §8, the canonical flow:**

| # | Photographer | Session Manager sends | Manager does | `applied` |
|---|---|---|---|---|
| 1 | Opens session A (unpublished) | `set` seq 1, takeOver, `photography_task` A | Starts A's Photography step | `started` |
| 2 | (each minute) | `heartbeat` seq 2, 3, … | Refreshes liveness | `unchanged` |
| 3 | Leaves A | `set` seq 7, `activity: null` | Pauses A ("changed active item") | `paused` |
| 4 | Opens session B (unpublished) | `set` seq 8, `photography_task` B | Starts B | `started` |
| 5 | Returns to A | `set` seq 9, `photography_task` A | Pauses B, resumes A | `switched` |
| 6 | Publishes A for the first time, successfully | `complete` A (from the outbox), `markTimeInaccurate: false` (A was tracked as `photography_task`) | Completes A; the task may become READY | `completed` |
| 7 | Keeps working on A | `set` seq 10, `non_task` A + configured reason | Records non-task time | `started` |
| 8 | Republishes A later | `complete` A (from the outbox) | Nothing to complete | `already_completed` |

**Opening a published item while working on an unpublished one:** a single `set` from `photography_task` X to `non_task` Y. Manager pauses X and opens the non-task record → `switched`.

**A READY, unpublished item:**
- `GET status` returns `addable`.
- A `set` with `photography_task` → Manager adds a Photography step and the task goes back to work → `started`.
- Later, `complete` → the task becomes READY again.

**A published item whose Photography step is still open (scenario 3):**
1. The photographer works on it → `set` with `non_task` (it is published). The step is not touched.
2. They republish it → `complete` with `markTimeInaccurate: true`, because the work was recorded as non-task time, not on the step.
3. Manager completes the step, excludes its (empty) time from statistics, and the task may become READY.

**Retry after a timeout:**
1. `set` seq 12 times out. Re-send seq 12.
2. If the first attempt was applied → `stale_ignored`, with the current state showing item B already running.

**Crash:**
1. The app dies at 10:00:00, after a last heartbeat at 09:59:30.
2. At about 10:02:30 Manager pauses the step, backdated to 09:59:30.
3. The app restarts at 10:20. It `GET`s the activity: `current: null`, `ended.reason: "connection_lost"`.
4. The photographer reopens the session → `set` with takeOver → `started`.

**Second tablet:**
1. I1 owns item A.
2. The photographer opens B on I2 → `set` takeOver from I2 → `switched`.
3. I1's next heartbeat → 409 `INSTANCE_SUPERSEDED` → I1 shows "continued on another device".

---

## 9. The intention's scenarios (§11), from your side

| # | Scenario | What happens | What you do |
|---|---|---|---|
| 1 | Unpublished item, no Photography task | Manager adds a Photography step if the item has an unfinished task. If there is no task → 409 `NO_PHOTOGRAPHY_TASK`. | Fall back to `non_task` |
| 2 | Unpublished item whose task is READY | Manager adds a Photography step; the task reopens, then returns to READY on `complete` | Nothing special |
| 3 | Published item that still has an open Photography step | `non_task` records the time and leaves the step untouched while they work (D9). The next successful publication completes it (D17). | Send `non_task` while working; on publication send `complete` with `markTimeInaccurate: true` |
| 4 | Several historical Photography steps | Manager uses the open one, and the most recent if there are several. Completed history is ignored. | Nothing |
| 5 | Something else is already running | Integration activity: switched atomically. Task work in Manager: auto-paused. A declared pause in Manager: closed. | Nothing |
| 6 | App closed without pausing | Stopped after 3 min, backdated to the last heartbeat | `set` with `null` on a normal close; `GET` and re-`set` on start |
| 7 | Network lost | Same as 6. Time cut at the last heartbeat. | Re-`set` on reconnect, no replay |
| 8 | Several instances | The last instance where the photographer acted wins; the others get 409 | §6.6 |
| 9 | Published, but `complete` failed | Nothing completes until the call lands | Durable outbox; retry until 200 or a definitive no |
| 10 | Unpublished, then published again | `complete` answers `already_completed` (or completes a step opened meanwhile) | Send `complete` as on every publication; work on it as `non_task` |
| 11 | Item found through Shopify or Central Domain | Resolved by `articleNumber` (the barcode) / `sku` | Send every identifier you have |
| 12 | Item not in Manager | `photography_task` → 404 `ITEM_NOT_FOUND`; `non_task` is accepted without an item link | Use `non_task` |

---

## 10. Delivery order on Manager's side

Each stage is independently deployable. Until a stage ships, its paths return `404 {"detail": "Not Found"}`.

1. Auth, discovery (§5.1), workers (§5.2), pause reasons (§5.3), item status (§5.4).
2. Activity for `photography_task` (§6.2, §6.3, §6.7).
3. Activity for `non_task` (§6.4).
4. `complete` (§7) and `mark-time-inaccurate` (§7a).
5. The heartbeat sweeper (§6.5). Before it ships, a crash leaves time running until the next `set` or clock-out, so send `null` on a normal close from day one.

---

## 11. Checklist for Session Manager

- [ ] Secret `X-API-KEY`; calls are server-side only; 401 → operator alert, no retry.
- [ ] Supplier abstraction: Manager discovery is one supplier, and only `ItemRef` crosses into the activity calls.
- [ ] Admin screens: map each user to a `workerId` (§5.2), and choose the `pauseReasonId`(s) your logic uses (§5.3).
- [ ] A new `instanceId` per app launch; a strictly increasing `sequence` per instance; retries reuse the body and `sequence`.
- [ ] `set` on open, leave, switch, publish→non_task, start and reconnect; `takeOver: true` only on a photographer's action.
- [ ] A heartbeat every 60 s while `current` is not null; act on `ended` as in §6.5; no replay of offline events.
- [ ] Decide `photography_task` vs `non_task` from your own publication knowledge; fall back to `non_task` on `NO_PHOTOGRAPHY_TASK` and `ITEM_NOT_FOUND`.
- [ ] `complete` after **every** successful publication, sent through a durable outbox and retried until definitive; pass `photographyRef`; treat `NO_PHOTOGRAPHY_TASK` as done.
- [ ] `markTimeInaccurate: true` whenever the item's work was not tracked as `photography_task`; `mark-time-inaccurate` (§7a) for later corrections.
- [ ] Item search as the photographer types, from 3 characters, prefix match; show "type more" on `truncated`.
- [ ] Always reconcile your UI to the returned `activity.current`.
- [ ] Visible indicators: "time tracking offline", "continued on another device", "tracking stopped in Manager".
- [ ] Nothing here touches the measuring-tape integration or the shooting-template logic.

---

## 12. Changes from v1

v1 (2026-12-10) was never delivered; this list is for the record.

| § | v1 | v2 | Decision |
|---|---|---|---|
| 5.1 | Whole-value match, exact then case-insensitive; values from 1 character | **Prefix match ignoring case**, from 3 characters, `%`/`_` literal; order exact → case → prefix; `truncated` added; `match.exact` (boolean) replaced by `match.kind` | D14 |
| 7 | `complete` only after the **first** successful publication | `complete` after **every** successful publication; Manager decides whether there is anything to complete | D17 |
| 7 | — | `markTimeInaccurate` in the body, `timeMarkedInaccurate` in the response | D18 |
| 7a | — | New `POST /photography/items/mark-time-inaccurate` | D18 |
| 8, 9 | Scenario 3: never `complete`; scenario 10: send nothing | Both send `complete` on publication; scenario 3 with `markTimeInaccurate: true` | D17, D18 |
