"""用假資料測試後端 API（作業 Sprint Backlog：Making & testing your backend APIs using fake data）

用法：
  python fake_data.py https://你的網址.up.railway.app 你的WRITE_KEY          # 灌 15 筆假資料（含假影片）
  python fake_data.py https://你的網址.up.railway.app 你的WRITE_KEY --clean  # 刪掉所有假資料

只用 Python 標準函式庫，不用另外安裝套件。假資料會標 is_fake=true，總覽頁顯示 🧪。
"""

import json
import random
import sys
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone

CITIES = [  # (tz, offset_min, lat, lng, place)
    ("Asia/Taipei", 480, 25.08, 121.23, "airport"),
    ("Asia/Seoul", 540, 37.56, 126.98, "street"),
    ("America/Vancouver", -480, 49.28, -123.12, "lodging"),
    ("America/Toronto", -300, 43.65, -79.38, "venue"),
    ("America/New_York", -300, 28.54, -81.38, "venue"),
]


def req(method, url, key, body=None, headers=None):
    h = {"X-API-Key": key, **(headers or {})}
    r = urllib.request.Request(url, data=body, method=method, headers=h)
    with urllib.request.urlopen(r, timeout=90) as resp:
        return resp.status, json.loads(resp.read() or b"{}")


def multipart(field, filename, data, ctype):
    b = uuid.uuid4().hex
    body = (
        f"--{b}\r\nContent-Disposition: form-data; name=\"{field}\"; filename=\"{filename}\"\r\n"
        f"Content-Type: {ctype}\r\n\r\n"
    ).encode() + data + f"\r\n--{b}--\r\n".encode()
    return body, {"Content-Type": f"multipart/form-data; boundary={b}"}


def main():
    if len(sys.argv) < 3:
        print(__doc__)
        sys.exit(1)
    base, key = sys.argv[1].rstrip("/"), sys.argv[2]
    if "--clean" in sys.argv:
        print(req("DELETE", f"{base}/api/fake", key))
        return
    start = datetime(2026, 11, 29, 2, 0, tzinfo=timezone.utc)
    for i in range(15):
        tz, off, lat, lng, place = CITIES[min(i // 3, 4)]
        utc = start + timedelta(hours=8 * i + random.randint(0, 60) / 60)
        local = utc + timedelta(minutes=off)
        h = local.hour
        e = {
            "id": str(uuid.uuid4()),
            "created_at_utc": utc.isoformat(),
            "tz": tz,
            "tz_offset_min": off,
            "local_time": local.strftime("%Y-%m-%d %H:%M"),
            "slot": "morning" if h < 13 else "afternoon" if h < 18 else "evening",
            "source": "notification",
            "prompted_at_utc": (utc - timedelta(minutes=random.randint(0, 40))).isoformat(),
            "mood": random.randint(2, 5),
            "fatigue": random.randint(1, 5),
            "social": random.choice(["alone", "others"]),
            "place": place,
            "note": f"fake note #{i + 1}",
            "lat": lat + random.uniform(-0.03, 0.03),
            "lng": lng + random.uniform(-0.03, 0.03),
            "gps_accuracy_m": 15.0,
            "video_file": None,
            "is_fake": True,
        }
        st, _ = req("POST", f"{base}/api/entries", key, json.dumps(e).encode(), {"Content-Type": "application/json"})
        body, hdr = multipart("file", "fake.mp4", b"\x00\x00\x00\x18ftypmp42FAKEVIDEO" * 20, "video/mp4")
        st2, r2 = req("POST", f"{base}/api/entries/{e['id']}/vlog", key, body, hdr)
        print(f"{i + 1:2d} {e['local_time']} {tz:20s} entry={st} vlog={st2} {r2.get('bytes')}B")
    print("完成。打開", base, "看看總覽頁。")


if __name__ == "__main__":
    main()
