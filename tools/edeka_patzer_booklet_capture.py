"""One-shot, owner-LIVE-gated EDEKA Patzer page-image evidence acquisition.

This code does NOT run from the API, cron, workflows or a collector.
EDEKA's normal/large image URLs are unversioned and can rotate weekly:
NEVER publish those mutable URLs as a verified historical publication.
Capture the current week's original pages (count discovered from the
publisher at capture time), bind SHA256 and retain <=30 days.
"""
import argparse
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from html import unescape
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
from urllib.error import HTTPError
from urllib.parse import urljoin, urlsplit
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

MARKET = "071897"
MAX_PAGES = 200
MIN_PAGES = 4
SOURCE = "https://www.edeka.de/maerkte/071897/prospekte/"
VIEWER = "https://blaetterkatalog.edeka.de/RHEINRUHR/1897/index.html"
ASSET_BASE = "https://blaetterkatalog.edeka.de/RHEINRUHR/1897/blaetterkatalog/"
QUALITIES = ("normal", "large")
MAX_HTML = 4 * 1024 * 1024
MAX_IMAGE = 6 * 1024 * 1024
MAX_TOTAL = 100 * 1024 * 1024
HEADER = {"User-Agent": "Hermes-Deals-EDEKA-first-party-evidence/1", "Accept-Language": "de-DE"}


def image_url(page, quality):
    if type(page) is not int or not 1 <= page <= MAX_PAGES or quality not in QUALITIES:
        raise ValueError("Untrusted EDEKA page request")
    return f"{ASSET_BASE}{quality}/bk_{page}.jpg"


class _IframeFinder(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.sources = []

    def handle_starttag(self, tag, attrs):
        if tag == "iframe":
            values = dict(attrs)
            for key in ("src", "data-src"):
                if values.get(key):
                    self.sources.append(urljoin(SOURCE, values[key]))


def _read(url, limit, content_type, *, open_url=urlopen):
    req = Request(url, headers=HEADER)
    with open_url(req, timeout=30) as reply:
        actual = urlsplit(reply.url)
        expected = urlsplit(url)
        if (reply.status != 200 or actual.scheme != "https"
                or actual.netloc != expected.netloc
                or actual.path != expected.path
                or actual.query != expected.query
                or actual.fragment):
            raise ValueError("Unexpected redirect or EDEKA HTTP status")
        media = reply.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        if media != content_type:
            raise ValueError("Unexpected EDEKA content type")
        advertised = reply.headers.get("Content-Length")
        if advertised and (not advertised.isdigit() or int(advertised) > limit):
            raise ValueError("Unbounded source body")
        raw = reply.read(limit + 1)
    if not raw or len(raw) > limit:
        raise ValueError("Empty or oversized source body")
    if content_type == "image/jpeg" and not (
        len(raw) > 256 and raw.startswith(b"\xff\xd8\xff") and raw.endswith(b"\xff\xd9")
    ):
        raise ValueError("Invalid or truncated EDEKA JPEG")
    return raw


def _verify_landing(raw):
    doc = unescape(raw.decode("utf-8", "strict"))
    parser = _IframeFinder()
    parser.feed(doc)
    # The source HTML can have a separate SUUPER catalogue. Match *only*
    # the exact weekly iframe for EDEKA Patzer, never a different market.
    if VIEWER not in parser.sources or parser.sources.count(VIEWER) != 1:
        raise ValueError("EDEKA Patzer weekly viewer not uniquely identified")
    if (not re.search(r"EDEKA\s+Patzer", doc, re.IGNORECASE)
            or "071897" not in doc):
        raise ValueError("Unbound EDEKA market")
    # The validity window is read from the landing page's own weekly
    # header; a weekly edition spans at most 6 days (Mon-Sat).
    text = re.sub(r"<[^>]+>", " ", doc)
    match = re.search(
        r"Gültig\s+vom\s+(\d{2})\.(\d{2})\.(\d{4})\s*"
        r"(?:bis(?:\s+zum)?|–|-)\s*(\d{2})\.(\d{2})\.(\d{4})",
        text, re.IGNORECASE)
    if not match:
        raise ValueError("EDEKA week validity not proven")
    d1, m1, y1, d2, m2, y2 = (int(part) for part in match.groups())
    try:
        from datetime import date as _date
        valid_from, valid_until = _date(y1, m1, d1), _date(y2, m2, d2)
    except ValueError as exc:
        raise ValueError("EDEKA week validity not proven") from exc
    if valid_until < valid_from or (valid_until - valid_from).days > 6:
        raise ValueError("EDEKA week validity not proven")
    return sha256(raw).hexdigest(), valid_from, valid_until


def capture(*, open_url=urlopen, now=None):
    """Entire source acquisition happens before any output file is created."""
    clock = now or datetime.now(timezone.utc)
    if clock.tzinfo is None or clock.utcoffset() is None:
        raise ValueError("UTC-aware capture timestamp required")
    clock = clock.astimezone(timezone.utc)
    landing = _read(SOURCE, MAX_HTML, "text/html", open_url=open_url)
    landing_sha, valid_from, valid_until = _verify_landing(landing)
    today = clock.astimezone(ZoneInfo("Europe/Berlin")).date()
    if today > valid_until:
        raise ValueError("Edition capture window has ended")
    if today < valid_from - timedelta(days=1):
        raise ValueError("Edition capture window has not started")
    files = {}
    pages = []
    total = 0
    number = 0
    while number < MAX_PAGES:
        candidate = number + 1
        try:
            first = _read(image_url(candidate, "normal"), MAX_IMAGE,
                          "image/jpeg", open_url=open_url)
        except HTTPError as exc:
            if exc.code in (403, 404):
                break
            raise
        item = {"number": candidate}
        for quality in QUALITIES:
            url = image_url(candidate, quality)
            raw = first if quality == "normal" else _read(
                url, MAX_IMAGE, "image/jpeg", open_url=open_url)
            total += len(raw)
            if total > MAX_TOTAL:
                raise ValueError("Unbounded EDEKA source capture")
            rel = f"pages/{quality}/bk_{candidate:02d}.jpg"
            files[rel] = raw
            item[quality] = {
                "source_url": url, "path": rel,
                "bytes": len(raw), "sha256": sha256(raw).hexdigest(),
            }
        pages.append(item)
        number = candidate
    if number < MIN_PAGES:
        raise ValueError("EDEKA source page coverage implausible")
    page_count = number
    # The unversioned publisher path may change during the crawl.
    # Recheck both covers at the end; no mixed edition is released on drift.
    for number in (1, page_count):
        for quality in QUALITIES:
            rel = f"pages/{quality}/bk_{number:02d}.jpg"
            if _read(image_url(number, quality), MAX_IMAGE, "image/jpeg", open_url=open_url) != files[rel]:
                raise ValueError("EDEKA source rotated during capture")
    meta = {
        "schema": "edeka_patzer_immutable_page_capture_v1",
        "retailer": "edeka", "public_market_code": MARKET,
        "source_market_id": "587881", "scope": "family_primary_edeka",
        "source_page": SOURCE, "source_html_sha256": landing_sha,
        "viewer_url": VIEWER, "valid_from": valid_from.isoformat(),
        "valid_until": valid_until.isoformat(), "page_count": page_count, "pages": pages,
        "observed_at": clock.isoformat(),
        "expires_at": (clock + timedelta(days=30)).isoformat(),
        "state": "candidate_only_unregistered",
        "publisher_urls_may_rotate": True,
        "pdf_retained": False, "publication_authorized": False,
    }
    return meta, files


def save_new_output(directory, meta, files):
    """Single exclusive write phase. A failed partial capture must be inspected;
    no automatic retry, deletion, overwrite or rollback."""
    directory = Path(directory)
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
    print("EDEKA_CAPTURE_DIR=" + str(directory))
    print("EDEKA_CAPTURE_MANIFEST_SHA256=" + sha256(manifest_raw).hexdigest())
    print(f"EDEKA_PAGES_CAPTURED={meta['page_count']} IMAGE_FILES={2 * meta['page_count']}")
    print("ACTIVATION=NOT_PERFORMED DB=UNCHANGED DEPLOY=UNCHANGED")


def main():
    ap = argparse.ArgumentParser(description="EDEKA Patzer candidate-only weekly first-party capture")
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
