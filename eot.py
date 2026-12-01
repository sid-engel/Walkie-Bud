"""Railroad End-of-Train (EOT) telemetry decoder: 1200 baud MSK (1200/1800 Hz) audio from the radio's speaker output.

Frame layout and check bits follow Eric Reuter's PyEOT (DEF CON 26): after the bit sync, an 11-bit frame sync,
45 data bits and 18 BCH check bits (XORed with a fixed key). Fields are sent least significant bit first.
"""
import subprocess
import time

import numpy as np

RATE = 24000
SPB = RATE // 1200                          # samples per bit
SYNC = b"10101011100010010"                 # end of bit sync + frame sync
SKIP = 6                                    # bit-sync bits at the front of SYNC
NBITS = 74                                  # frame sync + data + check bits
GENERATOR = int("1111001101000001111", 2)
CIPHER = int("101011011101110000", 2)
BATTERY = {"11": "OK", "10": "Low", "01": "Very low", "00": "Not monitored"}


def checkbits(data):
    """BCH check bits for a bit string: remainder of data * x^18 divided by the generator."""
    r = int(data, 2) << 18
    for i in range(r.bit_length() - 1, 17, -1):
        if r >> i & 1:
            r ^= GENERATOR << (i - 18)
    return r


def valid(bits):
    return len(bits) == NBITS and checkbits(bits[11:56][::-1]) ^ CIPHER == int(bits[56:74], 2)


def fields(bits):
    """Decode a 74-bit frame (as a '0'/'1' string) into named fields."""
    num = lambda a, b: int(bits[a:b][::-1], 2)
    msg_type = bits[15:18]
    return {"unit": num(18, 35), "pressure": num(35, 42), "battery": BATTERY[bits[13:15][::-1]],
            "battery_pct": round(num(42, 49) / 127 * 100), "msg_type": msg_type,
            "arm": ("Arming" if bits[51] == "0" else "Armed") if msg_type == "111" else "Normal",
            "valve_ok": bits[50] == "1", "turbine": bits[52] == "1", "motion": bits[53] == "1",
            "marker_battery_ok": bits[54] == "1", "marker_light": bits[55] == "1"}


def soft_bits(x):
    """Per-sample frequency discriminator output, summed over one bit: > 0 means the 1200 Hz (mark) tone."""
    n = np.arange(len(x))
    z = x * np.exp(-2j * np.pi * 1500 * n / RATE)        # put the two tones at -300 / +300 Hz
    z = np.convolve(z, np.ones(8) / 8, mode="same")       # notch the image near 3 kHz
    f = np.angle(z[1:] * np.conj(z[:-1]))
    return -np.convolve(f, np.ones(SPB), mode="valid")


def find_frames(d):
    """Yield (sample offset, bits) for every valid frame in discriminator output d, any bit phase or polarity."""
    for phase in range(SPB):
        s = d[phase::SPB] > 0
        for bits in (s, ~s):
            text = bits.astype(np.uint8).tobytes().replace(b"\x00", b"0").replace(b"\x01", b"1")
            i = text.find(SYNC)
            while i >= 0:
                frame = text[i + SKIP:i + SKIP + NBITS].decode()
                if valid(frame):
                    yield (i + SKIP) * SPB + phase, frame
                i = text.find(SYNC, i + 1)


def listen(source, on_frame, on_state=lambda ok: None, active=lambda: True):
    """Read audio from a PipeWire/Pulse source forever, calling on_frame(bits) for each new frame."""
    block, keep = RATE // 2, 120 * SPB        # half-second reads; keep enough history to span one frame
    while True:
        while not active():  # paused from the web UI: release the audio until started again
            time.sleep(1)
        cmd = ["parec", "--raw", "--format=s16le", f"--rate={RATE}", "--channels=1", "--latency-msec=200"]
        if source:
            cmd.append(f"--device={source}")
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except OSError as e:
            print(f"EOT decoder: {e}; retrying in 10s")
            on_state(False)
            time.sleep(10)
            continue
        on_state(True)
        buf, start, recent = np.zeros(0, np.float32), 0, {}  # start = absolute sample index of buf[0]
        while True:
            data = proc.stdout.read(block * 2)
            if not data or not active():
                break
            buf = np.concatenate([buf, np.frombuffer(data, "<i2").astype(np.float32)])
            now = time.time()
            for off, bits in find_frames(soft_bits(buf)):
                at = start + off
                # the same frame shows up at neighbouring bit phases and again in the overlap
                if any(abs(at - a) < NBITS * SPB for a in recent.get(bits, [])):
                    continue
                recent.setdefault(bits, []).append(at)
                on_frame(bits, now)
            recent = {b: [a for a in v if start + len(buf) - a < 4 * RATE] for b, v in recent.items()}
            recent = {b: v for b, v in recent.items() if v}
            drop = max(0, len(buf) - keep)
            buf, start = buf[drop:], start + drop
        proc.terminate()
        proc.wait()
        on_state(False)
        if active():
            print("EOT decoder: audio stream ended; restarting in 5s")
            time.sleep(5)


def synth(bits, rate=RATE, lead=0.2):
    """Continuous-phase FSK audio for testing: 1 = 1200 Hz, 0 = 1800 Hz."""
    freqs = np.repeat([1200 if b == "1" else 1800 for b in bits], rate // 1200)
    phase = np.cumsum(2 * np.pi * freqs / rate)
    pad = np.zeros(int(rate * lead))
    return np.concatenate([pad, np.sin(phase), pad])


def encode(unit, pressure, motion=True, battery="11", pct=80):
    """Build a frame (for tests) with the given fields; inverse of fields()."""
    lsb = lambda v, n: format(v, f"0{n}b")[::-1]
    data = ("00" + battery[::-1] + "000" + lsb(unit, 17) + lsb(pressure, 7) + lsb(round(pct * 127 / 100), 7)
            + "0110" + ("1" if motion else "0") + "11")
    check = format(checkbits(data[::-1]) ^ CIPHER, "018b")
    return "11100010010" + data + check
