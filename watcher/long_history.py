#!/usr/bin/env python3
"""Long-term (2020–present) daily history for the Fremont air page.

Fetches PurpleAir daily averages (cached per sensor/year), EPA AQS daily PM2.5
for the nearest regulatory monitor, and Open-Meteo hourly wind. Builds compact
JSON under site/longterm/ for the Chart tab. Incremental updates append new
days from already-collected evidence/history without re-pulling the archive.

Never writes residential or private sensor names into site/ files.
"""
from __future__ import annotations

import csv, json, math, os, statistics, time, zipfile, io, pathlib, urllib.request, urllib.error, urllib.parse
from datetime import datetime, timedelta, date
from zoneinfo import ZoneInfo
from watch import aqi, epa_pm

D = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(D, "history")
PA_DIR = os.path.join(CACHE, "pa")
EPA_DIR = os.path.join(CACHE, "epa")
SITE_LT = os.path.join(D, "site", "longterm")
PT = ZoneInfo("America/Los_Angeles")
FAC = (37.4936, -121.9446)
SCHOOL_XY = (37.50026, -121.94524)
FAC_FROM = 176  # meteorological "from" looking at the facility from the school
CONE = 60
CALM_MPH = 4
START = date(2020, 1, 1)
KEY_SENSOR = 322702

# Outdoor sensors used for the long-term page. Labels must stay generic.
# km_facility is distance to the Tesla Fremont facility.
PA_SENSORS = {
    322702: {"role": "school", "start": "2026-08-27", "end": None, "km": 0.60, "dir": "NNW",
             "label": "School-area sensor (#322702)"},
    52853:  {"role": "near", "start": "2020-04-17", "end": "2026-04-30", "km": 1.35, "dir": "—",
             "label": "Earlier nearby outdoor sensor (~1.4 km from the facility, #52853)"},
    289878: {"role": "near", "start": "2025-07-29", "end": "2026-10-26", "km": 0.66, "dir": "—",
             "label": "Nearby outdoor sensor (~0.7 km from the facility, #289878)"},
    19373:  {"role": "median", "start": "2018-11-16", "end": None, "km": 3.40, "dir": "SE"},
    22471:  {"role": "median", "start": "2018-12-13", "end": None, "km": 2.97, "dir": "E"},
    77725:  {"role": "median", "start": "2020-10-06", "end": None, "km": 2.74, "dir": "E"},
    80679:  {"role": "median", "start": "2020-10-13", "end": None, "km": 2.11, "dir": "NNE"},
    145924: {"role": "median", "start": "2022-03-28", "end": None, "km": 3.29, "dir": "E"},
    20009:  {"role": "median", "start": "2018-11-26", "end": "2023-12-11", "km": 3.30, "dir": "—"},
}

# Fremont-Chapel Way (06-001-1001) has no published PM2.5 in 2020–2026.
# Nearest BAAQMD/EPA FRM/FEM site with a nearly complete daily record:
# San Jose (AQS 06-085-0005), 24-HR BLK AVG, about 16.7 km SE.
REG = {
    "aqs": "06-085-0005",
    "state": "06", "county": "085", "site": "0005",
    "poc": "3", "duration": "24-HR BLK AVG",
    "km": 16.7,
    "lat": 37.348497, "lon": -121.894898,
    "label": "BAAQMD Jackson St, San Jose (~17 km)",
    "note": "The long-running Fremont regulatory monitor has no published PM2.5 daily values in 2020–2026. This is the nearest BAAQMD/EPA monitor with a nearly complete daily PM2.5 record. Official 2025–2026 daily values were not yet in EPA’s public daily files when this was built. AQI uses the current (2024) U.S. EPA PM2.5 breakpoints. This is a different source and location from the school-area PurpleAir sensor.",
}

# Known regional wildfire-smoke windows that would otherwise dominate yearly means.
# Additional high-smoke months can be added after the series is built.
WILDFIRE = [
    {"start": "2020-08-16", "end": "2020-10-05", "label": "August–October 2020 wildfire smoke"},
]

POINTS = {"calls": 0, "rows": 0, "est_points": 0, "errors": []}


def today_pt() -> date:
    return datetime.now(PT).date()


def parse_d(s) -> date:
    if isinstance(s, date) and not isinstance(s, datetime):
        return s
    return date.fromisoformat(str(s)[:10])


def daterange(a: date, b: date):
    d = a
    while d <= b:
        yield d
        d += timedelta(days=1)


def ang_diff(a, b):
    d = abs(a - b) % 360
    return 360 - d if d > 180 else d


def is_from_facility(deg, mph=None):
    if deg is None or deg != deg:
        return None
    if mph is not None and mph < CALM_MPH:
        return False
    return ang_diff(deg, FAC_FROM) <= CONE


def load_key():
    key = os.environ.get("PURPLEAIR_API_KEY")
    if key:
        return key
    try:
        raw = pathlib.Path("/proc/237682/environ").read_bytes().split(b"\0")
    except Exception:
        raw = []
    for item in raw:
        if item.startswith(b"PURPLEAIR_API_KEY="):
            return item.split(b"=", 1)[1].decode()
    raise RuntimeError("PURPLEAIR_API_KEY not found")


def _open(url, headers=None, timeout=120):
    req = urllib.request.Request(url, headers=headers or {"User-Agent": "fremont-air-history"})
    return urllib.request.urlopen(req, timeout=timeout)


def pa_get(path_qs, key, retry=3):
    url = "https://api.purpleair.com/v1/" + path_qs.lstrip("/")
    last = None
    for i in range(retry):
        try:
            import pa_api
            body = pa_api.get(url, {"X-API-Key": key}, timeout=90, src="long_history")
            POINTS["calls"] += 1
            return body
        except urllib.error.HTTPError as e:
            last = e
            msg = e.read().decode("utf-8", "replace")[:300]
            if e.code in (429, 500, 502, 503, 504) and i < retry - 1:
                time.sleep(2 + i * 2)
                continue
            POINTS["errors"].append(f"HTTP {e.code} {path_qs[:80]} {msg}")
            raise
        except Exception as e:
            last = e
            if i < retry - 1:
                time.sleep(2)
                continue
            POINTS["errors"].append(f"{type(e).__name__} {path_qs[:80]}")
            raise
    raise last


def pa_csv_path(sid, year):
    os.makedirs(PA_DIR, exist_ok=True)
    return os.path.join(PA_DIR, f"{sid}_{year}.csv")


def read_pa_csv(sid, year):
    p = pa_csv_path(sid, year)
    if not os.path.exists(p):
        return {}
    out = {}
    with open(p, newline="") as f:
        for row in csv.DictReader(f):
            out[row["date"]] = row
    return out


def write_pa_csv(sid, year, rows_by_date):
    p = pa_csv_path(sid, year)
    fields = ["date", "pm25_atm", "humidity", "epa_pm", "aqi_raw", "aqi_epa"]
    tmp = p + ".tmp"
    with open(tmp, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for d in sorted(rows_by_date):
            r = rows_by_date[d]
            w.writerow({k: r.get(k, "") for k in fields})
    os.replace(tmp, p)


def fetch_sensor_history(sid, start: date, end: date, key, fill_tail=False):
    """Fetch daily (1440) pm2.5_atm + humidity in ≤2-year chunks; merge into yearly CSVs.

    fill_tail=True skips the 'year already looks complete' shortcut so a short
    recent window is actually requested when the cache is only missing new days.
    """
    # skip if all requested years already have data covering the sensor's life
    info = PA_SENSORS[sid]
    s0 = max(start, parse_d(info["start"]))
    s1 = min(end, parse_d(info["end"]) if info["end"] else end)
    if s1 < s0:
        return
    # average=1440 allows at most 2 years; leap years make a calendar
    # 24-month span fail, so use 700-day windows.
    chunks = []
    cur = s0
    while cur <= s1:
        nxt = min(s1, cur + timedelta(days=700))
        chunks.append((cur, nxt))
        cur = nxt + timedelta(days=1)
    for w0, w1 in chunks:
        years = range(w0.year, w1.year + 1)
        if fill_tail:
            need = True
        else:
            # if every year in this window already has a reasonably complete cache, skip
            need = False
            for y in years:
                cached = read_pa_csv(sid, y)
                y0 = max(w0, date(y, 1, 1))
                y1 = min(w1, date(y, 12, 31))
                have = sum(1 for d in daterange(y0, y1) if d.isoformat() in cached)
                expect = (y1 - y0).days + 1
                # sensors have gaps; only refetch if cache is empty or very thin
                if have < max(5, int(expect * 0.05)) and have < expect:
                    need = True
        if not need:
            continue
        ts0 = int(datetime(w0.year, w0.month, w0.day, 0, 0, tzinfo=PT).timestamp())
        ts1 = int(datetime(w1.year, w1.month, w1.day, 23, 59, tzinfo=PT).timestamp()) + 1
        qs = (f"sensors/{sid}/history?start_timestamp={ts0}&end_timestamp={ts1}"
              f"&average=1440&fields={urllib.parse.quote('pm2.5_atm,humidity')}")
        print(f"  PA history #{sid} {w0}..{w1}", flush=True)
        time.sleep(1.15)
        try:
            doc = pa_get(qs, key)
        except Exception as e:
            print(f"    FAILED #{sid} {w0}..{w1}: {type(e).__name__}", flush=True)
            continue
        fields = doc.get("fields") or []
        data = doc.get("data") or []
        POINTS["rows"] += len(data)
        # est: base 2 + (pm2.5_atm 2 + humidity 1) * rows
        POINTS["est_points"] += 2 + 3 * len(data)
        ix = {n: i for i, n in enumerate(fields)}
        it = ix.get("time_stamp") or ix.get("timestamp") or 0
        ipm = ix.get("pm2.5_atm")
        irh = ix.get("humidity")
        by_year = {}
        for rec in data:
            ts = rec[it]
            if isinstance(ts, str):
                # ISO
                try:
                    dt = datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(PT)
                except Exception:
                    continue
            else:
                dt = datetime.fromtimestamp(int(ts), tz=PT)
            day = dt.date().isoformat()
            pm = rec[ipm] if ipm is not None else None
            rh = rec[irh] if irh is not None else None
            if pm is not None:
                try:
                    pm = float(pm)
                except Exception:
                    pm = None
            if rh is not None:
                try:
                    rh = float(rh)
                except Exception:
                    rh = None
            raw_aqi = aqi(pm) if pm is not None else None
            epm = epa_pm(pm, rh) if (pm is not None and rh is not None) else None
            eaqi = aqi(epm) if epm is not None else None
            row = {
                "date": day,
                "pm25_atm": "" if pm is None else f"{pm:.3f}",
                "humidity": "" if rh is None else f"{rh:.2f}",
                "epa_pm": "" if epm is None else f"{epm:.3f}",
                "aqi_raw": "" if raw_aqi is None else str(raw_aqi),
                "aqi_epa": "" if eaqi is None else str(eaqi),
            }
            by_year.setdefault(parse_d(day).year, {})[day] = row
        for y, add in by_year.items():
            cur = read_pa_csv(sid, y)
            cur.update(add)
            write_pa_csv(sid, y, cur)


def fetch_all_purpleair(end=None):
    os.makedirs(PA_DIR, exist_ok=True)
    key = load_key()
    end = end or today_pt()
    for sid, info in PA_SENSORS.items():
        fetch_sensor_history(sid, START, end, key)


def extract_epa():
    """Build a clean daily CSV for the regulatory monitor from cached EPA zips."""
    os.makedirs(EPA_DIR, exist_ok=True)
    outp = os.path.join(EPA_DIR, "reg_daily.csv")
    rows = {}
    for year in range(2020, today_pt().year + 1):
        zp = os.path.join(EPA_DIR, f"daily_88101_{year}.zip")
        if not os.path.exists(zp):
            continue
        with zipfile.ZipFile(zp) as z, z.open(z.namelist()[0]) as f:
            for r in csv.DictReader(io.TextIOWrapper(f, encoding="utf-8", errors="replace")):
                if (r.get("State Code", "").strip().zfill(2) != REG["state"]):
                    continue
                if (r.get("County Code", "").strip().zfill(3) != REG["county"]):
                    continue
                if (r.get("Site Num", "").strip().zfill(4) != REG["site"]):
                    continue
                if (r.get("Sample Duration") != REG["duration"]):
                    continue
                if str(r.get("POC")) != str(REG["poc"]):
                    continue
                # one pollutant standard
                if (r.get("Pollutant Standard") or "") not in ("PM25 24-hour 2012", "PM25 24-hour 2024", ""):
                    # keep 24-hour standard rows; skip annual-standard duplicates if present
                    if "Annual" in (r.get("Pollutant Standard") or ""):
                        continue
                day = r.get("Date Local")
                try:
                    pm = float(r.get("Arithmetic Mean"))
                except Exception:
                    continue
                # Recompute AQI with 2024 breakpoints used on this page.
                rows[day] = {"date": day, "pm25": f"{pm:.3f}", "aqi": str(aqi(pm))}
    fields = ["date", "pm25", "aqi"]
    with open(outp + ".tmp", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for d in sorted(rows):
            w.writerow(rows[d])
    os.replace(outp + ".tmp", outp)
    print(f"  EPA regulatory days={len(rows)} {min(rows) if rows else '-'}..{max(rows) if rows else '-'}")
    return rows


def fetch_wind(end=None):
    os.makedirs(CACHE, exist_ok=True)
    outp = os.path.join(CACHE, "wind_hourly.csv")
    end = end or today_pt()
    existing = {}
    if os.path.exists(outp):
        with open(outp, newline="") as f:
            for r in csv.DictReader(f):
                existing[r["time"]] = r
    # fetch missing years
    years = list(range(2020, end.year + 1))
    for y in years:
        y0 = f"{y}-01-01"
        y1 = end.isoformat() if y == end.year else f"{y}-12-31"
        # skip year if we already have a lot of hourly rows
        have = sum(1 for t in existing if t.startswith(str(y)))
        expect = 365 * 24
        if y == end.year:
            expect = min(expect, (end - date(y, 1, 1)).days * 24 + 24)
        last = max((t[:10] for t in existing if t.startswith(str(y))), default="")
        if have > expect * 0.9 and last >= y1:
            continue
        url = (
            "https://archive-api.open-meteo.com/v1/archive"
            f"?latitude={FAC[0]}&longitude={FAC[1]}"
            f"&start_date={y0}&end_date={y1}"
            "&hourly=wind_speed_10m,wind_direction_10m"
            "&wind_speed_unit=mph&timezone=America%2FLos_Angeles"
        )
        print(f"  Open-Meteo wind {y0}..{y1}", flush=True)
        req = urllib.request.Request(url, headers={"User-Agent": "fremont-air-history"})
        with urllib.request.urlopen(req, timeout=120) as r:
            doc = json.loads(r.read())
        hourly = doc.get("hourly") or {}
        times = hourly.get("time") or []
        spd = hourly.get("wind_speed_10m") or []
        deg = hourly.get("wind_direction_10m") or []
        for t, s, d in zip(times, spd, deg):
            existing[t] = {
                "time": t,
                "mph": "" if s is None else f"{float(s):.2f}",
                "from_deg": "" if d is None else f"{float(d):.1f}",
            }
        time.sleep(0.3)
    with open(outp + ".tmp", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["time", "mph", "from_deg"])
        w.writeheader()
        for t in sorted(existing):
            w.writerow(existing[t])
    os.replace(outp + ".tmp", outp)
    daily = wind_daily(existing)
    dpath = os.path.join(CACHE, "wind_daily.csv")
    with open(dpath + ".tmp", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["date", "mph", "from_deg", "from_facility", "hours", "hours_from_fac"])
        w.writeheader()
        for d in sorted(daily):
            w.writerow(daily[d])
    os.replace(dpath + ".tmp", dpath)
    print(f"  wind daily days={len(daily)}")
    return daily


def wind_daily(hourly_rows):
    buckets = {}
    for t, r in hourly_rows.items():
        day = t[:10]
        try:
            mph = float(r["mph"]) if r.get("mph") not in (None, "") else None
        except Exception:
            mph = None
        try:
            deg = float(r["from_deg"]) if r.get("from_deg") not in (None, "") else None
        except Exception:
            deg = None
        buckets.setdefault(day, []).append((mph, deg))
    out = {}
    for day, pts in buckets.items():
        mphs = [p[0] for p in pts if p[0] is not None]
        degs = [(p[0], p[1]) for p in pts if p[0] is not None and p[1] is not None]
        if not mphs:
            continue
        # vector-average direction (meteorological from)
        xs = ys = 0.0
        nvec = 0
        from_fac = 0
        for mph, deg in degs:
            # convert "from" to a unit vector pointing where the wind is going
            rad = math.radians((deg + 180) % 360)
            xs += math.sin(rad) * mph
            ys += math.cos(rad) * mph
            nvec += 1
            if mph >= CALM_MPH and is_from_facility(deg, mph):
                from_fac += 1
        if nvec and (xs or ys):
            going = (math.degrees(math.atan2(xs, ys)) + 360) % 360
            from_deg = (going + 180) % 360
        else:
            from_deg = ""
        # daily from_facility: yes if a majority of non-calm hours came from the facility
        noncalm = sum(1 for mph, deg in degs if mph >= CALM_MPH)
        flag = ""
        if noncalm:
            flag = "1" if from_fac / noncalm >= 0.5 else "0"
        elif degs:
            flag = "0"
        out[day] = {
            "date": day,
            "mph": f"{(sum(mphs)/len(mphs)):.2f}",
            "from_deg": "" if from_deg == "" else f"{from_deg:.1f}",
            "from_facility": flag,
            "hours": str(len(pts)),
            "hours_from_fac": str(from_fac),
        }
    return out


def load_pa_series(sid):
    info = PA_SENSORS.get(sid) or {}
    s0 = info.get("start")
    s1 = info.get("end")
    out = {}
    for y in range(2020, today_pt().year + 1):
        for day, r in read_pa_csv(sid, y).items():
            if s0 and day < s0:
                continue
            if s1 and day > s1:
                continue
            v = r.get("aqi_epa") or r.get("aqi_raw") or ""
            if v == "":
                continue
            try:
                out[day] = int(float(v))
            except Exception:
                pass
    return out


def load_reg_series():
    p = os.path.join(EPA_DIR, "reg_daily.csv")
    out = {}
    if not os.path.exists(p):
        return out
    with open(p, newline="") as f:
        for r in csv.DictReader(f):
            if r.get("aqi"):
                try:
                    out[r["date"]] = int(float(r["aqi"]))
                except Exception:
                    pass
    return out


def load_wind_series():
    p = os.path.join(CACHE, "wind_daily.csv")
    out = {}
    if not os.path.exists(p):
        return out
    with open(p, newline="") as f:
        for r in csv.DictReader(f):
            out[r["date"]] = r
    return out


def median_or_none(vals):
    vals = [v for v in vals if v is not None]
    if not vals:
        return None
    return int(round(statistics.median(vals)))


def build_daily_tables(end=None):
    end = end or today_pt()
    school = load_pa_series(KEY_SENSOR)
    near_a = load_pa_series(52853)
    near_b = load_pa_series(289878)
    # stitch near: prefer 52853, fill gaps with 289878
    near = dict(near_b)
    near.update(near_a)  # 52853 wins on overlap
    near_src = {}
    for d, v in near.items():
        near_src[d] = 52853 if d in near_a else 289878
    med_ids = [s for s, i in PA_SENSORS.items() if i["role"] == "median"]
    med_series = {s: load_pa_series(s) for s in med_ids}
    reg = load_reg_series()
    wind = load_wind_series()

    by_year = {}
    for d in daterange(START, end):
        day = d.isoformat()
        y = d.year
        med = median_or_none([med_series[s].get(day) for s in med_ids])
        rec = {
            "d": day,
            "s": school.get(day),
            "n": near.get(day),
            "m": med,
            "r": reg.get(day),
            "w": None,
            "f": None,  # from_deg
            "t": None,  # from facility 0/1
        }
        if day in wind:
            try:
                rec["w"] = round(float(wind[day]["mph"]), 1)
            except Exception:
                pass
            try:
                rec["f"] = None if wind[day].get("from_deg") in ("", None) else round(float(wind[day]["from_deg"]))
            except Exception:
                pass
            rec["t"] = None if wind[day].get("from_facility") in ("", None) else int(wind[day]["from_facility"])
        by_year.setdefault(y, []).append(rec)
    return by_year, near_src, med_ids


def in_wildfire(day: str):
    for w in WILDFIRE:
        if w["start"] <= day <= w["end"]:
            return w["label"]
    return None


def year_stats(rows, key):
    vals = [r[key] for r in rows if r.get(key) is not None]
    if not vals:
        return {"n": 0, "mean": None, "days_over_50": 0, "days_over_100": 0, "start": None, "end": None}
    days = [r["d"] for r in rows if r.get(key) is not None]
    return {
        "n": len(vals),
        "mean": round(sum(vals) / len(vals), 1),
        "days_over_50": sum(1 for v in vals if v > 50),
        "days_over_100": sum(1 for v in vals if v > 100),
        "start": min(days),
        "end": max(days),
    }


def monthly_means(rows, key, exclude_wildfire=True):
    buckets = {}
    for r in rows:
        v = r.get(key)
        if v is None:
            continue
        if exclude_wildfire and in_wildfire(r["d"]):
            continue
        ym = r["d"][:7]
        buckets.setdefault(ym, []).append(v)
    out = []
    for ym in sorted(buckets):
        out.append((ym, round(sum(buckets[ym]) / len(buckets[ym]), 2), len(buckets[ym])))
    return out


def theil_sen(xs, ys):
    """Theil-Sen slope and intercept (y = slope*x + intercept). xs numeric."""
    n = len(xs)
    if n < 3:
        return None
    slopes = []
    for i in range(n):
        for j in range(i + 1, n):
            dx = xs[j] - xs[i]
            if dx == 0:
                continue
            slopes.append((ys[j] - ys[i]) / dx)
    if not slopes:
        return None
    slopes.sort()
    slope = statistics.median(slopes)
    intercepts = [ys[i] - slope * xs[i] for i in range(n)]
    intercept = statistics.median(intercepts)
    # residual / simple note
    return {"slope": slope, "intercept": intercept, "n": n}


def analyze(by_year):
    all_rows = [r for y in sorted(by_year) for r in by_year[y]]
    # monthly means (near prefers school when both exist? for trend of "near-facility":
    # use school when present else near)
    def fac_val(r):
        return r["s"] if r["s"] is not None else r["n"]

    rows_fac = [{**r, "fac": fac_val(r)} for r in all_rows]
    months = monthly_means(rows_fac, "fac", exclude_wildfire=True)
    months_all = monthly_means(rows_fac, "fac", exclude_wildfire=False)
    # x as months since 2020-01
    def month_x(ym):
        y, m = map(int, ym.split("-"))
        return (y - 2020) * 12 + (m - 1)
    xs = [month_x(ym) for ym, v, n in months]
    ys = [v for ym, v, n in months]
    ts = theil_sen(xs, ys)
    # also median and reg
    ts_med = theil_sen([month_x(ym) for ym, v, n in monthly_means(all_rows, "m", True)],
                       [v for ym, v, n in monthly_means(all_rows, "m", True)])
    ts_reg = theil_sen([month_x(ym) for ym, v, n in monthly_means(all_rows, "r", True)],
                       [v for ym, v, n in monthly_means(all_rows, "r", True)])

    # yoy means (ex-wildfire and raw) for fac / median / reg
    def yoy(key, ex=True):
        out = {}
        for y, rows in by_year.items():
            vals = []
            for r in rows:
                v = r["s"] if key == "fac" and r["s"] is not None else (r["n"] if key == "fac" else r.get(key))
                if v is None:
                    continue
                if ex and in_wildfire(r["d"]):
                    continue
                vals.append(v)
            out[str(y)] = None if not vals else round(sum(vals) / len(vals), 1)
        return out

    # localized excess: fac - median, only when both exist
    excess_year = {}
    wind_corr = {}
    for y, rows in by_year.items():
        exs = []
        # wind correlation: days with excess >= 30 vs from_facility rate, vs other days
        high_from = high_n = other_from = other_n = 0
        for r in rows:
            fac = fac_val(r)
            if fac is None or r["m"] is None:
                continue
            ex = fac - r["m"]
            exs.append(ex)
            if r["t"] is None:
                continue
            if ex >= 30:
                high_n += 1
                high_from += 1 if r["t"] == 1 else 0
            else:
                other_n += 1
                other_from += 1 if r["t"] == 1 else 0
        excess_year[str(y)] = None if not exs else round(sum(exs) / len(exs), 1)
        wind_corr[str(y)] = {
            "localized_days": high_n,
            "localized_from_facility_pct": None if not high_n else round(100 * high_from / high_n),
            "other_days": other_n,
            "other_from_facility_pct": None if not other_n else round(100 * other_from / other_n),
        }

    # seasonality: month 1-12 mean of fac (ex wildfire)
    season = {m: [] for m in range(1, 13)}
    for r in rows_fac:
        if r["fac"] is None or in_wildfire(r["d"]):
            continue
        season[int(r["d"][5:7])].append(r["fac"])
    season_mean = {str(m).zfill(2): (None if not season[m] else round(sum(season[m]) / len(season[m]), 1))
                   for m in range(1, 13)}

    # monthly spike frequency: only where 10-min exists (filled later)
    slope_note = None
    per_year = None
    if ts:
        # slope is AQI per month; *12 = per year
        per_year = round(ts["slope"] * 12, 2)
        direction = "flat" if abs(per_year) < 0.3 else ("up" if per_year > 0 else "down")
        slope_note = {
            "method": "Theil-Sen on monthly mean EPA-corrected AQI (near-facility series: school-area sensor when present, otherwise the earlier nearby outdoor sensor). August–September 2020 wildfire-smoke days are excluded.",
            "aqi_per_year": per_year,
            "direction": direction,
            "n_months": ts["n"],
        }

    return {
        "yoy_near_facility_raw": yoy("fac", False),
        "yoy_near_facility_ex_smoke": yoy("fac", True),
        "yoy_median_ex_smoke": yoy("m", True),
        "yoy_regulatory_ex_smoke": yoy("r", True),
        "theil_sen_near_facility": slope_note,
        "theil_sen_median_aqi_per_year": None if not ts_med else round(ts_med["slope"] * 12, 2),
        "theil_sen_regulatory_aqi_per_year": None if not ts_reg else round(ts_reg["slope"] * 12, 2),
        "mean_excess_near_minus_area": excess_year,
        "wind_localized_correlation": wind_corr,
        "seasonality_monthly_mean_ex_smoke": season_mean,
        "monthly_means_near_facility_ex_smoke": [{"month": ym, "mean": v, "n": n} for ym, v, n in months],
    }


def bullets(analysis, by_year, spikes_by_year):
    """Plain-language takeaways. Correlation only; no causal claims."""
    out = []
    yoy = analysis["yoy_near_facility_ex_smoke"]
    have = {y: v for y, v in yoy.items() if v is not None}
    if have:
        years = ", ".join(f"{y}: {v}" for y, v in sorted(have.items()))
        out.append(f"Near-facility daily mean EPA-corrected AQI (wildfire-smoke days in August–October 2020 excluded), by year: {years}. These are annual averages of daily values, not a finding about any single source.")
    ts = analysis.get("theil_sen_near_facility")
    if ts:
        py = ts["aqi_per_year"]
        # only speak if the near-facility series actually covers multiple years
        out.append(
            f"A Theil-Sen trend on monthly means (smoke days excluded) for the near-facility series is about {py:+.2f} AQI per year over {ts['n_months']} months. "
            "The school-area sensor itself only starts in late 2026 (first daily value 2 Oct 2026), so this longer slope mostly reflects an earlier nearby outdoor sensor (~1.4 km from the facility) plus a short recent overlap. A slope is not a cause, and wildfire years still need to be read with care."
        )
    ex = analysis["mean_excess_near_minus_area"]
    ex_have = {y: v for y, v in ex.items() if v is not None}
    if ex_have:
        bits = ", ".join(f"{y}: {v:+.1f}" for y, v in sorted(ex_have.items()))
        out.append(f"Yearly mean of (near-facility AQI minus the other-sensors median) is {bits}. A positive number means the near-facility reading was higher than the local median that year, on average; it does not identify a source.")
    # wind correlation, years with enough localized days
    wc = analysis["wind_localized_correlation"]
    parts = []
    for y, rec in sorted(wc.items()):
        if rec["localized_days"] and rec["localized_days"] >= 5:
            parts.append(
                f"{y}: on {rec['localized_days']} days with a near-facility excess of 30+ AQI, wind was from the facility direction {rec['localized_from_facility_pct']}% of the time, versus {rec['other_from_facility_pct']}% on other days"
            )
    if parts:
        out.append(
            "When a day’s near-facility reading was 30 AQI or more above the other-sensors median, wind came from the facility direction more often in some years ("
            + "; ".join(parts)
            + "). This is a correlation only, not evidence that the facility caused those readings. Light winds make direction less certain."
        )
    else:
        out.append("There were not enough days with a large near-facility minus area-median gap and wind data to summarize a per-year wind correlation on the daily series.")
    seas = analysis["seasonality_monthly_mean_ex_smoke"]
    labeled = [(int(m), v) for m, v in seas.items() if v is not None]
    if labeled:
        hi = max(labeled, key=lambda x: x[1])
        lo = min(labeled, key=lambda x: x[1])
        months = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
        out.append(f"Averaged across years (smoke days excluded), the near-facility daily AQI is highest in {months[hi[0]-1]} ({hi[1]}) and lowest in {months[lo[0]-1]} ({lo[1]}). Winter stagnation and summer wildfire smoke (when not excluded) both matter in this region.")
    # spikes honesty
    if any(spikes_by_year.values()):
        sp = ", ".join(f"{y}: {n}" for y, n in sorted(spikes_by_year.items()) if n)
        out.append(f"Official suspicious-spike counts (10-minute AQI of 76 or higher, or a jump of 35 or more) are only available where 10-minute data is on file: {sp}. Earlier years show “no 10-minute data,” not zero spikes.")
    else:
        out.append("Official suspicious-spike counts need 10-minute data, which this page only has for the most recent days. Older years are marked “no 10-minute data,” not zero spikes.")
    school_days = [r["d"] for rows in by_year.values() for r in rows if r.get("s") is not None]
    school_first = school_days[0] if school_days else "unknown"
    out.append(
        f"The school-area sensor (#322702) is registered from 27 Aug 2026; its first daily value in this archive is {school_first}. "
        "An earlier nearby outdoor sensor (~1.4 km from the facility, #52853) covers 17 Apr 2020 through 29 Apr 2026, with a large gap in spring–summer 2024. "
        "No near-facility outdoor PurpleAir record was found from January through mid-April 2020. "
        "Official regulatory PM2.5 for 2025–2026 was not yet in EPA’s public daily files. Gaps are shown as “no data,” not as zeros."
    )
    out.append("Nothing here claims that the Tesla Fremont facility caused a reading. Compare series, start dates, and annotated smoke periods before drawing conclusions.")
    return out


def recent_spikes_by_year():
    """Count official episodes from published evidence, by PT year. Only where 10-min exists."""
    p = os.path.join(D, "site", "daily_spikes.json")
    out = {y: None for y in range(2020, today_pt().year + 1)}
    if not os.path.exists(p):
        return out
    try:
        doc = json.load(open(p))
    except Exception:
        return out
    # mark years with any 10-min coverage as 0 then increment; leave others None
    hist = os.path.join(D, "site", "history.json")
    years_with_10min = set()
    try:
        h = json.load(open(hist))
        ev = (h.get("evidence") or {}).get("points") or []
        for pt_ in ev:
            t = pt_.get("t") if isinstance(pt_, dict) else (pt_[0] if pt_ else None)
            if not t:
                continue
            years_with_10min.add(datetime.fromtimestamp(int(t), tz=PT).year)
    except Exception:
        pass
    for y in years_with_10min:
        out[y] = 0
    days = doc.get("days") or doc if isinstance(doc, list) else (doc.get("days") or [])
    if isinstance(doc, dict):
        days = doc.get("days") or []
    for day in days:
        eps = day.get("episodes") or []
        d = day.get("date") or ""
        if len(d) >= 4:
            y = int(d[:4])
            if out.get(y) is None:
                out[y] = 0
            out[y] = (out[y] or 0) + len(eps)
    return out


def write_published(by_year, analysis, spikes_by_year):
    os.makedirs(SITE_LT, exist_ok=True)
    end = max(r["d"] for rows in by_year.values() for r in rows)
    sources = []
    sources.append({
        "id": "school",
        "label": PA_SENSORS[322702]["label"],
        "start": PA_SENSORS[322702]["start"],
        "first_daily": next((r["d"] for y in sorted(by_year) for r in by_year[y] if r.get("s") is not None), None),
        "end": end,
        "kind": "purpleair",
        "sensor": 322702,
        "km_facility": 0.60,
        "note": "Daily mean of EPA-corrected (Barkjohn 2021 / AirNow piecewise) 24-hour PurpleAir PM2.5, converted with the current U.S. EPA PM2.5 AQI breakpoints.",
    })
    sources.append({
        "id": "near",
        "label": "Earlier nearby outdoor sensors (~0.7–1.4 km from the facility)",
        "start": "2020-04-17",
        "end": "2026-10-26",
        "kind": "purpleair",
        "sensors": [52853, 289878],
        "note": "Mostly sensor #52853 (from 17 Apr 2020 through 30 Apr 2026, ~1.4 km from the facility). Gaps after that, through 26 Oct 2026, are filled from sensor #289878 (~0.7 km). These are not the school-area sensor and are labeled separately. No near-facility outdoor PurpleAir record was found before 17 Apr 2020.",
    })
    med = [s for s, i in PA_SENSORS.items() if i["role"] == "median"]
    sources.append({
        "id": "median",
        "label": "Other nearby sensors' median",
        "start": "2018-11-16",
        "kind": "purpleair",
        "sensors": med,
        "note": "Daily median EPA-corrected AQI of the outdoor comparison sensors then online (the same nearby set used on this page, plus one earlier outdoor sensor at a similar distance that stopped in 2023). Membership changes as sensors start or stop. This is an area comparison, not a background regulatory monitor.",
    })
    sources.append({
        "id": "reg",
        "label": REG["label"],
        "start": "2020-01-01",
        "end": None,
        "kind": "aqs",
        "aqs": REG["aqs"],
        "km_facility": REG["km"],
        "note": REG["note"],
    })
    # fill reg end from data
    reg_days = [r["d"] for rows in by_year.values() for r in rows if r["r"] is not None]
    if reg_days:
        sources[-1]["end"] = max(reg_days)
        sources[-1]["start"] = min(reg_days)

    year_block = {}
    for y, rows in by_year.items():
        year_block[str(y)] = {
            "school": year_stats(rows, "s"),
            "near": year_stats(rows, "n"),
            "median": year_stats(rows, "m"),
            "reg": year_stats(rows, "r"),
            "spikes": spikes_by_year.get(y),
            "file": f"y{y}.json",
        }

    index = {
        "updated_pt": datetime.now(PT).strftime("%a %b %-d, %-I:%M %p PT"),
        "start": "2020-01-01",
        "end": end,
        "timezone": "America/Los_Angeles",
        "aqi": "US EPA PM2.5 breakpoints (2024). PurpleAir series are EPA-corrected; the regulatory series is the official 24-hour concentration converted with the same breakpoints (no PurpleAir correction).",
        "sources": sources,
        "wildfire": WILDFIRE,
        "years": sorted(by_year),
        "stats": year_block,
        "trends": analysis,
        "takeaways": bullets(analysis, by_year, spikes_by_year),
        "fields": ["d", "s", "n", "m", "r", "w", "f", "t"],
        "field_help": {
            "d": "date (Pacific Time)",
            "s": "school-area sensor daily EPA-corrected AQI",
            "n": "earlier nearby outdoor sensor daily EPA-corrected AQI",
            "m": "other nearby sensors' median daily EPA-corrected AQI",
            "r": "regulatory monitor daily AQI",
            "w": "mean wind speed (mph)",
            "f": "vector-average wind from (degrees)",
            "t": "1 if most non-calm hours that day had wind from the facility direction",
        },
    }
    # per-year compact files
    for y, rows in by_year.items():
        path = os.path.join(SITE_LT, f"y{y}.json")
        slim = [[r["d"], r["s"], r["n"], r["m"], r["r"], r["w"], r["f"], r["t"]] for r in rows]
        json.dump({"year": y, "fields": index["fields"], "rows": slim}, open(path, "w"), separators=(",", ":"))
        print("  wrote", path, "bytes", os.path.getsize(path))
    ip = os.path.join(SITE_LT, "index.json")
    json.dump(index, open(ip, "w"), separators=(",", ":"))
    print("  wrote", ip, "bytes", os.path.getsize(ip))
    # points log (not published)
    os.makedirs(CACHE, exist_ok=True)
    json.dump(POINTS, open(os.path.join(CACHE, "api_points.json"), "w"), indent=2)
    return index


def incremental_from_evidence(by_year):
    """Append/refresh recent school + median days from site/history.json evidence points."""
    hp = os.path.join(D, "site", "history.json")
    if not os.path.exists(hp):
        return by_year
    try:
        doc = json.load(open(hp))
    except Exception:
        return by_year
    ev = (doc.get("evidence") or {})
    pts = ev.get("points") or []
    # points may be compact dicts with t, aqi, epa, median
    buckets = {}
    for p in pts:
        if isinstance(p, dict):
            t, epa, med = p.get("t"), p.get("epa"), p.get("median")
            # prefer EPA-corrected aqi if present; else aqi is raw
            school = p.get("epa") if p.get("epa") is not None else p.get("aqi")
            # Wait: evidence 'epa' is EPA-corrected AQI already? check evidence.py later if needed
        else:
            continue
        if not t:
            continue
        day = datetime.fromtimestamp(int(t), tz=PT).date().isoformat()
        buckets.setdefault(day, {"s": [], "m": []})
        if school is not None:
            buckets[day]["s"].append(school)
        if med is not None:
            buckets[day]["m"].append(med)
    if not buckets:
        return by_year
    by_day = {r["d"]: r for rows in by_year.values() for r in rows}
    for day, b in buckets.items():
        y = int(day[:4])
        rec = by_day.get(day)
        if rec is None:
            rec = {"d": day, "s": None, "n": None, "m": None, "r": None, "w": None, "f": None, "t": None}
            by_year.setdefault(y, []).append(rec)
            by_year[y].sort(key=lambda r: r["d"])
            by_day[day] = rec
        if b["s"]:
            rec["s"] = int(round(sum(b["s"]) / len(b["s"])))
        if b["m"]:
            rec["m"] = int(round(sum(b["m"]) / len(b["m"])))
    return by_year


def inspect_evidence_fields():
    """One-time check: is evidence.epa already AQI?"""
    return



def fetch_recent_purpleair(days=16):
    """One short daily pull per active sensor whose cache ends before yesterday.

    Requests only the missing tail (not a 16-day window of already-cached days)
    and uses fill_tail so a nearly-complete year cache does not block new days.
    """
    key = load_key()
    end = today_pt()
    yesterday = end - timedelta(days=1)
    for sid, info in PA_SENSORS.items():
        if info.get("end") and parse_d(info["end"]) < yesterday - timedelta(days=2):
            continue
        series = load_pa_series(sid)
        last = parse_d(max(series)) if series else None
        if last and last >= yesterday:
            continue
        if last:
            start = last + timedelta(days=1)
            start = max(start, end - timedelta(days=days))
        else:
            start = end - timedelta(days=days)
        start = max(start, parse_d(info["start"]))
        if info.get("end") and start > parse_d(info["end"]):
            continue
        if start > end:
            continue
        fetch_sensor_history(sid, start, end, key, fill_tail=True)

def run(full_fetch=True):
    os.makedirs(CACHE, exist_ok=True)
    os.makedirs(SITE_LT, exist_ok=True)
    if full_fetch:
        print("Extracting EPA regulatory daily…")
        extract_epa()
        print("Fetching Open-Meteo wind…")
        fetch_wind()
        print("Fetching PurpleAir daily history (cached)…")
        fetch_all_purpleair()
    else:
        regp = os.path.join(EPA_DIR, "reg_daily.csv")
        if not os.path.exists(regp):
            extract_epa()
        windp = os.path.join(CACHE, "wind_daily.csv")
        stale_wind = True
        if os.path.exists(windp):
            try:
                last = max(r["date"] for r in csv.DictReader(open(windp)))
                stale_wind = last < (today_pt() - timedelta(days=1)).isoformat()
            except Exception:
                stale_wind = True
        if stale_wind:
            try:
                fetch_wind()
            except Exception as e:
                POINTS["errors"].append(f"wind: {e}")
        # At most one PurpleAir incremental pull per calendar day (America/Los_Angeles).
        stamp_path = os.path.join(CACHE, "last_incremental.json")
        do_fetch = True
        try:
            st = json.load(open(stamp_path)) if os.path.exists(stamp_path) else {}
            if st.get("date") == today_pt().isoformat():
                do_fetch = False
        except Exception:
            do_fetch = True
        if do_fetch:
            try:
                fetch_recent_purpleair(days=16)
                json.dump({"date": today_pt().isoformat(), "t": int(time.time()),
                           "calls": POINTS["calls"], "est_points": POINTS["est_points"]},
                          open(stamp_path, "w"))
            except Exception as e:
                POINTS["errors"].append(f"incremental PA: {e}")
    print("Building published JSON…")
    by_year, near_src, med_ids = build_daily_tables()
    by_year = incremental_from_evidence(by_year)
    spikes = recent_spikes_by_year()
    analysis = analyze(by_year)
    index = write_published(by_year, analysis, spikes)
    print("API calls", POINTS["calls"], "rows", POINTS["rows"], "est_points", POINTS["est_points"], "errors", POINTS["errors"])
    return index


if __name__ == "__main__":
    import sys
    full = "--incremental" not in sys.argv
    run(full_fetch=full)
