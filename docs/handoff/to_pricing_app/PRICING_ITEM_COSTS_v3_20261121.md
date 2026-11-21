# Beyo Manager → pricing app: item costs contract v3 (2026-11-21)

This is the complete current contract. It replaces v2 (`PRICING_ITEM_COSTS_v2_20261120.md`).
**v3 only adds the `projection` block (section 3).** Everything from v2 is unchanged and repeated
here so this file stands alone.

Release status: v3 goes live with the next backend release that contains it. Until then,
`projection` is absent from responses. Treat a missing key as `null`.

---

## 1. Request

```
GET {base}/api/v1/pricing/item-costs?sku=<sku>
X-API-KEY: <key>
```

`sku`: 1–128 characters. Leading and trailing spaces are trimmed. An exact match wins. Otherwise a
case-insensitive match is used if it's unique.

## 2. Response: costs (unchanged from v2)

```json
{ "ok": true, "warnings": [], "data": {
  "sku": "Ch9-181126",
  "currency": "SEK",
  "expectedSalePrice": {"amount": "15000.00", "updatedAt": "…"} | null,
  "purchaseCost":      {"amount": "1800.00",  "updatedAt": "…"} | null,
  "restorationCost": {
    "amount": "6840.49", "updatedAt": "…", "source": "actual" | "planned",
    "accuracy": {
      "isAccurate": false, "recordedMinutes": "494.28", "estimatedMinutes": "31.07",
      "inaccurateSections": [
        {"name": "assembly", "taskNumber": 1293, "discardedMinutes": "28.37", "estimatedMinutes": "24.73"}
      ]
    } | null
  } | null,
  "otherCosts": {"amount": "3420.00", "updatedAt": "…"} | null,
  "projection": { … } | null
}}
```

Conventions:
- **`null` = not recorded, never zero.**
- Money is a string with two decimals, in `currency`. Values are never converted between currencies.
- Percentages are strings with three decimals (`"15.000"` = 15%).
- Minutes are strings with two decimals.
- Timestamps are ISO 8601 with an offset.

| Field | Meaning |
|---|---|
| `sku` | The SKU as stored. It can differ in case from the request. Use it as the canonical SKU. |
| `currency` | `"SEK" \| "DKK" \| "EUR" \| null`. `null` only when nothing at all is known. |
| `expectedSalePrice` | The retail price set in Beyo Manager. |
| `purchaseCost` | What the item was bought for. |
| `otherCosts` | All cost terms except purchase cost, worked out at the saved `expectedSalePrice`. `null` without a retail price. To work out other costs at any price, use `projection` instead. |
| `restorationCost.amount` | Workshop labour cost in money: minutes × the labour rate. |
| `restorationCost.source` | `actual` = from time recorded on the item's tasks. `planned` = nothing recorded yet, so this is the budget committed for the task. |
| `restorationCost.accuracy` | An object when `actual`, `null` when `planned`. |
| `accuracy.isAccurate` | `true` = no section's timing was marked wrong. |
| `accuracy.recordedMinutes` | Minutes recorded correctly. |
| `accuracy.estimatedMinutes` | Typical minutes used in place of timings marked wrong. |
| `accuracy.inaccurateSections[]` | `name`, `taskNumber`, `discardedMinutes` (thrown away), `estimatedMinutes` (typical counted instead). `estimatedMinutes: null` means the section has no typical yet, so the amount **understates** the real cost. |

---

## 3. `projection` (new in v3)

Everything needed to show where the money goes at **any** retail price, and Beyo Manager's own suggested
price. It works **without a retail price**. It is `null` when the item's category has no cost
configuration in Beyo Manager, or when that configuration uses a different currency from the item.

```json
"projection": {
  "laborRatePerMinute": "13.020833",
  "laborRatePerHour": "781.25",
  "laborCapPercent": "25.000",
  "costTerms": [
    {"name": "Profit",   "type": "percentOfPrice", "percent": "15.000", "amount": null},
    {"name": "VAT",      "type": "percentOfPrice", "percent": "20.000", "amount": null},
    {"name": "Shipping", "type": "fixed",          "percent": null,     "amount": "350.00"},
    {"name": "Purchase", "type": "purchaseCost",   "percent": null,     "amount": "1800.00"}
  ],
  "missingPurchaseCost": false,
  "minimumPrice": "3308.03",
  "typicalTime": {
    "taskNumber": 1293, "minutes": "480.00", "isEstimated": false,
    "sectionsWithoutTypical": 0, "sectionsTotal": 8
  },
  "fromTypicalTime":  {"laborCost": "6250.00", "breakEvenPrice": "25000.00", "suggestedPrice": "25110.00"},
  "fromRecordedTime": {"laborCost": "6840.49", "breakEvenPrice": "27361.96", "suggestedPrice": "27540.00"}
}
```

The numbers are illustrative. The term names are whatever the owner named them in Beyo Manager.

| Field | Meaning |
|---|---|
| `laborRatePerMinute` / `laborRatePerHour` | What one minute (or hour) of workshop time costs for this item's category. |
| `laborCapPercent` | Labour may never take more than this share of the price (25%). |
| `costTerms[]` | Every cost Beyo Manager subtracts from the price, in order. One of them may be a profit percentage. |
| `costTerms[].type` | `percentOfPrice`: `percent` is set and the amount depends on the price. `fixed`: `amount` is set. `purchaseCost`: `amount` is the item's purchase cost, or `null` when it's missing. |
| `missingPurchaseCost` | `true` = a term needs the purchase cost and the item has none. Every price figure below is then `null`. Prompt for the purchase cost. |
| `minimumPrice` | At or above this price, at least some labour is funded. Below it, nothing is left for the work. |
| `typicalTime` | The typical time for the item's **most recent task**: the sum of each section's median, scaled by the item's quantity. `isEstimated: true` = some sections had no typical yet (`sectionsWithoutTypical` of `sectionsTotal`), so this time is too low. `null` = the item has no task. |
| `fromTypicalTime` | **The suggestion the Beyo Manager price screen shows**, identical by construction. Based on the time this kind of work usually takes. `null` when there is no task, no typical time, or a missing purchase cost. |
| `fromRecordedTime` | The same calculation using the restoration cost this item **actually** used (`restorationCost.amount`, `source: "actual"` only). `null` before any time is recorded. |
| `laborCost` | The labour money the price must cover. |
| `breakEvenPrice` | The lowest price whose labour budget covers `laborCost`. |
| `suggestedPrice` | `breakEvenPrice` rounded up to Beyo Manager's price step, about 1–2% of the price. This is the price to propose. |

Suggested display: show `fromTypicalTime.suggestedPrice` as "Suggested". When `fromRecordedTime`
exists, also show "Based on the real time: …". The difference tells the pricer whether this item took
more or less work than usual.

---

## 4. Rules: working out the breakdown at any price

For a price **P** that the pricer types (or the saved `expectedSalePrice`):

1. **Each cost term:**
   - `percentOfPrice`: P × percent ÷ 100
   - `fixed`: its `amount`
   - `purchaseCost`: its `amount`
2. **Left over** = P − the sum of all cost terms.
3. **Labour budget** = the smaller of *left over* and *P × laborCapPercent ÷ 100*.
4. **Extra margin** = left over − labour budget. This is money beyond the labour cap. It's 0 unless
   the cap is what limits the budget.
5. **Covers the work?** Labour budget ≥ `laborCost` (from `fromTypicalTime` or `fromRecordedTime`).
   - Shortfall = laborCost − labour budget, when positive.
   - Time paid for = labour budget ÷ `laborRatePerMinute`, in minutes.
6. **Profit** = the profit term's amount from rule 1. Show the extra margin from rule 4 next to it as
   "additional margin", because it is also money not spent on anything.

Sanity checks the drawer can rely on:
- At `breakEvenPrice`, rule 5 says covered, and one öre less says not covered.
- Below `minimumPrice`, the labour budget is 0 or negative.
- Raising P by 1 SEK raises the labour budget by at most `laborCapPercent`% of 1 SEK. Each
  `percentOfPrice` term grows by its own percent.

**Why the suggestion is often about 4× the labour cost:** with a 25% cap, the labour budget can never be
more than a quarter of the price. Unless the other terms already take more than 75%, the cap is what
decides the price. Then `breakEvenPrice ≈ laborCost ÷ 0.25`, and the rest shows up as profit, other
terms and extra margin.

Rounding: compute each term to the öre, rounding halves to even. Beyo Manager rounds the summed
percentage once instead of each term separately, so a breakdown you compute can differ from its
figures by up to 1 öre per percentage term. **`breakEvenPrice`, `suggestedPrice` and `minimumPrice`
from the response are authoritative.** Don't recompute them.

### Worked example (the numbers from section 3)

P = 25,000 SEK, typical labour 6,250:

| | Amount |
|---|---|
| Profit 15% | 3,750.00 |
| VAT 20% | 5,000.00 |
| Shipping | 350.00 |
| Purchase | 1,800.00 |
| **Left over** | 25,000 − 10,900 = **14,100.00** |
| Labour cap 25% | 6,250.00 |
| **Labour budget** | min(14,100, 6,250) = **6,250.00**, which covers 6,250 |
| **Extra margin** | 14,100 − 6,250 = **7,850.00** |
| Time paid for | 6,250 ÷ 13.020833 = 480 min |

At P = 20,000, the labour budget is min(10,850, 5,000) = 5,000, which leaves a **shortfall of 1,250**
(about 96 min of work unpaid).

---

## 5. Status codes (unchanged from v2)

| Status | Body | Meaning |
|---|---|---|
| 200 | `{"ok": true, "data": {...}}` | Found. Fields can still be `null`. |
| 401 | `{"ok": false, "error": "Unauthorized."}` | Bad, missing or unconfigured key. |
| 404 | `{"ok": false, "error": "Item not found."}` | Unknown SKU. |
| 404 | `{"detail": "Not Found"}` | The route doesn't exist: Beyo Manager is running a release without it. |
| 409 | `{"ok": false, "error": "ITEM_COST_CURRENCY_MISMATCH: …"}` | The item's cost sources use different currencies. |
| 409 | `{"ok": false, "error": "ITEM_SKU_AMBIGUOUS: …"}` | Two items differ only by case. Send the exact spelling. |
| 422 | FastAPI validation body | `sku` missing or empty. |

## 6. Changes for the pricing app

v2 items, if not already done:
- Parse `restorationCost.accuracy`.
- Read the 409 `error` prefix.
- Tell the two 404 bodies apart, including in the health check.
- Use `data.sku` as the canonical SKU.

New for v3:
1. Parse `projection`, all fields nullable. Keep amounts as `Decimal`.
2. A cost drawer that lists `costTerms`, the labour budget, extra margin and covered/shortfall for the
   current price, recomputed with the section 4 rules as the pricer edits the price. Call the
   endpoint again only to refresh, not for every keystroke.
3. Show `fromTypicalTime.suggestedPrice`, and `fromRecordedTime.suggestedPrice` when present. Label
   `typicalTime.isEstimated` and `missingPurchaseCost` clearly.
4. Update the client docstring to v3.

## 7. Test cases (production, once v3 is released)

| SKU | Expect |
|---|---|
| `Ch9-181126` | No retail price. `projection` present with `fromRecordedTime` set. `fromTypicalTime` set if task 1293's sections have typicals. |
| `Ch3-181126` | Retail price set. Both suggestions present. `otherCosts` equals the non-purchase terms at 15,000 under the section 4 rules, within 1 öre per percentage term. |
| An item whose category has no cost configuration | `projection: null`. |

Amounts depend on live data. Assert on shape, `null`-ness and the section 4 identities, not on
exact amounts.
