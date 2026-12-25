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
    _bind(db, "test-family", "salad",
          _offer(db, "netto", "s1", "Salāti", "150 g", "0.95"))
    _bind(db, "test-family", "tomato",
          _offer(db, "netto", "t1", "Tomāti", "500 g", "1.49"))
    _bind(db, "test-family", "cheese",
          _offer(db, "netto", "c1", "Siers", "200 g", "1.79"))
    _bind(db, "test-family", "oil",
          _offer(db, "netto", "o1", "Eļļa", "750 ml", "1.69"))
    # Chicken-rice pan: only chicken bound -> partial coverage.
    _bind(db, "test-family", "chicken",
          _offer(db, "netto", "k1", "Vistas fileja", "500 g", "3.49"))

    context = build_live_context(db, "test-family", DAY, view="recipes")
    recipes = {r["id"]: r for r in context["recipes"]}
    salad = recipes["feldsalat_salad"]
    assert salad["price_complete"] is True
    assert salad.get("suggested") is True
    # #1316 (D9): the pill no longer repeats the coverage; it lives in
    # price_coverage and in the card meta line instead.
    assert salad["suggestion_label"] == "Ieteikums šonedēļ"
    assert salad["price_coverage"] == "4/4"
    chicken_rice = recipes["chicken_rice"]
    # Bound chicken plus the automatically priced oil; rice and
    # pepper stay unpriced, so the recipe is never complete here.
    assert chicken_rice["price_coverage"] == "2/4"
    assert chicken_rice["price_complete"] is False
    # A 1/4 recipe (only the oil prices) is never suggested.
    assert not recipes["potato_egg_pan"].get("suggested")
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
    pan = next(r for r in context["recipes"] if r["id"] == "potato_egg_pan")
    assert pan["price_coverage"] == "0/4"
    assert not pan.get("suggested")


def test_auto_concept_matcher_is_conservative():
    from app.meal_pricing import match_auto_concept

    assert match_auto_concept("hähnchenbrustfilet") == "chicken"
    assert match_auto_concept("hähnchenbrust hauchfein") is None
    assert match_auto_concept("frische milch") == "milk"
    assert match_auto_concept("müller milchreis") is None
    assert match_auto_concept("der gute pott eierlikör") is None
    assert match_auto_concept("bunte eier") == "eggs"
    assert match_auto_concept("eiernudeln") == "pasta"
    assert match_auto_concept("lachsfiletportion") == "salmon"
    assert match_auto_concept("eismeerlachsforellen filet") is None
    assert match_auto_concept("neuseeländische lammlachse") is None
    assert match_auto_concept("dtsch rispentomaten") == "tomato"
    assert match_auto_concept("tomatenmark") is None
    assert match_auto_concept("ägypt portug süßkartoffeln lose") is None
    assert match_auto_concept("kleine speisekartoffeln drillinge") == "potato"
    assert match_auto_concept("milbona schlagsahne") == "cream"
    assert match_auto_concept("nadler sahneheringsfilets") is None
    assert match_auto_concept("bertolli olivenöl") == "oil"
    assert match_auto_concept("kidney bohnen") == "beans"
    assert match_auto_concept("grüne bohnen") is None
    assert match_auto_concept("käsescheiben xxl") == "cheese"
    assert match_auto_concept("exquisa milbona frischkäse xxl") is None
    assert match_auto_concept("feldsalat") == "salad"
    assert match_auto_concept("chefsalat fleischsalat") is None
    assert match_auto_concept("basmati reis") == "rice"
    assert match_auto_concept("preiselbeeren") is None
    assert match_auto_concept("hähnchen brustfilet") == "chicken"
    assert match_auto_concept("putenbrustfilet") is None


def test_package_gate_accepts_single_metric_with_packaging_noun():
    from app.meal_pricing import package_amount

    class Row:
        pricing_mode = None

        def __init__(self, package):
            self.package_text_raw = package

    assert package_amount(Row("600-g-Packung"), "g") == Decimal("600")
    assert package_amount(Row("1-kg-Schale"), "g") == Decimal("1000")
    assert package_amount(Row("2,5 kg Netz"), "g") == Decimal("2500")
    assert package_amount(Row("500 g Schale"), "g") == Decimal("500")
    # Ranges and multi-amount labels stay rejected.
    assert package_amount(Row("160 - 185-g-Dose"), "g") is None
    assert package_amount(Row("0,8 kg - 1,1 kg"), "g") is None
    assert package_amount(Row("je 500 g"), "g") is None


def test_unbound_ingredients_are_auto_priced(db):
    from app.north_star_live_data import _AUTO_BIND_CACHE

    _AUTO_BIND_CACHE.clear()
    _offer(db, "aldi_nord", "a1", "Hähnchenbrustfilet", "500 g", "3.29")
    _offer(db, "netto", "a2", "Hähnchenbrust hauchfein", "100 g", "0.99")
    _offer(db, "aldi_nord", "a3", "Frische Milch", "1 l", "1.15")
    _offer(db, "aldi_nord", "a4", "Müller Milchreis", "500 g", "0.79")
    context = build_live_context(db, "test-family", DAY, view="recipes")
    recipes = {r["id"]: r for r in context["recipes"]}
    chicken_rice = recipes["chicken_rice"]
    chicken = next(i for i in chicken_rice["ingredients"] if i["id"] == "chicken")
    assert chicken["product_name"] == "Hähnchenbrustfilet"
    assert chicken["auto_bound"] is True
    assert chicken["price_label"] != "—"
    # No surviving recipe uses milk, so Frische Milch prices nothing;
    # Milchreis must not price the rice either.
    for recipe in recipes.values():
        for ingredient in recipe["ingredients"]:
            assert ingredient["product_name"] != "Frische Milch"
    chicken_rice = recipes["chicken_rice"]
    rice = next(i for i in chicken_rice["ingredients"] if i["id"] == "rice")
    assert rice["product_name"] is None


def test_household_binding_beats_auto_choice(db):
    from app.north_star_live_data import _AUTO_BIND_CACHE

    _AUTO_BIND_CACHE.clear()
    _offer(db, "aldi_nord", "b1", "Hähnchenbrustfilet", "500 g", "2.99")
    bound = _offer(db, "netto", "b2", "Hähnchenbrustfilet", "600 g", "4.19")
    _bind(db, "test-family", "chicken", bound)
    context = build_live_context(db, "test-family", DAY, view="recipes")
    recipes = {r["id"]: r for r in context["recipes"]}
    chicken = next(
        i for i in recipes["chicken_rice"]["ingredients"] if i["id"] == "chicken"
    )
    assert chicken["auto_bound"] is False
    # 500 g needed from a 600 g pack at 4.19 -> used cost 3.49 (not the
    # cheaper automatic 2.99 pack).
    assert chicken["price_label"] == "3,49 €"


def test_cream_gram_package_counts_as_volume_only_for_cream():
    from types import SimpleNamespace

    from app.meal_pricing import package_amount

    row = SimpleNamespace(pricing_mode=None, package_text_raw="200 g")
    assert package_amount(row, "ml", "cream") == Decimal("200")
    # Every other ingredient keeps the strict unit match.
    assert package_amount(row, "ml", "milk") is None
    assert package_amount(row, "ml") is None
    assert package_amount(row, "g", "cream") == Decimal("200")


def test_schlagsahne_in_grams_prices_cream_automatically(db):
    from app.north_star_live_data import _AUTO_BIND_CACHE, build_live_context

    _AUTO_BIND_CACHE.clear()
    _offer(db, "lidl", "sahne-1", "MILBONA Schlagsahne", "200 g", "0.69")
    _offer(db, "aldi_nord", "lachs-1", "Lachsfiletportion", "300 g", "4.79")
    _offer(db, "lidl", "kaese-1", "Käsescheiben", "200 g", "1.79")
    context = build_live_context(db, "test-family", DAY, view="recipes")
    recipe = next(r for r in context["recipes"] if r["id"] == "salmon_pasta")
    # Pasta stays unpriced (no real pasta offer); cream now counts.
    assert recipe["price_coverage"] == "3/4"
    cream = next(i for i in recipe["ingredients"] if i["id"] == "cream")
    assert cream["product_name"] == "MILBONA Schlagsahne"
    assert cream["auto_bound"] is True
    _AUTO_BIND_CACHE.clear()


def test_ingredient_picker_shows_only_bindable_matches(db):
    from app.north_star_live_data import _AUTO_BIND_CACHE, build_live_context

    _AUTO_BIND_CACHE.clear()
    _offer(db, "aldi_nord", "kart-1", "Speisekartoffeln XXL", "5 kg", "3.33")
    _offer(db, "aldi_nord", "kart-2", "Süsskartoffeln", "1 kg", "2.49")
    _offer(db, "netto", "kart-3", "Kartoffelsalat", "500 g", "1.29")
    _offer(db, "netto", "kart-4", "Kartoffelchips", "150 g", "0.99")
    _offer(db, "lidl", "kart-5", "Frische Kartoffeln", "je 500 g", "1.10")
    _offer(db, "lidl", "reis-1", "Basmati Reis", "1 kg", "1.79")
    context = build_live_context(db, "test-family", DAY, view="deals",
                                 ingredient_id="potato")
    names = [o["name"] for o in context["offers"]]
    # Only the plainly-named, safely convertible potato product remains:
    # sweet potatoes, potato salad, chips and the per-piece-priced
    # "je 500 g" package are all excluded, exactly as binding would.
    assert names == ["Speisekartoffeln XXL"]
    assert context["total_count"] == 1
    # Without the picker, the deals view is the full catalogue.
    full = build_live_context(db, "test-family", DAY, view="deals")
    assert full["total_count"] >= 6
    _AUTO_BIND_CACHE.clear()



def test_gap_day_prices_recipes_from_latest_data_day(db):
    from datetime import date as _date

    _offer(db, "aldi_nord", "g1", "Lachsfiletportion", "300 g", "4.79")
    _offer(db, "aldi_nord", "g2", "Speisekartoffeln", "5 kg", "3.33")
    _offer(db, "aldi_nord", "g3", "Feldsalat", "150 g", "0.95")
    _offer(db, "aldi_nord", "g4", "Rapsöl", "750 ml", "1.69")
    gap = build_live_context(db, "test-family", _date(2026, 12, 27), view="recipes")
    salmon = next(r for r in gap["recipes"] if r["id"] == "salmon_potatoes")
    # 27.12 has no valid offers; pricing falls back to 26.12, the last
    # day of the seeded validity window, and says so on the card.
    assert salmon["price_coverage"] == "4/4"
    assert gap["pricing_day_label"] == "26.12.2026"
    assert "26.12.2026" in salmon["pricing_note"]
    # A day before any data never falls forward to future offers.
    early = build_live_context(db, "test-family", _date(2026, 12, 20), view="recipes")
    salmon = next(r for r in early["recipes"] if r["id"] == "salmon_potatoes")
    assert salmon["price_coverage"] == "0/4"
    assert early["pricing_day_label"] is None


def test_thousands_separator_package_prices_salmon_sane():
    """ALDI 'Lachsfiletseite' 1.200-g-Packung at 15.99 EUR: 500 g of
    salmon must cost ~6.66 EUR, not 6,662.50 (the dot is a German
    thousands separator, so the pack holds 1200 g)."""
    from types import SimpleNamespace

    from app.meal_pricing import package_amount, requirement_price

    row = SimpleNamespace(
        pricing_mode=None, package_text_raw="1.200-g-Packung"
    )
    assert package_amount(row, "g", "salmon") == Decimal("1200")
    priced = requirement_price(row, 500, "g", Decimal("15.99"), "salmon")
    assert priced["packs"] == 1
    assert priced["used_cost"] < Decimal("10")
