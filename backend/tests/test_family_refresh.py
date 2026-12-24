from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
import unittest
import uuid

from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.comparison_service import _price_per_display_unit
from app.family_cli import apply_spec, discover_candidates, refresh_links
from app.models import (
    Base,
    OfferCandidateRecord,
    OfferProductLink,
    SourceSnapshot,
)
from tests.test_family_cli import SPEC


class FamilyRefreshTest(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine(
            "sqlite+pysqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
            future=True,
        )
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(
            bind=self.engine, class_=Session, expire_on_commit=False
        )
        db = self.Session()
        try:
            self._offer(
                db, "aldi_nord", None, "67720000005", "Kulturheidelbeeren",
                "300-g-Schale", "3.99", unit_price="13.30", unit_label="kg",
                valid_from=date(2026, 12, 21), valid_until=date(2026, 12, 26),
                collected=datetime(2026, 12, 24, 8, 0, tzinfo=timezone.utc),
            )
            self._offer(
                db, "netto", "5659", "43047:2026-12-21:2026-12-24",
                "Heidelbeeren", "125 g Schale", "1.69",
                valid_from=date(2026, 12, 21), valid_until=date(2026, 12, 26),
                collected=datetime(2026, 12, 24, 8, 0, tzinfo=timezone.utc),
            )
            db.commit()
            apply_spec(db, SPEC)
        finally:
            db.close()

    def tearDown(self) -> None:
        self.engine.dispose()

    @staticmethod
    def _offer(db, chain, store, offer_id, name, package, price, *,
               unit_price=None, unit_label=None, valid_from, valid_until,
               collected):
        snapshot = SourceSnapshot(
            id=uuid.uuid4(),
            source_chain=chain,
            source_url=f"https://example.invalid/{chain}",
            final_url=None,
            scope=None,
            collected_at=collected,
            http_status=200,
            elapsed_ms=1,
            content_type="text/html",
            content_bytes=1,
            sha256="b" * 64,
            snapshot_path=None,
            keyword_hits={},
            json_ld_blocks=0,
            strategy_hint="test",
            success=True,
            error=None,
        )
        db.add(snapshot)
        db.add(
            OfferCandidateRecord(
                id=uuid.uuid4(),
                source_chain=chain,
                source_store_external_id=store,
                source_store_name=None,
                source_offer_id=offer_id,
                product_name_raw=name,
                brand_raw=None,
                description_raw=None,
                package_text_raw=package,
                price_eur=Decimal(price),
                regular_price_eur=None,
                unit_price_eur=Decimal(unit_price) if unit_price else None,
                unit_label=unit_label,
                discount_percent=None,
                app_price_eur=None,
                requires_app=False,
                coupon_required=False,
                valid_from=valid_from,
                valid_until=valid_until,
                source_url="https://example.invalid/offer",
                source_image_url=None,
                snapshot_id=snapshot.id,
                collected_at=collected,
                parser_version="test-v1",
                raw_payload={},
            )
        )

    def _link_count(self, db) -> int:
        return db.scalar(select(func.count()).select_from(OfferProductLink))

    def _new_netto_campaign(self, db, offer_id="43047:2026-12-28:2027-01-02",
                            package="125 g Schale", price="1.79"):
        self._offer(
            db, "netto", "5659", offer_id, "Heidelbeeren", package, price,
            valid_from=date(2026, 12, 28), valid_until=date(2027, 1, 2),
            collected=datetime(2026, 12, 28, 8, 0, tzinfo=timezone.utc),
        )
        db.commit()

    def test_refresh_links_new_campaign_identity(self) -> None:
        db = self.Session()
        try:
            self.assertEqual(self._link_count(db), 2)
            self._new_netto_campaign(db)
            lines = refresh_links(db, as_of=date(2026, 12, 29))
            self.assertTrue(
                any("LINK netto/43047:2026-12-28:2027-01-02" in line
                    for line in lines),
                lines,
            )
            self.assertEqual(self._link_count(db), 3)
            # Idempotent: a second run links nothing new.
            lines = refresh_links(db, as_of=date(2026, 12, 29))
            self.assertFalse(any(line.startswith("LINK") for line in lines))
            self.assertEqual(self._link_count(db), 3)
        finally:
            db.close()

    def test_refresh_dry_run_writes_nothing(self) -> None:
        db = self.Session()
        try:
            self._new_netto_campaign(db)
            lines = refresh_links(db, as_of=date(2026, 12, 29), dry_run=True)
            self.assertTrue(any("WOULD LINK" in line for line in lines))
            self.assertEqual(self._link_count(db), 2)
        finally:
            db.close()

    def test_refresh_skips_ambiguous_matches(self) -> None:
        db = self.Session()
        try:
            self._new_netto_campaign(db)
            self._new_netto_campaign(
                db, offer_id="777:2026-12-28:2027-01-02", price="1.59"
            )
            lines = refresh_links(db, as_of=date(2026, 12, 29))
            self.assertTrue(any("ambiguous" in line for line in lines), lines)
            self.assertEqual(self._link_count(db), 2)
        finally:
            db.close()

    def test_refresh_skips_package_mismatch(self) -> None:
        db = self.Session()
        try:
            self._new_netto_campaign(db, package="300 g Schale", price="3.49")
            lines = refresh_links(db, as_of=date(2026, 12, 29))
            self.assertFalse(any("LINK" in line for line in lines), lines)
            self.assertEqual(self._link_count(db), 2)
        finally:
            db.close()


BERRIES_125_SPEC = {
    "spec_version": 1,
    "family": {
        "family_key": "test-berries-125",
        "display_name": "Heidelbeeren",
        "normalized_name": "heidelbeeren",
        "variant_key": None,
        "comparison_dimension": "mass",
        "status": "active",
    },
    "members": [
        {
            "canonical": {
                "display_name": "Heidelbeeren ALDI",
                "normalized_name": "heidelbeeren",
                "brand_display": None,
                "brand_normalized": None,
                "item_quantity_value": "125",
                "item_quantity_unit": "g",
                "pack_count": 1,
                "gtin14": None,
                "category_key": "fruit",
            },
            "relation_type": "direct_peer",
            "offers": [
                {
                    "source_chain": "aldi_nord",
                    "source_offer_id": "111",
                    "source_store_external_id": None,
                    "expect": {"price_eur": "1.59", "package_text_raw": "125 g Schale"},
                }
            ],
        },
        {
            "canonical": {
                "display_name": "Heidelbeeren Netto",
                "normalized_name": "heidelbeeren",
                "brand_display": None,
                "brand_normalized": None,
                "item_quantity_value": "125",
                "item_quantity_unit": "g",
                "pack_count": 1,
                "gtin14": None,
                "category_key": "fruit",
            },
            "relation_type": "direct_peer",
            "offers": [
                {
                    "source_chain": "netto",
                    "source_offer_id": "222:2026-12-21:2026-12-26",
                    "source_store_external_id": "5659",
                    "expect": {"price_eur": "1.69", "package_text_raw": "125 g Schale"},
                }
            ],
        },
    ],
    "audit": {"reason": "discover test"},
}


class DiscoverTest(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine(
            "sqlite+pysqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
            future=True,
        )
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(
            bind=self.engine, class_=Session, expire_on_commit=False
        )
        db = self.Session()
        try:
            offer = FamilyRefreshTest._offer
            offer(
                db, "aldi_nord", None, "111", "Heidelbeeren", "125 g Schale",
                "1.59",
                valid_from=date(2026, 12, 21), valid_until=date(2026, 12, 26),
                collected=datetime(2026, 12, 24, 8, 0, tzinfo=timezone.utc),
            )
            offer(
                db, "netto", "5659", "222:2026-12-21:2026-12-26",
                "Heidelbeeren", "125 g Schale", "1.69",
                valid_from=date(2026, 12, 21), valid_until=date(2026, 12, 26),
                collected=datetime(2026, 12, 24, 8, 0, tzinfo=timezone.utc),
            )
            offer(
                db, "aldi_nord", None, "333", "Solo Produkt", "500 g", "2.49",
                valid_from=date(2026, 12, 21), valid_until=date(2026, 12, 26),
                collected=datetime(2026, 12, 24, 8, 0, tzinfo=timezone.utc),
            )
            offer(
                db, "aldi_nord", None, "444", "Avocado", "Stück", "0.77",
                valid_from=date(2026, 12, 21), valid_until=date(2026, 12, 26),
                collected=datetime(2026, 12, 24, 8, 0, tzinfo=timezone.utc),
            )
            offer(
                db, "netto", "5659", "555:2026-12-21:2026-12-26", "Avocado",
                "Stück", "1.69",
                valid_from=date(2026, 12, 21), valid_until=date(2026, 12, 26),
                collected=datetime(2026, 12, 24, 8, 0, tzinfo=timezone.utc),
            )
            db.commit()
        finally:
            db.close()

    def tearDown(self) -> None:
        self.engine.dispose()

    def test_discover_lists_cross_retailer_group_only(self) -> None:
        db = self.Session()
        try:
            lines = discover_candidates(db, as_of=date(2026, 12, 24))
            groups = [line for line in lines if line.startswith("GROUP")]
            # Two cross-retailer groups: blueberries by weight and
            # avocados per piece (bare "Stück" folds to 1 piece).
            # The single-retailer "Solo Produkt" stays unlisted.
            self.assertEqual(len(groups), 2, lines)
            self.assertTrue(any("heidelbeeren" in g for g in groups))
            self.assertTrue(any("avocado" in g for g in groups))
            self.assertIn("DISCOVER SUMMARY: 2 candidate groups", lines[-1])
        finally:
            db.close()

    def test_discover_skips_fully_linked_groups(self) -> None:
        db = self.Session()
        try:
            apply_spec(db, BERRIES_125_SPEC)
            lines = discover_candidates(db, as_of=date(2026, 12, 24))
            # The linked blueberry group disappears; the unlinked
            # per-piece avocado group remains.
            self.assertIn("DISCOVER SUMMARY: 1 candidate groups", lines[-1])
            self.assertTrue(
                any(
                    line.startswith("GROUP 'avocado'")
                    for line in lines
                )
            )
        finally:
            db.close()



AVOCADO_SPEC = {
    "spec_version": 1,
    "family": {
        "family_key": "test-avocado",
        "display_name": "Avocado",
        "normalized_name": "avocado",
        "variant_key": None,
        "comparison_dimension": "count",
        "status": "active",
    },
    "members": [
        {
            "canonical": {
                "display_name": "Avocado",
                "normalized_name": "avocado",
                "brand_display": None,
                "brand_normalized": None,
                "item_quantity_value": "1",
                "item_quantity_unit": "piece",
                "pack_count": 1,
                "gtin14": None,
                "category_key": "fruit",
            },
            "relation_type": "direct_peer",
            "offers": [
                {
                    "source_chain": "aldi_nord",
                    "source_offer_id": "444",
                    "source_store_external_id": None,
                    "expect": {"price_eur": "0.77", "package_text_raw": "Stück"},
                },
                {
                    "source_chain": "netto",
                    "source_offer_id": "555:2026-12-21:2026-12-26",
                    "source_store_external_id": "5659",
                    "expect": {"price_eur": "1.69", "package_text_raw": "Stück"},
                },
            ],
        }
    ],
    "audit": {"reason": "count-dimension apply test"},
}


class CountFamilyApplyTest(unittest.TestCase):
    """A count-dimension family must write pricing normalizations
    whose basis unit is the physical unit "piece" - the production
    table rejects "count" (SQLite tests cannot see that constraint,
    so the value itself is asserted here)."""

    def test_count_family_normalization_uses_piece_basis(self) -> None:
        engine = create_engine(
            "sqlite+pysqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
            future=True,
        )
        Base.metadata.create_all(engine)
        SessionFactory = sessionmaker(
            bind=engine, class_=Session, expire_on_commit=False
        )
        db = SessionFactory()
        try:
            offer = FamilyRefreshTest._offer
            offer(
                db, "aldi_nord", None, "444", "Avocado", "Stück", "0.77",
                valid_from=date(2026, 12, 21), valid_until=date(2026, 12, 26),
                collected=datetime(2026, 12, 24, 8, 0, tzinfo=timezone.utc),
            )
            offer(
                db, "netto", "5659", "555:2026-12-21:2026-12-26",
                "Avocado", "Stück", "1.69",
                valid_from=date(2026, 12, 21), valid_until=date(2026, 12, 26),
                collected=datetime(2026, 12, 24, 8, 0, tzinfo=timezone.utc),
            )
            apply_spec(db, AVOCADO_SPEC)
            from app.comparison_models import OfferPricingNormalization

            rows = db.scalars(
                select(OfferPricingNormalization)
            ).all()
            self.assertEqual(len(rows), 2)
            for row in rows:
                self.assertEqual(row.basis_quantity_unit, "piece")
            from app.comparison_service import get_family_comparison

            view = get_family_comparison(db, "test-avocado", date(2026, 12, 24))
            self.assertIsNotNone(view)
            self.assertTrue(view.result.comparison_available)
            from app.comparison_service import family_view_out

            self.assertEqual(family_view_out(view).display_unit, "gab.")
        finally:
            db.close()
            engine.dispose()


class PiecePricingTest(unittest.TestCase):
    def test_piece_unit_prices_per_piece(self) -> None:
        # A 6-piece pack at 1.99 EUR prices at ~0.3317 EUR per piece.
        self.assertEqual(
            _price_per_display_unit(Decimal("1.99"), Decimal("6"), "piece", "count"),
            Decimal("0.3317"),
        )
        self.assertEqual(
            _price_per_display_unit(Decimal("0.77"), Decimal("1"), "piece", "count"),
            Decimal("0.7700"),
        )


if __name__ == "__main__":
    unittest.main()
