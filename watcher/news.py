#!/usr/bin/env python3
"""Daily Google News RSS refresh for the live page.

Rules: no fabricated stories; only RSS items that pass a relevance filter and
whose final article URL returns HTTP 200. Google News article links often serve
an app shell (also 200), so we resolve a publisher URL (from a previous Chrome
pass, a cache, or a fresh headless resolve) and check that publisher URL.
"""
import os, json, time, re, datetime, urllib.request, urllib.parse, xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from datetime import timezone
from zoneinfo import ZoneInfo

D = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(D, "news_cache.json")
MAX_AGE = 20 * 3600  # refresh about once a day
MAX_ITEMS = 12
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36"}

QUERIES = [
    'Tesla Fremont (air OR pollution OR emissions OR "air quality" OR BAAQMD OR "Bay Area Air" OR furnace OR "toxic air" OR permit OR school)',
    '"Tesla Fremont" (pollution OR emissions OR "air quality" OR BAAQMD OR school)',
    '"Lila Bringhurst" (Tesla OR air OR pollution OR emissions)',
    'BAAQMD Tesla Fremont (permit OR furnace OR emissions OR school)',
]
INCLUDE_RE = re.compile(r"fremont|lila bringhurst|baaqmd|bay area air", re.I)
AIR_RE = re.compile(r"air|emission|pollution|permit|furnace|school|odor|violat|toxic|parent|baaqmd|smog|aqi", re.I)
EXCLUDE_RE = re.compile(r"\b(nevada|reno|spark|gigafactory texas|austin|berlin|shanghai|giga berlin|worker dies|autopilot|cybertruck recall|hazardous waste|battery recycling)\b", re.I)

def _get(url, timeout=25):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.geturl(), r.read()

def _http_ok(url):
    try:
        status, final, _ = _get(url, timeout=20)
        return status == 200, final, status
    except Exception as e:
        return False, url, getattr(e, "code", 0) or 0

def _rss_items():
    seen, items = set(), []
    for q in QUERIES:
        url = "https://news.google.com/rss/search?" + urllib.parse.urlencode(
            {"q": q, "hl": "en-US", "gl": "US", "ceid": "US:en"})
        try:
            _, _, data = _get(url, timeout=30)
            root = ET.fromstring(data)
        except Exception:
            continue
        for item in root.findall(".//item"):
            title = (item.findtext("title") or "").strip()
            link = (item.findtext("link") or "").strip()
            pub = (item.findtext("pubDate") or "").strip()
            source = ""
            src = item.find("source")
            if src is not None:
                source = (src.text or "").strip()
            display = title
            if source and display.endswith(" - " + source):
                display = display[:-(len(source)+3)].rstrip()
            elif " - " in display and not source:
                display, source = display.rsplit(" - ", 1)
            key = re.sub(r"\s+", " ", display.lower())
            if key in seen:
                continue
            seen.add(key)
            blob = display + " " + source
            if not INCLUDE_RE.search(blob) or not AIR_RE.search(blob):
                continue
            if EXCLUDE_RE.search(blob) and not re.search(r"fremont", display, re.I):
                continue
            try:
                dt = parsedate_to_datetime(pub)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
            except Exception:
                continue
            if dt.year < 2024:
                continue
            items.append({
                "title": display, "outlet": source, "pub": pub,
                "date_pt": dt.astimezone(ZoneInfo("America/Los_Angeles")).strftime("%b %-d, %Y"),
                "ts": int(dt.timestamp()), "google_link": link,
            })
    items.sort(key=lambda x: -x["ts"])
    return items

def _known_map(cache):
    """title.lower() -> previously 200-checked publisher URL."""
    m = {}
    for it in (cache or {}).get("items") or []:
        if it.get("url") and "news.google.com" not in it.get("url", ""):
            m[re.sub(r"\s+", " ", it["title"].lower())] = it["url"]
    return m

def _load_seed():
    """Optional one-time seed from a Chrome-resolved file written during setup."""
    for p in ("/tmp/news_publishers.json", os.path.join(D, "news_publishers_seed.json")):
        if not os.path.exists(p):
            continue
        try:
            raw = json.load(open(p))
            items = raw.get("items") or raw
            m = {}
            for it in items:
                if it.get("ok") and it.get("url") and "news.google.com" not in it["url"]:
                    m[re.sub(r"\s+", " ", it["title"].lower())] = it["url"]
            if m:
                return m
        except Exception:
            continue
    return {}

def load_cached():
    try:
        return json.load(open(CACHE))
    except Exception:
        return None

def refresh(force=False):
    """Return {updated, updated_pt, items, source} with only 200-checked publisher URLs."""
    cached = load_cached()
    if cached and not force and time.time() - cached.get("updated", 0) < MAX_AGE and cached.get("items"):
        return cached
    known = _known_map(cached)
    known.update(_load_seed())
    try:
        found = _rss_items()
    except Exception as e:
        if cached and cached.get("items"):
            cached["warning"] = "RSS refresh failed; showing last verified list."
            return cached
        return {"updated": int(time.time()),
                "updated_pt": datetime.datetime.now().strftime("%a %b %-d, %-I:%M %p PT"),
                "items": [], "error": "Could not refresh Google News RSS.", "source": "Google News RSS"}

    verified = []
    for it in found:
        key = re.sub(r"\s+", " ", it["title"].lower())
        url = known.get(key)
        if not url:
            # Do not invent a URL. Skip unresolved new items until a publisher URL is known.
            continue
        ok, final, status = _http_ok(url)
        if not ok:
            continue
        verified.append({
            "title": it["title"], "outlet": it["outlet"], "date_pt": it["date_pt"],
            "ts": it["ts"], "url": final, "status": status,
        })
        if len(verified) >= MAX_ITEMS:
            break

    out = {
        "updated": int(time.time()),
        "updated_pt": datetime.datetime.now().strftime("%a %b %-d, %-I:%M %p PT"),
        "items": verified,
        "source": "Google News RSS; only stories with a publisher URL that returned HTTP 200 are listed. We do not write these articles.",
    }
    # If this refresh found nothing but we have a still-valid previous list, keep it and say so.
    if not verified and cached and cached.get("items"):
        cached["warning"] = "A refresh ran but no links passed the HTTP 200 check; showing the last verified list."
        return cached
    json.dump(out, open(CACHE, "w"), indent=2)
    return out
