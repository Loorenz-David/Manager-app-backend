# A day in the studio: what Session Manager can do with Manager

```
from:       Manager backend (ManagerBeyo-app/backend)
to:         Session Manager backend (the implementation agent in the Session Manager repo)
date:       2026-12-11
companion:  SESSION_MANAGER_INTEGRATION_v2_20261211.md (the contract, in this folder)
status:     Explanatory. The contract is the authority. If this story and the contract ever
            disagree, the contract wins. Every chapter names the contract section it rests on.
manager:    All of Manager's side is built and tested (every stage of contract §10). It is not
            deployed to production yet. Until it is, every path returns 404 "Not Found".
```

The contract tells you what each endpoint accepts and returns. This story shows what those
endpoints let Session Manager achieve. It follows one photographer through one day, in the
order you will meet each situation. Each beat lists what Session Manager sends and what Manager
answers. Manager's own simulator runs every one of these beats against a real Manager server,
and they all pass.

---

## Before: why this exists

Until now a photographer could not start work on an item until Manager had created a product
for it in Shopify. Manager asked a person for the item's type, dimensions and extensions, pushed
a product to Shopify, and only then could Session Manager find that product by SKU and build a
session from it. Photography depended on Shopify, and preparing products was split across two
apps that should own different things.

After this integration:

- **Session Manager** finds the item, collects its properties, chooses the shooting template,
  photographs it, writes the listing and publishes it. It also tells Manager, moment to moment,
  which item the photographer is working on.
- **Manager** keeps what it has always owned: tasks, the Photography working section, worker
  time and item costs. It turns what you tell it into its own step starts, pauses, resumes and
  completions.

You never need to learn how Manager does any of that. You tell it what the photographer is
doing *now*, and it keeps its books.

---

## Setup, once

Before the first photographer logs in, an admin in Session Manager does three things:

1. **Stores the key.** Manager issues a key that belongs only to Session Manager. It goes in your
   secret store and travels in `X-API-KEY` on every call, from your backend only, never from the
   browser. (§3)
2. **Links each photographer to their Manager account.** `GET /photography/workers` lists
   everyone currently in Manager's Photography section. The admin links each Session Manager
   user to a `workerId`, and you store it on the user record. (§4.2, §5.2)
3. **Chooses a pause reason for published-item work.** `GET /photography/pause-reasons` lists
   the personal reasons a photographer may use, for example "Product photos". The admin picks
   one and you store its `pauseReasonId` in your configuration. Manager's pause reasons are
   editable data, so this choice lives with you and not in code. (§5.3)

That is the whole setup.

---

## The day

The photographer is **Noor**. Their Manager id is `usr_N`.

### 08:30: Noor opens Session Manager

Your app starts. It creates a fresh `instanceId` for this launch and starts its `sequence` at 1.

The first thing it does is ask Manager what it currently believes:
`GET /photography/workers/usr_N/activity`. Yesterday Noor closed the app properly, so
`current` is `null` and `ended` is `null`: nothing is running and nothing to explain. (§6.7)

### 08:32: finding the armchair

Noor scans the label on an armchair, or types `T3-2`. Once three characters are typed, you
call `GET /session-manager/items/search?q=T3-2` and get back up to ten matches. Each one has:

- its `sku` and `articleNumber`;
- Manager's category (`Armchair`, major category `seat`) as a hint for your template choice;
- the current upholstery (`Velvet Moss`, with a swatch image);
- a preview photo.

Noor recognises the chair from the photo and the fabric and taps it. If more than ten items
matched, `truncated` is `true` and you ask them to type more. (§5.1)

The preview photo is only for recognising the chair. You do not keep it: you are about to take
better ones.

The dimensions, extension type and extension count are **not** in this answer. You collect them
yourself, with the measuring-tape flow, exactly as you planned. Nothing in this integration
touches that.

### 08:35: opening the session

Optionally, before opening, you ask `GET /photography/items/status?itemId=itm_A`. Manager says
`open`: the chair's task already has a Photography step waiting, and the answer includes its
`photographyRef`. You could show "Photography task found" on the session screen. (§5.4)

Noor opens the session. You send one call:

```
PUT /photography/workers/usr_N/activity
{ instanceId, sequence: 1, intent: "set", takeOver: true,
  activity: { kind: "photography_task", item: { itemId, sku, articleNumber } } }
```

You chose `photography_task` because **you** know the chair has never been published. Manager
answers `applied: "started"`. (§6.2, §6.3)

On Manager's side, in one transaction:

- Noor was not clocked in yet, so Manager clocks them in, as it would if they started a task in
  Manager's own worker app.
- Noor's colleague Sam had been on this Photography step yesterday and left it running. Manager
  first pauses it on **Sam's** account, so Sam's time stops at this instant, then gives the step
  to Noor.
- The step starts, and Noor's time begins counting toward the chair's Photography cost.

You never saw any of that, and you do not need to.

From now on, **every 60 seconds** while something is running, you send the same body with
`intent: "heartbeat"` and the next `sequence`. Manager answers `unchanged`. (§6.5)

### 09:20: a sofa that was already "finished"

Noor wants to photograph a sofa between shots of the chair. In Manager, the sofa's restoration
is complete and its task is marked READY, but it has never been published.

The status call says `addable`. You send one `set` naming the sofa, as a `photography_task`.
There is **no** separate pause call for the chair first. Manager pauses the chair (with its
standard "changed active item" reason, which you never send), adds a Photography step to the
sofa's task, puts that task back to work and starts the step. The answer is `applied: "switched"`.
(§6.3 step 3, §8 "A READY, unpublished item")

Time was never running on two items, and never on none.

### 09:50: back to the chair

Noor returns to the chair. One `set` names it again: the sofa pauses and the chair resumes,
`switched`. Switching back and forth all day costs nothing and leaves clean records. (§8 rows 4–5)

### 10:40: the chair is published

Your publishing pipeline creates the product, and it succeeds. **In the same database
transaction** that records the successful publication, you write an outbox row:
"tell Manager that `itm_A` was published". A failed publication writes no row. (§7, scenario 9)

The outbox sends:

```
POST /photography/items/complete
{ workerId: "usr_N", item: { itemId, … }, photographyRef, markTimeInaccurate: false }
```

`markTimeInaccurate` is `false` because Noor's work on the chair *was* tracked as
`photography_task` time, so it is real. Manager completes the Photography step and credits the
final minutes to Noor. That was the task's last open step, so the task becomes READY. The answer
is `result: "completed"`, `task: { state: "ready" }`.

The activity also ends on Manager's side with `ended.reason: "completed"`. The step is done, so
there is nothing left to record time against.

If the outbox call had timed out, it would simply have retried. A repeat answers
`already_completed`, so retrying forever is safe.

### 10:45: still working on the chair, now as published-item work

Noor notices a typo in the listing and re-shoots one detail. The chair is published now, so you
send a `set` with `kind: "non_task"`, the chair as the item, and your configured
`pauseReasonId`. The answer is `started`. (§6.4)

Manager records this as non-task time under "Product photos", described as
`photographing A-104233`. It does **not** reopen the completed Photography step. When Noor
republishes, the outbox sends `complete` again (you send it after *every* successful
publication) and gets `already_completed`, which counts as success. (§7, §8 rows 7–8)

### 11:15: a dining chair the old workflow published

Next is a dining chair that went through the old Shopify flow last month. It is published, but
in Manager its Photography step was never closed.

You know it is published, so you send `non_task`, and Manager leaves the open step alone. When
Noor republishes it, your `complete` carries `markTimeInaccurate: true`. The work was booked as
non-task time, so the step itself holds no real Photography minutes. Manager completes the step
and keeps its empty time out of its typical-time statistics, so it never learns that
photographing a chair takes zero minutes. The item's cost uses the typical Photography time
instead. (§7 "Accurate time", scenario 3)

### 11:30: an item Manager has never seen

A lamp from a Shopify-only supplier has no record in Manager. If you try `photography_task`,
Manager answers 404 `ITEM_NOT_FOUND`. An item that *is* in Manager but has no task that can take
Photography answers 409 `NO_PHOTOGRAPHY_TASK` instead.

In both cases you send the same `set` again as `non_task` with every identifier you have
(`sku`, plus the barcode as `articleNumber`). Manager accepts it without an item link and
describes the time with your identifiers. Noor's time is still on the books. (§6.8,
scenarios 1, 11 and 12)

An item found through Shopify that **does** exist in Manager works like any other: Manager
matches it by `articleNumber`, which is the barcode, or by `sku`.

### 11:42: the Wi-Fi drops

The studio network goes down at 11:42. Your last heartbeat landed at 11:41:40. Your app keeps
trying every 60 seconds and shows "time tracking offline". It does **not** queue the missed
heartbeats to replay later.

Manager heard nothing for three minutes. Within about a minute after that, its sweeper stops
the activity **as of 11:41:40**, the last moment it knew Noor was there. At most three
unconfirmed minutes are ever at stake, and they are cut rather than guessed.

At 11:55 the network is back. Your next heartbeat answers `applied: "ended"` with
`ended.reason: "connection_lost"`. Noor is still in the session, so you send a `set`
(`takeOver: false`) and get `resumed`. Time runs again from 11:55. (§6.5)

A crash looks the same to Manager. On restart you `GET` the activity, see `connection_lost`, and
send a `set` for whatever Noor reopens.

### 12:10: a request that timed out

Noor switches items and your `set` with sequence 31 times out. You do not know whether it
landed, so you resend **exactly the same body with sequence 31**. It had landed, so Manager
answers `stale_ignored`, and `activity.current` shows the new item already running. Nothing
was applied twice. (§6.8)

Rule of thumb: always reconcile your screen to `activity.current` in the answer. Manager's view
is the authoritative one.

### 13:30: the other studio's tablet

After lunch Noor works in the second studio and opens an item on the tablet there. That tablet
runs its own `instanceId`, and its `set` carries `takeOver: true` because Noor just acted. The
answer is `switched`, and the second tablet now owns Noor's activity.

The first tablet, still open in the other room, sends its next heartbeat and gets 409
`INSTANCE_SUPERSEDED`. It shows "continued on another device" and stops heartbeating. An
automatic re-sync from a forgotten tab can never pull the time back. Only a `set` with
`takeOver: true`, which you send only when the photographer acts, can. (§6.6)

### 14:15: someone changed things in Manager

Noor's team lead pauses Noor's Photography step from Manager's own app. Noor's next heartbeat
answers `ended` with reason `changed_in_manager`. Manager never restarts work on a heartbeat.

You show "tracking was stopped in Manager" and ask Noor whether they are continuing. If they
confirm, you send a `set` with `takeOver: true`. The same happens if Noor clocks out from the
worker app, or the task is deleted. (§6.5)

### 15:00: "I left that running on the wrong item"

Noor realises that most of the 09:20 sofa session went on fixing a camera fault, not on
photographing the sofa, so its recorded Photography time is wrong. You call `POST /photography/items/mark-time-inaccurate`
with the sofa's `photographyRef`. Manager answers `marked`. It keeps the records, because
nothing is deleted, but leaves that step's time out of its statistics and uses the typical time
for the sofa's cost. A second call answers `already_marked`. There is no unmark through the
integration; a manager does that in Manager. (§7a)

### 17:30: closing the app

Noor closes Session Manager. You send a `set` with `activity: null` and get `paused`. Tomorrow
morning's `GET` finds nothing running and nothing ended. If Noor had just shut the laptop, the
sweeper would have stopped the time at the last heartbeat, exactly as at 11:42. (§6.5)

---

## What Manager did with Noor's day

Every minute above landed in Manager's **existing** records, the same ones its own worker app
writes. Nothing new had to be taught to its reports:

- **Item costs.** Each item's Photography time is now real measured time, by the photographer
  who did it, and no longer only an estimate.
- **Typical times.** Accurate Photography steps feed Manager's typical times. Steps marked
  inaccurate stay out, so one bad session cannot skew them.
- **Task lifecycle.** READY items went back to work for photography and returned to READY when
  photography completed, by Manager's own rules.
- **Noor's shift.** The clock-in, every task, and the published-item time under "Product photos"
  appear on Noor's timeline as if they had used the worker app.
- **Other people's time.** Sam's left-running step stopped when Noor took it over. A manager
  pausing Noor's step was respected, never silently undone.

---

## What Session Manager never had to know

Look back at the day. Session Manager never touched any of these:

- Manager's task states or step states, or how a READY task reopens;
- Manager's pause-reason ids, except the one your admin chose once;
- how steps are assigned or reassigned, or the "one running task per worker" rule;
- clock-ins, shifts, or how a step's time is split;
- any time computed on your clock. Manager uses its own receive time for every record.

You decided three things all day: which item, whether it is published (`photography_task` or
`non_task`), and when a publication succeeded. Manager decided everything else.

---

## And later

Manager's item search (`/session-manager/items/*`) is **transitional**. When Central Domain
starts supplying items, that search goes away and you find items there instead. Nothing else in
this story changes: you keep naming items with `ItemRef` (`sku`, `articleNumber`, and later a
Central Domain id, added without breaking existing callers). The activity, `complete` and
`mark-time-inaccurate` calls stay, because Manager stays the owner of worker time and
Photography tasks. (§0, §4.1)

---

## Where each beat lives in the contract

| Beat | Contract |
|---|---|
| Key, workers, pause reason | §3, §5.2, §5.3 |
| Search as the photographer types | §5.1 |
| Status before opening | §5.4 |
| Open, switch, leave (`set`) | §6.2, §6.3, §8 |
| Heartbeat, Wi-Fi loss, crash, changes in Manager | §6.5 |
| Retry with the same `sequence` | §6.8 |
| Second tablet | §6.6 |
| Published-item work (`non_task`) | §6.4 |
| Item missing or no usable task | §6.8, §9 rows 1 and 12 |
| Publication → `complete` through an outbox | §7, §9 row 9 |
| Inaccurate time, at completion or later | §7, §7a |
| Checklist | §11 |
