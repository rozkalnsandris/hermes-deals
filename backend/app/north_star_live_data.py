"""Project existing offer services into the north-star UI. No demo imports/data."""
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from urllib.parse import urlsplit
from uuid import UUID
from time import monotonic
from zoneinfo import ZoneInfo

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.basket_plan import best_two_store_plan
from app import current_deals_fast_route as fast_current_deals
from app.current_deals_service import build_current_deals
from app.current_deals_state import build_current_deals_status, build_sync_status
from app.current_deals_sql_loader import load_sql_ranked_state_rows, materialize_only
from app.household_service import read_household
from app.meal_service import meal_context, quantity_label
from app.meal_pricing import INGREDIENTS, match_auto_concept, package_amount, requirement_price
from app.comparison_service import family_view_out, list_family_comparisons
from app.comparison_service import get_family_comparison
from app.comparison_models import ComparisonFamily, ComparisonFamilyMember
from app.weekly_overview_service import weekly_overview
from app.models import OfferCandidateRecord, OfferProductLink
from app.product_normalizer import normalize_offer_fields, package_display_label
from app.netto_booklets import build_netto_booklet
from app.aldi_booklets import build_aldi_nord_booklet
from app.edeka_booklets import build_edeka_booklet
from app.edeka_verified_booklets import read_verified_edeka_booklet
from app.kaufland_verified_booklets import read_verified_kaufland_booklet
from app.kaufland_booklets import build_kaufland_booklet
from app.aldi_verified_booklets import read_verified_aldi_booklet
from app.lidl_booklets import build_lidl_booklet
from app.lidl_verified_booklets import read_verified_lidl_booklet
from app.price_intelligence import (
    build_offer_price_intelligence, summarize_price_history, _series_predicate,
    history_cutoff, list_price_history_series, observed_price,
)

D = Decimal
STORES = [("lidl", "LIDL"), ("netto", "Netto"), ("aldi_nord", "ALDI Nord"), ("edeka", "EDEKA"), ("kaufland", "Kaufland")]
NAV = ["overview", "deals", "booklets", "list", "planner", "recipes", "favorites", "history", "statistics", "settings"]
# A retailer appearing in this selector is not proof that booklet pages exist.
BOOKLET_RETAILERS = (("netto", "Netto"), ("lidl", "LIDL"), ("aldi_nord", "ALDI Nord"), ("edeka", "EDEKA"), ("kaufland", "Kaufland"))
UNIT_MODES = {"unit_price_only", "example_total_plus_unit", "app_example_total_plus_unit"}


def money(value):
    return f"{D(value).quantize(D('.01'), rounding=ROUND_HALF_UP):.2f}".replace(".", ",") + " €" if value is not None else "—"


def safe_url(value):
    try:
        parsed = urlsplit(value or "")
        return value if parsed.scheme in {"https", "http"} and parsed.netloc and not parsed.username else None
    except ValueError:
        return None


def valid_window(start, end, day):
    return bool(start and end and start <= day <= end)


def offer_view(row, day, *, favorite_id=None, eligibility=None):
    fixed = row.pricing_mode in {None, "fixed_package"}
    observed = row.collected_at.replace(tzinfo=timezone.utc) if row.collected_at.tzinfo is None else row.collected_at
    known = observed.astimezone(ZoneInfo("Europe/Berlin")).date() <= day
    base_current = known and valid_window(row.valid_from, row.valid_until, day)
    app_current = known and row.app_price_eur is not None and valid_window(row.app_valid_from, row.app_valid_until, day)
    conditions = []
    if row.requires_app or (not base_current and app_current):
        conditions.append("Nepieciešama veikala lietotne")
    if row.coupon_required:
        conditions.append("Nepieciešams kupons")
    if not fixed:
        conditions.append("Cena par vienību; iepakojuma summa nav salīdzināma" if row.pricing_mode in UNIT_MODES else "Cenas bāze nav apstiprināta")
    if not base_current and not app_current:
        conditions.append("Šajā datumā piedāvājums nav spēkā")
    amount = row.price_eur if base_current else row.app_price_eur if app_current else None
    if row.pricing_mode in UNIT_MODES:
        amount = row.unit_price_eur if base_current or app_current else None
    approved = (eligibility or {}).get(str(getattr(row, "offer_candidate_id", None) or row.id), {})
    coupon_ok = not row.coupon_required or approved.get("coupon", False)
    candidates = []
    if base_current and coupon_ok and (not row.requires_app or approved.get("app")) and row.price_eur is not None:
        candidates.append((row.price_eur, bool(row.requires_app or row.coupon_required)))
    if app_current and coupon_ok and approved.get("app"):
        candidates.append((row.app_price_eur, True))
    usable = min(candidates) if candidates and fixed and (row.package_text_raw or "").strip() else None
    # Keep source display and history separate from household eligibility.
    regular = row.regular_price_eur if fixed and base_current else None
    reference_label = money(regular) if regular else None
    if (reference_label is None and getattr(row, "reference_price_kind", None) == "uvp"
            and getattr(row, "reference_price_eur", None) is not None
            and amount is not None and row.reference_price_eur > amount):
        # Labelled UVP reference: displayed struck-through like the source
        # card, but never used for savings/discount math (that stays
        # regular-price based).
        reference_label = f"UVP {money(row.reference_price_eur)}"
    savings = regular - amount if regular is not None and amount is not None and regular > amount and not conditions else None
    row_id = getattr(row, "offer_candidate_id", None) or row.id
    return {"is_current": bool((base_current or app_current) and amount is not None), "id": str(row_id), "name": row.product_name_raw, "package": _package_label(row),
            "category": "food", "emoji": "📦", "image_url": safe_url(row.source_image_url), "source_url": safe_url(row.source_url),
            "retailer_id": row.source_chain, "retailer": dict(STORES).get(row.source_chain, row.source_chain),
            "store_name": row.source_store_name, "store_id": row.source_store_external_id,
            "price_label": money(amount) + (f"/{row.unit_label}" if not fixed and row.unit_label and amount is not None else ""),
            "reference_label": reference_label,
            "savings_label": money(savings), "discount": int(savings / regular * 100) if savings else None,
            "unit_price_label": money(row.unit_price_eur) + "/" + row.unit_label if row.unit_price_eur is not None and row.unit_label else "",
            "condition": " · ".join(conditions), "favorite": bool(favorite_id), "favorite_id": favorite_id or str(row_id),
            "valid_label": f"{row.valid_from:%d.%m.%Y}–{row.valid_until:%d.%m.%Y}" if row.valid_from and row.valid_until else "Derīgums nav norādīts",
            "app_price_label": money(row.app_price_eur) if app_current else None, "app_condition": "Ar veikala lietotni / kuponu",
            "pack_price": usable[0] if usable else None,
            "household_price_label": money(usable[0]) if usable else "—",
            "conditional_price_used": bool(usable and usable[1]),
            "has_price_conditions": bool(row.requires_app or row.coupon_required or row.app_price_eur is not None),
            "needs_app": bool(row.requires_app or row.app_price_eur is not None), "needs_coupon": bool(row.coupon_required),
            "app_approved": bool(approved.get("app")), "coupon_approved": bool(approved.get("coupon")),
            "regular_price": regular, "collected_label": observed.astimezone(ZoneInfo("Europe/Berlin")).strftime("%d.%m.%Y %H:%M") + " (Berlīne)"}


def history_observation_fields(row):
    price = observed_price(row)
    suffix = f"/{row.unit_label}" if row.pricing_mode in UNIT_MODES and price is not None else ""
    conditions = []
    if row.requires_app:
        conditions.append("Avota cenai nepieciešama veikala lietotne")
    if row.coupon_required:
        conditions.append("Avota cenai nepieciešams kupons")
    if price is None:
        conditions.append("Salīdzināmas cenas bāze nav zināma")
    return {"history_price_label": money(price) + suffix, "history_condition": " · ".join(conditions)}


def latest_series(db, original, day):
    end = datetime.combine(day + timedelta(days=1), time.min, tzinfo=ZoneInfo("Europe/Berlin")).astimezone(timezone.utc)
    return db.scalar(select(OfferCandidateRecord).where(
        _series_predicate(original), OfferCandidateRecord.collected_at < end,
    ).order_by(OfferCandidateRecord.collected_at.desc(), OfferCandidateRecord.id.asc()).limit(1)) or original


def history_view(details):
    summary = summarize_price_history(details)
    if summary:
        change = summary["change"]
        summary = {**summary, "price_label": money(summary["price"]), "minimum_label": money(summary["minimum"]),
                   "maximum_label": money(summary["maximum"]), "change_label": money(abs(change)) if change is not None else None,
                   "start_label": summary["start"].strftime("%d.%m.%Y"), "end_label": summary["end"].strftime("%d.%m.%Y"),
                   "minimum_day_label": summary["minimum_day"].strftime("%d.%m.%Y"),
                   "previous_day_label": summary["previous_day"].strftime("%d.%m.%Y") if summary["previous_day"] else None}
    def local_stamp(value):
        aware = value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value
        return aware.astimezone(ZoneInfo("Europe/Berlin"))
    rows = sorted((r for r in details.observations if r.comparison_price_eur is not None), key=lambda r: r.collected_at)
    observed_maximum = max((r.comparison_price_eur for r in rows), default=D(1))
    maximum = max(observed_maximum * D("1.15"), D(1))
    first = rows[0].collected_at if rows else None
    span = max(1, (rows[-1].collected_at - first).total_seconds()) if rows else 1
    observations, points = [], []
    for row in rows:
        x = (row.collected_at - first).total_seconds() / span * 600
        y = 160 - float(row.comparison_price_eur / maximum) * 140
        points.append(f"{x:.1f},{y:.1f}")
        observations.append({"date": local_stamp(row.collected_at).strftime("%d.%m.%Y %H:%M"), "price_label": money(row.comparison_price_eur),
                             "package": row.package_text_raw, "source_url": safe_url(row.source_url),
                             "valid_label": f"{row.valid_from}–{row.valid_until}", "requires_app": row.requires_app, "coupon_required": row.coupon_required})
    labels = [local_stamp(rows[0].collected_at).strftime("%d.%m.%Y"), local_stamp(rows[-1].collected_at).strftime("%d.%m.%Y")] if rows else []
    return {"series": [{"name": rows[-1].product_name_raw, "color": "#34b34c", "points": " ".join(points),
                         "price_label": money(rows[-1].comparison_price_eur), "observations": observations}] if rows else [],
            "labels": labels, "max_label": money(observed_maximum), "min_label": "0 €", "basis": details.history_basis,
            "truncated": details.history_truncated, "summary": summary}


def _booklet_page_context(db, day, page, retailer, quote_for, favorite_latest):
    names = dict(BOOKLET_RETAILERS)
    if retailer not in names:
        raise ValueError("Unsupported booklet retailer")
    if retailer == "netto":
        booklet = build_netto_booklet(db, day, page)
    elif retailer == "lidl":
        verified = read_verified_lidl_booklet(day, page=page)
        booklet = verified if verified is not None else build_lidl_booklet(db, day, page)
    elif retailer == "aldi_nord":
        # A promoted SHA-registered publication takes precedence over the
        # undated official catalogue; missing registration preserves fallback.
        verified = read_verified_aldi_booklet(day, page=page)
        booklet = verified if verified is not None else build_aldi_nord_booklet(day)
    elif retailer == "edeka":
        verified = read_verified_edeka_booklet(day, page=page)
        booklet = verified if verified is not None else build_edeka_booklet(day)
    elif retailer == "kaufland":
        verified = read_verified_kaufland_booklet(day, page=page)
        booklet = verified if verified is not None else build_kaufland_booklet(day)
    else:
        # Never invent pages for a retailer without a verified page reader.
        booklet = {
            "state": "unavailable", "offers": [],
            "message": "Šī veikala oriģinālā bukleta lapas vēl nav pieslēgtas pārbaudītam avotam.",
        }
    return {
        **booklet,
        "retailer_id": retailer,
        "retailer_name": names[retailer],
        "offers": [quote_for(row, favorite_id=favorite_latest.get(str(row.id))) for row in booklet["offers"]],
    }


def _postgres_public_cache(db: Session) -> bool:
    # Match the API cache boundary: isolated SQLite test databases are never cached.
    try:
        return db.get_bind().dialect.name == "postgresql"
    except Exception:
        return False


def _current_deals_for_html(db: Session, day: date, *, query: str, retailer: str, sort: str, offset: int):
    # Only the public, immutable-for-the-request offer projection is shared.
    # Household favorites, shopping, eligibility, and recipe calculations remain
    # request-local and are never part of the shared cache entry.
    options = dict(
        q=query or None, retailer=retailer or None, view="current",
        app_only=False, coupon_only=False, discount_only=False, image_only=False,
        sort=sort, offset=offset, limit=60,
        state_row_loader=load_sql_ranked_state_rows,
    )
    with materialize_only("current"):
        if _postgres_public_cache(db):
            return fast_current_deals.cached_current_deals(db=db, as_of=day, **options)
        return build_current_deals(db=db, effective_date=day, **options)



_BLOCKED_LABELS = {
    "unit_basis_missing": "Nav vienības cenas bāzes",
    "membership_not_accepted": "Dalība nav apstiprināta",
}


_CATEGORY_LABELS = {
    "fruit": ("Augļi", 1),
    "vegetable": ("Dārzeņi", 2),
    "dairy": ("Piena produkti", 3),
    "meat": ("Gaļa un zivis", 4),
    "bakery": ("Maize", 5),
    "drinks": ("Dzērieni", 6),
    "pantry": ("Pamatprodukti", 7),
    "snacks": ("Uzkodas un saldumi", 8),
}


def _last_comparable_day(db, family_id, day):
    """Most recent day <= `day` (within 31 days) on which the family
    had priced offers in at least two stores, or None.

    Used only for the single-store note: after a campaign ends, the
    panel can say when the comparison was last available instead of
    implying it is merely missing. Identity windows come from every
    collected row of the family's linked offer identities.
    """
    from app.comparison_models import ComparisonFamilyMember
    from app.models import OfferProductLink

    canonical_ids = db.scalars(
        select(ComparisonFamilyMember.canonical_product_id).where(
            ComparisonFamilyMember.comparison_family_id == family_id,
            ComparisonFamilyMember.review_status == "accepted",
        )
    ).all()
    if not canonical_ids:
        return None
    identities = {
        (row.source_chain, row.source_store_external_id, row.source_offer_id)
        for row in db.scalars(
            select(OfferCandidateRecord)
            .join(
                OfferProductLink,
                OfferProductLink.offer_candidate_id == OfferCandidateRecord.id,
            )
            .where(OfferProductLink.canonical_product_id.in_(canonical_ids))
        )
    }
    if not identities:
        return None
    floor = day - timedelta(days=31)
    windows = []
    for chain, store_id, offer_id in identities:
        for valid_from, valid_until in db.execute(
            select(
                OfferCandidateRecord.valid_from, OfferCandidateRecord.valid_until
            ).where(
                OfferCandidateRecord.source_chain == chain,
                OfferCandidateRecord.source_store_external_id == store_id,
                OfferCandidateRecord.source_offer_id == offer_id,
                OfferCandidateRecord.valid_until >= floor,
                OfferCandidateRecord.valid_from <= day,
                or_(
                    OfferCandidateRecord.pricing_mode.is_(None),
                    OfferCandidateRecord.pricing_mode == "fixed_package",
                ),
            )
        ).all():
            if valid_from and valid_until:
                windows.append((chain, valid_from, valid_until))
    for candidate in sorted(
        {min(until, day) for _, _, until in windows}, reverse=True
    ):
        chains = {
            chain
            for chain, valid_from, valid_until in windows
            if valid_from <= candidate <= valid_until
        }
        if len(chains) >= 2:
            return candidate
    return None


_FAMILY_PANEL_CACHE: dict = {}
_FAMILY_PANEL_TTL_SECONDS = 120.0


def _clear_family_panel_cache() -> None:
    _FAMILY_PANEL_CACHE.clear()


def _family_comparison_rows(db, day):
    """Comparison panel rows, cached per day for two minutes.

    A cold build walks every family with its own queries (~0.25 s);
    the panel only changes when a collector or the family refresh
    writes new offers, so a short TTL is invisible in practice and
    the cache warmer keeps the panel on the fast path.
    """
    from time import monotonic

    cached = _FAMILY_PANEL_CACHE.get(day)
    if cached is not None and monotonic() - cached[0] < (
        _FAMILY_PANEL_TTL_SECONDS
    ):
        return cached[1]
    rows = _family_comparison_rows_build(db, day)
    _FAMILY_PANEL_CACHE[day] = (monotonic(), rows)
    return rows


def _family_comparison_rows_build(db, day):
    """Template-ready comparison families, grouped by category.

    Families are grouped so the household can browse by product
    group; every offer row carries its manufacturer brand (when the
    source states one) next to the product name, so different
    manufacturers inside one group stay distinguishable. Families
    with at least one priced current offer are shown; a family
    whose offers currently sit in a single store is labelled as
    such instead of being hidden.
    """
    from app.comparison_models import ComparisonFamilyMember
    from app.models import CanonicalProduct

    store_names = dict(STORES)
    views = list_family_comparisons(db, day)
    category_by_family: dict[str, str] = {}
    if views:
        family_ids = [view.family.id for view in views]
        for family_id, category_key in db.execute(
            select(
                ComparisonFamilyMember.comparison_family_id,
                CanonicalProduct.category_key,
            )
            .join(
                CanonicalProduct,
                ComparisonFamilyMember.canonical_product_id == CanonicalProduct.id,
            )
            .where(ComparisonFamilyMember.comparison_family_id.in_(family_ids))
            .distinct()
        ).all():
            category_by_family.setdefault(str(family_id), category_key)
    groups: dict[str, dict] = {}
    for view in views:
        out = family_view_out(view)
        lowest_ids = {
            str(offer_id) for offer_id in view.result.lowest_offer_candidate_ids
        }
        offer_rows = []
        for offer in out.offers:
            brand = offer.brand_display
            if brand and brand.casefold() in offer.product_name_raw.casefold():
                # The product name already carries the manufacturer
                # (possibly in a different case, e.g. "KNOPPERS");
                # a separate brand label would only duplicate it.
                brand = None
            offer_rows.append({
                "offer_id": str(offer.offer_candidate_id),
                "chain": offer.source_chain,
                "store_name": store_names.get(offer.source_chain, offer.source_chain),
                "product_name": offer.product_name_raw,
                "brand": brand,
                "package_label": offer.package_text_raw or "Iepakojums nav norādīts",
                "price_label": money(offer.price_eur),
                "unit_price_label": (
                    money(offer.normalized_unit_price_eur) + "/" + out.display_unit
                    if offer.normalized_unit_price_eur is not None else "—"
                ),
                "_unit_price": offer.normalized_unit_price_eur,
                "valid_label": (
                    f"{offer.valid_from:%d.%m.}–{offer.valid_until:%d.%m.%Y}"
                    if offer.valid_from and offer.valid_until else ""
                ),
                "is_lowest": str(offer.offer_candidate_id) in lowest_ids,
                "blocked_label": (
                    _BLOCKED_LABELS.get(offer.blocked_reason, offer.blocked_reason)
                    if offer.blocked_reason else None
                ),
            })
        priced = [row for row in offer_rows if row["_unit_price"] is not None]
        if not priced:
            continue
        offer_rows.sort(
            key=lambda row: (
                row["_unit_price"] is None,
                row["_unit_price"] or 0,
            )
        )
        for row in offer_rows:
            row.pop("_unit_price", None)
        comparable = bool(out.comparison_available)
        last_comparable_label = None
        if not comparable:
            last_day = _last_comparable_day(db, view.family.id, day)
            if last_day is not None:
                last_comparable_label = f"{last_day:%d.%m.%Y}" 
        category_key = category_by_family.get(str(view.family.id), "other")
        label, order = _CATEGORY_LABELS.get(category_key, ("Citi produkti", 9))
        group = groups.setdefault(
            category_key,
            {
                "category_key": category_key,
                "category_label": label,
                "_order": order,
                "families": [],
            },
        )
        group["families"].append({
            "family_key": out.family_key,
            "display_name": out.display_name,
            "display_unit": out.display_unit,
            "comparable": comparable,
            "last_comparable_label": last_comparable_label,
            "lowest_label": (
                money(out.lowest_normalized_unit_price_eur) + "/" + out.display_unit
                if comparable and out.lowest_normalized_unit_price_eur is not None
                else None
            ),
            "lowest_chain": out.lowest_source_chain,
            "lowest_store_name": store_names.get(
                out.lowest_source_chain or "", out.lowest_source_chain or ""
            ),
            "spread_label": (
                money(out.normalized_unit_price_spread_eur) + "/" + out.display_unit
                if comparable and out.normalized_unit_price_spread_eur else None
            ),
            "rows": offer_rows,
        })
    result = sorted(groups.values(), key=lambda group: group["_order"])
    for group in result:
        group.pop("_order", None)
        group["families"].sort(key=lambda family: family["display_name"])
        group["family_count"] = len(group["families"])
    return result


_WEEK_STATE_LABELS = {
    "available": "Ir akcijas",
    "not_published_yet": "Jaunā nedēļa vēl nav sākusies",
    "stale_data": "Dati novecojuši",
    "no_offers": "Šonedēļ akciju nav",
    "source_unavailable": "Nav datu",
}
_WEEK_DAY_LABELS = ("P", "O", "T", "C", "Pk", "S", "Sv")


def _weekly_overview_rows(db, day):
    """Template-ready weekly overview for the overview panel."""
    week_start = day - timedelta(days=day.weekday())
    overview = weekly_overview(db, week_start)
    store_names = dict(STORES)
    rows = []
    for retailer in overview.retailers:
        rows.append({
            "chain": retailer.source_chain,
            "store_name": store_names.get(retailer.source_chain, retailer.source_chain),
            "state": retailer.state,
            "state_label": _WEEK_STATE_LABELS[retailer.state],
            "total_offers": retailer.total_offers,
            "next_start_label": (
                retailer.next_start.strftime("%d.%m.")
                if retailer.next_start else None
            ),
            "days": [
                {"label": label, "count": count}
                for label, count in zip(_WEEK_DAY_LABELS, retailer.active_by_day)
            ],
        })
    return rows



def _family_alternatives(db, state, day):
    """Cheaper accepted-family alternative per bound shopping item.

    Resolution goes through the audited seed links only (original
    bound offer identity -> canonical -> accepted family membership);
    review-only or pending matches never produce a suggestion.
    Returns {item_id: label}.
    """
    labels: dict[str, str] = {}
    bound = [
        item for item in state["shopping"]
        if item.get("product_id") and not item.get("checked")
        and not item.get("meal_week")
    ]
    if not bound:
        return labels
    originals = {
        str(row.id): row
        for row in db.scalars(
            select(OfferCandidateRecord).where(
                OfferCandidateRecord.id.in_(
                    [UUID(item["product_id"]) for item in bound]
                )
            )
        )
    }
    views: dict[str, object] = {}
    store_names = dict(STORES)
    for item in bound:
        original = originals.get(item["product_id"])
        if original is None:
            continue
        link = db.scalar(
            select(OfferProductLink)
            .join(
                OfferCandidateRecord,
                OfferProductLink.offer_candidate_id == OfferCandidateRecord.id,
            )
            .where(
                OfferCandidateRecord.source_chain == original.source_chain,
                OfferCandidateRecord.source_store_external_id
                == original.source_store_external_id,
                OfferCandidateRecord.source_offer_id == original.source_offer_id,
            )
        )
        if link is None:
            continue
        member = db.scalar(
            select(ComparisonFamilyMember).where(
                ComparisonFamilyMember.canonical_product_id
                == link.canonical_product_id,
                ComparisonFamilyMember.review_status == "accepted",
            )
        )
        if member is None:
            continue
        family_key = db.scalar(
            select(ComparisonFamily.family_key).where(
                ComparisonFamily.id == member.comparison_family_id,
                ComparisonFamily.status == "active",
            )
        )
        if not family_key:
            continue
        if family_key not in views:
            raw = get_family_comparison(db, family_key, as_of=day)
            views[family_key] = family_view_out(raw) if raw is not None else None
        view = views[family_key]
        if view is None or not view.comparison_available:
            continue
        ready = [o for o in view.offers if o.pricing_ready]
        own = next(
            (o for o in ready if o.canonical_product_id == link.canonical_product_id),
            None,
        )
        if own is None:
            continue
        best = min(ready, key=lambda o: o.normalized_unit_price_eur)
        if (
            best.canonical_product_id != link.canonical_product_id
            and best.normalized_unit_price_eur < own.normalized_unit_price_eur
        ):
            labels[item["item_id"]] = (
                f"Alternatīva: {store_names.get(best.source_chain, best.source_chain)}"
                f" · {money(best.normalized_unit_price_eur)}/{view.display_unit}"
            )
    return labels


_AUTO_BIND_CACHE: dict = {}
_AUTO_BIND_TTL_SECONDS = 120.0


def _latest_identity_stmt(day: date):
    """Latest collected row per (chain, store, source_offer_id) identity
    among offers valid on `day` with a fixed package price basis."""
    return (
        select(OfferCandidateRecord)
        .where(
            OfferCandidateRecord.valid_from <= day,
            OfferCandidateRecord.valid_until >= day,
            or_(
                OfferCandidateRecord.pricing_mode.is_(None),
                OfferCandidateRecord.pricing_mode == "fixed_package",
            ),
            OfferCandidateRecord.source_offer_id.is_not(None),
        )
        .distinct(
            OfferCandidateRecord.source_chain,
            OfferCandidateRecord.source_store_external_id,
            OfferCandidateRecord.source_offer_id,
        )
        .order_by(
            OfferCandidateRecord.source_chain,
            OfferCandidateRecord.source_store_external_id,
            OfferCandidateRecord.source_offer_id,
            OfferCandidateRecord.collected_at.desc(),
        )
    )


def _package_label(row) -> str:
    """Card package label: the source text when present, otherwise the
    label derived from the normalized signature (EDEKA states the
    package only inside its payload)."""
    if row.package_text_raw:
        return row.package_text_raw
    precomputed = getattr(row, "package_label", None)
    if precomputed:
        return precomputed
    if getattr(row, "raw_payload", None) is not None:
        normalized = _normalized_for(row)
        if normalized is not None:
            derived = package_display_label(normalized)
            if derived:
                return derived
    return "Iepakojums nav norādīts"


def _normalized_for(row):
    try:
        return normalize_offer_fields(
            offer_candidate_id=str(row.id),
            source_chain=row.source_chain,
            source_store_external_id=row.source_store_external_id,
            source_offer_id=row.source_offer_id,
            product_name_raw=row.product_name_raw,
            brand_raw=row.brand_raw,
            package_text_raw=row.package_text_raw,
            raw_payload=row.raw_payload or {},
            source_image_url=row.source_image_url,
        )
    except ValueError:
        return None


def _pricing_day(db: Session, day: date) -> date:
    """Day whose offers price the recipes for `day`.

    Recipe pricing needs offers valid on the selected day. A day with
    no valid offers at all (e.g. the Sunday between two campaign
    weeks) would otherwise empty every recipe even though the most
    recent offers are a day old. Fall back - never forward - to the
    most recent day within 31 days that had valid offers; the UI
    labels prices computed this way with the actual data day.
    """
    valid = (
        OfferCandidateRecord.source_offer_id.is_not(None),
        or_(
            OfferCandidateRecord.pricing_mode.is_(None),
            OfferCandidateRecord.pricing_mode == "fixed_package",
        ),
    )
    has_offers = db.scalar(
        select(OfferCandidateRecord.id)
        .where(
            OfferCandidateRecord.valid_from <= day,
            OfferCandidateRecord.valid_until >= day,
            *valid,
        )
        .limit(1)
    )
    if has_offers is not None:
        return day
    latest_until = db.scalar(
        select(func.max(OfferCandidateRecord.valid_until)).where(
            OfferCandidateRecord.valid_until < day,
            OfferCandidateRecord.valid_until >= day - timedelta(days=31),
            *valid,
        )
    )
    return latest_until or day


def _ingredient_picker_rows(db: Session, day: date, key: str, *, retailer: str = "", query: str = "", sort: str = "name") -> list:
    """Offers the household can actually bind for one ingredient.

    The ingredient picker must never dump the whole catalogue: it
    shows only offers that pass the same conservative concept match
    and package gate as the manual binding validation, so every
    card listed can be confirmed without an error.
    """
    if key not in INGREDIENTS:
        return []
    unit = INGREDIENTS[key]["unit"]
    needle = (query or "").strip().casefold()
    rows = []
    for row in db.scalars(_latest_identity_stmt(day)):
        if retailer and row.source_chain != retailer:
            continue
        normalized = _normalized_for(row)
        if normalized is None:
            continue
        if match_auto_concept(normalized.normalized_name) != key:
            continue
        if not package_amount(row, unit, key):
            continue
        if needle and needle not in (row.product_name_raw or "").casefold():
            continue
        rows.append(row)
    if sort == "retailer":
        rows.sort(key=lambda r: (r.source_chain, Decimal(r.price_eur)))
    elif sort == "newest":
        rows.sort(key=lambda r: r.collected_at, reverse=True)
    else:
        rows.sort(key=lambda r: (row_name_key(r), Decimal(r.price_eur)))
    return rows


def row_name_key(row):
    return (row.product_name_raw or "").casefold()


def _auto_ingredient_choices(db: Session, day: date) -> dict:
    """Cheapest safely-convertible current offer per recipe ingredient.

    Automatic pricing fills only ingredients the household has not
    bound itself. Matching is conservative (see meal_pricing
    AUTO_CONCEPT_RULES) and the result is cached briefly because
    page loads are frequent while offers change a few times a day.
    """
    cached = _AUTO_BIND_CACHE.get(day)
    if cached and monotonic() - cached[0] < _AUTO_BIND_TTL_SECONDS:
        return cached[1]
    stmt = _latest_identity_stmt(day)
    best: dict = {}
    for row in db.scalars(stmt):
        try:
            normalized = normalize_offer_fields(
                offer_candidate_id=str(row.id),
                source_chain=row.source_chain,
                source_store_external_id=row.source_store_external_id,
                source_offer_id=row.source_offer_id,
                product_name_raw=row.product_name_raw,
                brand_raw=row.brand_raw,
                package_text_raw=row.package_text_raw,
                raw_payload=row.raw_payload or {},
                source_image_url=row.source_image_url,
            )
        except ValueError:
            continue
        key = match_auto_concept(normalized.normalized_name)
        if key is None or key not in INGREDIENTS:
            continue
        size = package_amount(row, INGREDIENTS[key]["unit"], key)
        if not size:
            continue
        rank = (Decimal(row.price_eur) / size, row.source_chain, row.source_offer_id)
        if key not in best or rank < best[key][0]:
            best[key] = (rank, str(row.id))
    choices = {key: row_id for key, (_, row_id) in best.items()}
    _AUTO_BIND_CACHE[day] = (monotonic(), choices)
    return choices


def build_live_context(db: Session, household_id: str, day: date, *, view="overview", query="", retailer="", sort="name", product=None, offset=0, booklet_page=1, booklet_retailer="netto", ingredient_id=None):
    state, version = read_household(db, household_id)
    def quote_for(row, *, favorite_id=None):
        return offer_view(row, day, favorite_id=favorite_id, eligibility=state.get("price_eligibility", {}))

    # Browsing a booklet needs no current-deals ranking, basket planning, or recipe pricing.
    # Product detail links retain the existing full context path below.
    if view == "booklets" and not product:
        favorite_latest = {}
        if state["favorites"]:
            favorite_rows = {
                str(row.id): row for row in db.scalars(
                    select(OfferCandidateRecord).where(
                        OfferCandidateRecord.id.in_([UUID(key) for key in state["favorites"]])
                    )
                )
            }
            latest_favorites = {
                key: latest_series(db, row, day) for key, row in favorite_rows.items()
            }
            favorite_latest = {
                str(latest_favorites[key].id): key
                for key in state["favorites"] if key in latest_favorites
            }
        booklet = _booklet_page_context(
            db, day, booklet_page, booklet_retailer, quote_for, favorite_latest
        )
        start = day - timedelta(days=day.weekday())
        return {
            "demo": False, "base_path": "/ui/home", "view": view,
            "state_version": version, "settings": state["settings"],
            "shopping": {"count": len(state["shopping"])},
            "selected_date": day.isoformat(),
            "week_label": f"{day.isocalendar().week}. nedēļa ({start:%d.%m.} – {start + timedelta(days=6):%d.%m.%Y})",
            "prev_date": (day - timedelta(days=7)).isoformat(),
            "next_date": (day + timedelta(days=7)).isoformat(),
            "booklet": booklet, "booklet_retailers": BOOKLET_RETAILERS,
            "selected_product": None, "has_offers": bool(booklet["offers"]),
            # No sync_status here: booklet navigation must not run unrelated
            # queries (test_north_star_booklet_fast_path). The route fills it in.
            "notice": "", "read_error": False,
        }

    pricing_day = _pricing_day(db, day)

    # Same Python services as JSON/details; no HTTP call to our own API and no browser pricing rules.
    if view == "history":
        catalogue, total_count = list_price_history_series(
            db, as_of=day, query=query, retailer=retailer, sort=sort, offset=offset,
        )
        data_status = None
    elif view == "deals" and ingredient_id:
        picker_rows = _ingredient_picker_rows(
            db, pricing_day, ingredient_id, retailer=retailer, query=query, sort=sort)
        total_count = len(picker_rows)
        catalogue = picker_rows[offset:offset + 60]
        data_status = None
    else:
        current = _current_deals_for_html(
            db, day, query=query, retailer=retailer, sort=sort, offset=offset
        )
        catalogue, total_count = current.deals, current.available_count
        data_status = build_current_deals_status(db, current, day, retailer=retailer, query=query)
    bindings = state.get("ingredient_offers", {})
    references = set(bindings.values()) | set(state["favorites"]) | {item["product_id"] for item in state["shopping"] if item["product_id"]}
    originals = {str(row.id): row for row in db.scalars(select(OfferCandidateRecord).where(OfferCandidateRecord.id.in_([UUID(key) for key in references])))} if references else {}
    latest = {key: latest_series(db, row, day) for key, row in originals.items()}
    favorite_latest = {str(latest[key].id): key for key in state["favorites"] if key in latest}
    offers = [quote_for(row, favorite_id=favorite_latest.get(str(getattr(row, "offer_candidate_id", None) or row.id)))
              for row in catalogue]
    if view == "history":
        for offer, row in zip(offers, catalogue):
            offer.update(history_observation_fields(row))
    favorites = [quote_for(latest[key], favorite_id=key) for key in state["favorites"] if key in latest]
    # Explicit household choices only; independent of the first catalogue page.
    personal = {}
    choices = [(item["product_id"], "Tavā sarakstā", 0) for item in state["shopping"]
               if item["product_id"] and not item["checked"] and not item.get("meal_week")]
    choices += [(key, "Saglabāts favorītos", 1) for key in state["favorites"]]
    choices += [(key, "Izvēlēts receptēm", 2) for key in bindings.values()]
    for reference, reason, priority in choices:
        row = latest.get(reference)
        if row is None:
            continue
        quote = quote_for(row, favorite_id=favorite_latest.get(str(row.id)))
        if not quote["is_current"]:
            continue
        entry = personal.setdefault(quote["id"], {**quote, "reasons": [], "priority": priority})
        if reason not in entry["reasons"]:
            entry["reasons"].append(reason)
        entry["priority"] = min(entry["priority"], priority)
    personal_offers = sorted(personal.values(), key=lambda row: (row["priority"], row["name"].casefold(), row["id"]))
    preferred = state.get("preferred_retailers", [key for key, _ in STORES])
    excluded_branches = set(state.get("excluded_branches", []))
    branch_options = {}
    for key in excluded_branches:
        chain, store_id = key.split(":", 1)
        branch_options[key] = {"chain": chain, "store_id": store_id, "name": dict(STORES).get(chain, chain), "enabled": False}
    basket_lines = []
    shopping_rows, total, unknown = [], D(0), 0
    buckets = {key: {"id": key, "name": name, "total": D(0), "coverage": 0} for key, name in STORES}
    required = sum(not item["checked"] for item in state["shopping"])
    intelligence = {}
    alternatives = _family_alternatives(db, state, day)

    def detail(row):
        key = str(row.id)
        if key not in intelligence:
            intelligence[key] = build_offer_price_intelligence(db, row.id, as_of=day)
        return intelligence[key]

    for item in state["shopping"]:
        row = latest.get(bindings.get(item.get("ingredient_id")) if item.get("meal_week") else item["product_id"])
        quote = quote_for(row) if row else None
        amount = quote["pack_price"] if quote else None
        quantity = item["quantity"]
        measured = requirement_price(row, item["amount"], item["unit"], amount, item.get("ingredient_id")) if row and item.get("meal_week") else None
        if item.get("meal_week"):
            quantity = measured["packs"] if measured else 1
            amount = amount if measured else None
        status_label = None
        if item.get("product_id") and not item.get("meal_week"):
            if row is None:
                status_label = "Piedāvājums vairs nav pieejams"
            elif not quote["is_current"] and row.valid_until is not None and row.valid_until < day:
                status_label = f"Akcija beigās {row.valid_until.strftime('%d.%m.')}"
            elif not quote["is_current"] and row.valid_from is not None and row.valid_from > day:
                status_label = f"Akcija no {row.valid_from.strftime('%d.%m.')}"
        shopping_rows.append({**item, "offer_id": quote["id"] if quote else None, "offer_name": quote["name"] if quote else None, "purchase_note": f"{quantity} iepak. · {quote['name']} ({quote['package']})" if measured else "", "package": quantity_label(item["amount"], item["unit"]) if item.get("meal_week") else quote["package"] if quote else "Brīvs ieraksts",
                              "retailer": quote["retailer"] if quote else "Cena nav zināma", "conditional_price_used": bool(quote and quote["conditional_price_used"]),
                              "price_label": money(amount * quantity) if amount is not None else "—", "status_label": status_label, "alternative_label": alternatives.get(item["item_id"])})
        if item["checked"]:
            continue
        if amount is None:
            unknown += 1
        else:
            total += amount * quantity
        basket_line = {"item_id": item["item_id"], "name": item["name"], "prices": {}, "details": {}}
        basket_lines.append(basket_line)
        if row and amount is not None:
            comparisons = detail(row).offers
            by_store = {}
            # Selected source price remains useful even without a cross-store link.
            candidates = [(row.source_chain, row.source_store_external_id, amount * quantity, f"{quantity} × {row.package_text_raw}" + (" · apstiprināta nosacītā cena" if quote["conditional_price_used"] else ""), str(row.id))]
            for compared in comparisons:
                compared_row = db.get(OfferCandidateRecord, compared.offer_candidate_id)
                compared_quote = quote_for(compared_row)
                if compared_quote["pack_price"] is None:
                    continue
                if not item.get("meal_week") and compared_row.package_text_raw != row.package_text_raw:
                    continue
                line_price = compared_quote["pack_price"] * quantity
                compared_quantity = quantity
                if item.get("meal_week"):
                    measured_comparison = requirement_price(compared_row, item["amount"], item["unit"], compared_quote["pack_price"], item.get("ingredient_id"))
                    if measured_comparison is None:
                        continue
                    line_price = measured_comparison["purchase_cost"]
                    compared_quantity = measured_comparison["packs"]
                candidates.append((compared.source_chain, compared.source_store_external_id, line_price, f"{compared_quantity} × {compared_row.package_text_raw}" + (" · apstiprināta nosacītā cena" if compared_quote["conditional_price_used"] else ""), str(compared.offer_candidate_id)))
            for chain, store_id, price, note, offer_id in candidates:
                key = (chain, store_id)
                if key not in by_store or price < by_store[key]["price"]:
                    by_store[key] = {"price": price, "purchase_note": note, "offer_id": offer_id}
            # Do not blend branches of a chain into an imaginary single-store basket.
            for (chain, store_id), option in by_store.items():
                price = option["price"]
                if not store_id:
                    continue
                key = f"{chain}:{store_id}"
                branch_options[key] = {"chain": chain, "store_id": store_id, "name": dict(STORES).get(chain, chain), "enabled": key not in excluded_branches}
                if chain not in preferred or key in excluded_branches:
                    continue
                bucket = buckets.setdefault(key, {"id": chain, "name": dict(STORES).get(chain, chain), "store_id": store_id,
                                                   "total": D(0), "coverage": 0})
                basket_line["prices"][key] = price
                basket_line["details"][key] = option
                bucket["total"] += price
                bucket["coverage"] += 1
    ranked = [value for key, value in buckets.items() if ":" in key]
    for bucket in ranked:
        bucket.update(required=required, complete=bool(required) and bucket["coverage"] == required,
                      total_label=money(bucket["total"]), savings_label="—", short="")
    ranked.sort(key=lambda s: (not s["complete"], -s["coverage"], s["total"]))
    best_single = next((s for s in ranked if s["complete"]), None)
    pair, pair_status = best_two_store_plan(basket_lines, buckets, best_single["total"] if best_single else None)
    if pair:
        pair.update(total_label=money(pair["total"]), savings_label=money(pair["savings"]))
        for line in pair["lines"]:
            line["price_label"] = money(line["price"])
            line["store"] = buckets[line["store_key"]]
    selected = None
    if product:
        try:
            selected_row = db.get(OfferCandidateRecord, UUID(product))
        except (ValueError, TypeError):
            selected_row = None
        if selected_row and view == "history":
            observed = selected_row.collected_at
            observed = observed.replace(tzinfo=timezone.utc) if observed.tzinfo is None else observed
            if observed >= history_cutoff(day):
                selected_row = None
        if selected_row:
            data = detail(selected_row)
            comparison_quotes = [
                quote_for(db.get(OfferCandidateRecord, o.offer_candidate_id))
                for o in data.offers
            ]
            # If the product belongs to a comparison family, the
            # detail shows the whole family group under the product,
            # not only the offers of its own canonical product.
            from app.comparison_models import (
                ComparisonFamily,
                ComparisonFamilyMember,
            )
            from app.comparison_service import get_family_comparison
            from app.models import OfferProductLink

            link = db.scalars(
                select(OfferProductLink).where(
                    OfferProductLink.offer_candidate_id == selected_row.id
                )
            ).first()
            if link is not None:
                member = db.scalars(
                    select(ComparisonFamilyMember).where(
                        ComparisonFamilyMember.canonical_product_id
                        == link.canonical_product_id,
                        ComparisonFamilyMember.review_status == "accepted",
                    )
                ).first()
                if member is not None:
                    family_row = db.get(
                        ComparisonFamily, member.comparison_family_id
                    )
                    family_view = (
                        get_family_comparison(db, family_row.family_key, day)
                        if family_row is not None
                        else None
                    )
                    if family_view is not None:
                        have = {o.offer_candidate_id for o in data.offers}
                        have.add(selected_row.id)
                        for fam_offer in family_view.offers:
                            if fam_offer.offer_candidate_id in have:
                                continue
                            fam_row = db.get(
                                OfferCandidateRecord, fam_offer.offer_candidate_id
                            )
                            if fam_row is not None:
                                comparison_quotes.append(quote_for(fam_row))
            selected = {**quote_for(selected_row, favorite_id=favorite_latest.get(str(selected_row.id))),
                        **history_observation_fields(selected_row),
                        "comparison": comparison_quotes,
                        "comparison_status": data.comparison_status, "history": history_view(data)}
    history_product = next((latest[key] for key in state["favorites"] if key in latest), None) if view == "overview" else None
    overview_history = history_view(detail(history_product)) if history_product else None
    start = day - timedelta(days=day.weekday())
    meals = meal_context(state, day)
    # Recipe quotes are priced as of pricing_day (the selected day, or
    # the most recent day with offers) so a gap day does not blank the
    # prices of rows that were valid on the data day.
    def recipe_quote_for(row):
        return offer_view(row, pricing_day, eligibility=state.get("price_eligibility", {}))

    ingredient_quotes = {}
    for key, reference in bindings.items():
        row = latest.get(reference)
        if row:
            ingredient_quotes[key] = (row, recipe_quote_for(row))
    auto_bound = set()
    for key, row_id in _auto_ingredient_choices(db, pricing_day).items():
        if key in ingredient_quotes:
            continue
        row = db.get(OfferCandidateRecord, UUID(row_id))
        if row is not None:
            ingredient_quotes[key] = (row, recipe_quote_for(row))
            auto_bound.add(key)
    for recipe in meals["recipes"] + [d["recipe"] for d in meals["planner"] if d["recipe"]]:
        used, purchase, covered = D(0), D(0), 0
        conditional_used = False
        for ingredient in recipe["ingredients"]:
            selection = ingredient_quotes.get(ingredient["id"])
            price = requirement_price(selection[0], ingredient["amount"], ingredient["unit"], selection[1]["pack_price"], ingredient["id"]) if selection else None
            ingredient.update(product_name=selection[1]["name"] if selection else None,
                              auto_bound=ingredient["id"] in auto_bound,
                              price_label=money(price["used_cost"]) if price else "—")
            if price:
                covered += 1
                conditional_used = conditional_used or selection[1]["conditional_price_used"]
                used += price["used_cost"]
                purchase += price["purchase_cost"]
        complete = covered == len(recipe["ingredients"])
        recipe.update(cost_label=money(used / recipe["servings"]) if complete else "—",
                      purchase_label=money(purchase) if complete else "—", known_cost_label=money(used) if covered else "—",
                      price_coverage=f"{covered}/{len(recipe['ingredients'])}", price_complete=complete, conditional_price_used=conditional_used,
                      pricing_note=(f"Aprēķins pēc {pricing_day:%d.%m.%Y} datiem — izvēlētajai dienai piedāvājumu nav."
                                    if pricing_day != day else "Aprēķins izvēlētajā datumā."))
        recipe["_covered"] = covered
        recipe["_used"] = used
    # Deterministic weekly suggestions (#34): rank the catalogue by
    # trusted price coverage, then by known cost per portion. A recipe
    # with no trusted price at all is never suggested, and the label
    # states the coverage it rests on - no hidden assumptions.
    ranked_recipes = sorted(
        (r for r in meals["recipes"] if r["_covered"]),
        key=lambda r: (
            -(r["_covered"] / len(r["ingredients"])),
            r["_used"] / r["servings"],
            r["name"].casefold(),
        ),
    )
    for recipe in ranked_recipes[:2]:
        recipe["suggested"] = True
        recipe["suggestion_label"] = (
            f"Ieteikums šonedēļ · cenas zināmas "
            f"{recipe['_covered']}/{len(recipe['ingredients'])} sastāvdaļām"
        )
    for recipe in meals["recipes"] + [d["recipe"] for d in meals["planner"] if d["recipe"]]:
        recipe.pop("_covered", None)
        recipe.pop("_used", None)
    booklet = None
    if view == "booklets":
        booklet = _booklet_page_context(
            db, day, booklet_page, booklet_retailer, quote_for, favorite_latest
        )
    return {**meals, "ingredient_choices": list(INGREDIENTS.values()), "demo": False, "base_path": "/ui/home", "view": view, "state_version": version,
            "selected_date": day.isoformat(), "pricing_day_label": f"{pricing_day:%d.%m.%Y}" if pricing_day != day else None, "week_label": f"{day.isocalendar().week}. nedēļa ({start:%d.%m.} – {start + timedelta(days=6):%d.%m.%Y})",
            "prev_date": (day - timedelta(days=7)).isoformat(), "next_date": (day + timedelta(days=7)).isoformat(),
            "booklet": booklet, "booklet_retailers": BOOKLET_RETAILERS, "settings": state["settings"], "personal_offers": personal_offers, "offers": offers, "favorites": favorites, "retailers": [{"id": key, "name": name} for key, name in STORES],
            "shopping": {"rows": shopping_rows, "count": len(shopping_rows), "checked_count": sum(item["checked"] for item in shopping_rows),
                         "total_label": money(None if required and unknown == required else total), "unknown_count": unknown, "required": required},
            "ranked_stores": ranked, "best_store": best_single, "two_store_plan": pair, "pair_status": pair_status, "preferred_retailers": preferred, "branch_options": [branch_options[key] for key in sorted(branch_options)],
            "binding_choices": [item for item in shopping_rows if not item["checked"] and not item.get("meal_week")], "selected_product": selected, "overview_history": overview_history, "history_product_id": str(history_product.id) if history_product else None, "has_offers": bool(total_count), "available_count": total_count,
            "family_comparisons": _family_comparison_rows(db, day) if view == "overview" else [],
            "weekly_overview": _weekly_overview_rows(db, day) if view == "overview" else [],
            "data_status": data_status,
            "sync_status": build_sync_status(db),
            "query": query, "retailer": retailer, "sort": sort, "offset": offset, "next_offset": offset + 60 if offset + 60 < total_count else None,
            "previous_offset": max(0, offset - 60) if offset else None, "total_count": total_count,
            "notice": "", "read_error": False}
