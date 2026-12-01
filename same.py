"""Parse EAS SAME headers (NOAA Weather Radio / Emergency Alert System) as decoded by Direwolf's MODEM EAS."""
import calendar
import re
import time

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

STATES = {"08": "CO", "56": "WY", "31": "NE", "20": "KS", "40": "OK", "35": "NM", "04": "AZ", "49": "UT"}
CO_COUNTIES = {
    "001": "Adams", "003": "Alamosa", "005": "Arapahoe", "007": "Archuleta", "009": "Baca", "011": "Bent",
    "013": "Boulder", "014": "Broomfield", "015": "Chaffee", "017": "Cheyenne", "019": "Clear Creek",
    "021": "Conejos", "023": "Costilla", "025": "Crowley", "027": "Custer", "029": "Delta", "031": "Denver",
    "033": "Dolores", "035": "Douglas", "037": "Eagle", "039": "Elbert", "041": "El Paso", "043": "Fremont",
    "045": "Garfield", "047": "Gilpin", "049": "Grand", "051": "Gunnison", "053": "Hinsdale", "055": "Huerfano",
    "057": "Jackson", "059": "Jefferson", "061": "Kiowa", "063": "Kit Carson", "065": "Lake", "067": "La Plata",
    "069": "Larimer", "071": "Las Animas", "073": "Lincoln", "075": "Logan", "077": "Mesa", "079": "Mineral",
    "081": "Moffat", "083": "Montezuma", "085": "Montrose", "087": "Morgan", "089": "Otero", "091": "Ouray",
    "093": "Park", "095": "Phillips", "097": "Pitkin", "099": "Prowers", "101": "Pueblo", "103": "Rio Blanco",
    "105": "Rio Grande", "107": "Routt", "109": "Saguache", "111": "San Juan", "113": "San Miguel",
    "115": "Sedgwick", "117": "Summit", "119": "Teller", "121": "Washington", "123": "Weld", "125": "Yuma",
}
PARTS = {"1": "NW", "2": "N", "3": "NE", "4": "W", "6": "E", "7": "SW", "8": "S", "9": "SE"}

HEADER = re.compile(r"ZCZC-(\w{3})-(\w{3})-((?:\d{6}-?)+)\+(\d{4})-(\d{7})-([^-]{1,8})-?")


def area(code):
    part, state, county = code[0], code[1:3], code[3:]
    st = STATES.get(state, f"state {state}")
    if county == "000":
        name = f"all of {st}"
    elif state == "08" and county in CO_COUNTIES:
        name = f"{CO_COUNTIES[county]} County"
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
