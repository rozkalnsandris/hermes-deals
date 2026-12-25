"""Offer-history retention: prune raw offer rows older than N days.

Household decision (2026-12-25): keep 90 days of raw offer history.
The offer table grows ~1.1k rows a day; without pruning, the cold
overview build (which ranks recent history) degrades over time and
the database grows without bound.

A row is NEVER deleted when it is

- referenced by any foreign key (family links, pricing
  normalizations, match candidates, review items) - collected from
  the ORM metadata, so future referrers are covered automatically;
- the latest row of its (chain, store, source_offer_id) identity,
  so every price series stays resolvable and household bindings
  (which store one snapshot row id and follow the series) keep
  working; or
- referenced anywhere in a household state document (favorites,
  ingredient bindings, shopping-list entries).

Usage: python -m app.retention_cli prune [--days 90] [--dry-run]
"""

from __future__ import annotations

import argparse
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, func, select

from app.db import SessionLocal
from app.models import Base, HouseholdState, OfferCandidateRecord

_BATCH = 5000


def _household_referenced_ids(db) -> set[uuid.UUID]:
    found: set[uuid.UUID] = set()

    def walk(value):
        if isinstance(value, str):
            try:
                found.add(uuid.UUID(value))
            except ValueError:
                pass
        elif isinstance(value, dict):
            for item in value.values():
                walk(item)
        elif isinstance(value, (list, tuple)):
            for item in value:
                walk(item)

    for state in db.scalars(select(HouseholdState.state)).all():
        walk(state)
    return found


def _fk_referenced_ids(db) -> set[uuid.UUID]:
    """Every offer id referenced by any FK column in the schema."""
    found: set[uuid.UUID] = set()
    target = OfferCandidateRecord.__table__.c.id
    for table in Base.metadata.sorted_tables:
        for column in table.c:
            for fk in column.foreign_keys:
                if fk.target_fullname == "offer_candidates.id":
                    rows = db.execute(
                        select(column).where(column.is_not(None)).distinct()
                    ).scalars()
                    found.update(rows)
    return found


def _latest_identity_ids(db) -> set[uuid.UUID]:
    ranked = (
        select(
            OfferCandidateRecord.id.label("row_id"),
            func.row_number()
            .over(
                partition_by=(
                    OfferCandidateRecord.source_chain,
                    OfferCandidateRecord.source_store_external_id,
                    OfferCandidateRecord.source_offer_id,
                ),
                order_by=(
                    OfferCandidateRecord.collected_at.desc(),
                    OfferCandidateRecord.id.desc(),
                ),
            )
            .label("rn"),
        )
        .where(OfferCandidateRecord.source_offer_id.is_not(None))
        .subquery()
    )
    return set(
        db.execute(select(ranked.c.row_id).where(ranked.c.rn == 1)).scalars()
    )


def prune_old_offers(db, *, days: int = 90, dry_run: bool = False,
                     now: datetime | None = None) -> dict:
    if not dry_run:
        # Nothing is deleted before its price observation is safely
        # in the permanent archive.
        from app.price_history_archive import archive_price_history

        archive_price_history(db)
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(days=days)
    protected = (
        _fk_referenced_ids(db)
        | _latest_identity_ids(db)
        | _household_referenced_ids(db)
    )
    old_ids = list(
        db.execute(
            select(OfferCandidateRecord.id)
            .where(OfferCandidateRecord.collected_at < cutoff)
            .order_by(OfferCandidateRecord.collected_at)
        ).scalars()
    )
    total_old = len(old_ids)
    deletable = [row_id for row_id in old_ids if row_id not in protected]
    deleted = 0
    if dry_run:
        deleted = len(deletable)
    else:
        for start in range(0, len(deletable), _BATCH):
            batch = deletable[start:start + _BATCH]
            db.execute(
                delete(OfferCandidateRecord).where(
                    OfferCandidateRecord.id.in_(batch)
                )
            )
            db.commit()
            deleted += len(batch)
    return {
        "cutoff": cutoff.date().isoformat(),
        "old_rows": total_old,
        "protected_rows": len(protected),
        "deleted": deleted,
        "dry_run": dry_run,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="retention_cli")
    sub = parser.add_subparsers(dest="command", required=True)
    prune = sub.add_parser("prune")
    prune.add_argument("--days", type=int, default=90)
    prune.add_argument("--dry-run", action="store_true")
    sub.add_parser("archive")
    args = parser.parse_args(argv)
    db = SessionLocal()
    try:
        if args.command == "archive":
            from app.price_history_archive import archive_price_history

            written = archive_price_history(db)
            print(
                "ARCHIVE SUMMARY: "
                f"{written} series-day observations written")
            return 0
        result = prune_old_offers(db, days=args.days, dry_run=args.dry_run)
    finally:
        db.close()
    mode = "DRY-RUN " if result["dry_run"] else ""
    print(
        f"RETENTION SUMMARY: {mode}deleted {result['deleted']} rows "
        f"collected before {result['cutoff']} "
        f"({result['old_rows']} old rows seen, "
        f"{result['protected_rows']} protected ids)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
