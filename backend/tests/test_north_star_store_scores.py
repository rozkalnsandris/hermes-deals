"""#1311: winner banner + store score cards on the overview.

Formula R (owner decision 2026-12-25): points come only from
comparison families — 60 * win share of all comparable families +
40 * mean relative price — and only when the data thresholds are
met (>=5 comparable families, the chain present in >=3). Euro
savings never enter the points; they stay a card fact. A chain
without an active campaign shows its campaign state, never 0
points, and when nobody can be scored the banner stays neutral.
"""
from datetime import date, datetime, timezone
from decimal import Decimal
import uuid

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.comparison_family import ComparableOffer, FamilyComparisonResult
from app.comparison_models import ComparisonFamily, ComparisonFamilyMember
from app.comparison_service import FamilyComparisonView
from app.db import get_db
from app.household_service import change_household, read_household
from app.main import app
from app.models import (
    Base, CanonicalProduct, OfferCandidateRecord, OfferProductLink,
    SourceSnapshot,
)
from app.north_star_live_data import (
    _store_banner, build_live_context, family_score_data,
    formula_r_points, store_scores,
)
from app.pricing_normalizer import PricingMode

DAY = date(2026, 10, 8)
D = Decimal


@pytest.fixture(autouse=True)
def _fresh_family_caches():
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
        yield db, client
    app.dependency_overrides.clear()
    engine.dispose()


def offer(db, *, name="Käse", price="1.29", regular=None, chain="lidl",
          store="one", sku="sku-1", collected=None, **values):
    collected = collected or datetime(2026, 10, 8, 8, tzinfo=timezone.utc)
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
        valid_from=date(2026, 10, 5), valid_until=date(2026, 10, 11),
        collected_at=collected, source_url="https://example.invalid/test",
        parser_version="test")
    fields.update(values)
    row = OfferCandidateRecord(**fields)
    db.add(row)
    db.commit()
    return row


def _family(db, key, entries, *, collected=None):
    """One mass family; entries are (chain, printed unit price EUR/kg).

    Each entry is its own canonical member (500 g) whose offer carries
    the printed unit price, so the family comparison resolves exactly
    the given unit prices.
    """
    family = ComparisonFamily(
        family_key=key, display_name=key, normalized_name=key,
        variant_key=None, comparison_dimension="mass",
        basis_quantity_value=D("1000"), basis_quantity_unit="g",
        status="active")
    db.add(family)
    db.flush()
    for chain, unit_price in entries:
        product = CanonicalProduct(
            display_name=f"{key} {chain}", normalized_name=f"{key} {chain}",
            item_quantity_value=D("500"), item_quantity_unit="g",
            pack_count=1)
        db.add(product)
        db.flush()
        db.add(ComparisonFamilyMember(
            comparison_family_id=family.id,
            canonical_product_id=product.id,
            relation_type="direct_peer",
            membership_method="human_source_review",
            confidence=D("1"), review_status="accepted",
            decided_at=datetime(2026, 10, 8, 8, tzinfo=timezone.utc)))
        row = offer(
            db, name=f"{key} {chain}", chain=chain, store=f"{chain}-store",
            sku=f"{key}-{chain}", price=str(D(unit_price) / 2),
            package_text_raw="500 g", collected=collected,
            unit_price_eur=D(unit_price), unit_label="kg")
        db.add(OfferProductLink(
            offer_candidate_id=row.id, canonical_product_id=product.id,
            link_method="reviewed-test", confidence=D("1")))
    db.commit()
    return family


def _change(db, action, form):
    _state, version = read_household(db, "test-family")
    change_household(db, "test-family", version, action, form)


# --- Formula R: pure aggregation -------------------------------------------


def _view(prices, *, available=True):
    offers = tuple(
        ComparableOffer(
            offer_candidate_id=uuid.uuid4(),
            canonical_product_id=uuid.uuid4(),
            source_chain=chain,
            source_store_external_id="store",
            source_offer_id=f"{chain}-sku",
            brand_display=None,
            package_price_eur=D(price),
            normalized_unit_price_eur=D(price),
            normalized_display_unit="kg",
            pricing_mode=PricingMode.FIXED_PACKAGE,
            package_signature=(None, None, None),
            family_membership_accepted=True,
            pricing_ready=True,
        )
        for chain, price in prices.items()
    )
    result = FamilyComparisonResult(
        family_id=uuid.uuid4(), family_key="x", identity_equivalent=False,
        comparison_available=available,
        comparable_offer_count=len(offers), blocked_offer_count=0,
        lowest_normalized_unit_price_eur=(
            min((o.normalized_unit_price_eur for o in offers), default=None)),
        normalized_unit_price_spread_eur=None,
        lowest_offer_candidate_ids=(),
        package_price_comparison_available=False,
        offers=offers)
    family = ComparisonFamily(
        family_key="x", display_name="x", normalized_name="x",
        variant_key=None, comparison_dimension="mass",
        basis_quantity_value=D("1000"), basis_quantity_unit="g",
        status="active")
    return FamilyComparisonView(family=family, result=result, offers=())


GOLDEN_FAMILIES = [
    {"aldi_nord": "10", "netto": "12", "edeka": "14"},
    {"aldi_nord": "10", "netto": "11"},
    {"aldi_nord": "9", "edeka": "12"},
    {"netto": "10", "edeka": "10"},
    {"netto": "8", "edeka": "10", "lidl": "12"},
    {"netto": "10", "edeka": "12"},
    {"netto": "11", "edeka": "10"},
    {"netto": "10", "edeka": "13", "kaufland": "9"},
]


def test_formula_r_golden_case():
    total, stats = family_score_data([_view(p) for p in GOLDEN_FAMILIES])
    assert total == 8
    assert stats["aldi_nord"]["presence"] == 3
    assert stats["aldi_nord"]["wins"] == 3
    assert stats["aldi_nord"]["relative"] == D("1")
    assert stats["netto"]["presence"] == 7
    assert stats["netto"]["wins"] == 3  # includes the F4 tie
    assert stats["edeka"]["wins"] == 2  # the F4 tie counts for EDEKA too
    assert stats["lidl"]["presence"] == 1
    assert stats["kaufland"]["wins"] == 1
    # Hand-computed: ALDI 60*3/8 + 40*1 = 62.5 -> 63 (half-up);
    # Netto 60*3/8 + 40*(4.25/7) = 46.7857 -> 47;
    # EDEKA 60*2/8 + 40*(2.5/7) = 29.2857 -> 29.
    assert formula_r_points(
        stats["aldi_nord"]["wins"], total, stats["aldi_nord"]["relative"]
    ) == 63
    assert formula_r_points(
        stats["netto"]["wins"], total, stats["netto"]["relative"]) == 47
    assert formula_r_points(
        stats["edeka"]["wins"], total, stats["edeka"]["relative"]) == 29


def test_formula_r_ignores_single_chain_and_unavailable_families():
    total, stats = family_score_data([
        _view({"lidl": "10", "netto": "12"}),
        # Two priced offers but only one chain: not a comparison.
        _view({"lidl": "9"}),
        _view({"lidl": "8", "netto": "9"}, available=False),
    ])
    assert total == 1
    assert stats["lidl"]["wins"] == 1
    assert stats["netto"]["presence"] == 1


def test_formula_r_points_rounds_half_up():
    assert formula_r_points(3, 8, D("1")) == 63  # 62.5 -> 63, not 62
    assert formula_r_points(1, 8, D("0.5")) == 28  # 7.5 + 20 = 27.5 -> 28


# --- Thresholds, statuses, card facts ---------------------------------------


def _seed_five_families(db):
    _family(db, "fam1", [("aldi_nord", "10"), ("netto", "12"),
                         ("lidl", "14")])
    _family(db, "fam2", [("aldi_nord", "10"), ("netto", "12"),
                         ("lidl", "14")])
    _family(db, "fam3", [("aldi_nord", "10"), ("netto", "12")])
    _family(db, "fam4", [("netto", "10"), ("aldi_nord", "12")])
    _family(db, "fam5", [("netto", "10"), ("aldi_nord", "12")])


def test_scores_thresholds_statuses_and_facts(data):
    db, _client = data
    _seed_five_families(db)
    # EDEKA: a current offer with a regular price, but no families.
    offer(db, name="EDEKA Käse", chain="edeka", store="edeka-store",
          sku="edeka-1", price="1.00", regular="1.50")
    # Kaufland: only a past campaign.
    offer(db, name="Kaufland Käse", chain="kaufland",
          store="kaufland-store", sku="kaufland-old", price="2.00",
          valid_from=date(2026, 9, 21), valid_until=date(2026, 9, 26))

    context = build_live_context(db, "test-family", DAY, view="overview")
    cards = {card["id"]: card for card in context["store_cards"]}
    assert [card["id"] for card in context["store_cards"]] == [
        "lidl", "netto", "aldi_nord", "edeka", "kaufland"]
    # ALDI: 60*3/5 + 40*0.6 = 60; Netto: 60*2/5 + 40*0.6 = 48.
    assert cards["aldi_nord"]["points"] == 60
    assert cards["netto"]["points"] == 48
    assert cards["aldi_nord"]["wins_label"] == "Uzvaras 3 no 5 grupām"
    assert cards["aldi_nord"]["offers_label"] == "5 piedāvājumi"
    assert cards["aldi_nord"]["is_winner"] is True
    assert cards["netto"]["is_winner"] is False
    # Lidl is in only 2 of 5 comparable families: no points, honest state.
    assert cards["lidl"]["points"] is None
    assert cards["lidl"]["status_label"] == (
        "Nepietiek salīdzinājumu · 2 no 5 preču grupām")
    # EDEKA has offers and a savings fact, but no family presence.
    assert cards["edeka"]["points"] is None
    assert cards["edeka"]["status_label"] == (
        "Nepietiek salīdzinājumu · 0 no 5 preču grupām")
    assert cards["edeka"]["offers_label"] == "1 piedāvājums"
    assert cards["edeka"]["savings_label"] == (
        "Ietaupījums pret parasto cenu 1 piedāvājumā: 0,50 €")
    # Kaufland has no active campaign: campaign state, never 0 points.
    assert cards["kaufland"]["points"] is None
    assert cards["kaufland"]["status_label"] == (
        "Nav aktīvas akcijas · pēdējā beidzās 26.09.")
    assert cards["kaufland"]["offers_label"] is None
    # Lidl/EDEKA have no regular-price basis in the panel data set for
    # Lidl here: no fabricated "0 €" fact anywhere.
    assert cards["lidl"]["savings_label"] is None

    banner = context["store_banner"]
    assert banner["title"] == "Šonedēļ izdevīgākais veikals: ALDI Nord"
    assert banner["subtitle"] == (
        "Lētākais 3 no 5 salīdzināmām preču grupām")
    assert "€" not in banner["subtitle"]  # empty list: no euro claim
    assert banner["winner_chain"] == "aldi_nord"
    assert "60" in context["store_formula_label"]


def test_scores_below_family_threshold_stay_neutral(data):
    db, _client = data
    for index in range(1, 5):  # only 4 comparable families
        _family(db, f"fam{index}",
                [("aldi_nord", "10"), ("netto", "12")])
    context = build_live_context(db, "test-family", DAY, view="overview")
    cards = {card["id"]: card for card in context["store_cards"]}
    assert all(card["points"] is None for card in cards.values())
    assert cards["aldi_nord"]["status_label"] == (
        "Nepietiek salīdzinājumu · 4 no 4 preču grupām")
    banner = context["store_banner"]
    assert banner["title"] == "Šonedēļ visizdevīgāk: vēl nevar noteikt"
    assert banner["winner_chain"] is None


def test_family_presence_beats_campaign_fallback(data):
    db, _client = data
    # Offers collected the day AFTER the selected day: the family
    # comparison (validity-based) already sees the chain, while the
    # day panel (collection-aware) does not count its offers yet.
    # The card must report too-few-comparisons, not a campaign or
    # weekly-overview state.
    _family(db, "latefam", [("lidl", "10"), ("netto", "12")],
            collected=datetime(2026, 10, 9, 8, tzinfo=timezone.utc))
    scores = store_scores(db, DAY)
    cards = {card["id"]: card for card in scores["cards"]}
    assert cards["lidl"]["points"] is None
    assert cards["lidl"]["status_label"] == (
        "Nepietiek salīdzinājumu · 1 no 1 preču grupām")


def test_next_campaign_start_label(data):
    db, _client = data
    offer(db, name="Nākamā", chain="kaufland", store="kaufland-store",
          sku="kaufland-next", price="2.00",
          valid_from=date(2026, 10, 12), valid_until=date(2026, 10, 17))
    scores = store_scores(db, DAY)
    cards = {card["id"]: card for card in scores["cards"]}
    assert cards["kaufland"]["status_label"] == (
        "Nav aktīvas akcijas · nākamā no 12.10.")


# --- Banner state machine ----------------------------------------------------


def _scores_stub(winner=None, ties=(), comparable=6, wins=2):
    return {
        "cards": [],
        "comparable_total": comparable,
        "family_stats": {"lidl": {"wins": wins}},
        "winner_chain": winner,
        "tie_chains": list(ties),
        "formula_label": "",
    }


def test_banner_score_tie_has_no_winner():
    banner = _store_banner(
        required=0, ranked=[], scores=_scores_stub(ties=("lidl", "netto")))
    assert banner["title"] == "Neizšķirts: LIDL un Netto"
    assert banner["winner_chain"] is None


def test_banner_basket_euro_against_priciest_full_basket():
    ranked = [
        {"id": "lidl", "total": D("10"), "coverage": 2, "required": 2,
         "complete": True},
        {"id": "netto", "total": D("14"), "coverage": 2, "required": 2,
         "complete": True},
    ]
    banner = _store_banner(
        required=2, ranked=ranked, scores=_scores_stub())
    assert banner["title"] == "Tavam sarakstam izdevīgāk: LIDL"
    assert banner["subtitle"] == "Ietaupījums pret dārgāko variantu: 4,00 €"
    assert banner["winner_chain"] == "lidl"


def test_banner_single_full_basket_has_no_euro():
    ranked = [
        {"id": "lidl", "total": D("10"), "coverage": 2, "required": 2,
         "complete": True},
        {"id": "netto", "total": D("9"), "coverage": 1, "required": 2,
         "complete": False},
    ]
    banner = _store_banner(
        required=2, ranked=ranked, scores=_scores_stub())
    assert banner["subtitle"] == "Vienīgais veikals ar pilnu grozu"
    assert "€" not in banner["subtitle"]


def test_banner_basket_tie_has_no_winner():
    ranked = [
        {"id": "lidl", "total": D("10"), "coverage": 2, "required": 2,
         "complete": True},
        {"id": "netto", "total": D("10"), "coverage": 2, "required": 2,
         "complete": True},
    ]
    banner = _store_banner(
        required=2, ranked=ranked, scores=_scores_stub())
    assert banner["title"] == "Neizšķirts: LIDL un Netto"
    assert banner["winner_chain"] is None


def test_banner_no_full_basket_shows_coverage_without_euro():
    ranked = [
        {"id": "netto", "total": D("9"), "coverage": 1, "required": 2,
         "complete": False},
    ]
    banner = _store_banner(
        required=2, ranked=ranked, scores=_scores_stub())
    assert banner["title"] == "Kur iepirkties?"
    assert "vislabākais pārklājums: Netto (1/2 produkti)" in (
        banner["subtitle"])
    assert banner["winner_chain"] is None


def test_basket_savings_label_against_priciest_full_basket(data):
    db, _client = data
    lidl_row = offer(db, name="Piens", chain="lidl", store="L",
                     sku="milk-lidl", price="1.00")
    netto_row = offer(db, name="Piens", chain="netto", store="N",
                      sku="milk-netto", price="2.00")
    product = CanonicalProduct(
        display_name="Piens", normalized_name="piens",
        item_quantity_value=D("1000"), item_quantity_unit="ml",
        pack_count=1)
    db.add(product)
    db.flush()
    for row in (lidl_row, netto_row):
        db.add(OfferProductLink(
            offer_candidate_id=row.id, canonical_product_id=product.id,
            link_method="reviewed-test", confidence=D("1")))
    db.commit()
    _change(db, "add", {"product_id": str(lidl_row.id)})

    context = build_live_context(db, "test-family", DAY, view="overview")
    by_id = {row["id"]: row for row in context["ranked_stores"]}
    assert by_id["lidl"]["complete"] is True
    assert by_id["netto"]["complete"] is True
    assert by_id["lidl"]["savings_label"] == "1,00 €"
    assert by_id["netto"]["savings_label"] == "—"
    banner = context["store_banner"]
    assert banner["title"] == "Tavam sarakstam izdevīgāk: LIDL"
    assert banner["subtitle"] == (
        "Ietaupījums pret dārgāko variantu: 1,00 €")
    cards = {card["id"]: card for card in context["store_cards"]}
    assert cards["lidl"]["is_winner"] is True


# --- Rendering -----------------------------------------------------------------


def test_overview_renders_neutral_state_and_all_cards(data):
    db, client = data
    page = client.get("/ui/home/?view=overview&date=2026-10-08")
    assert page.status_code == 200, page.text
    assert "Šonedēļ visizdevīgāk: vēl nevar noteikt" in page.text
    assert "Kā rēķina?" in page.text
    assert page.text.count('<article class="store-score') == 5
    assert "Nav datu" in page.text  # no snapshots at all: honest state


def test_overview_renders_scored_state(data):
    db, client = data
    _seed_five_families(db)
    page = client.get("/ui/home/?view=overview&date=2026-10-08")
    assert page.status_code == 200, page.text
    assert "Šonedēļ izdevīgākais veikals: ALDI Nord" in page.text
    assert "Lētākais 3 no 5 salīdzināmām preču grupām" in page.text
    assert "Nepietiek salīdzinājumu · 2 no 5 preču grupām" in page.text
    assert "best-store" in page.text
    assert "width:60%" in page.text  # ALDI points bar
