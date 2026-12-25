"""Weekly special-period overview per retailer (issue #31).

For one Monday-Sunday week and each family retailer, reports how many
distinct offers overlap the week, how many of them are in force on
each day of the week (offers run for their whole validity window, not
just their start day), and an honest availability state. The state machine never collapses distinct situations into a
false "0 offers":

- available:          offers overlap the selected week;
- not_published_yet:  no offers this week, but a later campaign is
                      already collected (its first start date is
                      reported);
- stale_data:         no offers and the newest source snapshot is
                      older than the stale threshold;
- no_offers:          the source was collected recently and genuinely
                      has nothing overlapping the week;
- source_unavailable: no snapshot was ever collected for the chain.

Offer counting dedupes by source identity (chain, store, offer id),
keeping the latest collected row per identity - the same seed
identity model as the canonical catalog.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.models import OfferCandidateRecord, SourceSnapshot

RETAILERS: tuple[str, ...] = ("lidl", "netto", "aldi_nord", "edeka", "kaufland")
STALE_AFTER = timedelta(days=8)
LOOKBACK = timedelta(days=21)


@dataclass(frozen=True)
class RetailerWeek:
    source_chain: str
    state: str
    total_offers: int
    active_by_day: tuple[int, ...]  # 7 entries, Monday..Sunday
    next_start: date | None
    last_collected_at: datetime | None


@dataclass(frozen=True)
class WeeklyOverview:
    week_start: date
    week_end: date
    retailers: tuple[RetailerWeek, ...]


# PostgreSQL fast path: DISTINCT ON picks the same latest row per identity
# as the window function below (same partition keys, same ordering
# collected_at DESC, id ASC) without ranking the whole lookback window.
_PG_LATEST_SQL = """
SELECT DISTINCT ON (source_chain, source_store_external_id, source_offer_id)
  id
FROM offer_candidates
WHERE source_offer_id IS NOT NULL AND collected_at >= :since
ORDER BY source_chain, source_store_external_id, source_offer_id,
         collected_at DESC, id ASC
"""


# Only these columns are consumed downstream; loading full ORM rows also
# materializes every row's raw_payload JSON (~1 KB each, ~4k rows), which
# dominated the weekly overview cost on the Pi.
_LATEST_COLUMNS = (
    OfferCandidateRecord.source_chain,
    OfferCandidateRecord.valid_from,
    OfferCandidateRecord.valid_until,
)


def _latest_offers(db: Session, since: datetime) -> list:
    if db.get_bind().dialect.name == "postgresql":
        winner_ids = db.scalars(text(_PG_LATEST_SQL), {"since": since}).all()
        if not winner_ids:
            return []
        return list(
            db.execute(
                select(*_LATEST_COLUMNS).where(
                    OfferCandidateRecord.id.in_(winner_ids)
                )
            ).all()
        )
    ranked = (
        select(
            OfferCandidateRecord.id.label("offer_id"),
            func.row_number()
            .over(
                partition_by=(
                    OfferCandidateRecord.source_chain,
                    OfferCandidateRecord.source_store_external_id,
                    OfferCandidateRecord.source_offer_id,
                ),
                order_by=(
                    OfferCandidateRecord.collected_at.desc(),
                    OfferCandidateRecord.id.asc(),
                ),
            )
            .label("row_rank"),
        )
        .where(
            OfferCandidateRecord.source_offer_id.is_not(None),
            OfferCandidateRecord.collected_at >= since,
        )
        .subquery()
    )
    return list(
        db.execute(
            select(*_LATEST_COLUMNS)
            .join(ranked, OfferCandidateRecord.id == ranked.c.offer_id)
            .where(ranked.c.row_rank == 1)
        ).all()
    )


def weekly_overview(
    db: Session, week_start: date, *, now: datetime | None = None
) -> WeeklyOverview:
    moment = now or datetime.now(timezone.utc)
    week_end = week_start + timedelta(days=6)
    last_snapshot: dict[str, datetime] = dict(
        db.execute(
            select(
                SourceSnapshot.source_chain,
                func.max(SourceSnapshot.collected_at),
            ).group_by(SourceSnapshot.source_chain)
        ).all()
    )
    offers = _latest_offers(db, moment - LOOKBACK)
    by_chain: dict[str, list] = {
        chain: [] for chain in RETAILERS
    }
    for offer in offers:
        if offer.source_chain in by_chain:
            by_chain[offer.source_chain].append(offer)

    retailers: list[RetailerWeek] = []
    for chain in RETAILERS:
        rows = by_chain[chain]
        week_rows = [
            row
            for row in rows
            if row.valid_from is not None
            and row.valid_until is not None
            and row.valid_from <= week_end
            and row.valid_until >= week_start
        ]
        active = [0] * 7
        for row in week_rows:
            first = max(row.valid_from, week_start)
            last = min(row.valid_until, week_end)
            for offset in range((first - week_start).days,
                                (last - week_start).days + 1):
                active[offset] += 1
        future_starts = [
            row.valid_from
            for row in rows
            if row.valid_from is not None and row.valid_from > week_end
        ]
        next_start = min(future_starts) if future_starts else None
        collected = last_snapshot.get(chain)
        if collected is not None and collected.tzinfo is None:
            # SQLite (tests) returns naive datetimes; stored values are UTC.
            collected = collected.replace(tzinfo=timezone.utc)
        if week_rows:
            state = "available"
        elif next_start is not None:
            state = "not_published_yet"
        elif collected is None:
            state = "source_unavailable"
        elif moment - collected > STALE_AFTER:
            state = "stale_data"
        else:
            state = "no_offers"
        retailers.append(
            RetailerWeek(
                source_chain=chain,
                state=state,
                total_offers=len(week_rows),
                active_by_day=tuple(active),
                next_start=next_start,
                last_collected_at=collected,
            )
        )
    return WeeklyOverview(
        week_start=week_start, week_end=week_end, retailers=tuple(retailers)
    )
