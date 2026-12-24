"""Kaufland offers parser.

The Kaufland storefront offers page (filiale.kaufland.de/angebote/
uebersicht.html) server-renders a complete structured offer dataset as
an embedded ``offerData`` JSON object: cycles -> categories -> offers,
with public price, old price, base (unit) price, package unit, sales
window and the Kaufland Card loyalty price. This parser extracts that
object and maps it onto OfferCandidate rows. No geometry, no OCR.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from uuid import UUID

from app.schemas import OfferCandidate, SourceChain

PARSER_VERSION = "kaufland-web-v1"
SOURCE_URL = "https://filiale.kaufland.de/angebote/uebersicht.html"

_MONEY_RE = re.compile(r"\d+(?:[.,]\d+)*")
_BASE_PRICE_RE = re.compile(r"\(([^)=]+?)\s*=\s*([0-9]+(?:[.,][0-9]+)?)\s*\)")


@dataclass(frozen=True)
class KauflandParserContext:
    snapshot_id: UUID
    source_url: str
    collected_at: datetime


def _money(value: object) -> Decimal | None:
    """Parse a money value given as JSON number or formatted string.

    Formatted Kaufland strings use dot decimals ("1.79*"); fall back to
    German comma decimals when no dot is present.
    """
    if value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            return Decimal(str(value))
        except InvalidOperation:
            return None
    match = _MONEY_RE.search(str(value))
    if not match:
        return None
    text = match.group(0)
    if "," in text and "." in text:
        text = text.replace(".", "").replace(",", ".")
    elif "," in text:
        text = text.replace(",", ".")
    try:
        return Decimal(text)
    except InvalidOperation:
        return None


def _base_price(raw: object) -> tuple[Decimal | None, str | None]:
    if not raw:
        return None, None
    match = _BASE_PRICE_RE.search(str(raw))
    if not match:
        return None, None
    value = _money(match.group(2))
    if value is None:
        return None, None
    return value, match.group(1).strip()


def _extract_offer_data(html: str) -> dict:
    marker = '"offerData":'
    start = html.find(marker)
    if start < 0:
        raise ValueError("Kaufland offerData block not found")
    start = html.find("{", start)
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(html)):
        char = html[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return json.loads(html[start : index + 1])
    raise ValueError("Kaufland offerData block is not balanced")


def _parse_date(value: object) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def parse_kaufland_snapshot(
    path: Path, context: KauflandParserContext
) -> list[OfferCandidate]:
    html = path.read_text(encoding="utf-8", errors="replace")
    data = _extract_offer_data(html)
    today = context.collected_at.date()
    horizon = today + timedelta(days=14)
    offers: list[OfferCandidate] = []
    seen: set[str] = set()
    for cycle in data.get("cycles") or []:
        for category in cycle.get("categories") or []:
            for raw in category.get("offers") or []:
                offer = _map_offer(raw, context, today, horizon, seen)
                if offer is not None:
                    offers.append(offer)
    return offers


def _offer_title(raw) -> str:
    # Card-only offers carry the loyalty footnote ("*Mit Kaufland
    # Card") in detailTitle; the product name is in the subtitle.
    # A leading asterisk marks a footnote, never a product name.
    for key in ("title", "detailTitle", "subtitle"):
        value = str(raw.get(key) or "").strip()
        if value and not value.startswith("*"):
            return value
    return ""


def _map_offer(raw, context, today, horizon, seen) -> OfferCandidate | None:
    offer_id = str(raw.get("offerId") or "").strip()
    if not offer_id or offer_id in seen:
        return None
    title = _offer_title(raw)
    price = _money(raw.get("price"))
    if not title or price is None or price <= 0:
        return None
    valid_from = _parse_date(raw.get("salesFrom") or raw.get("dateFrom"))
    valid_until = _parse_date(raw.get("salesTo") or raw.get("dateTo"))
    if valid_from is None or valid_until is None:
        return None
    if valid_until < today - timedelta(days=1) or valid_from > horizon:
        return None
    seen.add(offer_id)

    regular = _money(raw.get("formattedOldPrice"))
    if regular is not None and regular <= price:
        regular = None
    unit_price, unit_label = _base_price(
        raw.get("formattedBasePrice") or raw.get("basePrice")
    )
    loyalty_price = _money(raw.get("loyaltyFormattedPrice"))
    if loyalty_price is not None and loyalty_price >= price:
        loyalty_price = None

    package = str(raw.get("unit") or "").strip()
    if package.lower().startswith("je "):
        package = package[3:].strip()
    description_parts = [
        str(raw.get(key) or "").strip()
        for key in ("detailDescription", "detailAction")
    ]
    description = "; ".join(part for part in description_parts if part) or None
    discount = raw.get("discount")
    image = str(raw.get("listImage") or "").strip() or None

    return OfferCandidate(
        source_chain=SourceChain.KAUFLAND,
        source_store_external_id="1503",
        source_store_name="Kaufland Dortmund-Aplerbeck",
        source_offer_id=offer_id,
        product_name_raw=title,
        description_raw=description,
        package_text_raw=package or None,
        price_eur=price,
        regular_price_eur=regular,
        unit_price_eur=unit_price,
        unit_label=unit_label,
        discount_percent=int(discount) if isinstance(discount, int) and discount > 0 else None,
        app_price_eur=loyalty_price,
        requires_app=loyalty_price is not None,
        valid_from=valid_from,
        valid_until=valid_until,
        source_url=context.source_url,
        source_image_url=image,
        snapshot_id=context.snapshot_id,
        collected_at=context.collected_at,
        parser_version=PARSER_VERSION,
        raw_payload=raw,
    )
