"""Identity index for current-deals winner selection.

The current-deals loader picks, per (state, chain, store, offer id), the
most recently collected offer row. With daily collectors the table holds
tens of thousands of historical copies, and the PostgreSQL DISTINCT ON
fast path (app/current_deals_sql_loader.py) needs an index-ordered,
index-only scan to stay fast: partition columns first, then the winner
ordering, with the state-expression columns included.

Revision ID: 0011_offer_identity_index
Revises: 0010_offer_reference_price
"""

from __future__ import annotations

from alembic import op

revision = "0011_offer_identity_index"
down_revision = "0010_offer_reference_price"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_oc_identity_collected "
        "ON offer_candidates (source_chain, source_store_external_id, "
        "source_offer_id, collected_at DESC, id DESC) "
        "INCLUDE (valid_from, valid_until, app_valid_from, app_valid_until, "
        "app_price_eur) "
        "WHERE source_offer_id IS NOT NULL"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_oc_identity_collected")
