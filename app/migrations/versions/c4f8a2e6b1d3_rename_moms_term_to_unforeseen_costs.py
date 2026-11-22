"""rename_moms_term_to_unforeseen_costs

The bootstrap cost model shipped a 15 % percentage term named "moms" (VAT). It was
never meant as VAT: it is a reserve for unforeseen variable costs that brings the
non-profit variable terms to 25 % of the expected sale price. The name was a wording
mistake, so it is corrected everywhere it was written, including the frozen evaluation
snapshots, rather than through a new cost-model version (which would leave "moms" on
every past evaluation).

Only the name changes. Percentages, amounts, budgets and allowances are untouched, and
a term's name carries no calculation semantics (docs/domains/item_economics/README.md),
so stored evaluations still re-derive bit for bit.

Scope is pinned to the bootstrap rows, so a term someone named "moms" by hand is never
touched:
- cost_model_terms: the stable bootstrap term id.
- item_cost_evaluation_terms: name "moms" on evaluations priced with the bootstrap
  cost-model version.

Hand-written.

Revision ID: c4f8a2e6b1d3
Revises: e3b5c7d9f1a2
Create Date: 2026-11-22 11:30:00.000000
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "c4f8a2e6b1d3"
down_revision: Union[str, None] = "e3b5c7d9f1a2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

OLD_NAME = "moms"
NEW_NAME = "unforeseen_costs"
BOOTSTRAP_TERM_ID = "cmvt_01M04J72NFTD9Q7QRWM0X83NSW"
BOOTSTRAP_MODEL_VERSION_ID = "cmv_01M04J72NFRZYE85W4RCKGJM6F"


def _rename(old: str, new: str) -> None:
    params = {
        "old": old,
        "new": new,
        "term_id": BOOTSTRAP_TERM_ID,
        "version_id": BOOTSTRAP_MODEL_VERSION_ID,
    }
    # The active-name unique index (uix_cost_model_terms_name_active) would refuse a
    # rename onto a name the version already uses; the NOT EXISTS skips instead.
    op.get_bind().execute(
        sa.text(
            """
            UPDATE cost_model_terms AS t
               SET name = :new, updated_at = now()
             WHERE t.client_id = :term_id
               AND t.name = :old
               AND NOT EXISTS (
                     SELECT 1 FROM cost_model_terms AS o
                      WHERE o.cost_model_version_id = t.cost_model_version_id
                        AND o.name = :new
                        AND o.is_deleted = false
                        AND o.client_id <> t.client_id)
            """
        ),
        params,
    )
    op.get_bind().execute(
        sa.text(
            """
            UPDATE item_cost_evaluation_terms AS et
               SET name = :new
              FROM item_cost_evaluations AS e
             WHERE e.client_id = et.evaluation_id
               AND e.cost_model_version_id = :version_id
               AND et.name = :old
            """
        ),
        params,
    )


def upgrade() -> None:
    _rename(OLD_NAME, NEW_NAME)


def downgrade() -> None:
    _rename(NEW_NAME, OLD_NAME)
