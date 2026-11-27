"""EmoGo 旅行日記 — FastAPI + MongoDB 後端

App 上傳：
  POST /api/entries                 一筆紀錄（JSON；同一個 id 重送會覆蓋，不會重複）
  POST /api/entries/{id}/vlog       這筆紀錄的 1 秒影片（multipart, 欄位 file）

資料匯出（公開，給老師/助教下載）：
  GET  /                            總覽頁：地圖＋表格＋影片連結
  GET  /export/entries.json         全部紀錄 JSON
  GET  /export/entries.csv          全部紀錄 CSV
  GET  /export/vlogs/{id}           單支影片
  GET  /export/vlogs.zip            全部影片＋CSV 打包
  GET  /docs                        FastAPI 自動產生的 API 文件

隱私：公開匯出時 GPS 四捨五入到小數 2 位（約 1 公里）。
帶上 ?key=<WRITE_KEY> 才會拿到原始精度。
"""

from __future__ import annotations

import csv
import html
import io
import os
import zipfile
from datetime import datetime, timezone
from typing import Literal, Optional

from bson import Binary
from fastapi import Depends, FastAPI, File, Header, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, Response, StreamingResponse
from pydantic import BaseModel, Field
from pymongo import MongoClient

MONGODB_URI = os.environ.get("MONGODB_URI", "mongodb://localhost:27017")
DB_NAME = os.environ.get("DB_NAME", "emogo")
WRITE_KEY = os.environ.get("WRITE_KEY", "")  # 空字串 = 不檢查（只建議本機測試用）
MAX_VLOG_BYTES = 15 * 1024 * 1024

app = FastAPI(
    title="EmoGo Travel Backend",
    description="Experience sampling during a 5-city trip (Taipei → Seoul → Vancouver → Toronto → Orlando).",
    version="1.0.0",
)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

_client: Optional[MongoClient] = None


def get_db():
    global _client
    if _client is None:
        _client = MongoClient(MONGODB_URI, serverSelectionTimeoutMS=8000)
    return _client[DB_NAME]


def entries_col():
    return get_db()["entries"]


def vlogs_col():
    # 1 秒影片約 1–3 MB，直接用 Binary 存在獨立 collection（單筆上限 16 MB），_id = entry id
    return get_db()["vlogs"]


def require_key(x_api_key: str = Header(default="")):
    if WRITE_KEY and x_api_key != WRITE_KEY:
        raise HTTPException(status_code=401, detail="bad or missing X-API-Key")


def full_precision(key: str | None) -> bool:
    return bool(WRITE_KEY) and key == WRITE_KEY


# ---------- 資料模型 ----------

class EntryIn(BaseModel):
    id: str = Field(min_length=8, max_length=64)
    created_at_utc: datetime
    tz: str
    tz_offset_min: int
    local_time: str
    slot: Literal["morning", "afternoon", "evening"]
    source: Literal["notification", "manual"] = "manual"
    prompted_at_utc: Optional[datetime] = None
    mood: int = Field(ge=1, le=5)
    fatigue: int = Field(ge=1, le=5)
    social: Literal["alone", "others"]
    place: str
    note: str = ""
    lat: Optional[float] = Field(default=None, ge=-90, le=90)
    lng: Optional[float] = Field(default=None, ge=-180, le=180)
    gps_accuracy_m: Optional[float] = None
    video_file: Optional[str] = None
    is_fake: bool = False  # 測試用假資料會標 True


EXPORT_COLS = [
    "id", "created_at_utc", "local_time", "tz", "tz_offset_min", "hours_from_taiwan", "slot",
    "source", "prompted_at_utc", "response_delay_min", "mood", "fatigue", "social", "place",
    "note", "lat", "lng", "gps_accuracy_m", "has_vlog", "vlog_url", "is_fake",
]


def _iso(v):
    if isinstance(v, datetime):
        if v.tzinfo is None:
            v = v.replace(tzinfo=timezone.utc)
        return v.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    return v


def to_public(doc: dict, precise: bool) -> dict:
    out = {k: doc.get(k) for k in EntryIn.model_fields}
    out["created_at_utc"] = _iso(doc.get("created_at_utc"))
    out["prompted_at_utc"] = _iso(doc.get("prompted_at_utc"))
    out["hours_from_taiwan"] = (doc.get("tz_offset_min", 480) - 480) / 60
    delay = None
    if isinstance(doc.get("prompted_at_utc"), datetime) and isinstance(doc.get("created_at_utc"), datetime):
        delay = round((doc["created_at_utc"] - doc["prompted_at_utc"]).total_seconds() / 60, 1)
    out["response_delay_min"] = delay
    if not precise:
        for k in ("lat", "lng"):
            if out.get(k) is not None:
                out[k] = round(out[k], 2)
        out.pop("gps_accuracy_m", None)
    out["has_vlog"] = bool(doc.get("vlog_file_id"))
    out["vlog_url"] = f"/export/vlogs/{doc['id']}" if doc.get("vlog_file_id") else None
    out.pop("video_file", None)
    return out


def load_entries(include_fake: bool = True) -> list[dict]:
    q = {} if include_fake else {"is_fake": {"$ne": True}}
    return list(entries_col().find(q, {"_id": 0}).sort("created_at_utc", 1))


# ---------- 上傳 API ----------

@app.get("/health")
def health():
    try:
        get_db().command("ping")
        return {"ok": True, "entries": entries_col().count_documents({})}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e)}


@app.post("/api/entries", dependencies=[Depends(require_key)])
def upsert_entry(e: EntryIn):
    doc = e.model_dump()
    doc["received_at_utc"] = datetime.now(timezone.utc)
    entries_col().update_one({"id": e.id}, {"$set": doc}, upsert=True)
    return {"ok": True, "id": e.id}


@app.post("/api/entries/{entry_id}/vlog", dependencies=[Depends(require_key)])
async def upload_vlog(entry_id: str, file: UploadFile = File(...)):
    doc = entries_col().find_one({"id": entry_id})
    if not doc:
        raise HTTPException(404, "entry not found — upload the entry first")
    data = await file.read()
    if not data:
        raise HTTPException(400, "empty file")
    if len(data) > MAX_VLOG_BYTES:
        raise HTTPException(413, "file too large")
    ctype = file.content_type or "video/mp4"
    vlogs_col().replace_one(
        {"_id": entry_id},
        {"_id": entry_id, "data": Binary(data), "content_type": ctype, "filename": file.filename, "bytes": len(data)},
        upsert=True,
    )
    entries_col().update_one({"id": entry_id}, {"$set": {"vlog_file_id": entry_id, "vlog_bytes": len(data)}})
    return {"ok": True, "id": entry_id, "bytes": len(data)}


@app.delete("/api/fake", dependencies=[Depends(require_key)])
def delete_fake():
    """刪掉 fake_data.py 產生的測試資料（is_fake=True）。"""
    ids = [d["id"] for d in entries_col().find({"is_fake": True}, {"id": 1})]
    n = len(ids)
    vlogs_col().delete_many({"_id": {"$in": ids}})
    entries_col().delete_many({"is_fake": True})
    return {"ok": True, "deleted": n}


# ---------- 匯出 API ----------

@app.get("/export/entries.json")
def export_json(key: str | None = None, include_fake: bool = Query(True)):
    precise = full_precision(key)
    rows = [to_public(d, precise) for d in load_entries(include_fake)]
    return {"count": len(rows), "coordinates": "exact" if precise else "rounded_2dp", "entries": rows}


def _csv(rows: list[dict]) -> str:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=EXPORT_COLS, extrasaction="ignore")
    w.writeheader()
    for r in rows:
        w.writerow({k: ("" if r.get(k) is None else r.get(k)) for k in EXPORT_COLS})
    return "﻿" + buf.getvalue()


@app.get("/export/entries.csv")
def export_csv(key: str | None = None, include_fake: bool = Query(True)):
    rows = [to_public(d, full_precision(key)) for d in load_entries(include_fake)]
    return Response(
        _csv(rows),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="emogo_entries.csv"'},
    )


def _vlog_ext(content_type: str) -> str:
    return ".mov" if "quicktime" in (content_type or "") else ".mp4"


@app.get("/export/vlogs/{entry_id}")
def export_vlog(entry_id: str):
    doc = entries_col().find_one({"id": entry_id})
    if not doc or not doc.get("vlog_file_id"):
        raise HTTPException(404, "no vlog for this entry")
    v = vlogs_col().find_one({"_id": entry_id})
    if not v:
        raise HTTPException(404, "vlog missing")
    ctype = v.get("content_type", "video/mp4")
    return Response(
        bytes(v["data"]),
        media_type=ctype,
        headers={"Content-Disposition": f'inline; filename="{entry_id}{_vlog_ext(ctype)}"'},
    )


@app.get("/export/vlogs.zip")
def export_vlogs_zip(key: str | None = None, include_fake: bool = Query(True)):
    docs = load_entries(include_fake)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
        z.writestr("entries.csv", _csv([to_public(d, full_precision(key)) for d in docs]))
        for d in docs:
            if not d.get("vlog_file_id"):
                continue
            v = vlogs_col().find_one({"_id": d["id"]})
            if not v:
                continue
            ctype = v.get("content_type", "video/mp4")
            stamp = str(d.get("local_time", "")).replace(":", "").replace(" ", "_")
            z.writestr(f"vlogs/{stamp}_{d['id'][:8]}{_vlog_ext(ctype)}", bytes(v["data"]))
    buf.seek(0)
    return StreamingResponse(
        buf,
        media_type="application/zip",
        headers={"Content-Disposition": 'attachment; filename="emogo_export.zip"'},
    )


# ---------- 總覽頁 ----------

MOOD_EMOJI = {1: "😞", 2: "🙁", 3: "😐", 4: "🙂", 5: "😄"}
FATIGUE_EMOJI = {1: "⚡️", 2: "🙂", 3: "😶", 4: "🥱", 5: "😵"}
PLACE_LABEL = {
    "airport": "🛫 機場", "plane": "✈️ 飛機上", "transit": "🚌 交通中", "lodging": "🛏️ 住處",
    "venue": "⛪️ 會場", "street": "🏙️ 街上", "food": "🍜 吃東西", "other": "📍 其他",
}


@app.get("/", response_class=HTMLResponse)
def index():
    rows = [to_public(d, False) for d in load_entries(True)]
    esc = html.escape
    trs = []
    for r in reversed(rows):
        vlog = f'<a href="{r["vlog_url"]}" target="_blank">▶︎</a>' if r["vlog_url"] else "—"
        trs.append(
            "<tr>"
            f"<td>{esc(str(r['local_time']))}<br><small>{esc(str(r['tz']))} ({r['hours_from_taiwan']:+g}h)</small></td>"
            f"<td>{MOOD_EMOJI.get(r['mood'], r['mood'])} {r['mood']}</td>"
            f"<td>{FATIGUE_EMOJI.get(r['fatigue'], r['fatigue'])} {r['fatigue']}</td>"
            f"<td>{'👥' if r['social'] == 'others' else '🚶'}</td>"
            f"<td>{esc(PLACE_LABEL.get(r['place'], str(r['place'])))}</td>"
            f"<td>{esc(r['note'] or '')}</td>"
            f"<td>{vlog}</td>"
            f"<td>{'🧪' if r['is_fake'] else ''}</td>"
            "</tr>"
        )
    import json

    points = [
        {"lat": r["lat"], "lng": r["lng"], "mood": r["mood"], "t": r["local_time"], "note": r["note"] or ""}
        for r in rows
        if r["lat"] is not None
    ]
    n_vlog = sum(1 for r in rows if r["has_vlog"])
    page = f"""<!doctype html><html lang="zh-Hant"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>EmoGo 旅行日記 — 資料匯出</title>
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css">
<style>
body{{font-family:-apple-system,system-ui,"PingFang TC","Noto Sans TC",sans-serif;margin:0;background:#F6F4EF;color:#1F2430}}
main{{max-width:980px;margin:auto;padding:20px}}
h1{{margin:.2em 0}} .sub{{color:#6B7280}}
.links a{{display:inline-block;margin:4px 8px 4px 0;padding:8px 12px;border-radius:10px;background:#2F6FEB;color:#fff;text-decoration:none;font-size:14px}}
.links a.g{{background:#fff;color:#2F6FEB;border:1.5px solid #2F6FEB}}
#map{{height:360px;border-radius:14px;margin:16px 0;border:1px solid #E5E1D8}}
table{{width:100%;border-collapse:collapse;background:#fff;border-radius:14px;overflow:hidden;font-size:14px}}
th,td{{padding:8px 10px;border-bottom:1px solid #EEE;text-align:left;vertical-align:top}}
th{{background:#FBFAF7}} small{{color:#6B7280}}
</style></head><body><main>
<h1>EmoGo 旅行日記 🌏</h1>
<p class="sub">經驗取樣（每天 3 次）：心情、疲勞、社交情境、地點類型、1 秒影片、GPS。
台北 → 首爾 → 溫哥華 → 多倫多 → 奧蘭多，2026/11/29 – 12/9。<br>
目前 {len(rows)} 筆紀錄、{n_vlog} 支影片。公開資料的 GPS 已四捨五入到約 1 公里。</p>
<div class="links">
<a href="/export/entries.csv">下載 CSV</a>
<a href="/export/entries.json">下載 JSON</a>
<a href="/export/vlogs.zip">下載全部影片（zip）</a>
<a class="g" href="/docs">API 文件</a>
</div>
<div id="map"></div>
<table><thead><tr><th>當地時間</th><th>心情</th><th>疲勞</th><th>社交</th><th>地點</th><th>一句話</th><th>影片</th><th></th></tr></thead>
<tbody>{''.join(trs) or '<tr><td colspan=8>還沒有資料</td></tr>'}</tbody></table>
<p class="sub"><small>🧪 = 測試用假資料</small></p>
</main>
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
<script>
const pts = {json.dumps(points, ensure_ascii=False)};
const map = L.map('map').setView([30, 0], 2);
L.tileLayer('https://{{s}}.tile.openstreetmap.org/{{z}}/{{x}}/{{y}}.png', {{maxZoom: 12, attribution: '© OpenStreetMap'}}).addTo(map);
const color = m => ['#B91C1C','#EA580C','#A3A3A3','#65A30D','#15803D'][m-1] || '#666';
const latlngs = pts.map(p => [p.lat, p.lng]);
if (latlngs.length) {{
  L.polyline(latlngs, {{color:'#2F6FEB', weight:2, opacity:.5, dashArray:'4 6'}}).addTo(map);
  pts.forEach(p => L.circleMarker([p.lat,p.lng], {{radius:7, color:'#fff', weight:2, fillColor:color(p.mood), fillOpacity:.95}})
    .bindPopup(`${{p.t}}<br>心情 ${{p.mood}}<br>${{p.note.replace(/</g,'&lt;')}}`).addTo(map));
  map.fitBounds(latlngs, {{padding:[30,30]}});
}}
</script></body></html>"""
    return HTMLResponse(page)
