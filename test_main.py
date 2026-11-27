"""本機測試（不需要真的 MongoDB）：pytest test_main.py"""

import io
import zipfile

import mongomock
import pytest
from fastapi.testclient import TestClient

import main  # noqa: E402

KEY = "test-key"


@pytest.fixture()
def client(monkeypatch):
    mc = mongomock.MongoClient()
    monkeypatch.setattr(main, "_client", mc)
    monkeypatch.setattr(main, "WRITE_KEY", KEY)
    return TestClient(main.app)


def entry(**kw):
    e = {
        "id": "11111111-2222-4333-8444-555555555555",
        "created_at_utc": "2026-11-30T07:02:00.000Z",
        "tz": "Asia/Seoul",
        "tz_offset_min": 540,
        "local_time": "2026-11-30 16:02",
        "slot": "afternoon",
        "source": "notification",
        "prompted_at_utc": "2026-11-30T06:50:00.000Z",
        "mood": 4,
        "fatigue": 3,
        "social": "others",
        "place": "street",
        "note": "明洞好冷, \"但\"很開心",
        "lat": 37.563456,
        "lng": 126.982345,
        "gps_accuracy_m": 12.5,
        "video_file": "x.mov",
    }
    e.update(kw)
    return e


def test_health(client):
    assert client.get("/health").json()["ok"] is True


def test_auth_required(client):
    assert client.post("/api/entries", json=entry()).status_code == 401
    assert client.post("/api/entries", json=entry(), headers={"X-API-Key": "nope"}).status_code == 401


def test_validation(client):
    r = client.post("/api/entries", json=entry(mood=9), headers={"X-API-Key": KEY})
    assert r.status_code == 422


def test_upsert_and_export(client):
    h = {"X-API-Key": KEY}
    assert client.post("/api/entries", json=entry(), headers=h).status_code == 200
    assert client.post("/api/entries", json=entry(mood=5), headers=h).status_code == 200  # 重送不重複
    j = client.get("/export/entries.json").json()
    assert j["count"] == 1
    r = j["entries"][0]
    assert r["mood"] == 5
    assert r["lat"] == 37.56 and r["lng"] == 126.98  # 公開版模糊化
    assert "gps_accuracy_m" not in r
    assert r["hours_from_taiwan"] == 1
    assert r["response_delay_min"] == 12.0
    precise = client.get(f"/export/entries.json?key={KEY}").json()["entries"][0]
    assert precise["lat"] == 37.563456

    csv_text = client.get("/export/entries.csv").text
    assert "明洞好冷" in csv_text and csv_text.count("\n") == 2


def test_vlog_roundtrip(client):
    h = {"X-API-Key": KEY}
    client.post("/api/entries", json=entry(), headers=h)
    data = b"FAKEVIDEO" * 100
    r = client.post(
        f"/api/entries/{entry()['id']}/vlog",
        files={"file": ("x.mov", data, "video/quicktime")},
        headers=h,
    )
    assert r.status_code == 200, r.text
    # 重傳會取代舊的
    client.post(f"/api/entries/{entry()['id']}/vlog", files={"file": ("x.mov", data, "video/quicktime")}, headers=h)
    v = client.get(f"/export/vlogs/{entry()['id']}")
    assert v.status_code == 200 and v.content == data
    assert v.headers["content-type"].startswith("video/quicktime")
    z = zipfile.ZipFile(io.BytesIO(client.get("/export/vlogs.zip").content))
    names = z.namelist()
    assert "entries.csv" in names and sum(n.startswith("vlogs/") for n in names) == 1
    assert client.get("/export/entries.json").json()["entries"][0]["has_vlog"] is True
    page = client.get("/").text
    assert "EmoGo" in page and "/export/vlogs/" in page


def test_vlog_needs_entry(client):
    r = client.post("/api/entries/nope-nope-nope/vlog", files={"file": ("x.mp4", b"x", "video/mp4")},
                    headers={"X-API-Key": KEY})
    assert r.status_code == 404


def test_fake_cleanup(client):
    h = {"X-API-Key": KEY}
    client.post("/api/entries", json=entry(id="fake-0000-0001", is_fake=True), headers=h)
    client.post("/api/entries", json=entry(), headers=h)
    assert client.get("/export/entries.json?include_fake=false").json()["count"] == 1
    assert client.delete("/api/fake", headers=h).json()["deleted"] == 1
    assert client.get("/export/entries.json").json()["count"] == 1
