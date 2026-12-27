"""Fail-closed local image reader for separately registered EDEKA Patzer capture.

Source-only: no collector, HTTP fetch, file mutation, or implicit activation.
The upstream page URLs rotate; serve only locally SHA256-checked bytes.
"""
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlencode
import json
import os
import re
import stat

from app.settings import get_settings

SCHEMA = "edeka_patzer_immutable_page_capture_v1"
SOURCE = "https://www.edeka.de/maerkte/071897/prospekte/"
VIEWER = "https://blaetterkatalog.edeka.de/RHEINRUHR/1897/index.html"
IMAGE_BASE = "https://blaetterkatalog.edeka.de/RHEINRUHR/1897/blaetterkatalog/"
# First registered capture (week 45) identity, retained for historical
# fixtures. Live verification derives the validity window and page count
# from the registered capture itself; a weekly window spans at most 6 days.
START, END = date(2026, 11, 2), date(2026, 11, 7)
COUNT = 34
MAX_PAGES = 200
MAX_WINDOW_DAYS = 6


def _meta_window(meta):
    try:
        start = date.fromisoformat(meta["valid_from"])
        end = date.fromisoformat(meta["valid_until"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("Invalid capture validity window") from exc
    if end < start or (end - start).days > MAX_WINDOW_DAYS:
        raise ValueError("Invalid capture validity window")
    return start, end
QUALITIES = ("normal", "large")
SHA = re.compile(r"[0-9a-f]{64}\Z")
MAX_MANIFEST = 256 * 1024
MAX_IMAGE = 6 * 1024 * 1024
MAX_TOTAL = 100 * 1024 * 1024
UNAVAILABLE = {"state": "unavailable", "offers": [],
               "message": "Reģistrētās EDEKA Patzer bukleta lapas pašlaik nevar pārbaudīt."}


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate metadata key")
        result[key] = value
    return result


def _read_file(root: Path, components: tuple[str, ...], limit: int) -> bytes:
    """Open only bounded, fixed-path regular files without following symlinks."""
    if not root.is_absolute() or root.is_symlink() or not root.is_dir():
        raise ValueError("Untrusted EDEKA evidence root")
    flags = os.O_RDONLY | os.O_NOFOLLOW
    directory = os.open(root, flags | os.O_DIRECTORY)
    try:
        for component in components[:-1]:
            if component in (".", "..") or not re.fullmatch(r"[a-zA-Z0-9_.-]+", component):
                raise ValueError("Invalid directory component")
            child = os.open(component, flags | os.O_DIRECTORY, dir_fd=directory)
            os.close(directory)
            directory = child
        name = components[-1]
        if name in (".", "..") or not re.fullmatch(r"[a-zA-Z0-9_.-]+", name):
            raise ValueError("Invalid file component")
        fd = os.open(name, flags, dir_fd=directory)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= limit:
                raise ValueError("Not a bounded regular source file")
            data = stream.read(limit + 1)
        if len(data) != info.st_size:
            raise ValueError("Source file changed during read")
        return data
    finally:
        os.close(directory)


def _asset(root, number, quality, entry):
    raw = _read_file(root, ("pages", quality, f"bk_{number:02d}.jpg"), MAX_IMAGE)
    if (len(raw) != entry["bytes"] or sha256(raw).hexdigest() != entry["sha256"]
            or not raw.startswith(b"\xff\xd8\xff") or not raw.endswith(b"\xff\xd9")):
        raise ValueError("Tampered or truncated EDEKA JPEG")
    return raw


def _manifest(root, digest, clock, *, verify_all):
    if not isinstance(digest, str) or not SHA.fullmatch(digest):
        raise ValueError("Missing exact SHA256 registration")
    if clock.tzinfo is None or clock.utcoffset() is None:
        raise ValueError("Invalid clock")
    raw = _read_file(root, ("capture.json",), MAX_MANIFEST)
    if sha256(raw).hexdigest() != digest:
        raise ValueError("Capture manifest digest mismatch")
    meta = json.loads(raw, object_pairs_hook=_unique)
    if not isinstance(meta, dict):
        raise ValueError("Invalid manifest")
    expected = {
        "schema": SCHEMA, "retailer": "edeka", "public_market_code": "071897",
        "source_market_id": "587881", "scope": "family_primary_edeka",
        "source_page": SOURCE, "viewer_url": VIEWER,
        "state": "candidate_only_unregistered",
        "publisher_urls_may_rotate": True, "pdf_retained": False,
        "publication_authorized": False,
    }
    if any(type(meta.get(k)) is not type(v) or meta.get(k) != v for k, v in expected.items()):
        raise ValueError("Wrong market, edition or source provenance")
    html_sha = meta.get("source_html_sha256")
    if not isinstance(html_sha, str) or not SHA.fullmatch(html_sha):
        raise ValueError("Missing source HTML digest")
    observed = datetime.fromisoformat(meta["observed_at"].replace("Z", "+00:00"))
    expires = datetime.fromisoformat(meta["expires_at"].replace("Z", "+00:00"))
    if (observed.tzinfo is None or expires.tzinfo is None or observed > clock
            or expires <= clock or expires != observed + timedelta(days=30)):
        raise ValueError("Invalid or expired image retention")
    _meta_window(meta)
    count = meta.get("page_count")
    if type(count) is not int or not 1 <= count <= MAX_PAGES:
        raise ValueError("Invalid verified page count")
    pages = meta.get("pages")
    if not isinstance(pages, list) or len(pages) != count:
        raise ValueError("Incomplete page coverage")
    total = 0
    for number, row in enumerate(pages, 1):
        if not isinstance(row, dict) or type(row.get("number")) is not int or row["number"] != number:
            raise ValueError("Noncontiguous pages")
        for quality in QUALITIES:
            item = row.get(quality)
            if (not isinstance(item, dict)
                    or item.get("path") != f"pages/{quality}/bk_{number:02d}.jpg"
                    or item.get("source_url") != f"{IMAGE_BASE}{quality}/bk_{number}.jpg"):
                raise ValueError("Wrong original image source or path")
            size, check = item.get("bytes"), item.get("sha256")
            if (type(size) is not int or not 256 < size <= MAX_IMAGE
                    or not isinstance(check, str) or not SHA.fullmatch(check)):
                raise ValueError("Invalid image integrity metadata")
            total += size
            if total > MAX_TOTAL:
                raise ValueError("Oversized original capture")
            if verify_all:
                _asset(root, number, quality, item)
    return meta, pages


def _root(root):
    return Path(root) if root is not None else get_settings().raw_snapshot_dir / "edeka-booklets"


def _digest(sha):
    return sha if sha is not None else os.environ.get("EDEKA_PATZER_CAPTURE_SHA256")


def _href(day, number):
    return "/ui/home/?" + urlencode({"view": "booklets", "date": day.isoformat(),
                                     "page": number, "retailer": "edeka"})


def _url(number, quality):
    return f"/ui/home/booklet-assets/edeka/{quality}/{number}"


def read_verified_edeka_booklet(day: date, page: int = 1, *, root=None,
                                manifest_sha256=None, now=None):
    if type(day) is not date or type(page) is not int or not 1 <= page <= 200:
        raise ValueError("Invalid EDEKA selected page/date")
    digest = _digest(manifest_sha256)
    if not digest:
        return None
    try:
        meta, pages = _manifest(_root(root), digest,
                                now or datetime.now(timezone.utc), verify_all=True)
        start, end = _meta_window(meta)
        count = len(pages)
        if not start <= day <= end:
            return None
        if page > count:
            return {"state": "missing_page", "offers": [],
                    "message": "Šāda lapa bukletā nav pieejama."}
        return {
            "state": "ready", "offers": [], "page": page, "page_count": count,
            "image_url": _url(page, "normal"), "source_url": VIEWER,
            "store_name": "EDEKA Patzer · Eichwaldstraße 5–7, Dortmund-Wickede",
            "valid_label": f"{start:%d.%m.%Y}–{end:%d.%m.%Y}", "swipeable": True,
            "pages": [
                {"number": n, "href": _href(day, n), "image_url": _url(n, "normal"),
                 "zoom_image_url": _url(n, "large")} for n in range(1, len(pages) + 1)
            ],
            "previous_href": _href(day, page - 1) if page > 1 else None,
            "next_href": _href(day, page + 1) if page < count else None,
        }
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError):
        return dict(UNAVAILABLE)

def verified_edeka_booklet_window(*, root=None, manifest_sha256=None, now=None):
    """Validity window of the registered edition, or None when unregistered.

    The booklet view uses this only to resolve a gap day to the edition's own
    start day; page reads still validate the manifest against the day given.
    """
    digest = _digest(manifest_sha256)
    if not digest:
        return None
    try:
        meta, _pages = _manifest(_root(root), digest,
                                 now or datetime.now(timezone.utc), verify_all=True)
        return _meta_window(meta)
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError):
        return None


def read_verified_edeka_image(number: int, quality: str, *, root=None,
                              manifest_sha256=None, now=None):
    if type(number) is not int or not 1 <= number <= MAX_PAGES or quality not in QUALITIES:
        raise ValueError("Invalid EDEKA image selection")
    digest = _digest(manifest_sha256)
    if not digest:
        raise ValueError("EDEKA booklet not registered")
    directory = _root(root)
    _meta, pages = _manifest(directory, digest, now or datetime.now(timezone.utc),
                             verify_all=False)
    if number > len(pages):
        raise ValueError("Invalid EDEKA image selection")
    return _asset(directory, number, quality, pages[number - 1][quality])
