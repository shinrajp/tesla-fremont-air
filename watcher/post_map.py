# PurpleAir-style snapshot for group posts: map + open info card + 3-day graph for the key sensor.
# Usage: python3 post_map.py [--fetch] [--key INDEX] [--out NAME]
#   --out NAME  writes NAME.png / NAME.html / NAME.snapshot.json / NAME.graph.json instead of the live
#               post_map.* files (used for previews and corrected images; the watcher never passes it).
# The chart always runs up to the latest complete 10-minute reading (peaks.key_series tops the cached
# history up to now), and the peak label is the true maximum raw 10-minute AQI in the 3-day window.
import json, datetime, os, sys, subprocess, urllib.request, time
from watch import aqi, epa_aqi
import context, peaks
IDS = "322702,19373,22471,77725,80679,145924"
KEY = int(sys.argv[sys.argv.index("--key")+1]) if "--key" in sys.argv else 322702
D = os.path.dirname(os.path.abspath(__file__))
OUT = sys.argv[sys.argv.index("--out")+1] if "--out" in sys.argv else "post_map"
if os.path.basename(OUT) != OUT or not OUT.replace("_", "").replace("-", "").isalnum():
    raise SystemExit("--out must be a plain file stem")
SNAP = os.path.join(D, "snapshot.json" if OUT == "post_map" else OUT + ".snapshot.json")
GRAPH = os.path.join(D, "graph.json" if OUT == "post_map" else OUT + ".graph.json")
PNG = os.path.join(D, OUT + ".png"); HTML = os.path.join(D, OUT + ".html")
HIST_EPA = []   # [(t, epa_aqi)] parallel to the raw series, filled below
H = {"X-API-Key": os.environ.get("PURPLEAIR_API_KEY", "")}
def get(u, src="post_map"):
    import pa_api
    return pa_api.get(u, H, timeout=30, src=src)

def _cache_snapshot_and_graph():
    """Build snapshot.json / graph.json from the live watcher cache when it is fresh enough."""
    sh_p = os.path.join(D, "last_sensors.json")
    meta_p = os.path.join(D, "site_meta.json")
    data_p = os.path.join(D, "site", "data.json")
    hist_p = os.path.join(D, "site", "history.json")
    snap = None
    # Prefer the just-written last_sensors response (same scan as a group-post alert).
    if os.path.exists(sh_p):
        try:
            sh = json.load(open(sh_p))
            if sh.get("resp") and time.time() - sh.get("t", 0) < 2 * 3600:
                snap = sh["resp"]
                meta = json.load(open(meta_p)) if os.path.exists(meta_p) else {}
                f = list(snap.get("fields") or [])
                # attach name/lat/lon from the meta cache if the sensors call omitted them
                if "name" not in f and meta:
                    f = f + [k for k in ("name", "latitude", "longitude") if k not in f]
                    rows = []
                    for raw in snap.get("data") or []:
                        r = dict(zip(snap["fields"], raw))
                        m = meta.get(str(r.get("sensor_index")), {})
                        r.setdefault("name", m.get("name"))
                        r.setdefault("latitude", m.get("latitude"))
                        r.setdefault("longitude", m.get("longitude"))
                        rows.append([r.get(k) for k in f])
                    snap = dict(snap); snap["fields"] = f; snap["data"] = rows
        except Exception:
            snap = None
    if snap is None and os.path.exists(data_p):
        try:
            data = json.load(open(data_p))
            if time.time() - data.get("updated", 0) < 2 * 3600:
                f = ["sensor_index", "name", "latitude", "longitude",
                     "pm2.5_10minute", "pm2.5_30minute", "pm2.5_60minute",
                     "pm2.5_6hour", "pm2.5_24hour", "pm2.5_1week"]
                rows = []
                for s in data.get("sensors") or []:
                    if s.get("indoor"):
                        continue  # display-only indoor south-side sensors are not drawn on the group-post map
                    pm = s.get("pm") or {}
                    rows.append([s.get("id"), s.get("name"), s.get("lat"), s.get("lon"),
                                 pm.get("10minute"), pm.get("30minute"), pm.get("60minute"),
                                 pm.get("6hour"), pm.get("24hour"), pm.get("1week")])
                snap = {"fields": f, "data": rows}
        except Exception:
            snap = None
    graph_aqi = None
    try:
        rows = peaks.key_series(hours=72, max_age_min=12, src="post_map.tail") if KEY == peaks.KEY else []
        graph_aqi = [(r["t"], r["aqi"]) for r in rows]
        epa_pts = [(r["t"], r["epa"]) for r in rows if r["epa"] is not None]
    except Exception:
        graph_aqi, epa_pts = None, []
    if snap and graph_aqi and len(graph_aqi) >= 12:
        json.dump(snap, open(SNAP, "w"))
        # graph file: already-AQI values (flagged so we don't re-convert) + parallel EPA-corrected points
        json.dump({"data": graph_aqi, "epa": epa_pts, "unit": "aqi"}, open(GRAPH, "w"))
        return snap, graph_aqi
    return None, None

def _stale(p, mins=20):
    return (not os.path.exists(p)) or time.time() - os.path.getmtime(p) > mins * 60
# Rebuild unless both cached files exist and are fresh. (Previously a run without --fetch reused a
# graph.json of any age, so the chart could stop hours before "now".)
need = "--fetch" in sys.argv or _stale(SNAP) or _stale(GRAPH)
d, hist = (None, None)
if need:
    d, hist = _cache_snapshot_and_graph()
if need and (d is None or hist is None):
    d = get("https://api.purpleair.com/v1/sensors?fields=latitude,longitude,pm2.5_10minute,pm2.5_30minute,pm2.5_60minute,pm2.5_6hour,pm2.5_24hour,pm2.5_1week&show_only=" + IDS, src="post_map.sensors")
    json.dump(d, open(SNAP, "w"))
    h = get(f"https://api.purpleair.com/v1/sensors/{KEY}/history?fields=humidity,pm2.5_atm&average=10&start_timestamp={int(time.time())-3*86400}", src="post_map.history")
    _f = h.get("fields") or []
    _it, _ih, _ip = _f.index("time_stamp"), _f.index("humidity"), _f.index("pm2.5_atm")
    _rows = sorted((r[_it], r[_ip], r[_ih]) for r in h.get("data") or [] if r[_ip] is not None)
    hist = [(t_, aqi(v)) for t_, v, _ in _rows]
    HIST_EPA[:] = [(t_, epa_aqi(v, rh)) for t_, v, rh in _rows if rh is not None]
    json.dump({"data": hist, "epa": HIST_EPA, "unit": "aqi"}, open(GRAPH, "w"))
if d is None:
    d = json.load(open(SNAP))
g = json.load(open(GRAPH)) if os.path.exists(GRAPH) else {}
HIST_EPA[:] = [(t_, e_) for t_, e_ in (g.get("epa") or []) if e_ is not None]
if hist is None:
    if g.get("unit") == "aqi":
        hist = sorted((t, a) for t, a in g.get("data") or [] if a is not None)
    else:
        hist = sorted((t, aqi(v)) for t, v in g.get("data") or [] if v is not None)
f = d["fields"]; rows = [dict(zip(f, r)) for r in d["data"]]
STOPS = [(0,(0,228,0)),(50,(255,255,0)),(100,(255,126,0)),(150,(255,0,0)),(200,(143,63,151)),(300,(126,0,35))]
def color(a):
    for (a0,c0),(a1,c1) in zip(STOPS, STOPS[1:]):
        if a <= a1:
            t = max(0,(a-a0))/(a1-a0); return "rgb(%d,%d,%d)" % tuple(round(x+(y-x)*t) for x,y in zip(c0,c1))
    return "rgb(126,0,35)"
CAT = [(50,"#00e400","0-50: Air quality is satisfactory, and air pollution poses little or no risk."),
       (100,"#ffff00","51-100: Air quality is acceptable. However, there may be a risk for some people, particularly those who are unusually sensitive to air pollution."),
       (150,"#ff7e00","101-150: Members of sensitive groups, including children, may experience health effects. The general public is less likely to be affected."),
       (200,"#ff0000","151-200: Some members of the general public may experience health effects; sensitive groups may experience more serious effects."),
       (300,"#8f3f97","201-300: Health alert. The risk of health effects is increased for everyone."),
       (999,"#7e0023","301+: Health warning of emergency conditions.")]
cat = lambda a: next(c for c in CAT if a <= c[0])
S = []
for r in rows:
    a = {k: aqi(r["pm2.5_"+k]) for k in ["10minute","30minute","60minute","6hour","24hour","1week"]}
    S.append(dict(id=r["sensor_index"], name=r.get("name") or f"Sensor #{r['sensor_index']}", lat=r["latitude"], lon=r["longitude"], a=a["10minute"], c=color(a["10minute"]), dark=a["10minute"]>140, all=a))  # squares = raw 10-min avg (PurpleAir map default)
letters = context.letter_map(S)
for s in S:
    s["name"] = context.public_label(s, letters)
key = next(s for s in S if s["id"] == KEY)
now = key["all"]["10minute"]; kc = cat(now)
ts = datetime.datetime.now().strftime("%B %-d, %Y, %-I:%M %p PT")
krow = next((r for r in rows if r["sensor_index"] == KEY), {})
epa_now = epa_aqi(krow["pm2.5_10minute"], krow.get("humidity")) if krow.get("pm2.5_10minute") is not None and krow.get("humidity") is not None else None
epa_by_t = dict(HIST_EPA)
t_end_lab = datetime.datetime.fromtimestamp(hist[-1][0]).strftime("%a %-I:%M %p") if hist else "?"
# --- graph (SVG) ---
W, Hh, PL, PB = 1000, 230, 40, 26
ymax = max(150, max((a for _, a in hist), default=0) // 50 * 50 + 50)
t0, t1 = (hist[0][0], hist[-1][0]) if hist else (0, 1)
X = lambda t: PL + (t - t0) / max(1, t1 - t0) * (W - PL - 10)
Y = lambda a: 10 + (1 - min(a, ymax) / ymax) * (Hh - PB - 10)
bands = "".join(f"<rect x='{PL}' y='{Y(min(hi,ymax)):.1f}' width='{W-PL-10}' height='{Y(lo)-Y(min(hi,ymax)):.1f}' fill='{c}' fill-opacity='0.28'></rect>"
                for lo, hi, c in [(0,50,"#00e400"),(50,100,"#ffff00"),(100,150,"#ff7e00"),(150,200,"#ff0000"),(200,300,"#8f3f97")] if lo < ymax)
yt = "".join(f"<text x='{PL-6}' y='{Y(v)+5:.1f}' text-anchor='end' font-size='14'>{v}</text>" for v in range(0, ymax+1, 50))
days = sorted({datetime.datetime.fromtimestamp(t).replace(hour=0, minute=0, second=0) for t, _ in hist})
xt = "".join(f"<line x1='{X(dd.timestamp()):.1f}' x2='{X(dd.timestamp()):.1f}' y1='10' y2='{Hh-PB}' stroke='#999' stroke-dasharray='2 4'></line><text x='{X(dd.timestamp())+4:.1f}' y='{Hh-6}' font-size='14'>{dd.strftime('%a %b %-d')}</text>"
             for dd in days if t0 <= dd.timestamp() <= t1)
line = " ".join(f"{X(t):.1f},{Y(a):.1f}" for t, a in hist)
# True maximum of the plotted window (first one wins a tie). The label states raw first, EPA-corrected beside it.
pk = max(hist, key=lambda x: x[1]) if hist else (t0, 0)
pk_epa = epa_by_t.get(pk[0])
pk_txt = f"Peak {pk[1]} raw" + (f" (about {pk_epa} EPA-corrected)" if pk_epa is not None else "") + f", {datetime.datetime.fromtimestamp(pk[0]).strftime('%a %-I:%M %p')}"
_right = X(pk[0]) > W * 0.55
pkl = (f"<circle cx='{X(pk[0]):.1f}' cy='{Y(pk[1]):.1f}' r='5' fill='#1565c0'></circle>"
       f"<text x='{(X(pk[0])-10 if _right else X(pk[0])+10):.1f}' y='{max(Y(pk[1])+5, 22):.1f}' text-anchor='{'end' if _right else 'start'}' font-size='15' font-weight='700'>{pk_txt}</text>")
epa_line = " ".join(f"{X(t):.1f},{Y(a):.1f}" for t, a in HIST_EPA)
epa_poly = f"<polyline points='{epa_line}' fill='none' stroke='#14532d' stroke-width='2' stroke-dasharray='6 4'></polyline>" if len(HIST_EPA) > 2 else ""
_lx, _ly = PL + 14, 26
legend = (f"<rect x='{_lx-6}' y='{_ly-15}' width='{300 if epa_poly else 110}' height='24' rx='5' fill='#fff' fill-opacity='.85'></rect>"
          f"<line x1='{_lx}' x2='{_lx+30}' y1='{_ly-3}' y2='{_ly-3}' stroke='#3b6fd6' stroke-width='3'></line><text x='{_lx+36}' y='{_ly+2}' font-size='13'>raw AQI</text>"
          + (f"<line x1='{_lx+110}' x2='{_lx+140}' y1='{_ly-3}' y2='{_ly-3}' stroke='#14532d' stroke-width='3' stroke-dasharray='6 4'></line><text x='{_lx+146}' y='{_ly+2}' font-size='13'>EPA-corrected</text>" if epa_poly else ""))
svg = f"<svg width='{W}' height='{Hh}' xmlns='http://www.w3.org/2000/svg'>{bands}{yt}{xt}<polyline points='{line}' fill='none' stroke='#3b6fd6' stroke-width='2'></polyline>{epa_poly}{pkl}{legend}</svg>"
cells = "".join(f"<td style='background:{color(v)}'>{v}</td>" for v in [key['all'][k] for k in ["10minute","30minute","60minute","6hour","24hour","1week"]])
html = f"""<!doctype html><html><head><meta charset=utf-8>
<link rel=stylesheet href=https://unpkg.com/leaflet@1.9.4/dist/leaflet.css><script src=https://unpkg.com/leaflet@1.9.4/dist/leaflet.js></script>
<style>body{{margin:0;font-family:Helvetica,Arial,sans-serif}}#map{{width:1080px;height:1350px}}
.pa{{display:flex;align-items:center;justify-content:center;width:44px;height:44px;border-radius:9px;border:2px solid rgba(0,0,0,.55);font-weight:700;font-size:19px;box-shadow:0 2px 6px rgba(0,0,0,.35)}}
.pa.key{{width:56px;height:56px;font-size:24px;border:3px solid #1565c0}}
.place{{background:#fff;border:1px solid #888;border-radius:4px;padding:3px 7px;font-size:15px;font-weight:600}}.leaflet-tooltip.place:before{{display:none}}
#top{{position:absolute;top:0;left:0;right:0;z-index:1000;background:#fff;box-shadow:0 2px 8px rgba(0,0,0,.3);padding:12px 40px 8px}}
#top .bar{{background:linear-gradient(90deg,#7b2d8e,#b04fc2);color:#fff;margin:-12px -40px 10px;padding:12px 40px;font-size:24px;font-weight:700}}
#top .h{{text-align:center;font-size:22px}}#top .s{{text-align:center;color:#555;font-size:15px;margin-bottom:4px}}
#card{{position:absolute;right:30px;bottom:110px;z-index:1000;width:430px;background:#fff;color:#000;border-radius:10px;overflow:hidden;box-shadow:0 3px 12px rgba(0,0,0,.4);font-size:16px}}#card .hero{{background:{kc[1]};color:{'#fff' if now>150 else '#000'};padding:14px 18px}}#card .rest{{padding:8px 18px 14px}}#card .epa{{display:flex;align-items:center;gap:12px}}#card .epa b{{font-size:34px}}
#card .row{{display:flex;align-items:center}}#card .lab{{font-weight:700;font-size:18px;line-height:1.3;flex:1}}#card .num{{font-size:84px;font-weight:800;line-height:1}}
#card table{{width:100%;border-collapse:collapse;margin-top:10px;text-align:center;font-size:15px;color:#000}}#card th{{font-weight:400;background:rgba(255,255,255,.6);padding:4px 2px}}#card td{{padding:5px 2px;font-weight:600}}
#leg{{position:absolute;bottom:20px;left:30px;right:30px;z-index:1000;background:rgba(255,255,255,.96);border-radius:10px;padding:8px 14px;box-shadow:0 2px 8px rgba(0,0,0,.3);font-size:13px}}
#lb{{height:12px;border-radius:6px;background:linear-gradient(90deg,#00e400 0%,#ffff00 20%,#ff7e00 40%,#ff0000 60%,#8f3f97 80%,#7e0023 100%);margin:4px 0 2px}}
#ticks{{display:flex;justify-content:space-between}}</style></head><body><div id=map></div>
<div id=top><div class=bar>Air near Tesla Fremont facility</div><div class=h>PM2.5 AQI, 10-minute average (raw PurpleAir readings), last 3 days through {t_end_lab}</div><div class=s>{key['name']}, next to Lila Bringhurst Elementary &amp; Innovation. Peak = highest 10-minute reading in this window.</div>{svg}</div>
<div id=card><div class=hero><div style="font-size:14px">On {ts}</div><div class=row><div class=lab>Raw AQI, 10-min avg, is now</div><div class=num>{now}</div></div>
<div style="margin-top:6px;line-height:1.35">{kc[2]}</div></div>
<div class=rest><div class=epa><b>{epa_now if epa_now is not None else '–'}</b><span>EPA-corrected, 10-min avg (humidity-adjusted estimate)</span></div>
<div style="margin-top:6px;font-size:13px;color:#374151">Raw = sensor reading as shown on PurpleAir&rsquo;s map. EPA-corrected = humidity-adjusted estimate (AirNow-style).</div>
<div style="margin-top:8px;font-weight:700">Sensor: {key['name']}</div>
<table><tr><th>10 Min</th><th>30 Min</th><th>1 hr</th><th>6 hr</th><th>1 Day</th><th>Week</th></tr><tr>{cells}</tr></table></div></div>
<div id=leg><b>Map squares: Raw AQI, 10-min avg (same as PurpleAir map default)</b><div id=lb></div><div id=ticks><span>0</span><span>50</span><span>100</span><span>150</span><span>200</span><span>300+</span></div>
<div style="margin-top:3px;color:#555">Source: PurpleAir.com public sensors, raw readings. Shared by Concerned Lila Bringhurst Elementary parents and neighbors.</div></div>
<script>var m=L.map('map',{{zoomControl:false}});L.tileLayer('https://{{s}}.tile.openstreetmap.org/{{z}}/{{x}}/{{y}}.png',{{attribution:'© OpenStreetMap'}}).addTo(m);
m.setView([37.4838,-121.9300],14);
function place(ll,t,dir,off){{L.circleMarker(ll,{{radius:6,color:'#333',weight:2,fillColor:'#fff',fillOpacity:1}}).addTo(m).bindTooltip(t,{{permanent:true,direction:dir,offset:off,className:'place'}});}}
place([37.4936,-121.9446],'Tesla Fremont facility','bottom',[0,8]);place([37.50026,-121.94524],'Lila Bringhurst Elementary','left',[-10,0]);place([37.50124,-121.94300],'Innovation','top',[0,-10]);
var S={json.dumps([{k:s[k] for k in ['id','lat','lon','a','c','dark']} for s in S])};
S.forEach(function(s){{var k=s.id=={KEY};var z=k?56:44;L.marker([s.lat,s.lon],{{icon:L.divIcon({{className:'',iconSize:[z,z],iconAnchor:[z/2,z/2],html:'<div class="pa'+(k?' key':'')+'" style="background:'+s.c+';color:'+(s.dark?'#fff':'#000')+'">'+s.a+'</div>'}})}}).addTo(m);}});</script></body></html>"""
open(HTML, "w").write(html)
subprocess.run(["google-chrome","--headless=new","--no-sandbox","--hide-scrollbars","--screenshot="+PNG,
  "--window-size=1080,1350","--virtual-time-budget=10000","file://"+HTML], capture_output=True)
print("ok", OUT, key["name"], key["all"], "peak", pk, "epa", pk_epa, "through", t_end_lab)
