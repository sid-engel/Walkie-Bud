"""Software squelch for the laptop speaker: plays the radio audio, muted between transmissions.

The radio's own squelch chops weak AM transmissions into fragments, so it is left open, and the hiss between
transmissions is muted here instead. A carrier, AM or FM, quiets the radio's hiss above the voice band (AM through the
radio's AGC, FM through limiter quieting), so the gate opens when that hiss drops `level` steps of STEP_DB below its
usual level (voice.py uses the same measure to find airband transmissions). Level 0 passes everything. Audio is held
back a moment so a transmission's first word isn't cut, and the gate fades rather than clicks. It doesn't change the
volume of what it lets through (the user prefers their own Boost, below).

If the radio's squelch is on after all (the audio is mostly silence), there is nothing to gate and audio passes
through as it is.

Separately, a Denoiser softens the hiss that does play (inside transmissions, or everything with the squelch off):
it subtracts the hiss's own spectrum, learned while no carrier is up, and rolls off the treble where hiss is harshest
and voices carry little. Its strength (0-10) has its own slider.

Last, Boost (0-10, 3 dB a step, up to +30 dB) turns the speaker audio up by a fixed amount the user sets, with peaks
rounded off rather than clipped. It applies with the effects on or off.
"""
import collections
import queue
import subprocess
import threading
import time

import numpy as np

import voice

RATE, FRAME = voice.RATE, voice.FRAME  # 16 kHz, 30 ms frames
STEP_DB = 1.5        # dB of hiss drop per squelch level: 3 = 4.5 dB, about what airband carriers measured here
MAX_LEVEL = 10
SMOOTH = 10          # frames (0.3 s): the hiss must be under the threshold in most of these. Single 30 ms frames
                     # swing ~3 dB, and an average of a few still let static open it about a quarter of the time
HANG = 13            # frames (0.4 s) the gate stays open after the carrier drops: gaps between words
DELAY = 10           # frames (0.3 s) of audio held back, so the gate is open before a transmission's start plays
BOOST_DB = 3.0       # dB of gain per Boost step: 10 = +30 dB. 2 dB/step wasn't enough for a clean FM station,
                     # whose audio comes in ~25 dB under airband hiss
QUIET_SHARE = 0.8    # share of the last minute near-silent before the gate stops gating (see Gate.feed). At 50% it
                     # wrongly gave up on a clean FM repeater whose carrier was up about half the time
FLOOR_DECAY = 1.0 / 60 * FRAME / RATE  # dB per frame the learned hiss level may fall: 1 dB per minute. It rises at
                     # once, but a long transmission (a net, a ragchew: a minute or more with no hiss) must not become
                     # the "usual" level, or the gate starts closing on its own loud syllables. Reset on retune / input.
                     # At 1 dB per 20 s a net on 145.310 (carrier up ~98% of the time) slid it onto the carrier within
                     # ~7 min and 38% of speech was muted at level 3
RISE = 33            # frames (1 s): a full second of static lifts the hiss level at once, even when it's too rare to
                     # move the percentile (a repeater dropping its carrier for a second or two between overs)
STATIC_DB = 1.0      # hiss within this many dB of its usual level: no carrier, so the frame teaches the Denoiser
LISTEN_BACKLOG = 100  # frames (3 s) queued per remote listener before its audio is dropped


class Denoiser:
    """Streams 30 ms frames through spectral subtraction plus a treble roll-off, both scaled by strength 0-10.
    Half-overlapping sqrt-Hann windows (analysis and synthesis) add back up to exactly the input when nothing is
    removed; the output runs half a frame (15 ms) behind."""

    def __init__(self):
        self.half = FRAME // 2
        self.win = np.sqrt(np.hanning(FRAME + 1)[:-1])
        self.hz = np.fft.rfftfreq(FRAME, 1 / RATE)
        self.voice_band = (self.hz >= 300) & (self.hz <= 3000)
        self.prev = np.zeros(self.half)  # last half-frame of input
        self.tail = np.zeros(self.half)  # overlap-add carry
        self.noise, self.g = None, None  # hiss power per bin; last gains, smoothed against "musical" flutter

    def process(self, f, strength, static):
        out = []
        for h in (f[:self.half], f[self.half:]):
            buf = np.concatenate([self.prev, h])
            self.prev = h
            spec = np.fft.rfft(buf * self.win)
            p = np.abs(spec) ** 2
            if static:
                self.noise = p if self.noise is None else 0.97 * self.noise + 0.03 * p
            if strength <= 0 or self.noise is None:
                g = np.ones_like(p)
            else:
                over = 0.5 * strength                    # how much of the learned hiss to subtract (up to 5x)
                # never cut a bin more than 2 dB per step in the voice band (weak AM voices sit inside the hiss
                # there, so cutting it cuts them too) or 4 dB per step outside it, where the hiss is harshest
                floor = np.where(self.voice_band, 10 ** (-2 * strength / 20), 10 ** (-4 * strength / 20))
                g = np.clip(1 - over * self.noise / (p + 1e-9), floor, 1)
                cutoff = 6500 - 400 * strength           # treble roll-off: 6.5 kHz at 0 down to 2.5 kHz at 10
                g *= np.clip(1 - (self.hz - cutoff) / 1000, 0.02, 1)
            self.g = g if self.g is None else 0.5 * self.g + 0.5 * g
            y = np.fft.irfft(spec * self.g, FRAME) * self.win
            out.append(self.tail + y[:self.half])
            self.tail = y[self.half:]
        return np.concatenate(out)


class Gate:
    """Feed 30 ms frames; get each frame back DELAY frames later with the squelch applied."""

    def __init__(self):
        self.hiss = collections.deque(maxlen=voice.HISS_WINDOW)
        self.quiet = collections.deque(maxlen=voice.HISS_WINDOW)  # near-silent frames (strong FM carrier, or radio squelch)
        self.recent = collections.deque(maxlen=SMOOTH)
        self.second = collections.deque(maxlen=RISE)
        self.held = collections.deque()
        self.floor, self.n, self.hang = None, 0, 0
        self.clipped = collections.deque(maxlen=100)  # last 3 s: frames that hit full scale at the input
        self.in_rms = 0.0
        self.gain = 0.0
        self.state = {"open": True, "drop": 0.0, "mode": "learning"}
        self.denoise = Denoiser()

    def relearn(self):
        """Forget the usual hiss level, e.g. after a retune or an input volume change: it's no longer valid."""
        self.hiss.clear()
        self.quiet.clear()
        self.second.clear()
        self.floor, self.n = None, 0

    def feed(self, f, level, hiss_cut=0, boost=0):
        _, _, _, _, hiss = voice.frame_stats(f)
        rms = float(np.sqrt(np.mean(f ** 2)))
        self.in_rms += 0.05 * (rms - self.in_rms)
        self.clipped.append(bool(np.abs(f).max() >= 32000))
        self.hiss.append(hiss)
        self.quiet.append(rms <= voice.MIN_RMS)
        self.recent.append(hiss)
        self.second.append(hiss)
        self.n += 1
        if self.floor is None or self.n % 10 == 0:
            pct = float(np.percentile(self.hiss, voice.HISS_PCT))
            self.floor = pct if self.floor is None else max(pct, self.floor - 10 * FLOOR_DECAY)
            if len(self.second) == RISE:
                self.floor = max(self.floor, float(np.median(self.second)))
        drop = self.floor - float(np.median(self.recent))
        if level <= 0:
            mode, carrier = "off", True
        elif sum(self.quiet) > QUIET_SHARE * len(self.quiet):
            # Nearly always silent: a strong, clean FM station (its carrier quiets the receiver completely) or the
            # radio's own squelch. Then the "usual hiss" is silence, so a drop can't be measured; there's little
            # hiss to mute anyway, so play what comes through.
            mode, carrier = "quiet", True
        elif self.n < 100:
            mode, carrier = "learning", True        # 3 s to learn the usual hiss; don't mute blind
        else:
            mode, carrier = "on", sum(self.floor - h >= level * STEP_DB for h in self.recent) * 2 > len(self.recent)
        self.hang = HANG if carrier else max(0, self.hang - 1)
        is_open = self.hang > 0
        self.state = {"open": is_open, "drop": round(drop, 1), "mode": mode, "in_rms": round(self.in_rms),
                      "clipping": sum(self.clipped) > 2}
        self.held.append((f, self.n > 100 and self.floor - hiss < STATIC_DB))
        if len(self.held) <= DELAY:
            return None
        out, static = self.held.popleft()
        out = self.denoise.process(out, hiss_cut, static)
        target = (1.0 if is_open else 0.0) * 10 ** (boost * BOOST_DB / 20)
        ramp = np.linspace(self.gain, target, len(out), endpoint=False)  # fade over the frame: no clicks
        self.gain = target
        y = out * ramp
        if boost > 0:  # round off peaks instead of clipping them: tanh is linear for quiet audio, saturates smoothly
            y = 32767 * np.tanh(y / 32767)
        return np.clip(y, -32768, 32767).astype("<i2")


class Speaker:
    """Radio audio through a Gate, on the laptop speaker and/or to remote listeners (the web UI's Listen button).
    start() / stop() turn the laptop speaker on and off; listen() / unlisten() add and drop a listener. The audio
    runs while either wants it."""

    def __init__(self, source, sink, level=lambda: 3, hiss_cut=lambda: 0, boost=lambda: 0):
        self.source, self.sink, self.level, self.hiss_cut, self.boost = source, sink, level, hiss_cut, boost
        self.thread, self.stopping = None, threading.Event()
        self.gate = Gate()
        self.local = False       # playing on the laptop speaker
        self.listeners = set()   # queue.Queue per remote listener, fed the same 16 kHz s16le audio
        self.change = threading.Lock()

    @property
    def running(self):
        return self.local and bool(self.thread and self.thread.is_alive())

    @property
    def active(self):
        """Audio is being processed, for the speaker or a listener (the web UI's squelch meter)."""
        return bool(self.thread and self.thread.is_alive())

    def start(self):
        with self.change:
            self.local = True
            self.wake()

    def stop(self):
        with self.change:
            self.local = False
            self.settle()

    def listen(self):
        q = queue.Queue(maxsize=LISTEN_BACKLOG)
        with self.change:
            self.listeners.add(q)
            self.wake()
        return q

    def unlisten(self, q):
        with self.change:
            self.listeners.discard(q)
            self.settle()

    def wake(self):
        if not (self.thread and self.thread.is_alive()):
            self.stopping.clear()
            self.thread = threading.Thread(target=self.run, daemon=True)
            self.thread.start()

    def settle(self):
        if not self.local and not self.listeners and self.thread:
            self.stopping.set()
            self.thread.join(timeout=3)

    def send(self, out):
        """Hand a frame to every listener; one too far behind (stalled network) loses audio, not the others' time."""
        for q in list(self.listeners):
            try:
                q.put_nowait(out)
            except queue.Full:
                pass

    def run(self):
        while not self.stopping.is_set():
            rec = subprocess.Popen(["parec", "--raw", "--format=s16le", f"--rate={RATE}", "--channels=1",
                                    "--latency-msec=30", f"--device={self.source}"],
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            play = subprocess.Popen(["pacat", "--playback", "--raw", "--format=s16le", f"--rate={RATE}",
                                     "--channels=1", "--latency-msec=60", f"--device={self.sink}"],
                                    stdin=subprocess.PIPE, stderr=subprocess.DEVNULL)
            self.gate = Gate()
            try:
                while not self.stopping.is_set():
                    data = rec.stdout.read(FRAME * 2 * 2)  # two frames at a time: low latency
                    if not data:
                        break
                    x = np.frombuffer(data, "<i2").astype(np.float32)
                    for f in x[:len(x) // FRAME * FRAME].reshape(-1, FRAME):
                        out = self.gate.feed(f, self.level(), self.hiss_cut(), self.boost())
                        if out is not None:
                            if self.local:
                                play.stdin.write(out.tobytes())
                            self.send(out.tobytes())
                    play.stdin.flush()
            except (BrokenPipeError, OSError) as e:
                print(f"speaker: {e}")
            finally:
                for p in (rec, play):
                    p.terminate()
                    p.wait()
            if not self.stopping.is_set():
                print("speaker: audio stream ended; restarting in 2s")
                time.sleep(2)
