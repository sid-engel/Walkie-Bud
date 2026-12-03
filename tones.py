"""Tone decoders for the radio jack: DTMF keypad digits, and the sub-audible CTCSS (PL) tones and DCS codes that
repeaters and radios send under the voice.

DTMF: two tones at once, one from each group, for at least 40 ms. Strict checks (both tones well above the other
tones in their group, and most of the audio power in the pair) keep voice from passing as digits. A run of digits
ends after 1.5 s without one and is reported as one sequence, e.g. "*73#".

CTCSS: one of the 50 standard tones from 67.0 to 254.1 Hz, at a low level under the voice. Voice pitch sits in the
same range but wanders; a CTCSS tone holds one exact frequency, so a 2 s window has to show the same standard tone
standing well out of its surroundings for several looks in a row. Mains hum (multiples of 60 Hz) is ruled out.

DCS: a 23-bit Golay(23,12) codeword sent over and over at 134.4 bit/s below 300 Hz. The 12 data bits are binary 100
plus the 9-bit octal code; the 11 check bits use polynomial 0xC75 (Hank Wallace's routine, as in OpenGD77). The
bit order on air and the audio polarity through the radio aren't known for sure, so both orders and both polarities
are tried; a code only counts when it repeats every 23 bits, which noise and voice don't do.

Many radios filter sub-audible tones out of the speaker audio. If this one does, CTCSS and DCS simply find nothing.
"""
import subprocess
import time

import numpy as np

RATE = 8000
LOW = 1000      # CTCSS / DCS work at 1 kHz after a low-pass
CTCSS = [67.0, 69.3, 71.9, 74.4, 77.0, 79.7, 82.5, 85.4, 88.5, 91.5, 94.8, 97.4, 100.0, 103.5, 107.2, 110.9, 114.8,
         118.8, 123.0, 127.3, 131.8, 136.5, 141.3, 146.2, 151.4, 156.7, 159.8, 162.2, 165.5, 167.9, 171.3, 173.8,
         177.3, 183.5, 186.2, 189.9, 192.8, 196.6, 199.5, 203.5, 206.5, 210.7, 218.1, 225.7, 229.1, 233.6, 241.8,
         250.3, 254.1]  # 179.9 left out: it sits on the 180 Hz hum harmonic and can't be told apart in 2 s
DCS_CODES = ("023 025 026 031 032 036 043 047 051 053 054 065 071 072 073 074 114 115 116 122 125 131 132 134 143 145 "
             "152 155 156 162 165 172 174 205 212 223 225 226 243 244 245 246 251 252 255 261 263 265 266 271 274 306 "
             "311 315 325 331 332 343 346 351 356 364 365 371 411 412 413 423 431 432 445 446 452 454 455 462 464 465 "
             "466 503 506 516 523 526 532 546 565 606 612 624 627 631 632 654 662 664 703 712 723 731 732 734 743 "
             "754").split()
DTMF_LOW, DTMF_HIGH = [697, 770, 852, 941], [1209, 1336, 1477, 1633]
KEYS = ["123A", "456B", "789C", "*0#D"]


def lowpass(cut, rate, taps):
    """Windowed-sinc FIR taps."""
    n = np.arange(taps) - (taps - 1) / 2
    h = np.sinc(2 * cut / rate * n) * np.hamming(taps)
    return (h / h.sum()).astype(np.float32)


class Fir:
    """Streaming FIR filter, optionally keeping every step-th output sample."""

    def __init__(self, h, step=1):
        self.h, self.step, self.tail, self.phase = h, step, np.zeros(len(h) - 1, np.float32), 0

    def __call__(self, x):
        x = np.concatenate([self.tail, x])
        self.tail = x[-(len(self.h) - 1):]
        y = np.convolve(x, self.h, mode="valid")
        out = y[self.phase::self.step]
        self.phase = (self.phase - len(y)) % self.step
        return out


# ---------- DTMF ----------
DTMF_N, DTMF_HOP = 205, 80          # 25.6 ms window (the classic N=205 at 8 kHz), 10 ms steps
DTMF_MIN = 4                        # frames in a row for a digit (~40 ms of tone)
DTMF_GAP = 150                      # frames (1.5 s) without a digit end a sequence
TWIST = 10.0                        # high/low tone power ratio allowed either way (FM de-emphasis tilts it)
PURE = 0.55                         # share of the frame's power in the two tones


class Dtmf:
    def __init__(self):
        f = np.array(DTMF_LOW + DTMF_HIGH)
        t = np.arange(DTMF_N) / RATE
        self.basis = (np.exp(-2j * np.pi * np.outer(t, f)) * np.hanning(DTMF_N)[:, None]).astype(np.complex64)
        self.win_power = float(np.sum(np.hanning(DTMF_N) ** 2))
        self.tail, self.frames = np.zeros(0, np.float32), 0
        self.cur, self.run, self.off, self.seq, self.held, self.since = None, 0, 0, "", {}, None

    def key(self, frame):
        p = np.abs(frame @ self.basis) ** 2
        lo, hi = p[:4], p[4:]
        i, j = int(np.argmax(lo)), int(np.argmax(hi))
        if lo[i] < 4 * np.partition(lo, -2)[-2] or hi[j] < 4 * np.partition(hi, -2)[-2]:
            return None
        if lo[i] <= 0 or not 1 / TWIST < hi[j] / lo[i] < TWIST:
            return None
        total = float(np.sum((frame * np.hanning(DTMF_N)) ** 2)) * DTMF_N / 2 + 1e-9  # same scale as the bins
        if (lo[i] + hi[j]) / total < PURE or total < 1e3 * self.win_power:
            return None
        return KEYS[i][j]

    def feed(self, x, t0):
        """x: 8 kHz samples starting at time t0. -> [(digits, ts)] for sequences that ended."""
        x = np.concatenate([self.tail, x])
        n = max(0, (len(x) - DTMF_N) // DTMF_HOP + 1)
        out = []
        for k in range(n):
            t = t0 + (k * DTMF_HOP - len(self.tail)) / RATE
            d = self.key(x[k * DTMF_HOP:k * DTMF_HOP + DTMF_N])
            if d is not None and d == self.cur:
                self.run += 1
                if self.run == DTMF_MIN:  # a digit, once per key press
                    self.seq += d
                    self.since = self.since or t
                    self.held[len(self.seq) - 1] = DTMF_MIN
                elif self.run > DTMF_MIN:
                    self.held[len(self.seq) - 1] += 1
                self.off = 0
            else:
                self.cur, self.run = d, 1 if d else 0
                self.off += 1
                if self.seq and self.off >= DTMF_GAP:
                    # one short lone digit is more likely a voice or beep coincidence than a key press
                    if len(self.seq) > 1 or self.held.get(0, 0) >= 15:
                        out.append((self.seq, self.since))
                    self.seq, self.held, self.since = "", {}, None
        self.tail = x[n * DTMF_HOP:]
        return out


# ---------- CTCSS ----------
CT_WIN, CT_HOP = 2 * LOW, LOW // 2  # 2 s window, every 0.5 s
CT_RATIO = 12.0                     # tone power over its neighbourhood
CT_LOOKS = 3                        # looks in a row to call it present
CT_MISS = 5                         # looks missing (2.5 s) to end it: talk over the tone hides it for a while
CT_MIN_SECS = 2.0


class Ctcss:
    def __init__(self):
        t = np.arange(CT_WIN) / LOW
        w = np.hanning(CT_WIN)
        basis = lambda f: (np.exp(-2j * np.pi * np.outer(t, f)) * w[:, None]).astype(np.complex64)
        self.tones = basis(CTCSS)
        self.near = basis([f + d for f in CTCSS for d in (-9, -6, 6, 9)])
        self.hum = basis([60, 120, 180, 240])
        self.buf, self.pending = np.zeros(0, np.float32), 0
        self.cand, self.looks, self.miss, self.on, self.start = None, 0, 0, None, None

    def look(self, x):
        p = np.abs(x @ self.tones) ** 2
        near = (np.abs(x @ self.near) ** 2).reshape(len(CTCSS), 4).mean(axis=1) + 1e-9
        hum = np.abs(x @ self.hum) ** 2
        i = int(np.argmax(p / near))  # the steadiest tone, not the loudest: voice pitch is loud but wanders
        if p[i] / near[i] < CT_RATIO:
            return None
        h = int(np.argmin([abs(CTCSS[i] - 60 * (k + 1)) for k in range(4)]))
        if abs(CTCSS[i] - 60 * (h + 1)) < 3 and hum[h] > p[i]:
            return None  # leakage from mains hum
        return i

    def feed(self, x, t_end):
        """x: 1 kHz samples ending at time t_end. -> [(label, start, secs)] for tones that ended."""
        self.buf = np.concatenate([self.buf, x])[-CT_WIN:]
        self.pending += len(x)
        out = []
        while self.pending >= CT_HOP and len(self.buf) == CT_WIN:
            self.pending -= CT_HOP
            t = t_end - self.pending / LOW
            i = self.look(self.buf)
            if i is not None and i == self.cand:
                self.looks += 1
            else:
                self.cand, self.looks = i, 1 if i is not None else 0
            if self.on is None and self.looks >= CT_LOOKS:
                self.on, self.start, self.miss = self.cand, t - CT_WIN / LOW, 0
            elif self.on is not None:
                self.miss = 0 if i == self.on else self.miss + 1
                if self.miss >= CT_MISS:
                    secs = t - self.start - self.miss * CT_HOP / LOW
                    if secs >= CT_MIN_SECS:
                        out.append((f"{CTCSS[self.on]:.1f} Hz", self.start, round(secs, 1)))
                    self.on = None
        return out


# ---------- DCS ----------
def golay(data):
    """Hank Wallace's [23,12] Golay encoder, polynomial 0xC75: [check bits(11), data(12)]."""
    cw = c = data & 0xFFF
    for _ in range(12):
        if cw & 1:
            cw ^= 0xC75
        cw >>= 1
    return (cw << 12) | c


def dcs_word(code):
    """The 23-bit DCS codeword for an octal code string like "023": data = binary 100 then the 9-bit code."""
    return golay(0o4000 | int(code, 8))


def _rev23(w):
    return int(f"{w:023b}"[::-1], 2)


# 23-bit window as received (first bit in bit 0) -> "023N" / "023I", for both bit orders. An inverted code is the
# normal word with every bit flipped; through a radio of unknown audio polarity, 023N and 047I look the same.
MASK = (1 << 23) - 1
WORDS = {}
for _c in DCS_CODES:
    for _w, _pol in ((dcs_word(_c), "N"), (dcs_word(_c) ^ MASK, "I")):
        WORDS.setdefault(_w, _c + _pol)
        WORDS.setdefault(_rev23(_w), _c + _pol)
DCS_BAUD = 134.4
DCS_SPAN = int(1.6 * LOW)   # look at the last 1.6 s (~215 bits, 9 repeats) every 0.5 s
DCS_REPEATS = 4             # the same word found this many times, 23 bits apart


class Dcs:
    def __init__(self):
        self.lp = Fir(lowpass(150, LOW, 63))  # DCS sits below ~150 Hz; this cuts most voice pitch above it
        self.buf, self.pending = np.zeros(0, np.float32), 0
        self.on, self.start, self.miss = None, None, 0

    def look(self, x):
        x = x - np.convolve(x, np.ones(LOW // 4) / (LOW // 4), mode="same")  # drop the slow drift, keep the bits
        if np.std(x) < 1e-3:
            return None
        per = LOW / DCS_BAUD
        found = {}  # (phase, code) -> positions where its word starts
        for phase in np.arange(0, per, per / 8):
            idx = (phase + np.arange(int((len(x) - phase) / per)) * per).astype(int)
            bits = (x[idx] > 0).astype(np.uint8)
            for k in range(len(bits) - 22):
                w = int.from_bytes(np.packbits(bits[k:k + 23][::-1]).tobytes(), "big") >> 1  # first bit = bit 0
                code = WORDS.get(w)
                if code:
                    found.setdefault((phase, code), set()).add(k)
        runs = {}  # code -> most repeats 23 bits apart at any phase
        for (_, code), ks in found.items():
            runs[code] = max(runs.get(code, 0), sum(1 for k in ks if k + 23 in ks) + 1)
        top = max(runs.values(), default=0)
        if top < DCS_REPEATS:
            return None
        # a stream and its polarity-flipped twin both match: name both, normal first ("023N / 047I")
        return " / ".join(sorted((c for c, n in runs.items() if n >= top - 1), key=lambda c: (c[-1] != "N", c)))

    def feed(self, x, t_end):
        y = self.lp(x)
        self.buf = np.concatenate([self.buf, y])[-DCS_SPAN:]
        self.pending += len(y)
        out = []
        while self.pending >= LOW // 2 and len(self.buf) == DCS_SPAN:
            self.pending -= LOW // 2
            t = t_end - self.pending / LOW
            code = self.look(self.buf)
            if self.on is None and code:
                self.on, self.start, self.miss = code, t - DCS_SPAN / LOW, 0
            elif self.on is not None:
                self.miss = 0 if code == self.on else self.miss + 1
                if self.miss >= CT_MISS:
                    secs = t - self.start - self.miss * 0.5
                    if secs >= CT_MIN_SECS:
                        out.append((f"DCS {self.on}", self.start, round(secs, 1)))  # e.g. "DCS 023N / 047I"
                    self.on = None
        return out


class Decoder:
    """All three on one 8 kHz stream. feed() -> (dtmf sequences [(digits, ts)], tones [(label, start, secs)])."""

    def __init__(self):
        self.dtmf, self.ctcss, self.dcs = Dtmf(), Ctcss(), Dcs()
        self.down = Fir(lowpass(300, RATE, 129), step=RATE // LOW)

    def feed(self, x, t0):
        x = np.asarray(x, np.float32)
        t_end = t0 + len(x) / RATE
        low = self.down(x)
        return self.dtmf.feed(x, t0), self.ctcss.feed(low, t_end) + self.dcs.feed(low, t_end)

    def tone_now(self):
        """The CTCSS tone or DCS code being heard right now, if any."""
        if self.ctcss.on is not None:
            return f"{CTCSS[self.ctcss.on]:.1f} Hz"
        return f"DCS {self.dcs.on}" if self.dcs.on else None


def listen(source, on_dtmf, on_tone, on_state=lambda ok: None, active=lambda: True, now=None):
    """Read the jack forever: on_dtmf(digits, ts) per keyed sequence, on_tone(label, start, secs) per tone heard.
    now: a dict kept up to date with {"tone": label or None}, for tagging a transmission while it's on."""
    while True:
        while not active():
            time.sleep(1)
        cmd = ["parec", "--raw", "--format=s16le", f"--rate={RATE}", "--channels=1", "--latency-msec=200"]
        if source:
            cmd.append(f"--device={source}")
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except OSError as e:
            print(f"Tone decoder: {e}; retrying in 10s")
            on_state(False)
            time.sleep(10)
            continue
        on_state(True)
        dec, t = Decoder(), time.time()
        while True:
            data = proc.stdout.read(RATE // 2 * 2)
            if not data or not active():
                break
            x = np.frombuffer(data, "<i2").astype(np.float32)
            t = max(t, time.time() - len(x) / RATE)  # keep the sample clock from running ahead of real time
            seqs, tones = dec.feed(x, t)
            t += len(x) / RATE
            for digits, ts in seqs:
                on_dtmf(digits, ts)
            for label, start, secs in tones:
                on_tone(label, start, secs)
            if now is not None:
                now["tone"] = dec.tone_now()
        proc.terminate()
        proc.wait()
        on_state(False)
        if active():
            print("Tone decoder: audio stream ended; restarting in 5s")
            time.sleep(5)


# ---------- test signals ----------
def synth_dtmf(digits, on=0.1, off=0.1, rate=RATE, amp=6000):
    parts = [np.zeros(int(rate * 0.5))]
    t = np.arange(int(rate * on)) / rate
    for d in digits:
        r = next(i for i, row in enumerate(KEYS) if d in row)
        c = KEYS[r].index(d)
        parts += [amp * (np.sin(2 * np.pi * DTMF_LOW[r] * t) + 0.8 * np.sin(2 * np.pi * DTMF_HIGH[c] * t)),
                  np.zeros(int(rate * off))]
    parts.append(np.zeros(int(rate * 2)))
    return np.concatenate(parts).astype(np.float32)


def synth_ctcss(hz, secs, rate=RATE, amp=400):
    t = np.arange(int(rate * secs)) / rate
    return (amp * np.sin(2 * np.pi * hz * t)).astype(np.float32)


def synth_dcs(code, secs, rate=RATE, amp=400, invert=False, msb_first=False):
    w = dcs_word(code)
    bits = np.array([(w >> i) & 1 for i in range(23)], np.float32)
    if msb_first:
        bits = bits[::-1]
    if invert:
        bits = 1 - bits
    pos = (np.arange(int(secs * rate)) * DCS_BAUD / rate).astype(int) % 23
    return np.convolve((bits[pos] * 2 - 1) * amp, lowpass(200, rate, 101), mode="same").astype(np.float32)
