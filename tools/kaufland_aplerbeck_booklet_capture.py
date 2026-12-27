"""Owner-LIVE-gated one-shot Kaufland Aplerbeck original-image capture.

Discovers the current weekly flyer identifier from the store landing
page, then fetches only the publisher-declared signed image URLs for
that flyer. No guessed URLs, offer identity, collector, publication or
automatic activation.
"""
import argparse
import base64
import binascii
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from html import unescape
import json
import os
from pathlib import Path
import re
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

STORE = "1503"
FLYER_ID = "01a1831f-2f9c-7e3d-96ff-72c3cf783f80"
START, END = "2026-11-01", "2026-11-07"
PAGES = 69
SOURCE = "https://filiale.kaufland.de/service/filiale/dortmund-aplerbeck-1503.html"
VIEWER = "https://leaflets.kaufland.com/de-DE/DE_de_KDZ1_1503_D45/ar/1503"
API = "https://endpoints.leaflets.schwarz/v4/flyer?flyer_identifier=DE_de_KDZ1_1503_D45&region_id=1503&region_code=1503"
PROMOTION_ID = "01a17c12-30f4-7598-8e9f-60efaead0abe"
PROMOTION_ORIGINAL = "s3://leaflets/flyer_promotions/01a17c12-30f4-7598-8e9f-60efaead0abe/image_1457x2400_10-29-2026_10-43-26.jpg"
CDN = "https://imgproxy.leaflets.schwarz/"
QUALITIES = ("normal", "large")
MAX_HTML = 5 * 1024 * 1024
MAX_JSON = 3 * 1024 * 1024
MAX_IMAGE = 6 * 1024 * 1024
MAX_TOTAL = 100 * 1024 * 1024
MAX_MANIFEST = 256 * 1024
MAX_PAGES = 200
# A normal Kaufland week spans 7 calendar days, but holiday editions
# legitimately run longer: the 2026 Christmas/New Year flyer D53-P is
# published with startDate 2026-12-25 and endDate 2027-01-02 (9 calendar
# days), which the previous 7-day cap rejected as "Unproven" and failed
# the 2026-12-27 booklet refresh. The bound stays a plausibility guard
# against absurd windows; the publisher title window must still agree
# with these dates (checked in _verify_api).
MAX_WINDOW_DAYS = 13
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")
HEADER = {"User-Agent": "HermesDeals-Kaufland-first-party-capture/1",
          "Accept-Language": "de-DE,de;q=0.9"}
IMAGE_LINK = re.compile(r"https://imgproxy\.leaflets\.schwarz/[A-Za-z0-9_:/.-]+?\.jpg")


def _read(url, limit, mime, *, open_url=urlopen):
    request = Request(url, headers=HEADER)
    with open_url(request, timeout=30) as reply:
        expected, actual = urlsplit(url), urlsplit(reply.url)
        if (reply.status != 200
                or (actual.scheme, actual.netloc, actual.path, actual.query)
                   != (expected.scheme, expected.netloc, expected.path, expected.query)
                or actual.fragment):
            raise ValueError("Unexpected first-party redirect or response")
        media = reply.headers.get("Content-Type", "").split(";", 1)[0].lower().strip()
        if media != mime:
            raise ValueError("Wrong original source Content-Type")
        advertised = reply.headers.get("Content-Length")
        if advertised is not None and (not advertised.isdecimal() or int(advertised) > limit):
            raise ValueError("Unbounded original source")
        raw = reply.read(limit + 1)
    if not raw or len(raw) > limit:
        raise ValueError("Missing or oversized source")
    if mime == "image/jpeg" and (len(raw) <= 256 or not raw.startswith(b"\xff\xd8\xff")
                                or not raw.endswith(b"\xff\xd9")):
        raise ValueError("Invalid original JPEG")
    return raw


def _viewer_url(identifier):
    return f"https://leaflets.kaufland.com/de-DE/{identifier}/ar/1503"


def _api_url(identifier):
    return ("https://endpoints.leaflets.schwarz/v4/flyer"
            f"?flyer_identifier={identifier}&region_id=1503&region_code=1503")


def _discover_identifier(landing_text):
    found = set(re.findall(
        r"leaflets\.kaufland\.com/de-DE/(DE_de_KDZ1_1503_[A-Za-z0-9-]+)/ar/1503",
        landing_text))
    if len(found) != 1:
        raise ValueError("Kaufland weekly flyer not uniquely identified")
    return found.pop()


def _image_source(url, number, quality, *, flyer_id=FLYER_ID, promotion_id=None):
    """Validate signed CDN address and decoded first-party original identity.

    Standard pages bind to the flyer identity (the publisher's original
    page numbering does not follow the API list position); a promotion
    page binds to its own promotion identity.
    """
    if not isinstance(url, str) or len(url) > 700:
        return False
    try:
        parsed = urlsplit(url)
        if (parsed.scheme != "https" or parsed.netloc != "imgproxy.leaflets.schwarz"
                or parsed.query or parsed.fragment or parsed.username or parsed.password):
            return False
        parts = parsed.path.lstrip("/").split("/")
        if len(parts) != 4 or parts[2] != "g:no":
            return False
        if (not re.fullmatch(r"[A-Za-z0-9_-]{40,64}", parts[0])
                or not re.fullmatch(r"[A-Za-z0-9_-]+\.jpg", parts[3])):
            return False
        token = parts[3].removesuffix(".jpg")
        original = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)).decode("ascii")
        if promotion_id is not None:
            size = "rs:fill:729:1200:1" if quality == "normal" else "rs:fill:1458:2400:1"
            return parts[1] == size and bool(re.fullmatch(
                rf"s3://leaflets/flyer_promotions/{re.escape(promotion_id)}"
                rf"/image_\d+x\d+_\d{{2}}-\d{{2}}-\d{{4}}_\d{{2}}-\d{{2}}-\d{{2}}\.jpg",
                original))
        size = "rs:fit:1200:1200:1" if quality == "normal" else "rs:fit:2400:2400:1"
        if parts[1] != size:
            return False
        return bool(re.fullmatch(
            rf"s3://leaflets/images/{re.escape(flyer_id)}/page-[0-9]+_[0-9a-f]{{32}}\.png",
            original,
        ))
    except (ValueError, UnicodeError, binascii.Error, TypeError):
        return False


def _verify_store(raw, viewer):
    text = unescape(raw.decode("utf-8", "strict"))
    if ("Kaufland Dortmund-Aplerbeck" not in text or "Aplerbecker Marktplatz" not in text
            or viewer not in text or STORE not in text):
        raise ValueError("Wrong or unproven Kaufland store/flyer binding")
    return sha256(raw).hexdigest()


def _unique(pairs):
    result = {}
    for key, val in pairs:
        if key in result:
            raise ValueError("Duplicate first-party API metadata key")
        result[key] = val
    return result


def _verify_api(raw, viewer=VIEWER):
    data = json.loads(raw, object_pairs_hook=_unique)
    if (not isinstance(data, dict) or data.get("success") is not True
            or data.get("version") != 4 or not isinstance(data.get("flyer"), dict)):
        raise ValueError("Unverified first-party flyer API response")
    flyer = data["flyer"]
    flyer_id = flyer.get("id")
    if not isinstance(flyer_id, str) or not UUID.fullmatch(flyer_id):
        raise ValueError("Unbound Kaufland flyer identity")
    from datetime import date as _date
    try:
        start = _date.fromisoformat(flyer["startDate"])
        end = _date.fromisoformat(flyer["endDate"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("Unproven Kaufland flyer validity") from exc
    if end < start or (end - start).days > MAX_WINDOW_DAYS:
        raise ValueError("Unproven Kaufland flyer validity")
    title = flyer.get("title")
    match = re.fullmatch(r"(\d{2})\.(\d{2})\.(\d{4}) - (\d{2})\.(\d{2})\.(\d{4})",
                         title if isinstance(title, str) else "")
    if not match:
        raise ValueError("Unproven Kaufland flyer title window")
    td1, tm1, ty1, td2, tm2, ty2 = (int(part) for part in match.groups())
    try:
        title_start, title_end = _date(ty1, tm1, td1), _date(ty2, tm2, td2)
    except ValueError as exc:
        raise ValueError("Unproven Kaufland flyer title window") from exc
    if title_end != end or not start <= title_start <= end:
        raise ValueError("Kaufland flyer title disagrees with API validity")
    expected = {"flyerUrlAbsolute": viewer, "status": "current", "isActive": True}
    if any(type(flyer.get(k)) is not type(v) or flyer.get(k) != v for k, v in expected.items()):
        raise ValueError("Wrong Kaufland flyer edition or active state")
    regions = flyer.get("regions")
    if (not isinstance(regions, list)
            or not any(isinstance(r, dict) and r.get("code") == STORE for r in regions)):
        raise ValueError("Exact store region not published")
    pages = flyer.get("pages")
    if not isinstance(pages, list) or not 1 <= len(pages) <= MAX_PAGES:
        raise ValueError("Unexpected original-image page count")
    for number, page in enumerate(pages, 1):
        if not isinstance(page, dict) or type(page.get("number")) is not int or page["number"] != number:
            raise ValueError("Noncontiguous first-party page count")
        if page.get("type") == "STANDARD":
            if page.get("promotionId") is not None:
                raise ValueError("Unexpected original flyer page type")
            promotion_id = None
        elif page.get("type") == "PROMOTION":
            promotion_id = page.get("promotionId")
            if not isinstance(promotion_id, str) or not UUID.fullmatch(promotion_id):
                raise ValueError("Unexpected separate promotional page")
        else:
            raise ValueError("Unexpected original flyer page type")
        for quality, field in (("normal", "image"), ("large", "zoom")):
            if not _image_source(page.get(field), number, quality,
                                 flyer_id=flyer_id, promotion_id=promotion_id):
                raise ValueError(f"Untrusted page {number} {quality} original URL")
    return pages, flyer_id, start, end


def capture(*, open_url=urlopen, now=None):
    """Read original publisher API and every JPEG before any output write."""
    clock = now or datetime.now(timezone.utc)
    if clock.tzinfo is None or clock.utcoffset() is None:
        raise ValueError("UTC-aware clock required")
    clock = clock.astimezone(timezone.utc)
    landing = _read(SOURCE, MAX_HTML, "text/html", open_url=open_url)
    identifier = _discover_identifier(unescape(landing.decode("utf-8", "strict")))
    viewer = _viewer_url(identifier)
    api = _api_url(identifier)
    source_sha = _verify_store(landing, viewer)
    api_raw = _read(api, MAX_JSON, "application/json", open_url=open_url)
    published, flyer_id, valid_from, valid_until = _verify_api(api_raw, viewer)
    today = clock.astimezone(ZoneInfo("Europe/Berlin")).date()
    if today > valid_until:
        raise ValueError("Edition capture window has ended")
    if today < valid_from - timedelta(days=1):
        raise ValueError("Edition capture window has not started")
    files, pages, total = {}, [], 0
    for number, page in enumerate(published, 1):
        row = {"number": number}
        for quality, field in (("normal", "image"), ("large", "zoom")):
            url = page[field]
            data = _read(url, MAX_IMAGE, "image/jpeg", open_url=open_url)
            total += len(data)
            if total > MAX_TOTAL:
                raise ValueError("Unbounded Kaufland source capture")
            rel = f"pages/{quality}/bk_{number:02d}.jpg"
            files[rel] = data
            row[quality] = {
                "source_url": url, "path": rel, "bytes": len(data),
                "sha256": sha256(data).hexdigest(),
            }
        pages.append(row)
    # The landing page furniture rotates between reads, so its raw bytes
    # are not stable across a long capture; the binding facts must be:
    # the same discovered flyer and the same store/viewer verification.
    landing_again = _read(SOURCE, MAX_HTML, "text/html", open_url=open_url)
    if _discover_identifier(unescape(landing_again.decode("utf-8", "strict"))) != identifier:
        raise ValueError("Kaufland market source rotated during capture")
    _verify_store(landing_again, viewer)
    fresh_api = _read(api, MAX_JSON, "application/json", open_url=open_url)
    _verify_api(fresh_api, viewer)
    if fresh_api != api_raw:
        raise ValueError("Kaufland flyer API rotated during capture")
    for number in (1, len(published)):
        for quality, field in (("normal", "image"), ("large", "zoom")):
            rel = f"pages/{quality}/bk_{number:02d}.jpg"
            if _read(published[number - 1][field], MAX_IMAGE, "image/jpeg", open_url=open_url) != files[rel]:
                raise ValueError("Publisher original image rotated during capture")
    return {
        "schema": "kaufland_aplerbeck_immutable_page_capture_v1",
        "retailer": "kaufland", "store_id": STORE, "source_flyer_id": flyer_id,
        "scope": "family_primary_kaufland", "source_page": SOURCE,
        "source_html_sha256": source_sha, "api_json_sha256": sha256(api_raw).hexdigest(),
        "viewer_url": viewer, "flyer_identifier": identifier,
        "valid_from": valid_from.isoformat(), "valid_until": valid_until.isoformat(),
        "page_count": len(published), "pages": pages, "observed_at": clock.isoformat(),
        "expires_at": (clock + timedelta(days=30)).isoformat(),
        "state": "candidate_only_unregistered", "publisher_urls_may_rotate": True,
        "pdf_retained": False, "publication_authorized": False,
    }, files


def save_new_output(directory, meta, files):
    """Single exclusive write phase. A failed partial capture must be inspected;
    no automatic retry, deletion, overwrite or rollback."""
    directory = Path(directory)
    if not directory.is_absolute():
        raise ValueError("Absolute output directory required")
    parent = directory.parent
    if (not parent.is_dir() or parent.is_symlink()
            or directory.exists() or directory.is_symlink()):
        raise ValueError("Unsafe or existing capture destination")
    if set(files) != {
        f"pages/{quality}/bk_{page:02d}.jpg"
        for page in range(1, meta["page_count"] + 1) for quality in QUALITIES
    }:
        raise ValueError("Incomplete or unexpected captured file set")
    for info in meta["pages"]:
        for quality in QUALITIES:
            item = info[quality]
            raw = files[item["path"]]
            if sha256(raw).hexdigest() != item["sha256"] or len(raw) != item["bytes"]:
                raise ValueError("Manifest does not match source bytes")
    manifest_raw = (json.dumps(meta, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode()
    if len(manifest_raw) > MAX_MANIFEST:
        raise ValueError("Oversized candidate manifest")
    os.mkdir(directory, 0o700)
    for quality in QUALITIES:
        (directory / "pages" / quality).mkdir(parents=True, mode=0o700)
    for relative, raw in sorted(files.items()):
        target = directory / relative
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o400)
        with os.fdopen(fd, "wb") as file:
            file.write(raw)
            file.flush()
            os.fsync(file.fileno())
    final = directory / "capture.json"
    fd = os.open(final, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o400)
    with os.fdopen(fd, "wb") as file:
        file.write(manifest_raw)
        file.flush()
        os.fsync(file.fileno())
    print("KAUFLAND_CAPTURE_DIR=" + str(directory))
    print("KAUFLAND_CAPTURE_MANIFEST_SHA256=" + sha256(manifest_raw).hexdigest())
    print(f"KAUFLAND_PAGES_CAPTURED={meta['page_count']} IMAGE_FILES={2 * meta['page_count']}")
    print("ACTIVATION=NOT_PERFORMED DB=UNCHANGED DEPLOY=UNCHANGED")


def main():
    ap = argparse.ArgumentParser(description="Kaufland Aplerbeck candidate-only weekly first-party capture")
    ap.add_argument("--output-dir", type=Path, required=True,
                    help="Absolute, new, exclusive owner-authorized capture directory")
    args = ap.parse_args()
    if not args.output_dir.is_absolute():
        ap.error("Absolute output directory required")
    if args.output_dir.exists() or args.output_dir.is_symlink():
        ap.error("Output already exists: no retries or overwrite")
    metadata, assets = capture()
    save_new_output(args.output_dir, metadata, assets)


if __name__ == "__main__":
    main()
