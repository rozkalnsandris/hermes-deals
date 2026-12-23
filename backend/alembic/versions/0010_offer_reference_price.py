"""Store the source-published reference price (statt/UVP) on offer candidates.

The Netto listing parser has always read the struck-through reference
price from each card, but only a "statt" price was promoted (to
regular_price_eur); a "UVP" reference survived only as free text in
raw_payload, so UVP-only cards looked like they had no normal-price
anchor at all (issue #321). The reference price now has first-class
columns; regular_price_eur keeps its statt-only meaning.
"""
from alembic import op
import sqlalchemy as sa

revision = "0010_offer_reference_price"
down_revision = "0009_pdf_acquisitions"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "offer_candidates",
        sa.Column("reference_price_eur", sa.Numeric(10, 2), nullable=True),
    )
    op.add_column(
        "offer_candidates",
        sa.Column("reference_price_kind", sa.String(16), nullable=True),
    )


def downgrade():
    op.drop_column("offer_candidates", "reference_price_kind")
    op.drop_column("offer_candidates", "reference_price_eur")
