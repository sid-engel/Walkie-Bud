"""Parse EAS SAME headers (NOAA Weather Radio / Emergency Alert System) as decoded by Direwolf's MODEM EAS."""
import calendar
import json
import re
import time
from pathlib import Path

ORIGINATORS = {"WXR": "National Weather Service", "EAS": "Broadcast station", "CIV": "Civil authorities",
               "PEP": "Primary Entry Point (national)"}

EVENTS = {
    "EAN": "Emergency Action Notification", "NPT": "National Periodic Test", "RMT": "Required Monthly Test",
    "RWT": "Required Weekly Test", "NMN": "Network Message Notification", "DMO": "Practice/Demo Warning",
    "ADR": "Administrative Message", "AVA": "Avalanche Watch", "AVW": "Avalanche Warning",
    "BZW": "Blizzard Warning", "BLU": "Blue Alert", "CAE": "Child Abduction Emergency",
    "CDW": "Civil Danger Warning", "CEM": "Civil Emergency Message", "CFA": "Coastal Flood Watch",
    "CFW": "Coastal Flood Warning", "DSW": "Dust Storm Warning", "EQW": "Earthquake Warning",
    "EVI": "Evacuation Immediate", "EWW": "Extreme Wind Warning", "FRW": "Fire Warning",
    "FFA": "Flash Flood Watch", "FFW": "Flash Flood Warning", "FFS": "Flash Flood Statement",
    "FLA": "Flood Watch", "FLW": "Flood Warning", "FLS": "Flood Statement", "HMW": "Hazardous Materials Warning",
    "HWA": "High Wind Watch", "HWW": "High Wind Warning", "HUA": "Hurricane Watch", "HUW": "Hurricane Warning",
    "HLS": "Hurricane Statement", "LEW": "Law Enforcement Warning", "LAE": "Local Area Emergency",
    "NUW": "Nuclear Power Plant Warning", "RHW": "Radiological Hazard Warning", "SVA": "Severe Thunderstorm Watch",
    "SVR": "Severe Thunderstorm Warning", "SVS": "Severe Weather Statement", "SPW": "Shelter in Place Warning",
    "SMW": "Special Marine Warning", "SPS": "Special Weather Statement", "SSA": "Storm Surge Watch",
    "SSW": "Storm Surge Warning", "TOA": "Tornado Watch", "TOR": "Tornado Warning",
    "TRA": "Tropical Storm Watch", "TRW": "Tropical Storm Warning", "TSA": "Tsunami Watch",
    "TSW": "Tsunami Warning", "VOW": "Volcano Warning", "WSA": "Winter Storm Watch", "WSW": "Winter Storm Warning",
    "FZW": "Freeze Warning", "WCW": "Wind Chill Warning", "EHW": "Excessive Heat Warning",
}
TESTS = {"RWT", "RMT", "NPT", "DMO"}

# FIPS state code -> [postal code, {county code: county name}], from the Census national county list
COUNTIES = json.loads((Path(__file__).resolve().parent / "regions" / "counties.json").read_text(encoding="utf-8"))
PARTS = {"1": "NW", "2": "N", "3": "NE", "4": "W", "6": "E", "7": "SW", "8": "S", "9": "SE"}

HEADER = re.compile(r"ZCZC-(\w{3})-(\w{3})-((?:\d{6}-?)+)\+(\d{4})-(\d{7})-([^-]{1,8})-?")


def area(code):
    part, state, county = code[0], code[1:3], code[3:]
    st, counties = COUNTIES.get(state, (f"state {state}", {}))
    if county == "000":
        name = f"all of {st}"
    elif county in counties:
        name = f"{counties[county]}, {st}" if state != "08" else counties[county]
    else:
        name = f"county {county}, {st}"
    return f"{PARTS[part]} {name}" if part in PARTS else name


def issued(jjjhhmm, now):
    """SAME issue time is day-of-year + UTC hh:mm with no year; pick the year that puts it nearest now."""
    day, hh, mm = int(jjjhhmm[:3]), int(jjjhhmm[3:5]), int(jjjhhmm[5:])
    year = time.gmtime(now).tm_year
    best = None
    for y in (year - 1, year, year + 1):
        t = calendar.timegm((y, 1, 1, hh, mm, 0)) + (day - 1) * 86400
        if best is None or abs(t - now) < abs(best - now):
            best = t
    return best


def parse(text, now):
    """Return a dict describing a SAME header, or an end-of-message marker, or None if unrecognised."""
    text = text.strip()
    if text.startswith("NNNN"):
        return {"end": True}
    m = HEADER.search(text)
    if not m:
        return None
    org, event, locs, dur, when, sender = m.groups()
    start = issued(when, now)
    codes = [c for c in locs.split("-") if c]
    return {"end": False, "org": org, "org_name": ORIGINATORS.get(org, org), "event": event,
            "event_name": EVENTS.get(event, f"Event {event}"), "test": event in TESTS,
            "warning": event.endswith("W") or event in ("TOR", "SVR", "EAN", "CAE", "EVI", "CDW"),
            "areas": [area(c) for c in codes], "codes": codes, "issued": start,
            "expires": start + int(dur[:2]) * 3600 + int(dur[2:]) * 60, "sender": sender.strip()}
