"""Gap days between weekly editions must surface the next installed edition.

Weekly editions run Monday-Saturday for most retailers, so the Sunday in
between covers nothing. When the next edition is already installed, the
booklet view resolves the gap day to that edition's own start day and shows
it with its true validity label; days with no installed edition at all stay
honestly unavailable, and covered days are untouched.
"""
from datetime import date, datetime, timezone
from hashlib import sha256
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app import north_star_live_data as live_data
from app.models import Base, SourceSnapshot
import app.netto_booklets as netto_booklets

START = date(2026, 12, 28)
END = date(2027, 1, 2)
GAP = date(2026, 12, 27)
LABEL = "28.12.2026–02.01.2027"


def _ready(label=LABEL):
    return {"state": "ready", "offers": [], "page": 1, "page_count": 3,
            "valid_label": label}


def _quote(row, favorite_id=None):
    return row


def _context(day, retailer):
    return live_data._booklet_page_context(object(), day, 1, retailer, _quote, {})


def _patch_verified(monkeypatch, retailer, window=(START, END)):
    calls = {"read": [], "window": 0}

    def reader(day, page=1):
        calls["read"].append(day)
        if window is not None and window[0] <= day <= window[1]:
            return _ready(f"{window[0]:%d.%m.%Y}–{window[1]:%d.%m.%Y}")
        return None

    def window_fn():
        calls["window"] += 1
        return window

    monkeypatch.setattr(live_data, f"read_verified_{retailer}_booklet", reader)
    monkeypatch.setattr(live_data, f"verified_{retailer}_booklet_window", window_fn)
    monkeypatch.setattr(
        live_data, f"build_{retailer}_booklet",
        lambda *args, **kwargs: {"state": "unavailable", "offers": [],
                                 "message": "fallback builder"})
    return calls


@pytest.mark.parametrize("retailer", ["lidl", "edeka"])
def test_gap_day_shows_next_edition_with_its_own_dates(monkeypatch, retailer):
    calls = _patch_verified(monkeypatch, retailer)
    context = _context(GAP, retailer)
    assert context["state"] == "ready"
    assert context["valid_label"] == LABEL
    assert calls["read"] == [GAP, START]


@pytest.mark.parametrize("retailer", ["lidl", "edeka", "kaufland"])
def test_covered_day_is_unchanged(monkeypatch, retailer):
    calls = _patch_verified(monkeypatch, retailer)
    context = _context(date(2026, 12, 30), retailer)
    assert context["state"] == "ready"
    assert calls["read"] == [date(2026, 12, 30)]
    assert calls["window"] == 0


def test_kaufland_gap_day_covered_by_its_own_edition(monkeypatch):
    # Kaufland's holiday edition starts 25.12., so the Sunday is covered and
    # no next-edition resolution may kick in.
    calls = _patch_verified(monkeypatch, "kaufland",
                            window=(date(2026, 12, 25), END))
    context = _context(GAP, "kaufland")
    assert context["state"] == "ready"
    assert context["valid_label"] == "25.12.2026–02.01.2027"
    assert calls["read"] == [GAP]
    assert calls["window"] == 0


@pytest.mark.parametrize("retailer", ["lidl", "edeka", "kaufland"])
def test_far_past_day_without_edition_stays_unavailable(monkeypatch, retailer):
    calls = _patch_verified(monkeypatch, retailer)
    context = _context(date(2026, 9, 1), retailer)
    assert context["state"] == "unavailable"
    assert context["message"] == "fallback builder"
    assert calls["read"] == [date(2026, 9, 1)]


@pytest.mark.parametrize("retailer", ["lidl", "edeka", "kaufland"])
def test_day_after_edition_end_stays_unavailable(monkeypatch, retailer):
    _patch_verified(monkeypatch, retailer)
    context = _context(date(2027, 1, 3), retailer)
    assert context["state"] == "unavailable"


def test_next_edition_horizon_boundary(monkeypatch):
    _patch_verified(monkeypatch, "lidl")
    # Exactly a week before the edition starts: still the next edition.
    assert _context(date(2026, 12, 21), "lidl")["state"] == "ready"
    # Eight days before: too far to present as the coming edition.
    assert _context(date(2026, 12, 20), "lidl")["state"] == "unavailable"


def test_unregistered_verified_reader_keeps_builder_fallback(monkeypatch):
    calls = _patch_verified(monkeypatch, "lidl", window=None)
    context = _context(GAP, "lidl")
    assert context["state"] == "unavailable"
    assert context["message"] == "fallback builder"
    assert calls["read"] == [GAP]


def test_failed_verification_is_never_overridden(monkeypatch):
    # A registered edition that fails verification returns the fail-closed
    # UNAVAILABLE state (not None); the gap-day resolution must not touch it.
    monkeypatch.setattr(
        live_data, "read_verified_lidl_booklet",
        lambda day, page=1: {"state": "unavailable", "offers": [],
                             "message": "cannot verify"})
    monkeypatch.setattr(live_data, "verified_lidl_booklet_window",
                        lambda: (START, END))
    monkeypatch.setattr(
        live_data, "build_lidl_booklet",
        lambda *args, **kwargs: {"state": "unavailable", "offers": [],
                                 "message": "fallback builder"})
    context = _context(GAP, "lidl")
    assert context["message"] == "cannot verify"


def _patch_netto(monkeypatch, *, next_start=START, gap_state="empty"):
    calls = []

    def build(db, day, page=1):
        calls.append(day)
        if day == START:
            return _ready()
        return {"state": gap_state, "offers": [], "message": gap_state}

    monkeypatch.setattr(live_data, "build_netto_booklet", build)
    monkeypatch.setattr(
        live_data, "next_netto_booklet_start",
        lambda db, day, horizon_days=7: next_start)
    return calls


def test_netto_gap_day_shows_next_edition(monkeypatch):
    calls = _patch_netto(monkeypatch)
    context = _context(GAP, "netto")
    assert context["state"] == "ready"
    assert context["valid_label"] == LABEL
    assert calls == [GAP, START]


def test_netto_without_next_edition_stays_empty(monkeypatch):
    calls = _patch_netto(monkeypatch, next_start=None)
    context = _context(GAP, "netto")
    assert context["state"] == "empty"
    assert calls == [GAP]


def test_netto_missing_page_is_not_replaced_by_next_edition(monkeypatch):
    calls = _patch_netto(monkeypatch, gap_state="missing_page")
    context = _context(GAP, "netto")
    assert context["state"] == "missing_page"
    assert calls == [GAP]


# --- next_netto_booklet_start against real verified HTML evidence ---

def _netto_db(tmp_path, monkeypatch):
    engine = create_engine("sqlite+pysqlite:///:memory:", future=True)
    Base.metadata.create_all(engine)
    db = Session(engine)
    monkeypatch.setattr(
        netto_booklets, "get_settings",
        lambda: SimpleNamespace(raw_snapshot_dir=tmp_path))
    return db


def _html_snapshot_with_publication(db, tmp_path):
    store_url = "https://www.netto-online.de/filialen/dortmund/rauschenbuschstr-1/5659"
    slug = "hz53_hasb"
    root = tmp_path / "netto-html"
    root.mkdir(exist_ok=True)
    raw = (
        f'<div class="prospekt-teaser-item"><a href="https://wochenprospekt.netto-online.de/{slug}/?storeid=5659">Prospekt</a>'
        '<div class="prospekt-teaser-item-container">Filial-Angebote ab Montag, 28.12.26 Zum Prospekt</div></div>'
    ).encode()
    store_path = root / f"{sha256(raw).hexdigest()}.html"
    store_path.write_bytes(raw)
    snap = SourceSnapshot(
        source_chain="netto", scope="family_primary_netto",
        source_url=store_url, strategy_hint="netto_store_html_v1",
        collected_at=datetime(2026, 12, 27, 8, tzinfo=timezone.utc),
        success=True,
    )
    db.add(snap)
    db.flush()
    manifest = {
        "strategy": "netto_store_html_v1", "snapshot_id": str(snap.id),
        "source_url": store_url, "store_external_id": "5659",
        "scope": "family_primary_netto",
        "pages": [{
            "role": "store", "url": store_url + "?stores_id=5659",
            "final_url": store_url + "?stores_id=5659",
            "path": str(store_path), "sha256": sha256(raw).hexdigest(),
        }],
        "booklet_teaser_evidence": {
            "state": "observed", "starts": {slug: "2026-12-28"},
        },
    }
    viewer = (
        '<meta name="description" content="Donnerstag, 28.12.26'
        ' - Samstag, 02.01.27"><script>{"groupSlug":"netto"}</script>'
    ).encode()
    viewer_path = root / f"{sha256(viewer).hexdigest()}.html"
    viewer_path.write_bytes(viewer)
    publication = json.dumps({"spreads": [
        {"pages": ["/hz53/page-1", "/hz53/page-2"]}]}).encode()
    publication_path = root / f"{sha256(publication).hexdigest()}.json"
    publication_path.write_bytes(publication)
    manifest["booklet_publications"] = [{
        "slug": slug, "valid_from": "2026-12-28",
        "valid_until": "2027-01-02",
        "validity_text": "28.12.26 - Samstag, 02.01.27",
        "prospect_url": f"https://wochenprospekt.netto-online.de/{slug}/?storeid=5659",
        "prospect_path": str(viewer_path),
        "prospect_sha256": sha256(viewer).hexdigest(),
        "publication_api_url":
            f"https://api.publitas.com/v1/groups/netto/publications/{slug}.json",
        "publication_path": str(publication_path),
        "publication_sha256": sha256(publication).hexdigest(),
    }]
    manifest_path = root / f"{snap.id}.json"
    manifest_path.write_text(json.dumps(manifest))
    snap.snapshot_path = str(manifest_path)
    snap.sha256 = sha256(manifest_path.read_bytes()).hexdigest()
    db.commit()
    return snap


def test_next_netto_booklet_start_from_verified_publication(tmp_path, monkeypatch):
    db = _netto_db(tmp_path, monkeypatch)
    _html_snapshot_with_publication(db, tmp_path)
    assert netto_booklets.next_netto_booklet_start(db, GAP) == START
    # The edition itself is not "next" on its own start day.
    assert netto_booklets.next_netto_booklet_start(db, START) is None
    # Far past: the only snapshot was collected long after that day, so it
    # is not evidence for it and the day stays without a next edition.
    assert netto_booklets.next_netto_booklet_start(db, date(2026, 9, 1)) is None
    # Beyond the horizon the edition no longer counts as the next one.
    assert netto_booklets.next_netto_booklet_start(db, date(2026, 12, 20)) is None
    # And the retry target really renders the edition.
    assert netto_booklets.build_netto_booklet(db, GAP)["state"] == "empty"
    ready = netto_booklets.build_netto_booklet(db, START)
    assert ready["state"] == "ready"
    assert ready["page_count"] == 2
    assert ready["valid_label"] == LABEL


# --- ALDI Nord: the registry holds several publications, so the view picks
# --- the earliest window that starts after the gap day.

def _patch_aldi(monkeypatch, windows=((START, END),)):
    calls = {"read": [], "window": 0}

    def reader(day, page=1):
        calls["read"].append(day)
        for start, end in windows or ():
            if start <= day <= end:
                return _ready(f"{start:%d.%m.%Y}–{end:%d.%m.%Y}")
        return None

    def window_fn():
        calls["window"] += 1
        return windows

    monkeypatch.setattr(live_data, "read_verified_aldi_booklet", reader)
    monkeypatch.setattr(live_data, "verified_aldi_booklet_window", window_fn)
    monkeypatch.setattr(
        live_data, "build_aldi_nord_booklet",
        lambda *args, **kwargs: {"state": "unavailable", "offers": [],
                                 "message": "fallback builder"})
    return calls


def test_aldi_gap_day_shows_next_edition_with_its_own_dates(monkeypatch):
    calls = _patch_aldi(monkeypatch)
    context = _context(GAP, "aldi_nord")
    assert context["state"] == "ready"
    assert context["valid_label"] == LABEL
    assert calls["read"] == [GAP, START]


def test_aldi_covered_day_is_unchanged(monkeypatch):
    calls = _patch_aldi(monkeypatch)
    context = _context(date(2026, 12, 30), "aldi_nord")
    assert context["state"] == "ready"
    assert calls["read"] == [date(2026, 12, 30)]
    assert calls["window"] == 0


def test_aldi_gap_day_picks_the_upcoming_window(monkeypatch):
    # An earlier edition that already ended must not shadow the next one.
    calls = _patch_aldi(monkeypatch, windows=(
        (date(2026, 12, 21), date(2026, 12, 26)), (START, END)))
    context = _context(GAP, "aldi_nord")
    assert context["state"] == "ready"
    assert context["valid_label"] == LABEL
    assert calls["read"] == [GAP, START]


def test_aldi_without_registration_keeps_catalogue_fallback(monkeypatch):
    calls = _patch_aldi(monkeypatch, windows=None)
    context = _context(GAP, "aldi_nord")
    assert context["state"] == "unavailable"
    assert context["message"] == "fallback builder"
    assert calls["read"] == [GAP]


def test_aldi_day_after_edition_end_stays_with_builder(monkeypatch):
    _patch_aldi(monkeypatch)
    context = _context(date(2027, 1, 3), "aldi_nord")
    assert context["state"] == "unavailable"
    assert context["message"] == "fallback builder"


def test_aldi_next_edition_horizon_boundary(monkeypatch):
    _patch_aldi(monkeypatch)
    # Exactly a week before the edition starts: still the next edition.
    assert _context(date(2026, 12, 21), "aldi_nord")["state"] == "ready"
    # Eight days before: too far to present as the coming edition.
    assert _context(date(2026, 12, 20), "aldi_nord")["state"] == "unavailable"


def test_aldi_failed_verification_is_never_overridden(monkeypatch):
    # A registered edition that fails verification returns the fail-closed
    # UNAVAILABLE state (not None); the gap-day resolution must not touch it.
    monkeypatch.setattr(
        live_data, "read_verified_aldi_booklet",
        lambda day, page=1: {"state": "unavailable", "offers": [],
                             "message": "cannot verify"})
    calls = {"window": 0}

    def window_fn():
        calls["window"] += 1
        return ((START, END),)

    monkeypatch.setattr(live_data, "verified_aldi_booklet_window", window_fn)
    monkeypatch.setattr(
        live_data, "build_aldi_nord_booklet",
        lambda *args, **kwargs: {"state": "unavailable", "offers": [],
                                 "message": "fallback builder"})
    context = _context(GAP, "aldi_nord")
    assert context["message"] == "cannot verify"
    assert calls["window"] == 0
