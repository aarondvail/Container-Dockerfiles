"""Distance from home for onsite and hybrid jobs (Profile -> Commute).

Job locations ("Charlotte, NC", "Greater Boston Area", "Raleigh-Durham-Chapel Hill Area", "Austin, Texas, United
States (Hybrid)") are looked up in a bundled list of about 21,000 US towns (GeoNames, CC BY 4.0, data/us_places.csv.gz),
so almost nothing needs the internet. Places that aren't in it are looked up once with OpenStreetMap's Nominatim
during scans (GEOCODER=off turns that off) and remembered.

Remote jobs are never hidden. Jobs whose location can't be placed (just "United States", or a whole state) follow
the "location unknown" choice on the Profile page.
"""
from __future__ import annotations

import csv
import functools
import gzip
import hashlib
import io
import json
import logging
import math
import os
import pathlib
import re
import time

from . import db

log = logging.getLogger("jobfinder")

DATA = pathlib.Path(__file__).parent / "data" / "us_places.csv.gz"
STATES = {
    "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR", "california": "CA", "colorado": "CO",
    "connecticut": "CT", "delaware": "DE", "district of columbia": "DC", "florida": "FL", "georgia": "GA",
    "hawaii": "HI", "idaho": "ID", "illinois": "IL", "indiana": "IN", "iowa": "IA", "kansas": "KS", "kentucky": "KY",
    "louisiana": "LA", "maine": "ME", "maryland": "MD", "massachusetts": "MA", "michigan": "MI", "minnesota": "MN",
    "mississippi": "MS", "missouri": "MO", "montana": "MT", "nebraska": "NE", "nevada": "NV", "new hampshire": "NH",
    "new jersey": "NJ", "new mexico": "NM", "new york": "NY", "north carolina": "NC", "north dakota": "ND",
    "ohio": "OH", "oklahoma": "OK", "oregon": "OR", "pennsylvania": "PA", "rhode island": "RI",
    "south carolina": "SC", "south dakota": "SD", "tennessee": "TN", "texas": "TX", "utah": "UT", "vermont": "VT",
    "virginia": "VA", "washington": "WA", "west virginia": "WV", "wisconsin": "WI", "wyoming": "WY",
    "puerto rico": "PR",
}
CODES = set(STATES.values())
# Common names that aren't a town name in the list.
ALIASES = {
    "new york": ("New York City", "NY"), "new york city": ("New York City", "NY"), "nyc": ("New York City", "NY"), "new york city metropolitan": ("New York City", "NY"),
    "washington dc": ("Washington", "DC"), "washington d.c.": ("Washington", "DC"), "dc": ("Washington", "DC"),
    "dc-baltimore": ("Washington", "DC"), "washington dc-baltimore": ("Washington", "DC"),
    "san francisco bay": ("San Francisco", "CA"), "sf bay": ("San Francisco", "CA"),
    "silicon valley": ("San Jose", "CA"), "dallas-fort worth metroplex": ("Dallas", "TX"), "dfw": ("Dallas", "TX"),
    "research triangle": ("Raleigh", "NC"), "twin cities": ("Minneapolis", "MN"), "tampa bay": ("Tampa", "FL"),
    "los angeles metropolitan": ("Los Angeles", "CA"), "greater los angeles": ("Los Angeles", "CA"),
    "hampton roads": ("Norfolk", "VA"), "inland empire": ("Riverside", "CA"), "south florida": ("Miami", "FL"),
}
VAGUE = re.compile(r"^(united states|usa|us|u\.s\.|remote|anywhere|nationwide|multiple locations|various locations)$", re.I)


# ---- the bundled town list -----------------------------------------------------------------------------------
@functools.lru_cache(maxsize=1)
def _places() -> tuple[dict, dict]:
    """(name, state) -> (lat, lon), and name -> [(population, lat, lon, state)] for places given without a state."""
    by_state: dict[tuple[str, str], tuple[float, float]] = {}
    by_name: dict[str, list] = {}
    with gzip.open(DATA, "rt", encoding="utf-8") as f:
        for name, st, lat, lon, pop in csv.reader(f):
            k = name.lower()
            by_state[(k, st)] = (float(lat), float(lon))
            by_name.setdefault(k, []).append((int(pop), float(lat), float(lon), st))
    for v in by_name.values():
        v.sort(reverse=True)
    return by_state, by_name


def _clean_city(text: str) -> str:
    t = re.sub(r"\(.*?\)", " ", text)
    t = re.sub(r"\b(greater|metropolitan|metro|area|region|county|city of)\b", " ", t, flags=re.I)
    t = re.sub(r"^\s*(st|ste)\.?\s+", "saint ", t, flags=re.I)
    t = re.sub(r"^\s*ft\.?\s+", "fort ", t, flags=re.I)
    return re.sub(r"\s+", " ", t).strip(" ,.-").lower()


def _state(text: str) -> str | None:
    t = text.strip().strip(".").lower()
    if t.upper() in CODES:
        return t.upper()
    return STATES.get(t)


def parse(location: str) -> tuple[str | None, str | None]:
    """('charlotte', 'NC') from 'Charlotte, NC (Hybrid)'. City None means a whole state or nothing usable."""
    loc = re.sub(r"\((on-?site|hybrid|remote|in office)\)", "", location or "", flags=re.I)
    loc = re.sub(r"\b(hybrid|on-?site|remote)\b\s*(in|-|:)?", " ", loc, flags=re.I).strip(" ,-·")
    loc = re.sub(r",?\s*(united states( of america)?|usa|us)$", "", loc, flags=re.I).strip(" ,")
    if not loc or VAGUE.match(loc):
        return None, None
    parts = [p.strip() for p in loc.split(",") if p.strip()]
    state = None
    if len(parts) >= 2:
        state = _state(parts[1]) or (_state(re.sub(r"\s*\d{5}(-\d{4})?$", "", parts[1])))
    if len(parts) == 1 and _state(parts[0]):
        return None, _state(parts[0])
    return _clean_city(parts[0]) or None, state


def lookup(city: str, state: str | None) -> tuple[float, float] | None:
    by_state, by_name = _places()
    key = city.lower()
    if key in ALIASES and state in (None, ALIASES[key][1]):     # an alias never overrides a different state
        city, state = ALIASES[key][0].lower(), ALIASES[key][1]
        key = city
    candidates = [key]
    if "-" in key or "/" in key:          # "Raleigh-Durham-Chapel Hill", "Dallas/Fort Worth"
        candidates += [p.strip() for p in re.split(r"[-/]", key) if p.strip()]
    for k in candidates:
        if k in ALIASES and state in (None, ALIASES[k][1]):
            k, st = ALIASES[k][0].lower(), ALIASES[k][1]
            if (k, st) in by_state:
                return by_state[(k, st)]
        if state and (k, state) in by_state:
            return by_state[(k, state)]
        if not state and k in by_name:
            return by_name[k][0][1:3]       # the biggest town with that name
    return None


# ---- the online fallback (scans only) ------------------------------------------------------------------------
_last_call = [0.0]
NOMINATIM = "https://nominatim.openstreetmap.org/search"


def _geocache_get(q: str):
    row = db.query_one("SELECT lat, lon FROM geocache WHERE query=%s", (q,))
    return row if row is not None else None


def online_lookup(location: str) -> tuple[float, float] | None:
    """One Nominatim lookup (at most one a second, as its rules ask), remembered in the geocache table."""
    q = location.strip().lower()[:200]
    hit = _geocache_get(q)
    if hit is not None:
        return (hit["lat"], hit["lon"]) if hit["lat"] is not None else None
    if os.environ.get("GEOCODER", "nominatim").lower() in ("off", "none", "0", "false"):
        return None
    import httpx

    wait = 1.1 - (time.monotonic() - _last_call[0])
    if wait > 0:
        time.sleep(wait)
    _last_call[0] = time.monotonic()
    try:
        r = httpx.get(NOMINATIM, params={"q": location, "countrycodes": "us", "format": "json", "limit": 1},
                      headers={"User-Agent": "VailJobFinder/1.0 (self-hosted job search)"}, timeout=8)
        data = r.json() if r.status_code == 200 else None
    except Exception as e:
        log.info("geocoding %r failed: %s", location, e)
        return None                          # not remembered: try again next scan
    if data is None:
        return None
    lat, lon = (float(data[0]["lat"]), float(data[0]["lon"])) if data else (None, None)
    db.execute("INSERT INTO geocache (query, lat, lon) VALUES (%s,%s,%s) ON CONFLICT (query) DO NOTHING", (q, lat, lon))
    return (lat, lon) if lat is not None else None


def locate(location: str, online: bool = False) -> tuple[float, float] | None:
    city, state = parse(location)
    if not city:
        return None
    got = lookup(city, state)
    if got is None:
        hit = _geocache_get(location.strip().lower()[:200])
        if hit is not None:
            got = (hit["lat"], hit["lon"]) if hit["lat"] is not None else None
        elif online:
            got = online_lookup(location)
    return got


def miles(a: tuple[float, float], b: tuple[float, float]) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (*a, *b))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 3958.8 * 2 * math.asin(math.sqrt(h))


# ---- settings (Profile -> Commute) ---------------------------------------------------------------------------
def settings(profile: dict | None = None) -> dict:
    if profile is None:
        from .documents import get_profile

        profile = get_profile()
    c = profile.get("commute") or {}
    try:
        radius = float(c.get("radius")) if c.get("radius") not in (None, "") else None
    except (TypeError, ValueError):
        radius = None
    home = (c.get("home") or profile.get("location") or "").strip()
    return {"home": home, "radius": radius if radius and radius > 0 else None,
            "unknown": "hide" if c.get("unknown") == "hide" else "show"}


def home_point(s: dict | None = None, online: bool = True) -> tuple[float, float] | None:
    s = s or settings()
    return locate(s["home"], online=online) if s["home"] else None


def active(s: dict | None = None) -> bool:
    s = s or settings()
    return bool(s["radius"] and s["home"])


def distance(locations: list[str], home: tuple[float, float], online: bool = False) -> float | None:
    """Closest of a job's locations, in miles; None when none can be placed."""
    best = None
    for loc in locations or []:
        p = locate(loc, online=online)
        if p:
            d = miles(home, p)
            best = d if best is None else min(best, d)
    return best


def refresh(online: bool = False, force: bool = False, online_limit: int = 40) -> int:
    """Fills distance_mi for jobs not done yet, or for every job when your home changed. Returns jobs updated."""
    s = settings()
    home = home_point(s, online=online) if s["home"] else None
    sig = hashlib.sha1(json.dumps([s["home"], home]).encode()).hexdigest()
    changed = force or db.get_setting("geoSignature") != sig
    if home is None:
        if changed:
            db.execute("UPDATE jobs SET distance_mi=NULL, geo_done=FALSE")
            db.set_setting("geoSignature", sig)
        return 0
    where = "NOT remote" if changed else "NOT remote AND NOT geo_done"
    rows = db.query(f"SELECT id, location FROM jobs WHERE {where}")
    budget = [online_limit if online else 0]

    def place(loc: str) -> tuple[tuple[float, float] | None, bool]:
        """(point, settled). Not settled = not found offline and not tried online yet."""
        city, state = parse(loc)
        if not city:
            return None, True
        p = lookup(city, state)
        if p:
            return p, True
        hit = _geocache_get(loc.strip().lower()[:200])
        if hit is not None:
            return ((hit["lat"], hit["lon"]) if hit["lat"] is not None else None), True
        if budget[0] <= 0:
            return None, False
        budget[0] -= 1
        return online_lookup(loc), True

    with db.connect() as c:
        for r in rows:
            d, settled = None, True
            for loc in r["location"] or []:
                p, ok = place(loc)
                settled = settled and ok
                if p:
                    dist = miles(home, p)
                    d = dist if d is None else min(d, dist)
            c.execute("UPDATE jobs SET distance_mi=%s, geo_done=%s WHERE id=%s",
                      (round(d, 1) if d is not None else None, settled or d is not None, r["id"]))
    if changed:
        db.set_setting("geoSignature", sig)
    return len(rows)


def sql_filter(s: dict | None = None) -> tuple[str, list]:
    """WHERE clause: remote jobs, plus onsite/hybrid jobs within the radius (and unknown ones if you show those)."""
    s = s or settings()
    if not active(s):
        return "TRUE", []
    unknown = "TRUE" if s["unknown"] == "show" else "FALSE"
    return (f"(remote OR (distance_mi IS NOT NULL AND distance_mi <= %s) OR (distance_mi IS NULL AND {unknown}))",
            [s["radius"]])


def passes(job, s: dict | None = None, home: tuple[float, float] | None = None) -> bool:
    """Same rule for a Job object (notifications)."""
    s = s or settings()
    if not active(s) or job.remote:
        return True
    home = home or home_point(s, online=False)
    if home is None:
        return True
    d = distance(job.location, home)
    if d is None:
        return s["unknown"] == "show"
    return d <= s["radius"]
