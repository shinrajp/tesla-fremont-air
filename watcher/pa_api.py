#!/usr/bin/env python3
"""Shared PurpleAir request helper.

Logs estimated point use to points_log.jsonl. Never writes or prints the API key.

Point costs follow PurpleAir's published formula (develop.purpleair.com Billing > Pricing,
and community.purpleair.com/t/api-pricing/4523):

    total = endpoint_base + (sum of field costs) * data_rows

Base: get_sensors=5, get_sensor=1, get_sensor_history=2.
Averaged PM / humidity / temperature fields cost 2 points per row; single-channel
(_a / _b) fields cost 1; metadata fields (name, latitude, longitude) cost 1.
Estimates are rounded to those documented values and may differ slightly if PurpleAir
changes the table.
"""
import json, os, time, urllib.request, urllib.parse, urllib.error, datetime

D = os.path.dirname(os.path.abspath(__file__))
LOG = os.path.join(D, "points_log.jsonl")
SUMMARY = os.path.join(D, "points_daily.json")

BASE = {"sensors": 5, "sensor": 1, "history": 2}
FIELD_COST = {
    "pm2.5": 2, "pm2.5_atm": 2, "pm2.5_cf_1": 2,
    "pm2.5_10minute": 2, "pm2.5_30minute": 2, "pm2.5_60minute": 2,
    "pm2.5_6hour": 2, "pm2.5_24hour": 2, "pm2.5_1week": 2,
    "humidity": 2, "temperature": 2, "pressure": 2,
    "pm2.5_atm_a": 1, "pm2.5_atm_b": 1, "pm2.5_cf_1_a": 1, "pm2.5_cf_1_b": 1,
    "humidity_a": 1, "humidity_b": 1, "temperature_a": 1, "temperature_b": 1,
    "name": 1, "latitude": 1, "longitude": 1,
}


def _fields_list(fields):
    if not fields:
        return []
    if isinstance(fields, (list, tuple)):
        return [f.strip() for f in fields if f and f.strip()]
    return [f.strip() for f in str(fields).split(",") if f.strip()]


def field_points(fields):
    total = 0
    unknown = []
    for f in _fields_list(fields):
        if f in ("sensor_index", "time_stamp", "timestamp"):
            continue
        if f in FIELD_COST:
            total += FIELD_COST[f]
        else:
            # conservative default: averaged-style fields cost 2, channel suffixes 1
            c = 1 if f.endswith("_a") or f.endswith("_b") else 2
            total += c
            unknown.append(f)
    return total, unknown


def classify(url):
    path = url.split("?", 1)[0]
    if "/history" in path:
        return "history"
    if path.rstrip("/").split("/")[-1].isdigit() and "/sensors/" in path:
        return "sensor"
    return "sensors"


def estimate(kind, fields, rows):
    base = BASE.get(kind, 5)
    fp, _ = field_points(fields)
    return base + fp * int(rows or 0)


def _append(entry):
    entry.setdefault("t", int(time.time()))
    entry.setdefault("pt", datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    try:
        with open(LOG, "a") as fh:
            fh.write(json.dumps(entry, separators=(",", ":")) + "\n")
    except Exception:
        return
    try:
        day = entry["pt"][:10]
        cur = {}
        if os.path.exists(SUMMARY):
            cur = json.load(open(SUMMARY))
        slot = cur.get(day) or {"est_points": 0, "calls": 0, "rows": 0, "by": {}}
        slot["est_points"] += entry.get("est_points") or 0
        slot["calls"] += 1
        slot["rows"] += entry.get("rows") or 0
        src = entry.get("src") or entry.get("kind") or "other"
        slot["by"][src] = slot["by"].get(src, 0) + (entry.get("est_points") or 0)
        cur[day] = slot
        # keep ~90 days
        for k in list(cur):
            if k < day and len(cur) > 90:
                try:
                    if k < (datetime.date.fromisoformat(day) - datetime.timedelta(days=90)).isoformat():
                        del cur[k]
                except Exception:
                    pass
        tmp = SUMMARY + ".tmp"
        json.dump(cur, open(tmp, "w"), indent=2)
        os.replace(tmp, SUMMARY)
    except Exception:
        pass


def get(url, headers, timeout=30, src="unknown", fields=None):
    """GET a PurpleAir URL and log estimated points. `headers` must already include the key."""
    kind = classify(url)
    if fields is None:
        qs = url.split("?", 1)
        fields = ""
        if len(qs) == 2:
            for part in qs[1].split("&"):
                if part.startswith("fields="):
                    fields = urllib.parse.unquote(part.split("=", 1)[1])
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = json.loads(resp.read())
    rows = 0
    if isinstance(body, dict):
        if isinstance(body.get("data"), list):
            rows = len(body["data"])
        elif isinstance(body.get("sensor"), dict):
            rows = 1
    pts = estimate(kind, fields, rows)
    # store a short path, never headers or the key
    path = url.split("?", 1)[0].replace("https://api.purpleair.com/v1/", "")
    _append({"src": src, "kind": kind, "path": path[-80:], "fields": ",".join(_fields_list(fields)),
             "rows": rows, "est_points": pts})
    return body
