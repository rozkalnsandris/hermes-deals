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
from app.main import app
from app.models import Base, OfferCandidateRecord, SourceSnapshot
from app.north_star_live_data import build_live_context

DAY = date(2026, 12, 24)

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


def _offer(db, chain, store, offer_id, name, package, price,
           unit_price=None, unit_label=None, valid_until=None):
    snapshot = SourceSnapshot(
        id=uuid.uuid4(),
        source_chain=chain,
        source_url="https://example.invalid/test",
        collected_at=datetime(2026, 12, 24, 7, 0, tzinfo=timezone.utc),
        strategy_hint="test",
        success=True,
    )
    db.add(snapshot)
    db.flush()
    db.add(
        OfferCandidateRecord(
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
            valid_from=date(2026, 12, 21),
            valid_until=valid_until or date(2026, 12, 26),
            collected_at=datetime(2026, 12, 24, 7, 0, tzinfo=timezone.utc),
            source_url="https://example.invalid/test",
            parser_version="test",
            raw_payload={},
        )
    )
    db.commit()


def test_comparison_panel_shows_family_best_price(data):
    db, client = data
    _offer(db, "aldi_nord", None, "67720000005", "Kulturheidelbeeren",
           "300-g-Schale", "3.99", unit_price="13.30", unit_label="kg")
    _offer(db, "netto", "5659", "43047:2026-12-21:2026-12-24",
           "Heidelbeeren", "125 g Schale", "1.69")
    apply_spec(db, SPEC)

    context = build_live_context(db, "test-family", DAY, view="overview")
    groups = context["family_comparisons"]
    assert len(groups) == 1
    assert groups[0]["category_label"] == "Augļi"
    assert groups[0]["family_count"] == 1
    family = groups[0]["families"][0]
    assert family["display_name"] == "Kulturheidelbeeren"
    assert family["comparable"] is True
    assert family["lowest_label"] == "13,30 €/kg"
    assert family["lowest_chain"] == "aldi_nord"
    assert family["spread_label"] == "0,22 €/kg"
    assert len(family["rows"]) == 2

    page = client.get("/ui/home/?view=overview&date=2026-12-24")
    assert page.status_code == 200, page.text
    assert "Salīdzinājums" in page.text
    assert "13,30 €/kg" in page.text
    assert "logos/aldi_nord.svg" in page.text
    # Categories render as accordions so the home page is not one
    # long scroll; the first group starts open.
    assert '<details class="comparison-group" open>' in page.text
    assert "1 grupa" in page.text

    # Every comparison row opens its product; under the opened
    # product the rest of the group is visible.
    from app.models import OfferCandidateRecord
    from sqlalchemy import select

    aldi_row = db.scalars(
        select(OfferCandidateRecord).where(
            OfferCandidateRecord.source_offer_id == "67720000005"
        )
    ).first()
    assert family["rows"][0]["offer_id"]
    detail_page = client.get(
        f"/ui/home/?view=overview&date=2026-12-24&product={aldi_row.id}"
    )
    assert detail_page.status_code == 200, detail_page.text
    assert "Veikalu cenu salīdzinājums" in detail_page.text
    assert "Kulturheidelbeeren" in detail_page.text
    assert "Heidelbeeren" in detail_page.text


ONE_MEMBER_SPEC = {
    "spec_version": 1,
    "family": {
        "family_key": "solo-butter",
        "display_name": "Butter",
        "normalized_name": "butter",
        "variant_key": None,
        "comparison_dimension": "mass",
        "status": "active",
    },
    "members": [
        {
            "canonical": {
                "display_name": "Deutsche Markenbutter",
                "normalized_name": "deutsche markenbutter",
                "brand_display": "MILCHWOLKE",
                "brand_normalized": "milchwolke",
                "item_quantity_value": "250",
                "item_quantity_unit": "g",
                "pack_count": 1,
                "gtin14": None,
                "category_key": "dairy",
            },
            "relation_type": "direct_peer",
            "offers": [
                {
                    "source_chain": "aldi_nord",
                    "source_offer_id": "1045200",
                    "source_store_external_id": None,
                    "expect": {"price_eur": "0.89", "package_text_raw": "250 g"},
                }
            ],
        },
    ],
    "audit": {"reason": "panel grouping test"},
}


def test_comparison_panel_shows_single_store_family_with_brand(data):
    db, client = data
    _offer(db, "aldi_nord", None, "1045200",
           "Deutsche Markenbutter", "250 g", "0.89")
    apply_spec(db, ONE_MEMBER_SPEC)

    context = build_live_context(db, "test-family", DAY, view="overview")
    groups = context["family_comparisons"]
    assert len(groups) == 1
    assert groups[0]["category_label"] == "Piena produkti"
    family = groups[0]["families"][0]
    assert family["comparable"] is False
    assert family["lowest_label"] is None
    assert family["rows"][0]["brand"] == "MILCHWOLKE"

    page = client.get("/ui/home/?view=overview&date=2026-12-24")
    assert page.status_code == 200, page.text
    assert "Piena produkti" in page.text
    assert "tikai vienā veikalā" in page.text
    assert "MILCHWOLKE" in page.text


UPPER_SPEC = {
    "spec_version": 1,
    "family": {
        "family_key": "upper-knoppers",
        "display_name": "Knoppers",
        "normalized_name": "knoppers",
        "variant_key": None,
        "comparison_dimension": "mass",
        "status": "active",
    },
    "members": [
        {
            "canonical": {
                "display_name": "Knoppers",
                "normalized_name": "knoppers",
                "brand_display": "Knoppers",
                "brand_normalized": "knoppers",
                "item_quantity_value": "200",
                "item_quantity_unit": "g",
                "pack_count": 1,
                "gtin14": None,
                "category_key": "snacks",
            },
            "relation_type": "direct_peer",
            "offers": [
                {
                    "source_chain": "kaufland",
                    "source_offer_id": "ART.1_KAV.1",
                    "source_store_external_id": "1503",
                    "expect": {"price_eur": "1.69", "package_text_raw": "200 g"},
                }
            ],
        },
    ],
    "audit": {"reason": "panel brand suppression test"},
}


def test_comparison_panel_suppresses_brand_already_in_uppercase_name(data):
    db, client = data
    _offer(db, "kaufland", "1503", "ART.1_KAV.1",
           "KNOPPERS", "200 g", "1.69")
    apply_spec(db, UPPER_SPEC)

    context = build_live_context(db, "test-family", DAY, view="overview")
    groups = context["family_comparisons"]
    assert len(groups) == 1
    row = groups[0]["families"][0]["rows"][0]
    assert row["product_name"] == "KNOPPERS"
    assert row["brand"] is None


BUTTER_SPEC = {
    "spec_version": 1,
    "family": {
        "family_key": "butter-250g",
        "display_name": "Butter",
        "normalized_name": "butter",
        "variant_key": None,
        "comparison_dimension": "mass",
        "status": "active",
    },
    "members": [
        {
            "canonical": {
                "display_name": "Deutsche Markenbutter",
                "normalized_name": "deutsche markenbutter",
                "brand_display": "MILCHWOLKE",
                "brand_normalized": "milchwolke",
                "item_quantity_value": "250",
                "item_quantity_unit": "g",
                "pack_count": 1,
                "gtin14": None,
                "category_key": "dairy",
            },
            "relation_type": "direct_peer",
            "offers": [
                {
                    "source_chain": "aldi_nord",
                    "source_offer_id": "1045200",
                    "source_store_external_id": None,
                    "expect": {"price_eur": "0.89", "package_text_raw": "250 g"},
                }
            ],
        },
        {
            "canonical": {
                "display_name": "Landliebe Butter",
                "normalized_name": "landliebe butter",
                "brand_display": "Landliebe",
                "brand_normalized": "landliebe",
                "item_quantity_value": "250",
                "item_quantity_unit": "g",
                "pack_count": 1,
                "gtin14": None,
                "category_key": "dairy",
            },
            "relation_type": "direct_peer",
            "offers": [
                {
                    "source_chain": "netto",
                    "source_offer_id": "14649:2026-12-21:2026-12-24",
                    "source_store_external_id": "5659",
                    "expect": {"price_eur": "0.88", "package_text_raw": "250 g"},
                }
            ],
        },
    ],
    "audit": {"reason": "panel family detail test"},
}


def test_opened_product_shows_whole_family(data):
    db, client = data
    _offer(db, "aldi_nord", None, "1045200",
           "Deutsche Markenbutter", "250 g", "0.89")
    _offer(db, "netto", "5659", "14649:2026-12-21:2026-12-24",
           "Landliebe Butter", "250 g", "0.88")
    apply_spec(db, BUTTER_SPEC)

    from app.models import OfferCandidateRecord
    from sqlalchemy import select

    aldi_row = db.scalars(
        select(OfferCandidateRecord).where(
            OfferCandidateRecord.source_offer_id == "1045200"
        )
    ).first()
    # Assert on the detail data itself, not on the page text: the
    # overview page also contains the comparison panel, which lists
    # both butters regardless of the detail merge.
    context = build_live_context(
        db, "test-family", DAY, view="overview", product=str(aldi_row.id)
    )
    selected = context["selected_product"]
    assert selected is not None
    names = [quote["name"] for quote in selected["comparison"]]
    assert "Landliebe Butter" in names

    page = client.get(
        f"/ui/home/?view=overview&date=2026-12-24&product={aldi_row.id}"
    )
    assert page.status_code == 200, page.text
    assert "Veikalu cenu salīdzinājums" in page.text


def test_comparison_panel_hidden_without_families(data):
    db, client = data
    _offer(db, "netto", "5659", "43047:2026-12-21:2026-12-24",
           "Heidelbeeren", "125 g Schale", "1.69")
    context = build_live_context(db, "test-family", DAY, view="overview")
    assert context["family_comparisons"] == []
    page = client.get("/ui/home/?view=overview&date=2026-12-24")
    assert page.status_code == 200, page.text
    assert "comparison-panel" not in page.text


def test_single_store_note_names_last_comparable_day(data):
    db, client = data
    _offer(db, "aldi_nord", None, "67720000005", "Kulturheidelbeeren",
           "300-g-Schale", "3.99", unit_price="13.30", unit_label="kg",
           valid_until=date(2026, 12, 26))
    _offer(db, "netto", "5659", "43047:2026-12-21:2026-12-24",
           "Heidelbeeren", "125 g Schale", "1.69",
           valid_until=date(2026, 12, 24))
    apply_spec(db, SPEC)

    day_after = date(2026, 12, 25)
    context = build_live_context(db, "test-family", day_after, view="overview")
    family = context["family_comparisons"][0]["families"][0]
    assert family["comparable"] is False
    assert family["last_comparable_label"] == "24.12.2026"

    page = client.get("/ui/home/?view=overview&date=2026-12-25")
    assert page.status_code == 200, page.text
    assert "Salīdzinājums bija pieejams līdz 24.12.2026" in page.text
