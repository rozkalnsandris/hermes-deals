"""Permanent price-history archive.

Offer rows are pruned after 90 days, but a product's price history
must not disappear with them. Before any prune (and on demand), the
latest observation of every price series for every Berlin day is
copied into price_history_observations, which is never pruned. The
price-intelligence read path merges archived days back into a
series whose original rows are gone, so the history a family sees
keeps every day that was ever observed.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import OfferCandidateRecord, PriceHistoryObservation
from app.price_intelligence import observed_price, series_key_for

_BERLIN = ZoneInfo("Europe/Berlin")

_COPY_FIELDS = (
    "snapshot_id", "collected_at", "source_chain",
    "source_store_external_id", "source_store_name", "source_offer_id",
    "product_name_raw", "brand_raw", "package_text_raw", "unit_label",
    "pricing_mode", "price_eur", "regular_price_eur",
    "discount_percent", "unit_price_eur", "app_price_eur",
    "requires_app", "coupon_required", "valid_from", "valid_until",
    "app_valid_from", "app_valid_until", "source_url",
    "source_image_url", "parser_version",
)


def berlin_day(collected_at: datetime) -> date:
    value = collected_at
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(_BERLIN).date()


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(
        tzinfo=timezone.utc)


def archive_price_history(db: Session) -> int:
    """Copy the latest observation per (series, Berlin day) into the
    archive. Returns the number of archive rows written or refreshed.
    Idempotent: a day is rewritten only when a newer source row for
    that day has appeared since the last run.
    """
    rows = list(db.scalars(select(OfferCandidateRecord)).all())
    latest: dict[tuple[str, date], OfferCandidateRecord] = {}
    for row in rows:
        if not row.source_offer_id:
            continue
        key = (series_key_for(row), berlin_day(row.collected_at))
        current = latest.get(key)
        if current is None or (
            _aware(row.collected_at), str(row.id)
        ) > (_aware(current.collected_at), str(current.id)):
            latest[key] = row

    existing = {
        (item.series_key, item.observation_day): item
        for item in db.scalars(select(PriceHistoryObservation)).all()
    }
    written = 0
    for (series_key, day), row in latest.items():
        target = existing.get((series_key, day))
        if target is not None and _aware(target.collected_at) >= _aware(
            row.collected_at
        ):
            continue
        if target is None:
            target = PriceHistoryObservation(
                series_key=series_key, observation_day=day
            )
            db.add(target)
        for field in _COPY_FIELDS:
            setattr(target, field, getattr(row, field))
        target.comparison_price_eur = observed_price(row)
        target.source_offer_candidate_id = row.id
        written += 1
    db.commit()
    return written
