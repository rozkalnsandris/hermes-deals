from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import uuid

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.models import (
    Base,
    OfferCandidateRecord,
    PriceHistoryObservation,
    SourceSnapshot,
)
from app.price_history_archive import archive_price_history
from app.price_intelligence import (
    build_offer_price_intelligence,
    summarize_price_history,
)
from app.retention_cli import prune_old_offers


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    with Session(engine, expire_on_commit=False) as session:
        yield session
    engine.dispose()


def _offer(db, collected_day, price, *, hour=8):
    snapshot = SourceSnapshot(
        id=uuid.uuid4(),
        source_chain="aldi_nord",
        source_url="https://example.invalid/test",
        collected_at=datetime(2026, 10, collected_day, hour,
                              tzinfo=timezone.utc),
        strategy_hint="test",
        success=True,
    )
    db.add(snapshot)
    db.flush()
    row = OfferCandidateRecord(
        snapshot_id=snapshot.id,
        source_chain="aldi_nord",
        source_store_external_id="store-1",
        source_offer_id="sku-1",
        product_name_raw="Piens testam",
        brand_raw="Test",
        package_text_raw="1 l",
        price_eur=Decimal(price),
        unit_price_eur=Decimal(price),
        unit_label="l",
        valid_from=date(2026, 9, 28),
        valid_until=date(2026, 12, 31),
        collected_at=snapshot.collected_at,
        source_url="https://example.invalid/test",
        parser_version="test",
        raw_payload={},
    )
    db.add(row)
    db.commit()
    return row


def test_archive_keeps_latest_observation_per_day(db):
    _offer(db, 1, "1.29")
    _offer(db, 1, "1.19", hour=20)  # same day, later wins
    _offer(db, 2, "1.09")
    written = archive_price_history(db)
    assert written == 2
    archived = list(
        db.scalars(
            select(PriceHistoryObservation).order_by(
                PriceHistoryObservation.observation_day
            )
        )
    )
    assert [str(a.price_eur) for a in archived] == ["1.19", "1.09"]
    # Idempotent: nothing newer, nothing rewritten.
    assert archive_price_history(db) == 0


def test_history_survives_offer_row_deletion(db):
    _offer(db, 1, "1.29")
    _offer(db, 2, "0.99")
    latest = _offer(db, 3, "1.09")
    archive_price_history(db)
    # Simulate the 90-day prune removing the older rows.
    db.execute(
        OfferCandidateRecord.__table__.delete().where(
            OfferCandidateRecord.id != latest.id
        )
    )
    db.commit()
    details = build_offer_price_intelligence(
        db, latest.id, as_of=date(2026, 10, 3)
    )
    summary = summarize_price_history(details)
    assert summary is not None
    assert summary["day_count"] == 3
    assert summary["minimum"] == Decimal("0.99")
    assert summary["minimum_day"] == date(2026, 10, 2)
    assert summary["start"] == date(2026, 10, 1)


def test_prune_archives_before_deleting(db):
    old = _offer(db, 1, "1.29")
    db.execute(
        OfferCandidateRecord.__table__.update().where(
            OfferCandidateRecord.id == old.id
        ).values(
            collected_at=datetime(2026, 6, 1, 8, tzinfo=timezone.utc)
        )
    )
    db.commit()
    # A second, recent row of the same identity protects nothing for
    # the old one: latest-per-identity is the recent row.
    _offer(db, 2, "1.19")
    result = prune_old_offers(
        db, days=90, now=datetime(2026, 12, 25, tzinfo=timezone.utc)
    )
    assert result["deleted"] == 1
    count = db.scalar(
        select(func.count()).select_from(PriceHistoryObservation)
    )
    assert count == 2  # both days archived, incl. the deleted row's
