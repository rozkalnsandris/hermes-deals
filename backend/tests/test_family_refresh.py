from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
import unittest
import uuid

from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.comparison_service import _price_per_display_unit
from app.family_cli import apply_spec, refresh_links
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
