from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from time import perf_counter
from typing import Any, Iterator
from uuid import UUID

from sqlalchemy import and_, case, func, or_, select, text
from sqlalchemy.orm import Session, defer

from app.models import OfferCandidateRecord


_ACTIVE_STATES = frozenset({"current", "upcoming"})
_MATERIALIZE_STATE: ContextVar[str | None] = ContextVar(
    "hermes_current_deals_materialize_state",
    default=None,
)
_RANK_SUBSTAGE_TIMINGS: ContextVar[dict[str, float] | None] = ContextVar(
    "hermes_current_deals_rank_substage_timings",
    default=None,
)


@dataclass(frozen=True)
class _WinnerMeta:
    id: UUID
    state: str
    source_chain: str
    source_store_external_id: str | None
    source_offer_id: str
    collected_at: datetime
    product_name_raw: str
    price_eur: Decimal
    valid_from: date | None
    valid_until: date | None
    source_url: str
    is_completeness_rescue: bool


@dataclass(frozen=True)
class _InactiveWinner:
    """Count-only row for a winner not needed by the requested view."""

    source_chain: str


@contextmanager
def materialize_only(state: str) -> Iterator[None]:
    """Materialize ORM rows only for one public availability view."""

    if state not in _ACTIVE_STATES:
        raise ValueError(f"unsupported materialization state: {state}")
    token = _MATERIALIZE_STATE.set(state)
    try:
        yield
    finally:
        _MATERIALIZE_STATE.reset(token)


@contextmanager
def capture_rank_substage_timings() -> Iterator[dict[str, float]]:
    """Capture request-local timing for the SQL rank loader internals."""

    timings: dict[str, float] = {}
    token = _RANK_SUBSTAGE_TIMINGS.set(timings)
    try:
        yield timings
    finally:
        _RANK_SUBSTAGE_TIMINGS.reset(token)


def _record_rank_substage(name: str, started: float) -> None:
    timings = _RANK_SUBSTAGE_TIMINGS.get()
    if timings is not None:
        timings[name] = (perf_counter() - started) * 1000


def _state_expression(effective_date: date):
    base_complete = and_(
        OfferCandidateRecord.valid_from.is_not(None),
        OfferCandidateRecord.valid_until.is_not(None),
    )
    app_complete = and_(
        OfferCandidateRecord.app_price_eur.is_not(None),
        OfferCandidateRecord.app_valid_from.is_not(None),
        OfferCandidateRecord.app_valid_until.is_not(None),
    )

    current = or_(
        and_(
            base_complete,
            OfferCandidateRecord.valid_from <= effective_date,
            OfferCandidateRecord.valid_until >= effective_date,
        ),
        and_(
            app_complete,
            OfferCandidateRecord.app_valid_from <= effective_date,
            OfferCandidateRecord.app_valid_until >= effective_date,
        ),
    )
    upcoming = or_(
        and_(
            base_complete,
            OfferCandidateRecord.valid_from > effective_date,
        ),
        and_(
            app_complete,
            OfferCandidateRecord.app_valid_from > effective_date,
        ),
    )
    has_window = or_(base_complete, app_complete)
    expired = and_(
        has_window,
        or_(
            ~base_complete,
            OfferCandidateRecord.valid_until < effective_date,
        ),
        or_(
            ~app_complete,
            OfferCandidateRecord.app_valid_until < effective_date,
        ),
    )

    return case(
        (current, "current"),
        (upcoming, "upcoming"),
        (expired, "expired"),
        else_="unknown",
    )


def _rescue_expression():
    raw = OfferCandidateRecord.raw_payload
    price_basis = raw["price_basis"].as_string()
    candidate_key = raw["review_original_payload"]["completeness_rescue"][
        "candidate_key"
    ].as_string()
    return and_(
        price_basis == "completeness_rescue_review",
        candidate_key.is_not(None),
        candidate_key != "",
    )


def _normalized_name(value: object) -> str:
    return " ".join(str(value or "").casefold().split())


def _signature(meta: _WinnerMeta) -> tuple[object, ...]:
    return (
        meta.state,
        meta.source_chain,
        meta.source_store_external_id,
        _normalized_name(meta.product_name_raw),
        meta.price_eur,
        meta.valid_from,
        meta.valid_until,
        meta.source_url,
    )


def _newness(meta: _WinnerMeta) -> tuple[datetime, str]:
    return (meta.collected_at, str(meta.id))


def _cheap_signature(meta: _WinnerMeta) -> tuple[object, ...]:
    """The _signature fields that need no normalization.

    A winner can only share a full signature with a rescue winner when
    these fields already match, so they are the exact prefilter for the
    suppression grouping below.
    """
    return (
        meta.state,
        meta.source_chain,
        meta.source_store_external_id,
        meta.price_eur,
        meta.valid_from,
        meta.valid_until,
        meta.source_url,
    )


def _suppress_physical_rescue_duplicates(
    winners: list[_WinnerMeta],
) -> list[_WinnerMeta]:
    """Mirror completeness-rescue policy using winner-only metadata.

    Only a group containing a completeness-rescue winner can suppress
    anything, and rescue winners are a handful of rows. Grouping is
    therefore restricted to winners whose cheap signature matches a
    rescue winner's; every other winner passes through untouched, in
    the original order, exactly as the full grouping did.
    """

    rescue_cheap = {
        _cheap_signature(winner) for winner in winners if winner.is_completeness_rescue
    }
    if not rescue_cheap:
        return winners

    groups: dict[tuple[object, ...], list[int]] = {}
    for index, winner in enumerate(winners):
        if _cheap_signature(winner) in rescue_cheap:
            groups.setdefault(_signature(winner), []).append(index)

    suppressed: set[int] = set()
    for indexes in groups.values():
        rescue_indexes = [
            index
            for index in indexes
            if winners[index].is_completeness_rescue
        ]
        non_rescue_indexes = [
            index
            for index in indexes
            if not winners[index].is_completeness_rescue
        ]
        if not rescue_indexes or not non_rescue_indexes:
            continue

        rescue_winner = max(
            rescue_indexes,
            key=lambda index: _newness(winners[index]),
        )
        suppressed.update(
            index for index in indexes if index != rescue_winner
        )

    return [
        winner
        for index, winner in enumerate(winners)
        if index not in suppressed
    ]


# PostgreSQL fast path for winner selection. The ORM window-function query
# in _winner_metadata_query ranks every historical row on every cold load
# (measured ~1.4 s over ~72k rows on the production Pi). DISTINCT ON with
# the identity index (migration 0011) selects the same winners in ~150 ms:
# same partition keys (state, chain, store, offer id), same ordering
# (collected_at DESC, id DESC) and the same state expression. The
# completeness-rescue marker is resolved separately (_PG_RESCUE_IDS_SQL).
# Equivalence against the ORM query is verified on production data before
# rollout; SQLite (tests) keeps the ORM query.
_PG_WINNER_SQL = """
WITH classified AS (
  SELECT id, source_chain, source_store_external_id, source_offer_id,
         collected_at,
    CASE
      WHEN (valid_from IS NOT NULL AND valid_until IS NOT NULL
            AND valid_from <= :effective_date AND valid_until >= :effective_date)
        OR (app_price_eur IS NOT NULL AND app_valid_from IS NOT NULL
            AND app_valid_until IS NOT NULL
            AND app_valid_from <= :effective_date
            AND app_valid_until >= :effective_date)
      THEN 'current'
      WHEN (valid_from IS NOT NULL AND valid_until IS NOT NULL
            AND valid_from > :effective_date)
        OR (app_price_eur IS NOT NULL AND app_valid_from IS NOT NULL
            AND app_valid_until IS NOT NULL
            AND app_valid_from > :effective_date)
      THEN 'upcoming'
      WHEN ((valid_from IS NOT NULL AND valid_until IS NOT NULL)
            OR (app_price_eur IS NOT NULL AND app_valid_from IS NOT NULL
                AND app_valid_until IS NOT NULL))
        AND (valid_from IS NULL OR valid_until IS NULL
             OR valid_until < :effective_date)
        AND (app_price_eur IS NULL OR app_valid_from IS NULL
             OR app_valid_until IS NULL OR app_valid_until < :effective_date)
      THEN 'expired'
      ELSE 'unknown'
    END AS state
  FROM offer_candidates
  WHERE source_offer_id IS NOT NULL
),
winners AS (
  SELECT DISTINCT ON (state, source_chain, source_store_external_id,
                      source_offer_id)
    id, state
  FROM classified
  ORDER BY state, source_chain, source_store_external_id, source_offer_id,
           collected_at DESC, id DESC
)
SELECT winners.state AS state,
       offer_candidates.id AS id,
       offer_candidates.source_chain AS source_chain,
       offer_candidates.source_store_external_id AS source_store_external_id,
       offer_candidates.source_offer_id AS source_offer_id,
       offer_candidates.collected_at AS collected_at,
       offer_candidates.product_name_raw AS product_name_raw,
       offer_candidates.price_eur AS price_eur,
       offer_candidates.valid_from AS valid_from,
       offer_candidates.valid_until AS valid_until,
       offer_candidates.source_url AS source_url,
       false AS is_completeness_rescue
FROM winners
JOIN offer_candidates ON offer_candidates.id = winners.id
"""


# The completeness-rescue marker lives in raw_payload, a `json` column:
# every ->> extraction fully parses the text, which cost ~0.5 s across
# ~15k winner rows on the production Pi. Only a handful of rows in the
# whole table carry the marker (5 of ~72k when measured), and offer rows
# are append-only snapshots whose payloads never change, so the verified
# rescue id set is resolved once and cached in-process for 10 minutes.
# The scan itself is gated by a raw-text prefilter: a payload without the
# token cannot satisfy price_basis = 'completeness_rescue_review', and
# payloads containing it get the full expression evaluated. Exact.
_PG_RESCUE_IDS_SQL = """
SELECT id
FROM offer_candidates
WHERE raw_payload::text LIKE '%completeness_rescue_review%'
  AND (raw_payload ->> 'price_basis') = 'completeness_rescue_review'
  AND (raw_payload -> 'review_original_payload' -> 'completeness_rescue'
       ->> 'candidate_key') IS NOT NULL
  AND (raw_payload -> 'review_original_payload' -> 'completeness_rescue'
       ->> 'candidate_key') <> ''
"""

_RESCUE_IDS_TTL_SECONDS = 600.0
_rescue_ids_cache: tuple[float, frozenset] | None = None


def _rescue_ids(db: Session) -> frozenset:
    global _rescue_ids_cache
    now = perf_counter()
    if _rescue_ids_cache is not None and now - _rescue_ids_cache[0] < _RESCUE_IDS_TTL_SECONDS:
        return _rescue_ids_cache[1]
    ids = frozenset(db.scalars(text(_PG_RESCUE_IDS_SQL)).all())
    _rescue_ids_cache = (now, ids)
    return ids


def _pg_winner_rows(db: Session, effective_date: date):
    """Winner rows plus the rescue id set, via the PostgreSQL fast path.

    The SQL returns is_completeness_rescue as false for every row; the
    caller resolves the flag against the returned rescue id set while
    building winner metadata (see _PG_RESCUE_IDS_SQL for why the flag
    is not extracted per row).
    """
    rows = db.execute(
        text(_PG_WINNER_SQL), {"effective_date": effective_date}
    ).all()
    if not rows:
        return rows, frozenset()
    return rows, _rescue_ids(db)


def _winner_metadata_query(effective_date: date):
    # Keep the window-function input narrow. Product text, source URLs and the
    # JSON rescue marker are joined only after one winner per stable identity
    # and availability state has been selected.
    classified = select(
        OfferCandidateRecord.id.label("id"),
        OfferCandidateRecord.source_chain.label("source_chain"),
        OfferCandidateRecord.source_store_external_id.label(
            "source_store_external_id"
        ),
        OfferCandidateRecord.source_offer_id.label("source_offer_id"),
        OfferCandidateRecord.collected_at.label("collected_at"),
        _state_expression(effective_date).label("state"),
    ).where(OfferCandidateRecord.source_offer_id.is_not(None)).cte(
        "classified_current_deals"
    )

    ranked = select(
        classified,
        func.row_number()
        .over(
            partition_by=(
                classified.c.state,
                classified.c.source_chain,
                classified.c.source_store_external_id,
                classified.c.source_offer_id,
            ),
            order_by=(
                classified.c.collected_at.desc(),
                classified.c.id.desc(),
            ),
        )
        .label("winner_rank"),
    ).cte("ranked_current_deals")

    winners = select(
        ranked.c.id,
        ranked.c.state,
    ).where(ranked.c.winner_rank == 1).cte("current_deal_winner_ids")

    return (
        select(
            winners.c.state.label("state"),
            OfferCandidateRecord.id.label("id"),
            OfferCandidateRecord.source_chain.label("source_chain"),
            OfferCandidateRecord.source_store_external_id.label(
                "source_store_external_id"
            ),
            OfferCandidateRecord.source_offer_id.label("source_offer_id"),
            OfferCandidateRecord.collected_at.label("collected_at"),
            OfferCandidateRecord.product_name_raw.label("product_name_raw"),
            OfferCandidateRecord.price_eur.label("price_eur"),
            OfferCandidateRecord.valid_from.label("valid_from"),
            OfferCandidateRecord.valid_until.label("valid_until"),
            OfferCandidateRecord.source_url.label("source_url"),
            _rescue_expression().label("is_completeness_rescue"),
        )
        .join(
            OfferCandidateRecord,
            OfferCandidateRecord.id == winners.c.id,
        )
    )


def load_sql_ranked_state_rows(
    db: Session,
    effective_date: date,
) -> list[tuple[str, Any]]:
    """Return SQL-ranked winners with requested-view ORM materialization.

    Ranking runs over identity/date columns. Winner-only metadata is then used
    for the narrow completeness-rescue policy. In production, the route sets a
    context-local requested state, so full public-path ORM columns are loaded
    only for the current *or* upcoming view being rendered. ``raw_payload`` is
    intentionally deferred with raiseload because rescue classification is
    already captured in winner metadata and the public route does not consume
    the raw source document.
    """

    winner_started = perf_counter()
    if db.get_bind().dialect.name == "postgresql":
        result, rescue_ids = _pg_winner_rows(db, effective_date)
    else:
        result, rescue_ids = (
            db.execute(_winner_metadata_query(effective_date)).all(),
            None,
        )
    winners = [
        _WinnerMeta(
            id=row.id,
            state=str(row.state),
            source_chain=str(row.source_chain),
            source_store_external_id=row.source_store_external_id,
            source_offer_id=str(row.source_offer_id),
            collected_at=row.collected_at,
            product_name_raw=str(row.product_name_raw),
            price_eur=row.price_eur,
            valid_from=row.valid_from,
            valid_until=row.valid_until,
            source_url=str(row.source_url),
            is_completeness_rescue=(
                row.id in rescue_ids
                if rescue_ids is not None
                else bool(row.is_completeness_rescue)
            ),
        )
        for row in result
    ]
    _record_rank_substage("winner", winner_started)

    rescue_started = perf_counter()
    visible = _suppress_physical_rescue_duplicates(winners)
    _record_rank_substage("rescue", rescue_started)

    materialize_started = perf_counter()
    requested_state = _MATERIALIZE_STATE.get()
    materialized_states = (
        frozenset({requested_state})
        if requested_state in _ACTIVE_STATES
        else _ACTIVE_STATES
    )
    active_ids = [
        winner.id
        for winner in visible
        if winner.state in materialized_states
    ]
    active_by_id: dict[UUID, OfferCandidateRecord] = {}
    if active_ids:
        active_rows = db.scalars(
            select(OfferCandidateRecord)
            .options(
                defer(OfferCandidateRecord.raw_payload, raiseload=True)
            )
            .where(OfferCandidateRecord.id.in_(active_ids))
        ).all()
        active_by_id = {row.id: row for row in active_rows}

    state_rows: list[tuple[str, Any]] = []
    for winner in visible:
        row = active_by_id.get(winner.id)
        if row is not None:
            state_rows.append((winner.state, row))
        else:
            state_rows.append(
                (
                    winner.state,
                    _InactiveWinner(source_chain=winner.source_chain),
                )
            )
    _record_rank_substage("materialize", materialize_started)
    return state_rows
