from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.db import get_db
from app.family_cli import apply_spec
from app.household_service import change_household, read_household
from app.main import app
from app.models import Base, OfferCandidateRecord, SourceSnapshot
from app.north_star_live_data import build_live_context

DAY = date(2026, 12, 24)
COLLECTED = datetime(2026, 12, 24, 8, 0, tzinfo=timezone.utc)

SPEC = {
    "spec_version": 1,
    "family": {
        "family_key": "fresh-blueberries",
        "display_name": "Kulturheidelbeeren",
        "normalized_name": "heidelbeeren",
        "variant_key": None,
        "comparison_dimension": "mass",
        "status": "active",
    },
    "members": [
        {
            "canonical": {
                "display_name": "Kulturheidelbeeren",
                "normalized_name": "kulturheidelbeeren",
                "brand_display": None,
                "brand_normalized": None,
                "item_quantity_value": "300",
                "item_quantity_unit": "g",
                "pack_count": 1,
                "gtin14": None,
                "category_key": "fruit",
            },
            "relation_type": "direct_peer",
            "offers": [
                {
                    "source_chain": "aldi_nord",
                    "source_offer_id": "67720000005",
                    "source_store_external_id": None,
                    "expect": {
                        "price_eur": "3.99",
                        "package_text_raw": "300-g-Schale",
                        "unit_price_eur": "13.30",
                    },
                }
            ],
        },
        {
            "canonical": {
                "display_name": "Heidelbeeren",
                "normalized_name": "heidelbeeren",
                "brand_display": None,
                "brand_normalized": None,
                "item_quantity_value": "125",
                "item_quantity_unit": "g",
                "pack_count": 1,
                "gtin14": None,
                "category_key": "fruit",
            },
            "relation_type": "direct_peer",
            "offers": [
                {
                    "source_chain": "netto",
                    "source_offer_id": "43047:2026-12-21:2026-12-24",
                    "source_store_external_id": "5659",
                    "expect": {
                        "price_eur": "1.69",
                        "package_text_raw": "125 g Schale",
                    },
                }
            ],
        },
    ],
    "audit": {"reason": "test canary"},
}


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


def _snapshot(db, chain):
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
    return snapshot


def _offer(db, snapshot, chain, offer_id, store, name, package, price,
           unit_price, unit_label, valid_from, valid_until):
    row = OfferCandidateRecord(
        id=uuid.uuid4(),
        snapshot_id=snapshot.id,
        source_chain=chain,
        source_store_external_id=store,
        source_offer_id=offer_id,
        product_name_raw=name,
        brand_raw=None,
        package_text_raw=package,
        price_eur=Decimal(price),
        unit_price_eur=Decimal(unit_price) if unit_price else None,
        unit_label=unit_label,
        valid_from=valid_from,
        valid_until=valid_until,
        collected_at=COLLECTED,
        source_url="https://example.invalid/test",
        parser_version="test",
        raw_payload={},
    )
    db.add(row)
    db.commit()
    return row


def _bind(db, household, offer):
    _state, version = read_household(db, household)
    change_household(db, household, version, "add",
                     {"product_id": str(offer.id)})


def test_expired_offer_is_surfaced_not_silent(data):
    db, _client = data
    snap = _snapshot(db, "netto")
    offer = _offer(
        db, snap, "netto", "n-old", "5659", "Heidelbeeren", "125 g Schale",
        "1.69", None, None, date(2026, 12, 21), date(2026, 12, 24),
    )
    _bind(db, "test-family", offer)
    context = build_live_context(db, "test-family", date(2026, 12, 26),
                                  view="list")
    (row,) = context["shopping"]["rows"]
    assert row["status_label"] == "Akcija beigās 24.12."
    assert row["price_label"] == "—"  # never priced as current
    assert context["shopping"]["unknown_count"] == 1


def test_family_alternative_suggested_for_bound_item(data):
    db, _client = data
    snap = _snapshot(db, "aldi_nord")
    _offer(db, snap, "aldi_nord", "67720000005", None, "Kulturheidelbeeren",
           "300-g-Schale", "3.99", "13.30", "(1 kg = 13.30)",
           date(2026, 12, 21), date(2026, 12, 26))
    snap = _snapshot(db, "netto")
    netto = _offer(db, snap, "netto", "43047:2026-12-21:2026-12-24", "5659",
                   "Heidelbeeren", "125 g Schale", "1.69", None, None,
                   date(2026, 12, 21), date(2026, 12, 24))
    apply_spec(db, SPEC)
    _bind(db, "test-family", netto)
    context = build_live_context(db, "test-family", DAY, view="list")
    (row,) = context["shopping"]["rows"]
    assert row["alternative_label"] is not None
    assert "ALDI Nord" in row["alternative_label"]
    assert "13,30 €/kg" in row["alternative_label"]
    assert row["status_label"] is None  # still current today


def test_import_action_and_export(data):
    db, client = data
    _state, version = read_household(db, "test-family")
    change_household(db, "test-family", version, "import",
                     {"text": "Piens\nMaize\nPiens\n\n- Olas"})
    state, _version = read_household(db, "test-family")
    items = {item["name"]: item for item in state["shopping"]}
    assert items["Piens"]["quantity"] == 2
    assert items["Maize"]["quantity"] == 1
    assert items["Olas"]["quantity"] == 1

    response = client.get("/ui/home/export", params={"date": "2026-12-24"})
    assert response.status_code == 200, response.text
    assert "attachment" in response.headers["content-disposition"]
    assert "2 × Piens" in response.text
    assert "Maize" in response.text
