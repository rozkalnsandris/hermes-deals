"""Audited comparison-family canary workflow (issue #29).

Applies a JSON family spec in one transaction: canonical products,
offer normalizations, accepted match candidates, offer links,
fixed-package pricing normalizations, the comparison family and its
accepted members.

Every source value in the spec (price, package text, printed unit
price, parsed package signature) is verified against the live offer
rows before any write; a mismatch aborts the whole apply with no
writes. Re-running a spec is a no-op. `rollback` removes the family,
its members, and the links/candidates/pricing rows the spec created;
canonical products and offer normalizations are retained (they are
inert without links and may be shared).

Usage:
  python -m app.family_cli apply --spec tools/comparison_families/x.json
  python -m app.family_cli apply --spec - --dry-run < x.json
  python -m app.family_cli rollback --spec x.json [--dry-run]
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
import sys
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.comparison_family import stable_family_id
from app.comparison_models import ComparisonFamily, ComparisonFamilyMember, OfferPricingNormalization
from app.comparison_service import _price_per_display_unit
from app.db import SessionLocal
from app.models import (
    CanonicalProduct,
    OfferCandidateRecord,
    OfferNormalization,
    OfferProductLink,
    ProductMatchCandidate,
    SourceSnapshot,
)
from app.pricing_normalizer import PRICING_NORMALIZER_VERSION
from app.product_normalizer import NORMALIZER_VERSION, normalize_offer_fields

MATCHER_VERSION = "family-canary-v1"
MATCH_METHOD = "exact_identity_human_review"
LINK_METHOD = "exact_identity_human_review"

REFRESH_MATCHER_VERSION = "family-refresh-v1"
REFRESH_MATCH_METHOD = "strict_name_package_rematch"
REFRESH_LINK_METHOD = "strict_name_package_rematch"
REFRESH_REASON = (
    "family refresh: same chain/store, normalized name and package "
    "signature as the seeded canonical"
)


class SpecError(RuntimeError):
    pass


def _dec(value) -> Decimal | None:
    return None if value is None else Decimal(str(value))


def _resolve_offer(db: Session, identity: dict) -> OfferCandidateRecord:
    stmt = (
        select(OfferCandidateRecord)
        .where(
            OfferCandidateRecord.source_chain == identity["source_chain"],
            OfferCandidateRecord.source_offer_id == identity["source_offer_id"],
            OfferCandidateRecord.source_store_external_id.is_not_distinct_from(
                identity.get("source_store_external_id")
            ),
        )
        .order_by(
            OfferCandidateRecord.collected_at.desc(),
            OfferCandidateRecord.id.asc(),
        )
    )
    offer = db.scalars(stmt).first()
    if offer is None:
        raise SpecError(
            f"offer not found: {identity['source_chain']}/"
            f"{identity['source_offer_id']}"
        )
    return offer


def _verify_offer(offer: OfferCandidateRecord, expect: dict) -> None:
    if "price_eur" in expect and offer.price_eur != _dec(expect["price_eur"]):
        raise SpecError(
            f"{offer.source_chain}/{offer.source_offer_id}: expected price "
            f"{expect['price_eur']}, found {offer.price_eur}"
        )
    if (
        "package_text_raw" in expect
        and (offer.package_text_raw or None) != expect["package_text_raw"]
    ):
        raise SpecError(
            f"{offer.source_chain}/{offer.source_offer_id}: expected package "
            f"{expect['package_text_raw']!r}, found {offer.package_text_raw!r}"
        )
    if "unit_price_eur" in expect and offer.unit_price_eur != _dec(
        expect["unit_price_eur"]
    ):
        raise SpecError(
            f"{offer.source_chain}/{offer.source_offer_id}: expected unit "
            f"price {expect['unit_price_eur']}, found {offer.unit_price_eur}"
        )


def _find_canonical(db: Session, spec: dict) -> CanonicalProduct | None:
    return db.scalars(
        select(CanonicalProduct).where(
            CanonicalProduct.normalized_name == spec["normalized_name"],
            CanonicalProduct.brand_normalized.is_not_distinct_from(
                spec.get("brand_normalized")
            ),
            CanonicalProduct.item_quantity_value.is_not_distinct_from(
                _dec(spec.get("item_quantity_value"))
            ),
            CanonicalProduct.item_quantity_unit.is_not_distinct_from(
                spec.get("item_quantity_unit")
            ),
            CanonicalProduct.pack_count.is_not_distinct_from(
                spec.get("pack_count")
            ),
            CanonicalProduct.gtin14.is_not_distinct_from(spec.get("gtin14")),
        )
    ).first()


def _new_canonical(spec: dict) -> CanonicalProduct:
    return CanonicalProduct(
        id=uuid.uuid4(),
        display_name=spec["display_name"],
        normalized_name=spec["normalized_name"],
        brand_display=spec.get("brand_display"),
        brand_normalized=spec.get("brand_normalized"),
        item_quantity_value=_dec(spec.get("item_quantity_value")),
        item_quantity_unit=spec.get("item_quantity_unit"),
        pack_count=spec.get("pack_count"),
        gtin14=spec.get("gtin14"),
        category_key=spec.get("category_key"),
    )


def apply_spec(db: Session, spec: dict, *, dry_run: bool = False) -> list[str]:
    plan: list[str] = []
    family_spec = spec["family"]
    audit = spec.get("audit", {})
    reason = audit.get("reason", "audited comparison-family canary")
    decided_at = datetime.now(timezone.utc)
    dimension = family_spec["comparison_dimension"]

    # Phase 1: resolve and verify everything before writing anything.
    prepared: list[dict] = []
    for member_index, member in enumerate(spec["members"]):
        canonical_spec = member["canonical"]
        canonical = _find_canonical(db, canonical_spec)
        offers: list[OfferCandidateRecord] = []
        for identity in member["offers"]:
            offer = _resolve_offer(db, identity)
            _verify_offer(offer, identity.get("expect", {}))
            normalized = normalize_offer_fields(
                offer_candidate_id=str(offer.id),
                source_chain=offer.source_chain,
                source_store_external_id=offer.source_store_external_id,
                source_offer_id=offer.source_offer_id,
                product_name_raw=offer.product_name_raw,
                brand_raw=offer.brand_raw,
                package_text_raw=offer.package_text_raw,
                raw_payload=offer.raw_payload or {},
                source_image_url=offer.source_image_url,
            )
            if normalized.normalized_name != canonical_spec["normalized_name"]:
                raise SpecError(
                    f"{offer.source_chain}/{offer.source_offer_id}: normalized "
                    f"name {normalized.normalized_name!r} != canonical "
                    f"{canonical_spec['normalized_name']!r}"
                )
            parsed_signature = normalized.package_signature()
            spec_signature = (
                (
                    format(_dec(canonical_spec["item_quantity_value"]), "f")
                    if canonical_spec.get("item_quantity_value") is not None
                    else None
                ),
                canonical_spec.get("item_quantity_unit"),
                canonical_spec.get("pack_count"),
            )
            if parsed_signature != spec_signature:
                raise SpecError(
                    f"{offer.source_chain}/{offer.source_offer_id}: parsed "
                    f"package {parsed_signature} != canonical package "
                    f"{spec_signature} (package conflict fails closed)"
                )
            offers.append(offer)
            prepared.append(
                {"member": member, "member_index": member_index,
                 "offer": offer, "normalized": normalized,
                 "canonical": canonical}
            )
        if canonical is None:
            plan.append(
                f"CREATE canonical {canonical_spec['display_name']!r} "
                f"({canonical_spec.get('item_quantity_value')} "
                f"{canonical_spec.get('item_quantity_unit')})"
            )
        else:
            plan.append(f"EXISTS canonical {canonical_spec['display_name']!r}")

    family_id = stable_family_id(family_spec["family_key"])
    family = db.get(ComparisonFamily, family_id)
    plan.append(
        ("EXISTS " if family is not None else "CREATE ")
        + f"family {family_spec['family_key']}"
    )

    if dry_run:
        for item in prepared:
            offer = item["offer"]
            plan.append(
                f"WOULD LINK {offer.source_chain}/{offer.source_offer_id} "
                f"price={offer.price_eur} package={offer.package_text_raw!r}"
            )
        return plan

    # Phase 2: write, idempotently, in one transaction.
    if family is None:
        family = ComparisonFamily(
            id=family_id,
            family_key=family_spec["family_key"],
            display_name=family_spec["display_name"],
            normalized_name=family_spec["normalized_name"],
            variant_key=family_spec.get("variant_key"),
            comparison_dimension=dimension,
            basis_quantity_value=Decimal("1000") if dimension != "count" else Decimal("1"),
            basis_quantity_unit={"mass": "g", "volume": "ml", "count": "count"}[dimension],
            attributes_json={},
            status=family_spec.get("status", "active"),
            evidence_json={"spec_audit": audit},
        )
        db.add(family)
        db.flush()

    canonical_by_member: dict[int, CanonicalProduct] = {}
    for index, member in enumerate(spec["members"]):
        canonical_spec = member["canonical"]
        canonical = _find_canonical(db, canonical_spec)
        if canonical is None:
            canonical = _new_canonical(canonical_spec)
            db.add(canonical)
            db.flush()
        canonical_by_member[index] = canonical
        member_row = db.scalars(
            select(ComparisonFamilyMember).where(
                ComparisonFamilyMember.comparison_family_id == family.id,
                ComparisonFamilyMember.canonical_product_id == canonical.id,
            )
        ).first()
        if member_row is None:
            db.add(
                ComparisonFamilyMember(
                    id=uuid.uuid4(),
                    comparison_family_id=family.id,
                    canonical_product_id=canonical.id,
                    relation_type=member.get("relation_type", "direct_peer"),
                    membership_method="human_source_review",
                    confidence=Decimal("1"),
                    review_status="accepted",
                    evidence_json={"spec_audit": audit},
                    decided_at=decided_at,
                )
            )
            plan.append(f"CREATE member {canonical_spec['display_name']!r}")
        else:
            plan.append(f"EXISTS member {canonical_spec['display_name']!r}")

    for item in prepared:
        offer: OfferCandidateRecord = item["offer"]
        normalized = item["normalized"]
        canonical = canonical_by_member[item["member_index"]]
        normalization = db.scalars(
            select(OfferNormalization).where(
                OfferNormalization.offer_candidate_id == offer.id,
                OfferNormalization.normalizer_version == NORMALIZER_VERSION,
            )
        ).first()
        if normalization is None:
            normalization = OfferNormalization(
                id=uuid.uuid4(),
                offer_candidate_id=offer.id,
                normalizer_version=NORMALIZER_VERSION,
                normalized_name=normalized.normalized_name,
                normalized_brand=normalized.normalized_brand,
                item_quantity_value=normalized.item_quantity_value,
                item_quantity_unit=normalized.item_quantity_unit,
                pack_count=normalized.pack_count,
                gtin14=normalized.gtin14,
                category_key=canonical.category_key,
                evidence_json={
                    "package_parse_method": normalized.package_parse_method,
                    "workflow": MATCHER_VERSION,
                },
            )
            db.add(normalization)
            db.flush()
            plan.append(f"CREATE normalization {offer.source_chain}/{offer.source_offer_id}")
        candidate = db.scalars(
            select(ProductMatchCandidate).where(
                ProductMatchCandidate.offer_normalization_id == normalization.id,
                ProductMatchCandidate.canonical_product_id == canonical.id,
                ProductMatchCandidate.matcher_version == MATCHER_VERSION,
            )
        ).first()
        if candidate is None:
            snapshot = db.get(SourceSnapshot, offer.snapshot_id)
            candidate = ProductMatchCandidate(
                id=uuid.uuid4(),
                offer_candidate_id=offer.id,
                offer_normalization_id=normalization.id,
                canonical_product_id=canonical.id,
                matcher_version=MATCHER_VERSION,
                match_method=MATCH_METHOD,
                confidence=Decimal("1"),
                evidence_json={
                    "family_key": family_spec["family_key"],
                    "source_snapshot_sha256": snapshot.sha256 if snapshot else None,
                    "spec_audit": audit,
                },
                review_status="accepted",
                decision_reason=reason,
                decided_at=decided_at,
            )
            db.add(candidate)
            db.flush()
            plan.append(f"CREATE match candidate {offer.source_chain}/{offer.source_offer_id}")
        link = db.scalars(
            select(OfferProductLink).where(
                OfferProductLink.offer_candidate_id == offer.id,
                OfferProductLink.canonical_product_id == canonical.id,
            )
        ).first()
        if link is None:
            db.add(
                OfferProductLink(
                    id=uuid.uuid4(),
                    offer_candidate_id=offer.id,
                    canonical_product_id=canonical.id,
                    source_match_candidate_id=candidate.id,
                    link_method=LINK_METHOD,
                    confidence=Decimal("1"),
                )
            )
            plan.append(f"CREATE link {offer.source_chain}/{offer.source_offer_id}")
        pricing = db.scalars(
            select(OfferPricingNormalization).where(
                OfferPricingNormalization.offer_candidate_id == offer.id
            )
        ).first()
        if pricing is None and canonical.item_quantity_value is not None:
            unit_price = _price_per_display_unit(
                offer.price_eur,
                canonical.item_quantity_value * Decimal(canonical.pack_count or 1),
                canonical.item_quantity_unit,
                dimension,
            )
            if unit_price is not None:
                # The normalization basis unit must be a physical
                # unit (kg, l, piece); "count" is only the family
                # dimension name and violates the table constraint.
                display_unit = {"mass": "kg", "volume": "l", "count": "count"}[dimension]
                basis_unit = {"mass": "kg", "volume": "l", "count": "piece"}[dimension]
                db.add(
                    OfferPricingNormalization(
                        id=uuid.uuid4(),
                        offer_candidate_id=offer.id,
                        normalizer_version=PRICING_NORMALIZER_VERSION,
                        pricing_mode="fixed_package",
                        advertised_price_eur=offer.price_eur,
                        basis_quantity_value=Decimal("1"),
                        basis_quantity_unit=basis_unit,
                        normalized_unit_price_eur=unit_price,
                        fixed_item_quantity_value=canonical.item_quantity_value,
                        fixed_item_quantity_unit=canonical.item_quantity_unit,
                        confidence=Decimal("1"),
                        review_status="accepted",
                        evidence_json={
                            "derivation": "package price / canonical package quantity",
                            "family_key": family_spec["family_key"],
                            "workflow": MATCHER_VERSION,
                        },
                    )
                )
                plan.append(f"CREATE pricing {offer.source_chain}/{offer.source_offer_id} -> {unit_price} EUR/{display_unit}")
    db.commit()
    return plan


def rollback_spec(db: Session, spec: dict, *, dry_run: bool = False) -> list[str]:
    plan: list[str] = []
    family_spec = spec["family"]
    family_id = stable_family_id(family_spec["family_key"])
    offer_ids: list[uuid.UUID] = []
    canonical_ids: list[uuid.UUID] = []
    for member in spec["members"]:
        canonical = _find_canonical(db, member["canonical"])
        if canonical is not None:
            canonical_ids.append(canonical.id)
        for identity in member["offers"]:
            rows = db.scalars(
                select(OfferCandidateRecord.id).where(
                    OfferCandidateRecord.source_chain == identity["source_chain"],
                    OfferCandidateRecord.source_offer_id == identity["source_offer_id"],
                    OfferCandidateRecord.source_store_external_id.is_not_distinct_from(
                        identity.get("source_store_external_id")
                    ),
                )
            ).all()
            offer_ids.extend(rows)
    links = list(
        db.scalars(
            select(OfferProductLink).where(
                OfferProductLink.offer_candidate_id.in_(offer_ids),
                OfferProductLink.canonical_product_id.in_(canonical_ids),
            )
        ).all()
    ) if offer_ids and canonical_ids else []
    candidate_ids = [
        link.source_match_candidate_id
        for link in links
        if link.source_match_candidate_id is not None
    ]
    plan.append(f"DELETE {len(links)} links, {len(candidate_ids)} candidates")
    plan.append("DELETE pricing normalizations for spec offers")
    plan.append(f"DELETE family {family_spec['family_key']} + its members")
    plan.append("RETAIN canonical products and offer normalizations")
    if dry_run:
        return plan
    for link in links:
        db.delete(link)
    db.flush()
    if candidate_ids:
        for candidate in db.scalars(
            select(ProductMatchCandidate).where(
                ProductMatchCandidate.id.in_(candidate_ids),
                ProductMatchCandidate.matcher_version == MATCHER_VERSION,
            )
        ).all():
            db.delete(candidate)
        db.flush()
    if offer_ids:
        for pricing in db.scalars(
            select(OfferPricingNormalization).where(
                OfferPricingNormalization.offer_candidate_id.in_(offer_ids)
            )
        ).all():
            db.delete(pricing)
        db.flush()
    family = db.get(ComparisonFamily, family_id)
    if family is not None:
        for member_row in db.scalars(
            select(ComparisonFamilyMember).where(
                ComparisonFamilyMember.comparison_family_id == family.id
            )
        ).all():
            db.delete(member_row)
        db.flush()
        db.delete(family)
    db.commit()
    return plan


def _canonical_signature(canonical: CanonicalProduct) -> tuple:
    # The stored Numeric value carries scale (125.0000); the product
    # normalizer emits plain integers (125). Normalize before formatting
    # so the two signatures are comparable.
    return (
        (
            format(Decimal(canonical.item_quantity_value).normalize(), "f")
            if canonical.item_quantity_value is not None
            else None
        ),
        canonical.item_quantity_unit,
        canonical.pack_count,
    )


def _link_offer_refresh(
    db: Session,
    offer: OfferCandidateRecord,
    normalized,
    canonical: CanonicalProduct,
    *,
    family_key: str,
    dimension: str,
    decided_at: datetime,
) -> list[str]:
    """Idempotently create normalization/candidate/link/pricing rows for
    one offer -> canonical pair, mirroring apply_spec's write path but
    stamped with the refresh workflow identity."""
    plan: list[str] = []
    audit = {"workflow": REFRESH_MATCHER_VERSION}
    normalization = db.scalars(
        select(OfferNormalization).where(
            OfferNormalization.offer_candidate_id == offer.id,
            OfferNormalization.normalizer_version == NORMALIZER_VERSION,
        )
    ).first()
    if normalization is None:
        normalization = OfferNormalization(
            id=uuid.uuid4(),
            offer_candidate_id=offer.id,
            normalizer_version=NORMALIZER_VERSION,
            normalized_name=normalized.normalized_name,
            normalized_brand=normalized.normalized_brand,
            item_quantity_value=normalized.item_quantity_value,
            item_quantity_unit=normalized.item_quantity_unit,
            pack_count=normalized.pack_count,
            gtin14=normalized.gtin14,
            category_key=canonical.category_key,
            evidence_json={
                "package_parse_method": normalized.package_parse_method,
                "workflow": REFRESH_MATCHER_VERSION,
            },
        )
        db.add(normalization)
        db.flush()
        plan.append(
            f"CREATE normalization {offer.source_chain}/{offer.source_offer_id}"
        )
    candidate = db.scalars(
        select(ProductMatchCandidate).where(
            ProductMatchCandidate.offer_normalization_id == normalization.id,
            ProductMatchCandidate.canonical_product_id == canonical.id,
            ProductMatchCandidate.matcher_version == REFRESH_MATCHER_VERSION,
        )
    ).first()
    if candidate is None:
        snapshot = db.get(SourceSnapshot, offer.snapshot_id)
        candidate = ProductMatchCandidate(
            id=uuid.uuid4(),
            offer_candidate_id=offer.id,
            offer_normalization_id=normalization.id,
            canonical_product_id=canonical.id,
            matcher_version=REFRESH_MATCHER_VERSION,
            match_method=REFRESH_MATCH_METHOD,
            confidence=Decimal("1"),
            evidence_json={
                "family_key": family_key,
                "source_snapshot_sha256": snapshot.sha256 if snapshot else None,
                "spec_audit": audit,
            },
            review_status="accepted",
            decision_reason=REFRESH_REASON,
            decided_at=decided_at,
        )
        db.add(candidate)
        db.flush()
        plan.append(
            f"CREATE match candidate {offer.source_chain}/{offer.source_offer_id}"
        )
    link = db.scalars(
        select(OfferProductLink).where(
            OfferProductLink.offer_candidate_id == offer.id,
            OfferProductLink.canonical_product_id == canonical.id,
        )
    ).first()
    if link is None:
        db.add(
            OfferProductLink(
                id=uuid.uuid4(),
                offer_candidate_id=offer.id,
                canonical_product_id=canonical.id,
                source_match_candidate_id=candidate.id,
                link_method=REFRESH_LINK_METHOD,
                confidence=Decimal("1"),
            )
        )
        plan.append(
            f"LINK {offer.source_chain}/{offer.source_offer_id} "
            f"-> {canonical.display_name!r} price={offer.price_eur}"
        )
    pricing = db.scalars(
        select(OfferPricingNormalization).where(
            OfferPricingNormalization.offer_candidate_id == offer.id
        )
    ).first()
    if pricing is None and canonical.item_quantity_value is not None:
        unit_price = _price_per_display_unit(
            offer.price_eur,
            canonical.item_quantity_value * Decimal(canonical.pack_count or 1),
            canonical.item_quantity_unit,
            dimension,
        )
        if unit_price is not None:
            display_unit = {"mass": "kg", "volume": "l", "count": "count"}[
                dimension
            ]
            basis_unit = {"mass": "kg", "volume": "l", "count": "piece"}[
                dimension
            ]
            db.add(
                OfferPricingNormalization(
                    id=uuid.uuid4(),
                    offer_candidate_id=offer.id,
                    normalizer_version=PRICING_NORMALIZER_VERSION,
                    pricing_mode="fixed_package",
                    advertised_price_eur=offer.price_eur,
                    basis_quantity_value=Decimal("1"),
                    basis_quantity_unit=basis_unit,
                    normalized_unit_price_eur=unit_price,
                    fixed_item_quantity_value=canonical.item_quantity_value,
                    fixed_item_quantity_unit=canonical.item_quantity_unit,
                    confidence=Decimal("1"),
                    review_status="accepted",
                    evidence_json={
                        "derivation": "package price / canonical package quantity",
                        "family_key": family_key,
                        "workflow": REFRESH_MATCHER_VERSION,
                    },
                )
            )
            plan.append(
                f"CREATE pricing {offer.source_chain}/{offer.source_offer_id}"
                f" -> {unit_price} EUR/{display_unit}"
            )
    return plan


def refresh_links(
    db: Session, *, as_of, dry_run: bool = False
) -> list[str]:
    """Re-link new campaign offers to seeded comparison canonicals.

    Comparison families resolve current offers through seed identities:
    one linked offer row per (chain, store, source_offer_id). Retailers
    with campaign-scoped identities (Netto, Kaufland, Lidl) mint a new
    identity every campaign, so their families would go dark after the
    seed week. This refresh finds, for every canonical in an active
    family, current/upcoming offer rows from the same chain and store
    whose recomputed normalized name and package signature exactly
    match the canonical, and seeds a link for the new identity.

    Fail-closed rules: the canonical must carry a package quantity;
    the match must be the only candidate identity for that canonical
    and retailer in the window; ambiguous or signature-mismatched
    offers are reported and skipped, never guessed.
    """
    from datetime import timedelta

    plan: list[str] = []
    decided_at = datetime.now(timezone.utc)
    window_start = datetime.combine(
        as_of - timedelta(days=21), datetime.min.time(), tzinfo=timezone.utc
    )
    memberships = list(
        db.execute(
            select(ComparisonFamilyMember, ComparisonFamily, CanonicalProduct)
            .join(
                ComparisonFamily,
                ComparisonFamilyMember.comparison_family_id == ComparisonFamily.id,
            )
            .join(
                CanonicalProduct,
                ComparisonFamilyMember.canonical_product_id == CanonicalProduct.id,
            )
            .where(
                ComparisonFamilyMember.review_status == "accepted",
                ComparisonFamily.status == "active",
            )
        ).all()
    )
    linked_count = 0
    skipped_count = 0
    for member, family, canonical in memberships:
        label = f"{family.family_key}/{canonical.display_name!r}"
        if canonical.item_quantity_value is None:
            plan.append(f"SKIP {label}: canonical has no package quantity")
            skipped_count += 1
            continue
        signature = _canonical_signature(canonical)
        known_rows = list(
            db.execute(
                select(
                    OfferCandidateRecord.source_chain,
                    OfferCandidateRecord.source_store_external_id,
                    OfferCandidateRecord.source_offer_id,
                )
                .join(
                    OfferProductLink,
                    OfferProductLink.offer_candidate_id == OfferCandidateRecord.id,
                )
                .where(OfferProductLink.canonical_product_id == canonical.id)
                .distinct()
            ).all()
        )
        known_identities = {tuple(row) for row in known_rows}
        scopes = {(row[0], row[1]) for row in known_rows}
        if not scopes:
            plan.append(f"SKIP {label}: no seed links")
            skipped_count += 1
            continue
        candidates: dict[tuple, OfferCandidateRecord] = {}
        for chain, store in scopes:
            rows = db.scalars(
                select(OfferCandidateRecord)
                .where(
                    OfferCandidateRecord.source_chain == chain,
                    OfferCandidateRecord.source_store_external_id.is_not_distinct_from(
                        store
                    ),
                    OfferCandidateRecord.source_offer_id.is_not(None),
                    OfferCandidateRecord.valid_until.is_not(None),
                    OfferCandidateRecord.valid_until >= as_of,
                    OfferCandidateRecord.collected_at >= window_start,
                )
                .order_by(
                    OfferCandidateRecord.collected_at.desc(),
                    OfferCandidateRecord.id.asc(),
                )
            ).all()
            for offer in rows:
                identity = (
                    offer.source_chain,
                    offer.source_store_external_id,
                    offer.source_offer_id,
                )
                if identity in known_identities or identity in candidates:
                    continue
                if offer.pricing_mode not in (None, "fixed_package"):
                    continue
                normalized = normalize_offer_fields(
                    offer_candidate_id=str(offer.id),
                    source_chain=offer.source_chain,
                    source_store_external_id=offer.source_store_external_id,
                    source_offer_id=offer.source_offer_id,
                    product_name_raw=offer.product_name_raw,
                    brand_raw=offer.brand_raw,
                    package_text_raw=offer.package_text_raw,
                    raw_payload=offer.raw_payload or {},
                    source_image_url=offer.source_image_url,
                )
                if normalized.normalized_name != canonical.normalized_name:
                    continue
                if normalized.package_signature() != signature:
                    continue
                candidates[identity] = offer
        by_scope: dict[tuple, list[tuple]] = {}
        for identity in candidates:
            by_scope.setdefault((identity[0], identity[1]), []).append(identity)
        for scope, identities in sorted(by_scope.items()):
            if len(identities) > 1:
                plan.append(
                    f"SKIP {label} at {scope}: ambiguous, "
                    f"{len(identities)} matching identities"
                )
                skipped_count += 1
                continue
            identity = identities[0]
            offer = candidates[identity]
            normalized = normalize_offer_fields(
                offer_candidate_id=str(offer.id),
                source_chain=offer.source_chain,
                source_store_external_id=offer.source_store_external_id,
                source_offer_id=offer.source_offer_id,
                product_name_raw=offer.product_name_raw,
                brand_raw=offer.brand_raw,
                package_text_raw=offer.package_text_raw,
                raw_payload=offer.raw_payload or {},
                source_image_url=offer.source_image_url,
            )
            if dry_run:
                plan.append(
                    f"WOULD LINK {offer.source_chain}/{offer.source_offer_id}"
                    f" -> {canonical.display_name!r} price={offer.price_eur}"
                )
                linked_count += 1
                continue
            plan.extend(
                _link_offer_refresh(
                    db,
                    offer,
                    normalized,
                    canonical,
                    family_key=family.family_key,
                    dimension=family.comparison_dimension,
                    decided_at=decided_at,
                )
            )
            linked_count += 1
    if not dry_run:
        db.commit()
    plan.append(
        f"REFRESH SUMMARY: {linked_count} linked, {skipped_count} skipped, "
        f"{len(memberships)} family members checked"
    )
    return plan


def discover_candidates(db: Session, *, as_of) -> list[str]:
    """Read-only scan for new comparison-family seeds.

    Groups current/upcoming offers by (normalized name, package
    signature) and reports the groups that span at least two
    retailers and are not already fully covered by family links.
    A human still seeds each family with an audited spec; this only
    shortens the search. Offers without a package quantity cannot
    form a priced canonical and are ignored.
    """
    from datetime import timedelta

    window_start = datetime.combine(
        as_of - timedelta(days=21), datetime.min.time(), tzinfo=timezone.utc
    )
    rows = db.scalars(
        select(OfferCandidateRecord)
        .where(
            OfferCandidateRecord.source_offer_id.is_not(None),
            OfferCandidateRecord.valid_until.is_not(None),
            OfferCandidateRecord.valid_until >= as_of,
            OfferCandidateRecord.collected_at >= window_start,
        )
        .order_by(
            OfferCandidateRecord.collected_at.desc(),
            OfferCandidateRecord.id.asc(),
        )
    ).all()
    latest: dict[tuple, OfferCandidateRecord] = {}
    for offer in rows:
        if offer.pricing_mode not in (None, "fixed_package"):
            continue
        identity = (
            offer.source_chain,
            offer.source_store_external_id,
            offer.source_offer_id,
        )
        latest.setdefault(identity, offer)
    linked_identities = {
        tuple(row)
        for row in db.execute(
            select(
                OfferCandidateRecord.source_chain,
                OfferCandidateRecord.source_store_external_id,
                OfferCandidateRecord.source_offer_id,
            )
            .join(
                OfferProductLink,
                OfferProductLink.offer_candidate_id == OfferCandidateRecord.id,
            )
            .distinct()
        ).all()
    }
    groups: dict[tuple, list[OfferCandidateRecord]] = {}
    for offer in latest.values():
        normalized = normalize_offer_fields(
            offer_candidate_id=str(offer.id),
            source_chain=offer.source_chain,
            source_store_external_id=offer.source_store_external_id,
            source_offer_id=offer.source_offer_id,
            product_name_raw=offer.product_name_raw,
            brand_raw=offer.brand_raw,
            package_text_raw=offer.package_text_raw,
            raw_payload=offer.raw_payload or {},
            source_image_url=offer.source_image_url,
        )
        signature = normalized.package_signature()
        if signature[0] is None:
            continue
        groups.setdefault((normalized.normalized_name, signature), []).append(
            offer
        )
    lines: list[str] = []
    found = 0
    for (name, signature), offers in sorted(
        groups.items(), key=lambda item: (item[0][0], item[0][1])
    ):
        retailers = {
            (offer.source_chain, offer.source_store_external_id)
            for offer in offers
        }
        if len(retailers) < 2:
            continue
        identities = [
            (
                offer.source_chain,
                offer.source_store_external_id,
                offer.source_offer_id,
            )
            for offer in offers
        ]
        if all(identity in linked_identities for identity in identities):
            continue
        found += 1
        quantity, unit, pack = signature
        lines.append(
            f"GROUP {name!r} package={quantity} {unit} x{pack} "
            f"retailers={len(retailers)}"
        )
        for offer in sorted(
            offers,
            key=lambda o: (o.source_chain, o.source_store_external_id or ""),
        ):
            marker = (
                "linked"
                if (
                    offer.source_chain,
                    offer.source_store_external_id,
                    offer.source_offer_id,
                )
                in linked_identities
                else "NEW"
            )
            lines.append(
                f"  [{marker}] {offer.source_chain}/"
                f"{offer.source_store_external_id or '-'} "
                f"{offer.product_name_raw!r} pkg={offer.package_text_raw!r} "
                f"price={offer.price_eur} "
                f"{offer.valid_from}..{offer.valid_until} "
                f"id={offer.source_offer_id}"
            )
    lines.append(f"DISCOVER SUMMARY: {found} candidate groups")
    return lines


def _load_spec(path: str) -> dict:
    raw = sys.stdin.read() if path == "-" else Path(path).read_text(encoding="utf-8")
    return json.loads(raw)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="family_cli")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("apply", "rollback"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--spec", required=True)
        cmd.add_argument("--dry-run", action="store_true")
    refresh_cmd = sub.add_parser("refresh")
    refresh_cmd.add_argument("--dry-run", action="store_true")
    sub.add_parser("discover")
    args = parser.parse_args(argv)
    db = SessionLocal()
    try:
        if args.command in ("refresh", "discover"):
            from zoneinfo import ZoneInfo

            today = datetime.now(ZoneInfo("Europe/Berlin")).date()
            if args.command == "refresh":
                lines = refresh_links(db, as_of=today, dry_run=args.dry_run)
            else:
                lines = discover_candidates(db, as_of=today)
        else:
            spec = _load_spec(args.spec)
            if args.command == "apply":
                lines = apply_spec(db, spec, dry_run=args.dry_run)
            else:
                lines = rollback_spec(db, spec, dry_run=args.dry_run)
    except SpecError as exc:
        db.rollback()
        print(f"ABORT: {exc}", file=sys.stderr)
        return 1
    finally:
        db.close()
    for line in lines:
        print(line)
    if args.command != "discover":
        print("DRY-RUN (no writes)" if args.dry_run else "DONE")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
