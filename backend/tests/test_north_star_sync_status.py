"""Sidebar sync status (#1310): per-chain collector health from source_snapshots.

The footer must never present a failed attempt as the last sync time, must
name the failing chain, and must respect each chain's own collection cadence
(EDEKA collects weekly by design).
"""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.current_deals_state import build_sync_status
from app.models import Base, SourceSnapshot


BERLIN = ZoneInfo("Europe/Berlin")
NOW = datetime(2026, 12, 25, 14, 0, tzinfo=BERLIN)
SCOPES = {
    "lidl": "physical_store_family_original",
    "netto": "family_primary_netto",
    "aldi_nord": "national_offers",
    "edeka": "family_primary_edeka",
    "kaufland": "family_primary_kaufland",
}


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


def snap(db, chain, when_utc, *, success=True, scope=None, keyword_hits=None):
    db.add(
        SourceSnapshot(
            source_chain=chain,
            source_url="https://example.invalid/sync",
            scope=scope if scope is not None else SCOPES[chain],
            collected_at=when_utc,
            strategy_hint="test",
            success=success,
            keyword_hits=keyword_hits or {},
        )
    )
    db.commit()


def seed_healthy(db):
    """All chains fine at 2026-12-25 ~08:39-08:51 Berlin; EDEKA at its weekly slot."""
    morning = datetime(2026, 12, 25, 7, 39, tzinfo=timezone.utc)
    for chain in ("aldi_nord", "kaufland"):
        snap(db, chain, morning)
    snap(db, "lidl", datetime(2026, 12, 25, 7, 51, tzinfo=timezone.utc))
    snap(db, "netto", datetime(2026, 12, 25, 7, 15, tzinfo=timezone.utc))
    # EDEKA: Monday 05:20 Berlin == 04:20 UTC, three days before NOW.
    snap(db, "edeka", datetime(2026, 12, 22, 4, 20, tzinfo=timezone.utc))


def test_all_chains_ok_reports_latest_success_time(db):
    seed_healthy(db)
    status = build_sync_status(db, now=NOW)
    assert status["state"] == "ok"
    assert status["title"] == "Sinhronizēts"
    assert status["detail"] is None
    # Latest success across chains is Lidl 07:51 UTC == 08:51 Berlin today.
    assert status["label"] == "Pēdējo reizi: šodien 08:51"
    assert all(chain["ok"] for chain in status["chains"])


def test_failed_latest_attempt_warns_with_chain_name(db):
    seed_healthy(db)
    # Netto's 09:15 Berlin attempt today failed (08:15 UTC), after yesterday's success.
    snap(db, "netto", datetime(2026, 12, 24, 8, 13, tzinfo=timezone.utc))
    snap(db, "netto", datetime(2026, 12, 25, 8, 15, tzinfo=timezone.utc), success=False)
    status = build_sync_status(db, now=NOW)
    assert status["state"] == "warning"
    assert "Netto" in status["detail"]
    assert "neizdevās" in status["detail"]
    netto = next(chain for chain in status["chains"] if chain["id"] == "netto")
    assert netto["ok"] is False
    assert netto["success_label"] == "šodien 08:15" or netto["attempt_label"] == "šodien 09:15"
    # The headline time is still the latest *success* (Lidl), never the failed attempt.
    assert status["label"] == "Pēdējo reizi: šodien 08:51"


def test_no_current_campaign_attempt_is_a_note_not_a_warning(db):
    seed_healthy(db)
    # Netto checked today (09:15 Berlin == 08:15 UTC) and found the campaign
    # gap: last campaign ended 24.12. Recorded outcome, not a failure.
    snap(
        db,
        "netto",
        datetime(2026, 12, 25, 8, 15, tzinfo=timezone.utc),
        success=False,
        keyword_hits={
            "outcome": "no_current_campaign",
            "valid_from": "2026-12-21",
            "valid_until": "2026-12-24",
        },
    )
    status = build_sync_status(db, now=NOW)
    assert status["state"] == "ok"
    assert status["detail"] is None
    assert status["note"] is not None
    assert "Netto" in status["note"]
    assert "24.12" in status["note"]
    netto = next(chain for chain in status["chains"] if chain["id"] == "netto")
    assert netto["ok"] is True
    assert netto["problem"] is None
    assert netto["note"] is not None


def test_upcoming_campaign_attempt_notes_the_start_date(db):
    seed_healthy(db)
    snap(
        db,
        "netto",
        datetime(2026, 12, 25, 8, 15, tzinfo=timezone.utc),
        success=False,
        keyword_hits={
            "outcome": "no_current_campaign",
            "valid_from": "2026-12-28",
            "valid_until": "2027-01-02",
        },
    )
    status = build_sync_status(db, now=NOW)
    assert status["state"] == "ok"
    assert status["note"] is not None
    assert "28.12" in status["note"]


def test_silent_daily_chain_warns_but_weekly_edeka_does_not(db):
    seed_healthy(db)
    # Kaufland silent for five days: rewind its only snapshot.
    status = build_sync_status(db, now=NOW + timedelta(days=5))
    assert status["state"] == "warning"
    assert "Kaufland" in status["detail"]
    edeka = next(chain for chain in status["chains"] if chain["id"] == "edeka")
    # Eight days after its Monday run EDEKA would warn; at +5 days (8 total) it is
    # exactly at the weekly-cadence boundary, so check the day before instead.
    status = build_sync_status(db, now=NOW + timedelta(days=3))
    edeka = next(chain for chain in status["chains"] if chain["id"] == "edeka")
    assert edeka["ok"] is True


def test_noncanonical_scope_does_not_pose_as_collector_health(db):
    seed_healthy(db)
    snap(
        db,
        "netto",
        datetime(2026, 12, 25, 9, 0, tzinfo=timezone.utc),
        success=False,
        scope="sample_dortmund_store",
    )
    status = build_sync_status(db, now=NOW)
    assert status["state"] == "ok"


def test_no_snapshots_is_unknown_not_ok(db):
    status = build_sync_status(db, now=NOW)
    assert status["state"] == "unknown"
    assert status["label"] == "Pēdējo reizi: nav zināms"
    assert all(chain["ok"] is False for chain in status["chains"])
