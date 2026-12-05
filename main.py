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

隱私：公開匯出時 GPS 四捨五入到小數 2 位（約 1 公里），「與神對話」prayer 欄位隱藏。
帶上 ?key=<WRITE_KEY> 才會拿到原始精度。
"""

from __future__ import annotations

import csv
import html
import io
import os
import zipfile
from urllib.parse import quote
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
# 查看密碼：總覽頁和所有匯出都要帶 ?key=VIEW_KEY（或 WRITE_KEY）才看得到。
# 預設上鎖（還沒設 VIEW_KEY 時，只有 WRITE_KEY 能看）；PUBLIC_EXPORT=1 才會公開。
VIEW_KEY = os.environ.get("VIEW_KEY", "")
REQUIRE_VIEW = os.environ.get("PUBLIC_EXPORT", "") != "1"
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


def can_view(key: str | None) -> bool:
    if key and key in {k for k in (VIEW_KEY, WRITE_KEY) if k}:
        return True
    return not REQUIRE_VIEW


def require_view(key: str | None = Query(None)):
    if not can_view(key):
        raise HTTPException(status_code=401, detail="需要查看密碼：在網址後面加上 ?key=…")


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
    scripture: str = ""  # 默想經文（公開）
    prayer: str = ""  # 與神對話（私密：公開匯出時隱藏，帶 ?key= 才看得到）
    lat: Optional[float] = Field(default=None, ge=-90, le=90)
    lng: Optional[float] = Field(default=None, ge=-180, le=180)
    gps_accuracy_m: Optional[float] = None
    video_file: Optional[str] = None
    media_type: Optional[Literal["vlog1s", "vlog3s", "video", "photo"]] = None  # 1 秒 vlog／3 秒／長影片／照片
    media_bytes: Optional[int] = None  # 超過 15 MB 的長影片只存手機，不上傳
    is_fake: bool = False  # 測試用假資料會標 True


EXPORT_COLS = [
    "id", "created_at_utc", "local_time", "tz", "tz_offset_min", "hours_from_taiwan", "slot",
    "source", "prompted_at_utc", "response_delay_min", "mood", "fatigue", "social", "place",
    "note", "scripture", "prayer", "lat", "lng", "gps_accuracy_m", "media_type", "media_bytes", "has_vlog", "vlog_url", "is_fake",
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
        out["prayer"] = "（私密）" if out.get("prayer") else ""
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

@app.get("/export/entries.json", dependencies=[Depends(require_view)])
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


@app.get("/export/entries.csv", dependencies=[Depends(require_view)])
def export_csv(key: str | None = None, include_fake: bool = Query(True)):
    rows = [to_public(d, full_precision(key)) for d in load_entries(include_fake)]
    return Response(
        _csv(rows),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="emogo_entries.csv"'},
    )


def _vlog_ext(content_type: str) -> str:
    ct = content_type or ""
    if "quicktime" in ct:
        return ".mov"
    if "jpeg" in ct or "jpg" in ct:
        return ".jpg"
    if "heic" in ct:
        return ".heic"
    if "png" in ct:
        return ".png"
    return ".mp4"


@app.get("/export/vlogs/{entry_id}", dependencies=[Depends(require_view)])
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


@app.get("/export/vlogs.zip", dependencies=[Depends(require_view)])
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


MAP_JS = r'''
const color = m => ['#B91C1C','#EA580C','#A3A3A3','#65A30D','#15803D'][m-1] || '#666';
const esc = t => String(t).replace(/&/g,'&amp;').replace(/</g,'&lt;');
// 跨太平洋（例如台北 → 多倫多）時，把西半球經度 +360，路線就走太平洋，不會繞過歐洲
const lngs = pts.map(p => p.lng);
const shift = pts.length > 0 && Math.max(...lngs) - Math.min(...lngs) > 180;
const X = lng => (shift && lng < 0 ? lng + 360 : lng);
const west = shift ? 0 : -180, east = west + 360;
// 最小縮放：讓整張世界地圖剛好撐滿寬度，縮到底也不會出現好幾張並排
const el = document.getElementById('map');
const minZoom = Math.max(1, Math.ceil(Math.log2(el.clientWidth / 256)));
const map = L.map('map', {minZoom, maxBounds: [[-85, west], [85, east]], maxBoundsViscosity: 1.0, worldCopyJump: false})
  .setView([30, west + 180], minZoom);
L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {minZoom, maxZoom: 16, attribution: '© OpenStreetMap'}).addTo(map);
if (pts.length) {
  const latlngs = pts.map(p => [p.lat, X(p.lng)]);
  L.polyline(latlngs, {color: '#2F6FEB', weight: 2, opacity: .5, dashArray: '4 6'}).addTo(map);
  // 同一個位置（約 1 公里內）的多筆合成一個點，點上顯示筆數，點開看每一筆
  const groups = new Map();
  pts.forEach(p => { const k = p.lat + ',' + p.lng; if (!groups.has(k)) groups.set(k, []); groups.get(k).push(p); });
  groups.forEach(g => {
    const avg = Math.round(g.reduce((s, p) => s + p.mood, 0) / g.length);
    const m = L.circleMarker([g[0].lat, X(g[0].lng)], {radius: g.length > 1 ? 11 : 7, color: '#fff', weight: 2, fillColor: color(avg), fillOpacity: .95});
    m.bindPopup('<b>' + g.length + ' 筆</b>（' + g[0].lat + ', ' + g[0].lng + '）<br>' +
      g.map(p => esc(p.t) + '｜心情 ' + p.mood + (p.note ? '｜' + esc(p.note) : '')).join('<br>'));
    if (g.length > 1) m.bindTooltip(String(g.length), {permanent: true, direction: 'center', className: 'cnt'});
    m.addTo(map);
  });
  map.fitBounds(latlngs, {padding: [30, 30], maxZoom: 10});
}
'''


LOCKED_PAGE = """<!doctype html><html lang="zh-Hant"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>EmoGo — 需要查看密碼</title>
<style>body{font-family:-apple-system,system-ui,"PingFang TC",sans-serif;background:#F6F4EF;color:#1F2430;
display:flex;min-height:100vh;align-items:center;justify-content:center;margin:0}
form{background:#fff;padding:28px;border-radius:16px;border:1px solid #E5E1D8;max-width:320px;width:90%}
input{width:100%;box-sizing:border-box;padding:10px;border:1px solid #E5E1D8;border-radius:10px;font-size:15px;margin:12px 0}
button{width:100%;padding:11px;border:0;border-radius:10px;background:#2F6FEB;color:#fff;font-size:15px}
p{color:#6B7280;font-size:14px;margin:6px 0 0}</style></head><body>
<form method="get" action="/"><b>EmoGo 旅行日記 🔒</b><p>這是私人資料，請輸入查看密碼。</p>
<input name="key" type="password" placeholder="查看密碼" autofocus><button>查看</button>{MSG}</form></body></html>"""


@app.get("/", response_class=HTMLResponse)
def index(key: str | None = None):
    if not can_view(key):
        msg = '<p style="color:#C2410C">密碼不對，請再試一次。</p>' if key else ""
        return HTMLResponse(LOCKED_PAGE.replace("{MSG}", msg), status_code=401)
    q = f"?key={quote(key)}" if key else ""  # 頁面上的連結都帶著密碼
    rows = [to_public(d, False) for d in load_entries(True)]
    esc = html.escape
    trs = []
    for r in reversed(rows):
        icon = {"photo": "📷", "video": "🎬"}.get(r.get("media_type") or "", "▶︎")
        if r["vlog_url"]:
            vlog = f'<a href="{r["vlog_url"]}{q}" target="_blank">{icon}</a>'
        elif r.get("media_type") == "video":
            vlog = "🎬 只存手機"
        else:
            vlog = "—"
        gps = f"{r['lat']:.2f},<br>{r['lng']:.2f}" if r.get("lat") is not None and r.get("lng") is not None else "—"
        trs.append(
            "<tr>"
            f"<td>{esc(str(r['local_time']))}<br><small>{esc(str(r['tz']))} ({r['hours_from_taiwan']:+g}h)</small></td>"
            f"<td>{MOOD_EMOJI.get(r['mood'], r['mood'])} {r['mood']}</td>"
            f"<td>{FATIGUE_EMOJI.get(r['fatigue'], r['fatigue'])} {r['fatigue']}</td>"
            f"<td>{'👥' if r['social'] == 'others' else '🚶'}</td>"
            f"<td>{esc(PLACE_LABEL.get(r['place'], str(r['place'])))}</td>"
            f"<td>{esc(r['note'] or '')}{('<br><small>📖 ' + esc(r['scripture']) + '</small>') if r.get('scripture') else ''}{'<br><small>🙏（私密）</small>' if r.get('prayer') else ''}</td>"
            f"<td><small>{gps}</small></td>"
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
    n_gps = len(points)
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
.leaflet-tooltip.cnt{{background:transparent;border:0;box-shadow:none;color:#fff;font-weight:700;font-size:12px;padding:0}}
.leaflet-tooltip.cnt::before{{display:none}}
</style></head><body><main>
<h1>EmoGo 旅行日記 🌏</h1>
<p class="sub">經驗取樣（每天 3 次）：心情、疲勞、社交情境、地點類型、vlog（1 秒／3 秒）或照片、GPS。
台北 → 首爾 → 溫哥華 → 多倫多 → 奧蘭多，2026/11/29 – 12/9。<br>
目前 {len(rows)} 筆紀錄、{n_vlog} 個照片／影片、{n_gps} 筆 GPS。公開資料的 GPS 已四捨五入到約 1 公里。</p>
<div class="links">
<a href="/export/entries.csv{q}">下載 CSV</a>
<a href="/export/entries.json{q}">下載 JSON</a>
<a href="/export/vlogs.zip{q}">下載全部影片（zip）</a>
<a class="g" href="/docs">API 文件</a>
</div>
<div id="map"></div>
<table><thead><tr><th>當地時間</th><th>心情</th><th>疲勞</th><th>社交</th><th>地點</th><th>一句話</th><th>GPS</th><th>照片／影片</th><th></th></tr></thead>
<tbody>{''.join(trs) or '<tr><td colspan=9>還沒有資料</td></tr>'}</tbody></table>
<p class="sub"><small>🧪 = 測試用假資料</small></p>
</main>
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
<script>
const pts = {json.dumps(points, ensure_ascii=False)};
""" + MAP_JS + """</script></body></html>"""
    return HTMLResponse(page)
