"""Voice transcription: cut the radio audio into transmissions and transcribe each with Omarchy's dictation
engine (`voxtype transcribe`, local Whisper).

A frame counts as speech when it's loud enough and voiced: speech repeats at the talker's pitch (80-400 Hz),
hiss doesn't, however the radio's filtering colours it. Below 250 Hz is ignored so a repeater's CTCSS tone
doesn't count. Steady tones (Morse IDs, alarm tones) and packet-data bursts are skipped before they reach
Whisper. Each transmission is band-limited and levelled before Whisper hears it, Whisper is given vocabulary
for the kind of channel (weather, ham, railroad, aviation), phrases it invents for noise are dropped, and
spelled-out callsigns ("kilo zero alpha bravo charlie") are turned into K0ABC.

On AM airband the radio's squelch chops weak transmissions, so it is left open, and there a distant voice comes out
quieter than the hiss: the carrier makes the radio's AGC turn its gain down. So on airband a transmission also starts
when the hiss above the voice band drops well below its recent level, however faint the voice in it.

Looping broadcasts (NOAA Weather Radio, ATIS) repeat the same recording all day, so sentences already heard on a
frequency in the last couple of hours are dropped; only what changed gets logged.
"""
import collections
import difflib
import queue
import re
import subprocess
import threading
import time
import wave
from pathlib import Path

import numpy as np

RATE = 16000                    # what voxtype expects
FRAME = RATE * 30 // 1000       # 30 ms frames
MIN_RMS = 150                   # quieter than this is silence (squelch closed)
VOICED = 0.45                   # pitch autocorrelation above this is voiced speech; hiss is ~0.2
# A transmission ends when the carrier drops (squelch silence) or the talking stops. Whisper takes at most
# 30 s at a time, so longer transmissions go to it in chunks, cut at a pause, and are joined back together.
SILENT_END = 33                 # frames (1 s) of squelch silence: the carrier dropped
QUIET_END = 67                  # frames (2 s) without speech: done talking (open squelch, or a carrier left up)
MAX_TX = 5 * 60 * RATE          # NOAA Weather Radio never stops; log it every 5 minutes
MIN_SPEECH = 12                 # voiced frames (0.36 s) for a chunk to be worth transcribing
SOFT_LEN = 10 * RATE            # after 10 s, end the chunk at the next pause (so live text keeps coming)...
MAX_LEN = 30 * RATE             # ...or at 30 s regardless
TONE = 0.4                      # share of power in one spectral peak: Morse or an alarm tone, not speech
AFSK = 0.3                      # share of power near 1200 / 2200 Hz: packet data ~0.5, speech ~0.1
AIRBAND = (108.0, 137.0)        # MHz: AM, where a carrier shows as the hiss dropping (see the docstring)
CARRIER_DB = 4                  # hiss this many dB under its usual level means a carrier is up
HISS_WINDOW = 2000              # frames (60 s) of hiss history; its usual level is their 80th percentile, so a
HISS_PCT = 80                   # carrier has to fill most of a minute before it counts as the new normal
CARRIER_SMOOTH = 10             # frames (0.3 s): a carrier is a majority of this many frames
PREROLL = 10                    # frames (0.3 s) kept from before a carrier is confirmed, so its start isn't clipped
MODELS = Path.home() / ".local/share/voxtype/models"
MODEL = "small.en"              # more accurate than voxtype's default base.en on noisy radio audio...
FAST = "base.en"                # ...but slower than real time on this CPU, so the backlog uses this
THREADS = 4                     # leave half the 8 CPU threads for Direwolf and the other decoders
# Second pass: every logged transmission is transcribed again with Whisper's large model, which reads weak airband
# far better (it heard "one two eight decimal three seven, good evening, United 2002" where small.en heard "123.37,
# good evening, 2000 feet") but takes ~8x real time on this CPU. So it runs behind the live text, at the lowest CPU
# priority, and replaces the quick transcript when it's done. ~1.8 GB of memory while it runs.
BEST = "large-v3-turbo"
BEST_THREADS = 6                # niced to 19: anything else that wants the CPU gets it first
BEST_BACKLOG = 20               # clips waiting for it; past this the oldest keep their quick transcript
STATUS = re.compile(r"^(Loading audio file|Audio format|Processing \d+ samples)")
JUNK = re.compile(r"^\W*(you|thank you\.?|thanks for watching!?|bye\.?|\.+)\W*$|^[\[(].*[\])]$|(\w)\2{7}", re.I)

# Vocabulary hints by frequency (MHz). Whisper leans toward words it has just "heard" in the prompt.
CONTEXTS = [
    (108, 137, "Air traffic control. Denver Approach, Denver Center, tower, ground. United 1234, Southwest 567, "
               "runway 34 left, 16 right, climb and maintain one zero thousand, descend, heading two seven zero, "
               "squawk, cleared to land, contact, wilco, roger."),
    (160, 162, "Railroad radio. BNSF, Union Pacific, UP, dispatcher, detector, milepost, axle count, no defects, "
               "track warrant, signal, over and out."),
    (162.4, 162.6, "NOAA Weather Radio, National Weather Service Boulder. The 5 p.m. observations: Denver "
                   "International Airport, Denver Central Park, Centennial, Boulder, Fort Collins-Loveland Airport, "
                   "Greeley, Monument Hill, Colorado Springs, Akron, Limon, Copper Mountain, Grand Junction, "
                   "Cheyenne, North Platte, Goodland. Fair, mostly cloudy, dew point, relative humidity, pressure "
                   "29.95 inches and rising, wind northeast at 10 mph, gusting to 20. Highs, lows, chance of snow. "
                   "cotrip.org, 511."),
    (0, 3000, "Amateur radio repeater conversation. Callsigns like K0ABC, W0CRA, N0XYZ, KD0QRS. This is, "
              "monitoring, clear, 73, QSL, QTH, copy, roger, net control, check-ins, over."),
]
DEFAULT_CONTEXTS = list(CONTEXTS)
REPEAT_WINDOW = 2 * 3600         # seconds a sentence is remembered per frequency
REPEAT_WORDS = 5                 # shorter phrases ("73", "this is K0ABC") are never treated as repeats
REPEAT_MATCH = 0.85              # Whisper words the same recording slightly differently each time


class Recent:
    """Sentences heard lately, per frequency, to spot a looping broadcast playing again."""

    def __init__(self):
        self.lock = threading.Lock()
        self.seen = []  # (ts, freq, normalized sentence)

    @staticmethod
    def sentences(text):
        return [x for x in re.split(r"(?<=[.!?])\s+", text.strip()) if x]

    @staticmethod
    def norm(sentence):
        return " ".join(re.sub(r"[^a-z0-9 ]", " ", sentence.lower()).split())

    def remember(self, freq, text, ts):
        with self.lock:
            self.seen += [(ts, freq, n) for n in map(self.norm, self.sentences(text))
                          if len(n.split()) >= REPEAT_WORDS]

    def new_part(self, freq, text, ts):
        """The sentences of text not heard recently on freq (as one string), and how many were repeats."""
        with self.lock:
            self.seen = [x for x in self.seen if ts - x[0] < REPEAT_WINDOW]
            known = [n for _, f, n in self.seen if f == freq]
        keep, repeats = [], 0
        for sentence in self.sentences(text):
            n = self.norm(sentence)
            if len(n.split()) >= REPEAT_WORDS and any(
                    n in k or difflib.SequenceMatcher(None, n, k).ratio() >= REPEAT_MATCH for k in known):
                repeats += 1  # a chunk can start mid-sentence, so a fragment of a known sentence counts too
            else:
                keep.append(sentence)
        long = [x for x in keep if len(self.norm(x).split()) >= REPEAT_WORDS]
        if repeats and repeats >= len(long):  # mostly a replay: its short bits ("Tonight, mostly cloudy.") are too
            keep = long
        new = " ".join(keep)
        self.remember(freq, new, ts)
        return new, repeats


recent = Recent()
whisper = {"busy": False, "queued": 0, "refining": False, "refine_queued": 0}  # for the server's status line

# Each product of a NOAA Weather Radio broadcast starts with one of these; the broadcast is split there so each
# forecast, observation round-up and summary is its own entry.
BROADCAST = re.compile(r"(?=\b(?:Here is the (?:extended )?forecast|Here are the latest|The \d{1,2}(?::\d\d)? ?"
                       r"[ap]\.? ?m\.? observations|The [\w ,.]{0,30}\bclimate\b|(?:For|By) all travel"
                       r"|The National Weather Service (?:in|has)|This is NOAA Weather Radio))", re.I)


def products(freq, text):
    """Text split at the start of each weather-broadcast product, or [text] on other frequencies."""
    if not 162.4 <= mhz(freq) < 162.6:
        return [text]
    return [p.strip() for p in BROADCAST.split(text) if p.strip()]

PHONETIC = {
    "alpha": "A", "alfa": "A", "bravo": "B", "charlie": "C", "delta": "D", "echo": "E", "foxtrot": "F",
    "golf": "G", "hotel": "H", "india": "I", "juliet": "J", "juliett": "J", "kilo": "K", "lima": "L", "mike": "M",
    "november": "N", "oscar": "O", "papa": "P", "quebec": "Q", "romeo": "R", "sierra": "S", "tango": "T",
    "uniform": "U", "victor": "V", "whiskey": "W", "x-ray": "X", "xray": "X", "yankee": "Y", "zulu": "Z",
    "zero": "0", "one": "1", "two": "2", "three": "3", "four": "4", "five": "5", "six": "6", "seven": "7",
    "eight": "8", "nine": "9", "niner": "9",
}


def mhz(freq):
    """146.94 for a frequency label like '146.940 MHz' (146 if there isn't one)."""
    try:
        return float(str(freq).split()[0])
    except (ValueError, IndexError):
        return 146.0


def set_region(region):
    """Swap the airband, NOAA and repeater hints for a state's (regions.load). Colorado's file carries none, so the
    hand-written Denver hints above stay."""
    global CONTEXTS
    d = region.get("call_digit", "0")
    ham = (f"Amateur radio repeater conversation. Callsigns like K{d}ABC, W{d}XYZ, N{d}QRS, KD{d}TUV. This is, "
           "monitoring, clear, 73, QSL, QTH, copy, roger, net control, check-ins, over.")
    new = []
    for lo, hi, text in DEFAULT_CONTEXTS:
        if lo == 108 and region.get("air"):
            text = region["air"]
        elif lo == 162.4 and region.get("noaa"):
            text = region["noaa"]
        elif lo == 0 and region.get("call_digit"):
            text = ham
        new.append((lo, hi, text.strip()))
    CONTEXTS = new


def context(freq):
    """Whisper prompt for a frequency label like '146.940 MHz'."""
    return next(text for lo, hi, text in CONTEXTS if lo <= mhz(freq) < hi)


US_CALL = re.compile(r"^[AKNW][A-Z]?\d[A-Z]{1,3}$")
SPELLED = re.compile(r"^[A-Z]{1,2}\d{1,4}[A-Z]{1,3}$")  # also tail numbers spelled out, e.g. N123AB
PUNCT = ".,!?;:"


def callsigns(text):
    """Join callsigns Whisper wrote in pieces: 'kilo zero alpha bravo charlie', 'K zero ABC', 'KD0 QRS',
    'K-0-A-B-C' -> K0ABC. A run of pieces is only joined where it makes a callsign shape."""
    text = re.sub(r"\b([A-Za-z0-9])-(?=[A-Za-z0-9]\b)", r"\1 ", text)  # K-0-A-B-C

    def piece(w):
        bare = w.strip(PUNCT)
        if bare.lower() in PHONETIC:
            return PHONETIC[bare.lower()]
        short = len(bare) <= 3 and (bare.isupper() or any(c.isdigit() for c in bare))  # "KD0", "QRS"
        if bare.isalnum() and (len(bare) == 1 or short):
            return bare.upper()
        return None

    def join(run):  # run: [(word, chars)] -> words, with the best callsign in it joined
        for shape, least in ((US_CALL, 2), (SPELLED, 3)):
            for i in range(len(run)):
                for j in range(len(run), i + least - 1, -1):
                    if shape.match("".join(c for _, c in run[i:j])):
                        last = run[j - 1][0]
                        call = "".join(c for _, c in run[i:j]) + last[len(last.rstrip(PUNCT)):]
                        return join(run[:i]) + [call] + join(run[j:])
        return [w for w, _ in run]

    out, run = [], []
    for w in text.split(" "):
        c = piece(w)
        if c is None:
            out += join(run) + [w]
            run = []
            continue
        run.append((w, c))
        if w[-1:] in ".!?":  # a sentence end closes the callsign
            out += join(run)
            run = []
    return " ".join(out + join(run))


def frame_stats(f):
    """rms, voicing (pitch autocorrelation), the tone and AFSK shares, and the hiss above the voice band (dB) of one
    frame."""
    n = len(f)
    spec = np.fft.rfft(f * np.hanning(n), 2 * n)
    hz = np.fft.rfftfreq(2 * n, 1 / RATE)
    speech = (hz >= 250) & (hz <= 3400)
    p = np.abs(spec) ** 2
    ac = np.fft.irfft(np.where(speech, p, 0))[:n]
    voicing = float((ac[RATE // 400:RATE // 80 + 1] / ac[0]).max()) if ac[0] > 0 else 0.0
    band = p[speech] + 1e-9
    peak = int(np.argmax(band))
    tone = band[max(peak - 2, 0):peak + 3].sum() / band.sum()
    afsk = p[(abs(hz - 1200) < 100) | (abs(hz - 2200) < 100)].sum() / band.sum()
    hiss = 10 * np.log10(p[(hz > 4000) & (hz < 7500)].sum() + 1)
    return float(np.sqrt(np.mean(f ** 2))), voicing, tone, afsk, float(hiss)


class Segmenter:
    """Feed audio in any block size; get back (transmission number, chunk) pairs: each chunk is an int16 array
    ready for Whisper, and a chunk of None means that transmission is over. Set am for AM airband audio."""

    def __init__(self, am=False):
        self.tail = np.zeros(0, np.float32)
        self.tx, self.open = 0, False
        self.am = am
        self.hiss, self.floor, self.heard = collections.deque(maxlen=HISS_WINDOW), None, 0
        self.dips, self.pre = collections.deque(maxlen=CARRIER_SMOOTH), []
        self.chunk_reset()

    def chunk_reset(self):
        self.frames, self.stats = [], []

    def feed(self, x):
        x = np.concatenate([self.tail, np.asarray(x, np.float32)])
        n = len(x) // FRAME
        self.tail = x[n * FRAME:]
        out = []
        for f in x[:n * FRAME].reshape(n, FRAME):
            rms, voicing, tone, afsk, hiss = frame_stats(f)
            carrier = self.am and self.carrier(hiss)
            speech = rms > MIN_RMS and (voicing > VOICED or carrier)
            if not self.open:
                if not speech:
                    if self.am:
                        self.pre = (self.pre + [f])[-PREROLL:]
                    continue
                self.tx, self.open, self.length, self.quiet, self.silent = self.tx + 1, True, 0, 0, 0
                self.frames += self.pre
                self.pre = []
            self.frames.append(f)
            self.length += FRAME
            self.quiet = 0 if speech else self.quiet + 1
            self.silent = self.silent + 1 if rms <= MIN_RMS else 0
            if speech:
                self.stats.append((tone, afsk))
            ended = self.silent >= SILENT_END or self.quiet >= QUIET_END or self.length >= MAX_TX
            chunk = len(self.frames) * FRAME
            if ended or chunk >= MAX_LEN or (chunk >= SOFT_LEN and self.quiet >= 3):
                audio = self.cut()
                if audio is not None:
                    out.append((self.tx, audio))
            if ended:
                out.append((self.tx, None))
                self.open = False
        return out

    def carrier(self, hiss):
        """Whether an AM carrier is up: the hiss has been well under its usual level for most of the last 0.3 s."""
        self.hiss.append(hiss)
        self.heard += 1
        if self.heard < 100:  # 3 s to learn the usual level
            return False
        if self.floor is None or self.heard % 10 == 0:
            self.floor = float(np.percentile(self.hiss, HISS_PCT))
        self.dips.append(hiss < self.floor - CARRIER_DB)
        return sum(self.dips) * 2 > CARRIER_SMOOTH

    def cut(self):
        """The current chunk without its trailing non-speech, or None if it isn't speech worth transcribing."""
        frames, stats = self.frames[:len(self.frames) - min(self.quiet, len(self.frames))], np.array(self.stats)
        self.chunk_reset()
        if len(stats) < MIN_SPEECH or np.median(stats[:, 0]) > TONE or np.median(stats[:, 1]) > AFSK:
            return None
        return clean(np.concatenate(frames))


def clean(x):
    """Band-limit to voice (drops CTCSS hum and hiss above the voice band), level to about -20 dBFS,
    and pad with a little silence: Whisper does best on clean, consistently loud clips."""
    spec = np.fft.rfft(x)
    hz = np.fft.rfftfreq(len(x), 1 / RATE)
    spec *= np.clip((hz - 200) / 100, 0, 1) * np.clip((3800 - hz) / 400, 0, 1)
    y = np.fft.irfft(spec, len(x))
    rms = np.sqrt(np.mean(y ** 2)) + 1e-9
    y *= min(3277 / rms, 30000 / (np.abs(y).max() + 1e-9))
    pad = np.zeros(RATE * 3 // 10)
    return np.concatenate([pad, y, pad]).astype("<i2")


def save_wav(path, audio):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(audio.tobytes())


def echoes(text, prompt, run=8):
    """Whether text repeats a long run of the prompt word for word: on faint audio Whisper sometimes just reads its
    vocabulary hint back. Real calls share shorter runs ("climb and maintain one zero thousand" is 6 words)."""
    words = lambda t: re.findall(r"[a-z0-9]+", t.lower())
    a, b = words(text), words(prompt)
    m = difflib.SequenceMatcher(None, a, b, autojunk=False).find_longest_match(0, len(a), 0, len(b))
    return m.size >= run


def transcribe(path, freq=None, model=MODEL, threads=THREADS, nice=0):
    """Text Whisper hears in a WAV file, or '' for nothing / noise."""
    cmd = (["nice", "-n", str(nice)] if nice else []) + ["voxtype", "-q", "--threads", str(threads)]
    if model and (MODELS / f"ggml-{model}.bin").exists():
        cmd += ["--model", model]
    prompt = context(freq)
    cmd += ["--initial-prompt", prompt, "transcribe", str(path)]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=300 if model != BEST else 1800)
    # stdout starts with voxtype's own status lines even in quiet mode; the transcript follows them
    lines = [ln for ln in r.stdout.splitlines() if not STATUS.match(ln)]
    text = " ".join(" ".join(lines).split())
    plain = re.sub(r"^(the|a) ", "", text.lower().strip(" ."))  # large-v3-turbo said "The air traffic control." to noise
    if r.returncode or JUNK.search(text) or plain in prompt.lower() or echoes(text, prompt):
        return ""
    return callsigns(text)


def refiner(clip_dir, on_done):
    """Start the second pass (BEST, above). Returns submit(key, clip, freq): queue a logged transmission's clip, and
    whether it was queued; on_done(key, text) is called with the better transcript ('' if it found no words, None if
    it was dropped from the backlog). Does nothing without the model. NOAA Weather Radio is left out: its 5-minute chunks would take the large model ages, and it's clear."""
    if not (MODELS / f"ggml-{BEST}.bin").exists():
        return lambda key, clip, freq: False
    jobs = queue.Queue()

    def submit(key, clip, freq):
        if not clip or 162.4 <= mhz(freq) < 162.6:
            return False
        while jobs.qsize() >= BEST_BACKLOG:
            try:
                on_done(jobs.get_nowait()[0], None)  # the oldest keeps its quick transcript
            except queue.Empty:
                break
        jobs.put((key, clip, freq))
        whisper["refine_queued"] = jobs.qsize()
        return True

    def worker():
        while True:
            key, clip, freq = jobs.get()
            while whisper["busy"] or whisper["queued"]:  # the live text goes first
                time.sleep(1)
            path = clip_dir / clip
            if not path.exists():
                on_done(key, None)
                continue
            whisper.update(refining=True, refine_queued=jobs.qsize())
            began = time.time()
            try:
                text = transcribe(path, freq, BEST, BEST_THREADS, nice=19)
            except (OSError, subprocess.SubprocessError) as e:
                print(f"voice refine: {e}")
                on_done(key, None)
                continue
            finally:
                whisper.update(refining=False, refine_queued=jobs.qsize())
            print(f"voice: {freq}: Whisper {BEST} took {time.time() - began:.0f} s: "
                  + (f'"{text[:70]}{"…" if len(text) > 70 else ""}"' if text else "no words"))
            on_done(key, text)

    threading.Thread(target=worker, daemon=True).start()
    return submit


def listen(source, clip_dir, on_text, on_state=lambda ok: None, tuned=lambda: None, model=MODEL,
           active=lambda: True, on_partial=lambda key, text, seconds, ts, freq: None):
    """Read audio from a PipeWire/Pulse source forever, calling on_text(text, clip_name, seconds, ts, freq, key) once
    per transmission Whisper makes words of; ts is when it started. While a transmission is still going,
    on_partial(key, text so far, seconds so far, ts, freq) is called after each chunk, so it can be shown live.
    tuned() gives the frequency label at the time. Each transmission's audio is kept in clip_dir for playback."""
    clip_dir.mkdir(parents=True, exist_ok=True)
    work = queue.Queue()  # (tx, chunk or None, start ts, freq); Whisper on CPU can fall behind
    skipped = set()       # transmissions that lost a chunk to the backlog

    def emit(tx, t):
        """Log one finished transmission (or one product of a weather broadcast)."""
        text = (" … " if tx in skipped else " ").join(t["texts"])
        name = None
        if t["audio"]:
            audio = np.concatenate(t["audio"])
            name = time.strftime("%Y%m%d-%H%M%S", time.localtime(t["ts"])) + f"-{int(t['ts'] * 1000) % 1000:03d}.wav"
            save_wav(clip_dir / name, audio)
        on_text(text, name, round(sum(len(a) for a in t["audio"]) / RATE, 1), t["ts"], t["freq"], t["key"])

    def piece(tx, ts, freq, n=0):
        return {"ts": ts, "freq": freq, "texts": [], "audio": [], "n": n, "key": f"{tx[0]}-{tx[1]}-{n}"}

    def worker():
        txs = {}  # tx -> the piece of it being collected (a weather broadcast is split into products)
        while True:
            tx, audio, ts, freq = work.get()
            whisper["queued"] = work.qsize()  # also after an end-of-transmission marker, or the refiner waits forever
            t = txs.setdefault(tx, piece(tx, ts, freq))
            if audio is None:
                del txs[tx]
                if t["texts"]:
                    emit(tx, t)
                skipped.discard(tx)
                continue
            path = clip_dir / f".chunk-{tx[1]}.wav"
            save_wav(path, audio)
            use = model if work.qsize() <= 1 else FAST
            whisper.update(busy=True, queued=work.qsize())
            began = time.time()
            try:
                text = transcribe(path, freq, use)
            except (OSError, subprocess.SubprocessError) as e:
                print(f"voice transcription: {e}")
                text = ""
            whisper.update(busy=False, queued=work.qsize())
            path.unlink(missing_ok=True)
            took = f"Whisper {use} took {time.time() - began:.0f} s for {len(audio) / RATE:.0f} s of audio"
            print(f"voice: {freq}: {took}: " + (f'"{text[:70]}{"…" if len(text) > 70 else ""}"' if text else "no words"))
            text, repeats = recent.new_part(freq, text, time.time())
            if repeats:
                print(f"voice: {freq}: skipped {repeats} sentence(s) already heard (looping broadcast)")
            if not text:
                continue
            added = False  # whether t holds text from this chunk (then it gets the chunk's audio too)
            for i, part in enumerate(products(freq, text)):
                if t["texts"] and (i or BROADCAST.match(part)):  # a new product starts: log the last one
                    if added:
                        t["audio"].append(audio)
                    emit(tx, t)
                    heard = sum(len(a) for a in t["audio"]) / RATE
                    t = txs[tx] = piece(tx, t["ts"] + heard, freq, t["n"] + 1)
                t["texts"].append(part)
                added = True
            t["audio"].append(audio)
            on_partial(t["key"], " ".join(t["texts"]), round(sum(len(a) for a in t["audio"]) / RATE, 1),
                       t["ts"], t["freq"])

    threading.Thread(target=worker, daemon=True).start()
    starts = {}  # tx -> (start ts, freq), so every chunk of a transmission carries the same ones
    while True:
        while not active():  # paused from the web UI: release the audio until started again
            time.sleep(1)
        cmd = ["parec", "--raw", "--format=s16le", f"--rate={RATE}", "--channels=1", "--latency-msec=200"]
        if source:
            cmd.append(f"--device={source}")
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except OSError as e:
            print(f"voice decoder: {e}; retrying in 10s")
            on_state(False)
            time.sleep(10)
            continue
        on_state(True)
        seg = Segmenter()
        while True:
            data = proc.stdout.read(RATE // 2 * 2)
            if not data or not active():
                break
            seg.am = AIRBAND[0] <= mhz(tuned()) < AIRBAND[1]
            for tx, audio in seg.feed(np.frombuffer(data, "<i2")):
                key = (id(seg), tx)
                if key not in starts:
                    secs = len(audio) / RATE if audio is not None else 0
                    starts[key] = (time.time() - secs, tuned())
                ts, freq = starts[key]
                if audio is None:
                    del starts[key]
                elif work.qsize() >= 8:  # far behind: lose this chunk rather than fall further back
                    skipped.add(key)
                    print("voice transcription is behind; skipped part of a transmission")
                    continue
                else:
                    print(f"voice: {freq}: speech, {len(audio) / RATE:.0f} s sent to Whisper"
                          + (f" ({work.qsize()} ahead of it)" if work.qsize() else ""))
                work.put((key, audio, ts, freq))
                whisper["queued"] = work.qsize()
        if seg.open:  # stream ended mid-transmission: log what was heard
            key = (id(seg), seg.tx)
            starts.pop(key, None)
            work.put((key, None, 0, None))
        proc.terminate()
        proc.wait()
        on_state(False)
        if active():
            print("voice decoder: audio stream ended; restarting in 5s")
            time.sleep(5)
