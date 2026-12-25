from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.models import OfferCandidateRecord, SourceSnapshot


_TIMEZONE = ZoneInfo("Europe/Berlin")
_RETAILER_NAMES = {
    "lidl": "LIDL",
    "netto": "Netto",
    "aldi_nord": "ALDI Nord",
    "edeka": "EDEKA",
    "kaufland": "Kaufland",
}


def _aware(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def _local_label(value: datetime | None) -> str | None:
    if value is None:
        return None
    return _aware(value).astimezone(_TIMEZONE).strftime("%d.%m.%Y %H:%M") + " (Berlīne)"


def _current_scope_snapshots(db: Session, retailer: str) -> list[SourceSnapshot]:
    query = select(SourceSnapshot).where(SourceSnapshot.source_chain == retailer)
    if retailer == "netto":
        query = query.where(SourceSnapshot.scope == "family_primary_netto")
    elif retailer == "aldi_nord":
        query = query.where(SourceSnapshot.scope == "national_offers")
    elif retailer == "edeka":
        query = query.where(SourceSnapshot.scope == "family_primary_edeka")
    elif retailer == "lidl":
        query = query.where(
            SourceSnapshot.strategy_hint == "lidl_public_flyer_json_canonical",
            or_(
                SourceSnapshot.scope == "current_week_flyer",
                SourceSnapshot.scope.like("physical_store_flyer:%"),
            ),
        )
    else:
        return []
    return list(db.scalars(query.order_by(SourceSnapshot.collected_at.desc()).limit(20)).all())


def _max_known_valid_until(db: Session, retailer: str) -> date | None:
    base_end, app_end = db.execute(
        select(
            func.max(OfferCandidateRecord.valid_until),
            func.max(OfferCandidateRecord.app_valid_until),
        ).where(OfferCandidateRecord.source_chain == retailer)
    ).one()
    values = [value for value in (base_end, app_end) if value is not None]
    return max(values) if values else None


def _explicit_verified_empty(snapshot: SourceSnapshot | None, day: date) -> bool:
    if snapshot is None or snapshot.success is not True:
        return False
    try:
        offer_count = int((snapshot.keyword_hits or {}).get("offer_count"))
    except (TypeError, ValueError):
        return False
    return (
        offer_count == 0
        and _aware(snapshot.collected_at).astimezone(_TIMEZONE).date() == day
    )


# Recorded by the Netto HTML collector when the source checked out but its
# campaign window does not cover today (campaign gap between weekly
# periods). A known, honest outcome: not a collector failure, and not a
# successful import either.
_NO_CURRENT_CAMPAIGN = "no_current_campaign"


def _no_current_campaign_window(
    snapshot: SourceSnapshot | None,
) -> tuple[date, date] | None:
    if snapshot is None or snapshot.success is True:
        return None
    hits = snapshot.keyword_hits or {}
    if hits.get("outcome") != _NO_CURRENT_CAMPAIGN:
        return None
    try:
        return (
            date.fromisoformat(str(hits["valid_from"])),
            date.fromisoformat(str(hits["valid_until"])),
        )
    except (KeyError, TypeError, ValueError):
        return None


def _status(
    state: str,
    title: str,
    message: str,
    *,
    retailer: str | None,
    reason: str,
    last_checked_at: datetime | None = None,
) -> dict[str, Any]:
    return {
        "state": state,
        "title": title,
        "message": message,
        "reason": reason,
        "retailer": retailer,
        "retailer_name": _RETAILER_NAMES.get(retailer or "", retailer or ""),
        "scope": "current_deals",
        "scope_label": "Dienas piedāvājumi",
        "scope_note": (
            "Īso periodu pierādījumi tiek vērtēti atsevišķi; "
            "to statuss netiek attiecināts uz visu veikalu."
        ),
        "last_checked_at": last_checked_at,
        "last_checked_label": _local_label(last_checked_at),
    }


# --- Shell sync status (#1310) -------------------------------------------------
# The sidebar footer answers one question honestly: did the latest collector
# check for every family retailer succeed? The source of truth is the same
# source_snapshots table as the current-deals status above, restricted to each
# chain's canonical family scope so shadow/manual snapshots never pose as the
# collector's health.
_SYNC_CHAINS = (
    ("lidl", "LIDL"),
    ("netto", "Netto"),
    ("aldi_nord", "ALDI Nord"),
    ("edeka", "EDEKA"),
    ("kaufland", "Kaufland"),
)
_SYNC_SCOPES = {
    "lidl": ("physical_store_family_original", "current_week_flyer"),
    "netto": ("family_primary_netto",),
    "aldi_nord": ("national_offers",),
    "edeka": ("family_primary_edeka",),
    "kaufland": ("family_primary_kaufland",),
}
# Collectors run daily, except EDEKA whose family collection is weekly by
# design; a chain is only "silent" after its own cadence is exceeded.
_SYNC_MAX_ATTEMPT_AGE = {"edeka": timedelta(days=8)}
_SYNC_DEFAULT_MAX_ATTEMPT_AGE = timedelta(days=2)


def _sync_scope_snapshots(db: Session, retailer: str) -> list[SourceSnapshot]:
    scopes = _SYNC_SCOPES[retailer]
    conditions = [SourceSnapshot.scope.in_(scopes)]
    if retailer == "lidl":
        conditions.append(SourceSnapshot.scope.like("physical_store_flyer:%"))
    query = (
        select(SourceSnapshot)
        .where(SourceSnapshot.source_chain == retailer, or_(*conditions))
        .order_by(SourceSnapshot.collected_at.desc())
        .limit(20)
    )
    return list(db.scalars(query).all())


def _sync_time_label(value: datetime | None, now: datetime) -> str | None:
    if value is None:
        return None
    local = _aware(value).astimezone(_TIMEZONE)
    today = now.astimezone(_TIMEZONE).date()
    if local.date() == today:
        return f"šodien {local:%H:%M}"
    if local.date() == today - timedelta(days=1):
        return f"vakar {local:%H:%M}"
    return local.strftime("%d.%m. %H:%M")


def build_sync_status(db: Session, *, now: datetime | None = None) -> dict[str, Any]:
    """Aggregate per-chain collector health for the shell sidebar footer.

    A chain is a problem when its latest canonical attempt failed, or when no
    attempt has happened within the chain's own cadence. The headline time is
    the latest *successful* collection across chains — never a failed attempt.
    A recorded no-current-campaign outcome (campaign gap) is neither: the
    chain stays ok and the outcome is reported as a note, not a warning.
    """

    moment = now or datetime.now(_TIMEZONE)
    moment = _aware(moment)
    chains: list[dict[str, Any]] = []
    problems: list[str] = []
    notes: list[str] = []
    latest_success: datetime | None = None
    for retailer, name in _SYNC_CHAINS:
        snapshots = _sync_scope_snapshots(db, retailer)
        attempt = snapshots[0] if snapshots else None
        success = next((s for s in snapshots if s.success is True), None)
        if success is not None and (
            latest_success is None or _aware(success.collected_at) > _aware(latest_success)
        ):
            latest_success = success.collected_at
        problem = None
        note = None
        no_campaign = _no_current_campaign_window(attempt)
        if attempt is None:
            problem = "nav reģistrētu pārbaužu"
        elif no_campaign is not None:
            max_age = _SYNC_MAX_ATTEMPT_AGE.get(retailer, _SYNC_DEFAULT_MAX_ATTEMPT_AGE)
            if _aware(attempt.collected_at) < moment - max_age:
                problem = "pārbaude nav notikusi pārāk ilgi"
            elif no_campaign[0] > moment.astimezone(_TIMEZONE).date():
                note = f"nav aktīvas akcijas; nākamā kampaņa no {no_campaign[0]:%d.%m.}"
            else:
                note = f"nav aktīvas akcijas; pēdējā kampaņa beidzās {no_campaign[1]:%d.%m.}"
        elif attempt.success is not True:
            problem = "pēdējā pārbaude neizdevās"
        else:
            max_age = _SYNC_MAX_ATTEMPT_AGE.get(retailer, _SYNC_DEFAULT_MAX_ATTEMPT_AGE)
            if _aware(attempt.collected_at) < moment - max_age:
                problem = "pārbaude nav notikusi pārāk ilgi"
        if problem:
            problems.append(f"{name}: {problem}")
        if note:
            notes.append(f"{name}: {note}")
        chains.append(
            {
                "id": retailer,
                "name": name,
                "ok": problem is None,
                "problem": problem,
                "note": note,
                "attempt_label": _sync_time_label(attempt.collected_at if attempt else None, moment),
                "success_label": _sync_time_label(success.collected_at if success else None, moment),
            }
        )
    if latest_success is None and all(chain["attempt_label"] is None for chain in chains):
        state, title = "unknown", "Sinhronizācija"
    elif problems:
        state, title = "warning", "Sinhronizācijas brīdinājums"
    else:
        state, title = "ok", "Sinhronizēts"
    return {
        "state": state,
        "title": title,
        "label": (
            f"Pēdējo reizi: {_sync_time_label(latest_success, moment)}"
            if latest_success is not None
            else "Pēdējo reizi: nav zināms"
        ),
        "detail": "; ".join(problems) if problems else None,
        "note": "; ".join(notes) if notes else None,
        "chains": chains,
    }


def build_current_deals_status(
    db: Session,
    current: Any,
    day: date,
    *,
    retailer: str = "",
    query: str = "",
    today: date | None = None,
) -> dict[str, Any] | None:
    """Explain an empty current-deals result without inferring source truth from count==0."""

    if current.count:
        return None

    selected_retailer = retailer if retailer in _RETAILER_NAMES else ""
    underlying_current = (
        current.retailer_availability[selected_retailer].current
        if selected_retailer
        else current.availability_counts.current
    )
    if current.available_count > 0 or underlying_current > 0:
        return _status(
            "filtered_empty",
            "Filtrs neatdeva rezultātus",
            "Avota dati ir pieejami, bet šai meklēšanai, veikala atlasei vai lapai nekas neatbilst.",
            retailer=selected_retailer or None,
            reason="current_rows_exist_but_selected_projection_is_empty",
        )

    if not selected_retailer:
        return _status(
            "verification_pending",
            "Atlasē nav rezultātu",
            "Izvēlies konkrētu veikalu, lai redzētu tā dienas piedāvājumu pārbaudes statusu.",
            retailer=None,
            reason="retailer_not_selected_for_source_status",
        )

    snapshots = _current_scope_snapshots(db, selected_retailer)
    latest_attempt = snapshots[0] if snapshots else None
    successful = [snapshot for snapshot in snapshots if snapshot.success is True]
    latest_success = successful[0] if successful else None

    if (
        latest_attempt is not None
        and latest_attempt.success is not True
        and _no_current_campaign_window(latest_attempt) is None
        and (
            latest_success is None
            or _aware(latest_attempt.collected_at) > _aware(latest_success.collected_at)
        )
    ):
        return _status(
            "source_unavailable",
            "Avots pašlaik nav pieejams",
            "Pēdējais šī veikala dienas piedāvājumu pārbaudes mēģinājums neizdevās. Tas nenozīmē, ka akciju nav.",
            retailer=selected_retailer,
            reason="latest_current_source_attempt_failed",
            last_checked_at=latest_attempt.collected_at,
        )

    if _explicit_verified_empty(latest_success, day):
        return _status(
            "no_offers",
            "Pārbaudē piedāvājumi netika atrasti",
            "Šīs dienas current-deals avots tika sekmīgi pārbaudīts un eksplicīti norādīja 0 piedāvājumu.",
            retailer=selected_retailer,
            reason="successful_current_snapshot_explicit_zero_offer_count",
            last_checked_at=latest_success.collected_at,
        )

    effective_today = today or datetime.now(_TIMEZONE).date()
    if day > effective_today:
        return _status(
            "not_published_yet",
            "Šai dienai dati vēl nav pārbaudīti",
            "Izvēlētā diena ir nākotnē, un nav pārbaudītu dienas piedāvājumu datu, kas to aptvertu.",
            retailer=selected_retailer,
            reason="future_day_not_covered_by_verified_current_evidence",
            last_checked_at=latest_success.collected_at if latest_success else None,
        )

    latest_valid_until = _max_known_valid_until(db, selected_retailer)
    if latest_valid_until is not None and latest_valid_until < day:
        return _status(
            "stale_data",
            "Pieejamie dati ir novecojuši",
            f"Pēdējais zināmais piedāvājumu derīguma logs beidzas {latest_valid_until:%d.%m.%Y}, pirms izvēlētās dienas.",
            retailer=selected_retailer,
            reason="latest_known_offer_window_precedes_selected_day",
            last_checked_at=latest_success.collected_at if latest_success else None,
        )

    return _status(
        "verification_pending",
        "Pārbaude vēl nav pabeigta",
        "Nav pietiekamu current-deals pierādījumu, lai apgalvotu, ka šim veikalam piedāvājumu nav.",
        retailer=selected_retailer,
        reason="no_verified_empty_or_failure_state_for_selected_day",
        last_checked_at=latest_success.collected_at if latest_success else None,
    )
