#!/usr/bin/env python3
"""Smart scan pace for watch.py. Reads the latest sensors response (last_sensors.json) and picks the next
interval: 10-min confirm bursts when the key sensor is climbing/high, else 20/30/40 by a risk score
(hour-of-day prior + wind from the plant + current level). interval_minutes = auto | 20 | 30 | 40.
Backtested on 30 days (smart/final_eval.py): 18/18 episodes at every phase offset, ~43.6 scans/day."""
import os, json, time, datetime, urllib.request
from watch import aqi, is_burst
D = os.path.dirname(os.path.abspath(__file__))
KEY = "322702"; LAT, LON = 37.4987, -121.9467
P = dict(climb=25, b30=70, b60=70, maxburst=2, wp=0.5, ww=0.25, lvA=55, lvB=65, hi=1.5, mid=1.0)
WIND_FROM = (100, 225)   # plant bearing from the sensor is ~162 deg (SSE); +-60 deg cone
CALM_MPH = 4
F = lambda n: os.path.join(D, n)
def jload(n, d):
    try: return json.load(open(F(n)))
    except Exception: return d
def jsave(n, o):
    json.dump(o, open(F(n) + ".tmp", "w")); os.replace(F(n) + ".tmp", F(n))
def mode():
    try: v = open(F("interval_minutes")).read().strip().lower()
    except Exception: return "auto"
    return int(v) if v in ("20", "30", "40") else "auto"
def wind():
    """(mph, from_deg) for the current hour from a cached Open-Meteo forecast (refreshed every 2 h, 10 s timeout)."""
    c = jload("wind_cache.json", {})
    if time.time() - c.get("fetched", 0) > 7200:
        try:
            u = (f"https://api.open-meteo.com/v1/forecast?latitude={LAT}&longitude={LON}&hourly=wind_speed_10m,wind_direction_10m"
                 "&wind_speed_unit=mph&timeformat=unixtime&forecast_days=2&past_days=1")
            h = json.load(urllib.request.urlopen(u, timeout=10))["hourly"]
            c = {"fetched": time.time(), "hourly": {str(t): [s, d] for t, s, d in zip(h["time"], h["wind_speed_10m"], h["wind_direction_10m"])}}
            jsave("wind_cache.json", c)
        except Exception:
            c["fetched"] = time.time() - 7200 + 1800  # retry in 30 min; meanwhile use what we have (or no wind)
            jsave("wind_cache.json", c)
    return (c.get("hourly") or {}).get(str(int(time.time()) // 3600 * 3600))
def wind_score(w):
    if not w or None in w: return 0.0
    sp, d = w
    return (1.0 if WIND_FROM[0] <= d <= WIND_FROM[1] else 0) + (0.5 if sp < CALM_MPH else 0)
def prior():
    """Normalized P(key 1-hr AQI >= 76) by hour of day, learned from the 30-day file plus newer 10-min history; cached 6 h."""
    c = jload("pace_prior.json", {})
    if time.time() - c.get("t", 0) < 6*3600 and c.get("p"): return c["p"]
    store = {int(k): v for k, v in jload("pace_hist.json", {}).items()}   # ts -> 1-hr AQI
    if not store:
        raw = sorted(jload("hist10_30d_322702.json", []))
        for i in range(len(raw)):
            win = [v for t, v in raw[max(0, i-5):i+1] if v is not None and raw[i][0]-t < 3600]
            if win: store[raw[i][0]] = aqi(sum(win)/len(win))
    ser = (jload("site/history.json", {}).get("series") or {}).get(KEY, [])   # 10-min AQI values
    for i in range(len(ser)):
        win = [a for t, a in ser[max(0, i-5):i+1] if ser[i][0]-t < 3600]
        store.setdefault(ser[i][0], round(sum(win)/len(win)))
    cut = time.time() - 60*86400; store = {t: a for t, a in store.items() if t >= cut}
    jsave("pace_hist.json", {str(t): a for t, a in store.items()})
    hits, tot = [0]*24, [0]*24
    for t, a in store.items():
        h = datetime.datetime.fromtimestamp(t).hour; tot[h] += 1; hits[h] += a >= 76
    for line in open(F("spikes.csv")).read().splitlines()[1:] if os.path.exists(F("spikes.csv")) else []:
        try: h = int(line.split(",")[0].split(" ")[1][:2]); hits[h] += 1; tot[h] += 1
        except Exception: pass
    p = [(hits[h]+0.5)/(tot[h]+5) for h in range(24)]
    p = [max(p[h], p[(h+1) % 24]) for h in range(24)]; m = max(p); p = [round(x/m, 3) for x in p]
    jsave("pace_prior.json", {"t": time.time(), "p": p}); return p
def key_reading():
    sh = jload("last_sensors.json", {}); d = sh.get("resp") or {}; f = d.get("fields", [])
    for r in d.get("data", []):
        r = dict(zip(f, r))
        if str(r.get("sensor_index")) == KEY and r.get("pm2.5_60minute") is not None:
            a10 = aqi(r["pm2.5_10minute"]) if r.get("pm2.5_10minute") is not None else None
            return a10, aqi(r["pm2.5_30minute"]), aqi(r["pm2.5_60minute"])
    return None
def choose():
    m = mode(); st = jload("pace_state.json", {}); k = key_reading(); now = time.time()
    if m != "auto":
        mins, why = m, f"fixed {m} min (interval_minutes)"
    elif not k:
        mins, why = 20, "no key-sensor reading; default 20"
    else:
        a10, a30, a60 = k; prev = st.get("a30")
        rise = prev is not None and now - st.get("t", 0) < 50*60 and a30 - prev >= P["climb"]
        burst = is_burst(a10, a60)  # key-sensor 10-min short burst counts as climbing -> ~10 min scan
        trig = rise or burst or a30 >= P["b30"] or a60 >= P["b60"]
        why_t = "rising fast" if rise else "short burst" if burst else f"30-min AQI {a30}" if a30 >= P["b30"] else f"1-hr AQI {a60}"
        mins = None
        if trig:
            st["burst"] = st.get("burst", 0) + 1
            if st["burst"] <= P["maxburst"]: mins, why = 10, f"confirm burst {st['burst']}/{P['maxburst']} ({why_t})"
            else: st["burst"] = 0; mins, why = 20, f"elevated ({why_t}); 20 min between bursts"
        else: st["burst"] = 0
        if mins is None:
            w = wind(); ws = wind_score(w); pr = prior()[datetime.datetime.fromtimestamp(now + 1800).hour]
            lv = max(a30, a60); lvs = 1.0 if lv >= P["lvB"] else 0.5 if lv >= P["lvA"] else 0
            score = P["wp"]*pr + P["ww"]*ws + lvs
            mins = 20 if score >= P["hi"] else 30 if score >= P["mid"] else 40
            bits = []
            if lvs: bits.append(f"AQI {lv}")
            if w and ws >= 1: bits.append("wind from plant")
            if w and w[0] < CALM_MPH: bits.append("calm air")
            if pr >= 0.6: bits.append("spike-prone hour")
            tier = "high risk" if mins == 20 else "medium risk" if mins == 30 else "low risk"
            why = tier + (": " + ", ".join(bits) if bits else "") + f" (score {score:.2f})"
        st.update(a30=a30, t=now)
    jsave("pace_state.json", st)
    info = {"minutes": mins, "mode": m if m == "auto" else "fixed", "reason": why, "t": int(now)}
    jsave("pace.json", info)
    lines = (open(F("pace.log")).read().splitlines() if os.path.exists(F("pace.log")) else [])[-1999:]
    lines.append(datetime.datetime.fromtimestamp(now).strftime("%Y-%m-%d %H:%M") + f" | {mins} min | {why}")
    open(F("pace.log"), "w").write("\n".join(lines) + "\n")
    return mins
if __name__ == "__main__": print(choose(), jload("pace.json", {}))
