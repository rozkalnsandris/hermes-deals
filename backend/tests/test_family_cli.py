from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
import unittest
import uuid

from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.comparison_models import ComparisonFamily, ComparisonFamilyMember, OfferPricingNormalization
from app.comparison_service import load_family_comparison
from app.family_cli import SpecError, apply_spec, rollback_spec
from app.models import (
    Base,
    CanonicalProduct,
    OfferCandidateRecord,
    OfferProductLink,
    ProductMatchCandidate,
    SourceSnapshot,
)

SPEC = {
    "spec_version": 1,
    "family": {
        "family_key": "fresh-blueberries",
        "display_name": "Kulturheidelbeeren",
        "normalized_name": "heidelbeeren",
        "variant_key": None,
        "comparison_dimension": "mass",
        "status": "active",
    },
    "members": [
        {
            "canonical": {
                "display_name": "Kulturheidelbeeren",
                "normalized_name": "kulturheidelbeeren",
                "brand_display": None,
                "brand_normalized": None,
                "item_quantity_value": "300",
                "item_quantity_unit": "g",
                "pack_count": 1,
                "gtin14": None,
                "category_key": "fruit",
            },
            "relation_type": "direct_peer",
            "offers": [
                {
                    "source_chain": "aldi_nord",
                    "source_offer_id": "67720000005",
                    "source_store_external_id": None,
                    "expect": {
                        "price_eur": "3.99",
                        "package_text_raw": "300-g-Schale",
                        "unit_price_eur": "13.30",
                    },
                }
            ],
        },
        {
            "canonical": {
                "display_name": "Heidelbeeren",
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
                    "source_offer_id": "43047:2026-12-21:2026-12-24",
                    "source_store_external_id": "5659",
                    "expect": {
                        "price_eur": "1.69",
                        "package_text_raw": "125 g Schale",
                    },
                }
            ],
        },
    ],
    "audit": {"reason": "test canary"},
}


class FamilyCliTest(unittest.TestCase):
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
            self._offer(db, "aldi_nord", None, "67720000005",
                        "Kulturheidelbeeren", "300-g-Schale", "3.99",
                        unit_price="13.30", unit_label="kg")
            self._offer(db, "netto", "5659", "43047:2026-12-21:2026-12-24",
                        "Heidelbeeren", "125 g Schale", "1.69")
            db.commit()
        finally:
            db.close()

    def tearDown(self) -> None:
        self.engine.dispose()

    @staticmethod
    def _offer(db, chain, store, offer_id, name, package, price,
               unit_price=None, unit_label=None):
        snapshot = SourceSnapshot(
            id=uuid.uuid4(),
            source_chain=chain,
            source_url=f"https://example.invalid/{chain}",
            final_url=None,
            scope=None,
            collected_at=datetime(2026, 12, 24, 8, 0, tzinfo=timezone.utc),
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
                valid_from=date(2026, 12, 21),
                valid_until=date(2026, 12, 26),
                source_url="https://example.invalid/offer",
                source_image_url=None,
                snapshot_id=snapshot.id,
                collected_at=datetime(2026, 12, 24, 8, 0,
                                      tzinfo=timezone.utc),
                parser_version="test-v1",
                raw_payload={},
            )
        )

    def _counts(self, db) -> dict:
        return {
            "canonicals": db.scalar(select(func.count()).select_from(CanonicalProduct)),
            "links": db.scalar(select(func.count()).select_from(OfferProductLink)),
            "candidates": db.scalar(select(func.count()).select_from(ProductMatchCandidate)),
            "families": db.scalar(select(func.count()).select_from(ComparisonFamily)),
            "members": db.scalar(select(func.count()).select_from(ComparisonFamilyMember)),
            "pricing": db.scalar(select(func.count()).select_from(OfferPricingNormalization)),
        }

    def test_apply_idempotent_and_comparable(self) -> None:
        db = self.Session()
        try:
            dry = apply_spec(db, SPEC, dry_run=True)
            self.assertTrue(any("WOULD LINK" in line for line in dry))
            self.assertEqual(self._counts(db)["families"], 0)

            apply_spec(db, SPEC)
            counts = self._counts(db)
            self.assertEqual(
                counts,
                {"canonicals": 2, "links": 2, "candidates": 2,
                 "families": 1, "members": 2, "pricing": 2},
            )
            # Re-applying the same spec creates nothing new.
            apply_spec(db, SPEC)
            self.assertEqual(self._counts(db), counts)

            family = db.scalar(select(ComparisonFamily))
            view = load_family_comparison(db, family, date(2026, 12, 24))
            self.assertTrue(view.result.comparison_available)
            self.assertAlmostEqual(
                float(view.result.lowest_normalized_unit_price_eur), 13.30
            )
            self.assertAlmostEqual(
                float(view.result.normalized_unit_price_spread_eur), 0.22
            )
        finally:
            db.close()

    def test_expectation_mismatch_aborts_without_writes(self) -> None:
        import copy

        broken = copy.deepcopy(SPEC)
        broken["members"][0]["offers"][0]["expect"]["price_eur"] = "2.99"
        db = self.Session()
        try:
            with self.assertRaises(SpecError):
                apply_spec(db, broken)
            db.rollback()
            self.assertEqual(self._counts(db)["families"], 0)
            self.assertEqual(self._counts(db)["links"], 0)
        finally:
            db.close()

    def test_rollback_removes_family_and_links(self) -> None:
        db = self.Session()
        try:
            apply_spec(db, SPEC)
            rollback_spec(db, SPEC)
            counts = self._counts(db)
            self.assertEqual(counts["families"], 0)
            self.assertEqual(counts["members"], 0)
            self.assertEqual(counts["links"], 0)
            self.assertEqual(counts["candidates"], 0)
            self.assertEqual(counts["pricing"], 0)
            # Canonical products are retained by design.
            self.assertEqual(counts["canonicals"], 2)
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
