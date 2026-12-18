#!/usr/bin/env python3
"""7-day evidence points, possible-factor hints, and daily spike highlights.

Flagged spike (documented on the page): 10-min AQI >= 76, or a jump of >= 35
above the prior 1-hour level. Consecutive flagged readings are grouped into
one episode. Hints are rule-based and never claim the facility caused a reading.
"""
import os, json, time, math, datetime, statistics, urllib.request
from zoneinfo import ZoneInfo
from watch import aqi, epa_aqi, is_burst, KEY_ID, BP
import context

D = os.path.dirname(os.path.abspath(__file__))
SITE = os.path.join(D, "site")
PT = ZoneInfo("America/Los_Angeles")
KEY = str(KEY_ID) if isinstance(KEY_ID, int) else "322702"
# KEY_ID in watch.py is "322702" as string actually - check: KEY_ID = "322702"
ENV_CACHE = os.path.join(D, "key_env.json")  # 10-min humidity + pm2.5_atm for EPA
SPIKES_JSON = os.path.join(SITE, "daily_spikes.json")
SPIKES_CSV = os.path.join(D, "spikes_daily.csv")
SUSPICIOUS_AQI = 76
JUMP = 35
GAP_SEC = 20 * 60  # group consecutive suspicious points if at most 20 min apart
OVERNIGHT = (22, 6)  # 10 PM inclusive through 6 AM exclusive

def _hour_in_pt(ts):
    return datetime.datetime.fromtimestamp(ts, PT).hour

def overnight(ts):
    h = _hour_in_pt(ts)
    return h >= OVERNIGHT[0] or h < OVERNIGHT[1]

def _pm_from_aqi(a):
    """Approximate inverse of watch.aqi, used only when raw PM is missing."""
    if a is None: return None
    a = int(a)
    for lo, hi, alo, ahi in BP:
        if a <= ahi:
            if ahi == alo: return float(lo)
            return max(0.0, (a - alo) * (hi - lo) / (ahi - alo) + lo)
    return 500.0

def _fmt_pt(ts, with_year=True):
    d = datetime.datetime.fromtimestamp(ts, PT)
    if with_year:
        return d.strftime("%a, %b %-d, %Y, %-I:%M %p PT")
    return d.strftime("%-I:%M %p")

def _fmt_day(ts):
    return datetime.datetime.fromtimestamp(ts, PT).strftime("%a, %b %-d, %Y")

def _wind_at(series, ts):
    """Most recent hourly wind row with t <= ts. series items have t, mph, from_deg, toward_school, calm."""
    past = [r for r in series if r.get("t") is not None and r["t"] <= ts]
    return past[-1] if past else None

def from_facility(wind):
    """True if the wind's 'from' direction is within the facility→school cone, even when calm."""
    if not wind or wind.get("from_deg") is None:
        return None
    br = context._bearing(context.SCHOOL, context.PLANT)
    return context._angdiff(wind["from_deg"], br) <= context.CONE

def possible_factors(aqi_10, others_median, burst, wind, ts):
    """Cautious, rule-based hint. Never asserts that the facility caused a reading."""
    factors = []
    localized = others_median is not None and aqi_10 is not None and (aqi_10 - others_median) >= 30
    area = (aqi_10 is not None and others_median is not None
            and aqi_10 >= 75 and others_median >= 51 and (aqi_10 - others_median) < 30)
    if localized:
        factors.append("Localized near school")
    elif area:
        factors.append("Area-wide rise")
    if burst:
        factors.append("short burst")

    hour = _hour_in_pt(ts) if ts else None
    is_overnight = ts is not None and overnight(ts)
    is_evening = hour is not None and 17 <= hour <= 22
    month = datetime.datetime.fromtimestamp(ts, PT).month if ts else None
    light = (not wind) or wind.get("calm") or (wind.get("mph") is not None and wind["mph"] < context.CALM_MPH)
    fac = from_facility(wind)
    toward = bool(wind and wind.get("toward_school") is True)

    wind_bit = None
    if toward:
        wind_bit = "wind from the facility toward the school"
        if light:
            wind_bit = "light wind from the facility toward the school"
    elif fac and light:
        wind_bit = "light wind from the facility direction"
    elif light and is_overnight:
        wind_bit = "light wind"

    if is_overnight:
        if wind_bit:
            wind_bit = "overnight/early morning, " + wind_bit
        else:
            wind_bit = "overnight/early morning"
    if wind_bit:
        factors.append(wind_bit)

    if area and is_evening and month in (11, 12, 1, 2):
        factors.append("likely regional (e.g. wood smoke/traffic)")
    elif area:
        factors.append("likely regional (e.g. traffic)")

    if not factors:
        return "Possible factors: No unusual pattern in the wind or nearby-sensor comparison at this time."
    # Capitalize only the first clause; keep later clauses lowercase as started.
    return "Possible factors: " + "; ".join(factors) + "."

def _median_at(others, t, window=2700):
    vals = []
    for s in others:
        cands = [p for p in s if abs(p[0] - t) <= window]
        if cands:
            vals.append(min(cands, key=lambda p: abs(p[0] - t))[1])
    return statistics.median(vals) if vals else None

def _a60_prior(points, i):
    """1-hour AQI from up to six 10-min samples *before* point i (the prior 1-hr level)."""
    win = points[max(0, i - 6):i]
    if not win:
        return None
    pms = []
    for p in win:
        pm = p.get("pm")
        if pm is None:
            pm = _pm_from_aqi(p["aqi"])
        pms.append(pm)
    return aqi(sum(pms) / len(pms))

def _a60_ending_here(points, i):
    """1-hour AQI ending at point i (for short-burst flag, same idea as the watcher)."""
    win = points[max(0, i - 5):i + 1]
    pms = []
    for p in win:
        pm = p.get("pm")
        if pm is None:
            pm = _pm_from_aqi(p["aqi"])
        pms.append(pm)
    return aqi(sum(pms) / len(pms)) if pms else None

def fetch_key_env(hours=168):
    """10-min humidity + pm2.5_atm for the key sensor, cached about hourly."""
    now = int(time.time())
    cut = now - hours * 3600
    cache = {}
    if os.path.exists(ENV_CACHE):
        try:
            raw = json.load(open(ENV_CACHE))
            cache = {int(k): v for k, v in raw.items()}
        except Exception:
            cache = {}
    have = [t for t in cache if t >= cut]
    ranges = []
    # Prefer the cache filled by publish.build_history. Only call the API if the
    # 7-day window is empty, the leading edge is missing, or the tail is >55 min old
    # (aligned with the hourly history refresh — not every 10-minute publish).
    if not have:
        ranges.append((cut, now))
    else:
        if min(have) > cut + 3600:
            ranges.append((cut, min(have) - 1))
        if now - max(have) >= 55 * 60:
            ranges.append((max(have) + 1, now))
    if not ranges:
        return cache
    H = {"X-API-Key": os.environ.get("PURPLEAIR_API_KEY", "")}
    def get(u):
        import pa_api
        return pa_api.get(u, H, timeout=30, src="evidence.env")
    for a, end in ranges:
      while a < end:
        b = min(end, a + 3 * 86400)
        try:
            d = get(f"https://api.purpleair.com/v1/sensors/322702/history?fields=humidity,pm2.5_atm&average=10&start_timestamp={int(a)}&end_timestamp={int(b)}")
            fields = d.get("fields") or []
            # data rows are [time, ...fields]
            name = {n: i + 1 for i, n in enumerate(fields)}  # +1 because time is index 0 if not in fields
            # PurpleAir history data is [timestamp, field1, field2, ...] in fields order
            idx_t = 0
            # If 'time_stamp' in fields, time may be first of fields; typically data[0] is unix time and fields are the rest.
            # Documented format: data is arrays matching `fields` PLUS time as first element when 'time_stamp' not requested.
            if fields and fields[0] in ("time_stamp", "timestamp"):
                ih = fields.index("humidity") if "humidity" in fields else None
                ip = fields.index("pm2.5_atm") if "pm2.5_atm" in fields else None
                for row in d.get("data") or []:
                    t = int(row[0])
                    rh = row[ih] if ih is not None else None
                    pm = row[ip] if ip is not None else None
                    cache[t] = {"humidity": rh, "pm": pm}
            else:
                # time first, then fields in listed order
                ih = (fields.index("humidity") + 1) if "humidity" in fields else None
                ip = (fields.index("pm2.5_atm") + 1) if "pm2.5_atm" in fields else None
                for row in d.get("data") or []:
                    t = int(row[0])
                    rh = row[ih] if ih is not None else None
                    pm = row[ip] if ip is not None else None
                    cache[t] = {"humidity": rh, "pm": pm}
        except Exception:
            pass
        a = b + 1
    # drop old
    cache = {t: v for t, v in cache.items() if t >= cut - 3600}
    tmp = ENV_CACHE + ".tmp"
    json.dump({str(t): v for t, v in cache.items()}, open(tmp, "w"))
    os.replace(tmp, ENV_CACHE)
    return cache

HEAL_TRIED = os.path.join(D, "env_heal_tried.json")

def env_ok(e, a):
    """A cached humidity/PM row is only usable if it has humidity and reproduces the stored raw AQI."""
    if not e or e.get("humidity") is None or e.get("pm") is None:
        return False
    return abs(aqi(e["pm"]) - a) <= 1   # tolerance: AQI rounding rule changed 2026-12-03 (truncate)

def heal_env(series, max_rows=12, src="evidence.env_heal"):
    """Fill key_env.json rows that are missing or inconsistent with the stored raw AQI (one tiny
    history call per row, ~6 points each, each timestamp tried at most once). Returns rows healed.
    Needed because comparison-sensor 60-minute rows once overwrote the key sensor's :00 rows."""
    cache = {}
    if os.path.exists(ENV_CACHE):
        try: cache = {int(k): v for k, v in json.load(open(ENV_CACHE)).items()}
        except Exception: cache = {}
    tried = {}
    if os.path.exists(HEAL_TRIED):
        try: tried = {int(k): v for k, v in json.load(open(HEAL_TRIED)).items()}
        except Exception: tried = {}
    now = int(time.time())
    # newest holes first; skip the live edge (the newest row may not be final yet)
    holes = [(tt, a) for tt, a in sorted(series, reverse=True)
             if tt < now - 1800 and not env_ok(cache.get(int(tt)), a) and int(tt) not in tried]
    if not holes or max_rows <= 0:
        return 0
    import pa_api
    H = {"X-API-Key": os.environ.get("PURPLEAIR_API_KEY", "")}
    healed, new_rows = 0, {}
    for tt, a in holes[:max_rows]:
        tt = int(tt)
        tried[tt] = now
        try:
            d = pa_api.get(f"https://api.purpleair.com/v1/sensors/322702/history?fields=humidity,pm2.5_atm&average=10"
                           f"&start_timestamp={tt+599}&end_timestamp={tt+601}", H, timeout=30, src=src)
            # PurpleAir selects a 10-min row by the END of its window but labels it with the START,
            # so the row labelled tt is returned for a range that contains tt+600.
            f = d.get("fields") or []
            if "time_stamp" not in f: continue
            it, ih, ip = f.index("time_stamp"), f.index("humidity"), f.index("pm2.5_atm")
            for row in d.get("data") or []:
                if int(row[it]) == tt and row[ip] is not None:
                    e = {"humidity": row[ih], "pm": row[ip]}
                    if e["humidity"] is not None and abs(aqi(e["pm"]) - a) <= 1:
                        new_rows[tt] = e; healed += 1
                    break
        except Exception:
            pass
        time.sleep(0.4)
    if new_rows:  # re-read right before writing so rows merged by publish.py meanwhile are not lost
        try: cache = {int(k): v for k, v in json.load(open(ENV_CACHE)).items()}
        except Exception: pass
        cache.update(new_rows)
        tmp = ENV_CACHE + ".tmp"
        json.dump({str(k): v for k, v in cache.items()}, open(tmp, "w")); os.replace(tmp, ENV_CACHE)
    cut = now - 10 * 86400
    tmp = HEAL_TRIED + ".tmp"
    json.dump({str(k): v for k, v in tried.items() if k >= cut}, open(tmp, "w")); os.replace(tmp, HEAL_TRIED)
    return healed

def build_points(history, wind_series, env=None):
    """Enrich the key-sensor 10-min series with EPA, others' median, wind, burst, factors."""
    series = sorted((history.get("series") or {}).get("322702") or history.get("series", {}).get(KEY) or [])
    others = [sorted(s) for sid, s in (history.get("series") or {}).items() if str(sid) != "322702"]
    env = env or {}
    # resolution
    deltas = [series[i+1][0] - series[i][0] for i in range(min(20, len(series)-1))] if len(series) > 1 else []
    res = 10
    if deltas:
        med = sorted(deltas)[len(deltas)//2]
        res = max(10, int(round(med / 60.0)))
    points = []
    for t, a in series:
        e = env.get(int(t)) or env.get(t) or {}
        # env keys might be int; also try nearest 10 min
        if not e:
            e = env.get(int(round(t / 600) * 600)) or {}
        if e and not env_ok(e, a):
            # humidity/PM row missing or not this sensor's reading for this timestamp: do not use it
            e = {}
        pm = e.get("pm")
        rh = e.get("humidity")
        epa = epa_aqi(pm, rh) if pm is not None and rh is not None else None
        w = _wind_at(wind_series, t)
        wind = None
        if w:
            wind = {"t": w.get("t"), "mph": w.get("mph"), "from_deg": w.get("from_deg"),
                    "from_compass": w.get("from_compass"), "calm": w.get("calm"),
                    "toward_school": w.get("toward_school")}
        points.append({
            "t": int(t), "aqi": a, "pm": pm, "humidity": rh, "aqi_epa": epa,
            "median": _median_at(others, t),
            "wind": wind,
        })
    for i, p in enumerate(points):
        a60 = _a60_ending_here(points, i)
        a60p = _a60_prior(points, i)
        p["a60"] = a60
        p["a60_prior"] = a60p
        p["burst"] = is_burst(p["aqi"], a60) if a60 is not None else False
        p["jump"] = a60p is not None and (p["aqi"] - a60p) >= JUMP
        p["suspicious"] = p["aqi"] >= SUSPICIOUS_AQI or p["jump"]
        p["localized"] = p["median"] is not None and (p["aqi"] - p["median"]) >= 30
        p["overnight"] = overnight(p["t"])
        p["from_facility"] = from_facility(p["wind"])
        p["factors"] = possible_factors(p["aqi"], p["median"], p["burst"], p["wind"], p["t"])
    avg = round(sum(p["aqi"] for p in points) / len(points)) if points else None
    return {
        "resolution_min": res,
        "average": avg,
        "subtitle": (f"School-area sensor, {res}-minute raw AQI"
                     + ("" if res == 10 else f" (stored resolution is {res} minutes, not 10)")),
        "points": points,
    }

def group_episodes(points):
    """Group consecutive suspicious 10-min readings into episodes (start–end, peak)."""
    eps, cur = [], None
    for p in points:
        if not p.get("suspicious"):
            continue
        t = p["t"]
        if cur and t - cur["end"] <= GAP_SEC:
            cur["end"] = t
            cur["n"] += 1
            if p["aqi"] > cur["peak"]:
                cur["peak"] = p["aqi"]
                cur["peak_t"] = t
                cur["peak_point"] = p
        else:
            if cur:
                eps.append(cur)
            cur = {"start": t, "end": t, "peak": p["aqi"], "peak_t": t, "peak_point": p, "n": 1}
    if cur:
        eps.append(cur)
    out = []
    for e in eps:
        p = e["peak_point"]
        out.append({
            "id": datetime.datetime.fromtimestamp(e["peak_t"], PT).strftime("%Y-%m-%dT%H:%M"),
            "start": e["start"], "end": e["end"],
            "start_pt": _fmt_pt(e["start"]), "end_pt": _fmt_pt(e["end"]),
            "peak": e["peak"], "peak_t": e["peak_t"], "peak_pt": _fmt_pt(e["peak_t"]),
            "peak_epa": p.get("aqi_epa"), "others_median": p.get("median"),
            "wind_from_facility": p.get("from_facility"),
            "wind_mph": (p.get("wind") or {}).get("mph"),
            "wind_from": (p.get("wind") or {}).get("from_compass"),
            "overnight": overnight(e["peak_t"]),
            "localized": bool(p.get("localized")),
            "short_burst": bool(p.get("burst")),
            "jump": bool(p.get("jump")),
            "factors": p.get("factors"),
            "n": e["n"],
        })
    return out

def _day_means(points, start, end):
    xs = [p for p in (points or []) if start <= p["t"] < end]
    if not xs:
        return None, None
    mean_aqi = round(sum(p["aqi"] for p in xs) / len(xs))
    meds = [p["median"] for p in xs if p.get("median") is not None]
    mean_others = round(sum(meds) / len(meds)) if meds else None
    return mean_aqi, mean_others

def _short_day(date_iso):
    d = datetime.date.fromisoformat(date_iso)
    return d.strftime("%a %b %-d")

def _short_time(ts):
    return datetime.datetime.fromtimestamp(ts, PT).strftime("%-I:%M %p")

def day_summary_line(date_iso, episodes, mean_aqi, mean_others):
    """One factual line for a calendar day. No source attribution."""
    head = _short_day(date_iso)
    n = len(episodes)
    mean_bit = ""
    if mean_aqi is not None and mean_others is not None:
        mean_bit = f"; daily mean AQI {mean_aqi} vs others' {mean_others}"
    elif mean_aqi is not None:
        mean_bit = f"; daily mean AQI {mean_aqi}"
    if n == 0:
        return f"{head}: no flagged episodes{mean_bit}."
    ovn = sum(1 for e in episodes if e.get("overnight"))
    loc_peak = False
    mx = max(episodes, key=lambda e: e["peak"])
    loc_peak = bool(mx.get("localized"))
    if n == 1:
        ep = f"1 flagged episode" + (" (overnight)" if ovn else "")
    else:
        ep = f"{n} flagged episodes" + (f" ({ovn} overnight)" if ovn else "")
    peak = f"peak {mx['peak']} at {_short_time(mx['peak_t'])}"
    if loc_peak:
        peak += ", localized"
    wf_yes = sum(1 for e in episodes if e.get("wind_from_facility") is True)
    wf_known = sum(1 for e in episodes if e.get("wind_from_facility") is not None)
    wind = f"wind from facility {wf_yes} of {wf_known}" if wf_known else "wind from facility n/a"
    epa = mx.get("peak_epa")
    epa_bit = f"; max EPA-corrected {epa}" if epa is not None else ""
    return f"{head}: {ep}, {peak}; {wind}{epa_bit}{mean_bit}."

def week_summary(days):
    eps = [e for d in days for e in d.get("episodes") or []]
    ovn = sum(1 for e in eps if e.get("overnight"))
    loc = sum(1 for e in eps if e.get("localized"))
    wf_yes = sum(1 for e in eps if e.get("wind_from_facility") is True)
    wf_known = sum(1 for e in eps if e.get("wind_from_facility") is not None)
    pct = round(100 * wf_yes / wf_known) if wf_known else None
    worst = None
    for d in days:
        for e in d.get("episodes") or []:
            if not worst or e["peak"] > worst["peak"] or (e["peak"] == worst["peak"] and e["peak_t"] > worst["peak_t"]):
                worst = dict(e, date=d["date"], date_pt=d["date_pt"])
    n = len(eps)
    line = f"This 7-day window: {n} flagged episode" + ("" if n == 1 else "s")
    line += f", {ovn} overnight, {loc} localized"
    if wf_known:
        line += f", wind from facility in {wf_yes} of {wf_known}" + (f" ({pct}%)" if pct is not None else "")
    if worst:
        line += f". Worst peak: {worst['peak']} on {_short_day(worst['date'])} at {_short_time(worst['peak_t'])}."
    else:
        line += ". No flagged episodes."
    return {
        "episodes": n, "overnight": ovn, "localized": loc,
        "wind_from_facility": wf_yes, "wind_known": wf_known, "wind_from_pct": pct,
        "worst_date": worst["date"] if worst else None,
        "worst_peak": worst["peak"] if worst else None,
        "worst_peak_pt": worst.get("peak_pt") if worst else None,
        "line": line,
    }

def by_day(episodes, days=7, now=None, t0=None, points=None):
    """Calendar days in the 7-day evidence window (PT), newest first, including quiet days."""
    now = now or time.time()
    today = datetime.datetime.fromtimestamp(now, PT).date()
    if t0:
        start_day = datetime.datetime.fromtimestamp(t0, PT).date()
        n = (today - start_day).days + 1
        # cap at 8 so a 168-hour window that crosses 8 dates is fully listed
        days = max(days, min(8, n))
    buckets = []
    for i in range(days):
        day = today - datetime.timedelta(days=i)
        start = datetime.datetime.combine(day, datetime.time(), tzinfo=PT).timestamp()
        end = start + 86400
        items = [e for e in episodes if start <= e["peak_t"] < end]
        items.sort(key=lambda e: e["peak_t"])
        mean_aqi, mean_others = _day_means(points, start, end)
        buckets.append({
            "date": day.isoformat(),
            "date_pt": datetime.datetime.combine(day, datetime.time(), tzinfo=PT).strftime("%a, %b %-d, %Y"),
            "episodes": items,
            "mean_aqi": mean_aqi,
            "mean_others": mean_others,
            "summary": day_summary_line(day.isoformat(), items, mean_aqi, mean_others),
        })
    return buckets


def wind_rose(points):
    """Compare wind-from directions during official flagged spikes vs lower-AQI hours.

    Correlation only — no source attribution. Lower-AQI hours are 10-min readings
    under 50, well below the official spike level of 76. Bins match the 16-point compass.
    """
    fac_deg = round(context._bearing(context.SCHOOL, context.PLANT))
    def _deg(p):
        if p.get("from_deg") is not None:
            return p["from_deg"]
        return (p.get("wind") or {}).get("from_deg")
    def _mph(p):
        if p.get("mph") is not None:
            return p["mph"]
        return (p.get("wind") or {}).get("mph")
    def _calm(p):
        if p.get("calm") is not None:
            return p["calm"]
        return (p.get("wind") or {}).get("calm")
    spike_pts = [p for p in (points or []) if p.get("suspicious") and _deg(p) is not None]
    low_pts = [p for p in (points or []) if (p.get("aqi") or 0) < 50 and not p.get("suspicious") and _deg(p) is not None]

    def pack(rows):
        counts = [0] * 16
        light = 0
        for p in rows:
            counts[int((_deg(p) + 11.25) % 360 // 22.5)] += 1
            mph = _mph(p)
            if _calm(p) or (mph is not None and mph < context.CALM_MPH):
                light += 1
        n = len(rows)
        fac_n = sum(1 for p in rows if p.get("from_facility") is True)
        pct = [round(100.0 * c / n, 1) if n else 0 for c in counts]
        return {
            "n": n,
            "light": light,
            "light_pct": round(100 * light / n) if n else 0,
            "from_facility": fac_n,
            "from_facility_pct": round(100 * fac_n / n) if n else 0,
            "counts": counts,
            "pct": pct,
        }

    return {
        "bins": 16,
        "compass": list(context.COMPASS),
        "low_aqi": 50,
        "light_mph": context.CALM_MPH,
        "facility_from_deg": fac_deg,
        "facility_from_compass": context._compass(fac_deg),
        "spikes": pack(spike_pts),
        "low": pack(low_pts),
        "caption": (f"Correlation only — this is not a claim of cause. Green mark: wind from the facility ({fac_deg}°, {context._compass(fac_deg)})."),
    }

def write_records(days, points=None):
    """Write daily_spikes.json and upsert spikes_daily.csv (one summary line per date)."""
    rec = {
        "updated": int(time.time()),
        "updated_pt": datetime.datetime.now(PT).strftime("%a %b %-d, %-I:%M %p PT"),
        "definition": "A flagged spike is a 10-minute AQI of 76 or higher, or a jump of 35 or more above the prior 1-hour level. Consecutive readings are grouped as one episode.",
        "resolution_min": 10,
        "week": week_summary(days),
        "wind_rose": wind_rose(points),
        "days": days,
    }
    os.makedirs(SITE, exist_ok=True)
    tmp = SPIKES_JSON + ".tmp"
    json.dump(rec, open(tmp, "w"), separators=(",", ":"))
    os.replace(tmp, SPIKES_JSON)

    # CSV: one line per date, upsert
    header = ("date,episodes,overnight_episodes,localized_episodes,max_peak_aqi,max_peak_epa,"
              "max_peak_time_pt,others_median_at_max,wind_from_facility,factors_at_max,"
              "mean_aqi,mean_others,wind_from_count,wind_known,summary\n")
    rows = {}
    if os.path.exists(SPIKES_CSV):
        for line in open(SPIKES_CSV):
            if not line.strip() or line.startswith("date,"):
                continue
            date = line.split(",", 1)[0]
            rows[date] = line if line.endswith("\n") else line + "\n"
    for day in days:
        eps = day["episodes"]
        def csv_esc(s):
            s = "" if s is None else str(s)
            if "," in s or '"' in s:
                return '"' + s.replace('"', '""') + '"'
            return s
        mean_aqi = "" if day.get("mean_aqi") is None else day["mean_aqi"]
        mean_others = "" if day.get("mean_others") is None else day["mean_others"]
        if not eps:
            rows[day["date"]] = ",".join([
                day["date"], "0", "0", "0", "", "", "", "", "", "",
                str(mean_aqi), str(mean_others), "0", "0",
                csv_esc(day.get("summary")),
            ]) + "\n"
            continue
        mx = max(eps, key=lambda e: e["peak"])
        wf = mx["wind_from_facility"]
        wf_s = "" if wf is None else ("yes" if wf else "no")
        epa = "" if mx.get("peak_epa") is None else mx["peak_epa"]
        med = "" if mx.get("others_median") is None else mx["others_median"]
        wf_yes = sum(1 for e in eps if e.get("wind_from_facility") is True)
        wf_known = sum(1 for e in eps if e.get("wind_from_facility") is not None)
        rows[day["date"]] = (
            f"{day['date']},{len(eps)},{sum(1 for e in eps if e['overnight'])},"
            f"{sum(1 for e in eps if e['localized'])},{mx['peak']},{epa},"
            f"{csv_esc(mx['peak_pt'])},{med},{wf_s},{csv_esc(mx.get('factors'))},"
            f"{mean_aqi},{mean_others},{wf_yes},{wf_known},{csv_esc(day.get('summary'))}\n"
        )
    with open(SPIKES_CSV, "w") as fh:
        fh.write(header)
        for date in sorted(rows):
            fh.write(rows[date])
    return rec

def build(history, wind_series):
    """Full evidence bundle for history.json / the live page."""
    try:
        env = fetch_key_env(168)
    except Exception:
        env = {}
    try:  # a few rows per publish at most; each timestamp is tried once
        key_ser = sorted((history.get("series") or {}).get("322702") or [])
        if heal_env(key_ser, max_rows=12):
            env = {int(k): v for k, v in json.load(open(ENV_CACHE)).items()}
    except Exception:
        pass
    ev = build_points(history, wind_series, env)
    episodes = group_episodes(ev["points"])
    t0 = ev["points"][0]["t"] if ev["points"] else None
    days = by_day(episodes, 7, t0=t0, points=ev["points"])
    rec = write_records(days, ev["points"])
    # Compact points for the page (drop bulky wind objects; keep flags + factors)
    compact = []
    for p in ev["points"]:
        w = p.get("wind") or {}
        compact.append({
            "t": p["t"], "aqi": p["aqi"], "epa": p.get("aqi_epa"), "median": p.get("median"),
            "mph": w.get("mph"), "from": w.get("from_compass"), "from_deg": w.get("from_deg"),
            "toward": w.get("toward_school"), "calm": w.get("calm"),
            "burst": p.get("burst"), "suspicious": p.get("suspicious"), "jump": p.get("jump"),
            "localized": p.get("localized"), "overnight": p.get("overnight"),
            "from_facility": p.get("from_facility"), "factors": p.get("factors"),
        })
    return {
        "resolution_min": ev["resolution_min"],
        "average": ev["average"],
        "subtitle": ev["subtitle"],
        "definition": rec["definition"],
        "points": compact,
        "spikes": rec,
    }
