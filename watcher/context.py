#!/usr/bin/env python3
"""Facility-centric geometry, live wind, localized-vs-area-wide pattern, and a 7-day wind log.

Used by publish.py for the live page. Does not change alert / group-post / complaint thresholds.
Plain-language labels never claim the Tesla Fremont facility caused a reading.
"""
import os, json, time, math, datetime, urllib.request
from watch import aqi

D = os.path.dirname(os.path.abspath(__file__))
PLANT = (37.4936, -121.9446)          # Tesla Fremont facility (public map pin)
SCHOOL = (37.50026, -121.94524)       # Lila Bringhurst Elementary
INNO = (37.50124, -121.94300)
KEY_ID = 322702
# Frozen letters for the original comparison set (nearest-to-facility order when first published).
# Do not renumber these when south-side sensors are added later.
CMP_LETTERS = {80679: "A", 77725: "B", 22471: "C", 145924: "D", 19373: "E"}
NORTH_EAST_IDS = (80679, 77725, 22471, 145924, 19373)
# Public outdoor sensors on the south side, near Landing Parkway. Empty as of 2026-12-07:
# a bounding-box lookup found no outdoor sensors within 800 m (seven indoor sensors were skipped).
SOUTH_IDS = ()
# Indoor PurpleAir sensors near Landing Parkway (location_type=1), added 2026-12-07 as the
# display-only "South side (indoor sensors)" filter group, OFF by default on the live page.
# They are NEVER part of the nearby median, alerts, the group-post tier, or complaint logic
# (those keep using comparison sensors A-E). watch.py fetches them in the same batched sensors
# call, then splits them out before any alert logic. Neutral labels only: "South indoor S1..S7".
# Order = S1..S7, nearest to the Landing Parkway point first. Coordinates are PurpleAir's public
# sensor coordinates (rounded).
SOUTH_INDOOR = {
    289234: (37.485527, -121.942314),
    280062: (37.485977, -121.94256),
    289230: (37.486153, -121.94183),
    289206: (37.486233, -121.94171),
    280066: (37.48631, -121.94176),
    289208: (37.486317, -121.9423),
    289202: (37.486973, -121.942215),
}
SOUTH_INDOOR_IDS = tuple(SOUTH_INDOOR)
SOUTH_INDOOR_LETTERS = {sid: f"S{n}" for n, sid in enumerate(SOUTH_INDOOR_IDS, 1)}
LANDING = (37.4846, -121.9419)
SOUTH_NEAR_KM = 1.5
CONE = 60          # degrees; wind "from" the facility toward a point if within this cone
CALM_MPH = 4
WIND_LOG = os.path.join(D, "wind_log.json")
COMPASS = ["N","NNE","NE","ENE","E","ESE","SE","SSE","S","SSW","SW","WSW","W","WNW","NW","NNW"]

def _km(a, b):
    dy = (a[0]-b[0])*111.2
    dx = (a[1]-b[1])*111.2*math.cos(math.radians(a[0]))
    return round((dx*dx+dy*dy)**0.5, 2)

def _bearing(a, b):
    """Initial bearing in degrees, clockwise from north, from point a to point b."""
    lat1, lon1 = math.radians(a[0]), math.radians(a[1])
    lat2, lon2 = math.radians(b[0]), math.radians(b[1])
    dlon = lon2 - lon1
    x = math.sin(dlon)*math.cos(lat2)
    y = math.cos(lat1)*math.sin(lat2) - math.sin(lat1)*math.cos(lat2)*math.cos(dlon)
    return (math.degrees(math.atan2(x, y)) + 360) % 360

def _compass(deg):
    if deg is None: return None
    return COMPASS[int((deg + 11.25) % 360 // 22.5)]

def _angdiff(a, b):
    return abs((a - b + 180) % 360 - 180)

def place_info(lat, lon):
    pt = (lat, lon)
    br = _bearing(PLANT, pt)
    return {
        "km_facility": _km(PLANT, pt),
        "bearing_facility": round(br),
        "bearing_compass": _compass(br),
    }

def _position(wind_from, target, calm):
    """upwind / downwind / crosswind / calm of the facility, for a target point."""
    if wind_from is None: return None
    if calm: return "calm"
    # Downwind: wind arrives at the target from the facility's direction
    from_facility = _bearing(target, PLANT)
    if _angdiff(wind_from, from_facility) <= CONE:
        return "downwind"
    if _angdiff(wind_from, _bearing(PLANT, target)) <= CONE:
        return "upwind"
    return "crosswind"

def toward_school(wind_from, calm):
    """True if wind is blowing from the facility toward the school. None if unknown or calm."""
    if wind_from is None: return None
    if calm: return None
    return _angdiff(wind_from, _bearing(SCHOOL, PLANT)) <= CONE

def fetch_wind_series(days=7):
    """Hourly 10 m wind (mph, degrees-from) for `days` of past + 1 day of forecast. Open-Meteo."""
    # Use a point between the facility and the school (~0.7 km apart, same mesoscale wind).
    lat = (PLANT[0]+SCHOOL[0])/2
    lon = (PLANT[1]+SCHOOL[1])/2
    u = (f"https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}"
         f"&hourly=wind_speed_10m,wind_direction_10m&wind_speed_unit=mph"
         f"&timeformat=unixtime&forecast_days=1&past_days={days}")
    try:
        h = json.load(urllib.request.urlopen(u, timeout=20))["hourly"]
    except Exception:
        # one retry, then the on-disk log
        try:
            time.sleep(2)
            h = json.load(urllib.request.urlopen(u, timeout=20))["hourly"]
        except Exception:
            try:
                log = json.load(open(WIND_LOG))
                cut = time.time() - days * 86400
                return [r for r in log if r.get("t") and r["t"] >= cut]
            except Exception:
                return []
    series = []
    now = time.time()
    for t, sp, d in zip(h["time"], h["wind_speed_10m"], h["wind_direction_10m"]):
        if sp is None or d is None: continue
        if t > now + 3600: continue  # drop far-future forecast hours
        calm = sp < CALM_MPH
        toward = toward_school(d, calm)
        series.append({"t": int(t), "mph": round(float(sp), 1), "from_deg": int(d),
                       "from_compass": _compass(d), "calm": calm,
                       "toward_school": toward})
    return series

def current_wind(series):
    """The current (or most recent past) hour from a fetch_wind_series() result."""
    now = int(time.time())
    past = [r for r in series if r["t"] <= now]
    return past[-1] if past else (series[0] if series else None)

def append_wind_log(cur):
    """Persist the current hour into wind_log.json (one row per hour, last 14 days)."""
    if not cur: return
    try:
        log = json.load(open(WIND_LOG))
        if not isinstance(log, list): log = []
    except Exception:
        log = []
    log = [r for r in log if cur["t"] - r.get("t", 0) < 14*86400 and r.get("t") != cur["t"]]
    log.append(cur)
    log.sort(key=lambda r: r["t"])
    tmp = WIND_LOG + ".tmp"
    json.dump(log, open(tmp, "w")); os.replace(tmp, WIND_LOG)

def wind_status(cur):
    """Page-ready wind block, including yes/no for 'blowing from plant toward school'."""
    if not cur:
        return {"available": False, "label": "Wind data is unavailable right now.",
                "blowing_from_plant_toward_school": None, "school_position": None}
    calm = cur["calm"]
    toward = cur["toward_school"]
    pos = _position(cur["from_deg"], SCHOOL, calm)
    if calm:
        toward_text = "Wind is light, so direction is less meaningful right now."
        yn = None
    elif toward:
        toward_text = "Yes — blowing from the facility toward the school."
        yn = True
    else:
        toward_text = "No — not blowing from the facility toward the school."
        yn = False
    pos_words = {"upwind": "The school is upwind of the facility.",
                 "downwind": "The school is downwind of the facility.",
                 "crosswind": "The school is neither clearly upwind nor downwind of the facility (crosswind).",
                 "calm": "The school is neither clearly upwind nor downwind while the wind is this light."}
    label = (f"Wind {cur['mph']} mph from the {cur['from_compass']} ({cur['from_deg']}°). "
             f"{toward_text} {pos_words.get(pos, '')}").strip()
    return {
        "available": True,
        "mph": cur["mph"],
        "from_deg": cur["from_deg"],
        "from_compass": cur["from_compass"],
        "calm": calm,
        "blowing_from_plant_toward_school": yn,
        "school_position": pos,
        "label": label,
        "toward_text": toward_text,
        "position_text": pos_words.get(pos, ""),
        "t": cur["t"],
        "t_pt": datetime.datetime.fromtimestamp(cur["t"]).strftime("%a %b %-d, %-I:%M %p PT"),
        "source": "Open-Meteo 10-meter wind, in mph. Direction is the direction the wind is blowing from.",
        "cone_deg": CONE,
        "calm_mph": CALM_MPH,
    }


def sensor_group(sid, lat=None, lon=None):
    """'school', 'south', or 'north_east'. South = listed SOUTH_IDS, or a new outdoor
    sensor south of the facility and within SOUTH_NEAR_KM of the Landing Parkway point."""
    try:
        sid = int(sid)
    except (TypeError, ValueError):
        return "north_east"
    if sid == KEY_ID:
        return "school"
    if sid in SOUTH_INDOOR_IDS:
        return "south"
    if sid in SOUTH_IDS:
        return "south"
    if sid in NORTH_EAST_IDS:
        return "north_east"
    if lat is not None and lon is not None:
        try:
            lat, lon = float(lat), float(lon)
        except (TypeError, ValueError):
            return "north_east"
        if lat < PLANT[0] and _km((lat, lon), LANDING) <= SOUTH_NEAR_KM:
            return "south"
    return "north_east"

def _south_sort_key(sid, lat=None, lon=None):
    if lat is not None and lon is not None:
        return (_km((float(lat), float(lon)), LANDING), int(sid))
    return (99, int(sid) if sid is not None else 0)

def others_for_median(sensors, pool="north_east"):
    """Sensors that feed the nearby-median used for localized / area-wide wording."""
    out = []
    for s in sensors or []:
        if s.get("key") or s.get("id") == KEY_ID:
            continue
        sid = s.get("id") if s.get("id") is not None else s.get("sensor_index")
        lat = s.get("lat") or s.get("latitude")
        lon = s.get("lon") or s.get("longitude")
        g = s.get("group") or sensor_group(sid, lat, lon)
        if pool == "south" and g == "south":
            out.append(s)
        elif pool == "north_east" and g != "south":
            # Original A–E set, plus any later non-south comparisons. South stays out.
            if sid in NORTH_EAST_IDS or (g == "north_east"):
                out.append(s)
    return out

def pattern_status(sensors):
    """Localized vs area-wide vs similar, from raw 1-hour AQI. No causation claim."""
    key = next((s for s in sensors if s.get("key") or s.get("id") == KEY_ID), None)
    if not key or (key.get("aqi") or {}).get("60minute") is None:
        return {"kind": "unknown", "label": "Not enough sensor data to compare the school-area reading with other nearby sensors."}
    a = key["aqi"]["60minute"]
    def _vals(rows):
        return [s["aqi"]["60minute"] for s in rows if (s.get("aqi") or {}).get("60minute") is not None]
    others = _vals(others_for_median(sensors, "north_east"))
    south_vals = _vals(others_for_median(sensors, "south"))
    import statistics
    south_med = statistics.median(south_vals) if south_vals else None
    if not others:
        return {"kind": "unknown", "key_aqi_60": a, "south_median_60": south_med,
                "label": f"The school-area sensor’s 1-hour AQI is {a}. Other nearby sensors do not have a comparable reading right now."}
    med = statistics.median(others)
    diff = a - med
    elevated_others = sum(1 for x in others if x >= 75)
    if diff >= 30 and a >= 51:
        kind = "localized"
        label = (f"Localized: the school-area sensor’s 1-hour AQI is {a}, {diff} points above the median of other nearby sensors ({med:.0f}). "
                 "A localized reading means this sensor is higher than the others; it does not by itself identify a source.")
    elif a >= 75 and elevated_others >= 1:
        kind = "area-wide"
        label = (f"Area-wide: the school-area sensor’s 1-hour AQI is {a}, and other nearby sensors are also elevated (median {med:.0f}). "
                 "This looks shared across the area, not limited to the school-area sensor.")
    elif diff >= 30 and a <= 50:
        kind = "similar"
        label = (f"The school-area sensor’s 1-hour AQI is {a}, {diff} points above the median of other nearby sensors ({med:.0f}). "
                 "The school-area reading is higher, but it is still in the Good range. This comparison does not identify a source.")
    else:
        kind = "similar"
        label = (f"Similar across sensors: the school-area sensor’s 1-hour AQI is {a}; the median of other nearby sensors is {med:.0f} "
                 f"(difference {diff:+.0f}). There is no strong localized or area-wide elevation right now.")
    return {"kind": kind, "key_aqi_60": a, "others_median_60": med, "diff": diff,
            "elevated_others": elevated_others, "south_median_60": south_med, "label": label}

def sensor_wind_position(sensor, cur):
    if not cur or sensor.get("lat") is None: return None
    return _position(cur["from_deg"], (sensor["lat"], sensor["lon"]), cur["calm"])

# Official links and dates, verified Nov 23, 2026. Remote option for the Board meeting is not
# stated on CARB's event page, so it is marked to be confirmed. The short baaqmd.gov/complaints
# URL returned HTTP 500 on that day; the full official complaints page returned 200 and is used.
REGULATORY = {
    "verified_on": "Nov 23, 2026",
    "baaqmd_complaint_url": "https://www.baaqmd.gov/online-services/air-pollution-complaints",
    "baaqmd_complaint_phone": "1-800-334-6367",
    "baaqmd_complaint_phone_words": "1-800-334-ODOR",
    "baaqmd_note": "BAAQMD asks people to report odors, smoke or visible emissions while they are happening. Reports can be made anonymously. Phone interpretation is offered in more than 150 languages.",
    "carb_does_not_issue_permit": "CARB does not issue or veto this local BAAQMD permit. The meetings below are for public comment and oversight.",
    "items": [
        {
            "id": "baaqmd-complaints",
            "when": "Anytime, 24 hours",
            "title": "Report air pollution to BAAQMD",
            "detail": "Call 1-800-334-6367 (1-800-334-ODOR) or use the Air District’s online complaint form.",
            "url": "https://www.baaqmd.gov/online-services/air-pollution-complaints",
            "status": "verified",
        },
        {
            "id": "carb-dec2",
            "when": "Wednesday, December 2, 2026, 9:00 a.m.–4:00 p.m. PT",
            "title": "CARB Community Air Protection Consultation Group meeting",
            "detail": "Public meeting at CARB’s Southern California Headquarters in Riverside, with an online webinar option. Meeting materials are posted on CARB’s event page.",
            "url": "https://ww2.arb.ca.gov/events/community-air-protection-consultation-group-meeting-december-2-2026",
            "status": "verified",
        },
        {
            "id": "carb-board",
            "when": "December 10–11, 2026, starting 9:00 a.m. PT in Sacramento",
            "title": "CARB Board meeting",
            "detail": "Scheduled in Sacramento from 9:00 a.m. PT on December 10 through 5:00 p.m. PT on December 11. The public agenda is posted 10 days before the meeting. Whether a remote comment option will be offered is to be confirmed — it is not stated on the official event page as of November 23, 2026.",
            "url": "https://ww2.arb.ca.gov/events/board-meeting-december-10-11-2026",
            "status": "verified",
            "tbc": ["Remote / online public-comment option"],
        },
    ],
}

def check_regulatory_links():
    """HTTP-check official action links; mark any that are not 200 as to-be-confirmed."""
    import urllib.request
    UA = {"User-Agent": "Mozilla/5.0 (compatible; FremontAirWatch/1.0)"}
    out = json.loads(json.dumps(REGULATORY))  # deep copy
    for it in out["items"]:
        url = it.get("url")
        if not url: continue
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=20) as r:
                it["link_status"] = r.status
                if r.status != 200:
                    it.setdefault("tbc", []).append("Link did not return HTTP 200 at last check")
                    it["status"] = "to-be-confirmed"
        except Exception:
            it["link_status"] = 0
            it.setdefault("tbc", []).append("Link could not be checked at last publish")
            it["status"] = "to-be-confirmed"
    return out

def places():
    sch = place_info(*SCHOOL)
    inn = place_info(*INNO)
    return {
        "facility": {"lat": PLANT[0], "lon": PLANT[1], "name": "Tesla Fremont facility"},
        "school": {"lat": SCHOOL[0], "lon": SCHOOL[1], "name": "Lila Bringhurst Elementary", **sch},
        "innovation": {"lat": INNO[0], "lon": INNO[1], "name": "Innovation", **inn},
        "note": f"The school is {sch['km_facility']} km {sch['bearing_compass']} of the Tesla Fremont facility. Innovation is {inn['km_facility']} km {inn['bearing_compass']} of the facility.",
    }

# Public labels for the live page and share images. Never publish PurpleAir
# registration names that include residential streets or a personal home name.
KEY_PUBLIC = "School-area sensor"


def _meta_coords():
    """lat/lon from the local PurpleAir meta cache (not published)."""
    cache = getattr(_meta_coords, "_cache", None)
    if cache is not None:
        return cache
    cache = {}
    try:
        raw = json.load(open(os.path.join(D, "site_meta.json")))
        for k, v in raw.items():
            try:
                cache[int(k)] = (v["latitude"], v["longitude"])
            except (KeyError, TypeError, ValueError):
                continue
    except Exception:
        cache = {}
    _meta_coords._cache = cache
    return cache

def letter_map(sensors=None):
    """Stable A, B, … for non-key sensors, nearest to the facility first."""
    rows = list(sensors or [])
    byid = {}
    for s in rows:
        try:
            sid = int(s.get("id") if s.get("id") is not None else s.get("sensor_index"))
        except (TypeError, ValueError):
            continue
        byid[sid] = s
    try:
        from watch import ids as _ids
        all_ids = [int(i) for i in _ids()]
    except Exception:
        all_ids = list(byid)
    letters = dict(CMP_LETTERS)
    used = set(letters.values())
    south_items = []
    extra = []
    for i in all_ids:
        if i == KEY_ID:
            continue
        s = byid.get(i, {"id": i})
        km = s.get("km_facility")
        lat, lon = s.get("lat") or s.get("latitude"), s.get("lon") or s.get("longitude")
        if (lat is None or lon is None) and i in _meta_coords():
            lat, lon = _meta_coords()[i]
        if km is None and lat is not None and lon is not None:
            km = place_info(lat, lon)["km_facility"]
            if i not in byid:
                byid[i] = {"id": i, "lat": lat, "lon": lon, "km_facility": km,
                           "bearing_compass": place_info(lat, lon).get("bearing_compass")}
        g = sensor_group(i, lat, lon)
        if g == "south":
            south_items.append((_south_sort_key(i, lat, lon), i))
        elif i not in letters:
            extra.append((km if km is not None else 99, i))
    south_items.sort()
    for n, (_, i) in enumerate(south_items, 1):
        letters[i] = f"S{n}"
    extra.sort()
    n = 0
    for _, i in extra:
        while True:
            tag = chr(65 + n)
            n += 1
            if n > 26:
                tag = f"X{n}"
            if tag not in used:
                break
        used.add(tag)
        letters[i] = tag
    return letters

def public_label(sensor, letters=None):
    """Neutral public name. Key sensor is “School-area sensor (#id)”; never a device or owner name."""
    if not isinstance(sensor, dict):
        try:
            sid = int(sensor)
        except (TypeError, ValueError):
            return "Comparison sensor"
        sensor = {"id": sid, "key": sid == KEY_ID}
    try:
        sid = int(sensor.get("id") if sensor.get("id") is not None else sensor.get("sensor_index"))
    except (TypeError, ValueError):
        sid = None
    is_key = bool(sensor.get("key")) or sid == KEY_ID
    if is_key:
        return f"{KEY_PUBLIC} (#{sid})" if sid is not None else KEY_PUBLIC
    letters = letters if letters is not None else letter_map([sensor] if isinstance(sensor, dict) else None)
    letter = letters.get(sid, "?") if sid is not None else "?"
    km = sensor.get("km_facility") if isinstance(sensor, dict) else None
    br = (sensor.get("bearing_compass") if isinstance(sensor, dict) else None) or ""
    lat = lon = None
    if isinstance(sensor, dict):
        lat, lon = sensor.get("lat") or sensor.get("latitude"), sensor.get("lon") or sensor.get("longitude")
    if (lat is None or lon is None) and sid is not None and sid in _meta_coords():
        lat, lon = _meta_coords()[sid]
    if km is None and lat is not None and lon is not None:
        info = place_info(lat, lon)
        km = info["km_facility"]
        br = br or info.get("bearing_compass") or ""
    group = (sensor.get("group") if isinstance(sensor, dict) else None) or sensor_group(sid, lat, lon)
    parts = []
    if km is not None:
        parts.append(f"{km:.1f} km" + (f" {br}" if br else ""))
    if sid is not None:
        parts.append(f"#{sid}")
    inside = ", ".join(parts)
    if sid in SOUTH_INDOOR_IDS:
        tag = SOUTH_INDOOR_LETTERS.get(sid, "")
        return f"South indoor {tag}".strip() + (f" ({inside})" if inside else "")
    kind = "South-side sensor" if group == "south" else "Comparison sensor"
    return f"{kind} {letter}" + (f" ({inside})" if inside else "")

def publicize(sensors):
    """Return a copy of sensor dicts with `name` replaced by the public label."""
    letters = letter_map(sensors)
    out = []
    for s in sensors:
        row = dict(s)
        row["name"] = public_label(row, letters)
        out.append(row)
    return out

