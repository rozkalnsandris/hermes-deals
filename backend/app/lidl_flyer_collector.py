"""Lidl offers collector: official flyer PDF text layer.

Discovers the family's store flyers (current + next) through the
selected-store hub discovery, stores the publisher PDF and API JSON
as the immutable snapshot evidence, and parses offers from the PDF
text layer (parsers/lidl_flyer.py). Replaces the manual-review and
OCR imports that were the only Lidl rows before 2026-08.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import httpx
from sqlalchemy.orm import Session

from app.lidl_family_source_discovery import (
    FLYER_API_URL,
    StoreBinding,
    berlin_today,
    discover_selected_store_flyers,
)
from app.models import SourceSnapshot
from app.offer_store import save_offer_candidates
from app.parsers.lidl_flyer import LidlFlyerContext, parse_lidl_flyer_pdf
from app.settings import get_settings
from app.source_config import SourceConfig


@dataclass
class LidlCollectResult:
    target: str
    snapshot_id: str
    offers: int
    saved: int


def _flyer_window(payload: dict) -> tuple:
    flyer = payload.get("flyer") or {}
    from datetime import date

    start = flyer.get("offerStartDate") or flyer.get("startDate")
    end = flyer.get("offerEndDate") or flyer.get("endDate")
    return date.fromisoformat(str(start)[:10]), date.fromisoformat(str(end)[:10])


def collect_lidl(
    db: Session,
    source: SourceConfig,
    raw_dir: Path,
    min_offers: int,
    *,
    now: datetime | None = None,
) -> list[LidlCollectResult]:
    collected_at = now or datetime.now(timezone.utc)
    settings = get_settings()
    headers = {
        "User-Agent": settings.http_user_agent,
        "Accept-Language": "de-DE,de;q=0.9,en;q=0.5",
    }
    with httpx.Client(
        follow_redirects=True,
        timeout=httpx.Timeout(120.0, connect=15.0),
        headers=headers,
    ) as client:
        _summary, evidence = discover_selected_store_flyers(
            client, binding=StoreBinding(), today=berlin_today()
        )

    results: list[LidlCollectResult] = []
    for target in ("current", "next"):
        ev = evidence.get(target)
        if ev is None:
            continue
        payload = json.loads(ev.source_json.decode("utf-8"))
        flyer_from, flyer_until = _flyer_window(payload)
        stamp = collected_at.strftime("%Y%m%dT%H%M%SZ")
        folder = raw_dir / "lidl-flyer" / f"{stamp}-{ev.flyer_identifier}"
        folder.mkdir(parents=True, exist_ok=True)
        pdf_path = folder / "flyer.pdf"
        api_path = folder / "api.json"
        if not pdf_path.exists():
            pdf_path.write_bytes(ev.source_pdf)
        if not api_path.exists():
            api_path.write_bytes(ev.source_json)

        api_url = (
            f"{FLYER_API_URL}?version=4&flyer_identifier={ev.flyer_identifier}"
            f"&client=lidl&region_id={ev.route_region}"
        )
        snapshot = SourceSnapshot(
            source_chain="lidl",
            source_url=api_url,
            final_url=api_url,
            scope=source.scope,
            collected_at=collected_at,
            http_status=200,
            content_type="application/pdf",
            content_bytes=len(ev.source_pdf),
            sha256=ev.pdf_sha256 or hashlib.sha256(ev.source_pdf).hexdigest(),
            snapshot_path=str(pdf_path),
            keyword_hits={},
            json_ld_blocks=0,
            strategy_hint="lidl_flyer_pdf_textlayer",
            success=True,
        )
        db.add(snapshot)
        db.commit()

        context = LidlFlyerContext(
            snapshot_id=snapshot.id,
            source_url=api_url,
            collected_at=collected_at,
            flyer_id=(payload.get("flyer") or {}).get("id") or ev.flyer_identifier,
            flyer_from=flyer_from,
            flyer_until=flyer_until,
            store_external_id=source.store_external_id or "DE06664",
            store_name=source.store_name or "Lidl — Dortmund, Husener Str. 44",
        )
        offers = parse_lidl_flyer_pdf(ev.source_pdf, context)
        if target == "current" and len(offers) < min_offers:
            raise ValueError(
                f"Lidl current flyer produced only {len(offers)} offers; "
                f"minimum gate is {min_offers}. No rows were written."
            )
        saved = save_offer_candidates(db, offers) if offers else 0
        results.append(
            LidlCollectResult(
                target=target,
                snapshot_id=str(snapshot.id),
                offers=len(offers),
                saved=saved,
            )
        )
    if not results:
        raise ValueError("Lidl discovery returned no current or next flyer")
    return results
