#!/usr/bin/env python3
"""Live radio decoder map: APRS, packet radio and EAS alerts from Direwolf's KISS TCP port,
railroad end-of-train telemetry and Morse code IDs from the same audio, served as a Leaflet web map.
Voice transmissions are transcribed (Omarchy's voxtype / Whisper) into a separate chat-log page at /voice."""
import argparse
import contextlib
import csv
import gzip
import io
import json
import math
import os
import queue
import re
import select
import shutil
import socket
import subprocess
import threading
import time
import urllib.request
from bisect import bisect_left, bisect_right
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from operator import itemgetter
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

import aprslib
import numpy as np
import yaml

import reception
import regions
import same

try:
    import eot
except ImportError as e:  # numpy missing: everything else still works
    eot = None
    print(f"railroad EOT decoder disabled: {e}")

try:
    import tones
except ImportError as e:
    tones = None
    print(f"tone decoders (DTMF, CTCSS, DCS) disabled: {e}")

try:
    import sstv
except ImportError as e:
    sstv = None
    print(f"SSTV decoder disabled: {e}")

try:
    import morse
except ImportError as e:
    morse = None
    print(f"Morse decoder disabled: {e}")

try:
    import voice
except ImportError as e:
    voice = None
    print(f"voice transcription disabled: {e}")

try:
    import squelch
except ImportError as e:  # then the speaker falls back to a plain PipeWire loopback, hiss and all
    squelch = None
    print(f"software squelch disabled: {e}")

HERE = Path(__file__).parent
LOG = HERE / "packets.jsonl"
TRANSCRIPTS = HERE / "transcripts.jsonl"  # voice log, one transcribed transmission per line
TRANSCRIPT_REFINEMENTS = HERE / "transcript-refinements.jsonl"  # append-only corrections to that log
CLIPS = HERE / "logs" / "voice"            # the audio of each transcribed transmission
SSTV_DIR = HERE / "logs" / "sstv"          # decoded SSTV pictures
KEEP_PICTURES = 200
TONE_EVERY = 30 * 60  # log a frequency's CTCSS tone / DCS code at most this often (it's on every transmission)
LISTEN_LOG = HERE / "logs" / "listening.jsonl"  # a line a minute while listening, for the reception scorecard
DW_LOG = HERE / "logs" / "direwolf.log"    # start.sh tees Direwolf's output here
KEEP_CLIPS = 300
CONFIG = HERE / "config.json"  # UI settings shared by every browser, e.g. {"home": [lat, lon]}
DW_SHARE = Path("/usr/share/direwolf")
FEND, FESC, TFEND, TFESC = 0xC0, 0xDB, 0xDC, 0xDD
MOBILE_SYMBOLS = set(">kuvjUb<[RafPO^'Xs Y=e")
DUP_WINDOW = 30  # seconds; same source + info heard again (e.g. via a digipeater)
PACKET_LIMIT = 50_000
RECENT_PACKETS = 500
HISTORY_PAGE = 2_000

stations = {}  # callsign or object name -> station dict
station_packets = {}  # station name -> last packet ID that changed its station record
packets = []   # packet log, newest last
seq = 0        # increments per packet so clients can fetch only new ones
state_epoch = time.time_ns()  # changes when packet history is cleared or the process restarts
ops_revision = 0
operator_revisions = {}  # base callsign -> last operator cache revision
operator_reset_revision = 0
lock = threading.Lock()
FREQ = "144.390 MHz"
# running state shown in the UI; None = unavailable
decoders = {"direwolf": False, "eot": False if eot else None, "morse": False if morse else None,
            "tones": False if tones else None, "sstv": False if sstv else None,
            "voice": False if voice and shutil.which("voxtype") else None}
transcripts = []  # voice log entries, newest last; "id" increments like packet seq
listening = threading.Event()  # cleared by the web UI's Stop button: decoders release the audio, nothing is logged
listening.set()
cleared_at = 0.0  # transmissions that started before the last Clear are dropped when Whisper finishes them
AUDIO_SOURCE = "alsa_input.pci-0000_00_1f.3.analog-stereo"
SPEAKER = "alsa_output.pci-0000_00_1f.3.analog-stereo"  # start.sh loops the radio audio to it
live_voice = {}  # transmissions still being transcribed: key -> {"key", "ts", "text", "freq", "secs"}
SQUELCH = 3       # software squelch level for the speaker, 0 (off) to squelch.MAX_LEVEL; saved in config.json
HISS = 0          # how hard the speaker softens the hiss, 0 (off) to 10; saved in config.json
EFFECTS = True    # both at once: off plays the radio as is, keeping the two levels for when it's back on
BOOST = 0         # speaker volume boost, 0 (none) to 10 (+30 dB); applies with the effects on or off
INPUT_DEFAULT = 24  # capture volume %, as start.sh sets it: RMS ~3,700 and no clipping with the radio's knob as set
input_cache = {"at": 0.0, "pct": None}  # capture volume of the radio jack, read from PipeWire at most every 5 s
speaker = None    # squelch.Speaker, made in main()
# Radio watchdog. The jack has no plug detection (PipeWire reports the port's availability as "unknown"), so a pulled
# cable or a dead radio only shows in the audio. The user wants the alarm only for absolutely zero input, not for a
# quiet channel: with the radio's squelch off its hiss alone reads RMS ~2,800 (input 32%, 2026-11-25), and even a strong
# FM carrier's near-silence stays well above DEAD_RMS. No audio from the jack at all counts too.
ALARM = True       # sound an alarm on the laptop speaker when the input is dead; saved in config.json as "alarm"
DEAD_RMS = 10      # a second of input below this is no input at all
DEAD_SECS = 5      # dead this long = disconnected: one loud run of beeps
BLAST_SECS = 10    # dead this long: a continuous siren, speaker unmuted at 100%, until the input is back or alarm off
radio = {"rms": None, "bad_since": None}
# Flight overlay for airband listening: ADS-B positions from free community feeds (internet, not the radio).
# Both give readsb aircraft records, under the list key given; the second is a fallback. Measured 2026-11-16: adsb.fi
# answered every request in ~0.4 s; adsb.lol timed out (8 s) on ~40% and sometimes answered 429. airplanes.live now
# answers 403 unless you email them about your project.
ADSB_FEEDS = [("https://opendata.adsb.fi/api/v2/lat/{lat}/lon/{lon}/dist/{nm}", "aircraft"),
              ("https://api.adsb.lol/v2/point/{lat}/{lon}/{nm}", "ac")]
ADSB_NM = 60       # radius around home: covers DEN, APA and the approach paths
ADSB_CACHE = 5     # seconds; every open browser shares one fetch
ADSB_STALE = 60    # seconds to keep showing the last good list while every feed fails, rather than blanking the map
adsb = {"at": 0.0, "body": b"", "good": None, "lock": threading.Lock()}
# Where a clicked plane came from and is going. Origin: where its own track (adsb.lol trace history) last left the
# ground. Destination: the scheduled route for its callsign (vradarserver standing data), but only the leg that starts
# where it actually took off, or, if the takeoff wasn't seen, a leg it is plausibly flying. Flight numbers are reused
# across legs and the route data goes stale, so an unconfirmed route is dropped rather than shown wrong.
TRACE_URL = "https://globe.adsb.lol/data/traces/{last2}/trace_full_{hex}.json"
ROUTE_URL = "https://vrs-standing-data.adsb.lol/routes/{pre}/{call}.json"
AIRPORTS_URL = "https://davidmegginson.github.io/ourairports-data/airports.csv"
AIRPORTS = HERE / "airports.json"  # cached subset of OurAirports: [code, iata, name, city, lat, lon]
airports = []
route_cache = {}  # ("trace", hex) or ("sched", callsign) -> (fetched at, data)
# Front Range airports an arrival may be descending into, for a "probably landing at" guess when no route is known:
# code -> (field elevation ft, the kinds of aircraft that land there; kinds as the web UI classifies them). Airliners
# go to DEN (or COS), small planes and business jets to the GA fields, military to Buckley. KCFO is the renamed KFTG.
GA = {"private", "charter"}
LOCAL_FIELDS = {"KDEN": (5434, {"airline", "cargo"}), "KCOS": (6187, {"airline", "cargo", "military"} | GA),
                "KAPA": (5885, GA), "KBJC": (5673, GA), "KCFO": (5512, GA), "KFTG": (5512, GA),
                "KFNL": (5016, GA), "KGXY": (4697, GA), "KLMO": (5055, GA), "KEIK": (5130, GA),
                "KBKF": (5662, {"military"})}


def load_symbols():
    """Map (table, code) -> name from Direwolf's copy of the APRS symbol spec."""
    names = {}
    try:
        text = (DW_SHARE / "symbolsX.txt").read_text(errors="replace")
    except OSError:
        return names
    for line in text.splitlines():
        m = re.match(r"^/(.) +\S+ +([^\\]*)\\(.) +\S+ +(.*)$", line)
        if m:
            names[("/", m[1])] = re.sub(r"\s*\(.*?\)", "", m[2]).strip().title()
            names[("\\", m[3])] = re.sub(r"^#\s*|\s*\(.*?\)", "", m[4]).strip().title()
    return names


def load_devices():
    """Load the tocall and Mic-E device tables Direwolf ships."""
    try:
        d = yaml.safe_load((DW_SHARE / "tocalls.yaml").read_text())
    except (OSError, yaml.YAMLError):
        return [], [], []
    tocalls = sorted(d.get("tocalls", []), key=lambda t: -len(t["tocall"].rstrip("?")))
    return tocalls, d.get("mice", []), d.get("micelegacy", [])


SYMBOLS = load_symbols()

# Operator lookups from the public FCC license record (US callsigns only, via callook.info).
# Kept: name, licence class, person/club, city and state. Street address and coordinates are dropped.
OPS_FILE = HERE / "operators.json"
US_CALL = re.compile(r"^[AKNW][A-Z]?\d[A-Z]{1,3}$")
OPS_TTL = 30 * 86400
ops = json.loads(OPS_FILE.read_text()) if OPS_FILE.exists() else {}
ops_pending = set()
ops_cv = threading.Condition()


def base_call(call):
    return (call or "").split("-")[0].upper()


def want_operator(call):
    """Queue a lookup if this is a US callsign we haven't looked up recently."""
    b = base_call(call)
    if not US_CALL.match(b) or b in ops_pending:
        return
    if b in ops and time.time() - ops[b].get("ts", 0) < OPS_TTL:
        return
    with ops_cv:
        ops_pending.add(b)
        ops_cv.notify()


def lookup_operator(call):
    req = urllib.request.Request(f"https://callook.info/{quote(call)}/json", headers={"User-Agent": "Walkie-Bud/1.0"})
    with urllib.request.urlopen(req, timeout=15) as r:
        d = json.load(r)
    if d.get("status") != "VALID":
        return {"ts": time.time(), "found": False}
    name = d.get("name") or ""
    if "," in name and d.get("type") != "CLUB":  # "LAST, FIRST M" -> "First M Last"
        last, _, first = name.partition(",")
        name = f"{first.strip()} {last.strip()}"
    city = re.sub(r"\s+\d{5}(-\d{4})?$", "", d.get("address", {}).get("line2", "")).strip()
    city = ", ".join(x.strip().title() if len(x.strip()) > 2 else x.strip() for x in city.split(","))
    return {"ts": time.time(), "found": True, "name": name.title(), "type": d.get("type", "").title(),
            "class": (d.get("current") or {}).get("operClass", "").title(), "city": city,
            "since": (d.get("otherInfo") or {}).get("grantDate")}


def ops_loop():
    global ops_revision
    while True:
        with ops_cv:
            while not ops_pending:
                ops_cv.wait()
            call = next(iter(ops_pending))
        try:
            info = lookup_operator(call)
        except (OSError, ValueError) as e:
            print(f"operator lookup {call}: {e}")
            time.sleep(60)  # offline or service down; try again later
            continue
        with ops_cv:
            ops[call] = info
            ops_revision += 1
            operator_revisions[call] = ops_revision
            ops_pending.discard(call)
            OPS_FILE.write_text(json.dumps(ops, indent=1))
        time.sleep(1.5)  # be polite to the free service
TOCALLS, MICE, MICE_LEGACY = load_devices()


def device_name(e):
    return " ".join(x for x in (e.get("vendor"), e.get("model")) if x and x != "Unknown") or None


def identify(p):
    """Return (device name, comment with Mic-E device codes stripped)."""
    comment = p.get("comment") or ""
    if p.get("format") == "mic-e":
        if comment[:1] in ("`", "'"):
            body = comment[1:]
            for e in MICE:
                if body.endswith(e["suffix"]):
                    return device_name(e), body[:-len(e["suffix"])].strip()
            return None, body.strip()
        for e in MICE_LEGACY:
            pre, suf = e.get("prefix", ""), e.get("suffix", "")
            if comment.startswith(pre) and comment.endswith(suf):
                return device_name(e), comment[len(pre):len(comment) - len(suf) or None].strip()
        return None, comment.strip()
    to = p.get("to", "")
    for e in TOCALLS:
        pat = e["tocall"]
        if len(to) >= len(pat.rstrip("?")) and all(c == "?" or c == t for c, t in zip(pat, to)):
            return device_name(e), comment.strip()
    return None, comment.strip()


def parse_telemetry(info):
    m = re.match(r"T#(\w+),([^,]*),([^,]*),([^,]*),([^,]*),([^,]*),?([01]{0,8})", info)
    if not m:
        raise ValueError("bad telemetry")
    vals = []
    for v in m.groups()[1:6]:
        try:
            vals.append(float(v))
        except ValueError:
            vals.append(None)
    return {"format": "telemetry", "telemetry": {"seq": m[1], "vals": vals, "bits": m[7]}}


def parse(raw):
    """aprslib.parse plus the formats it lacks (items, telemetry reports)."""
    head, _, info = raw.partition(b":")
    try:
        return aprslib.parse(raw)
    except Exception as e:
        err = e
    base = {"from": head.split(b">")[0].decode("latin-1"),
            "to": head.split(b">")[1].split(b",")[0].decode("latin-1") if b">" in head else "",
            "path": [h.decode("latin-1") for h in head.split(b",")[1:]]}
    text = info.decode("latin-1")
    try:
        if text.startswith(")"):
            m = re.match(r"\)(.{3,9}?)([!_])", text)
            pos = aprslib.parse(head + b":!" + text[m.end():].encode("latin-1"))
            pos.update(base, format="item", object_name=m[1], alive=m[2] == "!")
            return pos
        if text.startswith("T#"):
            return {**base, **parse_telemetry(text)}
    except Exception:
        pass
    return {**base, "format": "unknown", "error": str(err)}


def classify(p):
    fmt = p.get("format")
    sym = (p.get("symbol_table"), p.get("symbol"))
    table = "/" if sym[0] == "/" else "\\"
    if p.get("mtype") and "emergency" in p["mtype"].lower():
        return "emergency"
    if fmt in ("message",):
        if p.get("response") in ("ack", "rej"):
            return "ack"
        addr = (p.get("addresse") or "").upper()
        if addr.startswith("NWS") or addr.startswith("SKY"):
            return "alert"
        return "message"
    if fmt == "bulletin":
        return "bulletin"
    if fmt in ("telemetry", "telemetry-message"):
        return "telemetry"
    if fmt in ("object", "item"):
        return "object"
    if fmt == "status":
        return "status"
    if fmt == "wx" or p.get("weather") or sym == ("/", "_") or (table == "\\" and sym[1] == "_"):
        return "weather"
    if p.get("latitude") is not None:
        if sym[1] in ("#", "&"):
            return "infrastructure"
        if fmt == "mic-e" or sym[1] in MOBILE_SYMBOLS or (p.get("speed") or 0) > 1:
            return "mobile"
        return "fixed"
    return "other"


FIELDS = ("from", "name", "to", "via", "format", "comment", "device", "symbol", "symbol_table", "symbol_name",
          "lat", "lon", "speed", "course", "alt", "mtype", "weather", "status", "message", "addressee", "msgno",
          "response", "bid", "alive", "telemetry", "tparm", "tunit", "teqns", "phg_range", "gated_by", "error",
          "eas", "eot", "morse", "voice", "dtmf", "tone", "sstv")
CALLSIGN = re.compile(r"\b[A-Z]{1,2}\d[A-Z]{1,4}\b")


def blank(ts, raw, cat, name, **kw):
    """A record for something that isn't an APRS packet, with every field the UI reads present."""
    rec = {"ts": ts, "raw": raw, "info": raw.partition(":")[2], "cat": cat, **dict.fromkeys(FIELDS)}
    rec.update({"name": name, "via": "direct", **kw})
    rec.setdefault("from", name)
    return rec


def describe_eas(text, ts):
    """Direwolf wraps each decoded SAME header as EAS>APDWxx:{DE<header>."""
    hdr = text.partition(":")[2][3:]
    s = same.parse(hdr, ts)
    if s is None:
        return blank(ts, text, "other", "EAS", format="eas", error="unrecognised SAME header")
    if s["end"]:
        return blank(ts, text, "eas", "EAS", format="eas", eas=s)
    return blank(ts, text, "eas", f"EAS {s['sender']}", format="eas", eas=s)


def describe_frame(raw, ftype, ts):
    """Non-APRS AX.25 frame: packet BBS / Winlink / node traffic."""
    text = raw.decode("latin-1")
    head, _, info = text.partition(":")
    src, _, rest = head.partition(">")
    path = rest.split(",")
    return blank(ts, text, "packet", src, to=path[0], format=ftype, message=info.strip() or None,
                 via=next((h.rstrip("*") for h in reversed(path[1:]) if h.endswith("*")), "direct"))


def describe_eot(bits, ts):
    f = eot.fields(bits) if eot else None
    if f is None:
        return blank(ts, f"EOT:{bits}", "other", "EOT", format="eot", error="numpy not installed")
    return blank(ts, f"EOT {f['unit']}:{bits}", "train", f"EOT {f['unit']}", format="eot", eot=f)


def describe_morse(r):
    """A decoded Morse transmission, filed under the first callsign in it (usually a repeater's ID)."""
    m = CALLSIGN.search(r["text"])
    return blank(r["ts"], f"CW {r.get('freq') or '?'}: {r['text']}", "morse", m.group() if m else "CW",
                 format="morse", message=r["text"], morse={k: r.get(k) for k in ("text", "freq", "wpm", "hz")})


def describe_dtmf(r):
    return blank(r["ts"], f"DTMF {r.get('freq') or '?'}: {r['text']}", "dtmf", r["text"], format="dtmf",
                 message=r["text"], dtmf={k: r.get(k) for k in ("text", "freq")})


def describe_tone(r):
    return blank(r["ts"], f"TONE {r.get('freq') or '?'}: {r['tone']}", "tone", r["tone"], format="tone",
                 message=r["tone"], tone={k: r.get(k) for k in ("tone", "freq", "secs")})


def describe_sstv(r):
    return blank(r["ts"], f"SSTV {r.get('freq') or '?'}: {r['mode']} picture", "sstv", r["mode"], format="sstv",
                 message=f"{r['mode']} picture", sstv={k: r.get(k) for k in ("mode", "image", "lock", "freq")})


SIGN_OFF = re.compile(r"\b(?:this is|de|it's|from)[\s,]+([A-Z]{1,2}\d[A-Z]{1,4})\b", re.I)


def speakers(text):
    """(speaker, called) callsigns in a voice transmission. Hams say "W0CRA, this is KD0QRS"; without a "this is",
    the last callsign said is taken as the speaker's own, since stations sign with their call."""
    calls = CALLSIGN.findall(text)
    m = SIGN_OFF.search(text)
    me = m.group(1).upper() if m else (calls[-1] if calls else None)
    return me, next((c for c in calls if c != me), None)


def describe_voice(r):
    """A transcribed voice transmission, filed under the callsign of whoever is talking (if they said it)."""
    me, called = speakers(r["text"])
    return blank(r["ts"], f"VOICE {r.get('freq') or '?'}: {r['text']}", "voice", me or "Voice", to=called,
                 format="voice", message=r["text"], voice={k: r.get(k) for k in ("text", "freq", "secs", "clip", "tone")})


def from_log(r):
    """Turn one packets.jsonl line back into a record, with the frequency it was heard on (None if logged
    before frequencies were recorded)."""
    if r.get("kind") == "eot":
        rec = describe_eot(r["bits"], r["ts"])
    elif r.get("kind") == "morse":
        rec = describe_morse(r)
    elif r.get("kind") == "voice":
        rec = describe_voice(r)
    elif r.get("kind") in ("dtmf", "tone", "sstv"):
        rec = {"dtmf": describe_dtmf, "tone": describe_tone, "sstv": describe_sstv}[r["kind"]](r)
    elif r.get("ftype"):
        rec = describe_frame(r["raw"].encode("latin-1"), r["ftype"], r["ts"])
    else:
        rec = describe(r["raw"].encode("latin-1"), r["ts"])
    rec["freq"] = r.get("freq")
    return rec


def describe(raw, ts):
    """Parse one packet into the flat record the web UI uses."""
    if raw.partition(b":")[2].startswith(b"{DE"):
        return describe_eas(raw.decode("latin-1"), ts)
    p = parse(raw)
    if p.get("format") == "thirdparty" and isinstance(p.get("subpacket"), dict):
        inner = p["subpacket"]
        inner["gated_by"] = p.get("from")
        p = inner
    cat = classify(p)
    device, comment = identify(p)
    wx = p.get("weather")
    if wx is not None and "wind_speed" not in wx and p.get("speed") is not None:
        wx["wind_speed"] = p["speed"] / 3.6  # position-weather carries wind in course/speed
        wx["wind_direction"] = p.get("course")
        p.pop("speed", None)
        p.pop("course", None)
    text = raw.decode("latin-1")
    sym = p.get("symbol")
    table = "/" if p.get("symbol_table") == "/" else "\\"
    via = next((h.rstrip("*") for h in reversed(p.get("path", [])) if h.endswith("*")
                and not re.match(r"(WIDE|TRACE|RELAY)\d", h)), None)
    return {"ts": ts, "raw": text, "info": text.partition(":")[2], "cat": cat,
            "from": p.get("from"), "name": (p.get("object_name") or "").strip() or p.get("from"),
            "to": p.get("to"), "via": via or "direct",
            "format": p.get("format"), "comment": comment, "device": device,
            "symbol": sym, "symbol_table": p.get("symbol_table"),
            "symbol_name": SYMBOLS.get((table, sym)) if sym else None,
            "lat": p.get("latitude"), "lon": p.get("longitude"),
            "speed": p.get("speed"), "course": p.get("course"), "alt": p.get("altitude"),
            "mtype": p.get("mtype"), "weather": wx, "status": p.get("status"),
            "message": p.get("message_text"), "addressee": (p.get("addresse") or "").strip() or None,
            "msgno": p.get("msgNo"), "response": p.get("response"), "bid": p.get("bid"),
            "alive": p.get("alive"), "telemetry": p.get("telemetry"),
            "tparm": p.get("tPARM"), "tunit": p.get("tUNIT"), "teqns": p.get("tEQNS"),
            "phg_range": p.get("phg_range"), "gated_by": p.get("gated_by"), "error": p.get("error")}


def is_dup(rec, recent):
    return any(q["from"] == rec["from"] and q["info"] == rec["info"] and rec["ts"] - q["ts"] < DUP_WINDOW
               for q in recent)


def ingest(rec):
    global seq
    cat, name, ts = rec["cat"], rec["name"], rec["ts"]
    with lock:
        rec["dup"] = dup = is_dup(rec, packets[-60:])
        seq += 1
        rec["id"] = seq
        packets.append(rec)
        del packets[:-PACKET_LIMIT]
        # end-of-alert markers aren't a station, nor is speech that names no callsign
        if dup or (rec.get("eas") or {}).get("end") or (cat == "voice" and name == "Voice") or cat in ("dtmf", "tone", "sstv"):
            return rec
        st = stations.setdefault(name, {"call": name, "trail": [], "count": 0, "cat": cat})
        station_packets[name] = seq
        # messages, status and telemetry come from a station but don't say what kind it is
        if cat not in ("message", "ack", "bulletin", "alert", "telemetry", "status", "other", "voice", "morse"):
            st["cat"] = cat
        st["count"] += 1
        if cat != "object":
            want_operator(name)
        st["last"] = ts
        st["raw"] = rec["raw"]
        st["via"] = rec["via"]
        if cat == "object":
            st["owner"] = rec["from"]
        for k in ("comment", "symbol", "symbol_table", "symbol_name", "speed", "course", "alt", "mtype",
                  "weather", "device", "status", "alive", "telemetry", "tparm", "tunit", "teqns", "phg_range",
                  "eas", "eot", "morse", "voice"):
            if rec.get(k) not in (None, ""):
                st[k] = rec[k]
        if rec["weather"]:
            st["wx_ts"] = ts
        if rec["lat"] is not None:
            st["lat"], st["lon"] = rec["lat"], rec["lon"]
            # [lat, lon, time, speed km/h, course]: one entry per beacon at a new spot
            pt = [round(rec["lat"], 5), round(rec["lon"], 5), round(ts), rec["speed"], rec["course"]]
            if not st["trail"] or st["trail"][-1][:2] != pt[:2]:
                st["trail"].append(pt)
                del st["trail"][:-200]
    return rec


U_FRAMES = {0x03: "UI", 0x2F: "SABM", 0x6F: "SABME", 0x43: "DISC", 0x0F: "DM", 0x63: "UA", 0x87: "FRMR",
            0xAF: "XID", 0xE3: "TEST"}
S_FRAMES = {0x01: "RR", 0x05: "RNR", 0x09: "REJ", 0x0D: "SREJ"}


def frame_type(ctrl):
    if not ctrl & 1:
        return "I"
    if ctrl & 3 == 1:
        return S_FRAMES.get(ctrl & 0x0F, "S")
    return U_FRAMES.get(ctrl & 0xEF, "U")


def ax25_to_tnc2(frame):
    """Convert a raw AX.25 frame to (TNC2 text bytes SRC>DST,PATH:info, frame type).
    Frame type is None for APRS (UI frames with no layer 3), else "I", "SABM", "UI" etc."""
    addrs, i = [], 0
    while i + 7 <= len(frame):
        a = frame[i:i + 7]
        call = bytes(b >> 1 for b in a[:6]).decode("ascii", "replace").strip()
        ssid = (a[6] >> 1) & 0x0F
        name = f"{call}-{ssid}" if ssid else call
        addrs.append((name, bool(a[6] & 0x80)))
        i += 7
        if a[6] & 0x01:
            break
    if len(addrs) < 2 or i >= len(frame):
        return None, None
    dst, src = addrs[0][0], addrs[1][0]
    path = [n + ("*" if used else "") for n, used in addrs[2:]]
    head = ">".join([src, ",".join([dst] + path)]).encode()
    if frame[i:i + 2] == b"\x03\xf0":
        return head + b":" + frame[i + 2:], None
    ftype = frame_type(frame[i])
    info = frame[i + 2:] if ftype in ("I", "UI") else b""  # control + PID, then data
    return head + b":" + info.replace(b"\r", b"\n"), ftype


def kiss_frames(sock):
    """Yield KISS data frames (still escaped) from a socket."""
    buf = bytearray()
    while True:
        data = sock.recv(4096)
        if not data:
            return
        for b in data:
            if b == FEND:
                if len(buf) > 1 and buf[0] & 0x0F == 0:
                    yield bytes(buf[1:])
                buf.clear()
            else:
                buf.append(b)


def unescape(frame):
    out, esc = bytearray(), False
    for b in frame:
        if esc:
            out.append(FEND if b == TFEND else FESC if b == TFESC else b)
            esc = False
        elif b == FESC:
            esc = True
        else:
            out.append(b)
    return bytes(out)


def kiss_loop(host, port):
    while True:
        try:
            with socket.create_connection((host, port), timeout=10) as s:
                s.settimeout(None)
                print(f"connected to KISS {host}:{port}")
                decoders["direwolf"] = True
                for frame in kiss_frames(s):
                    raw, ftype = ax25_to_tnc2(unescape(frame))
                    if raw is None:
                        continue
                    entry = {"ts": time.time(), "raw": raw.decode("latin-1")}
                    if ftype:
                        entry["ftype"] = ftype
                    log_and_ingest(entry)
        except OSError as e:
            print(f"KISS connection: {e}; retrying in 5s")
        decoders["direwolf"] = False
        time.sleep(5)


def log_and_ingest(entry):
    if not listening.is_set():  # stopped: Direwolf keeps decoding, but nothing is kept
        return
    entry.setdefault("freq", tuned_freq())
    rec = ingest(from_log(entry))
    with lock, LOG.open("a") as f:
        f.write(json.dumps(entry) + "\n")
    print(f"[{rec['cat']}{' dup' if rec['dup'] else ''}] {rec['raw']}")


def eot_loop(source):
    eot.listen(source, lambda bits, ts: log_and_ingest({"ts": ts, "kind": "eot", "bits": bits}),
               lambda ok: decoders.update(eot=ok), listening.is_set)


def morse_loop(source):
    morse.listen(source, lambda text, wpm, hz, ts: log_and_ingest(
        {"ts": ts, "kind": "morse", "text": text, "freq": tuned_freq(), "wpm": wpm, "hz": hz}),
        lambda ok: decoders.update(morse=ok), listening.is_set)


tone_now = {"tone": None}    # CTCSS tone / DCS code under the transmission being heard right now (tones.py)
recent_tones = []            # [(start, end, label)] of the last 10 minutes, for tagging voice transmissions
tone_logged = {}             # (freq, label) -> when it was last logged
sstv_now = {"sstv": None}    # (mode, share received) while an SSTV picture is coming in


def tones_loop(source):
    def dtmf(digits, ts):
        log_and_ingest({"ts": ts, "kind": "dtmf", "text": digits})

    def tone(label, start, secs):
        now = time.time()
        recent_tones.append((start, start + secs, label))
        recent_tones[:] = [t for t in recent_tones if t[1] > now - 600]
        key = (tuned_freq(), label)
        if now - tone_logged.get(key, 0) >= TONE_EVERY:  # once per frequency and tone, not on every transmission
            tone_logged[key] = now
            log_and_ingest({"ts": start, "kind": "tone", "tone": label, "secs": secs})
    tones.listen(source, dtmf, tone, lambda ok: decoders.update(tones=ok), listening.is_set, now=tone_now)


def tone_during(ts, secs):
    """The CTCSS tone or DCS code heard under a transmission from ts for secs, if any."""
    best = max(((min(e, ts + secs) - max(s, ts), label) for s, e, label in recent_tones), default=(0, None))
    return best[1] if best[0] >= min(1.0, secs / 2) else tone_now["tone"]


def sstv_loop(source):
    def picture(mode, data, ts, lock):
        SSTV_DIR.mkdir(parents=True, exist_ok=True)
        name = time.strftime("%Y%m%d-%H%M%S", time.localtime(ts)) + f"-{mode}.png"
        (SSTV_DIR / name).write_bytes(data)
        for old in sorted(SSTV_DIR.glob("*.png"))[:-KEEP_PICTURES]:
            old.unlink(missing_ok=True)
        log_and_ingest({"ts": ts, "kind": "sstv", "mode": mode, "image": name, "lock": round(lock, 2)})
    sstv.listen(source, picture, lambda ok: decoders.update(sstv=ok), listening.is_set, now=sstv_now)


def watch_loop(source):
    """Measure the jack's level twice a second, to notice when the radio goes dead or the audio stops."""
    rate, chunk = 8000, 4000  # half-second measurements
    while True:
        if not listening.is_set():  # stopped: release the audio like the decoders do
            radio.update(rms=None, bad_since=None)
            time.sleep(1)
            continue
        proc = subprocess.Popen(["parec", "-d", source, "--format=s16le", f"--rate={rate}", "--channels=1", "--raw",
                                 "--latency-msec=200"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        buf, last = b"", time.time()
        try:
            while listening.is_set():
                if not select.select([proc.stdout], [], [], 2)[0]:
                    break  # stalled
                data = os.read(proc.stdout.fileno(), 2 * chunk)
                if not data:
                    break
                buf, last = buf + data, time.time()
                while len(buf) >= 2 * chunk:
                    f = np.frombuffer(buf[:2 * chunk], "<i2").astype(np.float32)
                    buf = buf[2 * chunk:]
                    rms = float(np.sqrt(np.mean(f ** 2)))
                    radio["rms"] = round(rms)
                    radio["bad_since"] = (radio["bad_since"] or time.time() - chunk / rate) if rms < DEAD_RMS else None
        finally:
            proc.kill()
            proc.wait()
        if listening.is_set():  # no audio from the jack
            radio["rms"] = None
            radio["bad_since"] = radio["bad_since"] or last
            time.sleep(1)


def radio_dead():
    """Seconds the radio has seemed disconnected, counted from when the input went dead; 0 while it seems fine."""
    since = radio["bad_since"]
    gone = time.time() - since if since and listening.is_set() else 0
    return round(gone, 1) if gone >= DEAD_SECS else 0


def tone(hz, secs, amp=30000, rate=16000):
    """Near full-scale s16le sine; hz may be an array (a sweep)."""
    t = np.arange(int(secs * rate)) / rate
    phase = 2 * np.pi * np.cumsum(np.broadcast_to(hz, t.shape)) / rate
    return (amp * np.sin(phase)).astype("<i2").tobytes()


WARN = (tone(1000, 0.15) + tone(0, 0.08, 0)) * 6                        # the first, at DEAD_SECS
SIREN = tone(np.concatenate([np.linspace(600, 1400, 8000), np.linspace(1400, 600, 8000)]), 1.0)  # 1 s, looped


def alarm_loop():
    """While the alarm is on and the radio seems disconnected: loud beeps at DEAD_SECS, then from BLAST_SECS a siren
    with the laptop speaker unmuted at 100% (its volume and mute put back once the input returns or the alarm is off)."""
    pacat = ["pacat", f"--device={SPEAKER}", "--format=s16le", "--rate=16000", "--channels=1", "--raw"]
    warned, siren, restore = False, None, None
    while True:
        dead = radio_dead() if ALARM else 0
        if not dead or (siren and siren.poll() is not None):
            if siren:
                siren.kill()
                siren.wait()
                siren = None
            if restore and not dead:
                subprocess.run(["pactl", "set-sink-volume", SPEAKER, restore[0]], capture_output=True)
                subprocess.run(["pactl", "set-sink-mute", SPEAKER, restore[1]], capture_output=True)
                restore = None
            warned = warned and bool(dead)
            time.sleep(0.25)
            continue
        if not warned:
            warned = True
            try:
                subprocess.run(pacat, input=WARN, timeout=10, stderr=subprocess.DEVNULL)
            except (OSError, subprocess.TimeoutExpired):
                pass
            continue
        if dead < BLAST_SECS:
            time.sleep(0.25)
            continue
        if not siren:
            if not restore:
                vol = re.search(r"(\d+)%", subprocess.run(["pactl", "get-sink-volume", SPEAKER], capture_output=True,
                                                          text=True).stdout)
                muted = "yes" in subprocess.run(["pactl", "get-sink-mute", SPEAKER], capture_output=True, text=True).stdout
                restore = (f"{vol.group(1)}%" if vol else "50%", "1" if muted else "0")
            subprocess.run(["pactl", "set-sink-mute", SPEAKER, "0"], capture_output=True)
            subprocess.run(["pactl", "set-sink-volume", SPEAKER, "100%"], capture_output=True)
            try:
                siren = subprocess.Popen(pacat + ["--latency-msec=300"], stdin=subprocess.PIPE, stderr=subprocess.DEVNULL)
            except OSError:
                time.sleep(1)
                continue
        try:
            siren.stdin.write(SIREN)  # blocks at playback speed, so the loop checks about once a second
            siren.stdin.flush()
        except OSError:
            siren.kill()


def with_ops(t):
    """A voice log entry with the FCC record of who's talking and who they called, when known."""
    if "call" not in t:  # logged before speakers were recorded
        t["call"], t["to"] = speakers(t["text"])
    return {**t, "op": ops.get(base_call(t["call"])), "to_op": ops.get(base_call(t["to"]))}


def next_rev():
    """The voice log's change counter: an entry's "rev" is bumped when the large model rewrites it, so the voice log
    page, which asks for changes since the last rev it saw, picks up the better text."""
    return max((t["rev"] for t in transcripts), default=0) + 1


def add_transcript(entry, persist=False):
    with lock:
        if persist:
            if not listening.is_set() or entry["ts"] < cleared_at:
                if entry["clip"]:
                    (CLIPS / entry["clip"]).unlink(missing_ok=True)
                return None
            with TRANSCRIPTS.open("a") as f:
                f.write(json.dumps(entry) + "\n")
            entry["refining"] = True
        entry["id"] = (transcripts[-1]["id"] if transcripts else 0) + 1
        entry["rev"] = next_rev()
        transcripts.append(entry)
        del transcripts[:-1000]
    return entry["id"]


def load_transcripts():
    """Replay corrections over the voice log, including logs saved by older versions."""
    corrections = {}
    if TRANSCRIPT_REFINEMENTS.exists():
        with TRANSCRIPT_REFINEMENTS.open("r+b") as f:
            offset = 0
            for line in f:
                if not line.endswith(b"\n"):  # an interrupted append; future writes must start on a new record
                    f.truncate(offset)
                    break
                correction = json.loads(line)
                corrections[correction.pop("clip"), correction.pop("ts")] = correction
                offset += len(line)
    if TRANSCRIPTS.exists():
        with TRANSCRIPTS.open() as f:
            for line in f:
                entry = json.loads(line)
                entry.update(corrections.get((entry.get("clip"), entry["ts"]), {}))
                add_transcript(entry)
                if voice:  # keep recently heard looping broadcasts out of the new session's log
                    voice.recent.remember(entry.get("freq"), entry["text"], entry["ts"])


def refined(key, text):
    """voice.refiner's better transcript for voice log entry key = (id, clip): replace the quick one in memory and on
    disk. The quick text is kept as "draft"; '' means the large model found no words (the draft was likely noise), None
    that it gave up on this one (backlog)."""
    with lock:
        t = next((t for t in transcripts if (t["id"], t.get("clip")) == key), None)  # clip: ids restart after Clear
        if t is None:
            return
        t.pop("refining", None)
        t["rev"] = next_rev()
        if text is None:
            return
        update = {k: t[k] for k in ("text", "draft", "call", "to") if k in t}
        if text != t["text"]:
            call, to = speakers(text)
            update.update(draft=t["text"], text=text, call=call, to=to)
        update["model"] = voice.BEST
        record = (json.dumps({"clip": t["clip"], "ts": t["ts"], **update}) + "\n").encode()
        try:
            with TRANSCRIPT_REFINEMENTS.open("ab", buffering=0) as f:
                offset = f.tell()
                try:
                    if f.write(record) != len(record):
                        raise OSError("short write")
                except OSError:
                    f.truncate(offset)
                    raise
        except OSError as e:
            print(f"voice: could not save refined transcript: {e}")
            return
        t.update(update)
    for call in filter(None, (t["call"], t["to"])):
        want_operator(call)


def voice_loop(source):
    def partial(key, text, secs, ts, freq):
        with lock:
            if listening.is_set() and ts >= cleared_at:
                live_voice[key] = {"key": key, "ts": ts, "text": text, "freq": freq, "secs": secs,
                                   "call": speakers(text)[0]}

    def heard(text, clip, secs, ts, freq, key):
        with lock:
            live_voice.pop(key, None)
        if not listening.is_set() or ts < cleared_at:  # finished transcribing after Stop or Clear was pressed
            if clip:
                (CLIPS / clip).unlink(missing_ok=True)
            return
        entry = {"ts": ts, "text": text, "freq": freq, "secs": secs, "clip": clip}
        if tones and (pl := tone_during(ts, secs)):
            entry["tone"] = pl
        entry["call"], entry["to"] = speakers(text)
        for call in filter(None, (entry["call"], entry["to"])):
            want_operator(call)
        tid = add_transcript(dict(entry), persist=True)
        if tid is None:
            return
        log_and_ingest({**entry, "kind": "voice"})  # also in the main feed
        if not refine((tid, clip), clip, freq):
            refined((tid, clip), None)
        for old in sorted(CLIPS.glob("*.wav"))[:-KEEP_CLIPS]:
            old.unlink(missing_ok=True)
    refine = voice.refiner(CLIPS, refined)
    voice.listen(source, CLIPS, heard, lambda ok: decoders.update(voice=ok), tuned_freq, active=listening.is_set,
                 on_partial=partial)


def loopback(on=None):
    """Whether the radio audio plays on the speaker; with on=True/False, turn it on or off first. Through the
    software squelch when it's available, else a plain PipeWire loopback."""
    if speaker and on is None:
        return speaker.running
    mods = subprocess.run(["pactl", "list", "short", "modules"], capture_output=True, text=True).stdout
    ids = [ln.split()[0] for ln in mods.splitlines() if "module-loopback" in ln and f"source={AUDIO_SOURCE}" in ln]
    if speaker:
        for i in ids:  # never both: the radio would play twice
            subprocess.run(["pactl", "unload-module", i], capture_output=True)
        speaker.start() if on else speaker.stop()
        return speaker.running
    if on is False:
        for i in ids:
            subprocess.run(["pactl", "unload-module", i], capture_output=True)
        return False
    if on and not ids:
        subprocess.run(["pactl", "load-module", "module-loopback", f"source={AUDIO_SOURCE}", f"sink={SPEAKER}",
                        "latency_msec=50"], capture_output=True)
        return True
    return bool(ids)


STATUS_GROUPS = {"APRS": None, "packet": ("packet",), "EAS": ("eas",), "train": ("train",), "Morse": ("morse",),
                 "voice": ("voice",), "DTMF": ("dtmf",), "tone": ("tone",), "SSTV": ("sstv",)}


def status_loop():
    """A line in the terminal every minute, like Direwolf's level line, so every decoder shows it's alive."""
    while True:
        time.sleep(60)
        if not listening.is_set():
            print("[status] stopped from the web UI")
            continue
        try:
            LISTEN_LOG.parent.mkdir(exist_ok=True)
            with open(LISTEN_LOG, "a") as f:
                f.write(json.dumps({"ts": round(time.time()), "freq": tuned_freq(), "rms": radio["rms"],
                                    "dead": radio_dead() > 0, "direwolf": decoders["direwolf"]}) + "\n")
        except OSError as e:
            print(f"[status] can't write {LISTEN_LOG}: {e}")
        state = " ".join(f"{name} {'✓' if decoders[k] else '✗' if decoders[k] is False else '-'}"
                         for k, name in (("direwolf", "Direwolf"), ("eot", "train"), ("morse", "Morse"),
                                         ("tones", "tones"), ("sstv", "SSTV"), ("voice", "voice")))
        if voice and decoders["voice"] is not None:
            busy = "transcribing" if voice.whisper["busy"] else "idle"
            state += f" (Whisper {busy}, {voice.whisper['queued']} queued"
            if voice.whisper["refining"] or voice.whisper["refine_queued"]:
                state += f"; {voice.BEST} {voice.whisper['refine_queued'] + voice.whisper['refining']} to redo"
            state += ")"
        with lock:
            recent = [p for p in packets if time.time() - p["ts"] < 300 and not p["dup"]]
        heard = []
        for name, cats in STATUS_GROUPS.items():
            n = sum((p["cat"] in cats) if cats else
                    p["cat"] not in ("packet", "eas", "train", "morse", "voice", "dtmf", "tone", "sstv") for p in recent)
            heard.append(f"{n} {name}")
        print(f"[status] {time.strftime('%H:%M')} · tuned {tuned_freq()} · {state} · last 5 min: {', '.join(heard)}")


def input_volume(pct=None):
    """The radio jack's capture volume in %; with pct, set it first. Every decoder and the speaker read this input."""
    if pct is not None:
        subprocess.run(["pactl", "set-source-volume", AUDIO_SOURCE, f"{pct}%"], capture_output=True)
        input_cache.update(at=time.time(), pct=pct)
        if speaker:
            speaker.gate.relearn()  # the hiss level just changed with it
    elif time.time() - input_cache["at"] > 5:
        out = subprocess.run(["pactl", "get-source-volume", AUDIO_SOURCE], capture_output=True, text=True).stdout
        m = re.search(r"(\d+)%", out)
        input_cache.update(at=time.time(), pct=int(m.group(1)) if m else None)
    return input_cache["pct"]


def squelch_state():
    """For the web UI: level, whether the speaker gate is open, and how far the hiss has dropped right now (dB)."""
    if not speaker:
        return {"available": False}
    return {"available": True, "level": SQUELCH, "hiss": HISS, "effects": EFFECTS, "boost": BOOST,
            "input": input_volume(), "input_default": INPUT_DEFAULT, "boost_db": squelch.BOOST_DB, "step_db": squelch.STEP_DB, "running": speaker.active,
            **speaker.gate.state}


dw_log = reception.DirewolfLog(DW_LOG)
card_cache = {}  # (freq, what it depends on) -> scorecard
card_lock = threading.Lock()  # one scorecard at a time: the Direwolf log reader isn't shareable


def reception_card(freq):
    """The reception scorecard for one frequency (reception.py), recomputed when anything it reads has changed."""
    cfg = load_config()
    try:
        sizes = tuple(f.stat().st_size if f.exists() else 0 for f in (DW_LOG, LISTEN_LOG))
    except OSError:
        sizes = None
    key = (freq, seq, sizes, json.dumps(cfg.get("placements")), cfg.get("freq"))
    with card_lock:
        if key not in card_cache:
            with lock:
                records = sorted(packets, key=lambda p: p["ts"])
            card = reception.scorecard(records, dw_log, LISTEN_LOG, cfg, freq, time.time())
            card["placements"] = [{**p, "sources": p["sources"][:200]} for p in card["placements"]]
            card_cache.clear()
            card_cache[key] = card
        return card_cache[key]


def load_config():
    return json.loads(CONFIG.read_text()) if CONFIG.exists() else {}


def apply_region():
    """Point the voice prompts at the configured state's places (may build the state lists the first time)."""
    try:
        region = regions.load(load_config().get("region", regions.DEFAULT))
    except Exception as e:  # offline on first use: keep the built-in Colorado hints
        print(f"regions: {e}")
        return
    if voice:
        voice.set_region(region)


# Offline: the map library and map images are fetched the first time they're needed, kept under cache/, and served
# from there after that, so the page works with no internet wherever the map has been looked at before.
CACHE_DIR = HERE / "cache"
LEAFLET = "https://unpkg.com/leaflet@1.9.4/dist/"
TILES = {  # layer -> (upstream URL, parallel downloads allowed: OpenStreetMap's tile policy asks for at most 2)
    "osm": ("https://tile.openstreetmap.org/{z}/{x}/{y}.png", 2),
    "topo": ("https://{s}.tile.opentopomap.org/{z}/{x}/{y}.png", 2),
    "esri": ("https://server.arcgisonline.com/ArcGIS/rest/services/World_Topo_Map/MapServer/tile/{z}/{y}/{x}", 4),
    "hills": ("https://server.arcgisonline.com/ArcGIS/rest/services/Elevation/World_Hillshade/MapServer/tile/{z}/{y}/{x}", 4),
}
TILE_REFRESH = 30 * 86400   # a saved map image older than this is fetched again when online (kept if that fails)
TILE_CACHE_MB = 2048        # past this the least recently saved images are deleted
tile_slots = {k: threading.BoundedSemaphore(n) for k, (_, n) in TILES.items()}
tile_writes = [0]


def fetch_cached(path, url, refresh=None, slot=None):
    """Bytes for url, from path if saved (and not due a refresh), else downloaded and saved. None if neither."""
    if path.exists() and (refresh is None or time.time() - path.stat().st_mtime < refresh):
        return path.read_bytes()
    try:
        with slot or contextlib.nullcontext():
            req = urllib.request.Request(url, headers={"User-Agent": "Walkie-Bud/1.0 (local map cache for a radio receiver)"})
            with urllib.request.urlopen(req, timeout=15) as r:
                data = r.read()
    except Exception:  # offline or refused: an old copy beats none
        return path.read_bytes() if path.exists() else None
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{threading.get_ident()}.part")
    tmp.write_bytes(data)
    tmp.replace(path)
    return data


def prune_tiles():
    files = [(f.stat().st_mtime, f.stat().st_size, f) for f in (CACHE_DIR / "tiles").rglob("*") if f.is_file()]
    total, cap = sum(s for _, s, _ in files), TILE_CACHE_MB * 2 ** 20
    for _, size, f in sorted(files):
        if total <= cap * 0.9:
            break
        f.unlink(missing_ok=True)
        total -= size


def map_tile(layer, z, x, y):
    url = TILES[layer][0].format(s="abc"[(x + y) % 3], z=z, x=x, y=y)
    data = fetch_cached(CACHE_DIR / "tiles" / layer / str(z) / str(x) / str(y), url, TILE_REFRESH, tile_slots[layer])
    tile_writes[0] += 1
    if tile_writes[0] % 1000 == 0:
        threading.Thread(target=prune_tiles, daemon=True).start()
    return data


def home_county(cfg):
    """{"codes": [...], "name": ..., "auto": bool} for the home position, or None. The web UI can pin the county."""
    if cfg.get("county") in same.CENTROIDS:
        return {"codes": [cfg["county"]], "name": same.county_name(cfg["county"]), "auto": False}
    if not cfg.get("home"):
        return None
    key = tuple(cfg["home"])
    with county_lock:
        if key not in county_cache:
            try:
                exact = regions.county_at(*key)
            except Exception as e:  # outlines not downloadable: fall back to the nearest county centre
                print(f"county lookup: {e}")
                exact = None
            county_cache.clear()
            county_cache[key] = {"codes": same.home_codes(*key, exact), "auto": True, "exact": bool(exact)}
        c = county_cache[key]
    return {**c, "name": same.county_name(c["codes"][0])}


county_cache = {}  # home -> its county; the outline search takes ~0.1 s, so once per home
county_lock = threading.Lock()


def tuned_freq():
    """What the radio is tuned to: as last set in the web UI, else the --freq label."""
    return load_config().get("freq") or FREQ


def aircraft():
    """Aircraft near home as JSON bytes, cached a few seconds. Errors come back as {"error": ...}."""
    with adsb["lock"]:
        if time.time() - adsb["at"] < ADSB_CACHE:
            return adsb["body"]
        lat, lon = load_config().get("home") or (39.74, -104.99)
        errs = []
        for feed, key in ADSB_FEEDS:
            url = feed.format(lat=lat, lon=lon, nm=ADSB_NM)
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "Walkie-Bud flight overlay"})
                with urllib.request.urlopen(req, timeout=6) as r:
                    d = json.load(r)
            except (OSError, ValueError) as e:
                errs.append(f"{urlparse(url).hostname}: {e}")
                continue
            if not isinstance(d.get(key), list):
                errs.append(f"{urlparse(url).hostname}: {d.get('error') or d.get('msg') or 'no aircraft list'}")
                continue
            keep = ("hex", "flight", "r", "t", "lat", "lon", "alt_baro", "gs", "track", "track_rate", "baro_rate", "squawk",
                    "category", "emergency", "seen_pos", "dbFlags")
            ac = [{k: a[k] for k in keep if k in a} for a in d[key] if a.get("lat") is not None]
            adsb["good"] = {"ts": time.time(), "source": urlparse(url).hostname, "ac": ac}
            body = json.dumps(adsb["good"]).encode()
            break
        else:
            good, err = adsb["good"], "; ".join(errs) or "no feed answered"
            if good and time.time() - good["ts"] < ADSB_STALE:  # positions keep moving by dead reckoning in the browser
                body = json.dumps({**good, "error": f"{err} (showing the list from {time.time() - good['ts']:.0f} s ago)"}).encode()
            else:
                body = json.dumps({"ts": time.time(), "error": err, "ac": []}).encode()
        adsb.update(at=time.time(), body=body)
        return body


def fetch_json(url, timeout=10):
    req = urllib.request.Request(url, headers={"User-Agent": "Walkie-Bud flight overlay"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        body = r.read()
        # adsb.lol serves traces gzipped whether asked or not
        return json.loads(gzip.decompress(body) if r.headers.get("Content-Encoding") == "gzip" else body)


def load_airports():
    """Airports with a code, from OurAirports (downloaded once, ~12 MB, cached as a small JSON)."""
    global airports
    if airports:
        return airports
    if not AIRPORTS.exists():
        req = urllib.request.Request(AIRPORTS_URL, headers={"User-Agent": "Walkie-Bud flight overlay"})
        with urllib.request.urlopen(req, timeout=60) as r:
            keep = []
            for a in csv.DictReader(io.TextIOWrapper(r, encoding="utf-8")):
                if a["type"] in ("large_airport", "medium_airport") or a["type"] == "small_airport" and (
                        a["iso_country"] in ("US", "CA") and a["gps_code"]):
                    keep.append([a["icao_code"] or a["gps_code"] or a["ident"], a["iata_code"], a["name"],
                                 a["municipality"], round(float(a["latitude_deg"]), 4),
                                 round(float(a["longitude_deg"]), 4)])
        AIRPORTS.write_text(json.dumps(keep, separators=(",", ":")))
    airports = json.loads(AIRPORTS.read_text())
    return airports


def nm_between(lat1, lon1, lat2, lon2):
    r = math.radians
    a = math.sin(r(lat2 - lat1) / 2) ** 2 + math.cos(r(lat1)) * math.cos(r(lat2)) * math.sin(r(lon2 - lon1) / 2) ** 2
    return 2 * 3440.07 * math.asin(math.sqrt(min(1, a)))


def bearing(lat1, lon1, lat2, lon2):
    r = math.radians
    y = math.sin(r(lon2 - lon1)) * math.cos(r(lat2))
    x = math.cos(r(lat1)) * math.sin(r(lat2)) - math.sin(r(lat1)) * math.cos(r(lat2)) * math.cos(r(lon2 - lon1))
    return (math.degrees(math.atan2(y, x)) + 360) % 360


def nearest_airport(lat, lon, within):
    a = min(load_airports(), key=lambda a: (a[4] - lat) ** 2 + ((a[5] - lon) * math.cos(math.radians(lat))) ** 2)
    if nm_between(lat, lon, a[4], a[5]) > within:
        return None
    return {"code": a[0], "iata": a[1], "name": a[2], "city": a[3], "lat": a[4], "lon": a[5]}


def cached(key, ttl, fetch):
    hit = route_cache.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    try:
        data = fetch()
    except urllib.error.HTTPError as e:
        if e.code != 404:
            return hit[1] if hit else None
        data = None
    except (OSError, ValueError):
        return hit[1] if hit else None
    route_cache[key] = (time.time(), data)
    return data


def current_leg(trace):
    """(points of the flight in progress, how it started) from a readsb trace: 'ground' if the takeoff was seen,
    'gap' if the track starts after a coverage gap of 20+ minutes, None if the trace starts mid-flight."""
    pts, base = trace["trace"], trace["timestamp"]
    start, how = 0, None
    for i in range(len(pts) - 1, 0, -1):
        if pts[i - 1][3] == "ground":
            start, how = i - 1, "ground"
            break
        if pts[i][0] - pts[i - 1][0] > 1200:
            start, how = i, "gap"
            break
    return [(base + p[0], p[1], p[2], p[3]) for p in pts[start:]], how


def plausible(a, b, lat, lon, track):
    """Whether a plane at lat/lon on this track could be flying the leg a -> b."""
    length = nm_between(a["lat"], a["lon"], b["lat"], b["lon"])
    detour = nm_between(a["lat"], a["lon"], lat, lon) + nm_between(lat, lon, b["lat"], b["lon"]) - length
    ahead = track is None or abs((bearing(lat, lon, b["lat"], b["lon"]) - track + 540) % 360 - 180) < 90
    return detour < max(60, 0.15 * length) and ahead


def landing_guess(lat, lon, track, alt, rate, kind=None):
    """The local airport a descending plane is landing at, if any, among those its kind uses: below 18,000 ft and
    descending 300+ ft/min, and either heading within 30 degrees of it from within 60 nm (25 nm for small planes, which
    don't fly long straight-in approaches), or within 6 nm and under 2,500 ft above it (circling to land). A guess; shown as one. Helicopters land anywhere, so they get none."""
    if kind == "helicopter" or not isinstance(alt, (int, float)) or alt > 18000 or rate is None or rate > -300:
        return None
    best, reach = None, 60 if kind in (None, "airline", "cargo") else 25
    for a in load_airports():
        field = LOCAL_FIELDS.get(a[0])
        if not field or kind and kind not in field[1]:
            continue
        d = nm_between(lat, lon, a[4], a[5])
        pointed = track is not None and abs((bearing(lat, lon, a[4], a[5]) - track + 540) % 360 - 180) < 30
        circling = d < 6 and alt - field[0] < 2500
        if (d < reach and pointed or circling) and (best is None or d < best[0]):
            best = (d, a)
    if not best:
        return None
    a = best[1]
    return {"code": a[0], "iata": a[1], "name": a[2], "city": a[3], "lat": a[4], "lon": a[5]}


def flight_route(hexid, call, lat, lon, track, alt=None, rate=None, kind=None):
    """Origin, destination, departure time and the track flown so far for one aircraft."""
    hexid = re.sub(r"[^0-9a-f~]", "", hexid.lower())[:7]
    out = {"origin": None, "dest": None, "departed": None, "track": [], "scheduled": None, "how": None,
           "at": None, "dest_how": None}
    trace = cached(("trace", hexid), 60, lambda: fetch_json(TRACE_URL.format(last2=hexid[-2:], hex=hexid)))
    if alt == "ground" or (alt is None and trace and trace.get("trace") and trace["trace"][-1][3] == "ground"):
        out["at"] = nearest_airport(lat, lon, 3)  # parked or taxiing: no flight in progress
        return out
    if trace and trace.get("trace"):
        leg, how = current_leg(trace)
        step = max(1, len(leg) // 300)
        out["track"] = [[round(p[1], 4), round(p[2], 4)] for p in leg[::step]]
        first = leg[0]
        if how == "ground":
            out["origin"], out["departed"], out["how"] = nearest_airport(first[1], first[2], 5), first[0], "takeoff"
        elif how == "gap" and isinstance(first[3], (int, float)) and first[3] < 10000:
            out["origin"], out["departed"], out["how"] = nearest_airport(first[1], first[2], 20), first[0], "climb"
    call = re.sub(r"[^A-Z0-9]", "", call.upper())[:8]
    sched = None
    if re.fullmatch(r"[A-Z]{3}\d\w*", call):
        sched = cached(("sched", call), 6 * 3600, lambda: fetch_json(ROUTE_URL.format(pre=call[:2], call=call)))
    if sched and sched.get("_airports"):
        stops = [{"code": a["icao"], "iata": a["iata"], "name": a["name"], "city": a["location"],
                  "lat": a["lat"], "lon": a["lon"]} for a in sched["_airports"]]
        out["scheduled"] = sched.get("_airport_codes_iata") or sched.get("airport_codes")
        o = out["origin"]
        for a, b in zip(stops, stops[1:]):
            if o and (o["code"] == a["code"] or o["iata"] and o["iata"] == a["iata"]):
                out["dest"] = b
                break
            if not o and plausible(a, b, lat, lon, track):
                out["origin"], out["dest"], out["how"] = a, b, "schedule"
                break
    if out["dest"]:
        out["dest_how"] = "schedule"
    else:
        out["dest"] = landing_guess(lat, lon, track, alt, rate, kind)
        out["dest_how"] = "guess" if out["dest"] else None
    return out


def clear_all():
    """Forget everything heard: packets, stations, trails, voice log, operator cache, Direwolf's log and the reception
    scorecard (listening log and antenna placements, down to one unnamed setup). Other settings stay."""
    global ops_revision, operator_reset_revision, state_epoch, cleared_at
    with lock:
        packets.clear()
        stations.clear()
        station_packets.clear()
        state_epoch = time.time_ns()
        LOG.write_text("")
        transcripts.clear()
        live_voice.clear()
        TRANSCRIPTS.write_text("")
        TRANSCRIPT_REFINEMENTS.unlink(missing_ok=True)
        for clip in CLIPS.glob("*.wav"):
            clip.unlink(missing_ok=True)
        cleared_at = time.time()
    for pic in SSTV_DIR.glob("*.png"):
        pic.unlink()
    tone_logged.clear()
    recent_tones.clear()
    with ops_cv:
        ops.clear()
        ops_revision += 1
        operator_reset_revision = ops_revision
        operator_revisions.clear()
        ops_pending.clear()
        OPS_FILE.unlink(missing_ok=True)
    for f in (DW_LOG, LISTEN_LOG):
        if f.exists():
            f.write_text("")
    cfg = load_config()
    cfg.pop("placements", None)  # back to the single default setup
    CONFIG.write_text(json.dumps(cfg, indent=2) + "\n")
    with card_lock:
        card_cache.clear()
        dw_log.reset()
    print("cleared all collected data")


def station_state(q, epoch, history_changed):
    """Use full station snapshots unless a delta client supplies a known revision."""
    def snapshot(st, call):
        # The ingest thread appends to the trail in place after the snapshot is released.
        return {**st, "trail": st["trail"].copy(), "op": ops.get(call)}

    previous = q.get("stationVersion", [""])[0]
    with ops_cv:
        version = f"{epoch}:{seq}:{ops_revision}"
        state = {"stationVersion": version}
        if not history_changed and previous == version:
            return state
        if not history_changed and q.get("stationDelta") == ["1"]:
            try:
                previous_epoch, packet_id, operator_id = previous.split(":")
                packet_id, operator_id = int(packet_id), int(operator_id)
            except ValueError:
                previous_epoch, packet_id, operator_id = "", -1, -1
            if previous_epoch == epoch and 0 <= packet_id <= seq and operator_reset_revision <= operator_id <= ops_revision:
                updates = []
                for name, st in stations.items():
                    call = base_call(st.get("owner") or st["call"])
                    if station_packets[name] > packet_id or operator_revisions.get(call, 0) > operator_id:
                        updates.append(snapshot(st, call))
                if updates:
                    state["stationUpdates"] = updates
                return state
        state["stations"] = [snapshot(st, base_call(st.get("owner") or st["call"]))
                             for st in stations.values()]
        return state


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        url = urlparse(self.path)
        if url.path == "/":
            body, ctype = (HERE / "index.html").read_bytes(), "text/html"
        elif url.path == "/voice":
            body, ctype = (HERE / "voice.html").read_bytes(), "text/html"
        elif url.path == "/api/voice":
            since = int(parse_qs(url.query).get("since", ["0"])[0])
            with lock:
                body = json.dumps({"freq": tuned_freq(), "decoders": decoders, "listening": listening.is_set(),
                                   "live": sorted(live_voice.values(), key=lambda t: t["ts"]),
                                   "last": max((t["rev"] for t in transcripts), default=0),
                                   "items": [with_ops(t) for t in transcripts if t["rev"] > since]}).encode()
            ctype = "application/json"
        elif re.fullmatch(r"/clips/\d{8}-\d{6}-\d{3}\.wav", url.path) and (CLIPS / url.path[7:]).exists():
            body, ctype = (CLIPS / url.path[7:]).read_bytes(), "audio/wav"
        elif re.fullmatch(r"/sstv/\d{8}-\d{6}-\w+\.png", url.path) and (SSTV_DIR / url.path[6:]).exists():
            body, ctype = (SSTV_DIR / url.path[6:]).read_bytes(), "image/png"
        elif m := re.fullmatch(r"/lib/(leaflet\.(?:js|css)|images/[\w-]+\.png)", url.path):
            body = fetch_cached(CACHE_DIR / "leaflet" / m[1], LEAFLET + m[1])
            if body is None:
                self.send_error(504, "map library not downloaded yet and no internet")
                return
            ctype = {"js": "text/javascript", "css": "text/css"}.get(m[1].rsplit(".", 1)[1], "image/png")
        elif m := re.fullmatch(r"/tiles/(osm|topo|esri|hills)/(\d{1,2})/(\d{1,7})/(\d{1,7})", url.path):
            body = map_tile(m[1], int(m[2]), int(m[3]), int(m[4]))
            if body is None:
                self.send_error(504, "map image not saved yet and no internet")
                return
            ctype = "image/jpeg" if body[:2] == b"\xff\xd8" else "image/png"
        elif url.path == "/api/squelch":
            body, ctype = json.dumps(squelch_state()).encode(), "application/json"
        elif url.path == "/api/listen":
            self.stream_audio()
            return
        elif url.path == "/api/aircraft":
            body, ctype = aircraft(), "application/json"
        elif url.path == "/api/route":
            q = {k: v[0] for k, v in parse_qs(url.query).items()}
            try:
                num = lambda k: float(q[k]) if q.get(k) else None
                alt = "ground" if q.get("alt") == "ground" else num("alt")
                body = json.dumps(flight_route(q["hex"], q.get("call", ""), float(q["lat"]), float(q["lon"]),
                                               num("track"), alt, num("rate"), q.get("kind"))).encode()
            except (KeyError, ValueError):
                self.send_error(400)
                return
            ctype = "application/json"
        elif url.path == "/api/reception":
            freq = parse_qs(url.query).get("freq", [""])[0] or tuned_freq()
            body, ctype = json.dumps(reception_card(freq)).encode(), "application/json"
        elif url.path == "/api/regions":
            body, ctype = json.dumps(regions.listing()).encode(), "application/json"
        elif url.path == "/api/region":  # ?code=XX, default the configured state
            code = parse_qs(url.query).get("code", [""])[0] or load_config().get("region", regions.DEFAULT)
            try:
                body = json.dumps(regions.load(code), ensure_ascii=False).encode()
            except Exception as e:  # first build needs the internet
                self.send_error(503, f"could not build the channel list: {e}")
                return
            ctype = "application/json"
        elif url.path == "/api/counties":  # nearest counties to home, for the County override
            home = load_config().get("home")
            near = same.counties_near(*home) if home else []
            body = json.dumps([{"code": c, "name": same.county_name(c), "mi": mi} for c, mi in near]).encode()
            ctype = "application/json"
        elif url.path == "/api/packets":
            q = parse_qs(url.query)
            try:
                before = int(q["before"][0])
                requested_epoch = q["epoch"][0]
                if before < 1:
                    raise ValueError
            except (KeyError, ValueError):
                self.send_error(400)
                return
            with lock:
                epoch = str(state_epoch)
                if requested_epoch == epoch:
                    end = bisect_left(packets, before, key=itemgetter("id"))
                    start = max(0, end - HISTORY_PAGE)
                    page = packets[start:end]
                else:
                    start, page = 0, []
            body = json.dumps({"epoch": epoch, "packets": page,
                               "before": page[0]["id"] if start else None}, default=str).encode()
            ctype = "application/json"
        elif url.path == "/api/state":
            q = parse_qs(url.query)
            since = int(q.get("since", ["0"])[0])
            paged = q.get("paged") == ["1"]
            cfg = load_config()
            loopback_on = loopback()
            county = home_county(cfg)
            squelch_status = squelch_state()
            with lock:
                epoch = str(state_epoch)
                history_changed = q.get("epoch", [epoch])[0] != epoch
                if history_changed:
                    since = 0
                start = bisect_right(packets, since, key=itemgetter("id"))
                recent_only = paged and (history_changed or "epoch" not in q or len(packets) - start > RECENT_PACKETS)
                if recent_only:
                    start = max(0, len(packets) - RECENT_PACKETS)
                state = {
                    "seq": seq, "epoch": epoch,
                    "freq": cfg.get("freq") or FREQ, "listening": listening.is_set(),
                    "loopback": loopback_on, "live": sorted(live_voice.values(), key=lambda t: t["ts"]),
                    "home": cfg.get("home"), "target": cfg.get("target"),
                    "region": cfg.get("region", regions.DEFAULT), "county": county,
                    "squelch": squelch_status, "decoders": decoders.copy(),
                    "radio": {"rms": radio["rms"], "dead": radio_dead(), "alarm": ALARM},
                    "sstv": sstv_now["sstv"],
                    "packets": packets[start:],
                }
                if paged:
                    state["oldestPacket"] = packets[0]["id"] if packets else None
                    if recent_only:
                        state["historyBefore"] = packets[start]["id"] if start else None
                state.update(station_state(q, epoch, history_changed))
            body = json.dumps(state, default=str).encode()
            ctype = "application/json"
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        if url.path.startswith(("/tiles/", "/lib/")):
            self.send_header("Cache-Control", "max-age=86400")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def stream_audio(self):
        """The speaker's audio (after squelch, hiss and boost), live, for the web UI's Listen button: raw 16 kHz
        mono s16le until the client hangs up. The page plays it with Web Audio, which iPhones (any browser) need."""
        if not speaker:
            self.send_error(503, "software squelch not loaded")
            return
        q = speaker.listen()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Sample-Rate", str(squelch.RATE))
            self.end_headers()
            while True:
                try:
                    chunk = [q.get(timeout=5)]
                except queue.Empty:
                    continue  # audio restarting (parec hiccup); keep the connection
                while not q.empty():
                    chunk.append(q.get_nowait())
                self.wfile.write(b"".join(chunk))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass
        finally:
            speaker.unlisten(q)

    def do_POST(self):
        if urlparse(self.path).path == "/api/clear":
            clear_all()
            self.send_response(204)
            self.end_headers()
            return
        path = urlparse(self.path).path
        if path in ("/api/loopback/on", "/api/loopback/off"):
            loopback(path.endswith("/on"))
            self.send_response(204)
            self.end_headers()
            return
        if path in ("/api/start", "/api/stop"):
            listening.set() if path == "/api/start" else listening.clear()
            print("listening" if listening.is_set() else "stopped from the web UI")
            self.send_response(204)
            self.end_headers()
            return
        if path == "/api/input":  # {"volume": capture volume %, 0-100}
            try:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
                pct = max(0, min(100, int(body["volume"])))
            except (ValueError, TypeError, KeyError):
                self.send_error(400)
                return
            input_volume(pct)
            cfg = load_config()
            cfg["input_volume"] = pct
            CONFIG.write_text(json.dumps(cfg, indent=2) + "\n")
            self.send_response(204)
            self.end_headers()
            return
        if path == "/api/alarm":  # {"on": bool}
            global ALARM
            try:
                ALARM = bool(json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))["on"])
            except (ValueError, TypeError, KeyError):
                self.send_error(400)
                return
            cfg = load_config()
            cfg["alarm"] = ALARM
            CONFIG.write_text(json.dumps(cfg, indent=2) + "\n")
            self.send_response(204)
            self.end_headers()
            return
        if path == "/api/squelch":  # any of {"level": squelch, "hiss": softening, "boost": volume, each 0-10,
            global SQUELCH, HISS, EFFECTS, BOOST  # "effects": bool}
            try:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
                if not isinstance(body, dict):
                    raise TypeError("expected an object")
                level = int(body["level"]) if "level" in body else SQUELCH
                hiss = int(body["hiss"]) if "hiss" in body else HISS
                effects = bool(body["effects"]) if "effects" in body else EFFECTS
                boost = int(body["boost"]) if "boost" in body else BOOST
            except (ValueError, TypeError, AttributeError):
                self.send_error(400)
                return
            SQUELCH, HISS, EFFECTS = max(0, min(10, level)), max(0, min(10, hiss)), effects
            BOOST = max(0, min(10, boost))
            cfg = load_config()
            cfg["squelch"], cfg["hiss"], cfg["effects"], cfg["boost"] = SQUELCH, HISS, EFFECTS, BOOST
            CONFIG.write_text(json.dumps(cfg, indent=2) + "\n")
            self.send_response(204)
            self.end_headers()
            return
        if path == "/api/placements":  # [{"name": text, "start": unix time}, ...]
            try:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
                places = [{"name": str(p["name"]).strip()[:80] or "Unnamed", "start": float(p["start"]),
                           **({"home": [round(float(p["home"][0]), 5), round(float(p["home"][1]), 5)]}
                              if p.get("home") else {}),
                           **({"region": p["region"]} if p.get("region") in regions.STATES else {})} for p in body]
                if not places or len(places) > 100:
                    raise ValueError("1 to 100 placements")
            except (ValueError, TypeError, KeyError):
                self.send_error(400)
                return
            cfg = load_config()
            cfg["placements"] = sorted(places, key=lambda p: p["start"])
            CONFIG.write_text(json.dumps(cfg, indent=2) + "\n")
            card_cache.clear()
            self.send_response(204)
            self.end_headers()
            return
        if path == "/api/region":  # {"code": "TX"}: switch state; each state keeps its own home position
            try:
                code = str(json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))["code"]).upper()
                if code not in regions.STATES:
                    raise ValueError(code)
                region = regions.load(code)
            except (ValueError, TypeError, KeyError):
                self.send_error(400)
                return
            except Exception as e:
                self.send_error(503, f"could not build the channel list: {e}")
                return
            cfg = load_config()
            old = cfg.get("region", regions.DEFAULT)
            if code != old:
                homes = cfg.setdefault("homes", {})
                if cfg.get("home"):
                    homes[old] = cfg["home"]
                # the scorecard measures each placement from its own home: stamp the ones that ran here, then start
                # a new placement in the new state (lines from Texas to Colorado repeaters would be nonsense)
                places = cfg.get("placements") or [dict(p) for p in reception.DEFAULT_PLACEMENTS]
                for p in places:
                    if not p.get("home") and cfg.get("home"):
                        p["home"], p["region"] = cfg["home"], old
                cfg["home"] = homes.get(code) or region["center"]
                cfg["region"] = code
                cfg.pop("county", None)
                places.append({"name": region["name"], "start": time.time(), "home": cfg["home"], "region": code})
                cfg["placements"] = places[-100:]
                card_cache.clear()
                CONFIG.write_text(json.dumps(cfg, indent=2) + "\n")
                if voice:
                    voice.set_region(region)
            self.send_response(204)
            self.end_headers()
            return
        if path == "/api/county":  # {"code": "08005"} pins the home county; "" goes back to automatic
            try:
                code = str(json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))["code"])
                if code and code not in same.CENTROIDS:
                    raise ValueError(code)
            except (ValueError, TypeError, KeyError):
                self.send_error(400)
                return
            cfg = load_config()
            cfg.pop("county", None)
            if code:
                cfg["county"] = code
            CONFIG.write_text(json.dumps(cfg, indent=2) + "\n")
            self.send_response(204)
            self.end_headers()
            return
        if path not in ("/api/home", "/api/target"):
            self.send_error(404)
            return
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            if path == "/api/home":
                update = {"home": [round(float(body[0]), 5), round(float(body[1]), 5)]}
            elif isinstance(body, dict):  # {"target": preset key or "custom", "freq": "146.940 MHz"}
                update = {"target": str(body["target"])[:32], "freq": str(body["freq"])[:32]}
            else:
                update = {"target": str(body)[:32]}
        except (ValueError, TypeError, IndexError, KeyError):
            self.send_error(400)
            return
        cfg = load_config()
        if "home" in update:
            cfg.pop("county", None)  # a pinned county belonged to the old home
        if "home" in update and cfg.get("placements"):  # a corrected home pin applies to the current placement
            last = max(cfg["placements"], key=lambda p: p["start"])
            if last.get("home"):
                last["home"] = update["home"]
                card_cache.clear()
        if speaker and "freq" in update and update["freq"] != cfg.get("freq"):
            speaker.gate.relearn()  # another channel, another hiss level
        cfg.update(update)
        CONFIG.write_text(json.dumps(cfg, indent=2) + "\n")
        self.send_response(204)
        self.end_headers()

    def log_message(self, *args):
        pass


def main():
    global LOG, FREQ
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--kiss-host", default="127.0.0.1")
    ap.add_argument("--kiss-port", type=int, default=8001)
    ap.add_argument("--port", type=int, default=8073, help="web UI port")
    ap.add_argument("--bind", default="127.0.0.1", help="web UI address (0.0.0.0 = whole LAN)")
    ap.add_argument("--hours", type=float, default=0, help="history to reload from log, 0 = all of it")
    ap.add_argument("--log", type=Path, default=LOG, help="packet log file")
    ap.add_argument("--freq", default=FREQ, help="frequency label shown in the web UI")
    ap.add_argument("--source", default=AUDIO_SOURCE, help="PipeWire/Pulse source for the EOT and Morse decoders")
    ap.add_argument("--no-eot", action="store_true", help="don't run the railroad EOT decoder")
    ap.add_argument("--no-morse", action="store_true", help="don't run the Morse decoder")
    ap.add_argument("--no-voice", action="store_true", help="don't transcribe voice")
    ap.add_argument("--no-tones", action="store_true", help="don't run the DTMF / CTCSS / DCS decoders")
    ap.add_argument("--no-sstv", action="store_true", help="don't run the SSTV picture decoder")
    ap.add_argument("--speaker", action="store_true", help="play the radio on the laptop speaker (software squelch)")
    args = ap.parse_args()
    LOG, FREQ = args.log, args.freq
    global SQUELCH, HISS, EFFECTS, BOOST, ALARM, speaker
    cfg = load_config()
    SQUELCH, HISS, EFFECTS = int(cfg.get("squelch", SQUELCH)), int(cfg.get("hiss", HISS)), bool(cfg.get("effects", True))
    BOOST = int(cfg.get("boost", BOOST))
    ALARM = bool(cfg.get("alarm", ALARM))
    if "input_volume" in cfg:  # set from the web UI; overrides start.sh's default
        input_volume(int(cfg["input_volume"]))
    if squelch:
        speaker = squelch.Speaker(args.source, SPEAKER, level=lambda: SQUELCH if EFFECTS else 0,
                                  hiss_cut=lambda: HISS if EFFECTS else 0, boost=lambda: BOOST)
    if args.speaker:
        loopback(True)

    if LOG.exists():
        cutoff = time.time() - args.hours * 3600 if args.hours else 0
        for line in LOG.read_text().splitlines():
            r = json.loads(line)
            if r["ts"] >= cutoff:
                ingest(from_log(r))
        print(f"reloaded {len(stations)} stations from log")
    load_transcripts()

    threading.Thread(target=ops_loop, daemon=True).start()
    threading.Thread(target=load_airports, daemon=True).start()
    threading.Thread(target=apply_region, daemon=True).start()  # first run downloads it; ready before a click
    threading.Thread(target=status_loop, daemon=True).start()
    threading.Thread(target=kiss_loop, args=(args.kiss_host, args.kiss_port), daemon=True).start()
    if eot and not args.no_eot:
        threading.Thread(target=eot_loop, args=(args.source,), daemon=True).start()
    elif eot:
        decoders["eot"] = None
    if morse and not args.no_morse:
        threading.Thread(target=morse_loop, args=(args.source,), daemon=True).start()
    elif morse:
        decoders["morse"] = None
    if tones and not args.no_tones:
        threading.Thread(target=tones_loop, args=(args.source,), daemon=True).start()
    elif tones:
        decoders["tones"] = None
    if sstv and not args.no_sstv:
        threading.Thread(target=sstv_loop, args=(args.source,), daemon=True).start()
    elif sstv:
        decoders["sstv"] = None
    if decoders["voice"] is not None and not args.no_voice:
        threading.Thread(target=voice_loop, args=(args.source,), daemon=True).start()
    else:
        decoders["voice"] = None
    if shutil.which("parec"):
        threading.Thread(target=watch_loop, args=(args.source,), daemon=True).start()
        if args.speaker:  # test servers stay quiet
            threading.Thread(target=alarm_loop, daemon=True).start()
    print(f"web map: http://localhost:{args.port}/")
    ThreadingHTTPServer((args.bind, args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
