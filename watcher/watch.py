#!/usr/bin/env python3
"""PurpleAir watcher around Tesla Fremont. Silent unless air gets worse.

Writes alerts to alerts.log and updates the live page. POSTs to the routine
webhook only for events that need an assistant assessment or approval:
  - orange (raw 1-hour AQI 101+) or red (151+)
  - 2+ sensors at raw 1-hour AQI 75+
  - group-post tier
  - complaint request
Short bursts and sharp jumps are logged (CSV + alerts.log) and shown on the
live page only — they do not POST and do not use assistant tokens.
"""
import os, json, time, urllib.request, datetime, statistics, subprocess, math
# All local-time calls in the watcher/publisher/post_map are Pacific time. Pin it so a box with a
# different clock zone cannot shift "PT" labels, night windows or once-a-day complaint keys.
os.environ["TZ"] = "America/Los_Angeles"
try: time.tzset()
except AttributeError: pass
D = os.path.dirname(os.path.abspath(__file__))
def _load_dotenv():
    """Load KEY=value from a 600-perm .env if the var is not already in the environment. Never logs values."""
    path = os.path.join(D, ".env")
    if not os.path.exists(path):
        return
    try:
        for raw in open(path):
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k, v = k.strip(), v.strip()
            if len(v) >= 2 and ((v[0] == v[-1] == "'") or (v[0] == v[-1] == '"')):
                v = v[1:-1]
            if k and k not in os.environ:
                os.environ[k] = v
    except Exception:
        pass
_load_dotenv()
STATE = os.path.join(D, "state.json"); LOG = os.path.join(D, "alerts.log"); HB = os.path.join(D, "heartbeat")
HB_TS = os.path.join(D, "heartbeat_ts")
BOX = dict(nwlat=37.525, nwlng=-121.985, selat=37.465, selng=-121.905)  # ~3.5 km around the plant
# humidity: current in-housing RH (%). pm2.5_cf_1 / pm2.5_atm: instantaneous A+B averages.
# Averaged fields pm2.5_Xminute are PurpleAir "pseudo" running averages of the generic pm2.5
# field, which is ATM for outdoor sensors (ours) and CF=1 for indoor. The sensors endpoint
# has no averaged CF=1 fields (no pm2.5_cf_1_10minute, etc.).
# Instantaneous pm2.5_cf_1 / pm2.5_atm are not used for alerts or the live page
# (the pm2.5_Xminute windows already carry outdoor ATM). Dropping them saves
# 4 points per sensor on every scan.
FIELDS = "pm2.5_10minute,pm2.5_30minute,pm2.5_60minute,pm2.5_6hour,pm2.5_24hour,pm2.5_1week,humidity"
NAMES = os.path.join(D, "sensors.json")
BP = [(0,9.0,0,50),(9.1,35.4,51,100),(35.5,55.4,101,150),(55.5,125.4,151,200),(125.5,225.4,201,300),(225.5,325.4,301,500)]  # EPA 2024 PM2.5 AQI table (TAD EPA-454/B-24-002); >325.4 extends the 301-500 slope
CAT = [(50,"green"),(100,"yellow"),(150,"orange"),(200,"red"),(300,"purple"),(999,"maroon")]
def aqi(pm):
    """US EPA PM2.5 AQI. Per the AQI TAD the concentration is TRUNCATED (not rounded) to 0.1 ug/m3,
    the index is interpolated within the breakpoint pair and rounded to an integer; above the
    500 breakpoint the Hazardous slope continues."""
    pm = math.floor(max(0.0, float(pm))*10 + 1e-6)/10
    for lo, hi, alo, ahi in BP:
        if pm <= hi: return round((ahi-alo)/(hi-lo)*(pm-lo)+alo)
    lo, hi, alo, ahi = BP[-1]
    return round((ahi-alo)/(hi-lo)*(pm-lo)+alo)
def cat(a): return next(n for m, n in CAT if a <= m)
CAT_LABEL = [(50,"Good"),(100,"Moderate"),(150,"Unhealthy for Sensitive Groups"),(200,"Unhealthy"),(300,"Very Unhealthy"),(999,"Hazardous")]
def cat_label(a): return next(n for m, n in CAT_LABEL if a <= m)
def now(): return datetime.datetime.now().strftime("%a %b %d %I:%M %p PT")

# --- US EPA 2021 nationwide PurpleAir PM2.5 correction (Barkjohn et al., AMT 2021) ---
# Piecewise version including the high-concentration extension used operationally on
# EPA's AirNow Fire and Smoke Map (EPA CEMM / Air Sensor Toolbox).
#
# Inputs:
#   pm = PM2.5 µg/m³. Barkjohn originally fit on CF=1 (average of channels A and B).
#        AirNow implements this piecewise extension on ATM because 10-minute CF=1
#        averages are not provided by the PurpleAir sensors API. We apply it to
#        pm2.5_Xminute (ATM for our outdoor sensors). Below ~25 µg/m³, ATM and CF=1
#        are essentially 1:1; they diverge at higher levels. Instantaneous pm2.5_cf_1
#        is fetched for reference but is not what the averages represent.
#   rh = current PurpleAir `humidity` field (in-housing relative humidity, %).
#        EPA uses the sensor-reported RH as-is (not ambient-adjusted; PurpleAir
#        notes in-housing RH is on average ~4 percentage points lower than ambient).
#        APPROXIMATION: the same current RH is applied to every averaging window
#        (10-min through 1-week), because the sensors endpoint does not provide
#        humidity averages. A rapid RH change can therefore slightly mis-correct
#        longer averages.
# Corrected PM is clamped at 0. Returns None if pm or rh is missing.
#
# Formula (x = PM2.5 µg/m³, RH = %):
#   0  <= x <  30:  0.524*x - 0.0862*RH + 5.75
#  30  <= x <  50:  blend slope 0.524 -> 0.786, still with the RH term
#  50  <= x < 210:  0.786*x - 0.0862*RH + 5.75
# 210  <= x < 260:  blend mid -> high (RH term tapered off)
# 260  <= x:        0.69*x + 8.84e-4*x^2 + 2.966   (no RH term)
#
# Alert / group-post / complaint thresholds ALWAYS use raw (uncorrected) AQI.
# EPA-corrected values are display-only, plus an "EPA-corrected ~N" note in text.

def epa_pm(pm, rh):
    """US EPA-corrected PM2.5 µg/m³, or None if inputs are missing."""
    if pm is None or rh is None: return None
    try:
        x = float(pm); rh = float(rh)
    except (TypeError, ValueError):
        return None
    if x < 0: x = 0.0
    if x < 30:
        y = 0.524*x - 0.0862*rh + 5.75
    elif x < 50:
        w = x/20.0 - 1.5  # 0 at 30, 1 at 50
        y = (0.786*w + 0.524*(1-w))*x - 0.0862*rh + 5.75
    elif x < 210:
        y = 0.786*x - 0.0862*rh + 5.75
    elif x < 260:
        w = x/50.0 - 4.2  # 21/5 = 4.2; 0 at 210, 1 at 260
        y = ((0.69*w + 0.786*(1-w))*x
             - 0.0862*rh*(1-w)
             + 2.966*w
             + 5.75*(1-w)
             + 8.84e-4*(x**2)*w)
    else:
        y = 0.69*x + 8.84e-4*(x**2) + 2.966
    return max(0.0, y)

def epa_aqi(pm, rh):
    """US EPA PM2.5 AQI from the corrected concentration, or None."""
    y = epa_pm(pm, rh)
    return None if y is None else aqi(y)

def epa_note(pm, rh):
    """Suffix for alert/burst text; empty if correction cannot be computed."""
    a = epa_aqi(pm, rh)
    return "" if a is None else f" (EPA-corrected ~{a})"

def is_burst(a10, a60):
    """True 10-min short-burst flag (log/notify only; never a group post or complaint).
    Flag when 10-min AQI >= 101, or 10-min AQI >= 75 and 10-min minus 1-hr AQI >= 35."""
    if a10 is None or a60 is None: return False
    return a10 >= 101 or (a10 >= 75 and a10 - a60 >= 35)

IDS_FILE = os.path.join(D, "watch_ids.json"); SHARED = os.path.join(D, "last_sensors.json"); SCAN = os.path.join(D, "sensor_scan.json")
DEFAULT_IDS = [322702, 19373, 22471, 77725, 80679, 145924]
def ids(): return json.load(open(IDS_FILE)) if os.path.exists(IDS_FILE) else DEFAULT_IDS
def interval():
    """Minutes between scans, read every loop from interval_minutes (20, 30 or 40; anything else -> 20)."""
    try: m = int(open(os.path.join(D, "interval_minutes")).read().strip())
    except Exception: m = 20
    return m if m in (20, 30, 40) else 20
def _headers():
    return {"X-API-Key": os.environ["PURPLEAIR_API_KEY"]}
def get(url, src="watch"):
    import pa_api
    return pa_api.get(url, _headers(), timeout=30, src=src)
def south_indoor_ids():
    """Display-only indoor south-side sensors (see context.SOUTH_INDOOR_IDS)."""
    try:
        import context
        return [int(i) for i in context.SOUTH_INDOOR_IDS]
    except Exception:
        return [289234, 280062, 289230, 289206, 280066, 289208, 289202]
def api(fields, bbox=False, only=None, src="watch.sensors", indoor=False):
    """indoor=True (batched show_only call only): also request the indoor south-side sensors in the
    same call. location_type=0 would drop indoor sensors, so it is omitted in that case."""
    lt = "&location_type=0"
    if bbox: where = "&".join(f"{k}={v}" for k, v in BOX.items())
    elif only is not None: where = "show_only=" + str(only)
    else:
        want = list(ids())
        if indoor:
            want += [i for i in south_indoor_ids() if i not in want]
            lt = ""
        where = "show_only=" + ",".join(map(str, want))
    d = get(f"https://api.purpleair.com/v1/sensors?fields={fields}{lt}&max_age=3600&{where}", src=src)
    f = d["fields"]
    return d, [dict(zip(f, r)) for r in d["data"]]
def _merge_sensor_resp(new, old):
    """Keep previous comparison-sensor rows when this scan only refreshed the key sensor."""
    if not old or not old.get("data"):
        return new
    nf, of_ = new.get("fields") or [], old.get("fields") or []
    if not nf or nf != of_:
        return new
    try:
        ni = nf.index("sensor_index")
    except ValueError:
        return new
    new_by = {r[ni]: r for r in new.get("data") or []}
    data, seen = [], set()
    for r in old.get("data") or []:
        rec = new_by.get(r[ni], r)
        data.append(rec); seen.add(rec[ni])
    for k, r in new_by.items():
        if k not in seen:
            data.append(r)
    out = dict(new); out["data"] = data
    return out
def _should_poll_all():
    """Poll every watch sensor unless this is a 10-min burst confirm and comparison data is fresh (<30 min)."""
    try:
        sh = json.load(open(SHARED)) if os.path.exists(SHARED) else None
        pace = json.load(open(os.path.join(D, "pace.json"))) if os.path.exists(os.path.join(D, "pace.json")) else {}
    except Exception:
        return True
    if not sh or time.time() - sh.get("t", 0) > 30 * 60:
        return True
    if len((sh.get("resp") or {}).get("data") or []) < 2:
        return True
    reason = str(pace.get("reason") or "")
    return not (pace.get("minutes") == 10 and "confirm burst" in reason)
def daily_scan():
    """Cheap once-a-day name-only bounding-box scan to notice new outdoor sensors; adds them to watch_ids.json."""
    sc = json.load(open(SCAN)) if os.path.exists(SCAN) else {"t": 0}
    if time.time() - sc["t"] < 86400: return
    _, rows = api("latitude,longitude", bbox=True, src="watch.daily_scan"); cur = ids(); new = [r for r in rows if r["sensor_index"] not in cur]
    sc = {"t": time.time(), "found": len(rows), "new": [r["sensor_index"] for r in new]}; json.dump(sc, open(SCAN, "w"))
    if new:
        json.dump(cur + [r["sensor_index"] for r in new], open(IDS_FILE, "w"))
        names = json.load(open(NAMES)) if os.path.exists(NAMES) else {}
        names.update({str(r["sensor_index"]): ("School-area sensor" if str(r["sensor_index"]) == KEY_ID else f"Sensor #{r['sensor_index']}") for r in new}); json.dump(names, open(NAMES, "w"))
        with open(LOG, "a") as fh: fh.write(f"{now()} | NEW SENSOR(S) added to watch list: " + ", ".join(f"Sensor #{r['sensor_index']}" for r in new) + "\n")
INDOOR_CACHE = os.path.join(D, "south_indoor_cache.json")
def _save_indoor_cache(d, indoor_rows):
    """Cache the indoor south-side rows from the batched call for publish.py (no extra API call).
    Only sensor_index + numeric fields are stored; no device/owner names."""
    f = list(d["fields"])
    keep = [k for k in f if k != "name"]
    out = {"t": time.time(), "data_time_stamp": d.get("data_time_stamp"), "fields": keep,
           "data": [[r.get(k) for k in keep] for r in indoor_rows]}
    json.dump(out, open(INDOOR_CACHE + ".tmp", "w")); os.replace(INDOOR_CACHE + ".tmp", INDOOR_CACHE)
def fetch():
    try: daily_scan()
    except Exception as e:
        with open(LOG, "a") as fh: fh.write(f"{now()} | SENSOR SCAN FAILED: {e}\n")
    names = json.load(open(NAMES)) if os.path.exists(NAMES) else {}
    prev = json.load(open(SHARED)) if os.path.exists(SHARED) else None
    indoor_ids = set(south_indoor_ids())
    if _should_poll_all():
        d, rows = api(FIELDS, src="watch.sensors", indoor=True)
    else:
        d, rows = api(FIELDS, only=int(KEY_ID), src="watch.sensors.key")
        if prev:
            d = _merge_sensor_resp(d, prev.get("resp") or prev)
            f = d["fields"]
            rows = [dict(zip(f, r)) for r in d["data"]]
    # Split the display-only indoor south-side rows out BEFORE anything is cached or checked, so
    # last_sensors.json, alerts, bursts, jumps, the group-post tier and complaints see outdoor rows only.
    indoor_rows = [r for r in rows if int(r["sensor_index"]) in indoor_ids]
    rows = [r for r in rows if int(r["sensor_index"]) not in indoor_ids]
    if indoor_rows:
        try:
            _save_indoor_cache(d, indoor_rows)
        except Exception as e:
            with open(LOG, "a") as fh: fh.write(f"{now()} | SOUTH INDOOR CACHE FAILED: {e}\n")
    if len(d.get("data") or []) != len(rows):
        f = d["fields"]; si = f.index("sensor_index")
        d = dict(d); d["data"] = [r for r in d["data"] if int(r[si]) not in indoor_ids]
    json.dump({"t": time.time(), "resp": d}, open(SHARED + ".tmp", "w")); os.replace(SHARED + ".tmp", SHARED)  # publish.py reuses this
    if any(str(r["sensor_index"]) not in names for r in rows):
        for r in rows:
            sid = str(r["sensor_index"])
            names.setdefault(sid, "School-area sensor" if sid == KEY_ID else f"Sensor #{sid}")
        json.dump(names, open(NAMES, "w"))
    for r in rows: r["name"] = names.get(str(r["sensor_index"]), str(r["sensor_index"]))
    return rows
KEY_ID = "322702"  # school-area sensor (~0.2 km from Lila Bringhurst Elementary and Innovation)
POST_AT, REARM = 76, 60
BURSTS = os.path.join(D, "bursts.csv")
JUMPS = os.path.join(D, "jumps.csv")
BURST_COOL = 3*3600
CORRELATION = "These are PurpleAir sensor readings only and do not identify a cause."

def touch_hb(text):
    """Write the human heartbeat and a unix timestamp sidecar for the watchdog."""
    open(HB, "w").write(text if text.endswith("\n") else text + "\n")
    try:
        open(HB_TS, "w").write(str(int(time.time())) + "\n")
    except Exception:
        pass

def public_name(r, letters=None):
    """Neutral label for logs and webhook text. Never a device, owner, street, or a raw device handle."""
    try:
        sid = int(r["sensor_index"] if isinstance(r, dict) else r)
    except (TypeError, ValueError, KeyError):
        return "Comparison sensor"
    try:
        import context
        row = {"id": sid, "key": str(sid) == str(KEY_ID)}
        if isinstance(r, dict):
            lat = r.get("latitude") or r.get("lat")
            lon = r.get("longitude") or r.get("lon")
            if lat is not None: row["lat"] = lat
            if lon is not None: row["lon"] = lon
        return context.public_label(row, letters)
    except Exception:
        return "School-area sensor" if str(sid) == str(KEY_ID) else "Comparison sensor"

def _letters(rows):
    try:
        import context
        sensors = []
        for r in rows or []:
            rec = {"id": r["sensor_index"], "key": str(r["sensor_index"]) == str(KEY_ID)}
            if r.get("latitude") is not None: rec["lat"] = r["latitude"]
            if r.get("longitude") is not None: rec["lon"] = r["longitude"]
            sensors.append(rec)
        return context.letter_map(sensors)
    except Exception:
        return None

def _sid(r):
    try:
        return int(r["sensor_index"] if isinstance(r, dict) else r)
    except (TypeError, ValueError, KeyError):
        return None

def _group_of(r):
    sid = _sid(r)
    if sid is None:
        return "north_east"
    try:
        import context
        lat = lon = None
        if isinstance(r, dict):
            lat = r.get("latitude") or r.get("lat")
            lon = r.get("longitude") or r.get("lon")
        return context.sensor_group(sid, lat, lon)
    except Exception:
        return "school" if str(sid) == str(KEY_ID) else "north_east"

def pool_median(rows, pool="north_east", window="pm2.5_60minute", exclude=None):
    """Median raw AQI of a comparison pool. Default pool is the original A–E (north/east) set.
    South-side sensors are excluded from this median and have their own pool='south'."""
    ex = None if exclude is None else str(_sid(exclude) if not isinstance(exclude, (str, int)) else exclude)
    vals = []
    for r in rows or []:
        sid = _sid(r)
        if sid is None:
            continue
        if ex is not None and str(sid) == ex:
            continue
        if _group_of(r) != pool:
            continue
        pm = r.get(window) if isinstance(r, dict) else None
        if pm is None:
            continue
        vals.append(aqi(pm))
    return (statistics.median(vals) if vals else 0), vals

def raw_epa_text(raw, epa, window="1-hour"):
    if raw is None:
        return f"raw {window} AQI unavailable"
    if epa is None:
        return f"raw {window} AQI {raw}"
    return f"raw {window} AQI {raw} (EPA-corrected about {epa})"

def webhook_allowed(extra):
    """True only for assessment/approval events. Bursts and sharp jumps never POST."""
    extra = extra or {}
    if extra.get("burst") or extra.get("jump"):
        return False
    return True

def build_summary(kind, **kw):
    """Precomputed plain-language summary for webhook payloads. Correlation-only; public labels only."""
    if kind == "level":
        parts = kw.get("parts") or []
        body = "; ".join(parts) if parts else kw.get("msg", "A raw 1-hour AQI threshold was crossed.")
        return f"Assessment needed: {body}. {CORRELATION}"
    if kind == "multi":
        listed = kw.get("listed") or ""
        return (f"Assessment needed: 2 or more sensors show raw 1-hour AQI at or above 75: {listed}. "
                f"{CORRELATION}")
    if kind == "group_post":
        peak = kw.get("peak")
        epa = kw.get("epa")
        when = kw.get("when") or ""
        med = kw.get("med")
        over = kw.get("over") or ""
        loc = ""
        if peak is not None and med is not None:
            if peak - med >= 30:
                loc = (f" Other nearby sensors were much lower (median raw 1-hour AQI {med:.0f}), "
                       "so this looks localized near the school and Innovation, not region-wide.")
            else:
                loc = (f" Other nearby sensors were also elevated (median raw 1-hour AQI {med:.0f}), "
                       "so this looks area-wide.")
        return (f"Group-post review: the school-area sensor read {raw_epa_text(peak, epa)}"
                f"{(' at ' + when) if when else ''}{over}.{loc} {CORRELATION}")
    if kind == "complaint":
        a = kw.get("aqi"); med = kw.get("med"); epa = kw.get("epa")
        return (f"Complaint approval needed: the school-area sensor’s {raw_epa_text(a, epa)}, "
                f"and other nearby sensors’ median raw 1-hour AQI is {med}. "
                f"No complaint has been filed. {CORRELATION}")
    return kw.get("msg", "") + (" " + CORRELATION if CORRELATION not in (kw.get("msg") or "") else "")

def send(msg, extra=None, notify=True):
    """Log every alert. POST to the routine webhook only when notify=True and the event is webhook-eligible."""
    extra = dict(extra or {})
    tag = ""
    if extra.get("post_to_group"): tag = " | GROUP POST"
    elif extra.get("complaint_request"): tag = " | COMPLAINT REQUEST"
    elif extra.get("burst"): tag = " | BURST FLAG"
    elif extra.get("jump"): tag = " | SHARP JUMP"
    with open(LOG, "a") as fh: fh.write(f"{now()} | {msg}{tag}\n")
    if not notify or not webhook_allowed(extra):
        return
    url = os.environ.get("AIRWATCH_WEBHOOK_URL"); key = os.environ.get("AIRWATCH_WEBHOOK_KEY")
    if not url:
        return
    payload = dict({"alert": msg}, **extra)
    if not payload.get("summary"):
        payload["summary"] = msg if msg.endswith(CORRELATION) else (msg.rstrip(".") + ". " + CORRELATION)
    h = {"Content-Type": "application/json"}
    if key: h["Authorization"] = f"Bearer {key}"; h["X-Webhook-Key"] = key
    try: urllib.request.urlopen(urllib.request.Request(url, json.dumps(payload).encode(), h), timeout=30)
    except Exception as e:
        with open(LOG, "a") as fh: fh.write(f"{now()} | WEBHOOK FAILED: {e}\n")

def check_bursts(st, rows, t, letters=None):
    """Detect short 10-min bursts. Writes bursts.csv and returns log-only payloads.
    NEVER sets post_to_group or complaint_request and NEVER POSTs to the webhook.
    A row is written only once per sensor per 3 hours."""
    notes = []
    d = datetime.datetime.fromtimestamp(t)
    for r in rows:
        if r.get("pm2.5_10minute") is None or r.get("pm2.5_60minute") is None: continue
        sid = str(r["sensor_index"])
        a10v, a60v = aqi(r["pm2.5_10minute"]), aqi(r["pm2.5_60minute"])
        if not is_burst(a10v, a60v): continue
        med, _ = pool_median(rows, "north_east", "pm2.5_10minute", exclude=r)
        south_med, south_vals = pool_median(rows, "south", "pm2.5_10minute", exclude=r)
        loc = (a10v - med) >= 30
        s = st.setdefault(sid, {"lvl": 0, "jump": 0})
        if t - s.get("burst", 0) <= BURST_COOL: continue
        s["burst"] = t
        new = not os.path.exists(BURSTS)
        with open(BURSTS, "a") as fh:
            if new: fh.write("time_pt,sensor,aqi_10min,aqi_60min,others_median_10min,localized\n")
            fh.write(f"{d.strftime('%Y-%m-%d %H:%M')},{r['sensor_index']},{a10v},{a60v},{med},{'yes' if loc else 'no'}\n")
        label = public_name(r, letters)
        note = (f"Short burst (flag only, no post): {label} raw 10-min AQI {a10v} "
                f"(1-hr {a60v}{epa_note(r['pm2.5_10minute'], r.get('humidity'))}), "
                f"others median {med}, localized {'yes' if loc else 'no'}.")
        payload = {"burst": True, "sensor": label, "sensor_index": r["sensor_index"],
                   "aqi_10min": a10v, "aqi_60min": a60v, "others_median_10min": med, "localized": loc}
        if south_vals:
            payload["south_median_10min"] = south_med
        ea = epa_aqi(r["pm2.5_10minute"], r.get("humidity"))
        if ea is not None: payload["epa_corrected"] = ea
        payload["summary"] = (f"Short burst logged (not sent for assessment): {label} {raw_epa_text(a10v, ea, '10-minute')}, "
                              f"raw 1-hour AQI {a60v}. {CORRELATION}")
        notes.append((note, payload))
    return notes

def _log_jump(r, a30, a6h, t, letters=None):
    """Append one sharp-jump row to jumps.csv (internal name, same pattern as bursts.csv)."""
    d = datetime.datetime.fromtimestamp(t)
    ea = epa_aqi(r.get("pm2.5_30minute"), r.get("humidity"))
    new = not os.path.exists(JUMPS)
    with open(JUMPS, "a") as fh:
        if new: fh.write("time_pt,sensor,aqi_30min,aqi_6hr,epa_30min\n")
        fh.write(f"{d.strftime('%Y-%m-%d %H:%M')},{r['sensor_index']},{a30},{a6h},{'' if ea is None else ea}\n")
    return ea

def group_post(st, rows, t, letters=None):
    """Group-post tier: key sensor 1-hr AQI >= 76, any hour, once per episode (re-arms below 60
    and at least 6 h apart). Between 10 PM and 6:30 AM the post waits until 6:30 AM with the overnight peak."""
    g = st.setdefault("_post", {"armed": True, "last": 0, "pending": None})
    k = next((r for r in rows if str(r["sensor_index"]) == KEY_ID and r.get("pm2.5_60minute") is not None), None)
    if not k: return None
    a = aqi(k["pm2.5_60minute"])
    med, oth = pool_median(rows, "north_east", "pm2.5_60minute", exclude=k)
    south_med, south_vals = pool_median(rows, "south", "pm2.5_60minute")
    epa_now = epa_aqi(k["pm2.5_60minute"], k.get("humidity"))
    d = datetime.datetime.fromtimestamp(t)
    if a >= POST_AT:
        new = not os.path.exists(os.path.join(D, "spikes.csv"))
        with open(os.path.join(D, "spikes.csv"), "a") as fh:
            if new: fh.write("time_pt,sensor,aqi_1hr,aqi_30min,others_median_1hr,others_max_1hr,localized\n")
            fh.write(f"{d.strftime('%Y-%m-%d %H:%M')},school-area,{a},{aqi(k['pm2.5_30minute'])},{med},{max(oth) if oth else ''},{'yes' if a-med>=30 else 'no'}\n")
    if a >= POST_AT and a - med >= 30 and st.get("_complaint_day") != d.strftime("%Y-%m-%d"):
        st["_complaint_day"] = d.strftime("%Y-%m-%d")  # BAAQMD: one complaint per household per day
        csum = build_summary("complaint", aqi=a, med=med, epa=epa_now)
        cextra = {"complaint_request": True, "aqi": a, "others_median": med, "time": now(),
                  "summary": csum, **({"epa_corrected": epa_now} if epa_now is not None else {})}
        if south_vals:
            cextra["south_median"] = south_med
        send(f"Localized spike: school-area sensor raw 1-hr AQI {a} at {now()}, other sensors median {med}. Complaint approval needed.",
             cextra)
    night = d.hour >= 22 or d.hour < 6 or (d.hour == 6 and d.minute < 30)
    if a < REARM and g["pending"] is None: g["armed"] = True
    if a >= POST_AT and g["armed"] and t - g["last"] > 6*3600:
        g["armed"] = False
        g["pending"] = {"peak": a, "when": now(), "med": med, "epa": epa_now}
    elif g["pending"] and a > g["pending"]["peak"]:
        g["pending"].update(peak=a, when=now(), med=med, epa=epa_now)
    if not g["pending"] or night: return None
    p = g["pending"]; g["pending"] = None; g["last"] = t
    where = ("Other nearby PurpleAir sensors were much lower (median raw 1-hour AQI %d), so this looks localized near the school and Innovation, not region-wide." % p["med"]
             if p["peak"] - p["med"] >= 30 else "Other nearby sensors were also elevated (median raw 1-hour AQI %d), so this looks area-wide." % p["med"])
    over = "" if p["when"] == now() else f" (overnight peak at {p['when']}; now {a})"
    # 10-minute peak sentence: true max raw 10-min AQI in a stated 12-hour window (topped up to now),
    # with the EPA-corrected value beside it. Never mixed up with the 1-hour figure above.
    try:
        import peaks
        pk_txt, _ = peaks.peak_text(hours=12)
    except Exception:
        pk_txt = ""
    pk_sent = (f" {pk_txt}." if pk_txt else "")
    cap = (f"Air-quality alert near Lila Bringhurst Elementary & Innovation: the school-area PurpleAir sensor read a 1-hour AQI of {p['peak']} "
           f"({cat_label(p['peak'])}){over}.{pk_sent} {where} "
           "Source: PurpleAir.com public sensors, raw readings. Concerned Lila Bringhurst Elementary parents and neighbors")
    # post_map.py remains the group-post image: card_sample.py reads the previous
    # publish's site/data.json, so it can disagree with this scan's 1-hour figures.
    try: subprocess.run(["python3", os.path.join(D, "post_map.py"), "--fetch"], cwd=D, timeout=120, capture_output=True)
    except Exception: pass
    gsum = build_summary("group_post", peak=p["peak"], epa=p.get("epa"), when=p["when"], med=p["med"], over=over)
    return {"post_to_group": True, "caption": cap, "image": os.path.join(D, "post_map.png"), "summary": gsum,
            "aqi": p["peak"], "others_median": p["med"], **({"epa_corrected": p["epa"]} if p.get("epa") is not None else {})}

def run():
    st = json.load(open(STATE)) if os.path.exists(STATE) else {}
    t = time.time(); rows = fetch(); alerts = []; elevated = []; letters = _letters(rows)
    for r in rows:
        if r.get("pm2.5_60minute") is None: continue
        sid = str(r["sensor_index"]); s = st.setdefault(sid, {"lvl": 0, "jump": 0})
        label = public_name(r, letters)
        a10, a60, a6h = aqi(r["pm2.5_30minute"]) if r.get("pm2.5_30minute") is not None else 0, aqi(r["pm2.5_60minute"]), aqi(r.get("pm2.5_6hour") or 0)
        lvl = 2 if a60 >= 151 else 1 if a60 >= 101 else 0
        if lvl > s["lvl"]:
            epa60 = epa_aqi(r["pm2.5_60minute"], r.get("humidity"))
            alerts.append({
                "msg": (f"{label}: raw 1-hr AQI {a60} ({cat_label(a60)}; {cat(a60)}), "
                        f"30-min {a10}, 6-hr {a6h}{epa_note(r['pm2.5_60minute'], r.get('humidity'))}"),
                "part": f"{label} {raw_epa_text(a60, epa60)} ({cat_label(a60)})",
                "kind": "level",
            })
        if a60 < 90: lvl = 0
        s["lvl"] = max(lvl, s["lvl"]) if a60 >= 90 else 0
        if r.get("pm2.5_30minute") is not None and a10 >= 75 and a10 - a6h >= 40 and t - s["jump"] > 3*3600:
            s["jump"] = t
            ea = _log_jump(r, a10, a6h, t, letters)
            jmsg = (f"{label}: sharp jump, raw 30-min AQI {a10} vs 6-hr {a6h}"
                    f"{epa_note(r['pm2.5_30minute'], r.get('humidity'))}")
            send(jmsg, {"jump": True, "sensor": label, "aqi_30min": a10, "aqi_6hr": a6h,
                        "summary": (f"Sharp jump logged (not sent for assessment): {label} "
                                    f"{raw_epa_text(a10, ea, '30-minute')} vs raw 6-hour AQI {a6h}. {CORRELATION}")},
                 notify=False)
        if a60 >= 75: elevated.append(f"{label} {a60}")
    if len(elevated) >= 2 and t - st.get("_multi", 0) > 3*3600:
        st["_multi"] = t
        listed = ", ".join(elevated)
        alerts.append({
            "msg": "Several sensors elevated together (raw 1-hr AQI): " + listed,
            "kind": "multi",
            "listed": listed,
        })
    burst_notes = check_bursts(st, rows, t, letters)
    post = group_post(st, rows, t, letters)
    json.dump(st, open(STATE, "w"))
    webhook_msgs = [a["msg"] for a in alerts]
    if post and not webhook_msgs:
        webhook_msgs.append(post["caption"])
    touch_hb(f"{now()} sensors={len(rows)}")
    for msg, payload in burst_notes:
        send(msg, payload, notify=False)  # log/page only; never POST
    if webhook_msgs:
        extra = dict(post or {})
        if not extra.get("summary"):
            level_parts = [a["part"] for a in alerts if a.get("kind") == "level" and a.get("part")]
            multi = next((a for a in alerts if a.get("kind") == "multi"), None)
            if level_parts and multi:
                extra["summary"] = build_summary("level", parts=level_parts)[:-len(CORRELATION)].rstrip(". ") + ". " + build_summary("multi", listed=multi["listed"])
            elif level_parts:
                extra["summary"] = build_summary("level", parts=level_parts)
            elif multi:
                extra["summary"] = build_summary("multi", listed=multi["listed"])
            else:
                extra["summary"] = webhook_msgs[0] if webhook_msgs[0].endswith(CORRELATION) else webhook_msgs[0].rstrip(".") + ". " + CORRELATION
        send(" | ".join(webhook_msgs), extra)

if __name__ == "__main__":
    import sys
    if "--once" in sys.argv: run(); sys.exit()
    def paused():
        try: return open(os.path.join(D, "interval_minutes")).read().strip().lower() == "off"
        except Exception: return False
    was_paused = False
    while True:
        if paused():  # tracking stopped by the user: no PurpleAir calls at all
            if not was_paused:
                was_paused = True
                with open(LOG, "a") as fh: fh.write(f"{now()} | PAUSED by user (no API calls)\n")
                try:
                    subprocess.run(["python3", os.path.join(D, "publish.py"), "--paused"], cwd=D, timeout=300, capture_output=True, text=True)
                except Exception: pass
            touch_hb(f"{now()} PAUSED")
            time.sleep(60); continue
        if was_paused:
            was_paused = False
            with open(LOG, "a") as fh: fh.write(f"{now()} | RESUMED by user\n")
        try: run()
        except Exception as e:
            with open(LOG, "a") as fh: fh.write(f"{now()} | ERROR: {e}\n")
        try:
            import pace; nxt = pace.choose()
        except Exception as e:
            nxt = interval()
            with open(LOG, "a") as fh: fh.write(f"{now()} | PACE FAILED (using {nxt} min): {e}\n")
        try:  # live dashboard (site/ -> GitHub Pages); isolated so it can never stop alerts
            p = subprocess.run(["python3", os.path.join(D, "publish.py")], cwd=D, timeout=300, capture_output=True, text=True)
            if p.returncode:
                with open(LOG, "a") as fh: fh.write(f"{now()} | PUBLISH FAILED: {p.stderr.strip()[-300:]}\n")
        except Exception as e:
            with open(LOG, "a") as fh: fh.write(f"{now()} | PUBLISH FAILED: {e}\n")
        try: open(os.path.join(D, "next_scan"), "w").write(str(int(time.time() + nxt*60)))
        except Exception: pass
        end = time.time() + nxt * 60
        while time.time() < end and not paused(): time.sleep(min(60, max(1, end - time.time())))
