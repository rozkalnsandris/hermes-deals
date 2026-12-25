"""#1327: the overview panel/score scan must stay scalar.

The old scan loaded every fixed-package ORM row of the 45-day
window (raw_payload JSON included) twice per overview request —
~28k rows, ~5.7 s — to keep the ~6k freshest rows per identity.
The replacement reads scalar _LatestRow tuples via a GROUP BY
max(collected_at) join and loads full rows only for the few
savings candidates. These tests pin the equivalence: the light
helpers must agree with offer_view field for field, the identity
pick must match the old Python scan, and an overview build must
not materialise the window as ORM objects again.
"""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import uuid

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.models import Base, OfferCandidateRecord, SourceSnapshot
from app.north_star_live_data import (
    _LatestRow, _light_is_current, _light_savings, _panel_deals,
    _panel_latest_light_rows, money,
    offer_view, store_scores, _in_offers_label,
)

DAY = date(2026, 10, 8)
D = Decimal


@pytest.fixture
def engine():
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    yield engine
    engine.dispose()


def _offer(db, *, chain="aldi_nord", store="one", sku="sku-1",
           collected=None, **values):
    collected = collected or datetime(2026, 10, 8, 6, tzinfo=timezone.utc)
    snapshot = SourceSnapshot(
        source_chain=chain, source_url="https://example.invalid/test",
        collected_at=collected, strategy_hint="test", success=True)
    db.add(snapshot)
    db.flush()
    fields = dict(
        snapshot_id=snapshot.id, source_chain=chain,
        source_store_external_id=store, source_offer_id=sku,
        product_name_raw="Käse", brand_raw="Test",
        package_text_raw="200 g", price_eur=D("2.22"),
        valid_from=date(2026, 10, 5), valid_until=date(2026, 10, 11),
        collected_at=collected, source_url="https://example.invalid/test",
        parser_version="test")
    fields.update(values)
    row = OfferCandidateRecord(**fields)
    db.add(row)
    db.flush()
    return row


def _old_latest_rows(db, day):
    """The pre-#1327 scan, verbatim: full ORM rows, Python pick."""
    from app.price_intelligence import history_cutoff
    from sqlalchemy import or_
    from zoneinfo import ZoneInfo
    start = datetime.combine(
        day - timedelta(days=45), datetime.min.time(),
        tzinfo=ZoneInfo("Europe/Berlin")).astimezone(timezone.utc)
    stmt = select(OfferCandidateRecord).where(
        OfferCandidateRecord.source_offer_id.is_not(None),
        OfferCandidateRecord.source_offer_id != "",
        or_(
            OfferCandidateRecord.pricing_mode.is_(None),
            OfferCandidateRecord.pricing_mode == "fixed_package",
        ),
        OfferCandidateRecord.collected_at >= start,
        OfferCandidateRecord.collected_at < history_cutoff(day),
    )

    def stamp(row):
        value = row.collected_at
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return (value, str(row.id))

    best = {}
    for row in db.scalars(stmt):
        key = (row.source_chain, row.source_store_external_id,
               row.source_offer_id)
        current = best.get(key)
        if current is None or stamp(row) > stamp(current):
            best[key] = row
    return best


def test_light_rows_pick_the_same_rows_as_the_old_scan(engine):
    with Session(engine) as db:
        # One identity collected on three days: the newest wins.
        for offset in (2, 0, 1):
            _offer(db, sku="multi",
                   collected=datetime(2026, 10, 8 - offset, 6,
                                      tzinfo=timezone.utc),
                   price_eur=D(f"1.0{offset}"))
        # A tie on collected_at is settled by str(id), as before.
        low = uuid.UUID(int=1)
        high = uuid.UUID(int=2)
        for fixed_id in (high, low):
            _offer(db, sku="tie", id=fixed_id,
                   collected=datetime(2026, 10, 7, 6, tzinfo=timezone.utc))
        # Outside the fixed-package scan: unit-priced row.
        _offer(db, sku="unit", pricing_mode="unit_price_only",
               unit_price_eur=D("5.00"), unit_label="kg")
        # Outside the window: collected 50 days before the day.
        _offer(db, sku="ancient",
               collected=datetime(2026, 8, 19, 6, tzinfo=timezone.utc),
               valid_from=date(2026, 8, 17), valid_until=date(2026, 10, 11))
        # Not yet known on the day: collected after the day ends.
        _offer(db, sku="future",
               collected=datetime(2026, 10, 9, 6, tzinfo=timezone.utc),
               valid_from=date(2026, 10, 9), valid_until=date(2026, 10, 15))
        db.commit()

        old = _old_latest_rows(db, DAY)
        new = _panel_latest_light_rows(db, DAY)
        assert {str(r.id) for r in new} == {str(r.id) for r in old.values()}
        by_sku = {r.source_offer_id: r for r in new}
        assert by_sku["multi"].price_eur == D("1.00")
        assert by_sku["tie"].id == high
        assert "unit" not in by_sku
        assert "ancient" not in by_sku
        assert "future" not in by_sku
        assert all(isinstance(r, _LatestRow) for r in new)


def _bare_row(**values):
    fields = dict(
        id=uuid.uuid4(), source_chain="aldi_nord",
        source_store_external_id="one", source_store_name="Store",
        source_offer_id="sku-1", product_name_raw="Käse",
        brand_raw="Test", description_raw=None,
        package_text_raw="200 g", price_eur=D("2.22"),
        regular_price_eur=None, unit_price_eur=None, unit_label=None,
        discount_percent=None, app_price_eur=None, requires_app=False,
        coupon_required=False, valid_from=date(2026, 10, 5),
        valid_until=date(2026, 10, 11), app_valid_from=None,
        app_valid_until=None, pricing_mode=None,
        reference_price_eur=None, reference_price_kind=None,
        raw_payload={}, source_image_url=None,
        source_url="https://example.invalid/test",
        collected_at=datetime(2026, 10, 8, 6, tzinfo=timezone.utc),
        snapshot_id=uuid.uuid4(), parser_version="test")
    fields.update(values)
    return OfferCandidateRecord(**fields)


_UVP_PAYLOAD = {
    "currentPrice": {
        "strikePrice": {
            "strikePriceLabel": "UVP", "strikePriceValue": "3.99",
        },
    },
}


@pytest.mark.parametrize("values", [
    # Base-current with a real regular price: savings count.
    dict(regular_price_eur=D("3.99")),
    # App-only current: an offer today, but no base savings.
    dict(valid_until=date(2026, 10, 7), app_price_eur=D("1.99"),
         app_valid_from=date(2026, 10, 5), app_valid_until=date(2026, 10, 11)),
    # Coupon / app conditions block the savings, not the currency.
    dict(regular_price_eur=D("3.99"), coupon_required=True),
    dict(regular_price_eur=D("3.99"), requires_app=True),
    # ALDI payload UVP demotion: the "regular" price is a labelled
    # UVP strike, so it must not become a savings.
    dict(regular_price_eur=D("3.99"), raw_payload=_UVP_PAYLOAD),
    # Labelled UVP reference column: the regular price stays.
    dict(regular_price_eur=D("3.99"), raw_payload=_UVP_PAYLOAD,
         reference_price_kind="uvp", reference_price_eur=D("3.99")),
    # Labelled UVP kind without the reference value: demotion back on.
    dict(regular_price_eur=D("3.99"), raw_payload=_UVP_PAYLOAD,
         reference_price_kind="uvp"),
    # The payload demotion is ALDI-only.
    dict(source_chain="kaufland", regular_price_eur=D("3.99"),
         raw_payload=_UVP_PAYLOAD),
    # No headroom, no savings.
    dict(regular_price_eur=D("2.22")),
    dict(regular_price_eur=D("1.99")),
    # Expired window: neither current nor savings.
    dict(regular_price_eur=D("3.99"), valid_until=date(2026, 10, 7)),
    # No regular price at all (a printed source discount is not one).
    dict(discount_percent=30),
])
def test_light_helpers_match_offer_view(values):
    row = _bare_row(**values)
    quote = offer_view(row, DAY)
    assert _light_is_current(row, DAY) == quote["is_current"]
    assert _light_savings(row, DAY, row.raw_payload) == quote["savings"]


def test_store_scores_count_savings_like_offer_view(engine):
    with Session(engine) as db:
        # Counts: price 2.22 against a real regular 3.99.
        _offer(db, sku="plain", regular_price_eur=D("3.99"))
        # Demoted: regular is the payload's UVP strike — no savings.
        _offer(db, sku="demoted", price_eur=D("1.00"),
               regular_price_eur=D("2.00"), raw_payload={
                   "currentPrice": {"strikePrice": {
                       "strikePriceLabel": "UVP",
                       "strikePriceValue": "2.00"}}})
        # Labelled UVP reference: regular stays — savings of 1.00.
        _offer(db, sku="labelled", price_eur=D("1.00"),
               regular_price_eur=D("2.00"), raw_payload={
                   "currentPrice": {"strikePrice": {
                       "strikePriceLabel": "UVP",
                       "strikePriceValue": "2.00"}}},
               reference_price_kind="uvp", reference_price_eur=D("2.00"))
        db.commit()

        cards = {c["id"]: c for c in store_scores(db, DAY)["cards"]}
        aldi = cards["aldi_nord"]
        assert aldi["offers_label"] is not None
        assert "3" in aldi["offers_label"]
        assert aldi["savings_label"] == (
            "Ietaupījums pret parasto cenu "
            f"{_in_offers_label(2)}: {money(D('2.77'))}")


def test_panel_segment_loads_only_candidate_rows(engine):
    """Regression guard (#1327): with 24 identities x 6 collection
    days in the window, the score + panel segment may load full
    offer rows only for the tier-2 candidates — never the whole
    window as ORM objects (the old scan loaded all 144 rows,
    twice). The recipe auto-bind scan elsewhere in the overview
    build is a separate, separately cached path and is not what
    this guard measures."""
    with Session(engine) as db:
        for identity in range(24):
            for offset in range(6):
                _offer(
                    db, sku=f"bulk-{identity}",
                    collected=datetime(2026, 10, 3 + offset, 6,
                                       tzinfo=timezone.utc),
                    regular_price_eur=D("3.99"))
        db.commit()

        light = _panel_latest_light_rows(db, DAY)
        assert len(light) == 24

        loads = []

        def count_loads(target, context):
            loads.append(1)

        def quote_for(row, *, favorite_id=None):
            return offer_view(row, DAY, favorite_id=favorite_id,
                              eligibility={})

        event.listen(OfferCandidateRecord, "load", count_loads)
        try:
            scores = store_scores(db, DAY, latest_rows=light)
            panel = _panel_deals(db, DAY, [], {}, quote_for, {},
                                 latest_rows=light)
        finally:
            event.remove(OfferCandidateRecord, "load", count_loads)
    assert scores["cards"]
    assert panel, "the savings fill must find the fixture candidates"
    assert len(loads) <= 30, (
        f"panel segment loaded {len(loads)} offer rows as ORM "
        "objects; only the <=24 tier-2 candidates may be loaded "
        "(#1327)")
