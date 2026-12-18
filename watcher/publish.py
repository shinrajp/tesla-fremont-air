#!/usr/bin/env python3
"""Builds site/data.json (every call) and site/history.json (at most hourly) for the live
dashboard, then commits+pushes data and any changed static page files to GitHub Pages.
Called from watch.py.

Also appends the school-area 10-minute series onto history_hourly.json and
history_daily.json (never trimmed) so the chart range buttons have long-range
data without extra PurpleAir API calls.
"""
import os, json, time, datetime, subprocess, urllib.request
from watch import aqi, ids, interval, SHARED, epa_aqi, FIELDS
import context, news, evidence
D = os.path.dirname(os.path.abspath(__file__)); SITE = os.path.join(D, "site")
IDS = ids(); KEY = 322702
SCHOOL = (37.50026, -121.94524)
H = {"X-API-Key": os.environ.get("PURPLEAIR_API_KEY", "")}
def get(u, src="publish"):
    import pa_api
    return pa_api.get(u, H, timeout=30, src=src)
WIN = ["10minute", "30minute", "60minute", "6hour", "24hour", "1week"]
PAGE_FILES = ["data.json", "history.json", "history_hourly.json", "history_daily.json", "index.html", "og.png", "README.md", "news.json", "daily_spikes.json", "longterm.js", "i18n.js"]
HIST_HOURS = 168  # 7-day evidence chart
def km(a, b):
    import math
    dy = (a[0]-b[0])*111.2; dx = (a[1]-b[1])*111.2*math.cos(math.radians(a[0])); return round((dx*dx+dy*dy)**.5, 2)
META = os.path.join(D, "site_meta.json")  # cached name/lat/lon so each 20-min call pays only for PM fields
def meta():
    if os.path.exists(META):
        m = json.load(open(META))
        if all(str(i) in m for i in IDS): return m
    d = get("https://api.purpleair.com/v1/sensors?fields=latitude,longitude&show_only=" + ",".join(map(str, IDS)), src="publish.meta")
    m = {}
    for x in d["data"]:
        rec = dict(zip(d["fields"], x))
        sid = str(rec["sensor_index"])
        rec["name"] = "School-area sensor" if sid == str(KEY) else f"Sensor #{sid}"
        m[sid] = rec
    json.dump(m, open(META, "w")); return m
def _pace():
    try: return json.load(open(os.path.join(D, "pace.json")))
    except Exception: return {}

def _burst_public_name(raw):
    """Neutral label for a bursts.csv name; never publish a device or owner name."""
    import context
    s = str(raw or "")
    if s.lower() in ("school-area", "school-area sensor") or s == "322702":
        return context.public_label({"id": 322702, "key": True})
    # try to extract a sensor index
    import re
    m = re.search(r"(\d{4,})", s)
    if m:
        return context.public_label({"id": int(m.group(1)), "key": int(m.group(1)) == 322702})
    return context.public_label({"id": None, "key": False}) if False else ("Comparison sensor" if s else "Sensor")

def recent_bursts(n=20):
    """Recent short-burst flags for the live page. Missing file -> empty list."""
    p = os.path.join(D, "bursts.csv")
    if not os.path.exists(p): return []
    out = []
    for line in open(p):
        line = line.strip()
        if not line or line.startswith("time_pt"): continue
        parts = line.split(",")
        if len(parts) < 6: continue
        try:
            raw_name = parts[1]
            out.append({"time_pt": parts[0], "sensor": _burst_public_name(raw_name), "aqi_10min": int(parts[2]),
                        "aqi_60min": int(parts[3]), "others_median_10min": float(parts[4]) if "." in parts[4] else int(parts[4]),
                        "localized": parts[5]})
        except ValueError:
            continue
    return out[-n:]

def recent_jumps(n=20):
    """Recent sharp-jump flags (30-min vs 6-hr) for the live page. Missing file -> empty list."""
    path = os.path.join(D, "jumps.csv")
    if not os.path.exists(path): return []
    out = []
    for line in open(path):
        line = line.strip()
        if not line or line.startswith("time_pt"): continue
        parts = line.split(",")
        if len(parts) < 4: continue
        try:
            epa = None
            if len(parts) >= 5 and parts[4] not in ("", "None"):
                epa = int(parts[4]) if parts[4].isdigit() else int(float(parts[4]))
            out.append({"time_pt": parts[0], "sensor": _burst_public_name(parts[1]),
                        "aqi_30min": int(parts[2]), "aqi_6hr": int(parts[3]),
                        "epa_30min": epa})
        except ValueError:
            continue
    return out[-n:]
_LAST_WIND = []
def _wind_bundle():
    """Current wind, 7-day series, and append to the on-disk wind log."""
    global _LAST_WIND
    try:
        series = context.fetch_wind_series(7)
    except Exception:
        series = []
    _LAST_WIND = series
    cur = context.current_wind(series)
    try:
        context.append_wind_log(cur)
    except Exception:
        pass
    status = context.wind_status(cur)
    slim = [[r["t"], r["mph"], r["from_deg"], r["toward_school"]] for r in series if r["t"] >= time.time() - 7*86400]
    return status, slim
def build_data():
    m = meta()
    sh = json.load(open(SHARED)) if os.path.exists(SHARED) else None
    fields = FIELDS
    reuse = 20 * 60
    try:
        reuse = max(10 * 60, int(_pace().get("minutes") or interval()) * 60 - 90)
    except Exception:
        pass
    if sh and sh.get("resp") and time.time() - sh["t"] < reuse:
        d = sh["resp"]  # reuse watch.py's call: no extra points
    else:
        d = get("https://api.purpleair.com/v1/sensors?fields=" + fields + "&location_type=0&max_age=3600&show_only=" + ",".join(map(str, IDS)), src="publish.sensors")
    f = d["fields"]; out = []
    wind, wind_series = _wind_bundle()
    cur = {"from_deg": wind.get("from_deg"), "calm": wind.get("calm", True)} if wind.get("available") else None
    for r in (dict(zip(f, x)) for x in d["data"]):
        r.update({k: v for k, v in m.get(str(r["sensor_index"]), {}).items() if k != "sensor_index"})
        rh = r.get("humidity")
        a = {w: (aqi(r["pm2.5_"+w]) if r.get("pm2.5_"+w) is not None else None) for w in WIN}
        ae = {w: epa_aqi(r.get("pm2.5_"+w), rh) for w in WIN}
        pm = {w: r.get("pm2.5_"+w) for w in WIN}
        geo = context.place_info(r["latitude"], r["longitude"]) if r.get("latitude") is not None else {}
        row = dict(id=r["sensor_index"], name=r["name"], lat=r["latitude"], lon=r["longitude"], key=r["sensor_index"] == KEY,
                   km_school=km((r["latitude"], r["longitude"]), SCHOOL), aqi=a, aqi_epa=ae, pm=pm, humidity=rh, **geo)
        row["name"] = context.public_label(row)
        if cur and cur.get("from_deg") is not None:
            row["wind_position"] = context.sensor_wind_position(row, cur)
        out.append(row)
    out.extend(_indoor_rows(cur))
    letters = context.letter_map(out)
    for row in out:
        if row.get("indoor"):
            row["group"] = "south"
            row["letter"] = context.SOUTH_INDOOR_LETTERS.get(int(row["id"]), "")
            row["default_on"] = False
        else:
            row["group"] = context.sensor_group(row["id"], row.get("lat"), row.get("lon"))
            row["letter"] = letters.get(int(row["id"]), "") if row.get("id") is not None else ""
        row["name"] = context.public_label(row, letters)
    try:
        news_block = news.refresh()
    except Exception as e:
        news_block = {"updated": int(time.time()), "items": [], "error": "News list could not be refreshed."}
    try:
        json.dump(news_block, open(os.path.join(SITE, "news.json"), "w"), separators=(",", ":"))
    except Exception:
        pass
    try:
        regulatory = context.check_regulatory_links()
    except Exception:
        regulatory = context.REGULATORY
    return dict(updated=int(d.get("data_time_stamp") or time.time()),
                updated_pt=datetime.datetime.fromtimestamp(d.get("data_time_stamp") or time.time()).strftime("%a %b %-d, %-I:%M %p PT"),
                interval_minutes=_pace().get("minutes", interval()), pace=_pace(), sensors=out,
                bursts=recent_bursts(),
                jumps=recent_jumps(),
                who={"pm25_24hr": 15, "pm25_annual": 5, "label": "WHO 2021 guideline: 15 µg/m³ 24-hr, 5 µg/m³ annual"},
                places=context.places(), wind=wind, wind_series=wind_series,
                pattern=context.pattern_status(out), news=news_block, regulatory=regulatory,
                groups={
                    "school": [KEY],
                    "north_east": list(context.NORTH_EAST_IDS),
                    "south": list(context.SOUTH_INDOOR_IDS),
                    "south_indoor": True,
                    "south_empty": False,
                })
def _indoor_rows(cur=None):
    """Display-only indoor south-side sensors, from the cache watch.py fills with its batched call
    (no extra PurpleAir points). Marked indoor=True / default_on=False. The page filter can show
    them, but the nearby median, alerts, group-post tier and complaints never use them.
    pm2.5_Xminute averages are CF=1 for indoor-registered sensors, the same as PurpleAir's map."""
    p = os.path.join(D, "south_indoor_cache.json")
    try:
        c = json.load(open(p))
    except Exception:
        return []
    f = c.get("fields") or []
    out = []
    for x in c.get("data") or []:
        r = dict(zip(f, x))
        try:
            sid = int(r["sensor_index"])
        except (KeyError, TypeError, ValueError):
            continue
        if sid not in context.SOUTH_INDOOR_IDS:
            continue
        lat, lon = context.SOUTH_INDOOR[sid]
        rh = r.get("humidity")
        a = {w: (aqi(r["pm2.5_"+w]) if r.get("pm2.5_"+w) is not None else None) for w in WIN}
        ae = {w: epa_aqi(r.get("pm2.5_"+w), rh) for w in WIN}
        pm = {w: r.get("pm2.5_"+w) for w in WIN}
        geo = context.place_info(lat, lon)
        row = dict(id=sid, name="", lat=lat, lon=lon, key=False, indoor=True, default_on=False,
                   km_school=km((lat, lon), SCHOOL), aqi=a, aqi_epa=ae, pm=pm, humidity=rh,
                   pm_field="cf_1", **geo)
        if c.get("t"):
            row["reading_t"] = int(c["t"])
        if cur and cur.get("from_deg") is not None:
            row["wind_position"] = context.sensor_wind_position(row, cur)
        out.append(row)
    order = {sid: n for n, sid in enumerate(context.SOUTH_INDOOR_IDS)}
    out.sort(key=lambda r: order.get(int(r["id"]), 99))
    return out
INDOOR_HIST_STEP = 3600  # one point per clock hour (the 60-minute average at the first full scan of the hour)
def _update_indoor_history(old_doc):
    """Display-only hourly series for the indoor south-side sensors, built from the cache that
    watch.py fills with its batched sensors call. Costs no extra PurpleAir points.
    Stored under history.json["indoor_series"] (NOT "series"), so the evidence/others-median code,
    which reads history["series"], never sees these indoor readings."""
    out = {}
    old = (old_doc or {}).get("indoor_series") or {}
    now = int(time.time()); cut = now - HIST_HOURS * 3600
    for sid in context.SOUTH_INDOOR_IDS:
        out[str(sid)] = [p for p in (old.get(str(sid)) or []) if p and p[0] >= cut]
    try:
        c = json.load(open(os.path.join(D, "south_indoor_cache.json")))
    except Exception:
        return out
    t = int(c.get("data_time_stamp") or c.get("t") or 0)
    if not t:
        return out
    hour = t - (t % INDOOR_HIST_STEP)
    f = c.get("fields") or []
    for x in c.get("data") or []:
        r = dict(zip(f, x))
        try:
            sid = str(int(r["sensor_index"]))
        except (KeyError, TypeError, ValueError):
            continue
        if sid not in out or r.get("pm2.5_60minute") is None:
            continue
        ser = out[sid]
        if any(p[0] == hour for p in ser):
            continue  # first full scan of the hour wins
        ser.append([hour, aqi(r["pm2.5_60minute"])])
        out[sid] = sorted(ser)
    return out
def _gap_ranges(points, cut, now, step):
    """Time ranges in [cut, now] not already covered by points, in chunks of ~3 days."""
    times = sorted(p[0] for p in points)
    cursor = cut
    raw = []
    for t in times:
        if t - cursor >= step * 2:
            raw.append((cursor, t - 1))
        cursor = max(cursor, t + 1)
    if now - cursor >= step:
        raw.append((cursor, now))
    # split long ranges so a single history call does not get huge
    out = []
    for a, b in raw:
        x = a
        while x < b:
            y = min(b, x + 3 * 86400)
            out.append((x, y))
            x = y + 1
    return out
def _parse_history(doc):
    """Return (series points [t, aqi], env {t: {humidity, pm}}). Handles 1- or N-field rows."""
    fields = doc.get("fields") or []
    series, env = [], {}
    for row in doc.get("data") or []:
        if not row:
            continue
        if fields and (fields[0] in ("time_stamp", "timestamp") or "time_stamp" in fields or "timestamp" in fields):
            rec = dict(zip(fields, row))
            t = rec.get("time_stamp") or rec.get("timestamp")
            if t is None and fields[0] not in ("time_stamp", "timestamp"):
                t = row[0]
        else:
            t = row[0]
            rec = dict(zip(fields, row[1:])) if fields else {"pm2.5_atm": row[1] if len(row) > 1 else None}
        if t is None:
            continue
        try:
            t = int(t)
        except (TypeError, ValueError):
            continue
        pm = rec.get("pm2.5_atm")
        if pm is None and len(row) >= 2 and not fields:
            pm = row[1]
        rh = rec.get("humidity")
        if pm is not None:
            series.append([t, aqi(pm)])
        if pm is not None or rh is not None:
            env[t] = {"humidity": rh, "pm": pm}
    return series, env
def _merge_key_env(env):
    """Write humidity/pm history into key_env.json so evidence.py can skip a second API pull."""
    if not env:
        return
    path = os.path.join(D, "key_env.json")
    cache = {}
    if os.path.exists(path):
        try:
            cache = {int(k): v for k, v in json.load(open(path)).items()}
        except Exception:
            cache = {}
    cache.update(env)
    cut = int(time.time()) - (HIST_HOURS + 2) * 3600
    cache = {t: v for t, v in cache.items() if t >= cut}
    tmp = path + ".tmp"
    json.dump({str(t): v for t, v in cache.items()}, open(tmp, "w"))
    os.replace(tmp, path)
def build_history(old):
    """7-day incremental history, filling gaps only. The key sensor also pulls humidity
    so evidence.py does not need a second history call. Comparison sensors are
    refreshed at most every 3 hours (their series is already 60-minute averages)."""
    now = int(time.time()); cut = now - HIST_HOURS*3600; h = {}
    env_all = {}
    for i in IDS:
        avg = 10 if i == KEY else 60
        fields = "pm2.5_atm,humidity" if i == KEY else "pm2.5_atm"
        s = [p for p in old.get(str(i), []) if p[0] >= cut]
        seen = {p[0] for p in s}
        ranges = _gap_ranges(s, cut, now, avg*60)
        if i != KEY and s:
            # skip a short tail on comparison sensors; keep real holes and long tails
            ranges = [(a, b) for a, b in ranges if not (a >= s[-1][0] and now - a < 3*3600)]
        src = "publish.history.key" if i == KEY else "publish.history"
        for start, end in ranges:
            try:
                x = get(f"https://api.purpleair.com/v1/sensors/{i}/history?fields={fields}&average={avg}&start_timestamp={int(start)}&end_timestamp={int(end)}", src=src)
                pts, env = _parse_history(x)
                s += [p for p in pts if p[1] is not None and p[0] not in seen]
                seen = {p[0] for p in s}
                if i == KEY:  # comparison sensors' 60-min rows must never overwrite the key sensor's humidity/PM rows
                    env_all.update(env)
            except Exception:
                continue
        h[str(i)] = sorted(s)
    if env_all:
        _merge_key_env(env_all)
    return dict(updated=now, series=h)
def _history_covers_week(hp):
    try:
        ser = json.load(open(hp))["series"].get(str(KEY), [])
        return len(ser) >= 2 and ser[-1][0] - ser[0][0] >= 6*86400
    except Exception:
        return False
def git(*a, timeout=120):
    env = os.environ.copy()
    env.setdefault("GIT_EDITOR", "true")
    env.setdefault("GIT_TERMINAL_PROMPT", "0")
    return subprocess.run(["git", *a], cwd=SITE, capture_output=True, text=True, timeout=timeout, env=env)
def _page_paths():
    names = [n for n in PAGE_FILES if os.path.exists(os.path.join(SITE, n))]
    lt = os.path.join(SITE, "longterm")
    if os.path.isdir(lt):
        for fn in sorted(os.listdir(lt)):
            if fn.endswith(".json"):
                names.append(os.path.join("longterm", fn))
    return names
DATA_FILES = ("data.json", "history.json", "history_hourly.json", "history_daily.json", "daily_spikes.json", "news.json")
PUBLISH_LOG = os.path.join(D, "publish.log")
def _is_data_path(path):
    n = (path or "").replace("\\", "/").lstrip("./")
    if n in DATA_FILES:
        return True
    return n.startswith("longterm/") and n.endswith(".json") and ".." not in n
def _plog(msg):
    line = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S PT ") + str(msg).rstrip() + "\n"
    try:
        with open(PUBLISH_LOG, "a") as fh:
            fh.write(line)
    except Exception:
        pass
def _data_paths():
    names = [n for n in DATA_FILES if os.path.exists(os.path.join(SITE, n))]
    lt = os.path.join(SITE, "longterm")
    if os.path.isdir(lt):
        for fn in sorted(os.listdir(lt)):
            if fn.endswith(".json") and ".." not in fn:
                names.append(os.path.join("longterm", fn))
    return names
def _snapshot_data():
    snap = {}
    for n in _data_paths():
        try:
            snap[n] = open(os.path.join(SITE, n), "rb").read()
        except Exception:
            pass
    return snap
def _restore_data(snap):
    for n, blob in (snap or {}).items():
        dest = os.path.join(SITE, n)
        d = os.path.dirname(dest)
        if d:
            os.makedirs(d, exist_ok=True)
        open(dest, "wb").write(blob)
def _unpushed_files():
    r = git("diff", "--name-only", "origin/main...HEAD")  # only files changed on our side of the merge-base
    return [n.strip() for n in (r.stdout or "").splitlines() if n.strip()]
def _ncommits(a, b):
    r = git("rev-list", "--count", f"{a}..{b}")
    try:
        return int((r.stdout or "0").strip() or "0")
    except Exception:
        return 0
def _rejected(err):
    e = (err or "").lower()
    return any(s in e for s in (
        "non-fast-forward", "fetch first", "[rejected]",
        "failed to push", "the remote contains work", "updates were rejected",
    ))
def _fetch_origin():
    last_err = ""
    for attempt in (1, 2):
        try:
            r = git("fetch", "origin", "main", timeout=180)
        except subprocess.TimeoutExpired:
            last_err = "timed out after 180 seconds"
            _plog(f"fetch origin/main failed (attempt {attempt}/2): {last_err}")
            if attempt == 1:
                time.sleep(3)
                continue
            raise RuntimeError("fetch failed: " + last_err)
        if r.returncode == 0:
            if attempt > 1:
                _plog("fetch origin/main succeeded on retry")
            return
        last_err = (r.stderr or r.stdout or "")[-400:]
        _plog(f"fetch origin/main failed (attempt {attempt}/2): {last_err}")
        if attempt == 1:
            time.sleep(3)
    raise RuntimeError("fetch failed: " + last_err)
def _unstage_non_data():
    r = git("diff", "--cached", "--name-only")
    bad = [n.strip() for n in (r.stdout or "").splitlines() if n.strip() and not _is_data_path(n.strip())]
    if bad:
        git("restore", "--staged", "--", *bad)
        _plog("unstaged non-data files (left worktree intact): " + ", ".join(bad))
def _conflicted_files():
    r = git("diff", "--name-only", "--diff-filter=U")
    return [n.strip() for n in (r.stdout or "").splitlines() if n.strip()]
def _dirty_non_data():
    names = []
    for ln in (git("status", "--porcelain").stdout or "").splitlines():
        if not ln or ln.startswith("??"):
            continue
        path = ln[3:].split(" -> ")[-1].strip()
        if path and not _is_data_path(path):
            names.append(path)
    return names
def _temporarily_reset_data_to_head():
    """Point only tracked data files at HEAD so merge/rebase can proceed.

    Other worktree files are not touched. Caller must hold a snapshot and
    restore the newer local data bytes afterwards.
    """
    r = git("ls-files", "--", *DATA_FILES, "longterm")
    tracked = [n.strip() for n in (r.stdout or "").splitlines() if n.strip() and _is_data_path(n.strip())]
    if not tracked:
        return
    c = git("checkout", "HEAD", "--", *tracked)
    if c.returncode:
        err = "failed to temporarily restore HEAD data files: " + ((c.stderr or c.stdout or "")[-400:])
        _plog(err)
        raise RuntimeError(err)
    _plog("temporarily set data files to HEAD for rebase/merge; will restore newer local copies after")
def _rebase_onto_origin():
    """Rebase local data-only commits onto origin/main. Prefer local data on conflict."""
    r = git("rebase", "origin/main")
    if r.returncode == 0:
        return
    err = (r.stderr or r.stdout or "")[-400:]
    dirty = _dirty_non_data()
    blocked = any(s in (err or "").lower() for s in (
        "unstaged changes", "local changes", "outstanding uncommitted",
        "working tree", "uncommitted changes",
    ))
    if dirty and blocked:
        _plog("rebase blocked by non-data worktree changes (" + ", ".join(dirty)
              + "); retrying with --autostash (will not add those files)")
        git("rebase", "--abort")
        r = git("rebase", "--autostash", "origin/main")
        if r.returncode == 0:
            return
        err = (r.stderr or r.stdout or "")[-400:]
    conflicts = _conflicted_files()
    data_c = [n for n in conflicts if _is_data_path(n)]
    other_c = [n for n in conflicts if not _is_data_path(n)]
    if other_c:
        git("rebase", "--abort")
        err2 = ("rebase conflict in non-data files (left untouched, aborted): "
                + ", ".join(other_c) + "; output: " + err)
        _plog(err2)
        raise RuntimeError(err2)
    if data_c:
        _plog("rebase conflict in data files, keeping local (newer) copies: " + ", ".join(data_c))
        return "data-conflict:" + ",".join(data_c)
    git("rebase", "--abort")
    err2 = "rebase onto origin/main failed: " + err
    _plog(err2)
    raise RuntimeError(err2)
def _reconcile_origin(msg):
    """If behind origin/main, rebase/ff without discarding other worktree files.

    Data-file conflicts keep the local (newer) snapshot. Never reset --hard,
    never git add -A, never checkout the whole tree.
    """
    names = _unpushed_files()
    bad = [n for n in names if not _is_data_path(n)]
    ahead = _ncommits("origin/main", "HEAD")
    behind = _ncommits("HEAD", "origin/main")
    if ahead and bad:
        err = ("refusing auto-rebase; local unpushed commits touched non-data files: "
               + ", ".join(bad) + ". Commit or move those changes before publishing data.")
        _plog(err)
        raise RuntimeError(err)
    snap = _snapshot_data()
    _plog(f"reconciling with origin/main (ahead {ahead}, behind {behind})")
    if behind == 0:
        _restore_data(snap)
        return
    try:
        _temporarily_reset_data_to_head()
        if ahead == 0:
            m = git("merge", "--ff-only", "origin/main")
            if m.returncode:
                err = "ff-only merge failed: " + ((m.stderr or m.stdout or "")[-400:])
                _plog(err)
                raise RuntimeError(err)
            _plog("fast-forwarded to origin/main")
        else:
            result = _rebase_onto_origin()
            if isinstance(result, str) and result.startswith("data-conflict:"):
                data_c = result.split(":", 1)[1].split(",")
                _restore_data({k: snap[k] for k in snap if k in data_c})
                git("add", "--", *data_c)
                r2 = git("rebase", "--continue")
                if r2.returncode:
                    git("rebase", "--abort")
                    err2 = "rebase --continue failed after keeping local data: " + ((r2.stderr or r2.stdout or "")[-400:])
                    _plog(err2)
                    raise RuntimeError(err2)
            _plog("rebased data-only commits onto origin/main")
    finally:
        _restore_data(snap)
        _unstage_non_data()
def _commit_data(msg):
    existing = _data_paths()
    if not existing:
        _plog("skip commit: no data files present")
        return False
    _unstage_non_data()
    git("add", "--", *existing)
    _unstage_non_data()
    if git("diff", "--cached", "--quiet").returncode:
        c = git("commit", "-q", "-m", msg)
        if c.returncode:
            msg_e = "commit failed: " + ((c.stderr or c.stdout or "")[-400:])
            _plog(msg_e)
            raise RuntimeError(msg_e)
        _plog("committed " + msg)
        return True
    _plog("no data-file changes to commit")
    return False
def _push_listed(msg):
    if not os.path.isdir(os.path.join(SITE, ".git")):
        _plog("skip push: not a git repo")
        return
    if not _data_paths():
        _plog("skip push: no data files")
        return
    try:
        _fetch_origin()
        if _ncommits("HEAD", "origin/main"):
            _reconcile_origin(msg)
    except Exception as e:
        _plog("pre-push reconcile error: " + str(e))
        raise
    _commit_data(msg)
    p = git("push", "origin", "HEAD:main")
    if p.returncode == 0:
        _plog("pushed ok: " + msg)
        return
    err = (p.stderr or p.stdout or "").strip()
    _plog("push failed: " + err[-800:])
    if not _rejected(err):
        raise RuntimeError("push failed: " + err[-300:])
    try:
        _fetch_origin()
        _reconcile_origin(msg)
        _commit_data(msg)
    except Exception as e:
        _plog("post-push-reject reconcile error: " + str(e))
        raise
    p2 = git("push", "origin", "HEAD:main")
    if p2.returncode:
        err2 = (p2.stderr or p2.stdout or "").strip()
        _plog("push failed after reconcile: " + err2[-800:])
        raise RuntimeError("push failed after reconcile: " + err2[-300:])
    _plog("pushed ok after reconcile: " + msg)
def _attach_evidence(hist):
    """Enrich history.json with 10-min evidence points and daily spike highlights."""
    try:
        series = _LAST_WIND or context.fetch_wind_series(7)
    except Exception:
        series = _LAST_WIND or []
    hist["evidence"] = evidence.build(hist, series)
    # Backward-compatible EPA-corrected series for the school sensor: parallel to series["322702"]
    # ([t, raw AQI] pairs are unchanged). Display only; alerts/thresholds stay on raw AQI.
    hist["epa"] = {str(KEY): [[p["t"], p["epa"]] for p in hist["evidence"]["points"] if p.get("epa") is not None]}
    return hist

def main():
    data = build_data()
    json.dump(data, open(os.path.join(SITE, "data.json"), "w"), separators=(",", ":"))
    hp = os.path.join(SITE, "history.json")
    old_doc = json.load(open(hp)) if os.path.exists(hp) else {}
    old = old_doc.get("series") or {}
    # Rebuild evidence from the cached series even when history is fresh.
    # A missing evidence block must not trigger a new PurpleAir history pull.
    # Staleness is the time history was last REBUILT from the API ("updated"), not the file mtime:
    # every publish rewrites history.json (evidence refresh), so mtime stayed fresh and the 10-min
    # series was not topped up for hours while bursts were running 10-20 minutes apart.
    last_built = old_doc.get("updated") or 0
    stale = (not os.path.exists(hp) or time.time() - last_built > 55*60
             or not _history_covers_week(hp))
    if stale:
        hist = build_history(old)
    else:
        hist = {"updated": old_doc.get("updated") or int(time.time()), "series": old}
    _attach_evidence(hist)
    try:
        hist["indoor_series"] = _update_indoor_history(old_doc)
    except Exception as e:
        _plog("south indoor history failed: " + type(e).__name__ + ": " + str(e)[:200])
        if old_doc.get("indoor_series"):
            hist["indoor_series"] = old_doc["indoor_series"]
    json.dump(hist, open(hp, "w"), separators=(",", ":"))
    try:
        import chart_history
        chart_history.update_from_history(hist)
    except Exception as e:
        try:
            open(os.path.join(D, "chart_history.log"), "a").write(
                time.strftime("%Y-%m-%d %H:%M ") + type(e).__name__ + ": " + str(e)[:200] + "\n")
        except Exception:
            pass
    if os.environ.get("SKIP_LONG_HISTORY") != "1":
        try:
            import long_history
            long_history.run(full_fetch=False)
        except Exception as e:
            try:
                open(os.path.join(D, "long_history.log"), "a").write(time.strftime("%Y-%m-%d %H:%M ") + type(e).__name__ + "\n")
            except Exception:
                pass
    _push_listed("data " + data["updated_pt"])
def mark_paused():
    """Flag the page as paused without any PurpleAir call."""
    dp = os.path.join(SITE, "data.json"); data = json.load(open(dp))
    data["pace"] = {"mode": "paused", "since_pt": datetime.datetime.now().strftime("%a %b %-d, %-I:%M %p PT")}
    json.dump(data, open(dp, "w"), separators=(",", ":"))
    _push_listed("paused")
if __name__ == "__main__":
    import sys
    mark_paused() if "--paused" in sys.argv else main()
