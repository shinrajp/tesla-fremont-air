#!/usr/bin/env python3
"""Fresh 10-minute school-sensor series plus peak helpers (raw AQI, with EPA-corrected beside it).

Used by post_map.py, card_sample.py and the watcher's group-post caption so that every chart
and every "peak" sentence is computed the same way:
  * the series is site/history.json (10-min raw AQI) joined with key_env.json (humidity + PM2.5
    per 10-min point) and then topped up to *now* with one small history call when the cached
    tail is older than max_age_min minutes (cost: ~4 points per missing 10-min row);
  * a cached humidity/PM row is only trusted when it reproduces the stored raw AQI for that
    timestamp (guards against rows overwritten by another sensor);
  * the peak is the true maximum raw 10-minute AQI inside the stated window, never a cached
    or earlier point.
Thresholds and alerts stay on raw AQI; the EPA-corrected number is display-only.
"""
import os, json, time, datetime
from zoneinfo import ZoneInfo
from watch import aqi, epa_aqi, KEY_ID

D = os.path.dirname(os.path.abspath(__file__))
SITE = os.path.join(D, "site")
PT = ZoneInfo("America/Los_Angeles")
KEY = int(KEY_ID)


def _cached():
    series, env = {}, {}
    hp = os.path.join(SITE, "history.json")
    if os.path.exists(hp):
        try:
            for t, a in (json.load(open(hp)).get("series") or {}).get(str(KEY)) or []:
                if a is not None:
                    series[int(t)] = int(a)
        except Exception:
            pass
    ep = os.path.join(D, "key_env.json")
    if os.path.exists(ep):
        try:
            env = {int(k): v for k, v in json.load(open(ep)).items()}
        except Exception:
            env = {}
    return series, env


def _fetch_tail(start, end, src):
    """One small key-sensor history call (humidity + pm2.5_atm, 10-min). Returns {t: (pm, rh)}."""
    import pa_api
    H = {"X-API-Key": os.environ.get("PURPLEAIR_API_KEY", "")}
    d = pa_api.get("https://api.purpleair.com/v1/sensors/%d/history?fields=humidity,pm2.5_atm&average=10"
                   "&start_timestamp=%d&end_timestamp=%d" % (KEY, int(start), int(end)), H, timeout=30, src=src)
    f = d.get("fields") or []
    out = {}
    if "time_stamp" not in f:
        return out
    it, ih, ip = f.index("time_stamp"), f.index("humidity") if "humidity" in f else None, \
        f.index("pm2.5_atm") if "pm2.5_atm" in f else None
    for row in d.get("data") or []:
        pm = row[ip] if ip is not None else None
        if pm is None:
            continue
        out[int(row[it])] = (pm, row[ih] if ih is not None else None)
    return out


def key_series(hours=72, max_age_min=15, fetch=True, src="peaks.tail"):
    """Sorted list of dicts {t, pm, rh, aqi, epa} for the last `hours`, topped up to now."""
    series, env = _cached()
    now = int(time.time())
    cut = now - int(hours * 3600)
    rows = {}
    for t, a in series.items():
        if t < cut:
            continue
        e = env.get(t) or {}
        pm, rh = e.get("pm"), e.get("humidity")
        if pm is None or abs(aqi(pm) - a) > 1:     # missing or belongs to another sensor: do not trust
            pm, rh = None, None
        rows[t] = {"t": t, "pm": pm, "rh": rh, "aqi": a}
    last = max(rows) if rows else cut
    if fetch and now - last > max_age_min * 60:
        try:
            for t, (pm, rh) in _fetch_tail(last + 1, now, src).items():
                if t >= cut:
                    rows[t] = {"t": t, "pm": pm, "rh": rh, "aqi": aqi(pm)}
        except Exception:
            pass
    out = []
    for t in sorted(rows):
        r = rows[t]
        r["epa"] = epa_aqi(r["pm"], r["rh"]) if r["pm"] is not None and r["rh"] is not None else None
        out.append(r)
    return out


def peak(rows, start_t, end_t=None):
    """Row with the highest raw AQI in [start_t, end_t] (earliest wins a tie), or None."""
    end_t = end_t if end_t is not None else 1 << 62
    win = [r for r in rows if start_t <= r["t"] <= end_t]
    if not win:
        return None
    m = max(r["aqi"] for r in win)
    return next(r for r in win if r["aqi"] == m)


def fmt_when(t):
    d = datetime.datetime.fromtimestamp(t, PT)
    return d.strftime("%a %-I:%M %p")


def window_start(hours=12, now=None):
    """Start of the stated window, rounded down to the hour, plus its label ('Wed 9 PM')."""
    now = now if now is not None else time.time()
    s = int((now - hours * 3600) // 3600 * 3600)
    return s, datetime.datetime.fromtimestamp(s, PT).strftime("%a %-I %p")


def peak_text(hours=12, rows=None, now=None, fetch=True):
    """('10-minute peak since Wed 9 PM: 113 raw (about 88 EPA-corrected) at about Thu 12:00 AM PT', info)."""
    now = now if now is not None else time.time()
    rows = rows if rows is not None else key_series(hours=max(hours, 24), fetch=fetch)
    s, lab = window_start(hours, now)
    p = peak(rows, s)
    if not p:
        return "", None
    epa = (" (about %d EPA-corrected)" % p["epa"]) if p.get("epa") is not None else ""
    txt = "10-minute peak since %s: %d raw%s at about %s PT" % (lab, p["aqi"], epa, fmt_when(p["t"]))
    return txt, dict(p, window_label=lab, window_start=s)
