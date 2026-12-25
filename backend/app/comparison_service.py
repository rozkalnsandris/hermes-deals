"""Read-side assembly for comparison families (issues #29/#30).

Turns stored comparison families and their canonical members into
FamilyComparisonResult values: each member product's current offers are
resolved through the canonical seed-identity loader, and every offer's
unit price is normalized onto the family's display basis (EUR per kg,
per l or per count).

Pricing evidence order per offer:
1. an accepted offer_pricing_normalizations row (audited);
2. the retailer's printed unit price on the offer itself;
3. a fixed-package derivation from the canonical product's package
   quantity and the offer's package price.

Anything else is reported as blocked with a reason instead of being
guessed. Variable-weight offers are excluded upstream by the
current-offer loader until their pricing-normalization path is wired
in; such families stay blocked_until_pricing_normalization.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.canonical_catalog_fast_route import load_current_offers_by_product
from app.comparison_family import (
    ComparableOffer,
    ComparisonFamilyDefinition,
    ComparisonDimension,
    FamilyComparisonResult,
    compare_family_offers,
)
from app.comparison_models import (
    ComparisonFamily,
    ComparisonFamilyMember,
    OfferPricingNormalization,
)
from app.models import CanonicalProduct, OfferCandidateRecord, SourceSnapshot
from app.pricing_normalizer import PricingMode
from app.schemas import (
    CanonicalCurrentOfferOut,
    ComparisonFamilyOfferOut,
    ComparisonFamilyOut,
)

# dimension -> (display unit, basis unit, basis quantity in basis units)
_DISPLAY_BASIS: dict[str, tuple[str, str, Decimal]] = {
    "mass": ("kg", "g", Decimal("1000")),
    "volume": ("l", "ml", Decimal("1000")),
    "count": ("gab.", "count", Decimal("1")),
}
_UNIT_TO_BASIS: dict[str, Decimal] = {
    "g": Decimal("1"),
    "kg": Decimal("1000"),
    "ml": Decimal("1"),
    "l": Decimal("1000"),
    "count": Decimal("1"),
    "piece": Decimal("1"),
}
_UNIT_DIMENSION: dict[str, str] = {
    "g": "mass",
    "kg": "mass",
    "ml": "volume",
    "l": "volume",
    "count": "count",
    "piece": "count",
}
_UNIT_LABEL_RE = re.compile(
    r"^\s*(?:(\d+(?:[.,]\d+)?)\s*)?(kg|g|l|ml)\s*$", re.IGNORECASE
)


@dataclass(frozen=True)
class FamilyComparisonView:
    family: ComparisonFamily
    result: FamilyComparisonResult
    offers: tuple[ComparisonFamilyOfferOut, ...]


def _family_definition(family: ComparisonFamily) -> ComparisonFamilyDefinition:
    display_unit, basis_unit, basis_value = _DISPLAY_BASIS[
        family.comparison_dimension
    ]
    return ComparisonFamilyDefinition(
        id=family.id,
        family_key=family.family_key,
        display_name=family.display_name,
        normalized_name=family.normalized_name,
        variant_key=family.variant_key,
        comparison_dimension=ComparisonDimension(family.comparison_dimension),
        basis_quantity_value=basis_value,
        basis_quantity_unit=basis_unit,
        display_unit=display_unit,
        status=family.status,
    )


def _price_per_display_unit(
    price: Decimal, quantity_value: Decimal, quantity_unit: str, dimension: str
) -> Decimal | None:
    """Convert a price for quantity_value/quantity_unit to per-display-unit."""
    if quantity_value <= 0:
        return None
    unit = quantity_unit.strip().casefold()
    if _UNIT_DIMENSION.get(unit) != dimension:
        return None
    _, _, basis_value = _DISPLAY_BASIS[dimension]
    quantity_in_basis = quantity_value * _UNIT_TO_BASIS[unit]
    if quantity_in_basis <= 0:
        return None
    return (price * basis_value / quantity_in_basis).quantize(Decimal("0.0001"))


def _printed_unit_price(
    offer: CanonicalCurrentOfferOut, dimension: str
) -> Decimal | None:
    if offer.unit_price_eur is None or not offer.unit_label:
        return None
    match = _UNIT_LABEL_RE.match(offer.unit_label)
    if not match:
        return None
    quantity = (
        Decimal(match.group(1).replace(",", "."))
        if match.group(1)
        else Decimal("1")
    )
    return _price_per_display_unit(
        offer.unit_price_eur, quantity, match.group(2), dimension
    )


def _resolve_unit_price(
    db: Session,
    offer: CanonicalCurrentOfferOut,
    product: CanonicalProduct,
    dimension: str,
) -> tuple[Decimal | None, PricingMode, str]:
    """Return (unit price per display unit, pricing mode, basis kind)."""
    normalization = db.scalar(
        select(OfferPricingNormalization).where(
            OfferPricingNormalization.offer_candidate_id == offer.offer_candidate_id,
            OfferPricingNormalization.review_status == "accepted",
        )
    )
    if (
        normalization is not None
        and normalization.normalized_unit_price_eur is not None
        and normalization.basis_quantity_value is not None
        and normalization.basis_quantity_unit is not None
    ):
        converted = _price_per_display_unit(
            normalization.normalized_unit_price_eur,
            normalization.basis_quantity_value,
            normalization.basis_quantity_unit,
            dimension,
        )
        if converted is not None:
            return converted, PricingMode(normalization.pricing_mode), (
                "pricing_normalization"
            )
    printed = _printed_unit_price(offer, dimension)
    if printed is not None:
        return printed, PricingMode.UNIT_PRICE_ONLY, "printed_unit_price"
    if (
        product.item_quantity_value is not None
        and product.item_quantity_unit is not None
        and (product.pack_count or 1) >= 1
    ):
        total_quantity = product.item_quantity_value * Decimal(
            product.pack_count or 1
        )
        derived = _price_per_display_unit(
            offer.price_eur, total_quantity, product.item_quantity_unit, dimension
        )
        if derived is not None:
            return derived, PricingMode.FIXED_PACKAGE, "fixed_package_derivation"
    return None, PricingMode.UNKNOWN, "none"


def load_family_comparison(
    db: Session, family: ComparisonFamily, as_of: date
) -> FamilyComparisonView:
    definition = _family_definition(family)
    members = list(
        db.scalars(
            select(ComparisonFamilyMember)
            .where(ComparisonFamilyMember.comparison_family_id == family.id)
            .order_by(ComparisonFamilyMember.canonical_product_id)
        ).all()
    )
    products = {
        product.id: product
        for product in db.scalars(
            select(CanonicalProduct).where(
                CanonicalProduct.id.in_(
                    [member.canonical_product_id for member in members]
                )
            )
        ).all()
    }
    offers_by_product = load_current_offers_by_product(
        db, list(products), as_of=as_of
    )
    resolved_ids = [
        offer.offer_candidate_id
        for offers in offers_by_product.values()
        for offer in offers
    ]
    records: dict[UUID, OfferCandidateRecord] = {}
    snapshot_sha: dict[UUID, str | None] = {}
    if resolved_ids:
        for record in db.scalars(
            select(OfferCandidateRecord).where(
                OfferCandidateRecord.id.in_(resolved_ids)
            )
        ).all():
            records[record.id] = record
        snapshot_ids = {record.snapshot_id for record in records.values()}
        for snapshot in db.scalars(
            select(SourceSnapshot).where(SourceSnapshot.id.in_(snapshot_ids))
        ).all():
            snapshot_sha[snapshot.id] = snapshot.sha256

    comparable: list[ComparableOffer] = []
    detail: list[ComparisonFamilyOfferOut] = []
    for member in members:
        product = products.get(member.canonical_product_id)
        if product is None:
            continue
        accepted = member.review_status == "accepted"
        signature = (
            product.brand_normalized,
            (
                f"{product.item_quantity_value} {product.item_quantity_unit}"
                if product.item_quantity_value is not None
                else None
            ),
            product.pack_count,
        )
        for offer in offers_by_product.get(product.id, []):
            unit_price, mode, basis_kind = _resolve_unit_price(
                db, offer, product, family.comparison_dimension
            )
            if not accepted:
                blocked = "membership_not_accepted"
            elif unit_price is None:
                blocked = "unit_basis_missing"
            else:
                blocked = None
            comparable.append(
                ComparableOffer(
                    offer_candidate_id=offer.offer_candidate_id,
                    canonical_product_id=product.id,
                    source_chain=offer.source_chain,
                    source_store_external_id=offer.source_store_external_id,
                    source_offer_id=offer.source_offer_id,
                    brand_display=product.brand_display or offer.brand_raw,
                    package_price_eur=offer.price_eur,
                    normalized_unit_price_eur=unit_price,
                    normalized_display_unit=(
                        definition.display_unit if unit_price is not None else None
                    ),
                    pricing_mode=mode,
                    package_signature=signature,
                    family_membership_accepted=accepted,
                    pricing_ready=unit_price is not None,
                    blocked_reason=blocked,
                )
            )
            record = records.get(offer.offer_candidate_id)
            detail.append(
                ComparisonFamilyOfferOut(
                    offer_candidate_id=offer.offer_candidate_id,
                    canonical_product_id=product.id,
                    source_chain=offer.source_chain,
                    source_store_external_id=offer.source_store_external_id,
                    source_offer_id=offer.source_offer_id,
                    product_name_raw=offer.product_name_raw,
                    brand_display=product.brand_display or offer.brand_raw,
                    package_text_raw=(
                        _record_package_label(record)
                        if record is not None else None
                    ),
                    price_eur=offer.price_eur,
                    regular_price_eur=offer.regular_price_eur,
                    normalized_unit_price_eur=unit_price,
                    normalized_display_unit=(
                        definition.display_unit if unit_price is not None else None
                    ),
                    pricing_mode=mode.value,
                    pricing_basis=basis_kind,
                    family_membership_accepted=accepted,
                    pricing_ready=unit_price is not None,
                    blocked_reason=blocked,
                    valid_from=offer.valid_from,
                    valid_until=offer.valid_until,
                    source_url=record.source_url if record is not None else "",
                    snapshot_sha256=(
                        snapshot_sha.get(record.snapshot_id)
                        if record is not None
                        else None
                    ),
                )
            )
    result = compare_family_offers(definition, comparable)
    detail.sort(
        key=lambda row: (
            row.normalized_unit_price_eur is None,
            row.normalized_unit_price_eur or Decimal("0"),
            row.source_chain,
        )
    )
    return FamilyComparisonView(family=family, result=result, offers=tuple(detail))


def _record_package_label(record) -> str | None:
    if record.package_text_raw:
        return record.package_text_raw
    from app.product_normalizer import (
        normalize_offer_fields,
        package_display_label,
    )

    normalized = normalize_offer_fields(
        offer_candidate_id=str(record.id),
        source_chain=record.source_chain,
        source_store_external_id=record.source_store_external_id,
        source_offer_id=record.source_offer_id,
        product_name_raw=record.product_name_raw,
        brand_raw=record.brand_raw,
        package_text_raw=record.package_text_raw,
        raw_payload=record.raw_payload,
        source_image_url=record.source_image_url,
    )
    return package_display_label(normalized)


def family_view_out(view: FamilyComparisonView) -> ComparisonFamilyOut:
    family = view.family
    result = view.result
    lowest_chain = None
    if result.lowest_offer_candidate_ids:
        lowest_id = result.lowest_offer_candidate_ids[0]
        for offer in view.offers:
            if offer.offer_candidate_id == lowest_id:
                lowest_chain = offer.source_chain
                break
    display_unit = _DISPLAY_BASIS[family.comparison_dimension][0]
    return ComparisonFamilyOut(
        family_key=family.family_key,
        display_name=family.display_name,
        normalized_name=family.normalized_name,
        variant_key=family.variant_key,
        comparison_dimension=family.comparison_dimension,
        display_unit=display_unit,
        status=family.status,
        identity_equivalent=False,
        comparison_available=result.comparison_available,
        comparable_offer_count=result.comparable_offer_count,
        blocked_offer_count=result.blocked_offer_count,
        lowest_normalized_unit_price_eur=result.lowest_normalized_unit_price_eur,
        lowest_source_chain=lowest_chain,
        normalized_unit_price_spread_eur=result.normalized_unit_price_spread_eur,
        package_price_comparison_available=(
            result.package_price_comparison_available
        ),
        offers=list(view.offers),
    )


def list_family_comparisons(
    db: Session, as_of: date
) -> list[FamilyComparisonView]:
    families = list(
        db.scalars(
            select(ComparisonFamily)
            .where(ComparisonFamily.status == "active")
            .order_by(ComparisonFamily.display_name)
        ).all()
    )
    return [load_family_comparison(db, family, as_of) for family in families]


def get_family_comparison(
    db: Session, family_key: str, as_of: date
) -> FamilyComparisonView | None:
    family = db.scalar(
        select(ComparisonFamily).where(
            ComparisonFamily.family_key == family_key
        )
    )
    if family is None:
        return None
    return load_family_comparison(db, family, as_of)
