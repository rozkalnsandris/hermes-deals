"""#1315: overview "Cenu attīstība" panel — up to three favourite
price series (weekly last observations, gaps stay gaps, delta against
the first observation in the five-week window)."""
from datetime import date, datetime, timezone
from decimal import Decimal
import re

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.db import get_db
from app.main import app
from app.models import Base, OfferCandidateRecord, SourceSnapshot
from app.north_star_live_data import build_live_context

DAY = date(2026, 10, 14)  # Wednesday; window Mondays 14.09.–12.10.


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
    engine = create_engine("sqlite+pysqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)

    def db_session():
        with Session(engine) as db:
            yield db

    app.dependency_overrides[get_db] = db_session
    with Session(engine, expire_on_commit=False) as db, TestClient(app) as client:
        yield db, client
    app.dependency_overrides.clear()
    engine.dispose()


def offer(db, *, name, price, collected, chain="aldi_nord", sku="sku-1", package="1 gab.", store="one"):
    stamp = datetime(*collected, 8, tzinfo=timezone.utc)
    snapshot = SourceSnapshot(source_chain=chain, source_url="https://example.invalid/test", collected_at=stamp, strategy_hint="test", success=True)
    db.add(snapshot)
    db.flush()
    row = OfferCandidateRecord(
        snapshot_id=snapshot.id, source_chain=chain, source_store_external_id=store,
        source_offer_id=sku, product_name_raw=name, price_eur=Decimal(price),
        package_text_raw=package, brand_raw="Test", unit_label=None, unit_price_eur=None,
        valid_from=date(2026, 9, 1), valid_until=date(2026, 12, 31),
        collected_at=stamp, source_url="https://example.invalid/test", parser_version="test")
    db.add(row)
    db.commit()
    return row


def series(db, name, sku, points, **kwargs):
    """Create one price series from (year, month, day, price) points;
    returns the first row (the one the household favourites)."""
    first = None
    for year, month, day, price in points:
        row = offer(db, name=name, sku=sku, price=price, collected=(year, month, day), **kwargs)
        if first is None:
            first = row
    return first


def form_values(client, view="list"):
    page = client.get(f"/ui/home/?view={view}&date={DAY.isoformat()}")
    assert page.status_code == 200, page.text
    return {"csrf_token": re.search(r'name="csrf_token" value="([^"]+)"', page.text)[1],
            "version": re.search(r'name="version" value="([^"]+)"', page.text)[1],
            "date": DAY.isoformat(), "return_view": view}


def favourite(client, row):
    form = form_values(client)
    response = client.post("/ui/home/actions/favorite", data={**form, "product_id": str(row.id)}, headers={"Origin": "http://testserver"})
    assert response.status_code == 200, response.text


def panel(db):
    return build_live_context(db, "test-family", DAY)["price_panel"]


def cheese_and_milk(db, client):
    """A: 3 weekly points with gaps (slots 0/2/4). B: 2 adjacent
    weekly points (slots 3/4), two observations in the first week."""
    milk = series(db, "Piens", "piens", [
        (2026, 10, 6, "1.35"), (2026, 10, 7, "1.29"), (2026, 10, 13, "1.19"),
    ], chain="lidl", package="1 l")
    cheese = series(db, "Ofenkäse", "ofenkase", [
        (2026, 9, 15, "3.79"), (2026, 9, 30, "3.79"), (2026, 10, 13, "3.49"),
    ])
    favourite(client, milk)    # favourited first on purpose:
    favourite(client, cheese)  # ranking must come from data, not order
    return cheese, milk


def test_panel_ranks_by_data_and_uses_weekly_last_observation(data):
    db, client = data
    cheese_and_milk(db, client)
    result = panel(db)
    assert [s["name"] for s in result["series"]] == ["Ofenkäse", "Piens"]
    a, b = result["series"]
    assert a["color"] == "#34b34c" and b["color"] == "#e8b724"
    assert a["store_label"] == "ALDI Nord" and b["store_label"] == "LIDL"
    # A: three weekly points in slots 0, 2, 4 — gaps stay gaps.
    assert [p.split(",")[0] for p in a["points"].split()] == ["0.0", "300.0", "600.0"]
    assert a["segments"] == []
    assert a["price_label"] == "3,49 €"
    assert a["delta_label"] == "−0,30 € pret 15.09."
    # B: the week's point is its LAST observation (1,29 on 07.10.,
    # not 1,35 on 06.10.); slots 3 and 4 are neighbours -> one segment.
    scale = Decimal("3.79") * Decimal("1.15")
    y = 160 - float(Decimal("1.29") / scale) * 140
    assert b["points"].split()[0] == f"450.0,{y:.1f}"
    assert len(b["segments"]) == 1 and len(b["segments"][0].split()) == 2
    assert b["price_label"] == "1,19 €"
    assert b["delta_label"] == "−0,16 € pret 06.10."
    # Axis: real maximum of the drawn data, labelled honestly.
    assert result["chart"]["max_label"] == "3,79 €"
    assert result["chart"]["min_label"] == "0 €"
    assert result["chart"]["labels"] == ["14.09.2026", "14.10.2026"]
    assert result["notes"] == [] and result["has_favorites"] is True


def test_threshold_one_observation_day_vs_two(data):
    db, client = data
    one = series(db, "Vienas dienas siers", "one-day", [(2026, 10, 12, "2.19")])
    two = series(db, "Divu dienu siers", "two-day", [
        (2026, 10, 12, "2.19"), (2026, 10, 13, "2.09"),
    ])
    favourite(client, one)
    favourite(client, two)
    result = panel(db)
    assert [s["name"] for s in result["series"]] == ["Divu dienu siers"]
    drawn = result["series"][0]
    # Two days in one week: a single weekly point, no line segment,
    # but the delta still compares first and last observation.
    assert len(drawn["points"].split()) == 1 and drawn["segments"] == []
    assert drawn["delta_label"] == "−0,10 € pret 12.10."
    assert drawn["price_label"] == "2,09 €"
    assert len(result["notes"]) == 1
    assert result["notes"][0]["name"] == "Vienas dienas siers"
    assert "Tikai viena novērojumu diena" in result["notes"][0]["reason"]


def test_top_three_limit_with_overflow_note(data):
    db, client = data
    weeks = [(2026, 9, 15), (2026, 9, 22), (2026, 9, 29), (2026, 10, 6), (2026, 10, 13)]
    rows = {}
    for count in (2, 3, 4, 5):  # favourited weakest-first on purpose
        points = [(*day, "2.00") for day in weeks[:count]]
        rows[count] = series(db, f"Sērija {count}", f"series-{count}", points)
        favourite(client, rows[count])
    result = panel(db)
    assert [s["name"] for s in result["series"]] == ["Sērija 5", "Sērija 4", "Sērija 3"]
    assert [len(s["points"].split()) for s in result["series"]] == [5, 4, 3]
    assert len(result["notes"]) == 1
    assert result["notes"][0]["name"] == "Sērija 2"
    assert "līdz 3 līnijām" in result["notes"][0]["reason"]


def test_favourite_without_price_basis_gets_honest_note(data):
    db, client = data
    row = offer(db, name="EDEKA jogurts", price="0.89", collected=(2026, 10, 13),
                chain="edeka", sku="edeka-1", package="")
    favourite(client, row)
    result = panel(db)
    assert result["series"] == [] and result["has_favorites"] is True
    assert len(result["notes"]) == 1
    assert result["notes"][0]["name"] == "EDEKA jogurts"
    assert "Salīdzināmas cenas bāze nav zināma" in result["notes"][0]["reason"]


def test_empty_state_without_favourites(data):
    db, client = data
    result = panel(db)
    assert result["series"] == [] and result["notes"] == []
    assert result["has_favorites"] is False
    page = client.get(f"/ui/home/?view=overview&date={DAY.isoformat()}")
    assert page.status_code == 200, page.text
    assert "Cenu attīstība" in page.text
    assert "Seko savu produktu cenām" in page.text


def test_render_overview_panel_with_two_series(data):
    db, client = data
    cheese_and_milk(db, client)
    page = client.get(f"/ui/home/?view=overview&date={DAY.isoformat()}")
    assert page.status_code == 200, page.text
    start = page.text.index("Cenu attīstība")
    section = page.text[start:page.text.index("</section>", start)]
    assert "chart-series-row" in section
    assert "Ofenkäse" in section and "Piens" in section
    assert "−0,30 € pret 15.09." in section
    assert "−0,16 € pret 06.10." in section
    assert "3,79 €" in section  # axis maximum label = real data maximum
    # Only B has neighbouring weeks: exactly one polyline (one segment).
    assert section.count("<polyline") == 1
