"""Morse code (CW) decoder for tone-keyed audio, e.g. the callsign IDs FM repeaters send every 10 minutes.

Finds a steady tone between 300 and 1500 Hz, follows it as key-down / key-up per 10 ms frame, and decodes each
transmission once 1.5 s of silence ends it, so the dot length is measured from the whole message instead of
guessed up front. Short or garbled results (courtesy beeps, packet bursts, voice) are dropped.
"""
import subprocess
import time

import numpy as np

RATE = 8000
HOP = RATE // 100                       # 10 ms per frame
WIN = 2 * HOP
BIN_HZ = RATE / WIN                     # 50 Hz FFT bins
BAND = slice(round(300 / BIN_HZ), round(1500 / BIN_HZ) + 1)
NOISE = slice(round(200 / BIN_HZ), round(3500 / BIN_HZ))
ON, OFF = 20, 8                         # tone-to-noise power ratio to key down / key up (hysteresis)
# Strong tones leak into frames that only touch them, so the key threshold also rises to the dB midpoint
# between the noise and the loudest frame of the transmission.
END = 150                               # frames of silence that end a transmission (1.5 s)
MAX_MARK = 300                          # a tone held 3 s is an alarm or carrier, not Morse
PURITY = 0.4                            # share of audio power in the tone while keyed; packet AFSK is ~0.2
CODE = {
    ".-": "A", "-...": "B", "-.-.": "C", "-..": "D", ".": "E", "..-.": "F", "--.": "G", "....": "H", "..": "I",
    ".---": "J", "-.-": "K", ".-..": "L", "--": "M", "-.": "N", "---": "O", ".--.": "P", "--.-": "Q", ".-.": "R",
    "...": "S", "-": "T", "..-": "U", "...-": "V", ".--": "W", "-..-": "X", "-.--": "Y", "--..": "Z",
    "-----": "0", ".----": "1", "..---": "2", "...--": "3", "....-": "4", ".....": "5", "-....": "6", "--...": "7",
    "---..": "8", "----.": "9", "-..-.": "/", "..--..": "?", ".-.-.-": ".", "--..--": ",", "-...-": "=",
    ".-.-.": "+", "-....-": "-",
}
LETTERS = {v: k for k, v in CODE.items()}


def decode(keys):
    """(text, wpm) for one transmission given its key-down state per frame, or None if it isn't readable."""
    k = np.asarray(keys, bool)
    if len(k) > 2:  # drop single-frame glitches
        k = np.concatenate([k[:1], (k[:-2].astype(int) + k[1:-1] + k[2:]) >= 2, k[-1:]])
    edges = np.flatnonzero(np.diff(k.astype(np.int8))) + 1
    bounds = np.concatenate([[0], edges, [len(k)]])
    runs = [(bool(k[a]), int(b - a)) for a, b in zip(bounds[:-1], bounds[1:])]
    marks = sorted(n for on, n in runs if on)
    if not marks:
        return None
    lo, hi = marks[0], marks[-1]
    if hi >= 2 * lo:                      # both dots and dashes present: split between the two clusters
        cut = (lo * hi) ** 0.5
        dot = float(np.mean([n for n in marks if n < cut]))
    else:                                 # all one kind: dots unless they're too long to be (under 10 WPM)
        dot = lo if lo <= 12 else lo / 3
    # the FFT window stretches marks and shrinks gaps by the same amount; averaging the two cancels it
    gaps = [n for on, n in runs[1:-1] if not on and n < 2 * dot]
    if gaps:
        dot = (dot + float(np.mean(gaps))) / 2
    text, sym = "", ""
    for on, n in runs:
        if on:
            sym += "-" if n >= 2 * dot + 1 else "."
        elif n >= 2 * dot and sym:
            text += CODE.get(sym, "?")
            sym = ""
            if n >= 5 * dot:
                text += " "
    if sym:
        text += CODE.get(sym, "?")
    return " ".join(text.split()), round(120 / dot)


def readable(text, wpm):
    """Noise and voice decode as strings of E, T and ?; real IDs have some variety."""
    chars = text.replace(" ", "")
    return (len(chars) >= 3 and len(set(chars)) >= 3 and 5 <= wpm <= 50
            and chars.count("?") <= len(chars) // 4 and sum(c in "ET" for c in chars) <= len(chars) // 2)


class Decoder:
    """Feed audio samples in any block size; get finished messages back as (text, wpm, tone_hz)."""

    def __init__(self):
        self.tail = np.zeros(0, np.float32)
        self.window = np.hanning(WIN)
        self.reset()

    def reset(self):
        self.keys, self.lock, self.quiet, self.held, self.peak, self.purity = [], None, 0, 0, 0.0, []

    def feed(self, x):
        x = np.concatenate([self.tail, np.asarray(x, np.float32)])
        nf = (len(x) - WIN) // HOP + 1
        if nf <= 0:
            self.tail = x
            return []
        frames = np.lib.stride_tricks.sliding_window_view(x, WIN)[::HOP][:nf] * self.window
        self.tail = x[nf * HOP:]
        p = np.abs(np.fft.rfft(frames, axis=1)) ** 2
        noise = np.median(p[:, NOISE], axis=1) + 1e-9
        out = []
        for row, nz in zip(p, noise):
            msg = self.step(row, nz)
            if msg:
                out.append(msg)
        return out

    def step(self, p, noise):
        if self.lock is None:             # idle: wait for a tone to stand out of the noise
            b = BAND.start + int(np.argmax(p[BAND]))
            if p[b] / noise < ON:
                return None
            self.lock = b
        level = p[self.lock - 1:self.lock + 2].max() / noise
        self.peak = max(self.peak, level)
        mid = self.peak ** 0.5
        down = level > (max(OFF, mid / 2) if self.keys and self.keys[-1] else max(ON, mid))
        self.keys.append(down)
        if down:
            self.purity.append(p[self.lock - 1:self.lock + 2].sum() / p[NOISE].sum())
        self.held = self.held + 1 if down else 0
        self.quiet = 0 if down else self.quiet + 1
        if self.held > MAX_MARK:
            self.reset()
        elif self.quiet >= END:
            keys, hz, pure = self.keys[:-self.quiet], self.lock * BIN_HZ, np.median(self.purity)
            self.reset()
            if pure < PURITY:
                return None
            d = decode(keys)
            if d and readable(*d):
                return d[0], d[1], round(hz)
        return None


def listen(source, on_message, on_state=lambda ok: None, active=lambda: True):
    """Read audio from a PipeWire/Pulse source forever, calling on_message(text, wpm, tone_hz, ts) per message."""
    while True:
        while not active():  # paused from the web UI: release the audio until started again
            time.sleep(1)
        cmd = ["parec", "--raw", "--format=s16le", f"--rate={RATE}", "--channels=1", "--latency-msec=200"]
        if source:
            cmd.append(f"--device={source}")
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except OSError as e:
            print(f"Morse decoder: {e}; retrying in 10s")
            on_state(False)
            time.sleep(10)
            continue
        on_state(True)
        dec = Decoder()
        while True:
            data = proc.stdout.read(RATE // 2 * 2)
            if not data or not active():
                break
            for text, wpm, hz in dec.feed(np.frombuffer(data, "<i2")):
                on_message(text, wpm, hz, time.time())
        proc.terminate()
        proc.wait()
        on_state(False)
        if active():
            print("Morse decoder: audio stream ended; restarting in 5s")
            time.sleep(5)


def synth(text, wpm=20, hz=800, rate=RATE, lead=0.5):
    """Keyed-tone audio for testing, with 5 ms rise/fall like a real keyer."""
    dot = 1.2 / wpm
    parts = []
    for i, word in enumerate(text.upper().split()):
        if i:
            parts.append((False, 7))
        for j, ch in enumerate(word):
            if j:
                parts.append((False, 3))
            for m, s in enumerate(LETTERS[ch]):
                if m:
                    parts.append((False, 1))
                parts.append((True, 3 if s == "-" else 1))
    env = np.concatenate([np.full(round(n * dot * rate), float(on)) for on, n in parts])
    ramp = np.ones(round(0.005 * rate)) / round(0.005 * rate)
    env = np.convolve(env, ramp, mode="same")
    tone = env * np.sin(2 * np.pi * hz * np.arange(len(env)) / rate)
    pad = np.zeros(int(rate * lead))
    return np.concatenate([pad, tone, pad, np.zeros(2 * rate)])
