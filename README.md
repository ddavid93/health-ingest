# health-ingest

Minimal self-hosted endpoint that receives health samples from **iOS Shortcuts**
(or any client) and serves them back as JSON for an assistant / agent to read.

Standard library only — one file, one SQLite database, ~20 MB RSS.

## Why

Apple Health has no server API. This service closes the gap without a paid
third-party app: an iOS Shortcut reads samples from the Health app and POSTs
them to this endpoint over your LAN; the agent pulls them back with a Bearer
token.

## API

All endpoints except `/health` require `Authorization: Bearer $HEALTH_INGEST_TOKEN`.

| Method | Path | Description |
|---|---|---|
| GET | `/health` | `{"ok":true,"samples":N}` — no auth, for container healthchecks |
| POST | `/ingest` | Store samples. Accepts `{"items":[…]}`, a bare array, a single item, a flat map `{"step_count":8123}`, or Health Auto Export v2 (`{"data":{"metrics":[…]}}`) |
| GET | `/metrics` | Metric names with count and first/last timestamp |
| GET | `/samples?metric=&since=&until=&limit=` or `?since_id=N` | Samples. `since_id` is an id cursor (picks up late data with old timestamps); otherwise filter by `start` window (default last 7 days) |
| GET | `/raw?since_id=&limit=` | Every payload received verbatim (metrics, workouts, symptoms…) |
| POST | `/upload?name=export.zip` | Raw file upload (the Apple Health export zip), streamed to disk; returns its id |
| GET | `/uploads?since_id=` | List uploads (id, name, size) |
| GET | `/upload/<id>` | Download an uploaded file |
| DELETE | `/upload/<id>` | Remove an upload |
| GET | `/summary?days=7` | Per metric: count, avg, sum, min, max, last value |

Sample shape:

```json
{"metric":"step_count","value":812,"unit":"count",
 "start":"2026-12-18T08:00:00+01:00","end":"2026-12-18T09:00:00+01:00","source":"iPhone"}
```

`start`/`end` accept ISO-8601 with offset (or `Z`) or epoch seconds. Duplicate
rows (same metric, window, value and source) are ignored, so re-running a
Shortcut is harmless.

## Environment

| Variable | Default | Meaning |
|---|---|---|
| `HEALTH_INGEST_TOKEN` | — (required) | Bearer token |
| `PORT` | `8790` | Listen port |
| `DB_PATH` | `/data/health.db` | SQLite path |

## Run

```bash
docker build -t health-ingest .
docker run -d -p 8790:8790 -e HEALTH_INGEST_TOKEN=change-me -v health-ingest:/data health-ingest
```

## Notes

- The database lives inside the container unless a volume is mounted. The
  consumer is expected to pull incrementally and keep its own copy.
- Not a medical device. No TLS, no user management: keep it on a private
  network (LAN / VPN) and behind the token.
