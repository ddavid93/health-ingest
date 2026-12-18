#!/usr/bin/env python3
"""health-ingest: minimal self-hosted endpoint that receives health data from
Health Auto Export / iOS Shortcuts (POST /ingest, Bearer token) and serves it
back for Hermes. Standard library only.

Every payload is stored verbatim (table raw) and normalized into samples, so a
metric shape we don't parse yet is still kept.
"""

import hmac
import json
import os
import sqlite3
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

TOKEN = os.environ.get("HEALTH_INGEST_TOKEN", "")
PORT = int(os.environ.get("PORT", "8790"))
DB_PATH = os.environ.get("DB_PATH", "/data/health.db")
MAX_BODY = 16 * 1024 * 1024
MAX_UPLOAD = 800 * 1024 * 1024
UPLOAD_DIR = os.environ.get("UPLOAD_DIR", "/data/uploads")
# Metrics whose values are whole counts: a single separator with 3 digits is a thousands sep
INTEGER_METRICS = {"step_count", "steps", "active_calories", "exercise_minutes"}

os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
_lock = threading.Lock()
_conn = sqlite3.connect(DB_PATH, check_same_thread=False)
_conn.execute(
    """CREATE TABLE IF NOT EXISTS samples (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        received_at REAL NOT NULL,
        metric TEXT NOT NULL,
        value REAL,
        value_text TEXT,
        unit TEXT,
        start_ts REAL,
        end_ts REAL,
        source TEXT,
        meta TEXT
    )"""
)
_conn.execute(
    """CREATE UNIQUE INDEX IF NOT EXISTS ux_samples
       ON samples (metric, start_ts, end_ts, value, source)"""
)
_conn.execute(
    """CREATE TABLE IF NOT EXISTS uploads (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        received_at REAL NOT NULL,
        name TEXT,
        size INTEGER,
        path TEXT
    )"""
)
_conn.execute(
    """CREATE TABLE IF NOT EXISTS raw (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        received_at REAL NOT NULL,
        kind TEXT,
        body TEXT NOT NULL
    )"""
)
_conn.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)")
_conn.commit()
_meta = dict(_conn.execute("SELECT k, v FROM meta").fetchall())
if "boot" not in _meta:
    import uuid

    _meta["boot"] = uuid.uuid4().hex
    _conn.execute("INSERT INTO meta (k, v) VALUES ('boot', ?)", (_meta["boot"],))
    _conn.commit()
BOOT = _meta["boot"]


def to_epoch(value):
    """Accept ISO-8601, 'yyyy-MM-dd HH:mm:ss Z', epoch seconds/ms, or a numeric string."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        v = float(value)
        return v / 1000.0 if v > 1e11 else v
    s = str(value).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        pass
    try:
        return datetime.strptime(s, "%Y-%m-%d %H:%M:%S %z").timestamp()
    except ValueError:
        pass
    try:
        v = float(s)
        return v / 1000.0 if v > 1e11 else v
    except ValueError:
        return None


def to_number(value, metric=None):
    """Coerce a value to float. Handles localized strings: '8.123', '8,123', '8.123,4', '8123.4'."""
    if value is None or isinstance(value, bool):
        return None, None
    if isinstance(value, (int, float)):
        return float(value), None
    s = str(value).strip()
    if not s:
        return None, None
    cleaned = "".join(ch for ch in s if ch.isdigit() or ch in ".,-+")
    if not cleaned:
        return None, s
    thousands = metric in INTEGER_METRICS
    if "," in cleaned and "." in cleaned:
        if cleaned.rfind(",") > cleaned.rfind("."):
            cleaned = cleaned.replace(".", "").replace(",", ".")
        else:
            cleaned = cleaned.replace(",", "")
    elif cleaned.count(",") == 1:
        _, tail = cleaned.split(",")
        cleaned = cleaned.replace(",", "" if (thousands and len(tail) == 3) else ".")
    elif cleaned.count(",") > 1:
        cleaned = cleaned.replace(",", "")
    elif cleaned.count(".") == 1:
        _, tail = cleaned.split(".")
        if thousands and len(tail) == 3:
            cleaned = cleaned.replace(".", "")
    elif cleaned.count(".") > 1:
        cleaned = cleaned.replace(".", "")
    try:
        return float(cleaned), None
    except ValueError:
        return None, s


def from_hae(payload):
    """Health Auto Export JSON: {'data': {'metrics': [...], 'workouts': [...]}}."""
    data = payload.get("data")
    if not isinstance(data, dict):
        return []
    out = []
    for m in data.get("metrics") or []:
        if not isinstance(m, dict):
            continue
        name = m.get("name") or m.get("metric")
        unit = m.get("units") or m.get("unit")
        for p in m.get("data") or []:
            if not isinstance(p, dict):
                continue
            base = {
                "unit": unit,
                "start": p.get("date") or p.get("start") or p.get("startDate"),
                "end": p.get("end") or p.get("endDate") or p.get("sleepEnd"),
                "source": p.get("source"),
            }
            if "systolic" in p or "diastolic" in p:
                for key in ("systolic", "diastolic"):
                    if p.get(key) is not None:
                        out.append(dict(base, metric="blood_pressure_" + key, value=p[key]))
                continue
            if p.get("qty") is not None:
                out.append(dict(base, metric=name, value=p["qty"]))
            elif p.get("Avg") is not None:
                out.append(dict(base, metric=name, value=p["Avg"]))
            elif p.get("totalSleep") is not None:
                for key, metric in (
                    ("totalSleep", "sleep_hours"),
                    ("deep", "sleep_deep_hours"),
                    ("rem", "sleep_rem_hours"),
                    ("core", "sleep_core_hours"),
                    ("inBed", "sleep_in_bed_hours"),
                    ("awake", "sleep_awake_hours"),
                ):
                    if p.get(key) is not None:
                        out.append(dict(base, metric=metric, value=p[key]))
            else:
                out.append(dict(base, metric=name, value=p.get("value")))
    for w in data.get("workouts") or []:
        if not isinstance(w, dict):
            continue
        dur = w.get("duration")
        src = w.get("source")
        if isinstance(src, dict):
            src = src.get("name")
        out.append(
            {
                "metric": "workout",
                "value": (float(dur) / 60.0) if isinstance(dur, (int, float)) else None,
                "text": w.get("name"),
                "unit": "min",
                "start": w.get("start"),
                "end": w.get("end"),
                "source": src,
            }
        )
    return out


def normalize(payload):
    """Accept a list, a single item, {'items': [...]}, a flat map, or Health Auto Export."""
    if isinstance(payload, list):
        return payload
    if not isinstance(payload, dict):
        return []
    if isinstance(payload.get("items"), list):
        return payload["items"]
    hae = from_hae(payload)
    if hae:
        return hae
    if "metric" in payload or "name" in payload:
        return [payload]
    if isinstance(payload.get("metrics"), dict):
        return [
            {"metric": k, "value": v, "start": payload.get("start"), "source": payload.get("source", "shortcut")}
            for k, v in payload["metrics"].items()
        ]
    if payload and all(isinstance(v, (int, float, str)) and not isinstance(v, bool) for v in payload.values()):
        # flat map: {"step_count": 8123, "resting_heart_rate": 62}
        return [{"metric": k, "value": v, "source": "shortcut"} for k, v in payload.items()]
    return []


def insert_items(items):
    now = time.time()
    inserted = 0
    with _lock:
        for it in items:
            if not isinstance(it, dict):
                continue
            metric = it.get("metric") or it.get("name")
            if not metric:
                continue
            raw_value = it.get("value")
            if raw_value is None:
                raw_value = it.get("qty", it.get("Avg"))
            num, txt = to_number(raw_value, str(metric))
            if txt is None and isinstance(raw_value, str):
                txt = raw_value
            if txt is None:
                txt = it.get("text")
            value, value_text = num, txt
            start = to_epoch(it.get("start") or it.get("date") or it.get("startDate"))
            end = to_epoch(it.get("end") or it.get("endDate"))
            if end is None:
                end = start
            if start is None:
                start = end if end is not None else now
            cur = _conn.execute(
                """INSERT OR IGNORE INTO samples
                   (received_at, metric, value, value_text, unit, start_ts, end_ts, source, meta)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (
                    now,
                    str(metric),
                    value,
                    value_text,
                    it.get("unit") or it.get("units"),
                    start,
                    end,
                    it.get("source"),
                    json.dumps(it, ensure_ascii=False, default=str)[:4000],
                ),
            )
            inserted += cur.rowcount
        _conn.commit()
    return inserted


class Handler(BaseHTTPRequestHandler):
    server_version = "health-ingest/1.1"

    def log_message(self, fmt, *args):
        print("%s %s" % (time.strftime("%H:%M:%S"), fmt % args), flush=True)

    def _send(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self):
        if not TOKEN:
            return False
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            return False
        return hmac.compare_digest(auth[7:].strip(), TOKEN)

    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/health":
            with _lock:
                n = _conn.execute("SELECT COUNT(*) FROM samples").fetchone()[0]
                nr = _conn.execute("SELECT COUNT(*) FROM raw").fetchone()[0]
            return self._send(200, {"ok": True, "samples": n, "raw": nr, "boot": BOOT})
        if not self._authorized():
            return self._send(401, {"error": "unauthorized"})
        q = parse_qs(u.query)
        if u.path == "/metrics":
            with _lock:
                rows = _conn.execute(
                    """SELECT metric, COUNT(*), MIN(start_ts), MAX(start_ts), MAX(received_at)
                       FROM samples GROUP BY metric ORDER BY metric"""
                ).fetchall()
            return self._send(
                200,
                {
                    "metrics": [
                        {"metric": r[0], "count": r[1], "first": r[2], "last": r[3], "received_at": r[4]}
                        for r in rows
                    ]
                },
            )
        if u.path == "/samples":
            metric = (q.get("metric") or [None])[0]
            since = to_epoch((q.get("since") or [None])[0])
            until = to_epoch((q.get("until") or [None])[0])
            since_id = q.get("since_id")
            limit = min(int((q.get("limit") or ["1000"])[0]), 5000)
            sql = "SELECT id, metric, value, value_text, unit, start_ts, end_ts, source FROM samples WHERE 1=1"
            args = []
            if metric:
                sql += " AND metric = ?"
                args.append(metric)
            if since_id:
                # id cursor: picks up rows that arrive late with older timestamps
                sql += " AND id > ?"
                args.append(int(since_id[0]))
                sql += " ORDER BY id ASC LIMIT ?"
                args.append(limit)
            else:
                if since is None and not q.get("since"):
                    since = time.time() - 7 * 86400
                if since is not None:
                    sql += " AND start_ts >= ?"
                    args.append(since)
                if until is not None:
                    sql += " AND start_ts <= ?"
                    args.append(until)
                sql += " ORDER BY start_ts ASC LIMIT ?"
                args.append(limit)
            with _lock:
                rows = _conn.execute(sql, args).fetchall()
            return self._send(
                200,
                {
                    "samples": [
                        {
                            "id": r[0],
                            "metric": r[1],
                            "value": r[2] if r[2] is not None else r[3],
                            "text": r[3],
                            "unit": r[4],
                            "start": r[5],
                            "end": r[6],
                            "source": r[7],
                        }
                        for r in rows
                    ],
                    "last_id": rows[-1][0] if rows else int((since_id or ["0"])[0]),
                },
            )
        if u.path == "/uploads":
            since_id = int((q.get("since_id") or ["0"])[0])
            with _lock:
                rows = _conn.execute(
                    "SELECT id, received_at, name, size FROM uploads WHERE id > ? ORDER BY id ASC",
                    (since_id,),
                ).fetchall()
            return self._send(
                200,
                {
                    "uploads": [
                        {"id": r[0], "received_at": r[1], "name": r[2], "size": r[3]} for r in rows
                    ],
                    "last_id": rows[-1][0] if rows else since_id,
                },
            )
        if u.path.startswith("/upload/"):
            try:
                uid = int(u.path.rsplit("/", 1)[1])
            except ValueError:
                return self._send(400, {"error": "bad upload id"})
            with _lock:
                row = _conn.execute("SELECT path, name, size FROM uploads WHERE id = ?", (uid,)).fetchone()
            if not row or not os.path.exists(row[0]):
                return self._send(404, {"error": "not found"})
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Disposition", 'attachment; filename="%s"' % (row[1] or "upload.zip"))
            self.send_header("Content-Length", str(os.path.getsize(row[0])))
            self.end_headers()
            with open(row[0], "rb") as fh:
                while True:
                    chunk = fh.read(1024 * 1024)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
            return
        if u.path == "/raw":
            since_id = int((q.get("since_id") or ["0"])[0])
            limit = min(int((q.get("limit") or ["20"])[0]), 100)
            with _lock:
                rows = _conn.execute(
                    "SELECT id, received_at, kind, body FROM raw WHERE id > ? ORDER BY id ASC LIMIT ?",
                    (since_id, limit),
                ).fetchall()
            return self._send(
                200,
                {
                    "rows": [
                        {"id": r[0], "received_at": r[1], "kind": r[2], "body": json.loads(r[3])}
                        for r in rows
                    ],
                    "last_id": rows[-1][0] if rows else since_id,
                },
            )
        if u.path == "/summary":
            days = float((q.get("days") or ["7"])[0])
            since = time.time() - days * 86400
            with _lock:
                rows = _conn.execute(
                    """SELECT metric, COUNT(*), AVG(value), SUM(value), MIN(value), MAX(value)
                       FROM samples WHERE start_ts >= ? AND value IS NOT NULL
                       GROUP BY metric ORDER BY metric""",
                    (since,),
                ).fetchall()
                lasts = {}
                for m, v, s in _conn.execute(
                    "SELECT metric, value, start_ts FROM samples WHERE start_ts >= ? ORDER BY start_ts ASC",
                    (since,),
                ).fetchall():
                    lasts[m] = {"value": v, "start": s}
            return self._send(
                200,
                {
                    "since": since,
                    "summary": [
                        {
                            "metric": r[0],
                            "n": r[1],
                            "avg": r[2],
                            "sum": r[3],
                            "min": r[4],
                            "max": r[5],
                            "last": lasts.get(r[0]),
                        }
                        for r in rows
                    ],
                },
            )
        return self._send(404, {"error": "not found"})

    def do_POST(self):
        u = urlparse(self.path)
        if u.path == "/upload":
            return self._upload(u)
        if u.path != "/ingest":
            return self._send(404, {"error": "not found"})
        if not self._authorized():
            return self._send(401, {"error": "unauthorized"})
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            return self._send(413, {"error": "payload too large"})
        raw = self.rfile.read(length) if length else b""
        try:
            payload = json.loads(raw.decode("utf-8") or "null")
        except Exception as exc:
            return self._send(400, {"error": "invalid json", "detail": str(exc)[:200]})
        kind = self.headers.get("automation-name") or "unknown"
        with _lock:
            _conn.execute(
                "INSERT INTO raw (received_at, kind, body) VALUES (?,?,?)",
                (time.time(), kind, json.dumps(payload, ensure_ascii=False)),
            )
            _conn.commit()
        items = normalize(payload)
        inserted = insert_items(items)
        return self._send(200, {"ok": True, "received": len(items), "inserted": inserted, "kind": kind})


    def do_DELETE(self):
        u = urlparse(self.path)
        if not self._authorized():
            return self._send(401, {"error": "unauthorized"})
        if u.path.startswith("/upload/"):
            try:
                uid = int(u.path.rsplit("/", 1)[1])
            except ValueError:
                return self._send(400, {"error": "bad upload id"})
            with _lock:
                row = _conn.execute("SELECT path FROM uploads WHERE id = ?", (uid,)).fetchone()
                _conn.execute("DELETE FROM uploads WHERE id = ?", (uid,))
                _conn.commit()
            if row and os.path.exists(row[0]):
                os.remove(row[0])
            return self._send(200, {"ok": True, "deleted": uid})
        return self._send(404, {"error": "not found"})

    def _upload(self, u):
        """Raw file upload (e.g. the Apple Health export zip). Streams to disk."""
        if not self._authorized():
            return self._send(401, {"error": "unauthorized"})
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return self._send(411, {"error": "content-length required"})
        if length > MAX_UPLOAD:
            return self._send(413, {"error": "file too large"})
        q = parse_qs(u.query)
        name = (q.get("name") or ["upload.zip"])[0].replace("/", "_")[:120]
        os.makedirs(UPLOAD_DIR, exist_ok=True)
        dest = os.path.join(UPLOAD_DIR, "%d-%s" % (int(time.time()), name))
        left = length
        with open(dest, "wb") as fh:
            while left > 0:
                chunk = self.rfile.read(min(1024 * 1024, left))
                if not chunk:
                    break
                fh.write(chunk)
                left -= len(chunk)
        if left:
            os.remove(dest)
            return self._send(400, {"error": "incomplete body"})
        with _lock:
            cur = _conn.execute(
                "INSERT INTO uploads (received_at, name, size, path) VALUES (?,?,?,?)",
                (time.time(), name, length, dest),
            )
            _conn.commit()
            uid = cur.lastrowid
        return self._send(200, {"ok": True, "id": uid, "name": name, "size": length})


if __name__ == "__main__":
    if not TOKEN:
        raise SystemExit("HEALTH_INGEST_TOKEN is required")
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print("health-ingest listening on 0.0.0.0:%d" % PORT, flush=True)
    srv.serve_forever()
