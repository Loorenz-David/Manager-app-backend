"""refresh_wood_purchase_costs

One-off refresh, asked for by the owner on 2026-12-01: every live wood item takes
its purchase cost from the purchase app again. `d9a4b7e2c5f1` only filled items
that had no purchase cost; since then prices were added or changed in the purchase
app after items were created (for example 0002082, priced there 40 minutes after
that backfill ran), and Beyo Manager never picks such changes up by itself.

Candidates: live wood items (`item_major_category_snapshot = 'wood'`) with an
article number, whatever their current purchase cost. Each distinct article
number is looked up once against the purchase app partner API, several at a
time. The purchase price is converted to SEK minor with the lookup's rates and
multiplied by the item's quantity, the same total the task forms send.

An item is written only when the purchase app has a price and it differs from
the item's current purchase cost. The purchase app is the source of truth here,
so a different value entered by hand is replaced. When the purchase app has no
price, or does not know the article, the item keeps what it has: nothing is ever
cleared.

Writes follow the valuation chain (`write_item_valuation_chain_in_session`): the
current valuation, if any, is superseded and a new one keeps its expected sale
price and carries the new purchase cost. Under a row lock at write time the
current purchase cost must still be the one read at the start; if someone changed
it while this job ran, their value wins. Each item is written in its own
savepoint, so one refused item never costs the others. Only the purchase cost is
touched: no properties, no other category.

Like `d9a4b7e2c5f1`, this never fails the release over the purchase API: without
a key, on an auth refusal, or for items the API cannot answer, it writes what it
can and prints a summary. Rates and status handling are a frozen copy, so later
changes to the lookup module cannot break a cold build of the migration chain.

Downgrade is a no-op: the written valuations are ordinary history rows, and the
superseded ones still hold the previous values.

Hand-written.

Revision ID: f2c8d4a6b9e1
Revises: d9a4b7e2c5f1
Create Date: 2026-12-01 10:00:00.000000
"""

from __future__ import annotations

import logging
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Sequence, Union
from urllib.parse import quote

import httpx
import sqlalchemy as sa
from alembic import context, op
from sqlalchemy.exc import IntegrityError
from ulid import ULID


revision: str = "f2c8d4a6b9e1"
down_revision: Union[str, None] = "d9a4b7e2c5f1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_PURCHASE_API_BASE = "https://api.beyovintage.se"
# Frozen copy of services/queries/items/lookup/purchase_api.py as of this release.
_PURCHASE_PRICE_TO_SEK_RATE = {
    "DKK": Decimal("1.5"),
    "EUR": Decimal("11"),
    "SEK": Decimal("1"),
}
_SEK = "swedish_krona"
_PARALLEL_LOOKUPS = 8
_RETRIES = 2
_TIMEOUT = httpx.Timeout(8.0, connect=3.0)


class _ApiRefused(Exception):
    """The API refused the key itself; every further call would fail the same way."""


def _say(message: str) -> None:
    print(f"[refresh_wood_purchase_costs] {message}", flush=True)


def _sek(minor: int) -> str:
    return f"{Decimal(minor) / 100:,.2f} SEK"


def _api_key() -> str | None:
    from beyo_manager.config import settings

    return (settings.beyo_vintage_api_key or "").strip() or None


def _same_article(left: str, right: str) -> bool:
    def norm(value: str) -> str:
        return value.replace(" ", "").upper()

    return norm(left) == norm(right)


def _lookup(client: httpx.Client, api_key: str, article_number: str) -> tuple[str, dict | None]:
    url = f"{_PURCHASE_API_BASE}/api/partner/items/{quote(article_number, safe='')}"
    for attempt in range(_RETRIES + 1):
        retry = attempt < _RETRIES
        try:
            response = client.get(url, headers={"X-Partner-Key": api_key})
        except httpx.HTTPError:
            if retry:
                time.sleep(0.5 * (attempt + 1))
                continue
            return "api_error", None
        status = response.status_code
        if status in (401, 403):
            raise _ApiRefused(f"HTTP {status}")
        if status == 404:
            return "not_in_purchase_app", None
        if status == 400:
            return "invalid_article_number", None
        if status == 429 or status >= 500:
            if retry:
                time.sleep(0.5 * (attempt + 1))
                continue
            return "api_error", None
        if status >= 400:
            return "api_error", None
        try:
            body = response.json()
        except ValueError:
            return "api_error", None
        if not body.get("success"):
            return "not_in_purchase_app", None
        return "ok", body.get("data") or {}
    return "api_error", None


def _unit_price_sek_minor(data: dict) -> tuple[str, int | None]:
    price = data.get("purchase_price")
    if price is None:
        return "no_purchase_price", None
    rate = _PURCHASE_PRICE_TO_SEK_RATE.get(str(data.get("currency") or "").strip().upper())
    if rate is None:
        return "unsupported_currency", None
    try:
        minor = Decimal(str(price)) * rate * 100
    except ArithmeticError:
        return "unparsable_price", None
    value = int(minor.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    if value < 0:
        return "unparsable_price", None
    return "ok", value


def _candidates(bind) -> list[sa.Row]:
    return bind.execute(
        sa.text(
            """
            SELECT i.client_id, i.workspace_id, btrim(i.article_number) AS article_number, i.quantity,
                   v.purchase_cost_minor AS current_purchase_minor, v.currency AS current_currency
              FROM items AS i
              LEFT JOIN item_valuations AS v
                     ON v.item_id = i.client_id
                    AND v.superseded_at IS NULL
                    AND v.is_deleted = false
             WHERE i.is_deleted = false
               AND i.item_major_category_snapshot = 'wood'
               AND nullif(btrim(i.article_number), '') IS NOT NULL
             ORDER BY i.created_at
            """
        )
    ).all()


def _workspace_admins(bind, workspace_ids: set[str]) -> dict[str, tuple[str, str]]:
    rows = bind.execute(
        sa.text(
            """
            SELECT DISTINCT ON (m.workspace_id) m.workspace_id, m.user_id, u.username
              FROM workspace_memberships AS m
              JOIN workspace_roles AS wr ON wr.client_id = m.workspace_role_id
              JOIN roles AS r ON r.client_id = wr.role_id
              JOIN users AS u ON u.client_id = m.user_id
             WHERE m.is_active = true
               AND r.name = 'admin'
               AND m.workspace_id = ANY(:workspace_ids)
             ORDER BY m.workspace_id, m.joined_at NULLS LAST, m.client_id
            """
        ),
        {"workspace_ids": list(workspace_ids)},
    ).all()
    return {row.workspace_id: (row.user_id, row.username) for row in rows}


def _plan(item, status: str, data: dict | None) -> tuple[str, int | None]:
    """(outcome, new total purchase cost in SEK minor). The total is set only for "write"."""
    if status != "ok":
        return status, None
    returned = str((data or {}).get("article_number") or "").strip()
    if returned and not _same_article(returned, item.article_number):
        return "article_number_mismatch", None
    price_status, unit_minor = _unit_price_sek_minor(data or {})
    if unit_minor is None:
        return price_status, None
    if item.quantity < 1:
        return "non_positive_quantity", None
    if item.current_currency is not None and item.current_currency != _SEK:
        return "valuation_not_in_sek", None
    total = unit_minor * item.quantity
    if item.current_purchase_minor == total:
        return "unchanged", None
    return "write", total


def _write(bind, *, item, purchase_cost_minor: int, created_by_id: str, now: datetime) -> str:
    """Advance one item's valuation chain. Returns the outcome."""
    with bind.begin_nested():
        current = bind.execute(
            sa.text(
                """
                SELECT client_id, expected_sale_price_minor, purchase_cost_minor, currency
                  FROM item_valuations
                 WHERE item_id = :item_id AND superseded_at IS NULL AND is_deleted = false
                   FOR UPDATE
                """
            ),
            {"item_id": item.client_id},
        ).first()
        current_purchase = current.purchase_cost_minor if current is not None else None
        if current_purchase != item.current_purchase_minor:
            return "changed_meanwhile"
        if current is not None and current.currency != _SEK:
            return "valuation_not_in_sek"

        new_id = f"ival_{ULID()}"
        if current is not None:
            bind.execute(
                sa.text("UPDATE item_valuations SET superseded_at = :now WHERE client_id = :id"),
                {"now": now, "id": current.client_id},
            )
        bind.execute(
            sa.text(
                """
                INSERT INTO item_valuations
                    (client_id, workspace_id, item_id, expected_sale_price_minor,
                     purchase_cost_minor, currency, created_at, created_by_id, is_deleted)
                VALUES (:id, :workspace_id, :item_id, :expected, :purchase,
                        :currency, :now, :created_by_id, false)
                """
            ),
            {
                "id": new_id,
                "workspace_id": item.workspace_id,
                "item_id": item.client_id,
                "expected": current.expected_sale_price_minor if current is not None else None,
                "purchase": purchase_cost_minor,
                "currency": _SEK,
                "now": now,
                "created_by_id": created_by_id,
            },
        )
        if current is not None:
            bind.execute(
                sa.text("UPDATE item_valuations SET superseded_by_id = :new_id WHERE client_id = :id"),
                {"new_id": new_id, "id": current.client_id},
            )
    return "written"


def upgrade() -> None:
    if context.is_offline_mode():
        _say("offline (--sql) mode: skipped; this refresh needs the purchase API.")
        return

    bind = op.get_bind()
    candidates = _candidates(bind)
    if not candidates:
        _say("no wood items with an article number; nothing to do.")
        return

    api_key = _api_key()
    if api_key is None:
        _say(f"BEYO_VINTAGE_API_KEY is not set: skipped all {len(candidates)} wood item(s).")
        return

    admins = _workspace_admins(bind, {row.workspace_id for row in candidates})
    articles = sorted({row.article_number for row in candidates})
    _say(f"looking up {len(articles)} article number(s) for {len(candidates)} wood item(s)…")

    started = time.monotonic()
    # httpx logs every request at INFO; hundreds of lines would push this
    # migration's summary out of the deploy log the release shows.
    httpx_logger = logging.getLogger("httpx")
    previous_level = httpx_logger.level
    httpx_logger.setLevel(logging.WARNING)
    try:
        with httpx.Client(timeout=_TIMEOUT) as client, ThreadPoolExecutor(_PARALLEL_LOOKUPS) as pool:
            results = dict(zip(articles, pool.map(lambda a: _lookup(client, api_key, a), articles)))
    except _ApiRefused as exc:
        _say(f"the purchase API refused the key ({exc}); nothing written. Check BEYO_VINTAGE_API_KEY.")
        return
    finally:
        httpx_logger.setLevel(previous_level)
    _say(f"lookups done in {time.monotonic() - started:.1f}s.")

    outcomes: Counter[str] = Counter()
    unanswered: list[str] = []
    filled = replaced = 0
    filled_minor = replaced_before_minor = replaced_after_minor = 0
    now = datetime.now(timezone.utc)
    for item in candidates:
        status, data = results[item.article_number]
        outcome, total = _plan(item, status, data)
        if outcome == "api_error":
            unanswered.append(item.article_number)
        if outcome == "write" and total is not None:
            admin = admins.get(item.workspace_id)
            if admin is None:
                outcome = "no_workspace_admin"
            else:
                try:
                    outcome = _write(
                        bind, item=item, purchase_cost_minor=total, created_by_id=admin[0], now=now
                    )
                except IntegrityError:
                    outcome = "refused_by_database"
            if outcome == "written":
                if item.current_purchase_minor is None:
                    filled += 1
                    filled_minor += total
                else:
                    replaced += 1
                    replaced_before_minor += item.current_purchase_minor
                    replaced_after_minor += total
        outcomes[outcome] += 1

    written_by = ", ".join(sorted({username for _, username in admins.values()})) or "—"
    written = outcomes.pop("written", 0)
    _say(f"written {written} of {len(candidates)} (recorded as created by {written_by}).")
    _say(f"  price added where there was none: {filled} ({_sek(filled_minor)})")
    _say(
        f"  price replaced: {replaced} "
        f"({_sek(replaced_before_minor)} before, {_sek(replaced_after_minor)} after)"
    )
    for reason, count in sorted(outcomes.items()):
        _say(f"  kept as is, {reason}: {count}")
    if unanswered:
        shown = ", ".join(unanswered[:20]) + (" …" if len(unanswered) > 20 else "")
        _say(f"  the API could not answer for: {shown}")


def downgrade() -> None:
    # Data refresh: the valuations it wrote are ordinary history rows, and the ones
    # they superseded still hold the previous values.
    pass
