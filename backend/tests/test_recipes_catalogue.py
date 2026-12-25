from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
import uuid

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.household_service import change_household, read_household
from app.main import app  # noqa: F401  (ensures the app imports cleanly)
from app.meal_pricing import INGREDIENTS
from app.meal_service import BY_ID, RECIPES
from app.models import Base, OfferCandidateRecord, SourceSnapshot
from app.north_star_live_data import build_live_context

DAY = date(2026, 12, 24)
COLLECTED = datetime(2026, 12, 24, 8, 0, tzinfo=timezone.utc)


def test_catalogue_has_three_new_recipes_and_concepts():
    assert len(RECIPES) == 6
    for recipe_id in ("salmon_potatoes", "chicken_rice", "salmon_pasta"):
        assert recipe_id in BY_ID
    # Second batch (2026-12-24): three more recipes, all built from
    # concepts that already existed - no new concepts needed.
    for recipe_id in ("feldsalat_salad", "potato_egg_pan", "chicken_pepper_pan"):
        assert recipe_id in BY_ID
    # The four original recipes were removed on the owner's word
    # (2026-12-25); the catalogue is exactly the two approved batches.
    for recipe_id in ("tortillas", "pasta", "potatoes", "omelette"):
        assert recipe_id not in BY_ID
    # New shopping concepts register automatically from the recipes.
    for concept in ("salmon", "rice", "cream"):
        assert concept in INGREDIENTS
    # The shared salmon concept keeps one unit across both recipes.
    units = {
        unit
        for recipe in RECIPES
        for key, _name, _amount, unit in recipe["ingredients"]
        if key == "salmon"
    }
    assert units == {"g"}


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


def test_salmon_binds_and_prices_new_recipe(db):
    snapshot = SourceSnapshot(
        id=uuid.uuid4(),
        source_chain="aldi_nord",
        source_url="https://example.invalid/test",
        collected_at=COLLECTED,
        strategy_hint="test",
        success=True,
    )
    db.add(snapshot)
    db.flush()
    offer = OfferCandidateRecord(
        id=uuid.uuid4(),
        snapshot_id=snapshot.id,
        source_chain="aldi_nord",
        source_store_external_id=None,
        source_offer_id="lachs-1",
        product_name_raw="Lachsfiletportion",
        brand_raw=None,
        package_text_raw="300 g",
        price_eur=Decimal("4.79"),
        valid_from=date(2026, 12, 21),
        valid_until=date(2026, 12, 26),
        collected_at=COLLECTED,
        source_url="https://example.invalid/test",
        parser_version="test",
        raw_payload={},
    )
    db.add(offer)
    db.commit()
    _state, version = read_household(db, "test-family")
    change_household(db, "test-family", version, "ingredient_bind",
                     {"ingredient_id": "salmon", "product_id": str(offer.id)})
    context = build_live_context(db, "test-family", DAY, view="recipes")
    recipe = next(r for r in context["recipes"] if r["id"] == "salmon_potatoes")
    # 1 of 4 ingredients priced; the recipe is honest about coverage.
    assert recipe["price_coverage"] == "1/4"
    salmon = next(i for i in recipe["ingredients"] if i["id"] == "salmon")
    assert salmon["product_name"] == "Lachsfiletportion"
