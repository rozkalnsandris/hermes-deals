"""Lidl flyer PDF text-layer parser.

The Schwarz leaflet API carries no structured in-store offers for
Lidl, but the official flyer PDF has a complete text layer with a
stable tile grammar (learned from the live KW52/2026 flyer):

- the public Aktion price is a large money span (size >= 30, "1.99*");
- a Lidl Plus tile shows the public price smaller (size ~20) above a
  "Mit Lidl Plus" line and the app price as the large span below it;
  when no smaller public price exists, the large span is the app
  price and the public price is the printed Normalpreis;
- the regular price is printed as "Normalpreis: X" or as a small
  struck money span just above the price;
- package and unit price ride in small lines ("Je 150 g; 1 kg = 6.33");
- the title is the size ~10 span group at the top of the tile;
- a page header ("Ab Mo. 21.12. bis Do. 24.12.") sets the window for
  the page's offers, falling back to the flyer window.

Tiles are recovered geometrically: price anchors are clustered into
columns, each tile is the region above its price anchor up to the
previous anchor in the same column.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from uuid import UUID

import fitz

from app.schemas import OfferCandidate, SourceChain

PARSER_VERSION = "lidl-flyer-text-v1"

_MONEY_FULL = re.compile(r"^(\d{1,3})[.,](\d{2})\*?$")
_NORMALPREIS = re.compile(r"Normalpreis:\s*(\d{1,3})[.,](\d{2})")
_UNIT_PRICE = re.compile(r"(1 kg|100 g|1 l|100 ml|1 kg|je kg)\s*=\s*(\d{1,3})[.,](\d{2})")
_PERCENT = re.compile(r"^-(\d{1,2})%$")
_HEADER = re.compile(
    r"Ab\s+(?:Mo|Di|Mi|Do|Fr|Sa|So)\.\s*(\d{1,2})\.(\d{1,2})\."
    r"(?:\s*bis\s+(?:Mo|Di|Mi|Do|Fr|Sa|So)\.\s*(\d{1,2})\.(\d{1,2})\.)?"
)
_PACKAGE = re.compile(
    r"^(?:Je\s+)?(\d+(?:[.,]\d+)?\s*(?:kg|g|ml|l|Stück|Stk\.?|Packg\.?|Schale|Netz|Bund|Dose|Flasche|Beutel|Box).*)$"
)


@dataclass(frozen=True)
class LidlFlyerContext:
    snapshot_id: UUID
    source_url: str
    collected_at: datetime
    flyer_id: str
    flyer_from: date
    flyer_until: date
    store_external_id: str = "DE06664"
    store_name: str = "Lidl — Dortmund, Husener Str. 44"


@dataclass
class _Span:
    text: str
    size: float
    x0: float
    y0: float
    x1: float
    y1: float
    hyphen_end: bool = False
    line: int = 0

    @property
    def cx(self) -> float:
        return (self.x0 + self.x1) / 2


def _money(text: str) -> Decimal | None:
    match = _MONEY_FULL.match(text.strip())
    if not match:
        return None
    try:
        return Decimal(f"{match.group(1)}.{match.group(2)}")
    except InvalidOperation:
        return None


def _money_pair(match: re.Match) -> Decimal:
    return Decimal(f"{match.group(1)}.{match.group(2)}")


def _page_spans(page) -> list[_Span]:
    spans: list[_Span] = []
    line_id = 0
    for block in page.get_text("dict")["blocks"]:
        for line in block.get("lines", []):
            line_id += 1
            for span in line["spans"]:
                raw_text = span["text"]
                text = raw_text.replace("\xad", "").strip()
                if not text:
                    continue
                x0, y0, x1, y1 = span["bbox"]
                spans.append(_Span(
                    text, round(span["size"], 1), x0, y0, x1, y1,
                    hyphen_end=raw_text.rstrip().endswith("\xad"),
                    line=line_id,
                ))
    return spans



def _page_window(spans: list[_Span], context: LidlFlyerContext) -> tuple[date, date]:
    for span in spans:
        if span.size < 17:
            continue
        match = _HEADER.search(span.text)
        if not match:
            continue
        year = context.flyer_from.year
        start = _header_date(int(match.group(2)), int(match.group(1)), year, context)
        if match.group(3):
            end = _header_date(int(match.group(4)), int(match.group(3)), year, context)
            if end < start:
                end = date(end.year + 1, end.month, end.day)
        else:
            end = context.flyer_until
        # Page headers never widen the flyer's own window.
        return max(start, context.flyer_from), min(end, context.flyer_until)
    return context.flyer_from, context.flyer_until


def _header_date(month: int, day: int, year: int, context: LidlFlyerContext) -> date:
    value = date(year, month, day)
    if value < context.flyer_from - timedelta(days=7) and month < context.flyer_from.month:
        value = date(year + 1, month, day)
    return value


def parse_lidl_flyer_pdf(pdf_bytes: bytes, context: LidlFlyerContext) -> list[OfferCandidate]:
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    offers: list[OfferCandidate] = []
    for page_index, page in enumerate(doc):
        offers.extend(_parse_page(page, page_index + 1, context))
    return offers


def _parse_page(page, page_number: int, context: LidlFlyerContext) -> list[OfferCandidate]:
    spans = _page_spans(page)
    if not spans:
        return []
    window = _page_window(spans, context)
    big = [s for s in spans if s.size >= 30 and _money(s.text) is not None]
    if not big:
        return []
    # Columns from big-anchor centers.
    centers = sorted({round(s.cx) for s in big})
    columns: list[list[_Span]] = []
    for anchor in sorted(big, key=lambda s: s.cx):
        if columns and anchor.cx - columns[-1][-1].cx <= 55:
            columns[-1].append(anchor)
        else:
            columns.append([anchor])
    page_width = page.rect.width
    # Unique per-page ordinal for every anchor (position within a column
    # alone collides across columns in source_offer_id).
    ordinal = {
        id(a): i
        for i, a in enumerate(sorted(big, key=lambda s: (round(s.y0), round(s.x0))))
    }
    offers: list[OfferCandidate] = []
    for column in columns:
        col_center = sum(a.cx for a in column) / len(column)
        left = 0.0 if col_center == min(c.cx for c in columns for c in [c[0]]) else None
        # Column x-range: midpoints to neighbouring column centers.
        all_centers = sorted(sum(a.cx for a in col) / len(col) for col in columns)
        idx = all_centers.index(col_center)
        x_lo = 0.0 if idx == 0 else (all_centers[idx - 1] + col_center) / 2
        x_hi = page_width if idx == len(all_centers) - 1 else (col_center + all_centers[idx + 1]) / 2
        ordered = sorted(column, key=lambda s: s.y0)
        for position, anchor in enumerate(ordered):
            top = 40.0 if position == 0 else ordered[position - 1].y1 + 30
            bottom = anchor.y1 + 60
            if position + 1 < len(ordered):
                bottom = min(bottom, ordered[position + 1].y0 - 6)
            region = [
                s for s in spans
                if x_lo <= s.cx < x_hi and top <= s.y0 < bottom
            ]
            offer = _build_offer(region, anchor, page_number, ordinal[id(anchor)], window, context)
            if offer is not None:
                offers.append(offer)
    return offers


def _build_offer(region, anchor, page_number, position, window, context):
    big_value = _money(anchor.text)
    plus_span = next((s for s in region if "Mit Lidl Plus" in s.text), None)
    # Public price candidates at size ~20 above a plus line.
    public_small = None
    if plus_span is not None:
        for span in sorted(region, key=lambda s: s.y0):
            if 17 <= span.size <= 26 and span.y1 <= plus_span.y0 + 4:
                value = _money(span.text)
                if value is not None:
                    public_small = value
    regular = None
    line_groups: dict[int, list[_Span]] = {}
    for span in region:
        line_groups.setdefault(span.line, []).append(span)
    for group in line_groups.values():
        joined = " ".join(s.text for s in sorted(group, key=lambda s: s.x0))
        match = _NORMALPREIS.search(joined)
        if match:
            regular = _money_pair(match)
            break
    # The struck small price next to the discount badge is NOT used:
    # geometrically it is indistinguishable from unit-price fragments
    # (the project's #321 lesson — no invented heuristics). Only the
    # explicit "Normalpreis: X" print counts as the regular price.
    if plus_span is not None and public_small is not None:
        price, app_price = public_small, big_value
    elif plus_span is not None:
        app_price = big_value
        price = regular if regular is not None else big_value
        if price == app_price:
            app_price = None
    else:
        price, app_price = big_value, None
    if regular is not None and regular <= price:
        regular = None

    discount = None
    for span in region:
        match = _PERCENT.match(span.text)
        if match and span.y0 < anchor.y0:
            discount = int(match.group(1))

    title = _title(region, anchor)
    if not title:
        return None
    package, unit_price, unit_label, description = _details(region, anchor)
    valid_from, valid_until = window
    return OfferCandidate(
        source_chain=SourceChain.LIDL,
        source_store_external_id=context.store_external_id,
        source_store_name=context.store_name,
        source_offer_id=f"lidl-{context.flyer_id}-p{page_number}-{position}",
        product_name_raw=title,
        description_raw=description,
        package_text_raw=package,
        price_eur=price,
        regular_price_eur=regular,
        unit_price_eur=unit_price,
        unit_label=unit_label,
        discount_percent=discount,
        app_price_eur=app_price,
        requires_app=app_price is not None,
        valid_from=valid_from,
        valid_until=valid_until,
        source_url=context.source_url,
        snapshot_id=context.snapshot_id,
        collected_at=context.collected_at,
        parser_version=PARSER_VERSION,
        raw_payload={"page": page_number, "flyer_id": context.flyer_id},
    )


def _title(region, anchor) -> str | None:
    lines = [
        s for s in region
        if 9.5 <= s.size <= 13.5 and s.y0 < anchor.y0 and s.text != "Aktion"
    ]
    if not lines:
        return None
    lines.sort(key=lambda s: (round(s.y0 / 6), s.x0))
    # Keep the topmost contiguous group (title block at the tile top).
    group = [lines[0]]
    for span in lines[1:]:
        if span.y0 - group[-1].y0 <= 26:
            group.append(span)
        else:
            break
    parts: list[str] = []
    for idx, span in enumerate(group):
        if idx > 0 and group[idx - 1].hyphen_end:
            parts[-1] += span.text
        else:
            parts.append(span.text)
    title = re.sub(r"\s+", " ", " ".join(parts)).strip(" -")
    if _HEADER.search(title) or title.startswith("Ab "):
        return None
    # "& ..." is a continuation fragment of a text block, and a long
    # sentence ending in a period is an editorial blurb (e.g. the
    # reading-promotion project text), not a product name.
    if title.startswith(("&", "*")):
        return None
    if title.endswith(".") and len(title.split()) >= 5:
        return None
    if len(title) < 3 or not re.search(r"[A-Za-zÄÖÜäöüß]{3,}", title):
        return None
    return title


def _details(region, anchor):
    package = None
    unit_price = None
    unit_label = None
    desc_parts: list[str] = []
    for span in sorted(region, key=lambda s: (s.y0, s.x0)):
        if not (6 <= span.size <= 9.5) or span.y0 >= anchor.y0:
            continue
        text = span.text
        unit_match = _UNIT_PRICE.search(text)
        if unit_match:
            unit_label = unit_match.group(1)
            unit_price = Decimal(f"{unit_match.group(2)}.{unit_match.group(3)}")
        if "Normalpreis:" in text:
            continue
        pkg_text = text[: unit_match.start()].strip(" ;") if unit_match else text
        pkg_match = _PACKAGE.match(pkg_text)
        if pkg_match and package is None and "=" not in pkg_text:
            package = pkg_match.group(1).strip()
            continue
        if _money(text) is not None or _PERCENT.match(text):
            continue
        desc_parts.append(text)
    description = re.sub(r"\s+", " ", " ".join(desc_parts)).strip() or None
    if description and len(description) > 240:
        description = description[:240].rstrip()
    return package, unit_price, unit_label, description
