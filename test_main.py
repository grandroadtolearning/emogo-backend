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
    monkeypatch.setattr(main, "VIEW_KEY", "")
    monkeypatch.setattr(main, "REQUIRE_VIEW", False)  # 其他測試只測功能，不測上鎖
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


def test_photo_and_media_fields(client):
    h = {"X-API-Key": KEY}
    e = entry(id="photo-0000-0001", media_type="photo", media_bytes=2048, video_file="p.jpg")
    assert client.post("/api/entries", json=e, headers=h).status_code == 200
    r = client.post("/api/entries/photo-0000-0001/vlog", files={"file": ("p.jpg", b"JPEGDATA", "image/jpeg")}, headers=h)
    assert r.status_code == 200
    v = client.get("/export/vlogs/photo-0000-0001")
    assert v.headers["content-type"].startswith("image/jpeg") and 'p' in v.headers["content-disposition"]
    assert v.headers["content-disposition"].endswith('.jpg"')
    row = client.get("/export/entries.json").json()["entries"][0]
    assert row["media_type"] == "photo" and row["media_bytes"] == 2048
    big = entry(id="video-0000-0001", media_type="video", media_bytes=80_000_000)
    client.post("/api/entries", json=big, headers=h)
    assert "只存手機" in client.get("/").text
    assert client.post("/api/entries", json=entry(id="bad-0000-0001", media_type="gif"), headers=h).status_code == 422


def test_prayer_is_private(client):
    h = {"X-API-Key": KEY}
    e = entry(id="pray-0000-0001", scripture="詩篇 23:1", prayer="主啊，謝謝你一路保守")
    client.post("/api/entries", json=e, headers=h)
    pub = client.get("/export/entries.json").json()["entries"][0]
    assert pub["scripture"] == "詩篇 23:1"
    assert pub["prayer"] == "（私密）"
    assert "謝謝你一路保守" not in client.get("/export/entries.csv").text
    assert "謝謝你一路保守" not in client.get("/").text
    full = client.get(f"/export/entries.json?key={KEY}").json()["entries"][0]
    assert full["prayer"] == "主啊，謝謝你一路保守"


def test_vlog3s_accepted(client):
    r = client.post("/api/entries", json=entry(id="v3-0000-0001", media_type="vlog3s"), headers={"X-API-Key": KEY})
    assert r.status_code == 200


def test_locked_by_default_without_view_key(client, monkeypatch):
    monkeypatch.setattr(main, "REQUIRE_VIEW", True)
    client.post("/api/entries", json=entry(), headers={"X-API-Key": KEY})
    assert client.get("/export/entries.json").status_code == 401
    assert "明洞" not in client.get("/").text
    assert client.get(f"/?key={KEY}").status_code == 200  # 還沒設 VIEW_KEY 時，WRITE_KEY 可以看


def test_view_key_locks_everything(client, monkeypatch):
    monkeypatch.setattr(main, "REQUIRE_VIEW", True)
    monkeypatch.setattr(main, "VIEW_KEY", "look")
    h = {"X-API-Key": KEY}
    client.post("/api/entries", json=entry(), headers=h)
    client.post(f"/api/entries/{entry()['id']}/vlog", files={"file": ("x.mov", b"V", "video/quicktime")}, headers=h)
    # 沒密碼／密碼錯：全部看不到
    for url in ["/export/entries.json", "/export/entries.csv", "/export/vlogs.zip", f"/export/vlogs/{entry()['id']}"]:
        assert client.get(url).status_code == 401, url
        assert client.get(url + "?key=wrong").status_code == 401, url
    r = client.get("/")
    assert r.status_code == 401 and "明洞" not in r.text and "查看密碼" in r.text
    assert "密碼不對" in client.get("/?key=wrong").text
    # 有密碼：看得到，頁面上的連結都帶著密碼；GPS 仍是模糊的
    page = client.get("/?key=look")
    assert page.status_code == 200 and "明洞" in page.text and "/export/entries.csv?key=look" in page.text
    assert f"/export/vlogs/{entry()['id']}?key=look" in page.text
    j = client.get("/export/entries.json?key=look").json()
    assert j["count"] == 1 and j["entries"][0]["lat"] == 37.56
    assert client.get(f"/export/vlogs/{entry()['id']}?key=look").content == b"V"
    # WRITE_KEY 也能看（而且是精確座標）
    assert client.get(f"/export/entries.json?key={KEY}").json()["entries"][0]["lat"] == 37.563456
    # 上傳不受影響
    assert client.post("/api/entries", json=entry(mood=1), headers=h).status_code == 200
