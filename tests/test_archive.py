import http.client
import json
import os
import struct
import subprocess
import tempfile
import threading
import time
import unittest

import numpy as np

from sniffer.archive import BINS, ROW, SEGMENT, Archive
from sniffer.server import HttpServer, make_handler
from sniffer.store import Store
from tests.lora_mod import BW, CENTER, CHANNELS, FS, ROOT, Scene, airtime, join_request
from tests.test_server import pkt

ENGINE = ROOT + "/lora-engine"


def row(t, fill=0):
    return struct.pack("<d", t) + bytes([fill]) * BINS


class EngineOutputs(unittest.TestCase):
    """One scene through the real engine: packet signals and waterfall."""

    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.dir.cleanup)
        s = Scene(2, seed=21)
        cls.a, cls.b = join_request(s.rng), join_request(s.rng)
        s.add(0.5, CHANNELS[6], 12, cls.a, 7, ppm=-10)
        s.add(0.7, CHANNELS[1], 3, cls.b, 10, ppm=8)
        iq = np.empty(2 * s.n, np.float32)
        iq[::2], iq[1::2] = s.x.real, s.x.imag
        cls.cap = cls.dir.name + "/cap.cu8"
        np.clip(np.round(iq * 128 + 127.5), 0, 255).astype(np.uint8).tofile(cls.cap)
        os.mkdir(cls.dir.name + "/sig")
        out = subprocess.run([ENGINE, "--file", cls.cap, "--epoch", "1000", "--iq-dir", cls.dir.name + "/sig", "--spectrum",
                              cls.dir.name + "/spec"], capture_output=True, text=True, check=True).stdout
        cls.pk = {p["payload"]: p for p in map(json.loads, out.splitlines()) if p["type"] == "packet"}

    def test_signal_covers_packet_and_decodes_again(self):
        for want, sf in ((self.a, 7), (self.b, 10)):
            p = self.pk[want.hex()]
            s = p["signal"]
            f = self.dir.name + "/sig/" + s["file"]
            self.assertEqual(os.path.getsize(f), 2 * s["samples"])
            self.assertAlmostEqual(s["start"], p["time"] - 0.008, delta=1e-3)
            self.assertAlmostEqual(s["samples"] / s["rate"], airtime(23, sf) + 0.016, delta=2e-3)
            out = subprocess.run([ENGINE, "--file", f, "--format", "ci8", "--rate", str(s["rate"]), "--center", str(p["freq"]),
                                  "--channel", str(p["freq"])], capture_output=True, text=True, check=True).stdout
            got = [g["payload"] for g in map(json.loads, out.splitlines()) if g["type"] == "packet" and g["crc_ok"]]
            self.assertEqual(got, [want.hex()])

    def test_waterfall_shows_packet_at_right_time_and_frequency(self):
        d = np.fromfile(self.dir.name + "/spec", np.dtype([("t", "<f8"), ("v", "u1", BINS)]))
        np.testing.assert_allclose(np.diff(d["t"]), 0.05, atol=1e-6)
        self.assertAlmostEqual(d["t"][0], 1000)
        db = d["v"] / 2 - 127.5
        freq = CENTER - FS / 2 + np.arange(BINS) * FS / BINS
        hot = db > np.median(db[:8]) + 8
        r = np.where(hot[:, abs(freq - CHANNELS[6]) < BW / 2].mean(1) > 0.5)[0]
        self.assertEqual([round(x, 2) for x in d["t"][r]], [1000.5, 1000.55])
        self.assertLess(hot[r][:, abs(freq - CHANNELS[6]) > BW].mean(), 0.02)

    def test_spectrogram_level_of_full_scale_tone(self):
        n = np.arange(4096)
        x = 100 * np.exp(2j * np.pi * n * 10 / 128)
        raw = np.stack([x.real, x.imag], 1).round().astype(np.int8).tobytes()
        out = subprocess.run([ENGINE, "--spectrogram", "-", "--format", "ci8", "--scale", "0.01", "--fft", "128", "--step", "64"],
                             input=raw, capture_output=True, check=True).stdout
        v = np.frombuffer(out, np.uint8).reshape(-1, 128)
        self.assertEqual(len(v), (4096 - 128) // 64 + 1)
        self.assertTrue((v.argmax(1) == 64 + 10).all())
        np.testing.assert_allclose(v.max(1) / 2 - 127.5, 0, atol=0.6)


class Base(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.dir = d.name

    def make(self, **kw):
        self.store = Store(self.dir + "/p.db", retain_hours=24)
        self.ar = Archive(self.dir, self.store, min_free_gb=0, **kw)
        self.store.drop_signal = self.ar.drop_signal
        self.addCleanup(self.ar.close)

    def packet(self, t, size=1000, **kw):
        name = "sig_%d_868100000_sf7_%d.ci8" % (t * 1e6, np.random.randint(1 << 30))
        with open(self.ar.signal_path(name), "wb") as f:
            f.write(bytes(size))
        return self.store.add(pkt(time=t, payload=os.urandom(23).hex() if "payload" not in kw else kw.pop("payload"),
                                  signal=dict(file=name, start=t, rate=250000, samples=size // 2, scale=0.001), **kw))


class Retention(Base):
    def files(self):
        return len(os.listdir(self.ar.signals))

    def test_age_and_keep(self):
        self.make(signal_hours=1)
        now = time.time()
        old, kept, new = self.packet(now - 4000), self.packet(now - 4000), self.packet(now - 10)
        ancient = self.packet(now - 90000)
        self.assertTrue(self.store.keep(kept, True) and self.store.keep(ancient, True))
        self.ar.purge()
        self.store.purge()
        self.assertEqual(self.files(), 3)
        self.assertNotIn("signal", self.store.get(old))  # packet stays, signal gone
        self.assertTrue(self.store.get(kept)["signal"]["kept"] and self.store.get(ancient))
        self.assertIn("signal", self.store.get(new))
        self.store.keep(kept, False)
        self.ar.purge()
        self.assertEqual(self.files(), 2)

    def test_cap_drops_oldest_first(self):
        self.make(signal_hours=1, signal_max_gb=5000 / 1e9)
        now = time.time()
        ids = [self.packet(now - 100 + i) for i in range(8)]
        self.ar.purge()
        self.assertEqual(["signal" in self.store.get(i) for i in ids], [False] * 3 + [True] * 5)

    def test_duplicate_leaves_one_signal(self):
        self.make()
        a = self.packet(5000.0, payload="00" * 23, rssi_dbfs=-50)
        self.packet(5000.001, payload="00" * 23, rssi_dbfs=-70)
        self.assertEqual(self.packet(5000.001, size=600, payload="00" * 23, rssi_dbfs=-20), a)
        self.assertEqual((self.files(), self.store.get(a)["signal"]["samples"]), (1, 300))

    def test_raw_expiry_only_while_recording(self):
        for hours, left in ((0, 2), (1, 1)):
            self.make(raw_hours=hours)
            for age in (5000, 60):
                open(self.ar.raw + "/raw_%d.cu8" % ((time.time() - age) * 1e6), "wb").write(bytes(400))
            self.ar.purge()
            self.assertEqual(len(os.listdir(self.ar.raw)), left)
            for f in os.listdir(self.ar.raw):
                os.unlink(self.ar.raw + "/" + f)


class Waterfall(Base):
    def test_history_spans_files(self):
        self.make()
        for i in range(50):
            self.ar.add_row(row(1000 + i * SEGMENT / 20, i))
        self.assertGreater(len(os.listdir(self.ar.spectrum)), 2)
        got = [r[8] for r in self.ar.rows(1000 + 5 * 15, 1000 + 45 * 15)]
        self.assertEqual(got, list(range(5, 45)))
        self.assertEqual([r[8] for r in self.ar.rows(1000, 1e9, every=10)], [9, 19, 29, 39, 49])

    def test_history_then_live_without_gap_or_repeat(self):
        self.make()
        for i in range(200):
            self.ar.add_row(row(1000 + i * 0.05, i))
        g, got = self.ar.rows(since=1005), []
        for i in range(200, 400):
            got.append(struct.unpack_from("<d", next(g))[0])
            self.ar.add_row(row(1000 + i * 0.05))
        while len(got) < 300:
            got.append(struct.unpack_from("<d", next(g))[0])
        g.close()
        np.testing.assert_allclose(np.diff(got), 0.05, atol=1e-6)
        self.assertEqual(self.ar.viewers, set())


class Api(Base):
    def start(self, **kw):
        self.make(**kw)
        srv = HttpServer(("127.0.0.1", 0), make_handler(self.store, None, self.ar, ENGINE, CENTER, "http://ui"))
        self.port = srv.server_port
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

    def req(self, path, method="GET"):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(c.close)
        c.request(method, path)
        return c.getresponse()

    def test_packet_signal_spectrogram_and_keep(self):
        self.start()
        i = self.packet(time.time(), size=8000)
        r = self.req("/packets/%d/signal" % i)
        self.assertEqual((r.status, r.getheader("X-Sample-Rate"), len(r.read())), (200, "250000", 8000))
        r = self.req("/packets/%d/spectrogram?fft=64&step=16" % i)
        self.assertEqual(len(r.read()), 64 * int(r.getheader("X-Rows")))
        self.assertEqual((r.getheader("X-Freq-Low"), r.getheader("Access-Control-Allow-Origin")), ("867975000.0", "http://ui"))
        self.assertTrue(json.load(self.req("/packets/%d/keep" % i, "POST"))["signal"]["kept"])
        self.assertFalse(json.load(self.req("/packets/%d/keep" % i, "DELETE"))["signal"]["kept"])
        for path, code in (("/packets/99/signal", 404), ("/packets/%d/spectrogram?fft=100" % i, 400), ("/packets/%d/signal?x=1" % i, 400),
                           ("/raw", 400), ("/raw?since=1&until=5", 404), ("/raw?since=1&until=500", 400), ("/waterfall?every=0", 400),
                           ("/waterfall?since=5&until=1", 400), ("/waterfall?since=1&until=5", 200), ("/waterfall?until=5", 200)):
            self.assertEqual(self.req(path).status, code, path)

    def test_live_waterfall_and_disconnect(self):
        self.start()
        r = self.req("/waterfall")
        end = time.time() + 5
        while not self.ar.viewers and time.time() < end:
            time.sleep(0.01)
        self.ar.add_row(row(2000, 7))
        self.assertEqual(r.read(ROW), row(2000, 7))
        r.close()
        while self.ar.viewers and time.time() < end + 8:
            self.ar.add_row(row(time.time()))
            time.sleep(0.02)
        self.assertEqual(self.ar.viewers, set())

    def test_stalled_viewer_does_not_block(self):
        self.start()
        r = self.req("/waterfall")  # held open, never read
        time.sleep(0.2)
        t = time.time()
        for i in range(20000):  # 20 MB, far beyond any socket buffer
            self.ar.add_row(row(3000 + i * 0.05))
        self.assertLess(time.time() - t, 5)
        self.assertEqual([len(v.rows) for v in self.ar.viewers], [200])
        r.close()

    def test_raw_slice_across_segments_stops_at_gap(self):
        self.start(raw_hours=1)
        data = np.random.default_rng(1).integers(0, 256, 12_000_000, np.uint8)  # 3 s
        for t, d in ((1000, data[:4_000_000]), (1001, data[4_000_000:8_000_000]), (1005, data[8_000_000:])):
            d.tofile(self.ar.raw + "/raw_%d.cu8" % (t * 10**6))
        r = self.req("/raw?since=1000.5&until=1001.5")
        self.assertEqual(r.read(), data[2_000_000:6_000_000].tobytes())
        r = self.req("/raw?since=999&until=1006")
        self.assertEqual((len(r.read()), r.getheader("X-Start-Time")), (8_000_000, "1000.000000"))
        r = self.req("/raw/spectrogram?since=1000.2&until=1000.4&fft=1024&step=1024")
        self.assertEqual(len(r.read()), 1024 * int(r.getheader("X-Rows")))


if __name__ == "__main__":
    unittest.main()
