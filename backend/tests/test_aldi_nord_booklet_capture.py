"""Synthetic, network-free ALDI Nord booklet capture boundary tests."""
from datetime import date, datetime, timezone
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import importlib.util
import json

import pytest

PATH = Path(__file__).resolve().parents[2] / "tools/aldi_nord_booklet_capture.py"
SPEC = importlib.util.spec_from_file_location("aldi_nord_booklet_capture", PATH)
assert SPEC and SPEC.loader
tool = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(tool)

CLOCK = datetime(2026, 12, 27, 10, 0, tzinfo=timezone.utc)
TODAY = date(2026, 12, 27)
VIEWER = ("https://magazine.aldi-nord.de/aldi-nord/aldi-aktuell/2026/"
          "2026cw53mopromotionaldi-angebote-ab-montag-28-12-1/")
PAPER = "4b092479-6e99-4574-9776-136ffbfff0ca"
PDF_BODY = b"%PDF-1.7\n" + b"0" * 2048
JPEG = b"\xff\xd8\xff\xe0" + b"1" * 64

_PAGE_REFS = "".join(
    f'"https://ipaper.ipapercms.dk/aldi-nord/aldi-aktuell/2026/'
    f'2026cw53mopromotionaldi-angebote-ab-montag-28-12-1/Image.ashx'
    f'?PageNumber={n}\\u0026ImageType=Normal"'
    for n in (1, 2, 3))
HTML = (
    f'<html><a href="{VIEWER}">Blättern</a>{_PAGE_REFS}'
    '<strong class="richtext--bold">ALDI Aktuell Prospekt</strong>: '
    'Montag 28.12. bis Samstag 2.1.</html>'
).encode()


class Response:
    def __init__(self, url, body, status=200, content_type="image/jpeg"):
        self.url = url
        self.status = status
        self.body = BytesIO(body)
        self.headers = {"Content-Type": content_type}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, size=-1):
        return self.body.read(size)


def fake(request, timeout, *, paper=PAPER, mixed=False, evil=False):
    url = request.full_url
    if url == tool.SOURCE:
        return Response(url, HTML, content_type="text/html")
    if url.endswith("GetPDF.ashx"):
        return Response(url, PDF_BODY, content_type="application/pdf")
    if "Image.ashx" in url:
        query = dict(pair.split("=") for pair in url.split("?", 1)[1].split("&"))
        number, kind = int(query["PageNumber"]), query["ImageType"]
        if evil:
            final = f"https://evil.example/iPaper/Papers/{paper}/Pages/{number}/{kind}.jpg"
        else:
            pid = "11111111-2222-3333-4444-555555555555" if mixed and number == 2 else paper
            final = f"https://cdn.ipaper.io/iPaper/Papers/{pid}/Pages/{number}/{kind}.jpg"
        return Response(final, JPEG)
    raise AssertionError(f"unexpected URL {url}")


def test_discover_current_edition_with_year_rollover():
    found = tool.discover(HTML.decode(), TODAY)
    assert found["viewer_url"] == VIEWER
    assert found["page_count"] == 3
    assert found["valid_from"] == date(2026, 12, 28)
    assert found["valid_until"] == date(2027, 1, 2)


def test_discover_rejects_ambiguity_and_gaps():
    two = HTML + b'<a href="https://magazine.aldi-nord.de/aldi-nord/aldi-aktuell/2026/2026cw52x-angebote-ab-montag-21-12/">x</a>'
    with pytest.raises(ValueError):
        tool.discover(two.decode(), TODAY)
    gap = HTML.replace(b"PageNumber=2", b"PageNumber=4")
    with pytest.raises(ValueError):
        tool.discover(gap.decode(), TODAY)
    with pytest.raises(ValueError):
        tool.discover(HTML.replace(b"Montag 28.12.", b"Montag 29.12.").decode(), TODAY)


def test_resolve_window_requires_a_current_edition():
    with pytest.raises(ValueError):
        tool.resolve_window(28, 12, 2, 1, date(2027, 3, 1))
    start, end = tool.resolve_window(28, 12, 2, 1, date(2026, 12, 30))
    assert (start, end) == (date(2026, 12, 28), date(2027, 1, 2))


def test_capture_builds_reader_ready_manifest(tmp_path):
    manifest, meta, pdf_path = tool.capture(
        now=CLOCK, today=TODAY, open_url=fake, page_counter=lambda path: 3)
    outdir = tmp_path / "aldi-capture"
    tool.save_new_output(outdir, manifest, meta, pdf_path)
    identity = json.loads((outdir / "capture.json").read_text())
    assert identity["valid_from"] == "2026-12-28"
    assert identity["valid_until"] == "2027-01-02"
    assert identity["page_count"] == 3
    assert identity["source_flyer_id"] == PAPER
    raw = (outdir / "verified-manifest.json").read_bytes()
    assert sha256(raw).hexdigest() == identity["manifest_sha256"]

    from app.aldi_verified_booklets import read_verified_aldi_booklet as reader
    result = reader(date(2026, 12, 28), 1, root=outdir,
                    manifest_sha256=identity["manifest_sha256"], now=CLOCK)
    assert result["state"] == "ready"
    assert result["page_count"] == 3
    assert result["valid_label"] == "28.12.2026–02.01.2027"
    assert reader(date(2026, 12, 27), 1, root=outdir,
                  manifest_sha256=identity["manifest_sha256"], now=CLOCK) is None


def test_capture_rejects_untrusted_redirect_and_mixed_papers():
    with pytest.raises(ValueError):
        tool.capture(now=CLOCK, today=TODAY,
                     open_url=lambda r, timeout: fake(r, timeout, evil=True),
                     page_counter=lambda path: 3)
    with pytest.raises(ValueError):
        tool.capture(now=CLOCK, today=TODAY,
                     open_url=lambda r, timeout: fake(r, timeout, mixed=True),
                     page_counter=lambda path: 3)


def test_capture_rejects_pdf_page_count_mismatch():
    with pytest.raises(ValueError):
        tool.capture(now=CLOCK, today=TODAY, open_url=fake,
                     page_counter=lambda path: 4)
