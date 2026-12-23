"""Read HTML observations without fetching, repairing or writing evidence."""
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import OfferCandidateRecord, SourceSnapshot
from app.netto_html_collector import (
    ERA_EXCLUDED_FIELDS, PARSER_VERSION, STRATEGY, replay, validate_source,
)
from app.offer_store import _payload_from_offer, _validate_exact_snapshot_rows
from app.source_config import SourceConfig


def verified_html_rows(db: Session, snapshot: SourceSnapshot) -> list[OfferCandidateRecord]:
    if (not snapshot.success or snapshot.source_chain != "netto"
            or snapshot.strategy_hint != STRATEGY or snapshot.scope != "family_primary_netto"):
        raise ValueError("Netto HTML snapshot strategy/scope mismatch")
    source = SourceConfig(
        chain="netto", enabled=True, priority=1, url=snapshot.source_url,
        scope="family_primary_netto", notes="", keywords=(),
        store_external_id="5659",
        store_name="Netto Marken-Discount — Dortmund, Rauschenbuschstr. 1",
    )
    validate_source(source)
    offers, _ = replay(snapshot, source)
    rows = list(db.scalars(select(OfferCandidateRecord).where(
        OfferCandidateRecord.snapshot_id == snapshot.id,
    )).all())
    era = rows[0].parser_version if rows else PARSER_VERSION
    expected = {}
    for offer in offers:
        payload = _payload_from_offer(offer)
        if era in ERA_EXCLUDED_FIELDS:
            # Rows written by an older parser era legitimately lack the
            # fields that era did not produce; bind every field it did.
            for field in ERA_EXCLUDED_FIELDS[era]:
                payload.pop(field, None)
            payload["parser_version"] = era
        expected[str(offer.source_offer_id)] = payload
    _validate_exact_snapshot_rows(rows, expected)
    return rows
