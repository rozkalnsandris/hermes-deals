"""Project existing offer services into the north-star UI. No demo imports/data."""
import logging
import re
import unicodedata
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from urllib.parse import urlsplit
from uuid import UUID
from time import monotonic
from typing import NamedTuple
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
from app.netto_booklets import build_netto_booklet, next_netto_booklet_start
from app.aldi_booklets import build_aldi_nord_booklet
from app.edeka_booklets import build_edeka_booklet
from app.edeka_verified_booklets import (
    read_verified_edeka_booklet, verified_edeka_booklet_window,
)
from app.kaufland_verified_booklets import (
    read_verified_kaufland_booklet, verified_kaufland_booklet_window,
)
from app.kaufland_booklets import build_kaufland_booklet
from app.aldi_verified_booklets import (
    read_verified_aldi_booklet, verified_aldi_booklet_window,
)
from app.lidl_booklets import build_lidl_booklet
from app.lidl_verified_booklets import (
    read_verified_lidl_booklet, verified_lidl_booklet_window,
)
from app.price_intelligence import (
    build_offer_price_intelligence, summarize_price_history, _series_predicate,
    history_cutoff, list_price_history_series, observed_price,
    prior_window_minimum,
)
from app.price_history_archive import berlin_day

logger = logging.getLogger(__name__)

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


def _payload_uvp_value(source_chain, payload):
    """The strike value ALDI's own payload labels "UVP", if present.

    Rows collected before the parser fix carry that value in
    ``regular_price_eur``; the payload label is the source of truth, so
    the read path can recognise the stored regular price as the UVP
    reference it actually is (see _labelled_uvp in the ALDI parser).
    """
    if source_chain != "aldi_nord":
        return None
    payload = payload or {}
    strikes = []
    current = payload.get("currentPrice")
    if isinstance(current, dict):
        strikes.append(current.get("strikePrice"))
    promos = payload.get("promotionPrices")
    if isinstance(promos, list):
        strikes.extend(
            promo.get("strikePrice")
            for promo in promos
            if isinstance(promo, dict)
        )
    for strike in strikes:
        if not isinstance(strike, dict):
            continue
        label = strike.get("strikePriceLabel")
        if not (isinstance(label, str) and label.strip().casefold() == "uvp"):
            continue
        for key in ("strikePriceValue", "priceValue", "value"):
            value = strike.get(key)
            if value is None or isinstance(value, bool):
                continue
            try:
                return D(str(value))
            except (InvalidOperation, ValueError, TypeError):
                continue
    return None


def _aldi_payload_uvp_value(row):
    # Catalogue projections (CurrentDealOut) carry no payload; the
    # demotion then simply does not apply on that surface.
    return _payload_uvp_value(
        row.source_chain, getattr(row, "raw_payload", None))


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
    uvp_reference = None
    if (getattr(row, "reference_price_kind", None) == "uvp"
            and getattr(row, "reference_price_eur", None) is not None):
        uvp_reference = row.reference_price_eur
    elif regular is not None and _aldi_payload_uvp_value(row) == regular:
        # Stored before the parser fix: ALDI's strike sits in
        # regular_price_eur, but ALDI's own payload labels it "UVP".
        # Treat it as the labelled reference it is — display-only,
        # never savings/discount math.
        uvp_reference, regular = regular, None
    reference_label = money(regular) if regular else None
    if (reference_label is None and uvp_reference is not None
            and amount is not None and uvp_reference > amount):
        # Labelled UVP reference: displayed struck-through like the source
        # card, but never used for savings/discount math (that stays
        # regular-price based).
        reference_label = f"UVP {money(uvp_reference)}"
    savings = regular - amount if regular is not None and amount is not None and regular > amount and not conditions else None
    # A source-printed discount % (today only Lidl stores one, from its
    # flyer text) is source data: it may be shown labelled as such, but
    # it is never a price we computed and never implies a € savings.
    source_discount = None
    if savings is None and getattr(row, "discount_percent", None):
        source_discount = int(row.discount_percent)
    row_id = getattr(row, "offer_candidate_id", None) or row.id
    return {"is_current": bool((base_current or app_current) and amount is not None), "id": str(row_id), "name": row.product_name_raw, "package": _package_label(row),
            "category": "food", "emoji": "📦", "image_url": safe_url(row.source_image_url), "source_url": safe_url(row.source_url),
            "retailer_id": row.source_chain, "retailer": dict(STORES).get(row.source_chain, row.source_chain),
            "store_name": row.source_store_name, "store_id": row.source_store_external_id,
            "price_label": money(amount) + (f"/{row.unit_label}" if not fixed and row.unit_label and amount is not None else ""),
            "reference_label": reference_label,
            "savings_label": money(savings), "discount": int(savings / regular * 100) if savings else None,
            "savings": savings, "source_discount": source_discount,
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
    rows = sorted((r for r in details.observations if r.comparison_price_eur is not None), key=lambda r: local_stamp(r.collected_at))
    observed_maximum = max((r.comparison_price_eur for r in rows), default=D(1))
    maximum = max(observed_maximum * D("1.15"), D(1))
    first = local_stamp(rows[0].collected_at) if rows else None
    span = max(1, (local_stamp(rows[-1].collected_at) - first).total_seconds()) if rows else 1
    observations, points = [], []
    for row in rows:
        x = (local_stamp(row.collected_at) - first).total_seconds() / span * 600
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


PRICE_PANEL_COLORS = ("#34b34c", "#e8b724", "#5aa9e6")
PRICE_PANEL_WEEKS = 5
PRICE_PANEL_MAX_SERIES = 3
PRICE_PANEL_MIN_OBSERVATION_DAYS = 2


def _price_panel_delta_label(first_price, last_price, first_day):
    delta = last_price - first_price
    sign = "+" if delta > 0 else "\u2212" if delta < 0 else ""
    return f"{sign}{money(abs(delta))} pret {first_day:%d.%m.}"


def overview_price_panel(favorite_keys, latest, detail_for, day):
    """#1315: the overview "Cenu att\u012bst\u012bba" panel \u2014 up to three
    favourite price series from the archived observations (#1305).

    One point per ISO week (the week's last observation) across the
    five weeks ending at ``day``; gaps stay gaps (segments only join
    neighbouring weeks, no smoothing). The delta compares the last
    priced observation in the window with the first one and names
    its date. A favourite with fewer than two priced observation
    days in the window is listed as an honest note instead of being
    drawn as a one-point "line".
    """
    last_monday = day - timedelta(days=day.weekday())
    first_monday = last_monday - timedelta(weeks=PRICE_PANEL_WEEKS - 1)
    store_names = dict(STORES)
    evaluated, notes = [], []
    for index, key in enumerate(favorite_keys):
        row = latest.get(key)
        if row is None:
            # The original offer row is gone; the rest of the UI
            # drops such a favourite silently as well.
            continue
        details = detail_for(row)
        priced = [obs for obs in details.observations
                  if obs.comparison_price_eur is not None]
        name = row.product_name_raw
        if not priced:
            reason = ("Sal\u012bdzin\u0101mas cenas b\u0101ze nav zin\u0101ma \u2014 l\u012bniju nevar uzz\u012bm\u0113t"
                      if details.observations else
                      "Uz izv\u0113l\u0113to datumu nov\u0113rojumu v\u0113l nav")
            notes.append({"index": index, "name": name, "reason": reason})
            continue
        # Stamps can arrive mixed naive/aware (sqlite test DBs);
        # compare Berlin instants, as in summarize_price_history.
        window = []
        for obs in priced:
            value = obs.collected_at
            aware = value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value
            stamp = aware.astimezone(ZoneInfo("Europe/Berlin"))
            if first_monday <= stamp.date() <= day:
                window.append((obs, stamp))
        if not window:
            notes.append({"index": index, "name": name,
                          "reason": "P\u0113d\u0113j\u0101s 5 ned\u0113\u013c\u0101s cenu nov\u0113rojumu nav"})
            continue
        observation_days = {stamp.date() for _, stamp in window}
        if len(observation_days) < PRICE_PANEL_MIN_OBSERVATION_DAYS:
            notes.append({"index": index, "name": name,
                          "reason": "Tikai viena nov\u0113rojumu diena p\u0113d\u0113j\u0101s 5 ned\u0113\u013c\u0101s \u2014 l\u012bniju v\u0113l nevar uzz\u012bm\u0113t"})
            continue
        by_slot = {}
        for obs, stamp in window:
            slot = (stamp.date() - first_monday).days // 7
            if slot not in by_slot or stamp > by_slot[slot][1]:
                by_slot[slot] = (obs, stamp)
        ordered = sorted(window, key=lambda pair: pair[1])
        evaluated.append({"index": index, "row": row, "name": name,
                          "store_label": store_names.get(row.source_chain, row.source_chain),
                          "package": row.package_text_raw,
                          "by_slot": {slot: pair[0] for slot, pair in by_slot.items()},
                          "slots": sorted(by_slot), "window": [obs for obs, _ in window],
                          "day_count": len(observation_days),
                          "first": ordered[0][0], "last": ordered[-1][0]})
    evaluated.sort(key=lambda item: (-len(item["slots"]), -item["day_count"], item["index"]))
    drawn = evaluated[:PRICE_PANEL_MAX_SERIES]
    for item in evaluated[PRICE_PANEL_MAX_SERIES:]:
        notes.append({"index": item["index"], "name": item["name"],
                      "reason": "Panel\u012b r\u0101da l\u012bdz 3 l\u012bnij\u0101m"})
    notes = [{"name": note["name"], "reason": note["reason"]}
             for note in sorted(notes, key=lambda note: note["index"])]
    series = []
    observed_maximum = None
    if drawn:
        observed_maximum = max(obs.comparison_price_eur
                               for item in drawn for obs in item["window"])
        scale = max(observed_maximum * D("1.15"), D(1))
        for rank, item in enumerate(drawn):
            coords = {}
            for slot in item["slots"]:
                price = item["by_slot"][slot].comparison_price_eur
                coords[slot] = f"{slot * 150:.1f},{160 - float(price / scale) * 140:.1f}"
            segments, run = [], [item["slots"][0]]
            for previous, current in zip(item["slots"], item["slots"][1:]):
                if current == previous + 1:
                    run.append(current)
                else:
                    if len(run) > 1:
                        segments.append(" ".join(coords[slot] for slot in run))
                    run = [current]
            if len(run) > 1:
                segments.append(" ".join(coords[slot] for slot in run))
            series.append({
                "name": item["name"], "color": PRICE_PANEL_COLORS[rank],
                "points": " ".join(coords[slot] for slot in item["slots"]),
                "segments": segments,
                "price_label": money(item["last"].comparison_price_eur),
                "delta_label": _price_panel_delta_label(
                    item["first"].comparison_price_eur,
                    item["last"].comparison_price_eur,
                    berlin_day(item["first"].collected_at)),
                "store_label": item["store_label"], "package": item["package"],
                "product_id": str(item["row"].id)})
    chart_data = {"series": series,
                  "labels": [f"{first_monday:%d.%m.%Y}", f"{day:%d.%m.%Y}"] if series else [],
                  "max_label": money(observed_maximum) if observed_maximum is not None else "0 \u20ac",
                  "min_label": "0 \u20ac", "basis": None, "truncated": False, "summary": None}
    return {"series": series, "chart": chart_data, "notes": notes,
            "has_favorites": bool(favorite_keys)}


# Weekly editions run Monday-Saturday for most retailers, so the Sunday
# before a new edition is a gap day: no edition covers it, yet the next
# edition is already installed. The booklet view resolves such a day to the
# next edition's own start day and lets the reader validate against that
# day; the booklet keeps its own validity label — dates are never stretched
# to the requested day. Only a near next edition (within a week) qualifies;
# a day with no installed edition at all stays honestly unavailable.
_NEXT_BOOKLET_HORIZON_DAYS = 7


def _next_verified_day(window, day):
    """Edition start day to retry with for a gap day, or None."""
    if window is None:
        return None
    start, _end = window
    if day < start and (start - day).days <= _NEXT_BOOKLET_HORIZON_DAYS:
        return start
    return None


def _next_window_start(windows, day):
    """Earliest edition start after a gap day within the horizon, or None.

    For a registry holding several publications (ALDI), the first window
    that starts after the day and within a week names the next edition.
    """
    if not windows:
        return None
    for start, _end in windows:
        if day < start and (start - day).days <= _NEXT_BOOKLET_HORIZON_DAYS:
            return start
    return None


def _booklet_page_context(db, day, page, retailer, quote_for, favorite_latest):
    names = dict(BOOKLET_RETAILERS)
    if retailer not in names:
        raise ValueError("Unsupported booklet retailer")
    if retailer == "netto":
        booklet = build_netto_booklet(db, day, page)
        if booklet.get("state") in {"empty", "unavailable"}:
            next_day = next_netto_booklet_start(
                db, day, horizon_days=_NEXT_BOOKLET_HORIZON_DAYS)
            if next_day is not None:
                booklet = build_netto_booklet(db, next_day, page)
    elif retailer == "lidl":
        verified = read_verified_lidl_booklet(day, page=page)
        if verified is None:
            next_day = _next_verified_day(verified_lidl_booklet_window(), day)
            if next_day is not None:
                verified = read_verified_lidl_booklet(next_day, page=page)
        booklet = verified if verified is not None else build_lidl_booklet(db, day, page)
    elif retailer == "aldi_nord":
        # A promoted SHA-registered publication takes precedence over the
        # undated official catalogue; missing registration preserves fallback.
        verified = read_verified_aldi_booklet(day, page=page)
        if verified is None:
            next_day = _next_window_start(verified_aldi_booklet_window(), day)
            if next_day is not None:
                verified = read_verified_aldi_booklet(next_day, page=page)
        booklet = verified if verified is not None else build_aldi_nord_booklet(day)
    elif retailer == "edeka":
        verified = read_verified_edeka_booklet(day, page=page)
        if verified is None:
            next_day = _next_verified_day(verified_edeka_booklet_window(), day)
            if next_day is not None:
                verified = read_verified_edeka_booklet(next_day, page=page)
        booklet = verified if verified is not None else build_edeka_booklet(day)
    elif retailer == "kaufland":
        verified = read_verified_kaufland_booklet(day, page=page)
        if verified is None:
            next_day = _next_verified_day(verified_kaufland_booklet_window(), day)
            if next_day is not None:
                verified = read_verified_kaufland_booklet(next_day, page=page)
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
_FAMILY_VIEWS_CACHE: dict = {}
_FAMILY_PANEL_TTL_SECONDS = 120.0


def _clear_family_panel_cache() -> None:
    _FAMILY_PANEL_CACHE.clear()
    _FAMILY_VIEWS_CACHE.clear()


def _family_views(db, day):
    """Family comparison views shared by the comparison panel and
    the store scores (#1311), cached per day with the panel rows:
    one family walk feeds both, so the overview never pays for it
    twice."""
    cached = _FAMILY_VIEWS_CACHE.get(day)
    if cached is not None and monotonic() - cached[0] < (
        _FAMILY_PANEL_TTL_SECONDS
    ):
        return cached[1]
    views = list_family_comparisons(db, day)
    _FAMILY_VIEWS_CACHE[day] = (monotonic(), views)
    return views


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
    views = _family_views(db, day)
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



# --- Store scores (#1311) -------------------------------------------------
# Formula R (owner decision 2026-12-25 on issue #1311): the points of
# a chain come only from comparison families — the one signal measured
# identically for every chain. Euro savings against regular prices
# are structurally skewed by per-source reference coverage (research
# on #1311: Kaufland 733,82 EUR vs Lidl/EDEKA 0 EUR on the same day,
# driven by catalogue size, not offer quality), so savings stay a
# card fact and never enter the points.
_SCORE_MIN_COMPARABLE_FAMILIES = 5
_SCORE_MIN_CHAIN_FAMILIES = 3


def family_score_data(views):
    """Aggregate formula-R inputs from family comparison views.

    Returns (comparable_total, stats) with stats mapping a chain to
    {"presence", "wins", "relative"} over comparable families. A
    family is comparable when its comparison is available and at
    least two chains hold a compatible priced offer in it; the price
    of a chain in a family is its cheapest compatible offer unit
    price, normalized. The lowest price wins — a tie wins for every
    tied chain — and the relative price is (highest - chain) /
    (highest - lowest), or 1 when every present chain prices
    identically.
    """
    comparable_total = 0
    stats: dict[str, dict] = {}
    for view in views:
        result = view.result
        if not result.comparison_available:
            continue
        per_chain: dict[str, Decimal] = {}
        for offer in result.offers:
            if not (
                offer.pricing_ready
                and offer.family_membership_accepted
                and offer.canonical_product_id is not None
                and offer.normalized_unit_price_eur is not None
                and offer.normalized_display_unit is not None
            ):
                continue
            price = offer.normalized_unit_price_eur
            if (
                offer.source_chain not in per_chain
                or price < per_chain[offer.source_chain]
            ):
                per_chain[offer.source_chain] = price
        if len(per_chain) < 2:
            continue
        comparable_total += 1
        lowest = min(per_chain.values())
        highest = max(per_chain.values())
        spread = highest - lowest
        for chain, price in per_chain.items():
            entry = stats.setdefault(
                chain, {"presence": 0, "wins": 0, "relative_sum": D(0)})
            entry["presence"] += 1
            if price == lowest:
                entry["wins"] += 1
            entry["relative_sum"] += (
                (highest - price) / spread if spread > 0 else D(1))
    for entry in stats.values():
        entry["relative"] = entry["relative_sum"] / entry["presence"]
        del entry["relative_sum"]
    return comparable_total, stats


def formula_r_points(wins, comparable_total, relative):
    """60 * win share of all comparable families + 40 * mean relative
    price, rounded half-up — the displayed integer is also the value
    score ties are judged by."""
    raw = D(60) * D(wins) / D(comparable_total) + D(40) * relative
    return int(raw.quantize(D("1"), rounding=ROUND_HALF_UP))


def _offers_count_label(count):
    if count % 10 == 1 and count % 100 != 11:
        return f"{count} piedāvājums"
    return f"{count} piedāvājumi"


def _in_offers_label(count):
    if count % 10 == 1 and count % 100 != 11:
        return f"{count} piedāvājumā"
    return f"{count} piedāvājumos"


def _comparable_groups_label(count):
    """Genitive form for 'no N ...' / 'pēc N ...' phrases."""
    if count % 10 == 1 and count % 100 != 11:
        return f"{count} salīdzināmas preču grupas"
    return f"{count} salīdzināmām preču grupām"


def _ideas_label(count):
    """'N idejas no šīs nedēļas piedāvājumiem' with Latvian inflection."""
    if count == 0:
        return "0 ideju no šīs nedēļas piedāvājumiem"
    if count == 1:
        return "1 ideja no šīs nedēļas piedāvājumiem"
    return f"{count} idejas no šīs nedēļas piedāvājumiem"


def store_scores(db, day, *, weekly_rows=None, latest_rows=None):
    """Template-ready store score cards for the overview (#1311).

    Always one card per family chain in STORES order. Points exist
    only when both data thresholds are met (at least 5 comparable
    families overall, the chain present in at least 3 of them);
    every other state is an honest label — no active campaign (from
    the collected offer windows of the chain itself), too few
    comparisons, or the weekly overview stale / missing-data
    states — never a fabricated 0.
    """
    comparable_total, family_stats = family_score_data(
        _family_views(db, day))
    if weekly_rows is None:
        weekly_rows = _weekly_overview_rows(db, day)
    if latest_rows is None:
        latest_rows = _panel_latest_light_rows(db, day)
    week_by_chain = {row["chain"]: row for row in weekly_rows}
    offers_today = {chain: 0 for chain, _name in STORES}
    savings_total = {chain: D(0) for chain, _name in STORES}
    savings_count = {chain: 0 for chain, _name in STORES}
    last_campaign_end: dict[str, date] = {}
    next_campaign_start: dict[str, date] = {}
    # The ALDI UVP demotion is the only savings input that needs a
    # raw payload; fetch payloads for just those candidate rows
    # instead of parsing every row's JSON (#1327).
    payload_by_id = {}
    demotion_ids = [
        row.id for row in latest_rows
        if row.source_chain == "aldi_nord"
        and _savings_possible(row, day)
        and not (
            row.reference_price_kind == "uvp"
            and row.reference_price_eur is not None
        )
    ]
    if demotion_ids:
        payload_by_id = dict(
            db.execute(
                select(
                    OfferCandidateRecord.id,
                    OfferCandidateRecord.raw_payload,
                ).where(OfferCandidateRecord.id.in_(demotion_ids))
            ).all()
        )
    for row in latest_rows:
        chain = row.source_chain
        if chain not in offers_today:
            continue
        if _light_is_current(row, day):
            offers_today[chain] += 1
            savings = _light_savings(row, day, payload_by_id.get(row.id))
            if savings is not None:
                savings_total[chain] += savings
                savings_count[chain] += 1
        if row.valid_until is not None and row.valid_until < day:
            if row.valid_until > last_campaign_end.get(chain, date.min):
                last_campaign_end[chain] = row.valid_until
        if row.valid_from is not None and row.valid_from > day:
            if row.valid_from < next_campaign_start.get(chain, date.max):
                next_campaign_start[chain] = row.valid_from
    cards = []
    scored: list[tuple[str, int]] = []
    for chain, name in STORES:
        stats = family_stats.get(chain)
        presence = stats["presence"] if stats else 0
        points = None
        if (
            stats is not None
            and comparable_total >= _SCORE_MIN_COMPARABLE_FAMILIES
            and presence >= _SCORE_MIN_CHAIN_FAMILIES
        ):
            points = formula_r_points(
                stats["wins"], comparable_total, stats["relative"])
            scored.append((chain, points))
        status_label = None
        if points is None:
            if offers_today[chain] == 0 and presence == 0:
                if chain in next_campaign_start:
                    status_label = (
                        "Nav aktīvas akcijas · nākamā no "
                        f"{next_campaign_start[chain]:%d.%m.}")
                elif chain in last_campaign_end:
                    status_label = (
                        "Nav aktīvas akcijas · pēdējā beidzās "
                        f"{last_campaign_end[chain]:%d.%m.}")
                else:
                    week = week_by_chain.get(chain)
                    status_label = (
                        _WEEK_STATE_LABELS.get(week["state"], "Nav datu")
                        if week else "Nav datu")
            elif comparable_total == 0:
                status_label = (
                    "Nepietiek salīdzinājumu · "
                    "nav salīdzināmu preču grupu")
            else:
                status_label = (
                    f"Nepietiek salīdzinājumu · {presence} no "
                    f"{comparable_total} preču grupām")
        cards.append({
            "id": chain,
            "name": name,
            "points": points,
            "status_label": status_label,
            "wins_label": (
                f"Uzvaras {stats['wins']} no {comparable_total} grupām"
                if points is not None else None),
            "offers_label": (
                _offers_count_label(offers_today[chain])
                if offers_today[chain] else None),
            "savings_label": (
                "Ietaupījums pret parasto cenu "
                f"{_in_offers_label(savings_count[chain])}: "
                f"{money(savings_total[chain])}"
                if savings_count[chain] else None),
            "is_winner": False,
        })
    winner_chain = None
    tie_chains: list[str] = []
    if scored:
        top = max(points for _chain, points in scored)
        leaders = [chain for chain, points in scored if points == top]
        if len(leaders) == 1:
            winner_chain = leaders[0]
        else:
            tie_chains = leaders
    formula_label = (
        "Kā rēķina? Punkti: 60 · uzvaru īpatsvars salīdzināmās "
        "preču grupās + 40 · relatīvā cena"
        + (f" · pēc {_comparable_groups_label(comparable_total)}"
           if comparable_total else "")
        + ". Ietaupījums € punktos netiek skaitīts.")
    return {
        "cards": cards,
        "comparable_total": comparable_total,
        "family_stats": family_stats,
        "winner_chain": winner_chain,
        "tie_chains": tie_chains,
        "formula_label": formula_label,
    }


def _join_names(names):
    if len(names) <= 2:
        return " un ".join(names)
    return ", ".join(names[:-1]) + " un " + names[-1]


def _store_banner(*, required, ranked, scores):
    """Overview store banner state machine (#1311).

    With an open shopping list the banner follows the basket: the
    cheapest full basket wins, and the euro line exists only when at
    least two full baskets can be compared (savings against the
    priciest full basket). With an empty list the banner follows the
    family scores, without any euro claim. When neither basis has
    data, the banner stays neutral instead of crowning a default
    winner.
    """
    names = dict(STORES)
    if required:
        complete = [bucket for bucket in ranked if bucket["complete"]]
        if complete:
            cheapest_total = min(bucket["total"] for bucket in complete)
            priciest_total = max(bucket["total"] for bucket in complete)
            leaders: list[str] = []
            for bucket in complete:
                if (
                    bucket["total"] == cheapest_total
                    and bucket["id"] not in leaders
                ):
                    leaders.append(bucket["id"])
            if len(leaders) > 1:
                return {
                    "title": "Neizšķirts: " + _join_names(
                        [names[chain] for chain in leaders]),
                    "subtitle": (
                        "Pilnais grozs maksā vienādi: "
                        f"{money(cheapest_total)}"),
                    "winner_chain": None,
                }
            winner = leaders[0]
            if len(complete) >= 2:
                subtitle = (
                    "Ietaupījums pret dārgāko variantu: "
                    f"{money(priciest_total - cheapest_total)}")
            else:
                subtitle = "Vienīgais veikals ar pilnu grozu"
            return {
                "title": f"Tavam sarakstam izdevīgāk: {names[winner]}",
                "subtitle": subtitle,
                "winner_chain": winner,
            }
        if ranked:
            best_coverage = max(
                bucket["coverage"] for bucket in ranked)
            leaders = []
            for bucket in ranked:
                if (
                    bucket["coverage"] == best_coverage
                    and bucket["id"] not in leaders
                ):
                    leaders.append(bucket["id"])
            return {
                "title": "Kur iepirkties?",
                "subtitle": (
                    "Pilna groza pagaidām nav nevienā veikalā · "
                    "vislabākais pārklājums: "
                    + _join_names([names[chain] for chain in leaders])
                    + f" ({best_coverage}/{required} produkti)"),
                "winner_chain": None,
            }
        return {
            "title": "Kur iepirkties?",
            "subtitle": (
                "Saraksta precēm cenas pagaidām nav zināmas "
                "nevienā veikalā."),
            "winner_chain": None,
        }
    if scores["winner_chain"] is not None:
        winner = scores["winner_chain"]
        wins = scores["family_stats"][winner]["wins"]
        return {
            "title": f"Šonedēļ izdevīgākais veikals: {names[winner]}",
            "subtitle": (
                f"Lētākais {wins} no "
                f"{_comparable_groups_label(scores['comparable_total'])}"),
            "winner_chain": winner,
        }
    if scores["tie_chains"]:
        return {
            "title": "Neizšķirts: " + _join_names(
                [names[chain] for chain in scores["tie_chains"]]),
            "subtitle": "Vienādi punkti pēc salīdzināmo preču grupu cenām.",
            "winner_chain": None,
        }
    return {
        "title": "Šonedēļ visizdevīgāk: vēl nevar noteikt",
        "subtitle": (
            "Salīdzināmās preču grupas parādīsies, kad tie paši "
            "produkti būs akcijā vismaz divos veikalos."),
        "winner_chain": None,
    }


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


# --- #1312: "Tieši jums izdevīgi piedāvājumi" overview panel ---------
#
# Tier 1 is the household's own choices (personal_offers above, built
# unchanged). Tier 2 fills the panel to six rows with the week's
# biggest honest savings and is labelled as such — it never pretends
# to be a personal choice. Guards, the badge gate and the labels follow
# the decisions recorded on issue #1312 (2026-12-25).

_PANEL_ROW_LIMIT = 6
_PANEL_PER_STORE_CAP = 3
_PANEL_MIN_SAVINGS = D("0.50")
_PANEL_TIER2_REASON = "Lielākais ietaupījums šonedēļ"
_BADGE_GATE_MIN_PRIOR_DAYS = 3

# ALDI categoryIDs are the first guard signal where a payload carries
# more than the generic "Angebote" entry; in current payloads they
# usually do not, so the keyword pass below is what actually guards the
# panel today (research on #1312). Other chains expose no category
# field in their stored payloads, so the same keyword pass — over the
# full product name, brand and description those chains publish — is
# their equivalent signal.
_ALDI_CATEGORY_GUARDS = {
    "alcohol": {"bier", "biere", "wein", "weine", "sekt", "champagner",
                "spirituosen", "alkohol", "alkoholische-getraenke"},
    "nonfood": {"airfryer", "haushalt", "drogerie", "koerperpflege",
                "textilien", "werkzeug", "garten", "elektro",
                "elektrogeraete", "nonfood", "spielwaren"},
}

_ALCOHOL_TERMS = (
    "bier", "sekt", "champagner", "prosecco", "whisky", "whiskey",
    "vodka", "wodka", "ouzo", "grappa", "cognac", "tequila", "bourbon",
    "likör", "liqueur", "schnaps", "heineken",
)
_ALCOHOL_WORDS = {"rum", "gin", "korn"}
_VOL_RE = re.compile(r"\d+(?:[.,]\d+)?\s*%\s*vol\b", re.IGNORECASE)
_NONFOOD_TERMS = (
    "zahnbürste", "zahncreme", "zahnpasta", "waschmittel",
    "weichspüler", "spülmittel", "reiniger", "shampoo", "duschgel",
    "batterie", "akku", "werkzeug", "bohrmaschine", "rasenmäher",
    "handtuch", "socken", "slips", "spielzeug", "lampe", "airfryer",
    "milchaufschäumer", "kaffeemaschine", "wasserkocher",
    "staubsauger", "windeln", "toilettenpapier", "küchenrolle",
    "kopfkissen",
    # ALDI/Lidl non-food private labels.
    "parkside", "silvercrest", "crivit", "livarno", "workzone",
    "ferrex", "gardenline", "esmara", "pepperts", "up2fashion",
)


def _fold_text(value) -> str:
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    return text.casefold()


_ALCOHOL_TERMS_FOLDED = tuple(_fold_text(term) for term in _ALCOHOL_TERMS)
_NONFOOD_TERMS_FOLDED = tuple(_fold_text(term) for term in _NONFOOD_TERMS)


def _panel_exclusion(row):
    """'alcohol' / 'nonfood' when a tier-2 candidate must stay out of
    the grocery panel, else None. Tier 1 (the family's own choices) is
    never filtered by this — it only guards the savings fill."""
    if row.source_chain == "aldi_nord":
        payload = row.raw_payload or {}
        categories = payload.get("categoryIDs")
        if isinstance(categories, list):
            slugs = {
                _fold_text(item).strip()
                for item in categories
                if isinstance(item, str) and item.strip()
            }
            slugs.discard("angebote")
            for kind, guarded in _ALDI_CATEGORY_GUARDS.items():
                if slugs & guarded:
                    return kind
    text = " ".join(
        part for part in (
            row.product_name_raw, row.brand_raw, row.description_raw,
        ) if part
    )
    if _VOL_RE.search(text):
        return "alcohol"
    folded = _fold_text(text)
    # "wein" also hides inside Schwein (pork), Weintrauben (grapes)
    # and Weinessig (wine vinegar) — none of those are alcohol.
    wein_text = (
        folded.replace("schwein", " ").replace("weintraub", " ")
        .replace("weinessig", " ")
    )
    if "wein" in wein_text:
        return "alcohol"
    if any(term in folded for term in _ALCOHOL_TERMS_FOLDED):
        return "alcohol"
    words = set(re.findall(r"[a-z0-9]+", folded))
    if words & _ALCOHOL_WORDS:
        return "alcohol"
    if any(term in folded for term in _NONFOOD_TERMS_FOLDED):
        return "nonfood"
    return None


def _panel_product_key(row):
    return (
        row.source_chain,
        _fold_text(row.brand_raw),
        _fold_text(row.product_name_raw),
    )


def _apply_badge_gate(db, row, quote, stats):
    """§ 11 PAngV gate for one panel row (#1312 decision 3).

    A computed −%/savings badge survives only when the offer's current
    price is not above the series' lowest price of the prior 30 days
    (archive #1305). Too little history (< 3 prior days) keeps the
    badge but is counted, so the gap stays visible in the logs.
    """
    if quote.get("discount") is None:
        quote["badge_gate"] = "not_applicable"
        return quote
    current = observed_price(row)
    if current is None:
        quote["badge_gate"] = "not_applicable"
        return quote
    minimum, prior_days = prior_window_minimum(
        db, row, as_of=berlin_day(row.collected_at))
    if prior_days < _BADGE_GATE_MIN_PRIOR_DAYS:
        quote["badge_gate"] = "insufficient_history"
        stats["insufficient_history"] += 1
    elif minimum is not None and current > minimum:
        quote["discount"] = None
        quote["savings"] = None
        quote["savings_label"] = money(None)
        quote["badge_gate"] = "blocked"
        stats["blocked"] += 1
    else:
        quote["badge_gate"] = "passed"
        stats["passed"] += 1
    return quote


class _LatestRow(NamedTuple):
    """Scalar projection of one offer identity's freshest row.

    The overview's panel and score scans only ever read these
    columns. Loading full ORM rows (raw_payload JSON included) for
    the whole 45-day window — twice per request — cost ~5.7 s of
    the 12 s overview (#1327); consumers that genuinely need full
    rows load them by id for the few surviving candidates.
    """

    id: UUID
    source_chain: str
    source_store_external_id: str | None
    source_offer_id: str
    collected_at: datetime
    valid_from: date | None
    valid_until: date | None
    price_eur: Decimal | None
    regular_price_eur: Decimal | None
    app_price_eur: Decimal | None
    app_valid_from: date | None
    app_valid_until: date | None
    requires_app: bool
    coupon_required: bool
    reference_price_eur: Decimal | None
    reference_price_kind: str | None


def _panel_latest_light_rows(db, day):
    """Freshest fixed-package row per offer identity for the panel
    and store-score scans, as scalar _LatestRow tuples.

    The latest-per-identity pick is a GROUP BY max(collected_at)
    join instead of the DISTINCT ON form (_latest_identity_stmt),
    which SQLite silently ignores. The join may over-fetch rows
    that share another identity's max stamp (the store id is not
    part of the join), so the final pick repeats the exact
    (collected_at, str(id)) stamp comparison in Python — the
    chosen rows are the same ones the old full ORM scan chose.
    """
    start = datetime.combine(
        day - timedelta(days=45), time.min, tzinfo=ZoneInfo("Europe/Berlin"),
    ).astimezone(timezone.utc)
    record = OfferCandidateRecord
    window = (
        record.source_offer_id.is_not(None),
        record.source_offer_id != "",
        or_(
            record.pricing_mode.is_(None),
            record.pricing_mode == "fixed_package",
        ),
        record.collected_at >= start,
        record.collected_at < history_cutoff(day),
    )
    max_stamp = (
        select(
            record.source_chain,
            record.source_store_external_id,
            record.source_offer_id,
            func.max(record.collected_at).label("max_collected_at"),
        )
        .where(*window)
        .group_by(
            record.source_chain,
            record.source_store_external_id,
            record.source_offer_id,
        )
        .subquery()
    )
    stmt = (
        select(
            record.id, record.source_chain,
            record.source_store_external_id, record.source_offer_id,
            record.collected_at, record.valid_from, record.valid_until,
            record.price_eur, record.regular_price_eur,
            record.app_price_eur, record.app_valid_from,
            record.app_valid_until, record.requires_app,
            record.coupon_required, record.reference_price_eur,
            record.reference_price_kind,
        )
        .where(*window)
        .join(
            max_stamp,
            (record.source_chain == max_stamp.c.source_chain)
            & (record.source_offer_id == max_stamp.c.source_offer_id)
            & (record.collected_at == max_stamp.c.max_collected_at),
        )
    )

    def stamp(row):
        value = row.collected_at
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return (value, str(row.id))

    best: dict[tuple, _LatestRow] = {}
    for values in db.execute(stmt):
        row = _LatestRow(*values)
        key = (
            row.source_chain,
            row.source_store_external_id,
            row.source_offer_id,
        )
        current = best.get(key)
        if current is None or stamp(row) > stamp(current):
            best[key] = row
    return list(best.values())


def _light_is_current(row, day):
    """offer_view()["is_current"] for a fixed-package panel row.

    The panel window bound (collected_at < history_cutoff(day))
    already guarantees offer_view's "known" term, and price_eur is
    NOT NULL in the schema, so currency reduces to the base or app
    validity window covering the day (the app window requires an
    app price, exactly as in offer_view).
    """
    return bool(
        valid_window(row.valid_from, row.valid_until, day)
        or (
            row.app_price_eur is not None
            and valid_window(row.app_valid_from, row.app_valid_until, day)
        )
    )


def _savings_possible(row, day):
    """True when offer_view could return a savings for this row:
    base-current, condition-free, and a regular price above the
    price. The ALDI payload UVP demotion is deliberately not part
    of this test — it can only remove a savings, never create one.
    """
    return bool(
        valid_window(row.valid_from, row.valid_until, day)
        and not row.requires_app
        and not row.coupon_required
        and row.regular_price_eur is not None
        and row.price_eur is not None
        and row.regular_price_eur > row.price_eur
    )


def _light_savings(row, day, payload):
    """offer_view()["savings"] for a fixed-package panel row, or
    None, computed from scalars plus the row's raw payload (only
    the ALDI UVP demotion needs the payload). Mirrors offer_view's
    reference-price logic exactly, including the labelled-UVP
    branch where the regular price stays in the math.
    """
    if not _savings_possible(row, day):
        return None
    regular = row.regular_price_eur
    labelled_uvp = (
        row.reference_price_kind == "uvp"
        and row.reference_price_eur is not None
    )
    if not labelled_uvp and _payload_uvp_value(
        row.source_chain, payload
    ) == regular:
        return None
    return regular - row.price_eur


def _panel_deals(db, day, personal_offers, rows_by_id, quote_for,
                 favorite_latest, latest_rows=None):
    """Overview panel rows (#1312): tier 1 personal choices first,
    then a guarded savings fill up to six rows."""
    stats = {"passed": 0, "insufficient_history": 0, "blocked": 0}
    panel = []
    seen_ids = set()
    seen_products = set()
    for quote in personal_offers[:_PANEL_ROW_LIMIT]:
        entry = {**quote}
        row = rows_by_id.get(entry["id"])
        if row is not None:
            # Rebuild the quote from the ORM row: the catalogue
            # projection carries neither the payload (ALDI UVP
            # demotion) nor the reference fields the gate and the
            # honest labels need.
            rebuilt = quote_for(
                row, favorite_id=favorite_latest.get(entry["id"]))
            rebuilt["reasons"] = entry["reasons"]
            rebuilt["priority"] = entry["priority"]
            entry = rebuilt
            _apply_badge_gate(db, row, entry, stats)
            seen_ids.add(entry["id"])
            seen_products.add(_panel_product_key(row))
        panel.append(entry)
    slots = _PANEL_ROW_LIMIT - len(panel)
    if slots > 0:
        if latest_rows is None:
            latest_rows = _panel_latest_light_rows(db, day)
        # Tier 2 only ever keeps rows whose quote carries a savings,
        # so full ORM rows are loaded for just the scalar superset
        # that could produce one (#1327); every other latest row is
        # settled by the same checks offer_view would apply.
        candidate_ids = {
            row.id for row in latest_rows
            if str(row.id) not in seen_ids and _savings_possible(row, day)
        }
        orm_rows = {}
        if candidate_ids:
            orm_rows = {
                row.id: row
                for row in db.scalars(
                    select(OfferCandidateRecord).where(
                        OfferCandidateRecord.id.in_(candidate_ids)
                    )
                )
            }
        candidates = []
        for light in latest_rows:
            row = orm_rows.get(light.id)
            if row is None:
                continue
            if _panel_exclusion(row) is not None:
                continue
            quote = quote_for(
                row, favorite_id=favorite_latest.get(str(row.id)))
            savings = quote.get("savings")
            if not quote["is_current"] or savings is None:
                continue
            if savings < _PANEL_MIN_SAVINGS:
                continue
            candidates.append((row, quote))
        candidates.sort(key=lambda item: (
            -item[1]["savings"],
            not item[1]["image_url"],
            item[1]["name"].casefold(),
        ))
        per_store: dict[str, int] = {}
        for row, quote in candidates:
            if slots <= 0:
                break
            key = _panel_product_key(row)
            if key in seen_products:
                continue
            if per_store.get(row.source_chain, 0) >= _PANEL_PER_STORE_CAP:
                continue
            seen_products.add(key)
            per_store[row.source_chain] = per_store.get(
                row.source_chain, 0) + 1
            entry = {**quote, "reasons": [_PANEL_TIER2_REASON]}
            _apply_badge_gate(db, row, entry, stats)
            panel.append(entry)
            slots -= 1
    if any(stats.values()):
        logger.info("personal panel badge gate %s: %s", day, stats)
    return panel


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
    panel_deals = []
    overview_latest_rows = None
    if view == "overview":
        # One shared scalar scan feeds both the offers panel and
        # the store scores (#1327).
        overview_latest_rows = _panel_latest_light_rows(db, day)
        personal_ids = [quote["id"] for quote in personal_offers[:_PANEL_ROW_LIMIT]]
        rows_by_id = {}
        if personal_ids:
            rows_by_id = {
                str(row.id): row
                for row in db.scalars(select(OfferCandidateRecord).where(
                    OfferCandidateRecord.id.in_([UUID(value) for value in personal_ids])))
            }
        panel_deals = _panel_deals(
            db, day, personal_offers, rows_by_id, quote_for, favorite_latest,
            latest_rows=overview_latest_rows)
    preferred = state.get("preferred_retailers", [key for key, _ in STORES])
    excluded_branches = set(state.get("excluded_branches", []))
    branch_options = {}
    for key in excluded_branches:
        chain, store_id = key.split(":", 1)
        branch_options[key] = {"chain": chain, "store_id": store_id, "name": dict(STORES).get(chain, chain), "enabled": False}
    basket_lines = []
    shopping_rows, total, unknown = [], D(0), 0
    badge_stats = {"passed": 0, "insufficient_history": 0, "blocked": 0}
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
        # #1314: the row badge reuses the #1312 quote fields and the
        # same § 11 PAngV gate as the personal-offers panel. Meal-plan
        # rows are needs with a recalculated price, not a chosen pack,
        # so they never carry a badge. Savings and the struck reference
        # are row totals (per package x quantity); the % is per package.
        badge = {"retailer_id": quote["retailer_id"] if quote else None,
                 "discount": None, "source_discount": None,
                 "reference_label": None, "savings_label": money(None),
                 "badge_gate": None}
        if quote is not None and not item.get("meal_week") and quote["is_current"]:
            _apply_badge_gate(db, row, quote, badge_stats)
            badge["discount"] = quote["discount"]
            badge["source_discount"] = quote["source_discount"]
            badge["badge_gate"] = quote["badge_gate"]
            if quote["savings"] is not None:
                badge["savings_label"] = money(quote["savings"] * quantity)
            if quote["regular_price"] is not None:
                badge["reference_label"] = money(quote["regular_price"] * quantity)
            elif quantity == 1:
                # UVP reference (display-only): its label is per
                # package, so it is only honest next to a 1-pack total.
                badge["reference_label"] = quote["reference_label"]
        shopping_rows.append({**item, **badge, "offer_id": quote["id"] if quote else None, "offer_name": quote["name"] if quote else None, "purchase_note": f"{quantity} iepak. · {quote['name']} ({quote['package']})" if measured else "", "package": quantity_label(item["amount"], item["unit"]) if item.get("meal_week") else quote["package"] if quote else "Brīvs ieraksts",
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
    complete_totals = [
        bucket["total"] for bucket in ranked
        if required and bucket["coverage"] == required
    ]
    priciest_complete = max(complete_totals) if complete_totals else None
    for bucket in ranked:
        bucket.update(required=required, complete=bool(required) and bucket["coverage"] == required,
                      total_label=money(bucket["total"]), savings_label="—", short="")
        if (
            bucket["complete"]
            and priciest_complete is not None
            and len(complete_totals) >= 2
        ):
            # #1311: a full basket savings are measured against the
            # priciest full basket, never against a partial one; the
            # priciest full basket itself keeps the neutral label.
            difference = priciest_complete - bucket["total"]
            if difference > 0:
                bucket["savings_label"] = money(difference)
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
    price_panel = overview_price_panel(state["favorites"], latest, detail, day) if view == "overview" else None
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
        photo_url = photo_name = None
        for position, ingredient in enumerate(recipe["ingredients"]):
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
                # Panel photo (#1313): the first, name-giving
                # ingredient's chosen offer photo, only when that
                # ingredient is actually priced - the picture is the
                # product whose price is in the math, captioned as
                # such, never a stock photo of a cooked dish.
                if position == 0 and selection[1]["image_url"]:
                    photo_url = selection[1]["image_url"]
                    photo_name = selection[1]["name"]
        complete = covered == len(recipe["ingredients"])
        recipe.update(photo_url=photo_url, photo_name=photo_name,
                      cost_label=money(used / recipe["servings"]) if complete else "—",
                      purchase_label=money(purchase) if complete else "—", known_cost_label=money(used) if covered else "—",
                      price_coverage=f"{covered}/{len(recipe['ingredients'])}", price_complete=complete, conditional_price_used=conditional_used,
                      pricing_note=(f"Aprēķins pēc {pricing_day:%d.%m.%Y} datiem — izvēlētajai dienai piedāvājumu nav."
                                    if pricing_day != day else "Aprēķins izvēlētajā datumā."))
        recipe["_covered"] = covered
        recipe["_used"] = used
    # Deterministic weekly suggestions (#34): rank the catalogue by
    # trusted price coverage, then by known cost per portion. A recipe
    # with no trusted price at all is never suggested. The pill itself
    # says only the suggestion (#1316): the coverage it rests on stays
    # in the card meta line, not repeated inside the pill.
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
        recipe["suggestion_label"] = "Ieteikums šonedēļ"
    for recipe in meals["recipes"] + [d["recipe"] for d in meals["planner"] if d["recipe"]]:
        recipe.pop("_covered", None)
        recipe.pop("_used", None)
    booklet = None
    if view == "booklets":
        booklet = _booklet_page_context(
            db, day, booklet_page, booklet_retailer, quote_for, favorite_latest
        )
    if any(badge_stats.values()):
        logger.info("shopping list badge gate %s: %s", day, badge_stats)
    weekly_rows = (
        _weekly_overview_rows(db, day) if view == "overview" else [])
    store_data = (
        store_scores(db, day, weekly_rows=weekly_rows,
                     latest_rows=overview_latest_rows)
        if view == "overview" else None
    )
    banner = (
        _store_banner(
            required=required, ranked=ranked, scores=store_data)
        if store_data is not None else None
    )
    if banner is not None:
        for card in store_data["cards"]:
            card["is_winner"] = (
                banner["winner_chain"] is not None
                and card["id"] == banner["winner_chain"]
            )
    # #1314: only the overview panel reorders - unchecked first,
    # checked sink to the bottom (stable within each group). The
    # List view keeps storage order; counts are identical either way.
    display_rows = shopping_rows
    if view == "overview":
        display_rows = sorted(shopping_rows, key=lambda r: bool(r["checked"]))
    return {**meals, "ingredient_choices": list(INGREDIENTS.values()), "demo": False, "base_path": "/ui/home", "view": view, "state_version": version,
            "selected_date": day.isoformat(), "pricing_day_label": f"{pricing_day:%d.%m.%Y}" if pricing_day != day else None, "week_label": f"{day.isocalendar().week}. nedēļa ({start:%d.%m.} – {start + timedelta(days=6):%d.%m.%Y})",
            "prev_date": (day - timedelta(days=7)).isoformat(), "next_date": (day + timedelta(days=7)).isoformat(),
            "booklet": booklet, "booklet_retailers": BOOKLET_RETAILERS, "settings": state["settings"], "personal_offers": personal_offers, "panel_deals": panel_deals, "offers": offers, "favorites": favorites, "retailers": [{"id": key, "name": name} for key, name in STORES],
            "shopping": {"rows": display_rows, "count": len(shopping_rows), "checked_count": sum(item["checked"] for item in shopping_rows),
                         "total_label": money(None if required and unknown == required else total), "unknown_count": unknown, "required": required},
            "ranked_stores": ranked, "best_store": best_single, "two_store_plan": pair, "pair_status": pair_status, "preferred_retailers": preferred, "branch_options": [branch_options[key] for key in sorted(branch_options)],
            "binding_choices": [item for item in shopping_rows if not item["checked"] and not item.get("meal_week")], "selected_product": selected, "overview_history": overview_history, "price_panel": price_panel, "history_product_id": str(history_product.id) if history_product else None, "has_offers": bool(total_count), "available_count": total_count,
            "family_comparisons": _family_comparison_rows(db, day) if view == "overview" else [],
            "weekly_overview": weekly_rows,
            "store_cards": store_data["cards"] if store_data else [],
            "store_banner": banner,
            "store_formula_label": (
                store_data["formula_label"] if store_data else None),
            "panel_recipes": ranked_recipes[:4],
            "panel_recipes_label": _ideas_label(len(ranked_recipes)),
            "data_status": data_status,
            "sync_status": build_sync_status(db),
            "query": query, "retailer": retailer, "sort": sort, "offset": offset, "next_offset": offset + 60 if offset + 60 < total_count else None,
            "previous_offset": max(0, offset - 60) if offset else None, "total_count": total_count,
            "notice": "", "read_error": False}
