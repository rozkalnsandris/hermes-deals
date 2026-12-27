"""Fail-closed local image reader for separately registered Kaufland Dortmund-Aplerbeck capture.

Source-only: no collector, HTTP fetch, file mutation, or implicit activation.
The upstream page URLs rotate; serve only locally SHA256-checked bytes.
"""
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlencode, urlsplit
import base64
import binascii
import json
import os
import re
import stat

from app.settings import get_settings

SCHEMA = "kaufland_aplerbeck_immutable_page_capture_v1"
SOURCE = "https://filiale.kaufland.de/service/filiale/dortmund-aplerbeck-1503.html"
VIEWER = "https://leaflets.kaufland.com/de-DE/DE_de_KDZ1_1503_D45/ar/1503"
IMAGE_BASE = "https://imgproxy.leaflets.schwarz/"
PROMOTION_ORIGINAL = "s3://leaflets/flyer_promotions/01a17c12-30f4-7598-8e9f-60efaead0abe/image_1457x2400_10-29-2026_10-43-26.jpg"
# First registered capture (week 45) identity, retained for historical
# fixtures. Live verification derives the flyer id, validity window and
# page count from the registered capture itself. A normal weekly window
# spans 7 days, but holiday editions legitimately run up to two weeks
# (the 2026 Christmas/New Year flyer D53-P: 2026-12-25 to 2027-01-02),
# so the plausibility bound is 13 days — the same bound the capture
# tool enforces (tools/kaufland_aplerbeck_booklet_capture.py). The two
# must stay equal, otherwise a capture the tool accepts is installed
# but never served (observed 2026-12-27: refresh verify failed and
# rolled all three retailers back).
FLYER_ID = "01a1831f-2f9c-7e3d-96ff-72c3cf783f80"
START, END = date(2026, 11, 1), date(2026, 11, 7)
COUNT = 69
MAX_PAGES = 200
MAX_WINDOW_DAYS = 13
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")
PROMOTION_PATH = re.compile(
    r"s3://leaflets/flyer_promotions/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-"
    r"[0-9a-f]{4}-[0-9a-f]{12}/image_\d+x\d+_\d{2}-\d{2}-\d{4}_\d{2}-\d{2}-\d{2}\.jpg\Z")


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
               "message": "Reģistrētās Kaufland Dortmund-Aplerbeck bukleta lapas pašlaik nevar pārbaudīt."}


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
        raise ValueError("Untrusted KAUFLAND evidence root")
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


def _decoded_original(url):
    """Return the decoded first-party s3 original behind an imgproxy URL."""
    if not isinstance(url, str) or len(url) > 700:
        return None
    try:
        parsed = urlsplit(url)
        if (parsed.scheme != "https" or parsed.netloc != "imgproxy.leaflets.schwarz"
                or parsed.query or parsed.fragment or parsed.username or parsed.password):
            return None
        parts = parsed.path.lstrip("/").split("/")
        if len(parts) != 4 or parts[2] != "g:no":
            return None
        if (not re.fullmatch(r"[A-Za-z0-9_-]{40,64}", parts[0])
                or not re.fullmatch(r"[A-Za-z0-9_-]+\.jpg", parts[3])):
            return None
        token = parts[3].removesuffix(".jpg")
        return base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)).decode("ascii")
    except (ValueError, UnicodeError, TypeError, binascii.Error):
        return None


def _valid_image_url(url, number, quality=None, *, flyer_id=FLYER_ID):
    # The publisher's original page numbering does not follow the API list
    # position (spreads and inserts shift it), so a standard page is bound
    # by flyer identity, not by an exact page number; the caller enforces
    # that both qualities decode to one original and that originals are
    # unique across pages. Promotion pages carry their own originals.
    if not isinstance(url, str) or len(url) > 700:
        return False
    try:
        parsed = urlsplit(url)
        parts = parsed.path.lstrip("/").split("/")
        if len(parts) != 4:
            return False
        raw = _decoded_original(url)
        if raw is None:
            return False
        if re.fullmatch(
                rf"s3://leaflets/images/{re.escape(flyer_id)}/page-[0-9]+_[0-9a-f]{{32}}\.png",
                raw):
            sizes = {"normal": "rs:fit:1200:1200:1", "large": "rs:fit:2400:2400:1"}
        elif PROMOTION_PATH.fullmatch(raw):
            sizes = {"normal": "rs:fill:729:1200:1", "large": "rs:fill:1458:2400:1"}
        else:
            return False
        return parts[1] in ([sizes[quality]] if quality in sizes else list(sizes.values()))
    except (ValueError, UnicodeError, TypeError, binascii.Error):
        return False


def _asset(root, number, quality, entry):
    raw = _read_file(root, ("pages", quality, f"bk_{number:02d}.jpg"), MAX_IMAGE)
    if (len(raw) != entry["bytes"] or sha256(raw).hexdigest() != entry["sha256"]
            or not raw.startswith(b"\xff\xd8\xff") or not raw.endswith(b"\xff\xd9")):
        raise ValueError("Tampered or truncated KAUFLAND JPEG")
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
        "schema": SCHEMA, "retailer": "kaufland", "store_id": "1503",
        "scope": "family_primary_kaufland",
        "source_page": SOURCE,
        "state": "candidate_only_unregistered",
        "publisher_urls_may_rotate": True, "pdf_retained": False,
        "publication_authorized": False,
    }
    if any(type(meta.get(k)) is not type(v) or meta.get(k) != v for k, v in expected.items()):
        raise ValueError("Wrong market, edition or source provenance")
    flyer_id = meta.get("source_flyer_id")
    if not isinstance(flyer_id, str) or not UUID.fullmatch(flyer_id):
        raise ValueError("Unbound flyer identity")
    viewer = meta.get("viewer_url")
    if (not isinstance(viewer, str) or not re.fullmatch(
            r"https://leaflets\.kaufland\.com/de-DE/DE_de_KDZ1_1503_[A-Za-z0-9-]+/ar/1503",
            viewer)):
        raise ValueError("Unbound Kaufland viewer")
    _meta_window(meta)
    count = meta.get("page_count")
    if type(count) is not int or not 1 <= count <= MAX_PAGES:
        raise ValueError("Invalid verified page count")
    for key in ("source_html_sha256", "api_json_sha256"):
        digest_value = meta.get(key)
        if not isinstance(digest_value, str) or not SHA.fullmatch(digest_value):
            raise ValueError("Missing source provenance digest")
    observed = datetime.fromisoformat(meta["observed_at"].replace("Z", "+00:00"))
    expires = datetime.fromisoformat(meta["expires_at"].replace("Z", "+00:00"))
    if (observed.tzinfo is None or expires.tzinfo is None or observed > clock
            or expires <= clock or expires != observed + timedelta(days=30)):
        raise ValueError("Invalid or expired image retention")
    pages = meta.get("pages")
    if not isinstance(pages, list) or len(pages) != count:
        raise ValueError("Incomplete page coverage")
    total = 0
    originals = set()
    for number, row in enumerate(pages, 1):
        if not isinstance(row, dict) or type(row.get("number")) is not int or row["number"] != number:
            raise ValueError("Noncontiguous pages")
        decoded = None
        for quality in QUALITIES:
            item = row.get(quality)
            if (not isinstance(item, dict)
                    or item.get("path") != f"pages/{quality}/bk_{number:02d}.jpg"
                    or not _valid_image_url(item.get("source_url"), number, quality,
                                            flyer_id=flyer_id)):
                raise ValueError("Wrong original image source or path")
            original = _decoded_original(item["source_url"])
            if decoded is None:
                decoded = original
            elif original != decoded:
                raise ValueError("Page qualities bind different originals")
            size, check = item.get("bytes"), item.get("sha256")
            if (type(size) is not int or not 256 < size <= MAX_IMAGE
                    or not isinstance(check, str) or not SHA.fullmatch(check)):
                raise ValueError("Invalid image integrity metadata")
            total += size
            if total > MAX_TOTAL:
                raise ValueError("Oversized original capture")
            if verify_all:
                _asset(root, number, quality, item)
        if decoded in originals:
            raise ValueError("Duplicate original across pages")
        originals.add(decoded)
    return meta, pages


def _root(root):
    return Path(root) if root is not None else get_settings().raw_snapshot_dir / "kaufland-booklets"


def _digest(sha):
    return sha if sha is not None else os.environ.get("KAUFLAND_APLERBECK_CAPTURE_SHA256")


def _href(day, number):
    return "/ui/home/?" + urlencode({"view": "booklets", "date": day.isoformat(),
                                     "page": number, "retailer": "kaufland"})


def _url(number, quality):
    return f"/ui/home/booklet-assets/kaufland/{quality}/{number}"


def read_verified_kaufland_booklet(day: date, page: int = 1, *, root=None,
                                manifest_sha256=None, now=None):
    if type(day) is not date or type(page) is not int or not 1 <= page <= 200:
        raise ValueError("Invalid KAUFLAND selected page/date")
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
            "store_name": "Kaufland Dortmund-Aplerbeck · Aplerbecker Marktplatz 7–10, Dortmund",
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

def verified_kaufland_booklet_window(*, root=None, manifest_sha256=None, now=None):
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


def read_verified_kaufland_image(number: int, quality: str, *, root=None,
                              manifest_sha256=None, now=None):
    if type(number) is not int or not 1 <= number <= MAX_PAGES or quality not in QUALITIES:
        raise ValueError("Invalid KAUFLAND image selection")
    digest = _digest(manifest_sha256)
    if not digest:
        raise ValueError("KAUFLAND booklet not registered")
    directory = _root(root)
    _meta, pages = _manifest(directory, digest, now or datetime.now(timezone.utc),
                             verify_all=False)
    if number > len(pages):
        raise ValueError("Invalid KAUFLAND image selection")
    return _asset(directory, number, quality, pages[number - 1][quality])
