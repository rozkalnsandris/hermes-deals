"""Weekly ALDI Nord candidate capture for the booklet refresh pipeline.

Discovers the current ALDI Aktuell edition from the publisher's own
aldi-aktuell page: the iPaper viewer URL, the per-page image references
and the printed validity line. Downloads the edition PDF, cross-checks
the PDF page count against the discovered page references, verifies
every page image (Normal and Zoom) against the live iPaper redirect
target, and writes a candidate verified manifest plus a capture
identity record. Activation (install into the production raw dir and
env registration) is performed by tools/refresh_weekly_booklets.sh,
never by this tool.
"""
import argparse
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

SOURCE = "https://www.aldi-nord.de/prospekte/aldi-aktuell.html"
VIEWER_RE = re.compile(
    r"https://magazine\.aldi-nord\.de/aldi-nord/aldi-aktuell/([0-9]{4})/([A-Za-z0-9_-]{8,160})/")
VALIDITY_RE = re.compile(
    r"ALDI Aktuell Prospekt</strong>:\s*Montag\s+([0-9]{1,2})\.([0-9]{1,2})\."
    r"\s*bis\s+Samstag\s+([0-9]{1,2})\.([0-9]{1,2})\.")
SLUG_START_RE = re.compile(r"ab-montag-([0-9]{2})-([0-9]{2})")
UUID = r"[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}"
IMAGE_PATH = re.compile(rf"/iPaper/Papers/({UUID})/Pages/(\d+)/(Normal|Zoom)\.jpg\Z")
MAX_HTML = 5 * 1024 * 1024
MAX_PAGES = 200
MAX_MANIFEST = 256 * 1024
PDF_LIMIT = 190 * 1024 * 1024
PDF_MIN = 1024
# The backend reader rejects publication windows longer than 14 days;
# a normal ALDI week is Mon-Sat (5 days difference). Keep a plausibility
# guard below the reader cap so absurd parsed windows fail here first.
MAX_WINDOW_DIFF_DAYS = 13
BERLIN = ZoneInfo("Europe/Berlin")
BROWSER_UA = "Mozilla/5.0 (X11; Linux aarch64) AppleWebKit/537.36"
IMAGE_HEADERS = {"Range": "bytes=0-7", "User-Agent": "Mozilla/5.0",
                 "Referer": "https://www.aldi-nord.de/prospekte.html"}


def _fetch(url, headers, limit, *, open_url):
    request = Request(url, headers=headers)
    with open_url(request, timeout=30) as response:
        if response.status != 200:
            raise ValueError(f"Unverified source status for {url}")
        chunks = []
        total = 0
        while True:
            block = response.read(1024 * 1024)
            if not block:
                break
            total += len(block)
            if total > limit:
                raise ValueError("Oversized source response")
            chunks.append(block)
    return b"".join(chunks)


def resolve_window(start_day, start_month, end_day, end_month, today):
    """Resolve day/month-only publisher dates to the one plausible window.

    ALDI prints only "Montag 28.12. bis Samstag 2.1."; the year follows
    from the reference day. Exactly one candidate window must contain
    the near future: the edition may start up to 7 days ahead (Sunday
    preview of the Monday edition) and must not have ended yet.
    """
    candidates = []
    for year in (today.year - 1, today.year, today.year + 1):
        try:
            start = date(year, start_month, start_day)
            end_year = year + 1 if (end_month, end_day) < (start_month, start_day) else year
            end = date(end_year, end_month, end_day)
        except ValueError:
            continue
        if start.weekday() != 0 or end.weekday() != 5:
            continue
        if not 0 <= (end - start).days <= MAX_WINDOW_DIFF_DAYS:
            continue
        if start <= today + timedelta(days=7) and end >= today:
            candidates.append((start, end))
    if len(candidates) != 1:
        raise ValueError("Publisher validity window is not uniquely resolvable")
    return candidates[0]


def discover(html, today):
    """Extract viewer, page count and validity from the aldi-aktuell page."""
    viewers = {f"https://magazine.aldi-nord.de/aldi-nord/aldi-aktuell/{year}/{slug}/"
               for year, slug in VIEWER_RE.findall(html)}
    if len(viewers) != 1:
        raise ValueError("Expected exactly one ALDI edition viewer on the source page")
    viewer = viewers.pop()
    slug = urlsplit(viewer).path.rstrip("/").rsplit("/", 1)[-1]
    page_re = re.compile(
        r"https://ipaper\.ipapercms\.dk" + re.escape(urlsplit(viewer).path)
        + r"Image\.ashx\?PageNumber=([0-9]+)(?:&|\\u0026)ImageType=Normal")
    numbers = {int(n) for n in page_re.findall(html)}
    if not numbers or numbers != set(range(1, max(numbers) + 1)) or max(numbers) > MAX_PAGES:
        raise ValueError("Discovered ALDI page references are not a contiguous edition")
    match = VALIDITY_RE.search(html)
    if match is None:
        raise ValueError("Publisher validity line not found on the source page")
    sd, sm, ed, em = (int(group) for group in match.groups())
    start, end = resolve_window(sd, sm, ed, em, today)
    slug_start = SLUG_START_RE.search(slug)
    if slug_start is None or (int(slug_start.group(1)), int(slug_start.group(2))) != (start.day, start.month):
        raise ValueError("Viewer slug start date disagrees with the printed validity")
    return {"viewer_url": viewer, "page_count": max(numbers),
            "valid_from": start, "valid_until": end}


def validate_image_response(response, page, kind):
    """Validate CDN paper UUID, exact page/quality, media type and magic."""
    if response.status not in (200, 206):
        raise ValueError("Unverified page response status")
    if not response.headers.get("Content-Type", "").lower().startswith("image/jpeg"):
        raise ValueError("Unverified page response media")
    redirected = urlsplit(response.url)
    if (redirected.scheme != "https" or redirected.hostname != "cdn.ipaper.io"
            or redirected.port is not None or redirected.username
            or redirected.password or redirected.fragment):
        raise ValueError("Untrusted page redirect")
    match = IMAGE_PATH.fullmatch(redirected.path)
    if match is None or int(match.group(2)) != page or match.group(3) != kind:
        raise ValueError("Wrong edition page or image quality")
    if response.read(3) != b"\xff\xd8\xff":
        raise ValueError("Invalid JPEG body")
    return match.group(1)


def verified_asset(viewer, number, kind, *, open_url=urlopen):
    if type(number) is not int or not 1 <= number <= MAX_PAGES or kind not in ("Normal", "Zoom"):
        raise ValueError("Invalid page candidate")
    candidate = f"{viewer}Image.ashx?PageNumber={number}&ImageType={kind}"
    request = Request(candidate, headers=IMAGE_HEADERS)
    with open_url(request, timeout=25) as response:
        paper_id = validate_image_response(response, number, kind)
    return candidate, paper_id


def pdf_page_count(path):
    info = subprocess.run(["pdfinfo", str(path)], check=True, capture_output=True,
                          text=True, timeout=60)
    match = re.search(r"^Pages:\s*(\d+)\s*$", info.stdout, re.M)
    if not match:
        raise ValueError("pdfinfo did not report a page count")
    return int(match.group(1))


def _download_pdf(pdf_url, *, open_url):
    """Stream the edition PDF to a temp file; return (path, sha256, bytes)."""
    request = Request(pdf_url, headers={"User-Agent": BROWSER_UA,
                                        "Referer": "https://www.aldi-nord.de/prospekte.html"})
    digest = sha256()
    total = 0
    handle = tempfile.NamedTemporaryFile(prefix="aldi-booklet-", suffix=".pdf", delete=False)
    try:
        with open_url(request, timeout=120) as response:
            if response.status != 200:
                raise ValueError("Unverified PDF response status")
            first = True
            while True:
                block = response.read(1024 * 1024)
                if not block:
                    break
                if first and not block.startswith(b"%PDF-"):
                    raise ValueError("PDF magic mismatch")
                first = False
                total += len(block)
                if total > PDF_LIMIT:
                    raise ValueError("Oversized ALDI PDF")
                digest.update(block)
                handle.write(block)
        handle.flush()
        os.fsync(handle.fileno())
    except BaseException:
        handle.close()
        os.unlink(handle.name)
        raise
    handle.close()
    if total < PDF_MIN:
        raise ValueError("Suspiciously small ALDI PDF")
    return Path(handle.name), digest.hexdigest(), total


def capture(*, now=None, today=None, open_url=urlopen, page_counter=pdf_page_count):
    """Discover, download and verify; return (manifest_doc, meta, pdf_path)."""
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError("Naive capture clock")
    today = today or datetime.now(BERLIN).date()
    html = _fetch(SOURCE, {"User-Agent": BROWSER_UA}, MAX_HTML, open_url=open_url).decode("utf-8", "replace")
    found = discover(html, today)
    viewer = found["viewer_url"]
    pdf_url = viewer + "/GetPDF.ashx"
    pdf_path, pdf_sha, pdf_bytes = _download_pdf(pdf_url, open_url=open_url)
    try:
        if page_counter(pdf_path) != found["page_count"]:
            raise ValueError("PDF page count disagrees with the discovered page references")
        pages = []
        paper_id = None
        for number in range(1, found["page_count"] + 1):
            normal, normal_id = verified_asset(viewer, number, "Normal", open_url=open_url)
            zoom, zoom_id = verified_asset(viewer, number, "Zoom", open_url=open_url)
            if normal_id != zoom_id:
                raise ValueError("Page versions come from different editions")
            if paper_id is None:
                paper_id = normal_id
            elif paper_id != normal_id:
                raise ValueError("Mixed paper ID within one ALDI edition")
            pages.append({"number": number, "image_url": normal, "zoom_image_url": zoom})
    except BaseException:
        pdf_path.unlink(missing_ok=True)
        raise
    manifest = {
        "schema": "aldi_nord_verified_booklet_v1",
        "observed_at": now.isoformat(),
        "expires_at": (now + timedelta(days=30)).isoformat(),
        "publications": [{
            "scope": "national_unbound",
            "valid_from": found["valid_from"].isoformat(),
            "valid_until": found["valid_until"].isoformat(),
            "viewer_url": viewer,
            "pdf_url": pdf_url,
            "pdf_sha256": pdf_sha,
            "pdf_bytes": pdf_bytes,
            "page_count": found["page_count"],
            "pages": pages,
        }],
    }
    meta = {
        "retailer": "aldi",
        "valid_from": found["valid_from"].isoformat(),
        "valid_until": found["valid_until"].isoformat(),
        "page_count": found["page_count"],
        "source_flyer_id": paper_id,
        "viewer_url": viewer,
        "pdf_url": pdf_url,
        "pdf_sha256": pdf_sha,
        "pdf_bytes": pdf_bytes,
        "manifest_file": "verified-manifest.json",
        "observed_at": now.isoformat(),
    }
    return manifest, meta, pdf_path


def _write_exclusive(path, raw):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o400)
    with os.fdopen(fd, "wb") as file:
        file.write(raw)
        file.flush()
        os.fsync(file.fileno())


def save_new_output(directory, manifest, meta, pdf_path):
    manifest_raw = (json.dumps(manifest, ensure_ascii=False, sort_keys=True,
                               separators=(",", ":")) + "\n").encode()
    if len(manifest_raw) > MAX_MANIFEST:
        raise ValueError("Oversized candidate manifest")
    meta = {**meta, "manifest_sha256": sha256(manifest_raw).hexdigest()}
    capture_raw = (json.dumps(meta, ensure_ascii=False, sort_keys=True,
                              separators=(",", ":")) + "\n").encode()
    os.mkdir(directory, 0o700)
    pdf_name = f"aldi-nord-{meta['valid_from']}_{meta['valid_until']}.pdf"
    shutil.move(pdf_path, directory / pdf_name)
    os.chmod(directory / pdf_name, 0o400)
    _write_exclusive(directory / "verified-manifest.json", manifest_raw)
    _write_exclusive(directory / "capture.json", capture_raw)
    print("ALDI_CAPTURE_DIR=" + str(directory))
    print("ALDI_CAPTURE_MANIFEST_SHA256=" + sha256(manifest_raw).hexdigest())
    print(f"ALDI_PAGES_CAPTURED={meta['page_count']} IMAGE_VARIANTS_VERIFIED={2 * meta['page_count']}")
    print("ACTIVATION=NOT_PERFORMED DB=UNCHANGED DEPLOY=UNCHANGED")


def main():
    parser = argparse.ArgumentParser(
        description="ALDI Nord candidate-only weekly first-party booklet capture")
    parser.add_argument("--output-dir", type=Path, required=True,
                        help="Absolute, new, exclusive capture directory")
    args = parser.parse_args()
    if not args.output_dir.is_absolute():
        parser.error("Absolute output directory required")
    if args.output_dir.exists() or args.output_dir.is_symlink():
        parser.error("Output already exists: no retries or overwrite")
    manifest, meta, pdf_path = capture()
    save_new_output(args.output_dir, manifest, meta, pdf_path)


if __name__ == "__main__":
    main()
