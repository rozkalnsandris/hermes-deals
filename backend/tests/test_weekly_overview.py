from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.db import get_db
from app.main import app
from app.models import Base, OfferCandidateRecord, SourceSnapshot
from app.north_star_live_data import build_live_context
from app.weekly_overview_service import weekly_overview

NOW = datetime(2026, 12, 24, 10, 0, tzinfo=timezone.utc)
WEEK_START = date(2026, 12, 21)  # Monday


@pytest.fixture
def data(monkeypatch):
    monkeypatch.setenv("HERMES_HOUSEHOLD_UI_ENABLED", "1")
    monkeypatch.setenv("HERMES_HOUSEHOLD_ID", "test-family")
    monkeypatch.delenv("HERMES_PUBLIC_ORIGIN", raising=False)
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)

    def db_session():
        with Session(engine) as db:
            yield db

    app.dependency_overrides[get_db] = db_session
    with Session(engine, expire_on_commit=False) as db, TestClient(app) as client:
        yield db, client
    app.dependency_overrides.clear()
    engine.dispose()


def _snapshot(db, chain, collected_at):
    snapshot = SourceSnapshot(
        id=uuid.uuid4(),
        source_chain=chain,
        source_url="https://example.invalid/test",
        collected_at=collected_at,
        strategy_hint="test",
        success=True,
    )
    db.add(snapshot)
    db.flush()
    return snapshot


def _offer(db, snapshot, chain, offer_id, valid_from, valid_until,
           collected_at=None):
    db.add(
        OfferCandidateRecord(
            id=uuid.uuid4(),
            snapshot_id=snapshot.id,
            source_chain=chain,
            source_store_external_id="store-1",
            source_offer_id=offer_id,
            product_name_raw="Test",
            brand_raw=None,
            package_text_raw="1 kg",
            price_eur=Decimal("1.99"),
            valid_from=valid_from,
            valid_until=valid_until,
            collected_at=collected_at or snapshot.collected_at,
            source_url="https://example.invalid/test",
            parser_version="test",
            raw_payload={},
        )
    )
    db.commit()


def _seed_states(db):
    recent = datetime(2026, 12, 24, 8, 0, tzinfo=timezone.utc)
    # netto: available, Mon batch + a Wednesday special-period start.
    snap = _snapshot(db, "netto", recent)
    _offer(db, snap, "netto", "n1", date(2026, 12, 21), date(2026, 12, 24))
    _offer(db, snap, "netto", "n2", date(2026, 12, 21), date(2026, 12, 24))
    _offer(db, snap, "netto", "n3", date(2026, 12, 23), date(2026, 12, 26))
    # lidl: only next week's campaign collected so far.
    snap = _snapshot(db, "lidl", recent)
    _offer(db, snap, "lidl", "l1", date(2026, 12, 28), date(2027, 1, 2))
    # aldi_nord: collected recently, genuinely nothing this week.
    _snapshot(db, "aldi_nord", recent)
    # edeka: last collection is 10 days old.
    _snapshot(db, "edeka", datetime(2026, 12, 14, 8, 0, tzinfo=timezone.utc))
    # kaufland: no snapshot at all.


def test_states_and_active_days(data):
    db, _client = data
    _seed_states(db)
    overview = weekly_overview(db, WEEK_START, now=NOW)
    by_chain = {row.source_chain: row for row in overview.retailers}

    netto = by_chain["netto"]
    assert netto.state == "available"
    assert netto.total_offers == 3
    assert netto.active_by_day == (2, 2, 3, 3, 1, 1, 0)

    lidl = by_chain["lidl"]
    assert lidl.state == "not_published_yet"
    assert lidl.next_start == date(2026, 12, 28)
    assert lidl.total_offers == 0

    assert by_chain["aldi_nord"].state == "no_offers"
    assert by_chain["edeka"].state == "stale_data"
    assert by_chain["kaufland"].state == "source_unavailable"


def test_duplicate_collections_count_once(data):
    db, _client = data
    # The same offer identity collected on three days counts once.
    for day in (22, 23, 24):
        collected = datetime(2026, 12, day, 8, 0, tzinfo=timezone.utc)
        snap = _snapshot(db, "netto", collected)
        _offer(
            db, snap, "netto", "n1",
            date(2026, 12, 21), date(2026, 12, 24),
            collected_at=collected,
        )
    overview = weekly_overview(db, WEEK_START, now=NOW)
    netto = next(r for r in overview.retailers if r.source_chain == "netto")
    assert netto.total_offers == 1


def test_api_and_panel(data):
    db, client = data
    _seed_states(db)
    response = client.get(
        "/api/v1/weekly-overview", params={"week_start": "2026-12-21"}
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["week_end"] == "2026-12-27"
    states = {row["source_chain"]: row["state"] for row in payload["retailers"]}
    assert states["netto"] == "available"
    assert states["kaufland"] == "source_unavailable"

    context = build_live_context(db, "test-family", date(2026, 12, 24),
                                  view="overview")
    rows = {row["chain"]: row for row in context["weekly_overview"]}
    assert rows["netto"]["state_label"] == "Ir akcijas"
    assert rows["lidl"]["next_start_label"] == "28.12."
    assert rows["netto"]["days"][0]["count"] == 2  # Monday batch in force
    assert rows["netto"]["days"][2]["count"] == 3  # + Wednesday special period
    assert rows["netto"]["days"][5]["count"] == 1  # only the Wed batch reaches Saturday

    page = client.get("/ui/home/?view=overview&date=2026-12-24")
    assert page.status_code == 200, page.text
    assert "weekly-panel" in page.text
    assert "Ir akcijas" in page.text


def test_weekly_overview_endpoint_defaults_to_current_week(data):
    # Regression: the default-week branch used timedelta without importing
    # it in app.main, so a parameterless request returned 500. The UI
    # always passes a week, which is why this only showed in API logs.
    _db, client = data
    response = client.get("/api/v1/weekly-overview")
    assert response.status_code == 200
    payload = response.json()
    week_start = date.fromisoformat(payload["week_start"])
    assert week_start.weekday() == 0
    assert date.fromisoformat(payload["week_end"]) == week_start + timedelta(days=6)
    assert len(payload["retailers"]) == 5
