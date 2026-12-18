#!/usr/bin/env python3
"""Compact hourly and daily Raw AQI archives for the live-page chart ranges.

The 7-day site/history.json file stays at 10-minute resolution and is still
trimmed to 168 hours. These longer archives are never trimmed. publish.py
calls update_from_history() after each evidence refresh so new hours and
days are appended from already-fetched 10-minute points (no extra API calls).

A one-time backfill (`python3 chart_history.py --backfill`) may call the
PurpleAir history API for the school-area sensor only, at 60-minute
averages, and only for gaps not already covered by local files. Point cost
is estimated first and aborted if it would exceed MAX_POINTS.
"""
from __future__ import annotations

import csv
import json
import os
import sys
import time
from datetime import datetime, timedelta, date
from zoneinfo import ZoneInfo

D = os.path.dirname(os.path.abspath(__file__))
SITE = os.path.join(D, "site")
CACHE = os.path.join(D, "history")
HOURLY_PATH = os.path.join(SITE, "history_hourly.json")
DAILY_PATH = os.path.join(SITE, "history_daily.json")
PRIVATE_HOURLY = os.path.join(CACHE, "322702_hourly.json")
KEY = 322702
PT = ZoneInfo("America/Los_Angeles")
MAX_POINTS = 5000
SENSOR_START = date(2026, 8, 27)
# First day with a published daily mean in the existing archive.
FIRST_DAILY = date(2026, 10, 2)

from watch import aqi, epa_aqi


def _load_env():
    """Load .env into os.environ without printing values. Existing env wins."""
    path = os.path.join(D, ".env")
    if not os.path.exists(path):
        return
    try:
        with open(path) as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k, v = k.strip(), v.strip().strip('"').strip("'")
                if k and k not in os.environ:
                    os.environ[k] = v
    except Exception:
        pass


def now_ts():
    return int(time.time())


def pt_dt(ts):
    return datetime.fromtimestamp(int(ts), PT)


def hour_start(ts):
    dt = pt_dt(ts)
    return int(dt.replace(minute=0, second=0, microsecond=0).timestamp())


def day_key(ts):
    return pt_dt(ts).date().isoformat()


def day_noon(iso):
    d = date.fromisoformat(iso)
    return int(datetime(d.year, d.month, d.day, 12, 0, tzinfo=PT).timestamp())


def day_start(iso):
    d = date.fromisoformat(iso)
    return int(datetime(d.year, d.month, d.day, 0, 0, tzinfo=PT).timestamp())


def _atomic_write(path, obj):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(obj, fh, separators=(",", ":"))
    os.replace(tmp, path)


def load_hourly():
    if not os.path.exists(HOURLY_PATH):
        return {"updated": 0, "sensor": KEY, "resolution_min": 60, "start": None, "end": None, "points": []}
    try:
        doc = json.load(open(HOURLY_PATH))
    except Exception:
        doc = {}
    doc.setdefault("sensor", KEY)
    doc.setdefault("resolution_min", 60)
    doc.setdefault("points", [])
    return doc


def load_daily():
    if not os.path.exists(DAILY_PATH):
        return {"updated": 0, "sensor": KEY, "start": None, "end": None, "points": []}
    try:
        doc = json.load(open(DAILY_PATH))
    except Exception:
        doc = {}
    doc.setdefault("sensor", KEY)
    doc.setdefault("points", [])
    return doc


def _fmt_span(points, idx_t=0):
    if not points:
        return None, None
    t0, t1 = points[0][idx_t], points[-1][idx_t]
    return pt_dt(t0).strftime("%Y-%m-%d %H:%M PT"), pt_dt(t1).strftime("%Y-%m-%d %H:%M PT")


def _finalize_hourly(points):
    points = sorted(points, key=lambda p: p[0])
    # dedupe by hour, preferring a row that has EPA-corrected and a non-null raw
    by = {}
    for t, raw, epa in points:
        t = int(t)
        rec = by.get(t)
        if rec is None:
            by[t] = [t, raw, epa]
            continue
        if rec[1] is None and raw is not None:
            rec[1] = raw
        if rec[2] is None and epa is not None:
            rec[2] = epa
    out = [by[t] for t in sorted(by)]
    start, end = _fmt_span(out)
    return {
        "updated": now_ts(),
        "updated_pt": datetime.now(PT).strftime("%a %b %-d, %-I:%M %p PT"),
        "sensor": KEY,
        "resolution_min": 60,
        "start": start,
        "end": end,
        "n": len(out),
        "points": out,
    }


def _row_iso(row):
    """Accept [date, ...] or [t, raw, epa, max, emax, date]."""
    if not row:
        return None
    a = row[0]
    if isinstance(a, str) and len(a) >= 10 and a[4] == "-":
        return a[:10]
    if len(row) >= 6 and isinstance(row[5], str):
        return row[5][:10]
    if isinstance(a, (int, float)) and a > 10_000:
        return day_key(int(a))
    return None


def _daily_rec(iso, raw_mean, epa_mean, raw_max, epa_max):
    return [day_noon(iso), raw_mean, epa_mean, raw_max, epa_max, iso]


def _finalize_daily(points):
    """points: [date_iso, raw_mean, epa_mean, raw_max, epa_max] or t-first rows."""
    by = {}
    for row in points:
        iso = _row_iso(row)
        if not iso:
            continue
        if isinstance(row[0], str):
            vals = [row[1] if len(row) > 1 else None,
                    row[2] if len(row) > 2 else None,
                    row[3] if len(row) > 3 else None,
                    row[4] if len(row) > 4 else None]
        else:
            # t, raw_mean, epa_mean, raw_max, epa_max, date?
            vals = [row[1] if len(row) > 1 else None,
                    row[2] if len(row) > 2 else None,
                    row[3] if len(row) > 3 else None,
                    row[4] if len(row) > 4 else None]
        rec = by.get(iso)
        if rec is None:
            by[iso] = _daily_rec(iso, *vals)
            continue
        row = [iso] + vals
        rec_as = [iso, rec[1], rec[2], rec[3], rec[4]]
        # Daily mean prefers the 24-hour concentration AQI (CSV / long_history)
        # when it exists; 10-min/hourly means fill gaps only. Daily max is the
        # highest 10-min or hourly value. If a 24-hour mean exceeds the
        # observed max (AQI of a mean is not the mean of AQIs), lift the max
        # so the band is not inverted.
        inc = vals
        # rec is [t, raw_mean, epa_mean, raw_max, epa_max, date]
        for i in (1, 2):
            if rec[i] is None and inc[i-1] is not None:
                rec[i] = inc[i-1]
        for i in (3, 4):
            if inc[i-1] is None:
                continue
            rec[i] = inc[i-1] if rec[i] is None else max(rec[i], inc[i-1])
        if rec[1] is not None and (rec[3] is None or rec[3] < rec[1]):
            rec[3] = rec[1]
        if rec[2] is not None and (rec[4] is None or rec[4] < rec[2]):
            rec[4] = rec[2]
    out = [by[k] for k in sorted(by)]
    start = out[0][5] if out else None
    end = out[-1][5] if out else None
    return {
        "updated": now_ts(),
        "updated_pt": datetime.now(PT).strftime("%a %b %-d, %-I:%M %p PT"),
        "sensor": KEY,
        "start": start,
        "end": end,
        "n": len(out),
        "fields": ["t", "raw_mean", "epa_mean", "raw_max", "epa_max", "date"],
        "points": out,
    }


def save_hourly(points):
    doc = _finalize_hourly(points)
    _atomic_write(HOURLY_PATH, doc)
    return doc


def save_daily(points):
    doc = _finalize_daily(points)
    _atomic_write(DAILY_PATH, doc)
    return doc


# --- local sources ---

def points_from_history_json():
    """10-minute [t, raw, epa] from site/history.json evidence (or series+epa)."""
    path = os.path.join(SITE, "history.json")
    if not os.path.exists(path):
        return []
    try:
        doc = json.load(open(path))
    except Exception:
        return []
    ev = (doc.get("evidence") or {}).get("points") or []
    out = []
    if ev:
        for p in ev:
            t = p.get("t")
            if t is None or p.get("aqi") is None:
                continue
            out.append([int(t), int(p["aqi"]), None if p.get("epa") is None else int(p["epa"])])
        return out
    series = (doc.get("series") or {}).get(str(KEY), [])
    epa = {row[0]: row[1] for row in (doc.get("epa") or {}).get(str(KEY), []) if row}
    for row in series:
        if not row or row[1] is None:
            continue
        t = int(row[0])
        out.append([t, int(row[1]), None if epa.get(t) is None else int(epa[t])])
    return out


def points_from_hist10_pm():
    """Stale 10-min PM2.5 archive (Oct 23–Nov 22 2026) → raw AQI, no EPA."""
    path = os.path.join(D, "hist10_30d_322702.json")
    if not os.path.exists(path):
        return []
    try:
        rows = json.load(open(path))
    except Exception:
        return []
    out = []
    for row in rows:
        if not row or row[1] is None:
            continue
        try:
            t, pm = int(row[0]), float(row[1])
        except (TypeError, ValueError):
            continue
        out.append([t, aqi(pm), None])
    return out


def rows_from_daily_csv():
    """Existing long_history daily means (raw + EPA). No daily max."""
    path = os.path.join(CACHE, "pa", "322702_2026.csv")
    if not os.path.exists(path):
        return []
    out = []
    with open(path) as fh:
        r = csv.DictReader(fh)
        for rec in r:
            iso = rec.get("date")
            if not iso:
                continue
            def _num(k, as_int=False):
                v = rec.get(k)
                if v in (None, "", "None", "null"):
                    return None
                try:
                    return int(round(float(v))) if as_int else float(v)
                except (TypeError, ValueError):
                    return None
            raw = _num("aqi_raw", True)
            epa = _num("aqi_epa", True)
            if raw is None and rec.get("pm25_atm") not in (None, "", "None"):
                try:
                    raw = aqi(float(rec["pm25_atm"]))
                except (TypeError, ValueError):
                    raw = None
            if epa is None:
                pm = _num("pm25_atm")
                rh = _num("humidity")
                if pm is not None and rh is not None:
                    epa = epa_aqi(pm, rh)
            if raw is None and epa is None:
                continue
            out.append([iso, raw, epa, None, None])
    return out


def aggregate_hourly(fine_points):
    """Bucket 10-min [t, raw, epa] into PT hours → [hour_start, raw_mean, epa_mean]."""
    buckets = {}
    for t, raw, epa in fine_points:
        h = hour_start(t)
        b = buckets.setdefault(h, {"raw": [], "epa": []})
        if raw is not None:
            b["raw"].append(raw)
        if epa is not None:
            b["epa"].append(epa)
    out = []
    for h in sorted(buckets):
        b = buckets[h]
        raw = int(round(sum(b["raw"]) / len(b["raw"]))) if b["raw"] else None
        epa = int(round(sum(b["epa"]) / len(b["epa"]))) if b["epa"] else None
        if raw is None and epa is None:
            continue
        out.append([h, raw, epa])
    return out


def _hours_covered(pairs):
    """Count distinct PT hours represented by (ts, val) sample times."""
    return len({hour_start(t) for t, _ in pairs})


def aggregate_daily(fine_points, hourly_points=None):
    """Daily mean + max from 10-min and/or hourly points, keyed by PT date.

    Mean uses 10-minute samples when they cover at least 12 distinct hours;
    otherwise hourly samples (if they cover at least 12 hours). Max is the
    maximum of every 10-minute and hourly raw/EPA value that day, so a
    partial 10-minute tail cannot hide a higher hourly peak.
    """
    fine_by = {}
    for t, raw, epa in fine_points or []:
        iso = day_key(t)
        b = fine_by.setdefault(iso, {"raw": [], "epa": [], "tr": [], "te": []})
        if raw is not None:
            b["raw"].append(raw); b["tr"].append((t, raw))
        if epa is not None:
            b["epa"].append(epa); b["te"].append((t, epa))
    hour_by = {}
    for t, raw, epa in hourly_points or []:
        iso = day_key(t)
        b = hour_by.setdefault(iso, {"raw": [], "epa": [], "tr": [], "te": []})
        if raw is not None:
            b["raw"].append(raw); b["tr"].append((t, raw))
        if epa is not None:
            b["epa"].append(epa); b["te"].append((t, epa))

    out = []
    for iso in sorted(set(fine_by) | set(hour_by)):
        f = fine_by.get(iso) or {"raw": [], "epa": [], "tr": [], "te": []}
        h = hour_by.get(iso) or {"raw": [], "epa": [], "tr": [], "te": []}
        raws_all = f["raw"] + h["raw"]
        epas_all = f["epa"] + h["epa"]
        raw_max = int(max(raws_all)) if raws_all else None
        epa_max = int(max(epas_all)) if epas_all else None
        if f["raw"] and _hours_covered(f["tr"]) >= 12:
            raw_mean = int(round(sum(f["raw"]) / len(f["raw"])))
        elif h["raw"] and _hours_covered(h["tr"]) >= 12:
            raw_mean = int(round(sum(h["raw"]) / len(h["raw"])))
        elif f["raw"]:
            raw_mean = int(round(sum(f["raw"]) / len(f["raw"])))
        elif h["raw"]:
            raw_mean = int(round(sum(h["raw"]) / len(h["raw"])))
        else:
            raw_mean = None
        if f["epa"] and _hours_covered(f["te"]) >= 12:
            epa_mean = int(round(sum(f["epa"]) / len(f["epa"])))
        elif h["epa"] and _hours_covered(h["te"]) >= 12:
            epa_mean = int(round(sum(h["epa"]) / len(h["epa"])))
        elif f["epa"]:
            epa_mean = int(round(sum(f["epa"]) / len(f["epa"])))
        elif h["epa"]:
            epa_mean = int(round(sum(h["epa"]) / len(h["epa"])))
        else:
            epa_mean = None
        if raw_mean is None and epa_mean is None and raw_max is None:
            continue
        out.append([iso, raw_mean, epa_mean, raw_max, epa_max])
    return out


def merge_hourly(*groups):
    points = []
    for g in groups:
        points.extend(g or [])
    return _finalize_hourly(points)["points"]


def merge_daily(*groups):
    points = []
    for g in groups:
        points.extend(g or [])
    return _finalize_daily(points)["points"]


def update_from_history(hist=None):
    """Append newly published 10-min points into the long-range files. No API."""
    fine = []
    if hist and isinstance(hist, dict):
        ev = (hist.get("evidence") or {}).get("points") or []
        for p in ev:
            if p.get("t") is None or p.get("aqi") is None:
                continue
            fine.append([int(p["t"]), int(p["aqi"]), None if p.get("epa") is None else int(p["epa"])])
    if not fine:
        fine = points_from_history_json()
    if not fine:
        return load_hourly(), load_daily()

    new_hourly = aggregate_hourly(fine)
    new_daily = aggregate_daily(fine, new_hourly)
    hourly = merge_hourly(load_hourly().get("points"), new_hourly)
    daily = merge_daily(load_daily().get("points"), new_daily)
    hdoc = save_hourly(hourly)
    ddoc = save_daily(daily)
    return hdoc, ddoc


# --- optional one-time API backfill ---

def _pa_history(sid, start_ts, end_ts, fields, average, src):
    import pa_api
    _load_env()
    key = os.environ.get("PURPLEAIR_API_KEY", "")
    if not key:
        raise RuntimeError("PURPLEAIR_API_KEY is not set")
    import urllib.parse
    qs = (
        f"sensors/{sid}/history?start_timestamp={int(start_ts)}"
        f"&end_timestamp={int(end_ts)}&average={int(average)}"
        f"&fields={urllib.parse.quote(fields)}"
    )
    url = "https://api.purpleair.com/v1/" + qs
    return pa_api.get(url, {"X-API-Key": key}, timeout=90, src=src, fields=fields)


def _parse_pa_hourly(doc):
    """Return [hour_start, raw_aqi, epa_aqi_or_None] from a history payload."""
    fields = doc.get("fields") or []
    out = []
    for row in doc.get("data") or []:
        if not row:
            continue
        rec = dict(zip(fields, row)) if fields else {}
        t = rec.get("time_stamp") or rec.get("timestamp") or (row[0] if row else None)
        if t is None:
            continue
        try:
            t = int(t)
        except (TypeError, ValueError):
            continue
        pm = rec.get("pm2.5_atm")
        rh = rec.get("humidity")
        if pm is None:
            continue
        try:
            raw = aqi(float(pm))
        except (TypeError, ValueError):
            continue
        epa = epa_aqi(pm, rh) if rh is not None else None
        out.append([hour_start(t), raw, epa])
    return out


def estimate_cost(n_rows, n_fields, n_calls=1):
    # history base 2 + 2 points per averaged field per row
    return n_calls * 2 + n_fields * 2 * int(n_rows or 0)


def _chunk(start, end, days=10):
    x = int(start)
    end = int(end)
    step = days * 86400
    while x < end:
        y = min(end, x + step)
        yield x, y
        x = y


def plan_backfill():
    """Describe the missing windows and estimated point cost. No API call."""
    fine = points_from_history_json() + points_from_hist10_pm()
    existing_hourly = aggregate_hourly(fine)
    # also include any already-written hourly file
    existing_hourly = merge_hourly(existing_hourly, load_hourly().get("points"))
    have = {row[0] for row in existing_hourly}

    now = now_ts()
    # 30-day window should be hourly with EPA when possible.
    win30 = hour_start(now - 30 * 86400)
    # Year/All daily max from FIRST_DAILY.
    first = int(datetime(FIRST_DAILY.year, FIRST_DAILY.month, FIRST_DAILY.day, 0, 0, tzinfo=PT).timestamp())

    def missing_hours(lo, hi):
        t = hour_start(lo)
        hi = hour_start(hi)
        gaps = []
        cur = None
        while t <= hi:
            if t not in have:
                if cur is None:
                    cur = [t, t]
                else:
                    cur[1] = t
            elif cur is not None:
                gaps.append((cur[0], cur[1] + 3600))
                cur = None
            t += 3600
        if cur is not None:
            gaps.append((cur[0], cur[1] + 3600))
        return gaps

    # Fetch 1: 60-min pm+humidity for hours in the 30-day window that are
    # missing entirely, or that have raw AQI but no EPA-corrected value.
    by_h = {row[0]: row for row in existing_hourly}
    hist10min = points_from_history_json()
    # Stop at the first 10-min history.json point (that already has EPA).
    hi30 = min((p[0] for p in hist10min), default=now)

    def missing_epa_hours(lo, hi):
        t = hour_start(lo)
        hi = hour_start(hi)
        gaps = []
        cur = None
        while t <= hi:
            rec = by_h.get(t)
            need = rec is None or rec[2] is None
            if need:
                if cur is None:
                    cur = [t, t]
                else:
                    cur[1] = t
            elif cur is not None:
                gaps.append((cur[0], cur[1] + 3600))
                cur = None
            t += 3600
        if cur is not None:
            gaps.append((cur[0], cur[1] + 3600))
        return gaps

    gaps_30 = missing_epa_hours(win30, hi30)
    rows_30 = sum(max(0, (b - a) // 3600) for a, b in gaps_30)
    n_calls_30 = 0
    for a, b in gaps_30:
        n_calls_30 += len(list(_chunk(a, b, 10)))
    cost_30 = estimate_cost(rows_30, 2, n_calls=n_calls_30) if rows_30 else 0

    # Fetch 2: 60-min pm only, from first daily to start of 30-day window, for daily max.
    # Skip hours we already have (hist10 covers Oct 23–Nov 22).
    gaps_early = missing_hours(first, win30)
    rows_early = sum(max(0, (b - a) // 3600) for a, b in gaps_early)
    n_calls_early = 0
    for a, b in gaps_early:
        n_calls_early += len(list(_chunk(a, b, 10)))
    cost_early = estimate_cost(rows_early, 1, n_calls=n_calls_early) if rows_early else 0

    plan = {
        "have_hourly": len(have),
        "win30_pt": pt_dt(win30).strftime("%Y-%m-%d %H:%M PT"),
        "first_daily": FIRST_DAILY.isoformat(),
        "gaps_30": [(pt_dt(a).strftime("%Y-%m-%d %H:%M PT"), pt_dt(b).strftime("%Y-%m-%d %H:%M PT"), (b - a) // 3600) for a, b in gaps_30],
        "rows_30": rows_30,
        "cost_30": cost_30,
        "gaps_early": [(pt_dt(a).strftime("%Y-%m-%d %H:%M PT"), pt_dt(b).strftime("%Y-%m-%d %H:%M PT"), (b - a) // 3600) for a, b in gaps_early],
        "rows_early": rows_early,
        "cost_early": cost_early,
        "cost_total": cost_30 + cost_early,
        "gaps_30_ts": gaps_30,
        "gaps_early_ts": gaps_early,
    }
    return plan


def run_backfill(dry_run=False):
    plan = plan_backfill()
    print("Existing hourly buckets (from local 10-min sources + file):", plan["have_hourly"])
    print("30-day window starts:", plan["win30_pt"])
    print("30-day gaps (pm+humidity, 60-min):")
    for a, b, n in plan["gaps_30"]:
        print(f"  {a} → {b}  (~{n} hours)")
    if not plan["gaps_30"]:
        print("  none")
    print(f"  rows={plan['rows_30']}  est_points={plan['cost_30']}")
    print("Earlier gaps for daily max (pm only, 60-min):")
    for a, b, n in plan["gaps_early"]:
        print(f"  {a} → {b}  (~{n} hours)")
    if not plan["gaps_early"]:
        print("  none")
    print(f"  rows={plan['rows_early']}  est_points={plan['cost_early']}")
    print(f"TOTAL estimated points: {plan['cost_total']} (cap {MAX_POINTS})")

    if plan["cost_total"] > MAX_POINTS:
        print("Aborting fetch: estimated cost exceeds cap. Building from local sources only.")
        dry_run = True

    fetched = []
    spent = 0
    if not dry_run and (plan["gaps_30_ts"] or plan["gaps_early_ts"]):
        _load_env()
        # 30-day holes with humidity
        for a, b in plan["gaps_30_ts"]:
            for x, y in _chunk(a, b, 10):
                print(f"  fetch 60-min pm+humidity {pt_dt(x)} → {pt_dt(y)}", flush=True)
                doc = _pa_history(KEY, x, y, "pm2.5_atm,humidity", 60, "chart.hourly_backfill")
                rows = _parse_pa_hourly(doc)
                fetched.extend(rows)
                n = len(doc.get("data") or [])
                spent += estimate_cost(n, 2, 1)
                print(f"    got {len(rows)} hours (payload rows={n})")
        for a, b in plan["gaps_early_ts"]:
            for x, y in _chunk(a, b, 10):
                print(f"  fetch 60-min pm {pt_dt(x)} → {pt_dt(y)}", flush=True)
                doc = _pa_history(KEY, x, y, "pm2.5_atm", 60, "chart.hourly_backfill")
                rows = _parse_pa_hourly(doc)
                fetched.extend(rows)
                n = len(doc.get("data") or [])
                spent += estimate_cost(n, 1, 1)
                print(f"    got {len(rows)} hours (payload rows={n})")
        if fetched:
            _atomic_write(PRIVATE_HOURLY, {"updated": now_ts(), "points": fetched})

    fine = points_from_history_json() + points_from_hist10_pm()
    hourly = merge_hourly(
        aggregate_hourly(fine),
        load_hourly().get("points"),
        fetched,
        (json.load(open(PRIVATE_HOURLY)).get("points") if os.path.exists(PRIVATE_HOURLY) else []),
    )
    daily_csv = rows_from_daily_csv()
    daily = merge_daily(daily_csv, aggregate_daily(fine, hourly))
    hdoc = save_hourly(hourly)
    ddoc = save_daily(daily)
    print(f"Wrote {HOURLY_PATH} n={hdoc['n']} {hdoc['start']} → {hdoc['end']}")
    print(f"Wrote {DAILY_PATH} n={ddoc['n']} {ddoc['start']} → {ddoc['end']}")
    print(f"API points spent this run (estimated): {spent}")
    return {"hourly": hdoc, "daily": ddoc, "spent": spent, "plan": plan, "fetched": len(fetched)}


def compile_i18n():
    """Rebuild site/i18n.js from i18n_src/*.json, preserving the JS wrapper."""
    src = os.path.join(D, "i18n_src")
    js_path = os.path.join(SITE, "i18n.js")
    langs = ["en", "zh-Hans", "zh-Hant", "es"]
    packs = {}
    for lang in langs:
        packs[lang] = json.load(open(os.path.join(src, lang + ".json")))
    text = open(js_path).read()
    start = text.find("  const S = {")
    end = text.find("  function t(key, vars)", start)
    if start < 0 or end < 0:
        raise RuntimeError("could not locate const S in i18n.js")
    # Dump with the same style: 2-space indent inside the IIFE (which itself is at 2 spaces)
    body = json.dumps(packs, ensure_ascii=False, indent=2)
    # json.dumps is flush-left; indent the whole block by 2 spaces to match the file
    body_indented = "\n".join(("  " + line if line else line) for line in body.splitlines())
    new = text[:start] + "  const S = " + body_indented.lstrip() + ";\n" + text[end:]
    tmp = js_path + ".tmp"
    open(tmp, "w").write(new)
    os.replace(tmp, js_path)
    return js_path


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--compile-i18n" in argv:
        p = compile_i18n()
        print("compiled", p)
        return
    dry = "--dry-run" in argv or "--plan" in argv
    backfill = "--backfill" in argv or "--plan" in argv or dry or (not argv)
    if "--update" in argv and "--backfill" not in argv and "--plan" not in argv:
        h, d = update_from_history()
        print(f"hourly n={h.get('n')} {h.get('start')} → {h.get('end')}")
        print(f"daily n={d.get('n')} {d.get('start')} → {d.get('end')}")
        return
    run_backfill(dry_run=dry)


if __name__ == "__main__":
    main()
