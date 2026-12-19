"""Per-state channel lists: airband, NOAA Weather Radio, repeaters, plus time zone and voice-prompt hints.

Colorado is hand-curated (regions/CO.json, committed). Every other state is generated from public files that need
no account or key, downloaded once into regions/cache/src and turned into regions/cache/<XX>.json:
  - OurAirports airports.csv + airport-frequencies.csv: towered airports and their ATIS/tower/ground/approach
  - NWS NOAA Weather Radio coverage listing (weather.gov/source/nwr/JS/CCL.js): transmitters, frequencies, offices
  - hearham.com open repeater list (hearham.com/api/repeaters/v1): analog FM repeaters the radio can hear
  - Census county gazetteer: county centroids, to put each repeater in a state
Nets and railroad road channels have no such source, so generated states have none.
Run `python regions.py` to (re)build every state; the server builds them on first use otherwise.
"""
import csv
import html
import io
import json
import math
import os
import re
import sys
import threading
import time
import urllib.request
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
DIR = HERE / "regions"
CACHE = DIR / "cache"
SRC = CACHE / "src"
MAX_AGE = 90 * 86400  # rebuild from fresh downloads after this long
REFRESH_RETRY = 300  # wait after an offline refresh fails

SOURCES = {
    "airports.csv": "https://davidmegginson.github.io/ourairports-data/airports.csv",
    "freqs.csv": "https://davidmegginson.github.io/ourairports-data/airport-frequencies.csv",
    "nwr.js": "https://www.weather.gov/source/nwr/JS/CCL.js",
    "repeaters.json": "https://hearham.com/api/repeaters/v1",
    "gaz.zip": "https://www2.census.gov/geo/docs/maps-data/data/gazetteer/2024_Gazetteer/2024_Gaz_counties_national.zip",
}

# code: (name, FIPS, main time zone, amateur call-sign district digit)
STATES = {
    "AL": ("Alabama", "01", "America/Chicago", "4"), "AK": ("Alaska", "02", "America/Anchorage", "7"),
    "AZ": ("Arizona", "04", "America/Phoenix", "7"), "AR": ("Arkansas", "05", "America/Chicago", "5"),
    "CA": ("California", "06", "America/Los_Angeles", "6"), "CO": ("Colorado", "08", "America/Denver", "0"),
    "CT": ("Connecticut", "09", "America/New_York", "1"), "DE": ("Delaware", "10", "America/New_York", "3"),
    "DC": ("District of Columbia", "11", "America/New_York", "3"), "FL": ("Florida", "12", "America/New_York", "4"),
    "GA": ("Georgia", "13", "America/New_York", "4"), "HI": ("Hawaii", "15", "Pacific/Honolulu", "6"),
    "ID": ("Idaho", "16", "America/Boise", "7"), "IL": ("Illinois", "17", "America/Chicago", "9"),
    "IN": ("Indiana", "18", "America/Indiana/Indianapolis", "9"), "IA": ("Iowa", "19", "America/Chicago", "0"),
    "KS": ("Kansas", "20", "America/Chicago", "0"), "KY": ("Kentucky", "21", "America/New_York", "4"),
    "LA": ("Louisiana", "22", "America/Chicago", "5"), "ME": ("Maine", "23", "America/New_York", "1"),
    "MD": ("Maryland", "24", "America/New_York", "3"), "MA": ("Massachusetts", "25", "America/New_York", "1"),
    "MI": ("Michigan", "26", "America/Detroit", "8"), "MN": ("Minnesota", "27", "America/Chicago", "0"),
    "MS": ("Mississippi", "28", "America/Chicago", "5"), "MO": ("Missouri", "29", "America/Chicago", "0"),
    "MT": ("Montana", "30", "America/Denver", "7"), "NE": ("Nebraska", "31", "America/Chicago", "0"),
    "NV": ("Nevada", "32", "America/Los_Angeles", "7"), "NH": ("New Hampshire", "33", "America/New_York", "1"),
    "NJ": ("New Jersey", "34", "America/New_York", "2"), "NM": ("New Mexico", "35", "America/Denver", "5"),
    "NY": ("New York", "36", "America/New_York", "2"), "NC": ("North Carolina", "37", "America/New_York", "4"),
    "ND": ("North Dakota", "38", "America/Chicago", "0"), "OH": ("Ohio", "39", "America/New_York", "8"),
    "OK": ("Oklahoma", "40", "America/Chicago", "5"), "OR": ("Oregon", "41", "America/Los_Angeles", "7"),
    "PA": ("Pennsylvania", "42", "America/New_York", "3"), "RI": ("Rhode Island", "44", "America/New_York", "1"),
    "SC": ("South Carolina", "45", "America/New_York", "4"), "SD": ("South Dakota", "46", "America/Chicago", "0"),
    "TN": ("Tennessee", "47", "America/Chicago", "4"), "TX": ("Texas", "48", "America/Chicago", "5"),
    "UT": ("Utah", "49", "America/Denver", "7"), "VT": ("Vermont", "50", "America/New_York", "1"),
    "VA": ("Virginia", "51", "America/New_York", "4"), "WA": ("Washington", "53", "America/Los_Angeles", "7"),
    "WV": ("West Virginia", "54", "America/New_York", "8"), "WI": ("Wisconsin", "55", "America/Chicago", "9"),
    "WY": ("Wyoming", "56", "America/Denver", "7"), "PR": ("Puerto Rico", "72", "America/Puerto_Rico", "4"),
}
DEFAULT = "CO"

AIR_TUNE = ("AM mode (airband 108-136 MHz), radio squelch OFF (it chops weak voices); the Squelch slider here mutes "
            "the hiss instead. Aircraft are line-of-sight: you hear the planes far better than the ground.")
RPT_TUNE = "SQL 3 for voice. No tone needed to listen."
NWR_TUNE = "Wide FM, SQL 0. The nearest transmitter is usually strong; turn the volume down if Direwolf reports levels over 90."
# OurAirports frequency types worth listening to, in the order they're listed, with a plain name
FTYPES = {"ATIS": "ATIS", "D-ATIS": "ATIS", "CLD": "clearance delivery", "DEL": "clearance delivery",
          "GND": "ground", "TWR": "tower", "APP": "approach", "DEP": "departure", "A/D": "approach/departure"}
FWHAT = {"ATIS": "Recorded loop: weather, runways in use, NOTAMs. Always on, so it is the easiest airband test.",
         "clearance delivery": "IFR clearances read to departing aircraft.", "ground": "Taxi instructions.",
         "tower": "Takeoff and landing clearances.", "approach": "Arrivals and departures around the airport.",
         "departure": "Departures climbing out.", "approach/departure": "Arrivals and departures around the airport."}

_lock = threading.Lock()
_refresh_lock = threading.Lock()
_refresh_thread = None
_refresh_retry_at = 0


def fetch_sources(log=print):
    SRC.mkdir(parents=True, exist_ok=True)
    for name, url in SOURCES.items():
        path = SRC / name
        if path.exists() and time.time() - path.stat().st_mtime < MAX_AGE:
            continue
        log(f"regions: downloading {url}")
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Walkie-Bud channel list)"})
        with urllib.request.urlopen(req, timeout=120) as r:
            data = r.read()
        path.with_suffix(".part").write_bytes(data)
        path.with_suffix(".part").replace(path)


COUNTY_SHAPES = "https://www2.census.gov/geo/tiger/GENZ2023/shp/cb_2023_us_county_5m.zip"  # ~3 MB, 1:5M outlines
_shapes = None


def _read_shapes():
    """[(GEOID, (xmin, ymin, xmax, ymax), [ring, ...])] from the Census cartographic county shapefile."""
    import struct
    path = SRC / "counties_5m.zip"
    if not path.exists():
        SRC.mkdir(parents=True, exist_ok=True)
        req = urllib.request.Request(COUNTY_SHAPES, headers={"User-Agent": "Mozilla/5.0 (Walkie-Bud county lookup)"})
        with urllib.request.urlopen(req, timeout=120) as r:
            path.with_suffix(".part").write_bytes(r.read())
        path.with_suffix(".part").replace(path)
    with zipfile.ZipFile(path) as z:
        shp = z.read(next(n for n in z.namelist() if n.endswith(".shp")))
        dbf = z.read(next(n for n in z.namelist() if n.endswith(".dbf")))
    n, hlen, rlen = struct.unpack("<IHH", dbf[4:12])
    fields, off, pos = [], 1, 32
    while dbf[pos] != 0x0D:
        name, size = dbf[pos:pos + 11].split(b"\0")[0].decode(), dbf[pos + 16]
        fields.append((name, off, size))
        off, pos = off + size, pos + 32
    _, goff, gsize = next(f for f in fields if f[0] == "GEOID")
    ids = [dbf[hlen + i * rlen + goff: hlen + i * rlen + goff + gsize].decode().strip() for i in range(n)]
    out, pos = [], 100
    for geoid in ids:
        clen = struct.unpack(">I", shp[pos + 4:pos + 8])[0] * 2
        rec = shp[pos + 8:pos + 8 + clen]
        pos += 8 + clen
        if struct.unpack("<i", rec[:4])[0] != 5:  # polygon
            continue
        bbox = struct.unpack("<4d", rec[4:36])
        nparts, npts = struct.unpack("<ii", rec[36:44])
        parts = list(struct.unpack(f"<{nparts}i", rec[44:44 + 4 * nparts])) + [npts]
        pts = struct.unpack(f"<{2 * npts}d", rec[44 + 4 * nparts:44 + 4 * nparts + 16 * npts])
        out.append((geoid, bbox, [pts[2 * a:2 * b] for a, b in zip(parts, parts[1:])]))
    return out


def county_at(lat, lon):
    """FIPS code (state + county) of the county containing a point, from the Census outlines, or None (offline on
    first use, or offshore). Downloads the outlines once."""
    global _shapes
    with _lock:
        if _shapes is None:
            _shapes = _read_shapes()
    for geoid, (x0, y0, x1, y1), rings in _shapes:
        if not (x0 <= lon <= x1 and y0 <= lat <= y1):
            continue
        inside = False
        for ring in rings:  # even-odd over every ring, so holes count as outside
            xs, ys = ring[0::2], ring[1::2]
            for i in range(len(xs)):
                j = i - 1
                if (ys[i] > lat) != (ys[j] > lat) and lon < (xs[j] - xs[i]) * (lat - ys[i]) / (ys[j] - ys[i]) + xs[i]:
                    inside = not inside
        if inside:
            return geoid
    return None


def km(lat1, lon1, lat2, lon2):
    r = math.radians
    a = math.sin(r(lat2 - lat1) / 2) ** 2 + math.cos(r(lat1)) * math.cos(r(lat2)) * math.sin(r(lon2 - lon1) / 2) ** 2
    return 2 * 6371 * math.asin(math.sqrt(min(1, a)))


def title(s):
    return " ".join(w if w.isupper() and len(w) <= 3 and w not in ("APP", "DEP") else w.capitalize() for w in s.split())


def county_centroids():
    with zipfile.ZipFile(SRC / "gaz.zip") as z:
        text = z.read(z.namelist()[0]).decode("utf-8", "replace")
    rows = csv.reader(io.StringIO(text), delimiter="\t")
    head = [h.strip() for h in next(rows)]
    i_st, i_lat, i_lon = head.index("USPS"), head.index("INTPTLAT"), head.index("INTPTLONG")
    return [(r[i_st], float(r[i_lat]), float(r[i_lon].strip())) for r in rows if r and r[i_st] in STATES]


def state_of(lat, lon, cents, grid):
    """State of the nearest county centroid (within ~80 km), else None. Close enough for a channel list."""
    best = None
    gx, gy = int(lat), int(lon)
    for dx in (-1, 0, 1):
        for dy in (-1, 0, 1):
            for st, clat, clon in grid.get((gx + dx, gy + dy), ()):
                d = km(lat, lon, clat, clon)
                if best is None or d < best[0]:
                    best = (d, st)
    return best[1] if best and best[0] < 80 else None


def read_airports():
    """{state: {ident: airport row}} for US airports, and {ident: [frequency rows]}."""
    ports, freqs = {}, {}
    with open(SRC / "airports.csv", encoding="utf-8") as f:
        for a in csv.DictReader(f):
            if a["iso_region"].startswith("US-") and a["type"] in ("large_airport", "medium_airport", "small_airport"):
                ports.setdefault(a["iso_region"][3:], {})[a["ident"]] = a
    with open(SRC / "freqs.csv", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            freqs.setdefault(r["airport_ident"], []).append(r)
    return ports, freqs


def airband(ports, allfreqs):
    """Towered airports in the state, busiest first, with their useful VHF frequencies."""
    freqs = {i: allfreqs[i] for i in ports if i in allfreqs}
    rank = {"large_airport": 0, "medium_airport": 1, "small_airport": 2}
    towered = [i for i, fl in freqs.items() if any(r["type"] == "TWR" for r in fl)]
    towered.sort(key=lambda i: (rank[ports[i]["type"]], -len(freqs[i])))
    targets, sites, seen, names = {}, {}, set(), []
    for ident in towered:
        a = ports[ident]
        short = a["iata_code"] or ident
        at = [round(float(a["latitude_deg"]), 4), round(float(a["longitude_deg"]), 4)]
        site = {"at": at, "where": f"{a['name']} (antennas on the field, approximate)", "icon": "🗼", "label": f"{short} tower"}
        for r in sorted(freqs[ident], key=lambda r: list(FTYPES).index(r["type"]) if r["type"] in FTYPES else 99):
            kind = FTYPES.get(r["type"])
            try:
                mhz = float(r["frequency_mhz"])
            except ValueError:
                continue
            if not kind or not 118 <= mhz < 137 or (ident, mhz) in seen:
                continue
            if kind in ("approach", "departure", "approach/departure") and any(m == mhz for _, m in seen):
                continue  # one approach frequency is shared by every airport under it; list it once
            seen.add((ident, mhz))
            desc = (r["description"] or "").strip()
            if kind.startswith(("approach", "departure")) and re.search(r"\b(APP|DEP)\b", desc):
                name = title(re.sub(r"\s*\b(APP|DEP)\b.*", "", desc)) or short
                name = f"{name} {'Approach' if 'APP' in desc else 'Departure'} ({short})"
                if name.split(" (")[0] not in names:
                    names.append(name.split(" (")[0])
            else:
                name = f"{short} {kind}"
            key = re.sub(r"\W", "", f"{ident}{r['type']}").lower()
            while key in targets:
                key += "x"
            targets[key] = {"group": "Aviation (AM airband)", "name": name, "freq": f"{mhz:.3f} MHz", "dec": "voice",
                            "what": f"{a['name']}, {a['municipality']}. {FWHAT[kind]}", "tune": AIR_TUNE,
                            "airport": ident}
            if not kind.startswith(("approach", "departure")):
                sites[key] = site
    top = [ports[i] for i in towered[:12]]
    return targets, sites, top, names


def read_nwr():
    text = (SRC / "nwr.js").read_text(encoding="utf-8", errors="replace")
    cols = {}
    for k, i, v in re.findall(r'^(\w+)\[(\d+)\] = "(.*)";', text, re.M):
        cols.setdefault(k, {})[int(i)] = v
    return cols


def noaa(code, cols):
    targets, sites, offices = {}, {}, []
    for i, st in cols.get("SITESTATE", {}).items():
        call = cols["CALLSIGN"].get(i, "")
        key = "nwr" + call.lower()
        if st != code or not call or key in targets or "OUT" in cols["STATUS"].get(i, "").upper():
            continue
        try:
            mhz, lat, lon = float(cols["FREQ"][i]), float(cols["LAT"][i]), float(cols["LON"][i])
        except (KeyError, ValueError):
            continue
        office = cols["WFO"].get(i, "").split("|")[0]
        if office and office not in offices:
            offices.append(office)
        targets[key] = {"group": "NOAA Weather Radio", "name": f"NOAA Weather Radio {title(cols['SITENAME'][i])}",
                        "freq": f"{mhz:.3f} MHz", "dec": ["direwolf", "voice"],
                        "what": (f"{call}, National Weather Service {office}. Voice forecast plays nonstop (transcribed in "
                                 "the voice log); the decoder catches the digital alert bursts: watches, warnings and the "
                                 "weekly test."), "tune": NWR_TUNE}
        sites[key] = {"at": [round(lat, 4), round(lon, 4)], "label": f"NWR {mhz:.3f}",
                      "where": f"{call} NOAA Weather Radio transmitter, {title(cols['SITELOC'].get(i, ''))} ({cols['PWR'].get(i, '?')} W)"}
    return targets, sites, offices


def repeaters(cents):
    """Analog FM repeaters the MINI-5 can hear, by state: {code: (targets, sites)}."""
    grid = {}
    for c in cents:
        grid.setdefault((int(c[1]), int(c[2])), []).append(c)
    out = {}
    seen = set()
    for r in json.loads((SRC / "repeaters.json").read_text(encoding="utf-8")):
        try:
            mhz, lat, lon = r["frequency"] / 1e6, float(r["latitude"]), float(r["longitude"])
        except (TypeError, ValueError, KeyError):
            continue
        mode = (r.get("mode") or "").upper()
        if not r.get("operational") or "FM" not in mode or not (136 <= mhz <= 174 or 400 <= mhz <= 520):
            continue
        st = state_of(lat, lon, cents, grid)
        call = (r.get("callsign") or "").strip().upper()
        if not st or not call or (call, round(mhz, 4)) in seen:
            continue
        seen.add((call, round(mhz, 4)))
        city = (r.get("city") or "").strip()
        desc = re.sub(r"\s*\bSee\s*$", "", re.sub(r"https?://\S+|\s+", " ", r.get("description") or "").strip())
        tone = r.get("encode") or ""
        bits = [f"{call}, {city}." if city else f"{call}."]
        if desc:
            bits.append(desc[:180] + ("…" if len(desc) > 180 else ""))
        if r.get("group"):
            bits.append(f"Linked: {r['group']}.")
        if tone and tone not in ("0", "0.0"):
            bits.append(f"Transmit tone {tone} (not needed to listen).")
        if mode != "FM":
            bits.append(f"Mode {mode.strip()}: only the FM side is heard.")
        key = f"r{r['id']}"
        targets, sites = out.setdefault(st, ({}, {}))
        targets[key] = {"group": "Repeaters: voice + Morse ID", "name": f"{call} {city.split(',')[0]}".strip(),
                        "freq": f"{mhz:.3f} MHz", "dec": ["voice", "morse", "tones"], "what": " ".join(bits),
                        "tune": RPT_TUNE}
        sites[key] = {"at": [round(lat, 4), round(lon, 4)], "where": f"{call} {city} (as listed on hearham.com)"}
    return out


def prompts(top, approaches, offices, digit):
    places = ", ".join(dict.fromkeys(p["municipality"] for p in top if p["municipality"]))
    air = (f"Air traffic control. {', '.join(approaches[:3] or ['Approach'])}, Center, tower, ground. United 1234, "
           "Southwest 567, runway 34 left, 16 right, climb and maintain one zero thousand, descend, heading two seven "
           "zero, squawk, cleared to land, contact, wilco, roger.")
    wx = (f"NOAA Weather Radio, National Weather Service {', '.join(offices[:3])}. The 5 p.m. observations: {places}. "
          "Fair, mostly cloudy, dew point, relative humidity, pressure 29.95 inches and rising, wind northeast at "
          "10 mph, gusting to 20. Highs, lows, chance of rain.")
    return {"air": air, "noaa": wx, "call_digit": digit}


def build_all(log=print):
    """Generate every state but Colorado's curated file. ~10 s plus the first download (~40 MB)."""
    fetch_sources(log)
    cents = county_centroids()
    rpts = repeaters(cents)
    ports, freqs = read_airports()
    nwr = read_nwr()
    CACHE.mkdir(parents=True, exist_ok=True)
    for code, (name, fips, tz, digit) in STATES.items():
        a_t, a_s, top, apps = airband(ports.get(code, {}), freqs)
        n_t, n_s, offices = noaa(code, nwr)
        r_t, r_s = rpts.get(code, ({}, {}))
        mine = [c for c in cents if c[0] == code]
        center = ([float(top[0]["latitude_deg"]), float(top[0]["longitude_deg"])] if top else
                  [sum(c[1] for c in mine) / len(mine), sum(c[2] for c in mine) / len(mine)] if mine else [39.74, -104.99])
        region = {"code": code, "name": name, "curated": False, "tz": tz, "center": [round(x, 4) for x in center],
                  "built": int(time.time()), **prompts(top, apps, offices, digit),
                  "sources": "OurAirports (airband), NWS NOAA Weather Radio listing, hearham.com (repeaters)",
                  "targets": {**n_t, **r_t, **a_t}, "sites": {**n_s, **r_s, **a_s}, "digis": [], "nets": []}
        path = CACHE / f"{code}.json"
        draft = CACHE / f"{code}.{os.getpid()}.part"
        draft.write_text(json.dumps(region, separators=(",", ":"), ensure_ascii=False), encoding="utf-8")
        draft.replace(path)
    log(f"regions: built {len(STATES)} states")


def refresh_worker(path):
    global _refresh_retry_at
    try:
        with _lock:
            if not path.exists() or time.time() - path.stat().st_mtime > MAX_AGE:
                build_all()
    except Exception as exc:  # keep the last complete lists when offline
        with _refresh_lock:
            _refresh_retry_at = time.monotonic() + REFRESH_RETRY
        print(f"regions: refresh failed; using saved lists: {exc}")


def refresh_in_background(path):
    global _refresh_thread
    with _refresh_lock:
        if time.monotonic() < _refresh_retry_at or (_refresh_thread and _refresh_thread.is_alive()):
            return
        _refresh_thread = threading.Thread(target=refresh_worker, args=(path,), daemon=True)
        _refresh_thread.start()


def load(code):
    """Load a curated or generated list. Only a missing cache waits for the build."""
    code = code if code in STATES else DEFAULT
    curated = DIR / f"{code}.json"
    if curated.exists():
        return json.loads(curated.read_text(encoding="utf-8"))
    path = CACHE / f"{code}.json"
    try:
        age = time.time() - path.stat().st_mtime
        region = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        with _lock:
            if not path.exists():
                build_all()
            region = json.loads(path.read_text(encoding="utf-8"))
    else:
        if age > MAX_AGE:
            refresh_in_background(path)
    nets = DIR / "nets" / f"{code}.json"  # hand-researched nets for a generated state, committed
    if nets.exists():
        extra = json.loads(nets.read_text(encoding="utf-8"))
        region["nets"] = [n[:4] for n in extra.get("nets", [])]
        region["nets_source"] = ", ".join(
            f'<a href="{html.escape(x["url"])}" target="_blank">{html.escape(x["name"])} ↗</a>'
            for x in extra.get("sources", []) if str(x.get("url", "")).startswith("https://"))
    return region


def listing():
    return [{"code": c, "name": v[0]} for c, v in sorted(STATES.items(), key=lambda kv: kv[1][0])]


if __name__ == "__main__":
    t = time.time()
    build_all()
    for c in sys.argv[1:] or ["CA", "TX", "WY"]:
        d = load(c)
        groups = {}
        for v in d["targets"].values():
            groups[v["group"]] = groups.get(v["group"], 0) + 1
        print(c, d["center"], groups, len(json.dumps(d)) // 1024, "KB")
    print(f"{time.time() - t:.1f} s")
