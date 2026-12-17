"""Independent LoRa modulator (numpy) used to test the engine."""
import json
import math
import os
import subprocess
import tempfile

import numpy as np

FS, BW, CENTER = 2e6, 125e3, 867.8e6
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CHANNELS = [867.1e6 + 200e3 * i for i in range(8)]


def crc16(data):
    c = 0
    for b in data:
        c ^= b << 8
        for _ in range(8):
            c = ((c << 1) ^ 0x1021 if c & 0x8000 else c << 1) & 0xFFFF
    return c


def codeword(n, cr):
    """Nibble -> list of 4+cr bits in transmission order."""
    b = [n >> i & 1 for i in range(4)]
    if cr == 1:
        return b + [b[0] ^ b[1] ^ b[2] ^ b[3]]
    return (b + [b[0] ^ b[1] ^ b[2], b[1] ^ b[2] ^ b[3], b[0] ^ b[1] ^ b[3], b[0] ^ b[2] ^ b[3]])[:4 + cr]


def symbols(payload, sf, cr=1, crc=True):
    """Payload -> list of chirp start bins, explicit header."""
    n = []
    w = 0xFF
    for b in payload:
        v = b ^ w
        n += [v & 15, v >> 4]
        w = (w << 1 | (w >> 7 ^ w >> 5 ^ w >> 4 ^ w >> 3) & 1) & 0xFF
    if crc:
        c = crc16(payload[:-2]) ^ payload[-1] ^ payload[-2] << 8
        n += [c >> 4 * i & 15 for i in range(4)]
    L = len(payload)
    h = [L >> 4, L & 15, cr << 1 | crc]
    bits = [h[i] >> (3 - k) & 1 for i in range(3) for k in range(4)]
    rows = ["111100000000", "100011100001", "010010011010", "001001010111", "000100101111"]
    chk = [sum(int(r) & b for r, b in zip(row, bits)) & 1 for row in rows]
    n = h + [chk[0], chk[1] << 3 | chk[2] << 2 | chk[3] << 1 | chk[4]] + n
    ldro = (1 << sf) / BW > 0.016
    out, first = [], True
    while n or first:
        rows_n, c, red = (sf - 2, 4, True) if first else (sf - 2 * ldro, cr, ldro)
        block, n, first = n[:rows_n], n[rows_n:], False
        cws = [codeword(x, c) for x in block + [0] * (rows_n - len(block))]
        for i in range(4 + c):
            g = 0
            for j in range(rows_n):
                g = g << 1 | cws[(i - j - 1) % rows_n][i]
            m = 0
            while g:
                m ^= g
                g >>= 1
            out.append(((m << 2 if red else m) + 1) % (1 << sf))
    return out


def modulate(payload, sf, cr=1, crc=True, sync=0x34, preamble=8, inverted=False, ppm=0.0, freq=868.1e6, delay=0.0):
    """Unit-amplitude packet at FS centred on 0 Hz; ppm moves carrier and symbol clock together."""
    N = 1 << sf
    seq = [(0, 1)] * preamble + [((sync >> 4) * 8, 1), ((sync & 15) * 8, 1), (0, -1), (0, -1), (0, -0.25)]
    seq += [(s, 1) for s in symbols(payload, sf, cr, crc)]
    lens = np.array([N * (0.25 if k == -0.25 else 1) for _, k in seq])
    edge = np.concatenate([[0], np.cumsum(lens)])
    rate = BW * (1 + ppm * 1e-6) / FS  # chips per sample
    u = (np.arange(math.ceil(edge[-1] / rate) + 1) - delay) * rate
    u = u[(u >= 0) & (u < edge[-1])]
    k = np.searchsorted(edge, u, side="right") - 1
    v = u - edge[k]
    s = np.array([x for x, _ in seq], float)[k]
    d = np.where(np.array([y for _, y in seq])[k] > 0, 1.0, -1.0)
    ph = d * (v * v / (2 * N) + (s / N - 0.5) * v - np.where(v >= N - s, v - (N - s), 0))
    x = np.exp(2j * np.pi * ph)
    if inverted:
        x = x.conj()
    return x * np.exp(2j * np.pi * ppm * 1e-6 * freq * np.arange(len(x)) / FS)


class Scene:
    """A stretch of received spectrum: noise plus packets at chosen times, channels and SNRs."""

    def __init__(self, seconds, seed=1, noise=0.05):
        self.rng = np.random.default_rng(seed)
        self.n, self.noise = int(seconds * FS), noise  # noise: rms amplitude over the full 2 MHz
        r = self.rng
        self.x = (r.standard_normal(self.n, np.float32) + 1j * r.standard_normal(self.n, np.float32)) * (noise / math.sqrt(2))

    def add(self, t, freq, snr, payload, sf, **kw):
        """snr is in the 125 kHz channel bandwidth, in dB."""
        p = modulate(payload, sf, freq=freq, delay=self.rng.random(), **kw)
        a = self.noise * math.sqrt(BW / FS) * 10 ** (snr / 20)
        i = int(t * FS)
        p = p[:self.n - i]
        w = 2j * np.pi * (freq - CENTER) / FS
        self.x[i:i + len(p)] += (a * p * np.exp(w * np.arange(len(p)) + 1j * self.rng.uniform(0, 6.28))).astype(np.complex64)

    def run(self):
        """Quantise to 8 bits like the dongle and run the engine. Returns the packets."""
        iq = np.empty(2 * self.n, np.float32)
        iq[::2], iq[1::2] = self.x.real, self.x.imag
        raw = np.clip(np.round(iq * 128 + 127.5), 0, 255).astype(np.uint8)
        with tempfile.NamedTemporaryFile(suffix=".cu8") as f:
            raw.tofile(f)
            f.flush()
            out = subprocess.run([ROOT + "/lora-engine", "--file", f.name], capture_output=True, text=True, check=True).stdout
        return [p for p in map(json.loads, out.splitlines()) if p["type"] == "packet"]


def airtime(n, sf, cr=1, crc=True):
    return (12.25 + len(symbols(bytes(n), sf, cr, crc))) * (1 << sf) / BW


def join_request(rng, dev_eui=None, nonce=0):
    dev = dev_eui if dev_eui is not None else rng.bytes(8)
    return b"\x00" + bytes(8) + dev[::-1] + nonce.to_bytes(2, "little") + rng.bytes(4)
