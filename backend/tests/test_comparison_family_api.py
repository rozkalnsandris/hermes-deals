from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
import unittest
import uuid

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.comparison_models import ComparisonFamily, ComparisonFamilyMember
from app.db import get_db
from app.main import app
from app.models import (
    Base,
    CanonicalProduct,
    OfferCandidateRecord,
    OfferProductLink,
    SourceSnapshot,
)

AS_OF = date(2026, 12, 24)
VALID_FROM = date(2026, 12, 21)
VALID_UNTIL = date(2026, 12, 26)


class ComparisonFamilyApiTest(unittest.TestCase):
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

        def override_get_db():
            db = self.Session()
            try:
                yield db
            finally:
                db.close()

        app.dependency_overrides[get_db] = override_get_db
        self.client = TestClient(app)

    def tearDown(self) -> None:
        self.client.close()
        app.dependency_overrides.clear()
        self.engine.dispose()

    def _seed(self, *, pending_cheap_member: bool = False) -> None:
        db = self.Session()
        try:
            family = ComparisonFamily(
                id=uuid.uuid4(),
                family_key="fresh-blueberries",
                display_name="Kulturheidelbeeren",
                normalized_name="heidelbeeren",
                variant_key=None,
                comparison_dimension="mass",
                basis_quantity_value=Decimal("1000"),
                basis_quantity_unit="g",
                attributes_json={},
                status="active",
                evidence_json={},
            )
            db.add(family)

            def product(name, qty, unit="g"):
                row = CanonicalProduct(
                    id=uuid.uuid4(),
                    display_name=name,
                    normalized_name=name.casefold(),
                    brand_display=None,
                    brand_normalized=None,
                    item_quantity_value=qty,
                    item_quantity_unit=unit,
                    pack_count=1,
                    gtin14=None,
                    category_key="fruit",
                )
                db.add(row)
                return row

            aldi = product("Kulturheidelbeeren", Decimal("300"))
            netto = product("Heidelbeeren", Decimal("125"))
            edeka = product("Peru - Kulturheidelbeeren", None, None)

            def offer(chain, store, offer_id, name, package, price,
                      unit_price=None, unit_label=None):
                snapshot = SourceSnapshot(
                    id=uuid.uuid4(),
                    source_chain=chain,
                    source_url=f"https://example.invalid/{chain}",
                    final_url=None,
                    scope=None,
                    collected_at=datetime(2026, 12, 24, 8, 0,
                                          tzinfo=timezone.utc),
                    http_status=200,
                    elapsed_ms=1,
                    content_type="text/html",
                    content_bytes=1,
                    sha256="a" * 64,
                    snapshot_path=None,
                    keyword_hits={},
                    json_ld_blocks=0,
                    strategy_hint="test",
                    success=True,
                    error=None,
                )
                db.add(snapshot)
                row = OfferCandidateRecord(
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
                    unit_price_eur=(
                        Decimal(unit_price) if unit_price else None
                    ),
                    unit_label=unit_label,
                    discount_percent=None,
                    app_price_eur=None,
                    requires_app=False,
                    coupon_required=False,
                    valid_from=VALID_FROM,
                    valid_until=VALID_UNTIL,
                    source_url="https://example.invalid/offer",
                    source_image_url=None,
                    snapshot_id=snapshot.id,
                    collected_at=datetime(2026, 12, 24, 8, 0,
                                          tzinfo=timezone.utc),
                    parser_version="test-v1",
                    raw_payload={},
                )
                db.add(row)
                return row

            offers = {
                aldi.id: offer(
                    "aldi_nord", None, "67720000005", "Kulturheidelbeeren",
                    "300-g-Schale", "3.99",
                    unit_price="13.30", unit_label="kg",
                ),
                netto.id: offer(
                    "netto", "5659", "43047:2026-12-21:2026-12-24",
                    "Heidelbeeren", "125 g Schale",
                    "1.00" if pending_cheap_member else "1.69",
                ),
                edeka.id: offer(
                    "edeka", "071897", "ca792366", "Peru - Kulturheidelbeeren",
                    None, "3.99",
                ),
            }
            decided = datetime(2026, 12, 24, 9, 0, tzinfo=timezone.utc)
            for product_row, status in (
                (aldi, "accepted"),
                (netto, "pending" if pending_cheap_member else "accepted"),
                (edeka, "accepted"),
            ):
                db.add(
                    OfferProductLink(
                        id=uuid.uuid4(),
                        offer_candidate_id=offers[product_row.id].id,
                        canonical_product_id=product_row.id,
                        source_match_candidate_id=None,
                        link_method="exact_identity_human_review",
                        confidence=Decimal("1"),
                    )
                )
                db.add(
                    ComparisonFamilyMember(
                        id=uuid.uuid4(),
                        comparison_family_id=family.id,
                        canonical_product_id=product_row.id,
                        relation_type="direct_peer",
                        membership_method="human_source_review",
                        confidence=Decimal("1"),
                        review_status=status,
                        evidence_json={},
                        decided_at=decided if status != "pending" else None,
                    )
                )
            db.commit()
        finally:
            db.close()

    def test_family_comparison_math_and_blocking(self) -> None:
        self._seed()
        response = self.client.get(
            "/api/v1/comparison-families/fresh-blueberries",
            params={"as_of": AS_OF.isoformat()},
        )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["comparison_available"])
        self.assertEqual(payload["comparable_offer_count"], 2)
        # EDEKA has no package and no printed unit price: blocked, not
        # silently ranked.
        self.assertEqual(payload["blocked_offer_count"], 1)
        self.assertAlmostEqual(
            float(payload["lowest_normalized_unit_price_eur"]), 13.30
        )
        self.assertEqual(payload["lowest_source_chain"], "aldi_nord")
        # Netto derives 1.69 / 0.125 kg = 13.52 EUR/kg from its package.
        self.assertAlmostEqual(
            float(payload["normalized_unit_price_spread_eur"]), 0.22
        )
        netto = next(
            row for row in payload["offers"] if row["source_chain"] == "netto"
        )
        self.assertAlmostEqual(
            float(netto["normalized_unit_price_eur"]), 13.52
        )
        self.assertEqual(netto["pricing_basis"], "fixed_package_derivation")
        edeka = next(
            row for row in payload["offers"] if row["source_chain"] == "edeka"
        )
        self.assertEqual(edeka["blocked_reason"], "unit_basis_missing")
        self.assertEqual(edeka["snapshot_sha256"], "a" * 64)

    def test_pending_member_is_never_ranked(self) -> None:
        self._seed(pending_cheap_member=True)
        response = self.client.get(
            "/api/v1/comparison-families/fresh-blueberries",
            params={"as_of": AS_OF.isoformat()},
        )
        payload = response.json()
        # Only the accepted ALDI member can rank; the cheaper pending
        # Netto member must not become the "best price".
        self.assertFalse(payload["comparison_available"])
        self.assertEqual(payload["comparable_offer_count"], 1)
        self.assertAlmostEqual(
            float(payload["lowest_normalized_unit_price_eur"]), 13.30
        )

    def test_expired_offers_yield_no_comparison(self) -> None:
        self._seed()
        response = self.client.get(
            "/api/v1/comparison-families/fresh-blueberries",
            params={"as_of": "2026-12-28"},
        )
        payload = response.json()
        self.assertFalse(payload["comparison_available"])
        self.assertEqual(payload["comparable_offer_count"], 0)
        self.assertEqual(payload["offers"], [])

    def test_list_and_unknown_family(self) -> None:
        self._seed()
        listing = self.client.get(
            "/api/v1/comparison-families",
            params={"as_of": AS_OF.isoformat()},
        )
        self.assertEqual(listing.status_code, 200)
        families = listing.json()["families"]
        self.assertEqual([f["family_key"] for f in families],
                         ["fresh-blueberries"])
        missing = self.client.get("/api/v1/comparison-families/nope")
        self.assertEqual(missing.status_code, 404)


if __name__ == "__main__":
    unittest.main()
