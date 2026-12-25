"""#1313: overview meal-ideas panel aligned to the mockup.

The engine already ranked the catalogue (coverage share down, then
EUR/portion up); the panel used to show catalogue order instead, so
the cheapest fully priced recipe could miss the panel entirely.
This pins: the panel takes the engine's top-4, a partial recipe
never shows a EUR/portion figure (only "cenas zin\u0101mas X/Y"), the
photo is the main (first, name-giving) ingredient's chosen offer
photo with an emoji fallback, and the EUR/portion value recomputes
from the fixture offers.
"""
from datetime import date, datetime, timezone
from decimal import Decimal
import uuid

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.db import get_db
from app.household_service import change_household, read_household
from app.main import app
from app.models import Base, OfferCandidateRecord, SourceSnapshot
from app.north_star_live_data import (
    _AUTO_BIND_CACHE, _ideas_label, build_live_context, money)

DAY = date(2026, 12, 24)
COLLECTED = datetime(2026, 12, 24, 8, 0, tzinfo=timezone.utc)
POTATO_IMG = "https://example.invalid/kartupeli.jpg"
SALMON_IMG = "https://example.invalid/lasis.jpg"


@pytest.fixture
def data(monkeypatch):
    monkeypatch.setenv("HERMES_HOUSEHOLD_UI_ENABLED", "1")
    monkeypatch.setenv("HERMES_HOUSEHOLD_ID", "test-family")
    monkeypatch.delenv("HERMES_PUBLIC_ORIGIN", raising=False)
    _AUTO_BIND_CACHE.clear()
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)

    def db_session():
        with Session(engine) as db:
            yield db

    app.dependency_overrides[get_db] = db_session
    with Session(engine, expire_on_commit=False) as db, TestClient(app) as client:
        yield db, client
    app.dependency_overrides.clear()
    engine.dispose()


def _offer(db, offer_id, name, package, price, image=None):
    snapshot = SourceSnapshot(
        id=uuid.uuid4(), source_chain="netto",
        source_url="https://example.invalid/test",
        collected_at=COLLECTED, strategy_hint="test", success=True)
    db.add(snapshot)
    db.flush()
    row = OfferCandidateRecord(
        id=uuid.uuid4(), snapshot_id=snapshot.id, source_chain="netto",
        source_store_external_id="store-1", source_offer_id=offer_id,
        product_name_raw=name, brand_raw=None, package_text_raw=package,
        price_eur=Decimal(price), valid_from=date(2026, 12, 21),
        valid_until=date(2026, 12, 26), collected_at=COLLECTED,
        source_url="https://example.invalid/test", parser_version="test",
        raw_payload={}, source_image_url=image)
    db.add(row)
    db.commit()
    return row


def _bind(db, ingredient, offer):
    _state, version = read_household(db, "test-family")
    change_household(db, "test-family", version, "ingredient_bind",
                     {"ingredient_id": ingredient,
                      "product_id": str(offer.id)})


def _seed(db):
    """Bind six ingredients; the catalogue order then differs from
    the engine rank (salmon is catalogue #1 but the dearer recipe)."""
    _bind(db, "potato", _offer(db, "p1", "Kartupe\u013ci", "1 kg", "0.99",
                               image=POTATO_IMG))
    _bind(db, "eggs", _offer(db, "e1", "Olas", "10 Stück", "1.59"))
    _bind(db, "pepper", _offer(db, "pp1", "Paprika", "500 g", "1.49"))
    _bind(db, "oil", _offer(db, "o1", "E\u013c\u013ca", "750 ml", "1.69"))
    _bind(db, "salmon", _offer(db, "s1", "Lachsfilet", "500 g", "4.99",
                               image=SALMON_IMG))
    _bind(db, "salad", _offer(db, "sa1", "Sal\u0101ti", "150 g", "0.95"))


def _panel(db):
    context = build_live_context(db, "test-family", DAY, view="overview")
    return context, context["panel_recipes"]


def test_panel_follows_engine_rank_not_catalogue_order(data):
    db, _client = data
    _seed(db)
    context, panel = _panel(db)
    # Catalogue order starts with the salmon recipe; the rank must
    # lead with the cheaper fully priced potato pan instead.
    assert context["recipes"][0]["id"] == "salmon_potatoes"
    assert [r["id"] for r in panel] == [
        "potato_egg_pan", "salmon_potatoes",
        "chicken_pepper_pan", "chicken_rice"]
    assert context["panel_recipes_label"] == \
        "6 idejas no šīs nedēļas piedāvājumiem"
    # Suggested labels stay with the engine's top-2.
    assert [r["id"] for r in panel if r.get("suggested")] == \
        ["potato_egg_pan", "salmon_potatoes"]


def test_panel_portion_price_recomputes_from_offers(data):
    db, _client = data
    _seed(db)
    _context, panel = _panel(db)
    # Used-quantity value of the potato pan's four ingredients,
    # divided by the 4 servings the catalogue amounts describe.
    expected = (
        Decimal(800) / 1000 * Decimal("0.99")
        + Decimal(6) / 10 * Decimal("1.59")
        + Decimal(300) / 500 * Decimal("1.49")
        + Decimal(20) / 750 * Decimal("1.69")) / 4
    assert panel[0]["cost_label"] == money(expected)
    assert panel[0]["price_complete"] is True


def test_partial_recipe_in_panel_has_no_portion_price(data):
    db, _client = data
    _seed(db)
    _context, panel = _panel(db)
    partial = panel[2]
    assert partial["id"] == "chicken_pepper_pan"
    assert partial["price_complete"] is False
    assert partial["price_coverage"] == "2/4"
    assert partial["cost_label"] == "—"


def test_photo_is_main_ingredient_offer_with_emoji_fallback(data):
    db, _client = data
    _seed(db)
    context, panel = _panel(db)
    by_id = {r["id"]: r for r in panel}
    # Main ingredient priced and photographed -> its offer photo.
    assert by_id["potato_egg_pan"]["photo_url"] == POTATO_IMG
    assert by_id["potato_egg_pan"]["photo_name"] == "Kartupe\u013ci"
    assert by_id["salmon_potatoes"]["photo_url"] == SALMON_IMG
    # Main ingredient (chicken) has no offer at all -> no photo,
    # even though other ingredients of the recipe are priced.
    assert by_id["chicken_pepper_pan"]["photo_url"] is None
    # Pasta is the main ingredient of the salmon pasta and is not
    # priced, so the priced salmon does not lend it a photo either.
    pasta = next(r for r in context["recipes"]
                 if r["id"] == "salmon_pasta")
    assert pasta["photo_url"] is None


def test_panel_render_rank_photo_and_honest_partial(data):
    db, client = data
    _seed(db)
    page = client.get("/ui/home/?view=overview&date=2026-12-24")
    assert page.status_code == 200
    panel = page.text.split("meals-panel", 1)[1].split("shopping-panel", 1)[0]
    names = ["Kartupe\u013cu panna ar ol\u0101m un papriku",
             "Laša fileja ar kartupe\u013ciem un sal\u0101tiem",
             "Vistas panna ar papriku un tom\u0101tiem",
             "Vistas un rīsu panna ar papriku"]
    positions = [panel.index(name) for name in names]
    assert positions == sorted(positions)
    assert f'<img src="{POTATO_IMG}"' in panel
    assert "Galvenā sastāvdaļa: Kartupe\u013ci" in panel
    # Only the two fully priced recipes carry a EUR/portion badge;
    # the partial ones show their coverage and no figure at all.
    assert panel.count("cost-tag") == 2
    assert "cenas zin\u0101mas 2/4 sastāvda\u013c\u0101m" in panel
    assert "— / porcija" not in panel
    assert "6 idejas no šīs nedēļas piedāvājumiem" in panel
    assert "izlietotā sastāvda\u013cu daudzuma" in panel
    assert "Skatīt recepti" in panel
    assert "Recepte un porcijas" not in panel
    assert "Skatīt visas receptes" in panel
    # Coverage numbers agree with the Recipes view (same context).
    recipes_page = client.get("/ui/home/?view=recipes&date=2026-12-24")
    assert recipes_page.status_code == 200
    assert "cenas 2/4 sastāvda\u013c\u0101m" in recipes_page.text


def test_panel_empty_state_when_nothing_is_priced(data):
    db, client = data
    context, panel = _panel(db)
    assert panel == []
    assert context["panel_recipes_label"] == \
        "0 ideju no šīs nedēļas piedāvājumiem"
    page = client.get("/ui/home/?view=overview&date=2026-12-24")
    assert page.status_code == 200
    panel_html = page.text.split("meals-panel", 1)[1] \
        .split("shopping-panel", 1)[0]
    assert "Šonedē\u013c vēl nav izcenotu recepšu" in panel_html
    assert "recipe-list" not in panel_html


def test_ideas_label_inflection():
    assert _ideas_label(0) == "0 ideju no šīs nedēļas piedāvājumiem"
    assert _ideas_label(1) == "1 ideja no šīs nedēļas piedāvājumiem"
    assert _ideas_label(4) == "4 idejas no šīs nedēļas piedāvājumiem"
