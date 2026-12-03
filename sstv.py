"""SSTV (slow-scan TV) picture decoder, for the images the ISS sends on 145.800 MHz during ARISS events (PD120 or
PD180), and for Robot, Martin and Scottie pictures.

The audio is FM-demodulated to a frequency track (1200 Hz sync, 1500 black to 2300 white). A picture starts with a
VIS header: 300 ms of 1900 Hz, a 10 ms 1200 Hz break, 300 ms more of 1900 Hz, then a 1200 Hz start bit, seven data
bits and a parity bit (1100 Hz = 1, 1300 Hz = 0, 30 ms each, least significant first) and a stop bit; the 7-bit
number names the mode. After it, the whole picture's duration is recorded and decoded in one go: every line's sync
pulse is found and a straight line fitted through them, so a sound card running slightly fast or slow doesn't
slant the picture.
"""
import struct
import subprocess
import threading
import time
import zlib

import numpy as np

RATE = 12000
BIN = RATE // 1000   # 1 ms bins for spotting the VIS header
CENTER = 1700        # demodulate around the middle of the SSTV band


def _pd(scan, width, pairs):
    return {"line": [("sync", 20.0), ("porch", 2.08), ("Y0", scan), ("Cr", scan), ("Cb", scan), ("Y1", scan)],
            "width": width, "units": pairs, "rows": 2, "color": "ycc"}


def _martin(scan):
    return {"line": [("sync", 4.862), ("porch", 0.572), ("G", scan), ("sep", 0.572), ("B", scan), ("sep", 0.572),
                     ("R", scan), ("sep", 0.572)], "width": 320, "units": 256, "rows": 1, "color": "rgb"}


def _scottie(scan):
    return {"line": [("sep", 1.5), ("G", scan), ("sep", 1.5), ("B", scan), ("sync", 9.0), ("porch", 1.5),
                     ("R", scan)], "width": 320, "units": 256, "rows": 1, "color": "rgb"}


MODES = {  # VIS code -> (name, layout); times in ms
    95: ("PD120", _pd(121.6, 640, 248)), 96: ("PD180", _pd(183.04, 640, 248)), 97: ("PD240", _pd(244.48, 640, 248)),
    98: ("PD160", _pd(195.584, 512, 200)), 99: ("PD90", _pd(170.24, 320, 128)), 93: ("PD50", _pd(91.52, 320, 128)),
    94: ("PD290", _pd(228.8, 800, 308)),
    8: ("Robot36", {"line": [("sync", 9.0), ("porch", 3.0), ("Y", 88.0), ("sep", 4.5), ("porch", 1.5), ("C", 44.0)],
                    "width": 320, "units": 240, "rows": 1, "color": "robot"}),
    44: ("Martin1", _martin(146.432)), 40: ("Martin2", _martin(73.216)),
    60: ("Scottie1", _scottie(138.24)), 56: ("Scottie2", _scottie(88.064)), 76: ("ScottieDX", _scottie(345.6)),
}


def lowpass(cut, rate, taps):
    n = np.arange(taps) - (taps - 1) / 2
    h = np.sinc(2 * cut / rate * n) * np.hamming(taps)
    return h / h.sum()


class Demod:
    """Streaming FM demodulator: audio in, instantaneous frequency (Hz) out, one value per sample."""

    def __init__(self):
        self.h = lowpass(1400, RATE, 31).astype(np.complex64)
        self.n, self.tail, self.last = 0, np.zeros(len(self.h) - 1, np.complex64), np.complex64(1)

    def __call__(self, x):
        t = (self.n + np.arange(len(x))) / RATE
        self.n += len(x)
        z = np.asarray(x, np.float32) * np.exp(-2j * np.pi * CENTER * t).astype(np.complex64)
        z = np.concatenate([self.tail, z])
        self.tail = z[-(len(self.h) - 1):]
        z = np.convolve(z, self.h, mode="valid")
        prev = np.concatenate([[self.last], z[:-1]])
        self.last = z[-1]
        return (CENTER + np.angle(z * np.conj(prev)) * RATE / (2 * np.pi)).astype(np.float32)


def find_vis(b, e):
    """Is there a VIS header ending (stop bit done) at 1 ms bin e of b? -> VIS code or None."""
    if e < 900:
        return None
    near = lambda seg, f, tol: np.mean(np.abs(seg - f) < tol)
    stop, start = b[e - 30:e], b[e - 300:e - 270]
    if near(stop[5:-5], 1200, 80) < 0.7 or near(start[5:-5], 1200, 80) < 0.7:
        return None
    if near(b[e - 590:e - 310], 1900, 80) < 0.8 or near(b[e - 880:e - 620], 1900, 100) < 0.6:
        return None
    bits = []
    for i in range(8):
        m = float(np.median(b[e - 270 + 30 * i + 6:e - 270 + 30 * i + 24]))
        if abs(m - 1100) < 80:
            bits.append(1)
        elif abs(m - 1300) < 80:
            bits.append(0)
        else:
            return None
    code = sum(v << i for i, v in enumerate(bits[:7]))
    return code if sum(bits) % 2 == 0 and code in MODES else None  # even parity


def unit_ms(mode):
    return sum(ms for _, ms in MODES[mode][1]["line"])


def duration(mode):
    """Seconds of audio a picture in this mode takes after its VIS header (plus a little slack)."""
    m = MODES[mode][1]
    return m["units"] * unit_ms(mode) / 1000 * 1.01 + 1.0


def decode(f, mode):
    """f: frequency track starting right after the VIS stop bit. -> (H x W x 3 uint8 image, share of syncs found)."""
    name, m = MODES[mode]
    unit = unit_ms(mode) / 1000 * RATE
    off, t = 0.0, 0.0
    segs = {}
    for kind, ms in m["line"]:
        segs.setdefault(kind, []).append(t)  # start of each part of a line, in samples from the line's start
        if kind == "sync":
            sync_len = ms / 1000 * RATE
            off = t
        t += ms / 1000 * RATE
    # every sync pulse: runs of < 1350 Hz at least 60% of the sync's length
    low = np.concatenate([[False], f < 1350, [False]])
    edges = np.flatnonzero(np.diff(low.astype(np.int8)))
    starts, ends = edges[::2], edges[1::2]
    pulses = starts[(ends - starts) >= 0.6 * sync_len].astype(float)
    tol = max(0.01 * RATE, 3 * sync_len)
    found, guess = [], off
    for k in range(m["units"]):
        if len(pulses):
            j = int(np.argmin(np.abs(pulses - guess)))
            if abs(pulses[j] - guess) < tol:
                found.append((k, pulses[j]))
                guess = pulses[j]
        guess += unit
    if len(found) >= 3:  # straight line through the pulses, dropping outliers twice
        k, p = np.array(found, float).T
        keep = np.ones(len(k), bool)
        for _ in range(3):
            slope, icpt = np.polyfit(k[keep], p[keep], 1)
            err = np.abs(p - (icpt + slope * k))
            keep = err < max(3 * np.median(err[keep]), 0.002 * RATE)
    else:
        slope, icpt = unit, off
    scale = slope / unit  # how far the sender's clock is from ours
    cum = np.concatenate([[0.0], np.cumsum(f.astype(np.float64))])

    def scan(k, kind, idx, n_px, ms):
        """Mean frequency over each of n_px pixels of one scan, as 0-255."""
        a = icpt + slope * k - off * scale + segs[kind][idx] * scale
        edges_ = a + np.arange(n_px + 1) * ms / 1000 * RATE * scale / n_px
        lo = np.clip(edges_[:-1], 0, len(f) - 1).astype(int)
        hi = np.clip(np.maximum(edges_[1:].astype(int), lo + 1), 1, len(f))
        v = (cum[hi] - cum[lo]) / (hi - lo)
        return np.clip((v - 1500) / 800 * 255, 0, 255)

    ms_of = {kind: ms for kind, ms in m["line"]}
    w, units = m["width"], m["units"]
    img = np.zeros((units * m["rows"], w, 3))
    if m["color"] == "rgb":
        for k in range(units):
            img[k] = np.stack([scan(k, c, 0, w, ms_of[c]) for c in "RGB"], axis=1)
    elif m["color"] == "ycc":
        for k in range(units):
            cr, cb = scan(k, "Cr", 0, w, ms_of["Cr"]), scan(k, "Cb", 0, w, ms_of["Cb"])
            for r, yk in ((0, "Y0"), (1, "Y1")):
                img[2 * k + r] = ycc(scan(k, yk, 0, w, ms_of[yk]), cr, cb)
    else:  # Robot 36: each line carries Y plus one chroma, R-Y on even lines and B-Y on odd (the separator says which)
        ys, cs, is_cb = [], [], []
        for k in range(units):
            ys.append(scan(k, "Y", 0, w, 88.0))
            cs.append(scan(k, "C", 0, w // 2, 44.0).repeat(2))
            is_cb.append(scan(k, "sep", 0, 1, 4.5)[0] > (1900 - 1500) / 800 * 255)
        for k in range(units):
            mate = k + 1 if k + 1 < units and is_cb[k] != is_cb[k + 1] else k - 1 if k > 0 else k
            cr, cb = (cs[mate], cs[k]) if is_cb[k] else (cs[k], cs[mate])
            img[k] = ycc(ys[k], cr, cb)
    return np.clip(img, 0, 255).astype(np.uint8), len(found) / units


def ycc(y, cr, cb):
    """Full-range YCbCr (as JPEG and MMSSTV use) to RGB."""
    return np.stack([y + 1.402 * (cr - 128), y - 0.344136 * (cb - 128) - 0.714136 * (cr - 128),
                     y + 1.772 * (cb - 128)], axis=1)


def png(img):
    """A minimal PNG file for an H x W x 3 uint8 image."""
    h, w, _ = img.shape
    raw = b"".join(b"\0" + img[r].tobytes() for r in range(h))
    chunk = lambda kind, data: struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))


MIN_LOCK = 0.2  # fewer syncs found than this: noise that happened to look like a header, not a picture


def picture(mode, track):
    """Decode one recorded picture: (mode name, image, share of lines locked), or None if it isn't one."""
    img, lock = decode(track, mode)
    return (MODES[mode][0], img, lock) if lock >= MIN_LOCK else None


class Decoder:
    """Feed audio; get each picture's recording back as (VIS code, frequency track, start time) once it's all in.
    Decoding it (picture()) is left to the caller, so it can run off the audio thread."""

    def __init__(self):
        self.demod, self.n = Demod(), 0
        self.bins = np.zeros(0, np.float32)   # 1 ms frequency bins, the last 2 s
        self.bin0 = 0                         # absolute bin number of self.bins[0]
        self.part = np.zeros(0, np.float32)   # samples not yet binned
        self.capture, self.need, self.mode, self.t_start = None, 0, None, None
        self.done = []

    def feed(self, x, t0):
        f = self.demod(x)
        if self.capture is not None:
            self.capture.append(f)
            self.need -= len(f)
            if self.need <= 0:
                self.done.append((self.mode, np.concatenate(self.capture), self.t_start))
                self.capture = None
            self.n += len(f)
            return self._take()
        p = np.concatenate([self.part, f])
        nb = len(p) // BIN
        new = p[:nb * BIN].reshape(nb, BIN).mean(axis=1)
        self.part = p[nb * BIN:]
        first = len(self.bins)
        self.bins = np.concatenate([self.bins, new])
        for e in range(max(first, 900), len(self.bins) + 1):
            code = find_vis(self.bins, e)
            if code is not None:
                # the picture starts right after the stop bit: keep what's already arrived after it
                after = (len(self.bins) - e) * BIN + len(self.part)
                self.capture = [p[len(p) - after:]] if after else []
                self.mode, self.need = code, int(duration(code) * RATE) - after
                self.t_start = t0 + (len(x) - after) / RATE
                self.bins, self.part = np.zeros(0, np.float32), np.zeros(0, np.float32)
                print(f"SSTV: {MODES[code][0]} picture starting")
                break
        else:
            self.bins = self.bins[-2000:]
        self.n += len(f)
        return self._take()

    def _take(self):
        out, self.done = self.done, []
        return out

    def receiving(self):
        """(mode name, share done) while a picture is coming in, else None."""
        if self.capture is None:
            return None
        total = int(duration(self.mode) * RATE)
        return MODES[self.mode][0], 1 - self.need / total


def _finish(code, track, ts, on_picture):
    got = picture(code, track)
    if got:
        on_picture(got[0], png(got[1]), ts, got[2])
    else:
        print(f"SSTV: {MODES[code][0]} header heard, but no picture followed")


def listen(source, on_picture, on_state=lambda ok: None, active=lambda: True, now=None):
    """Read the jack forever, calling on_picture(mode, png bytes, start ts, lock share) per picture. Decoding a
    picture runs on its own thread so the audio keeps flowing. now: dict kept as {"sstv": (mode, share) or None}."""
    while True:
        while not active():
            time.sleep(1)
        cmd = ["parec", "--raw", "--format=s16le", f"--rate={RATE}", "--channels=1", "--latency-msec=200"]
        if source:
            cmd.append(f"--device={source}")
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except OSError as e:
            print(f"SSTV decoder: {e}; retrying in 10s")
            on_state(False)
            time.sleep(10)
            continue
        on_state(True)
        dec = Decoder()
        while True:
            data = proc.stdout.read(RATE // 2 * 2)
            if not data or not active():
                break
            x = np.frombuffer(data, "<i2").astype(np.float32)
            for code, track, ts in dec.feed(x, time.time() - len(x) / RATE):
                threading.Thread(target=_finish, args=(code, track, ts, on_picture), daemon=True).start()
            if now is not None:
                now["sstv"] = dec.receiving()
        proc.terminate()
        proc.wait()
        on_state(False)
        if active():
            print("SSTV decoder: audio stream ended; restarting in 5s")
            time.sleep(5)
