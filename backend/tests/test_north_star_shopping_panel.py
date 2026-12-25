"""#1314: shopping-list panel aligned to the original mockup.

The panel already existed; this pins the alignment: the overview
panel reorders (unchecked first, List view keeps storage order), a
bound row carries the store logo and the #1312 badge (same quote
fields, same § 11 PAngV 30-day gate, totals scaled by quantity), the
check control is a native checkbox with a >=44px target at every
width, the row menu holds only service-supported actions, and the
compact panel footer links the existing .txt export (Keep flow).
"""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import re

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.db import get_db
from app.household_service import change_household, read_household
from app.main import app
from app.models import Base, OfferCandidateRecord, SourceSnapshot
from app.north_star_live_data import build_live_context

DAY = date(2026, 10, 1)
ROOT = Path(__file__).resolve().parents[2]
MODERN_CSS = ROOT / "backend" / "app" / "north_star" / "static" / "modern.css"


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
        yield db, client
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


def _change(db, action, form):
    _state, version = read_household(db, "test-family")
    change_household(db, "test-family", version, action, form)


def add_free(db, name):
    _change(db, "add", {"name": name})


def add_bound(db, row, quantity=1):
    _change(db, "add", {"product_id": str(row.id)})
    if quantity != 1:
        state, _version = read_household(db, "test-family")
        item = next(i for i in state["shopping"]
                    if i["product_id"] == str(row.id))
        _change(db, "quantity",
                {"item_id": item["item_id"], "quantity": quantity})


def rows(db, view):
    return build_live_context(db, "test-family", DAY, view=view)["shopping"]["rows"]


def _gate_series(db, *, prior_price, prior_days=(-10, -6, -2)):
    current = offer(db, name="Gate Käse", sku="gate", price="1.49",
                    regular="1.99")
    for offset in prior_days:
        offer(db, name="Gate Käse", sku="gate", price=prior_price,
              regular="1.99",
              collected=datetime(2026, 10, 1, 8, tzinfo=timezone.utc)
              + timedelta(days=offset))
    return current


def test_panel_orders_unchecked_first_list_keeps_storage_order(data):
    db, _client = data
    add_free(db, "Piens")
    add_free(db, "Maize")
    add_free(db, "Olas")
    state, _version = read_household(db, "test-family")
    maize = next(i for i in state["shopping"] if i["name"] == "Maize")
    _change(db, "toggle", {"item_id": maize["item_id"]})

    panel = rows(db, "overview")
    assert [r["name"] for r in panel] == ["Piens", "Olas", "Maize"]
    assert panel[-1]["checked"] is True

    full = rows(db, "list")
    assert [r["name"] for r in full] == ["Piens", "Maize", "Olas"]

    context = build_live_context(db, "test-family", DAY, view="overview")
    assert context["shopping"]["count"] == 3
    assert context["shopping"]["checked_count"] == 1


def test_row_badge_passes_gate_and_scales_with_quantity(data):
    db, _client = data
    current = _gate_series(db, prior_price="1.49")
    add_bound(db, current, quantity=2)
    (row,) = rows(db, "list")
    assert row["badge_gate"] == "passed"
    assert row["discount"] == 25
    # Per-package savings 0.50 € and reference 1.99 €, shown as row
    # totals next to the row total price.
    assert row["savings_label"] == "1,00 €"
    assert row["reference_label"] == "3,98 €"
    assert row["price_label"] == "2,98 €"
    assert row["retailer_id"] == "lidl"


def test_row_badge_blocked_by_gate_keeps_price_and_reference(data):
    db, _client = data
    current = _gate_series(db, prior_price="1.00")
    add_bound(db, current, quantity=2)
    (row,) = rows(db, "list")
    assert row["badge_gate"] == "blocked"
    assert row["discount"] is None and row["source_discount"] is None
    assert row["savings_label"] == "—"
    # The struck regular total and the price itself stay, as in #1312.
    assert row["reference_label"] == "3,98 €"
    assert row["price_label"] == "2,98 €"


def test_row_uvp_reference_never_yields_badge(data):
    db, _client = data
    uvp = offer(db, name="UVP Produkt", sku="u1", chain="netto",
                price="1.49", reference_price_eur=Decimal("2.49"),
                reference_price_kind="uvp")
    add_bound(db, uvp)
    (row,) = rows(db, "list")
    assert row["discount"] is None and row["source_discount"] is None
    assert row["savings_label"] == "—"
    assert row["reference_label"] == "UVP 2,49 €"


def test_row_lidl_source_discount_without_savings(data):
    db, _client = data
    source = offer(db, name="Lidl Quelle", sku="lq1", price="1.29",
                   discount_percent=37)
    add_bound(db, source)
    (row,) = rows(db, "list")
    assert row["discount"] is None
    assert row["source_discount"] == 37
    assert row["savings_label"] == "—"
    assert row["reference_label"] is None


def test_free_text_row_has_no_store_or_badge(data):
    db, _client = data
    add_free(db, "Piens")
    (row,) = rows(db, "list")
    assert row["retailer_id"] is None
    assert row["discount"] is None and row["source_discount"] is None
    assert row["reference_label"] is None


def test_panel_html_checkbox_menu_logo_badge_and_export(data):
    db, client = data
    row = offer(db, name="Gouda", sku="a1", chain="aldi_nord",
                price="1.00", regular="4.00")
    add_bound(db, row)
    page = client.get("/ui/home/?view=overview&date=2026-10-01")
    assert page.status_code == 200, page.text
    text = page.text
    # Native checkbox with a fixed accessible name, submitting the
    # ordinary toggle form.
    assert 'type="checkbox" class="check-button" data-check-submit' in text
    assert 'aria-label="Nopirkts: Gouda"' in text
    assert "/actions/toggle" in text
    # Store logo instead of the bare retailer text.
    assert "logos/aldi_nord.svg" in text
    # Badge from the gated quote (single observation -> history is
    # insufficient, the badge is kept, exactly as in #1312).
    assert "−75%" in text and "ietaupi 3,00 €" in text
    # Row menu with only service-supported actions.
    assert 'class="row-menu"' in text
    assert "Mainīt daudzumu" in text and "Mainīt produktu" in text
    assert 'aria-label="Noņemt no saraksta: Gouda"' in text
    # Compact panel footer: full list + the existing .txt export.
    assert "list-panel-foot" in text and "Skatīt visu" in text
    assert "/ui/home/export?date=2026-10-01" in text

    listing = client.get("/ui/home/?view=list&date=2026-10-01")
    assert listing.status_code == 200, listing.text
    # The footer links are panel-only; the List view keeps its own
    # export link below the list instead of duplicating it.
    assert "list-panel-foot" not in listing.text
    assert "/ui/home/export?date=2026-10-01" in listing.text
    assert 'id="quantity-editor"' in listing.text


def test_check_button_desktop_target_is_44px():
    css = MODERN_CSS.read_text(encoding="utf-8")
    base = css[:css.index("@media")]
    match = re.search(r"\.check-button \{([^}]*)\}", base)
    assert match, "base .check-button rule missing"
    rule = match.group(1)
    assert "width: 44px" in rule and "height: 44px" in rule
    assert "min-width: 44px" in rule and "min-height: 44px" in rule
    # The old 23px desktop target is gone everywhere outside the
    # booklet/mobile history it never belonged to.
    assert "width: 23px" not in rule and "height: 23px" not in rule
