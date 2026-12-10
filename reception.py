"""Reception scorecard: how well each antenna placement hears, so setups can be compared side by side.

A placement is a name and the time it started (config.json "placements"); it lasts until the next one starts.
It also keeps where home was ("home", "region"): switching state in the web UI starts a new placement there.
For each placement, on one frequency, this counts what was decoded and for how long the radio was listening.

Listening time comes from Direwolf's own log (start.sh tees it to logs/direwolf.log). Direwolf runs with -a 5, so it
prints an audio-statistics line every 5 s while it runs; the log has no timestamps, but its decoded packets are the
ones in packets.jsonl, which do. Lining the two up dates every statistics line, so the time between two packets is
known to have been listened to (or not: laptop asleep, Direwolf stopped). The same lines give each packet's
"audio level = 48(11/12)": overall level, then mark/space tone levels.

That dating can't place a whole Direwolf session in which nothing was decoded, so the server also keeps its own record
from now on: logs/listening.jsonl, one line a minute while listening (tuned frequency, input level, radio connected or
not). Where it exists it is used instead.

The transmitter actually heard is the last digipeater that repeated a packet, or the station itself when nothing
did. That is what the antenna reached, so its distance is the honest measure of range.
"""
import json
import os
import re
import statistics
from bisect import bisect_right

STAT_SECS = 5  # Direwolf -a 5
MINUTE = 60     # listening.jsonl: one line a minute
# Until the user names placements in the web UI (and again after Clear): one setup covering everything
DEFAULT_PLACEMENTS = [{"name": "Current setup", "start": 0}]
LEVEL = re.compile(r"^(?:Digipeater (\S+)(?: \(probably (\S+)\))?|(\S+)) audio level = (\d+)\((\d+)/(\d+)\)")
STAT = re.compile(r"^ADEVICE\d: .*receive audio levels CH0 (\d+)")
PKT = re.compile(r"^\[\d\.\d\] (.*)$")
CALL = re.compile(r"^[A-Z]{1,2}\d[A-Z]{1,4}(-\d{1,2})?$")  # a real callsign, not an alias like WIDE1 or TEMP1
LOOKAHEAD = 3000  # log packets to search ahead for each logged one


def norm(raw):
    """A packet as both logs can agree on: Direwolf's log stars only the last used hop and shows CR as <0x0d>."""
    return raw.replace("*", "").replace("<0x0d>", "").replace("\r", "").strip()


class DirewolfLog:
    """logs/direwolf.log, read incrementally: 'S' statistics lines, 'R' restarts, ('P', packet, heard_from, levels)."""

    def __init__(self, path):
        self.path = path
        self.reset()

    def reset(self):
        self.pos, self.events, self.level = 0, [], None

    def update(self):
        try:
            size = os.path.getsize(self.path)
        except OSError:
            return self.events
        if size < self.pos:  # truncated or replaced: start over
            self.reset()
        with open(self.path, "rb") as f:
            f.seek(self.pos)
            data = f.read()
        end = data.rfind(b"\n") + 1  # leave a half-written line for next time
        self.pos += end
        for line in data[:end].decode("utf-8", "replace").splitlines():
            if line.startswith("Reading config file"):
                self.events.append("R")
            elif STAT.match(line):
                self.events.append("S")
            elif m := LEVEL.match(line):
                self.level = (m[2] or m[1] or m[3], int(m[4]), int(m[5]), int(m[6]))
            elif (m := PKT.match(line)) and self.level:
                self.events.append(("P", norm(m[1]), *self.level))
                self.level = None
        return self.events


def match(events, pkts):
    """Pair logged packets (ts order) with the Direwolf log's: {packet index: event index}. Packets heard while
    Direwolf wasn't logging (or before the log began) are skipped over."""
    where = [i for i, e in enumerate(events) if e != "S" and e != "R"]
    out, j = {}, 0
    for k, p in enumerate(pkts):
        n = norm(p["raw"])
        for w in range(j, min(len(where), j + LOOKAHEAD)):
            if events[where[w]][1] == n:
                out[k] = where[w]
                j = w + 1
                break
    return out


def stat_times(events, anchors, end):
    """Date the statistics lines that can be dated. anchors: [(event index, ts)] in order; end: the log's mtime,
    when its last line was written. Between two dated packets, the lines up to the first restart follow the earlier
    packet and the run after the last restart leads up to the later one. Whole sessions between two restarts with no
    packet in them can't be placed in time and are left out (counting them would pile hours onto the wrong days)."""
    times = []
    bounds = [(-1, None)] + anchors + [(len(events), end)]
    for (a, ta), (b, tb) in zip(bounds, bounds[1:]):
        runs = [[]]
        for i in range(a + 1, b):
            if events[i] == "R":
                runs.append([])
            elif events[i] == "S":
                runs[-1].append(i)
        fwd = len(runs[0]) if ta is not None else 0
        back = len(runs[-1]) if ta is None or len(runs) > 1 else 0
        if ta is not None and tb is not None:  # never more time than the gap holds
            fwd = min(fwd, int((tb - ta) / STAT_SECS))
            back = min(back, int((tb - ta) / STAT_SECS) - fwd)
        times += [ta + STAT_SECS * (k + 1) for k in range(fwd)]
        times += [tb - STAT_SECS * (back - k) for k in range(back)]
    return sorted(times)


def minute_times(path):
    """logs/listening.jsonl, the server's own record (a line a minute while listening): [(ts, freq)] for the minutes
    the radio was connected. Exact, so it replaces the Direwolf-log dating from its first line on."""
    out = []
    try:
        with open(path) as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if not r.get("dead"):
                    out.append((r["ts"], r.get("freq")))
    except OSError:
        pass
    return out


def heard_from(p, ev):
    """The transmitter whose signal was decoded: Direwolf's own attribution when the packet is in its log ("probably
    N0SZ-2" for an alias hop), else the last used hop in the path, else the source itself."""
    if ev and CALL.match(ev[2] or ""):
        return ev[2]
    hops = p["raw"].partition(":")[0].split(",")[1:]
    used = [h.rstrip("*") for h in hops if h.endswith("*")]
    if not used:
        return p["from"]
    return used[-1] if CALL.match(used[-1]) else None  # an alias with no named digipeater: unknown


def placements_of(cfg):
    """Placements in start order. Each may carry "home" ([lat, lon] the radio was at) and "region" (state code), so
    distances and the map's reach lines are measured from where that placement was, not from today's home."""
    pl = cfg.get("placements") or DEFAULT_PLACEMENTS
    return sorted(({"name": str(x["name"]), "start": float(x["start"]),
                    **{k: x[k] for k in ("home", "region") if x.get(k)}} for x in pl), key=lambda x: x["start"])


def scorecard(records, log, minutes_path, cfg, freq, now):
    """records: every in-memory record (ts order); log: a DirewolfLog; minutes_path: listening.jsonl.
    -> the scorecard for one frequency."""
    events = log.update()
    pkts = [r for r in records if r.get("cat") not in ("voice", "morse", "train", "eas") and ">" in r["raw"]]
    pairs = match(events, pkts)
    anchors = sorted((e, pkts[k]["ts"]) for k, e in pairs.items())
    # drop anchors that go back in time (a packet matched out of order would scramble the dating)
    mono = []
    for e, t in anchors:
        if not mono or t >= mono[-1][1]:
            mono.append((e, t))
    try:
        end = os.path.getmtime(log.path)
    except OSError:
        end = now
    minutes = minute_times(minutes_path)
    exact_from = minutes[0][0] - MINUTE if minutes else float("inf")
    first = records[0]["ts"] - 3600 if records else float("inf")  # nothing from before the log was cleared
    times = [t for t in stat_times(events, mono, end) if first <= t < exact_from]

    # what the radio was tuned to at a moment: the nearest logged event's frequency (the dropdown's, after the last)
    marks = sorted((r["ts"], r.get("freq")) for r in records if r.get("freq"))
    marks.append((now, cfg.get("freq")))
    mts = [t for t, _ in marks]

    def tuned(t):
        i = bisect_right(mts, t)
        if i == 0:
            return marks[0][1]
        if i == len(marks) or t - mts[i - 1] <= mts[i] - t:
            return marks[i - 1][1]
        return marks[i][1]

    places = placements_of(cfg)
    starts = [p["start"] for p in places]
    which = lambda t: max(0, bisect_right(starts, t) - 1)
    out = [{**p, "end": places[i + 1]["start"] if i + 1 < len(places) else None, "secs": 0, "decodes": 0, "packets": 0,
            "by_cat": {}, "direct": 0, "stations": set(), "levels": [], "tones": [], "sources": {}}
           for i, p in enumerate(places)]
    hours = {}
    for t, f, secs in [(t, tuned(t), STAT_SECS) for t in times] + [(t, f, MINUTE) for t, f in minutes]:
        hours[f] = hours.get(f, 0) + secs / 3600
        if f == freq:
            out[which(t)]["secs"] += secs
    for r in records:
        if r.get("freq") != freq:
            continue
        o = out[which(r["ts"])]
        o["decodes"] += 1
        o["by_cat"][r["cat"]] = o["by_cat"].get(r["cat"], 0) + 1
    for k, p in enumerate(pkts):
        if p.get("freq") != freq:
            continue
        o, ev = out[which(p["ts"])], events[pairs[k]] if k in pairs else None
        o["packets"] += 1
        o["stations"].add(p["from"])
        src = heard_from(p, ev)
        if src == p["from"] and src:
            o["direct"] += 1
        if ev:
            o["levels"].append(ev[3])
            o["tones"].append((ev[4] + ev[5]) / 2)
        if src:
            s = o["sources"].setdefault(src, {"call": src, "n": 0, "levels": [], "direct": False, "lat": None, "lon": None})
            s["n"] += 1
            s["direct"] |= src == p["from"]  # heard straight from the station at least once
            if ev:
                s["levels"].append(ev[3])
            if src == p["from"] and p.get("lat") is not None:  # where it was when heard (mobiles move)
                s["lat"], s["lon"] = p["lat"], p["lon"]
    med = lambda xs: round(statistics.median(xs), 1) if xs else None
    for o in out:
        o["stations"] = len(o["stations"])
        o["n_levels"] = len(o["levels"])
        o["level"], o["tone"] = med(o.pop("levels")), med(o.pop("tones"))
        for s in o["sources"].values():
            s["level"] = med(s.pop("levels"))
        o["sources"] = sorted(o["sources"].values(), key=lambda s: -s["n"])
    return {"freq": freq, "placements": out, "freqs": {f: round(h, 1) for f, h in hours.items() if f},
            "log": {"packets": len(pkts), "matched": len(pairs), "exact_from": minutes[0][0] if minutes else None}}
