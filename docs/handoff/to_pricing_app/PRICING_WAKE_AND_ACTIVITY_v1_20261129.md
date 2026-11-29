# Beyo Manager → pricing app: waking production and keeping it awake, v1 (2026-11-29)

This adds two things to the item costs contract. It doesn't change it.
`PRICING_ITEM_COSTS_v3_20261121.md` is still the reference for the request and the response.

1. **Waking:** what to do when Beyo Manager is asleep (section 3).
2. **Activity:** one request header that keeps it awake while a person is pricing (section 2).

---

## 1. Why this exists

Beyo Manager production sleeps to save money. Times are Europe/Stockholm:

| Days | Always awake | Outside those hours |
|---|---|---|
| Mon–Fri | 07:00–20:00 | Sleeps after 30 min with nobody using it |
| Sat–Sun | 10:00–20:00 | Same |

While it sleeps, the server is switched off. An `item-costs` call doesn't reach Beyo Manager at all.
It fails at the edge (CloudFront) with a 502, 503 or 504, or a timeout. A separate service that never
sleeps can report the state and start the server. Waking takes about **2 minutes**.

## 2. Activity header: `X-Beyo-Activity`

Send it on every `item-costs` call **that a person triggered**, for example by searching a SKU, opening an
item or pressing refresh:

```
GET {base}/api/v1/pricing/item-costs?sku=<sku>
X-API-KEY: <key>
X-Beyo-Activity: user
```

- A marked call counts as someone using Beyo Manager. Production won't go to sleep until 30 minutes
  after the last one.
- **Only real user actions.** Anything automatic, such as a health check, a connection test or a prefetch,
  sends `X-Beyo-Activity: background` or no header. Those calls are answered normally but don't keep
  production awake. A call with no header counts as automatic.
- The calls count after the key is accepted: 200, and also 404 (unknown SKU) and 409. A 401 never counts.
- Until the Beyo Manager release that contains this is deployed, the header is ignored. It's safe to send now.

### No automatic calls

The pricing app must **never call Beyo Manager on a timer**: no keep-alives, no periodic refresh, no
background polling of `item-costs`, no scheduled health checks. An open window that nobody is using must
let production sleep. If the person comes back after production went to sleep, their next lookup wakes it
(section 3). That costs them about 2 minutes, which is intended.

The only repeated calls allowed are the `GET /system/status` checks in section 3. They happen while a wake
is in progress and a person is waiting for it, and they stop when it ends.

## 3. Waking

### 3.1 Addresses

| What | Address |
|---|---|
| Item costs (unchanged) | `{base}/api/v1/pricing/item-costs`. The base you use today, normally `https://api-manager.beyoworkaroundtheclock.com` |
| Status | `GET https://manager.beyoworkaroundtheclock.com/system/status` |
| Wake | `POST https://manager.beyoworkaroundtheclock.com/system/wake` |

- The wake and status endpoints are on **`manager.`**, not on `api-manager.`.
  `https://api-manager.beyoworkaroundtheclock.com/system/...` doesn't exist: it returns 404 when production
  is awake and an error when it sleeps.
- Both endpoints are anonymous. **Don't send `X-API-KEY` to them**, or any cookie or token.
- Make these calls from the pricing app's server, the same way you call `item-costs`. These endpoints don't
  send CORS headers, so a browser on another origin can't read them.
- Never cache these responses.

### 3.2 When to wake

Production is asleep or starting when an `item-costs` call gets one of these:

- HTTP **502, 503 or 504**. The body may be HTML from CloudFront rather than JSON, so don't parse it.
- A **connection error or timeout**. Use a timeout of about 15 s on `item-costs`.

While production sleeps, the edge waits about 10 s for the server before answering **504** (measured
2026-11-29). So the first failed lookup takes about 10 s. Show a "Connecting…" state while a call is
pending, so this doesn't look frozen.

Every other status (200, 401, 404, 409, 422) means Beyo Manager is running and answered. Handle those as v3
describes, never by waking.

### 3.3 The status body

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
- Treat a `version` other than `1`, or a `state` you don't know, as an error. Show "Beyo Manager
  unavailable" and stop.
- `phase`: any value other than the four listed counts as `null`.
- `message_code` is only present when `state` is `FAILED`.
- `estimated_remaining_seconds` is a hint, only when `STARTING`. It can be `null`.

| `state` | Meaning | What to do |
|---|---|---|
| `READY` | Running | Send the `item-costs` call again. |
| `STARTING` | Waking up | Show "Starting Beyo Manager…", with `phase` and the estimate if you like. Check `GET /system/status` again after `retry_after_seconds` (about 3 s). |
| `SLEEPING` | Asleep, no wake running | Send `POST /system/wake`, then continue with the body it returns. |
| `FAILED` | The wake failed | Stop checking. Show "Beyo Manager couldn't start" and offer a "Try again" button that sends `POST /system/wake`. Don't retry on your own. `needs_operator` means someone has to look at it: tell the user to contact the Beyo Manager admin. |

Suggested labels for `phase`: `DATABASE` "Starting the database", `SERVER` "Starting the server",
`APPLICATION` "Starting Beyo Manager", `HEALTH_CHECK` "Final checks". For `null`, "Starting…".

### 3.4 The flow

1. The person's lookup fails as in 3.2.
2. Send `POST /system/wake`. It's idempotent: sending it again, or while a wake is already running, starts
   nothing new. Read the returned body with the table in 3.3.
3. While `STARTING`, check `GET /system/status` every `retry_after_seconds`.
4. On `READY`, send the person's `item-costs` call again, still with `X-Beyo-Activity: user`. For the first
   few seconds after `READY` that call can still get a 502. Retry it up to **3 times, 3 s apart**, before
   showing an error. Don't wake again for this.
5. Give up after **15 minutes** without `READY`. Show "Beyo Manager is taking too long to start" and stop
   checking.

Rules:

- **One wake flow at a time.** If several lookups fail together, they all wait on the same flow, and each
  one is retried once it ends.
- **Stop when the person leaves.** If they close the window or the page, stop checking status. Never keep
  checking when nobody is waiting.
- **Errors from the wake service itself:**

  | Response | What to do |
  |---|---|
  | 429 | Rate limit. Wait 5 s, then continue. |
  | 503 `{"error":"unavailable"}`, a 5xx, or a timeout | Wait 5 s, then continue. These count toward the 15-minute limit. |
  | 403 or 404 | Something is misconfigured, for example the wrong host. Stop and show an error. |

- **Wake when you see `SLEEPING`, even mid-flow.** A server that was finishing going to sleep can still
  report `SLEEPING`. Send the wake as the table says. It won't be counted twice.

### 3.5 Pseudocode

```text
lookup(sku):
  r = GET item-costs(sku) with X-API-KEY, X-Beyo-Activity: user, timeout 15 s
  if r is 502/503/504 or connection error/timeout:
      ok = waitUntilReady()          # shared: one flow for all concurrent lookups
      if not ok: return error shown by waitUntilReady
      r = retry GET item-costs up to 3× (3 s apart) while 502/503/504
  return handle r as in contract v3

waitUntilReady():
  body = POST /system/wake
  deadline = now + 15 min
  loop:
    if user left: return false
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

## 4. What you might notice

- A wake between 22:00 and 06:00, or more than 6 wakes in a day, sends the Beyo Manager owner an alert.
  This is expected for late pricing and needs nothing from you.
- During the always-awake hours (section 1) you'll normally never see a wake.

## 5. Tests

Production can't be put to sleep on demand, so test the flow against stubbed responses:

| Case | Expect |
|---|---|
| `item-costs` 502 (HTML body) → wake returns `STARTING` → status `STARTING` ×2 → `READY` → `item-costs` 200 | The person gets the data. Progress shown. Exactly one `POST /system/wake`. |
| Two lookups fail at the same time | One wake flow. Both lookups retried after `READY`. |
| Wake returns `SLEEPING`, next wake returns `STARTING` | Wakes once more, then checks status. |
| Status returns `FAILED` with `needs_operator` | Stops checking. Shows the contact-admin message. No automatic retry. |
| Status returns 429, then `STARTING` | Waits 5 s and continues. |
| `STARTING` for over 15 minutes | Gives up with the "taking too long" message. |
| After `READY`, `item-costs` returns 502 once, then 200 | Retried, no second wake. |
| `item-costs` 401, 404, 409 or 422 | No wake. Handled as in v3. |
| A person's lookup, compared with a health check | The lookup sends `X-Beyo-Activity: user`. The health check sends `background` or nothing. |
| Pricing window open and idle for 1 hour | Zero requests to Beyo Manager. |
| Status body with `version: 2` | Treated as unavailable. |

Live check, any time: `GET https://manager.beyoworkaroundtheclock.com/system/status` returns `READY`
during the always-awake hours.
