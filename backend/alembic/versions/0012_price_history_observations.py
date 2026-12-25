"""Permanent price-history observations archive.

Offer rows are pruned after 90 days; this table keeps the latest
observation of every price series for every day forever, so the
product price history survives the prune.

Revision ID: 0012_price_history_observations
Revises: 0011_offer_identity_index
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0012_price_history_observations"
down_revision = "0011_offer_identity_index"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "price_history_observations",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("series_key", sa.String(length=64), nullable=False),
        sa.Column("observation_day", sa.Date(), nullable=False),
        sa.Column("source_offer_candidate_id", sa.Uuid(), nullable=False),
        sa.Column("snapshot_id", sa.Uuid(), nullable=False),
        sa.Column(
            "collected_at", sa.DateTime(timezone=True), nullable=False
        ),
        sa.Column("source_chain", sa.String(length=32), nullable=False),
        sa.Column(
            "source_store_external_id", sa.String(length=128),
            nullable=True,
        ),
        sa.Column(
            "source_store_name", sa.String(length=255), nullable=True
        ),
        sa.Column(
            "source_offer_id", sa.String(length=255), nullable=True
        ),
        sa.Column("product_name_raw", sa.Text(), nullable=False),
        sa.Column("brand_raw", sa.String(length=255), nullable=True),
        sa.Column(
            "package_text_raw", sa.String(length=255), nullable=True
        ),
        sa.Column("unit_label", sa.String(length=32), nullable=True),
        sa.Column("pricing_mode", sa.String(length=32), nullable=True),
        sa.Column("price_eur", sa.Numeric(10, 2), nullable=False),
        sa.Column(
            "regular_price_eur", sa.Numeric(10, 2), nullable=True
        ),
        sa.Column("discount_percent", sa.Integer(), nullable=True),
        sa.Column(
            "unit_price_eur", sa.Numeric(12, 4), nullable=True
        ),
        sa.Column("app_price_eur", sa.Numeric(10, 2), nullable=True),
        sa.Column(
            "comparison_price_eur", sa.Numeric(12, 4), nullable=True
        ),
        sa.Column("requires_app", sa.Boolean(), nullable=False),
        sa.Column("coupon_required", sa.Boolean(), nullable=False),
        sa.Column("valid_from", sa.Date(), nullable=True),
        sa.Column("valid_until", sa.Date(), nullable=True),
        sa.Column("app_valid_from", sa.Date(), nullable=True),
        sa.Column("app_valid_until", sa.Date(), nullable=True),
        sa.Column("source_url", sa.Text(), nullable=False),
        sa.Column("source_image_url", sa.Text(), nullable=True),
        sa.Column("parser_version", sa.String(length=32),
                  nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "series_key", "observation_day",
            name="uq_price_history_series_day",
        ),
    )
    op.create_index(
        "ix_price_history_series", "price_history_observations",
        ["series_key"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_price_history_series",
        table_name="price_history_observations",
    )
    op.drop_table("price_history_observations")
