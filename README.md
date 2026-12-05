# EmoGo Travel — Backend (FastAPI + MongoDB)

Backend for an experience-sampling app used during a 5-city trip
(Taipei → Seoul → Vancouver → Toronto → Orlando, 2026/11/29 – 12/9).

## Data collected (3× per day)

| Field | Type | Kind |
|---|---|---|
| `mood` (1–5), `fatigue` (1–5) | questionnaire | structured, active |
| `social` (alone / others), `place` (airport, plane, transit, lodging, venue, street, food, other), `note` | context | structured / text, active |
| 1-second vlog | video | unstructured, active |
| `lat`, `lng`, `gps_accuracy_m` | GPS | structured, passive |
| `created_at_utc`, `tz`, `tz_offset_min`, `prompted_at_utc` | time / jet lag / compliance | passive |

Derived on export: `hours_from_taiwan` (jet-lag proxy), `response_delay_min` (notification → response).

## Endpoints

| Method | Path | |
|---|---|---|
| GET | `/` | Overview page: map (colored by mood), table, vlog links |
| GET | `/export/entries.json` | All entries as JSON |
| GET | `/export/entries.csv` | All entries as CSV |
| GET | `/export/vlogs/{id}` | One vlog |
| GET | `/export/vlogs.zip` | All vlogs + `entries.csv` |
| POST | `/api/entries` | Upload / upsert one entry (header `X-API-Key`) |
| POST | `/api/entries/{id}/vlog` | Upload the entry's vlog (multipart field `file`) |
| DELETE | `/api/fake` | Remove fake test data |
| GET | `/health` | DB ping |
| GET | `/docs` | Swagger UI |

**Access control:** all export endpoints and the overview page require `?key=<VIEW_KEY>` (or `WRITE_KEY`).
They are locked by default; set `PUBLIC_EXPORT=1` only if the data should be public.

Export options: `?include_fake=false` drops test data. Public exports round GPS to 2 decimals (~1 km);
`?key=<WRITE_KEY>` returns exact coordinates.

## Design notes

- **Offline-first app**: entries are stored in SQLite on the phone (flights have no internet) and
  uploaded later. Upload is idempotent (upsert on `id`), so retries never duplicate rows.
- **Time zones**: stored as UTC + IANA zone + offset, so jet lag can be computed afterwards.
- **Vlogs**: 1-second clips (~1–3 MB) are stored as BSON Binary in a `vlogs` collection (`_id` = entry id).

## Run / test

```bash
pip install -r requirements-dev.txt
pytest test_main.py                       # uses mongomock, no DB needed
MONGODB_URI="mongodb+srv://..." WRITE_KEY=secret uvicorn main:app --reload
python fake_data.py http://127.0.0.1:8000 secret          # 15 fake entries + fake vlogs
python fake_data.py http://127.0.0.1:8000 secret --clean  # remove them
```

Deploy: Railway + MongoDB Atlas (free M0). No config file needed: Railway's Railpack builder detects FastAPI + uvicorn
and starts `uvicorn main:app --host 0.0.0.0 --port $PORT`. Set `MONGODB_URI` and `WRITE_KEY` as service variables.
