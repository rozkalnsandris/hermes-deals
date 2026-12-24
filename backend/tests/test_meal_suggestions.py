from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
import uuid

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.household_service import change_household, read_household
from app.models import Base, OfferCandidateRecord, SourceSnapshot
from app.north_star_live_data import build_live_context

DAY = date(2026, 12, 24)
COLLECTED = datetime(2026, 12, 24, 8, 0, tzinfo=timezone.utc)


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


def _offer(db, chain, offer_id, name, package, price):
    snapshot = SourceSnapshot(
        id=uuid.uuid4(),
        source_chain=chain,
        source_url="https://example.invalid/test",
        collected_at=COLLECTED,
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
        product_name_raw=name,
        brand_raw=None,
        package_text_raw=package,
        price_eur=Decimal(price),
        valid_from=date(2026, 12, 21),
        valid_until=date(2026, 12, 26),
        collected_at=COLLECTED,
        source_url="https://example.invalid/test",
        parser_version="test",
        raw_payload={},
    )
    db.add(row)
    db.commit()
    return row


def _bind(db, household, ingredient, offer):
    _state, version = read_household(db, household)
    change_household(db, household, version, "ingredient_bind",
                     {"ingredient_id": ingredient,
                      "product_id": str(offer.id)})


def test_suggestion_prefers_full_coverage_then_cost(db):
    # Omelette: bind all four ingredients -> full trusted coverage.
    _bind(db, "test-family", "eggs",
          _offer(db, "netto", "e1", "Olas", "10 Stück", "1.89"))
    _bind(db, "test-family", "milk",
          _offer(db, "netto", "m1", "Piens", "1 l", "1.09"))
    _bind(db, "test-family", "cheese",
          _offer(db, "netto", "c1", "Siers", "200 g", "1.79"))
    _bind(db, "test-family", "tomato",
          _offer(db, "netto", "t1", "Tomāti", "500 g", "1.49"))
    # Tortillas: only chicken bound -> partial coverage, never first.
    _bind(db, "test-family", "chicken",
          _offer(db, "netto", "k1", "Vistas fileja", "500 g", "3.49"))

    context = build_live_context(db, "test-family", DAY, view="recipes")
    recipes = {r["id"]: r for r in context["recipes"]}
    omelette = recipes["omelette"]
    assert omelette["price_complete"] is True
    assert omelette.get("suggested") is True
    assert "4/4" in omelette["suggestion_label"]
    tortillas = recipes["tortillas"]
    assert tortillas["price_coverage"] == "1/4"
    assert not tortillas.get("suggested")
    # Recipes with no trusted price are never suggested.
    assert not recipes["potatoes"].get("suggested")
    suggested = [r for r in context["recipes"] if r.get("suggested")]
    assert len(suggested) <= 2


def test_expired_binding_gives_no_suggestion(db):
    # Bind the omelette's eggs to an offer that has already expired:
    # it must not count as trusted coverage.
    snapshot = SourceSnapshot(
        id=uuid.uuid4(),
        source_chain="netto",
        source_url="https://example.invalid/test",
        collected_at=COLLECTED,
        strategy_hint="test",
        success=True,
    )
    db.add(snapshot)
    db.flush()
    old = OfferCandidateRecord(
        id=uuid.uuid4(),
        snapshot_id=snapshot.id,
        source_chain="netto",
        source_store_external_id="store-1",
        source_offer_id="e-old",
        product_name_raw="Olas",
        brand_raw=None,
        package_text_raw="10 Stück",
        price_eur=Decimal("1.59"),
        valid_from=date(2026, 12, 14),
        valid_until=date(2026, 12, 19),
        collected_at=COLLECTED,
        source_url="https://example.invalid/test",
        parser_version="test",
        raw_payload={},
    )
    db.add(old)
    db.commit()
    _bind(db, "test-family", "eggs", old)
    context = build_live_context(db, "test-family", DAY, view="recipes")
    omelette = next(r for r in context["recipes"] if r["id"] == "omelette")
    assert omelette["price_coverage"] == "0/4"
    assert not omelette.get("suggested")
