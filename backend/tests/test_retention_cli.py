from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import uuid

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.models import (
    Base,
    HouseholdState,
    OfferCandidateRecord,
    OfferNormalization,
    SourceSnapshot,
)
from app.retention_cli import prune_old_offers

NOW = datetime(2026, 12, 25, 3, 40, tzinfo=timezone.utc)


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


def _offer(db, offer_id, collected, *, chain="aldi_nord"):
    snapshot = SourceSnapshot(
        id=uuid.uuid4(),
        source_chain=chain,
        source_url="https://example.invalid/test",
        collected_at=collected,
        strategy_hint="test",
        success=True,
    )
    db.add(snapshot)
    db.flush()
    row = OfferCandidateRecord(
        id=uuid.uuid4(),
        snapshot_id=snapshot.id,
        source_chain=chain,
        source_store_external_id="store-1",
        source_offer_id=offer_id,
        product_name_raw="Test product",
        brand_raw=None,
        package_text_raw="500 g",
        price_eur=Decimal("1.99"),
        valid_from=collected.date(),
        valid_until=collected.date() + timedelta(days=5),
        collected_at=collected,
        source_url="https://example.invalid/test",
        parser_version="test",
        raw_payload={},
    )
    db.add(row)
    db.commit()
    return row


def _count(db):
    return db.scalar(select(func.count()).select_from(OfferCandidateRecord))


def test_prune_deletes_only_unprotected_old_rows(db):
    old = NOW - timedelta(days=120)
    # Identity A: an old snapshot row plus a newer row -> old one goes.
    stale = _offer(db, "a", old)
    _offer(db, "a", NOW - timedelta(days=100))
    # Identity B: only one row, old, but it is the identity's latest.
    latest_only = _offer(db, "b", old)
    # Identity C: old row referenced by a normalization FK -> kept.
    fk_row = _offer(db, "c", old)
    _offer(db, "c", NOW - timedelta(days=100))
    db.add(OfferNormalization(
        id=uuid.uuid4(),
        offer_candidate_id=fk_row.id,
        normalizer_version="test",
        normalized_name="test product",
    ))
    db.commit()
    # Identity D: old row referenced from a household state -> kept.
    household_row = _offer(db, "d", old)
    _offer(db, "d", NOW - timedelta(days=100))
    db.add(HouseholdState(
        id="household",
        version=1,
        state={"favorites": [str(household_row.id)], "ingredient_offers": {}},
    ))
    db.commit()
    # A recent row is never touched.
    _offer(db, "e", NOW - timedelta(days=10))

    result = prune_old_offers(db, days=90, now=NOW)

    assert result["deleted"] == 1
    remaining = set(db.execute(select(OfferCandidateRecord.id)).scalars())
    assert stale.id not in remaining
    assert latest_only.id in remaining
    assert fk_row.id in remaining
    assert household_row.id in remaining
    assert _count(db) == 7


def test_prune_dry_run_deletes_nothing(db):
    old = NOW - timedelta(days=120)
    _offer(db, "a", old)
    _offer(db, "a", NOW - timedelta(days=100))
    result = prune_old_offers(db, days=90, dry_run=True, now=NOW)
    assert result["deleted"] == 1
    assert _count(db) == 2
