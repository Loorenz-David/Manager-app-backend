# Handoff to Session Manager — waking Manager and keeping it awake (v1)

```
from:       Manager backend (ManagerBeyo-app/backend)
to:         Session Manager backend (the implementation agent in the Session Manager repo)
version:    v1 — 2026-12-11
adds to:    SESSION_MANAGER_INTEGRATION_v2_20261211.md. It does NOT change it: every request,
            response and error there stays as it is. This file adds what to do when Manager is
            asleep (§3), and one request header that keeps it awake while a photographer works (§2).
status:     PUBLISHED 2026-12-11. Never edited; a later change ships as v2 of this file.
manager:    The header is read from the Manager release that also ships the v2 endpoints. The
            wake service (§3) is already live.
```

---

## 1. Why this exists

Manager's production server sleeps to save money. Times are Europe/Stockholm:

| Days | Always awake | Outside those hours |
|---|---|---|
| Mon–Fri | 07:00–20:00 | Sleeps after 30 min with nobody using Manager |
| Sat–Sun | 10:00–20:00 | Same |

While it sleeps, the server is switched off. A call to any `/api/v1/...` path does not reach Manager at
all: it fails at the edge with a 502, 503 or 504, or a timeout. A separate service that never sleeps can
report the state and start the server. Waking takes about **2 minutes**.

So two things matter to you:

1. **Your calls must count as "someone is using Manager"** while a photographer works, or Manager can go
   to sleep in the middle of a session outside the hours above (§2).
2. **When Manager is asleep, you wake it** before retrying (§3).

During the always-awake hours you will normally never see either.

---

## 2. Activity header: `X-Beyo-Activity`

```
X-Beyo-Activity: user          a photographer is working or just acted
X-Beyo-Activity: background    anything automatic
```

Manager counts a call as activity only after it accepted your key, and only on an answer that did or
found something: **200, 404 or 409**. A 401, a 422 or a 5xx never counts. A counted call keeps Manager
awake for 30 more minutes.

### 2.1 What to send on each call

| Call (contract v2) | Send | Counts when |
|---|---|---|
| `PUT …/activity`, both `set` and `heartbeat` | `user` | The answer is 200 and Manager is recording, or just changed what it records. **An `applied: "ended"` answer does not count** (Manager is recording nothing), and neither does any refusal (409 `INSTANCE_SUPERSEDED` included). |
| `GET /session-manager/items/search` while the photographer types | `user` | 200 |
| `GET /photography/items/status` shown to the photographer | `user` | 200, 404, 409 |
| `GET …/activity` on app start or reconnect, when the photographer opened the app | `user` | 200, 404 |
| `GET /photography/workers`, `GET /photography/pause-reasons` from an admin screen | `user` | 200 |
| `POST /photography/items/complete` **from your outbox** | **`background`** | never |
| `POST /photography/items/mark-time-inaccurate` because the photographer pressed something | `user` | 200, 404, 409 |
| The same, from your outbox or a job | **`background`** | never |
| Any health check, connection test or prefetch | `background` | never |

**Mind the defaults.** A call without the header counts as automatic if it is a GET, but as a person if
it is a PUT or POST. So always send `background` explicitly on automatic writes, such as your outbox.

### 2.2 The effect

- **While a session is open, the 60-second heartbeats (contract v2 §6.5) keep Manager awake.** They only
  flow while Manager is recording something for the photographer, so Manager stays up exactly while it is
  keeping their time.
- **Once the photographer closes the session** (`activity: null`, contract v2 §6.5), the heartbeats stop.
  Manager may sleep 30 minutes later, outside the always-awake hours.
- A heartbeat answered `ended` does not keep Manager awake. If you keep heartbeating after `ended`, which
  contract v2 already says not to do, Manager can still go to sleep.

### 2.3 No other timed calls

Apart from heartbeats while a session is open, Session Manager must **never call Manager on a timer**:
no keep-alives, no periodic refresh of search or status, no scheduled health checks. The repeated
`GET /system/status` checks in §3 are the only exception, and only while a wake is in progress.

---

## 3. Waking

### 3.1 Addresses

| What | Address |
|---|---|
| Contract v2 calls (unchanged) | `https://api-manager.beyoworkaroundtheclock.com/api/v1/...` |
| Status | `GET https://manager.beyoworkaroundtheclock.com/system/status` |
| Wake | `POST https://manager.beyoworkaroundtheclock.com/system/wake` |

- The wake and status endpoints are on **`manager.`**, not on `api-manager.`. A `/system/...` path on
  `api-manager.` does not exist.
- Both are anonymous. **Do not send `X-API-KEY`** to them, nor any cookie or token.
- Call them from the Session Manager backend, like every other Manager call. They send no CORS headers.
- Never cache their responses.

### 3.2 When Manager is asleep

A contract v2 call means Manager is asleep or starting when it gets:

- HTTP **502, 503 or 504**. The body may be HTML from the edge, not JSON, so don't parse it; or
- a **connection error or timeout**. Use a timeout of about 15 s on Manager calls.

While Manager sleeps, the edge waits about 10 s before answering 504, so the first failed call takes
about 10 s. Show a "Connecting…" state while a call is pending.

Every other answer (200, 401, 404, 409, 422) means Manager is running and answered: handle it as contract
v2 says, never by waking. A `404 {"detail": "Not Found"}` still means "this route is not deployed yet"
(contract v2 §2), not "asleep".

### 3.3 Which calls may wake Manager

| Call | On 502/503/504 or timeout |
|---|---|
| Anything a photographer is waiting for: search, status, the startup `GET …/activity`, a `set` | **Wake** (§3.5), then retry |
| A heartbeat | **Wake**: a heartbeat only flows while a session is open, so a photographer is working |
| An **outbox** delivery (`complete`, `mark-time-inaccurate` in the background) | **Never wake.** Keep the outbox's own backoff (contract v2 §7). It is delivered once Manager is up again: at the latest when the always-awake hours start, or when a photographer next works. |

### 3.4 The status body

`POST /system/wake` (202) and `GET /system/status` (200) return the same body:

```json
{
  "version": 1,
  "state": "READY" | "SLEEPING" | "STARTING" | "FAILED",
  "phase": "DATABASE" | "SERVER" | "APPLICATION" | "HEALTH_CHECK" | null,
  "retry_after_seconds": 3,
  "estimated_remaining_seconds": 95 | null,
  "message_code": "app_start_failed"
}
```

- Ignore unknown extra keys.
- Treat a `version` other than `1`, or a `state` you don't know, as an error: show "Manager unavailable"
  and stop.
- `phase`: any value other than the four listed counts as `null`.
- `message_code` is only present when `state` is `FAILED`.
- `estimated_remaining_seconds` is a hint, only when `STARTING`, and may be `null`.

| `state` | Meaning | What to do |
|---|---|---|
| `READY` | Running | Retry the call that failed. |
| `STARTING` | Waking up | Show "Starting Manager…", with `phase` and the estimate if you like. Check `GET /system/status` again after `retry_after_seconds` (about 3 s). |
| `SLEEPING` | Asleep, no wake running | Send `POST /system/wake`, then continue with the body it returns. |
| `FAILED` | The wake failed | Stop checking. Show "Manager couldn't start" and offer a "Try again" button that sends `POST /system/wake`. Don't retry on your own. With `needs_operator`, tell the photographer to contact the Manager admin. |

Suggested labels for `phase`: `DATABASE` "Starting the database", `SERVER` "Starting the server",
`APPLICATION` "Starting Manager", `HEALTH_CHECK` "Final checks"; for `null`, "Starting…".

### 3.5 The flow

1. A call fails as in §3.2, and §3.3 says it may wake.
2. Send `POST /system/wake`. It is idempotent: sending it again, or while a wake is already running,
   starts nothing new. Read the returned body with the table in §3.4.
3. While `STARTING`, check `GET /system/status` every `retry_after_seconds`.
4. On `READY`, retry the failed call. For the first few seconds after `READY` it can still get a 502:
   retry it up to **3 times, 3 s apart**, before showing an error. Don't wake again for this.
5. Give up after **15 minutes** without `READY`. Show "Manager is taking too long to start" and stop.

Rules:

- **One wake flow at a time** for the whole Session Manager backend. If several calls fail together
  (several photographers, or a heartbeat and a `set`), they all wait on the same flow, and each is
  retried once it ends.
- **Stop when nobody is waiting.** If the photographer closes the app or the session, stop checking.
- **Wake when you see `SLEEPING`, even mid-flow.** It is not counted twice.
- **Errors from the wake service itself:**

  | Response | What to do |
  |---|---|
  | 429 | Rate limit. Wait 5 s, then continue. |
  | 503 `{"error":"unavailable"}`, another 5xx, or a timeout | Wait 5 s, then continue. These count toward the 15 minutes. |
  | 403 or 404 | Misconfigured, for example the wrong host. Stop and show an error. |

### 3.6 How this fits contract v2

- **Retrying the failed call.** Retry it **with the same body and the same `sequence`**, exactly as
  contract v2 §6.8 says for a 5xx. Because Manager may have applied a call just before going down, the
  retry can answer `stale_ignored`; that is the normal, safe outcome. If a newer `set` was created during
  the wake, send the newer one and drop the old one (§6.8).
- **Heartbeats during a wake.** Don't send them while the wake flow runs; it already stands for this
  photographer. After `READY`, send the next heartbeat on the normal rhythm.
- **Time while Manager was asleep is not recorded.** Manager records time from the moment it receives
  your call, by its own clock (contract v2 §2). If a photographer opens a session while Manager is
  asleep, their time starts when the `set` lands after `READY`, about 2 minutes later. If Manager was
  down while a session was open, the heartbeat after `READY` may answer `ended` with
  `connection_lost`; handle it as contract v2 §6.5 says (send a `set`).
- **Photography is never blocked.** While Manager wakes, the photographer keeps working. Show "Starting
  Manager… time tracking starts when it is ready", and the "time tracking offline" indicator from contract
  v2 §11 if it fails.

### 3.7 Pseudocode

```text
call(request, mayWake):                       # request carries X-API-KEY and X-Beyo-Activity
  r = send(request), timeout 15 s
  if r is 502/503/504 or connection error/timeout:
      if not mayWake: return RETRY_LATER       # outbox: keep its own backoff, never wake
      ok = waitUntilReady()                    # shared: one flow for the whole backend
      if not ok: return error shown by waitUntilReady
      r = resend(request) up to 3× (3 s apart) while 502/503/504   # same body, same sequence
  return handle r as in contract v2

waitUntilReady():
  body = POST /system/wake
  deadline = now + 15 min
  loop:
    if nobody is waiting: return false
    if now > deadline: show "taking too long"; return false
    switch body.state:
      READY:    return true
      FAILED:   show failure (+ "Try again"); return false
      SLEEPING: body = POST /system/wake
      STARTING: show progress(body.phase, body.estimated_remaining_seconds)
                sleep(body.retry_after_seconds or 3)
                body = GET /system/status
    (429 / 5xx / timeout from either call → sleep 5 s, repeat the same call)
```

---

## 4. What you might notice

- A wake between 22:00 and 06:00, or more than 6 wakes in a day, sends the Manager owner an alert. That is
  expected for late work and needs nothing from you.
- During the always-awake hours (§1) you will normally never wake Manager.

---

## 5. Tests

Production cannot be put to sleep on demand, so test against stubbed responses:

| Case | Expect |
|---|---|
| A `set` gets 502 (HTML body) → wake `STARTING` → status `STARTING` ×2 → `READY` → the `set` again | 200. Progress shown. Exactly one `POST /system/wake`. The retry has the same body and `sequence`. |
| The retried `set` answers `stale_ignored` | Treated as success; the UI follows `activity.current`. |
| A heartbeat and a search fail together | One wake flow; both retried after `READY`. |
| An outbox `complete` gets 504 | No wake. The outbox retries later with its own backoff. |
| Wake returns `SLEEPING`, the next wake returns `STARTING` | Wakes once more, then checks status. |
| Status returns `FAILED` with `needs_operator` | Stops checking; shows the contact-admin message; no automatic retry. |
| Status returns 429, then `STARTING` | Waits 5 s and continues. |
| `STARTING` for over 15 minutes | Gives up with the "taking too long" message. |
| After `READY`, the call gets 502 once, then 200 | Retried; no second wake. |
| A call gets 401, 404, 409 or 422 | No wake; handled as contract v2 says. |
| Headers | Activity PUTs, and searches, status and startup GETs a person triggered, send `user`. Outbox posts and health checks send `background`. |
| The photographer closes the session and the app stays open for an hour | Zero calls to Manager after the `activity: null` call. |
| Status body with `version: 2` | Treated as unavailable. |

Live check, any time: `GET https://manager.beyoworkaroundtheclock.com/system/status` returns `READY`
during the always-awake hours.

---

## 6. Checklist additions to contract v2 §11

- [ ] `X-Beyo-Activity: user` on every activity PUT, and on every GET a person triggered.
- [ ] `X-Beyo-Activity: background` on outbox deliveries and on anything automatic.
- [ ] No timed calls except heartbeats while a session is open, and status checks during a wake.
- [ ] 502/503/504 or a timeout → one shared wake flow, then retry the same body and `sequence`.
- [ ] Outbox deliveries never wake Manager.
- [ ] "Starting Manager…" while waking; photography continues meanwhile.
