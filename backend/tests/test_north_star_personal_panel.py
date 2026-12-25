"""#1312: "Tieši jums izdevīgi piedāvājumi" overview panel.

Tier 1 is the household's own choices (personal_offers, unchanged);
tier 2 fills to six rows by honest savings with alcohol/non-food
guards, a per-store cap and a savings floor. Computed −%/savings
badges must pass the § 11 PAngV 30-day gate; UVP references and
source-printed percentages never become computed savings.
"""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import re

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.db import get_db
from app.main import app
from app.models import Base, OfferCandidateRecord, SourceSnapshot
from app.north_star_live_data import build_live_context

DAY = date(2026, 10, 1)
TIER2 = "Lielākais ietaupījums šonedēļ"


@pytest.fixture(autouse=True)
def _fresh_family_panel_cache():
    from app.north_star_live_data import _clear_family_panel_cache

    _clear_family_panel_cache()
    yield
    _clear_family_panel_cache()


@pytest.fixture
def data(monkeypatch):
    monkeypatch.setenv("HERMES_HOUSEHOLD_UI_ENABLED", "1")
    monkeypatch.setenv("HERMES_HOUSEHOLD_ID", "test-family")
    monkeypatch.delenv("HERMES_PUBLIC_ORIGIN", raising=False)
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)

    def db_session():
        with Session(engine) as db:
            yield db

    app.dependency_overrides[get_db] = db_session
    with Session(engine, expire_on_commit=False) as db, TestClient(app) as client:
        yield db, client, engine
    app.dependency_overrides.clear()
    engine.dispose()


def offer(db, *, name="Käse", price="1.29", regular=None, chain="lidl",
          store="one", sku="sku-1", collected=None, **values):
    collected = collected or datetime(2026, 10, 1, 8, tzinfo=timezone.utc)
    snapshot = SourceSnapshot(
        source_chain=chain, source_url="https://example.invalid/test",
        collected_at=collected, strategy_hint="test", success=True)
    db.add(snapshot)
    db.flush()
    fields = dict(
        snapshot_id=snapshot.id, source_chain=chain,
        source_store_external_id=store, source_offer_id=sku,
        product_name_raw=name, price_eur=Decimal(price),
        regular_price_eur=Decimal(regular) if regular is not None else None,
        package_text_raw="200 g", brand_raw="Test", unit_label="g",
        valid_from=date(2026, 9, 28), valid_until=date(2026, 10, 4),
        collected_at=collected, source_url="https://example.invalid/test",
        parser_version="test")
    fields.update(values)
    row = OfferCandidateRecord(**fields)
    db.add(row)
    db.commit()
    return row


def form_values(client, view="list"):
    page = client.get(f"/ui/home/?view={view}&date=2026-10-01")
    assert page.status_code == 200, page.text
    return {"csrf_token": re.search(r'name="csrf_token" value="([^"]+)"', page.text)[1],
            "version": re.search(r'name="version" value="([^"]+)"', page.text)[1],
            "date": "2026-10-01", "return_view": view}


def post(client, action, **values):
    form = form_values(client)
    return client.post(f"/ui/home/actions/{action}", data={**form, **values},
                       headers={"Origin": "http://testserver"})


def panel(db):
    return build_live_context(db, "test-family", DAY)["panel_deals"]


def test_panel_fill_ranks_by_savings_with_store_cap_and_floor(data):
    db, _client, _ = data
    a1 = offer(db, name="Gouda", sku="a1", chain="aldi_nord", price="1.00", regular="4.00")
    a2 = offer(db, name="Salami", sku="a2", chain="aldi_nord", price="1.00", regular="3.50")
    a3 = offer(db, name="Butter", sku="a3", chain="aldi_nord", price="1.00", regular="3.00")
    offer(db, name="Joghurt", sku="a4", chain="aldi_nord", price="1.00", regular="2.50")
    e1 = offer(db, name="Quark", sku="e1", chain="edeka", price="1.00", regular="2.00")
    offer(db, name="Milch", sku="l0", chain="lidl", price="1.29", regular="1.69")
    l1 = offer(db, name="Eier", sku="l1", chain="lidl", price="1.00", regular="1.60")
    rows = panel(db)
    # ALDI's 4th row (1.50 €) is cut by the 3-per-store cap; the Lidl
    # 0.40 € row is under the 0.50 € floor.
    assert [r["id"] for r in rows] == [str(a1.id), str(a2.id), str(a3.id), str(e1.id), str(l1.id)]
    assert all(r["reasons"] == [TIER2] for r in rows)
    assert [r["savings"] for r in rows] == [
        Decimal("3.00"), Decimal("2.50"), Decimal("2.00"),
        Decimal("1.00"), Decimal("0.60")]


def test_panel_fill_excludes_alcohol_and_nonfood_but_keeps_pork_and_grapes(data):
    db, _client, _ = data
    offer(db, name="Tennessee Whiskey", sku="w1", chain="aldi_nord",
          price="12.99", regular="17.99", brand_raw="JACK DANIEL'S",
          description_raw="40 % Vol.")
    offer(db, name="Elektrische Zahnbürste", sku="z1", chain="aldi_nord",
          price="27.99", regular="49.99", brand_raw="ORAL-B")
    offer(db, name="Original Lagerbier", sku="b1", chain="lidl",
          price="0.85", regular="1.85", brand_raw="Heineken",
          description_raw="Lagerbier")
    pork = offer(db, name="Schweinebauch", sku="p1", chain="edeka",
                 price="3.00", regular="5.00", brand_raw=None)
    grapes = offer(db, name="Weintrauben hell", sku="g1", chain="edeka",
                   price="1.50", regular="3.00", brand_raw=None)
    rows = panel(db)
    assert [r["id"] for r in rows] == [str(pork.id), str(grapes.id)]


def test_panel_tier1_comes_first_and_is_never_guarded(data):
    db, client, _ = data
    whiskey = offer(db, name="Tennessee Whiskey", sku="w1", chain="aldi_nord",
                    price="12.99", regular="17.99", brand_raw="JACK DANIEL'S",
                    description_raw="40 % Vol.")
    food = offer(db, name="Gouda", sku="a1", chain="aldi_nord",
                 price="1.00", regular="4.00")
    post(client, "favorite", product_id=str(whiskey.id))
    rows = panel(db)
    # The family's own favourite stays first even though it is alcohol;
    # the guard only applies to the savings fill behind it.
    assert [r["id"] for r in rows] == [str(whiskey.id), str(food.id)]
    assert rows[0]["reasons"] == ["Saglabāts favorītos"]
    assert rows[1]["reasons"] == [TIER2]


def _gate_series(db, *, prior_price, prior_days=(-10, -6, -2)):
    current = offer(db, name="Gate Käse", sku="gate", price="1.49", regular="1.99")
    for offset in prior_days:
        offer(db, name="Gate Käse", sku="gate", price=prior_price, regular="1.99",
              collected=datetime(2026, 10, 1, 8, tzinfo=timezone.utc) + timedelta(days=offset))
    return current


def test_badge_gate_blocks_discount_above_prior_30d_minimum(data):
    db, _client, _ = data
    current = _gate_series(db, prior_price="1.00")
    rows = panel(db)
    assert [r["id"] for r in rows] == [str(current.id)]
    row = rows[0]
    # Price and struck regular price stay; the computed badge does not.
    assert row["badge_gate"] == "blocked"
    assert row["discount"] is None and row["savings"] is None
    assert row["savings_label"] == "—"
    assert row["reference_label"] == "1,99 €"
    assert row["price_label"] == "1,49 €"


def test_badge_gate_passes_when_price_matches_prior_minimum(data):
    db, _client, _ = data
    _gate_series(db, prior_price="1.49")
    row = panel(db)[0]
    assert row["badge_gate"] == "passed"
    assert row["discount"] == 25
    assert row["savings"] == Decimal("0.50")


def test_badge_gate_insufficient_history_keeps_badge_but_counts(data):
    db, _client, _ = data
    _gate_series(db, prior_price="1.00", prior_days=(-2,))
    row = panel(db)[0]
    assert row["badge_gate"] == "insufficient_history"
    assert row["discount"] == 25


def test_uvp_reference_never_yields_discount_or_savings(data):
    db, client, _ = data
    uvp = offer(db, name="UVP Produkt", sku="u1", chain="netto", price="1.49",
                reference_price_eur=Decimal("2.49"), reference_price_kind="uvp")
    post(client, "favorite", product_id=str(uvp.id))
    rows = panel(db)
    assert [r["id"] for r in rows] == [str(uvp.id)]
    row = rows[0]
    assert row["reference_label"] == "UVP 2,49 €"
    assert row["discount"] is None and row["source_discount"] is None
    assert row["savings"] is None and row["savings_label"] == "—"


def test_aldi_payload_uvp_label_demotes_stored_regular(data):
    db, client, _ = data
    payload = {"currentPrice": {"priceValue": 1.59, "strikePrice": {
        "strikePriceValue": 3.79, "strikePriceLabel": "UVP"}}}
    row = offer(db, name="ALDI UVP", sku="au1", chain="aldi_nord",
                price="1.59", regular="3.79", raw_payload=payload)
    post(client, "favorite", product_id=str(row.id))
    quote = panel(db)[0]
    assert quote["reference_label"] == "UVP 3,79 €"
    assert quote["discount"] is None and quote["savings"] is None


def test_aldi_unlabelled_strike_still_counts_as_regular(data):
    db, client, _ = data
    payload = {"currentPrice": {"priceValue": 1.59, "strikePrice": {
        "strikePriceValue": 3.79}}}
    row = offer(db, name="ALDI statt", sku="as1", chain="aldi_nord",
                price="1.59", regular="3.79", raw_payload=payload)
    post(client, "favorite", product_id=str(row.id))
    quote = panel(db)[0]
    assert quote["reference_label"] == "3,79 €"
    assert quote["discount"] == 58
    assert quote["savings"] == Decimal("2.20")


def test_lidl_source_discount_shows_without_savings(data):
    db, client, _ = data
    row = offer(db, name="Lidl Quelle", sku="lq1", chain="lidl",
                price="1.29", discount_percent=37)
    post(client, "favorite", product_id=str(row.id))
    quote = panel(db)[0]
    assert quote["discount"] is None
    assert quote["source_discount"] == 37
    assert quote["savings"] is None and quote["savings_label"] == "—"
    page = client.get("/ui/home/?view=overview&date=2026-10-01")
    assert "avota atlaide" in page.text and "−37%" in page.text


def test_panel_renders_table_rows_and_favorite_form(data):
    db, client, _ = data
    row = offer(db, name="Gouda", sku="a1", chain="aldi_nord",
                price="1.00", regular="4.00")
    page = client.get("/ui/home/?view=overview&date=2026-10-01")
    assert page.status_code == 200, page.text
    assert "Tieši jums izdevīgi piedāvājumi" in page.text
    assert 'class="deal-table"' in page.text
    assert TIER2 in page.text
    assert f'name="product_id" value="{row.id}"' in page.text
    assert "/actions/favorite" in page.text
