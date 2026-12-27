"""Network-free Kaufland Aplerbeck original-page reader tests."""
import base64
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import json
import pytest
from app import kaufland_verified_booklets as v
from app.kaufland_booklets import build_kaufland_booklet

DAY = date(2026, 11, 2)
CLOCK = datetime(2026, 11, 3, tzinfo=timezone.utc)


def url(number, quality="normal"):
    if number == 69:
        raw = v.PROMOTION_ORIGINAL
        size = "rs:fill:729:1200:1" if quality == "normal" else "rs:fill:1458:2400:1"
    else:
        raw = f"s3://leaflets/images/{v.FLYER_ID}/page-{number:02d}_{'a'*32}.png"
        size = "rs:fit:1200:1200:1" if quality == "normal" else "rs:fit:2400:2400:1"
    encoded = base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")
    return f"{v.IMAGE_BASE}{'X'*43}/{size}/g:no/{encoded}.jpg"


def corpus(tmp_path):
    root = tmp_path / "kaufland-booklets"
    root.mkdir()
    pages = []
    for n in range(1, v.COUNT + 1):
        row = {"number": n}
        for q in v.QUALITIES:
            folder = root / "pages" / q
            folder.mkdir(parents=True, exist_ok=True)
            raw = b"\xff\xd8\xff" + (f"{n}:{q}:".encode()*75) + b"\xff\xd9"
            (folder / f"bk_{n:02d}.jpg").write_bytes(raw)
            row[q] = {"path": f"pages/{q}/bk_{n:02d}.jpg",
                      "source_url": url(n, q), "bytes": len(raw),
                      "sha256": sha256(raw).hexdigest()}
        pages.append(row)
    meta = {
        "schema": v.SCHEMA, "retailer": "kaufland", "store_id": "1503",
        "source_flyer_id": v.FLYER_ID, "scope": "family_primary_kaufland",
        "source_page": v.SOURCE, "source_html_sha256": "a"*64,
        "api_json_sha256": "b"*64,
        "viewer_url": v.VIEWER, "valid_from": "2026-11-01", "valid_until": "2026-11-07",
        "state": "candidate_only_unregistered", "publisher_urls_may_rotate": True,
        "pdf_retained": False, "publication_authorized": False,
        "page_count": 69, "pages": pages,
        "observed_at": "2026-11-01T12:00:00+00:00",
        "expires_at": "2026-12-01T12:00:00+00:00",
    }
    return root, meta


def register(root, meta):
    body = (json.dumps(meta, sort_keys=True, separators=(",", ":"))+"\n").encode()
    (root/"capture.json").write_bytes(body)
    return sha256(body).hexdigest()


# First-party viewer source observed 2026-11-01; not synthetic identity.
OFFICIAL_PAGE_1 = (
    "https://imgproxy.leaflets.schwarz/"
    "S7tG5WlnTAEVYFxqy9nvsRLUdGVhlemsxYxGX2vCMgE/"
    "rs:fit:1200:1200:1/g:no/"
    "czM6Ly9sZWFmbGV0cy9pbWFnZXMvMDFhMTgzMWYtMmY5Yy03ZTNkLTk2ZmYtNzJjM2NmNzgzZjgwL3BhZ2UtMDFfYmQ4ZjBiZGI3MzQ2ZDQyMmJkNzQwZmY2MGQ1ZjI3Y2EucG5n.jpg"
)


def test_official_original_image_url_is_bound_to_flyer():
    assert v._valid_image_url(OFFICIAL_PAGE_1, 1)
    # Bound to the flyer identity, not to the list position: the
    # publisher original numbering shifts with spreads and inserts.
    assert not v._valid_image_url(
        OFFICIAL_PAGE_1, 1, flyer_id="01a27e2d-a1a4-7f3d-a040-f97b1df8dd01")


def test_signed_urls_bound_to_issue_and_quality():
    assert v._valid_image_url(url(1), 1)
    assert v._valid_image_url(url(1), 2)
    assert not v._valid_image_url(url(1, "normal"), 1, "large")
    assert v._valid_image_url(url(69, "normal"), 69, "normal")
    assert v._valid_image_url(url(69, "large"), 69, "large")
    assert not v._valid_image_url(url(69, "large"), 69, "normal")
    assert not v._valid_image_url(url(1).replace("imgproxy.leaflets.schwarz", "bad.example"), 1)


def test_unregistered_preserves_official_store_link(monkeypatch, tmp_path):
    monkeypatch.delenv("KAUFLAND_APLERBECK_CAPTURE_SHA256", raising=False)
    assert v.read_verified_kaufland_booklet(DAY, root=tmp_path) is None
    with pytest.raises(ValueError):
        v.read_verified_kaufland_image(1, "normal", root=tmp_path)
    assert build_kaufland_booklet(DAY, today=DAY)["state"] == "external_link"
    assert build_kaufland_booklet(date(2026, 10, 1), today=DAY)["state"] == "unavailable"


def test_registered_full_pages_navigation(tmp_path):
    root,meta=corpus(tmp_path)
    digest=register(root,meta)
    out=v.read_verified_kaufland_booklet(DAY,root=root,manifest_sha256=digest,now=CLOCK)
    assert out["state"]=="ready" and out["page_count"]==69 and out["offers"]==[]
    assert out["image_url"]=="/ui/home/booklet-assets/kaufland/normal/1"
    assert out["pages"][-1]["zoom_image_url"].endswith("/large/69")
    assert out["previous_href"] is None and "retailer=kaufland" in out["next_href"]
    assert v.read_verified_kaufland_booklet(DAY,page=69,root=root,manifest_sha256=digest,now=CLOCK)["next_href"] is None
    assert v.read_verified_kaufland_booklet(DAY,page=70,root=root,manifest_sha256=digest,now=CLOCK)["state"]=="missing_page"
    assert v.read_verified_kaufland_image(69,"large",root=root,manifest_sha256=digest,now=CLOCK)==(root/"pages/large/bk_69.jpg").read_bytes()


@pytest.mark.parametrize("field,bad",[
    ("store_id","1504"),("source_flyer_id","wrong"),("scope","wrong"),
    ("page_count",68),("valid_until","2026-11-15"),
    ("viewer_url","https://evil.example/"),("state","ready"),
    ("publication_authorized",True),("expires_at","2027-01-01T12:00:00+00:00"),
])
def test_wrong_source_or_expiry_fails_closed(tmp_path,field,bad):
    root,meta=corpus(tmp_path)
    meta[field]=bad
    assert v.read_verified_kaufland_booklet(DAY,root=root,manifest_sha256=register(root,meta),now=CLOCK)["state"]=="unavailable"


def test_page_source_tamper_and_symlink_fail_closed(tmp_path):
    root,meta=corpus(tmp_path)
    meta["pages"][0]["normal"]["source_url"]=url(2)
    assert v.read_verified_kaufland_booklet(DAY,root=root,manifest_sha256=register(root,meta),now=CLOCK)["state"]=="unavailable"
    meta["pages"][0]["normal"]["source_url"]=url(1)
    digest=register(root,meta)
    (root/"pages/large/bk_69.jpg").write_bytes(b"\xff\xd8\xff"+b"tampered"*60+b"\xff\xd9")
    assert v.read_verified_kaufland_booklet(DAY,root=root,manifest_sha256=digest,now=CLOCK)["state"]=="unavailable"
    alias=tmp_path/"alias"
    alias.symlink_to(root,target_is_directory=True)
    assert v.read_verified_kaufland_booklet(DAY,root=alias,manifest_sha256=digest,now=CLOCK)["state"]=="unavailable"


def test_registered_http_endpoint(tmp_path,monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import app
    root,meta=corpus(tmp_path)
    digest=register(root,meta)
    # Use the capture's historical clock, not the CI runner's wall clock.
    class CaptureClock(datetime):
        current = CLOCK

        @classmethod
        def now(cls, tz=None):
            return cls.current.astimezone(tz) if tz is not None else cls.current.replace(tzinfo=None)

    monkeypatch.setattr(v, "datetime", CaptureClock)
    monkeypatch.setattr(v,"_root",lambda given: root if given is None else given)
    monkeypatch.setenv("HERMES_HOUSEHOLD_UI_ENABLED","1")
    monkeypatch.delenv("KAUFLAND_APLERBECK_CAPTURE_SHA256",raising=False)
    url_path="/ui/home/booklet-assets/kaufland/large/69"
    with TestClient(app) as client:
        assert client.get(url_path).status_code==404
        monkeypatch.setenv("KAUFLAND_APLERBECK_CAPTURE_SHA256",digest)
        response=client.get(url_path)
        assert response.status_code==200
        assert response.content==(root/"pages/large/bk_69.jpg").read_bytes()
        assert response.headers["content-type"]=="image/jpeg"
        assert response.headers["cache-control"]=="private, no-store"
        assert response.headers["x-content-type-options"]=="nosniff"
        # The same registered asset must fail closed at the exact retention boundary.
        CaptureClock.current = datetime.fromisoformat(meta["expires_at"])
        assert client.get(url_path).status_code==404
        CaptureClock.current = CLOCK
        assert client.get(url_path).status_code==200
        assert client.get("/ui/home/booklet-assets/kaufland/normal/70").status_code==404
        monkeypatch.setenv("HERMES_HOUSEHOLD_UI_ENABLED","0")
        assert client.get(url_path).status_code==200


DEC_FLYER = "01a27e2d-a1a4-7f3d-a040-f97b1df8dd01"
DEC_VIEWER = "https://leaflets.kaufland.com/de-DE/DE_de_KDZ1_1503_D52-P/ar/1503"
DEC_PROMO = "01a29946-53b8-709d-a167-39b5c0ef3eb4"


def dec_url(number, quality="normal", *, promotion=False):
    if promotion:
        raw = (f"s3://leaflets/flyer_promotions/{DEC_PROMO}/"
               "image_1458x2400_12-21-2026_15-48-00.jpg")
        size = "rs:fill:729:1200:1" if quality == "normal" else "rs:fill:1458:2400:1"
    else:
        raw = f"s3://leaflets/images/{DEC_FLYER}/page-{number:03d}_{'d'*32}.png"
        size = "rs:fit:1200:1200:1" if quality == "normal" else "rs:fit:2400:2400:1"
    encoded = base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")
    return f"{v.IMAGE_BASE}{'Z'*43}/{size}/g:no/{encoded}.jpg"


def dec_corpus(tmp_path):
    root = tmp_path / "kaufland-dec"
    root.mkdir()
    pages = []
    for n in range(1, 6):
        row = {"number": n}
        for q in v.QUALITIES:
            folder = root / "pages" / q
            folder.mkdir(parents=True, exist_ok=True)
            raw = b"\xff\xd8\xff" + (f"dec{n}:{q}:".encode()*75) + b"\xff\xd9"
            (folder / f"bk_{n:02d}.jpg").write_bytes(raw)
            row[q] = {"path": f"pages/{q}/bk_{n:02d}.jpg",
                      "source_url": dec_url(n, q, promotion=(n == 2)),
                      "bytes": len(raw), "sha256": sha256(raw).hexdigest()}
        pages.append(row)
    meta = {
        "schema": v.SCHEMA, "retailer": "kaufland", "store_id": "1503",
        "source_flyer_id": DEC_FLYER, "scope": "family_primary_kaufland",
        "source_page": v.SOURCE, "source_html_sha256": "c"*64,
        "api_json_sha256": "d"*64, "viewer_url": DEC_VIEWER,
        "valid_from": "2026-12-19", "valid_until": "2026-12-24",
        "state": "candidate_only_unregistered", "publisher_urls_may_rotate": True,
        "pdf_retained": False, "publication_authorized": False,
        "page_count": 5, "pages": pages,
        "observed_at": "2026-12-23T12:00:00+00:00",
        "expires_at": "2027-01-22T12:00:00+00:00",
    }
    return root, meta


def test_registered_capture_for_another_week_is_served(tmp_path):
    root, meta = dec_corpus(tmp_path)
    digest = register(root, meta)
    clock = datetime(2026, 12, 23, 13, tzinfo=timezone.utc)
    out = v.read_verified_kaufland_booklet(
        date(2026, 12, 23), root=root, manifest_sha256=digest, now=clock)
    assert out["state"] == "ready" and out["page_count"] == 5
    assert out["valid_label"] == "19.12.2026–24.12.2026"
    assert v.read_verified_kaufland_booklet(
        date(2026, 12, 25), root=root, manifest_sha256=digest, now=clock) is None
    assert v.read_verified_kaufland_image(
        2, "large", root=root, manifest_sha256=digest, now=clock)


def test_registered_holiday_window_capture_is_served(tmp_path):
    # Production evidence 2026-12-27: flyer D53-P is published with
    # valid 2026-12-25 to 2027-01-02 (9 calendar days). The reader's
    # previous 7-day cap rejected the registered capture, so the
    # booklet never rendered and the refresh verify rolled back all
    # three retailers. The window bound must match the capture tool's.
    root, meta = corpus(tmp_path)
    meta["valid_from"] = "2026-12-25"
    meta["valid_until"] = "2027-01-02"
    meta["observed_at"] = "2026-12-27T12:00:00+00:00"
    meta["expires_at"] = "2027-01-26T12:00:00+00:00"
    digest = register(root, meta)
    clock = datetime(2026, 12, 27, 13, tzinfo=timezone.utc)
    out = v.read_verified_kaufland_booklet(
        date(2026, 12, 27), root=root, manifest_sha256=digest, now=clock)
    assert out["state"] == "ready" and out["page_count"] == 69
    assert out["valid_label"] == "25.12.2026–02.01.2027"
