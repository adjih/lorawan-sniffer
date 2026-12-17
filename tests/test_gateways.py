import base64
import json
import os
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler

from sniffer.gateways import TtnFeed, epoch
from sniffer.server import HttpServer
from sniffer.store import Store, lora_airtime
from tests.lora_mod import airtime
from tests.test_server import DATA, JOIN, pkt


def gw(t, payload=DATA, sf=7, gid="gw1", freq=868100000, rssi=-90.0):
    """Gateway uplink whose transmission started at t, reported 0.1 s after its end."""
    return dict(source="ttn", gateway_id=gid, received_at=t + lora_airtime(len(payload) // 2, sf, 125000) + 0.1, freq=freq, bw=125000,
                sf=sf, rssi=rssi, snr=5.0, payload=payload)


def data(i):
    return DATA[:12] + "%04x" % i + DATA[16:]


class Matching(unittest.TestCase):
    def setUp(self):
        self.s = Store(":memory:")

    def test_airtime_formula_agrees_with_modulator(self):
        for sf in range(7, 13):
            for n in (5, 23, 51):
                self.assertAlmostEqual(lora_airtime(n, sf, 125000), airtime(n, sf))

    def test_either_order(self):
        a = self.s.add(pkt(time=1000.0, payload=data(1)))
        self.s.add_gateway(gw(1000.0, data(1)))
        self.s.add_gateway(gw(1010.0, data(2)))
        b = self.s.add(pkt(time=1010.0, payload=data(2)))
        for i in (a, b):
            g, = self.s.get(i)["gateways"]
            self.assertEqual((g["gateway_id"], g["match"], g["rssi"]), ("gw1", "exact", -90.0))
            self.assertAlmostEqual(g["delay"], 0.1, delta=0.01)

    def test_repeats_pair_one_to_one(self):
        ids = [self.s.add(pkt(time=1000.0 + 2 * i, payload=DATA)) for i in range(3)]
        for i in range(3):
            self.s.add_gateway(gw(1000.0 + 2 * i))
        self.assertEqual([g["packet_id"] for g in self.s.gateway_packets({}, ascending=True)], ids)

    def test_old_repeat_or_other_sf_does_not_match(self):
        i = self.s.add(pkt(time=1000.0, payload=DATA))
        self.s.add_gateway(gw(1100.0))
        self.s.add_gateway(gw(1000.0, sf=9))
        self.assertNotIn("gateways", self.s.get(i))

    def test_two_gateways(self):
        i = self.s.add(pkt(time=1000.0, payload=DATA))
        self.s.add_gateway(gw(1000.0))
        self.s.add_gateway(gw(1000.0, gid="gw2"))
        self.assertEqual({g["gateway_id"] for g in self.s.get(i)["gateways"]}, {"gw1", "gw2"})

    def test_damaged_copy_gets_intact_payload(self):
        bad = DATA[:20] + "ffff" + DATA[24:]
        for first in (0, 1):
            t = 1000.0 + 100 * first
            if first:
                self.s.add_gateway(gw(t))
            i = self.s.add(pkt(time=t, payload=bad, crc_ok=False))
            if not first:
                self.s.add_gateway(gw(t))
            g, = self.s.get(i)["gateways"]
            self.assertEqual((g["match"], g["payload"]), ("damaged", DATA))

    def test_compare_ignores_time_when_one_side_was_off(self):
        self.s.cover("sniffer", 0, 3000)
        self.s.cover("ttn:gw1", 1000, 1200)
        self.s.cover("ttn:gw1", 1000, 2000)
        for i in range(10):
            t = 1100.0 + 10 * i
            if i < 7:
                self.s.add(pkt(time=t, payload=data(i)))
            if i >= 2:
                self.s.add_gateway(gw(t, data(i), rssi=-70 if i < 7 else -118))
        self.s.add(pkt(time=500.0, payload=data(99)))    # feed not connected yet
        self.s.add(pkt(time=1999.0, payload=data(98)))   # report may still be in flight
        c = self.s.compare({})
        self.assertEqual(c["total"], dict(both=5, damaged=0, gateway_only=3, sniffer_only=2, sniffer_caught=0.625, gateway_caught=0.714))
        self.assertEqual([(r["rssi_from"], r["sniffer_caught"]) for r in c["by_gateway_rssi"]], [(-120, 0.0), (-70, 1.0)])
        self.assertEqual(c["both_listening_seconds"], 1000)
        self.assertEqual(self.s.compare({"since": 1160.0})["total"]["both"], 1)
        self.assertEqual(len(self.s.gateway_packets({"matched": False})), 3)


EVENT = {"result": {"name": "gs.up.receive", "time": "2026-12-17T17:42:34.093004254Z", "data": {"message": {
    "raw_payload": base64.b64encode(bytes.fromhex(JOIN)).decode(),
    "settings": {"data_rate": {"lora": {"bandwidth": 125000, "spreading_factor": 9, "coding_rate": "4/5"}}, "frequency": "868100000"},
    "rx_metadata": [{"gateway_ids": {"gateway_id": "gw1"}, "rssi": -115, "snr": -8.75}], "received_at": "2026-12-17T17:42:34.091139135Z"}}}}


class Ttn(unittest.TestCase):
    def test_stream_bad_events_and_reconnect(self):
        calls = []

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                calls.append((self.path, self.headers["Authorization"], json.loads(body)))
                if len(calls) == 1:
                    self.send_error(503)
                    return
                self.send_response(200)
                self.end_headers()
                for e in ({"result": {"name": "events.stream.start"}}, {"result": {"name": "gs.up.receive", "data": None}}, EVENT):
                    self.wfile.write(json.dumps(e).encode() + b"\n\n")
                self.wfile.write(b"garbage\n{broken\n")

        srv = HttpServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        with tempfile.NamedTemporaryFile("w") as k:
            k.write("SECRET\n")
            k.flush()
            s = Store(":memory:")
            feed = TtnFeed(s, "gw1", k.name, "http://127.0.0.1:%d" % srv.server_port)
            self.addCleanup(feed.stop.set)
            with self.assertLogs("sniffer") as logs:
                feed.start()
                end = time.time() + 12
                while feed.received < 2 and time.time() < end:
                    time.sleep(0.05)
        self.assertGreaterEqual(feed.received, 2)  # reconnected after the stream ended
        self.assertEqual(calls[0], ("/api/v3/events", "Bearer SECRET", {"identifiers": [{"gateway_ids": {"gateway_id": "gw1"}}]}))
        g = s.gateway_packets({})[0]
        self.assertEqual((g["dev_eui"], g["sf"], g["rssi"], g["snr"], g["freq"]), ("0123456789abcdef", 9, -115, -8.75, 868100000))
        self.assertAlmostEqual(g["received_at"], epoch("2026-12-17T17:42:34.091139Z"), delta=1e-5)
        self.assertNotIn("SECRET", "".join(logs.output) + json.dumps(feed.status()))


if __name__ == "__main__":
    unittest.main()
