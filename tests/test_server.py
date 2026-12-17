import json
import os
import stat
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

from sniffer import lorawan
from sniffer.server import Receiver, make_handler
from sniffer.store import Store

JOIN = "00" + "0807060504030201" + "efcdab8967452301" + "3412" + "aabbccdd"
DATA = "4035ba6d0180b373036c05a38d551358922a226f"  # received off the air


def pkt(**kw):
    p = dict(type="packet", time=time.time(), freq=868100000, bw=125000, sf=7, cr=1, sync=0x34, inverted=False, header_ok=True,
             has_crc=True, crc_ok=True, snr=5.0, rssi_dbfs=-40.0, cfo=-9000, airtime=0.0617, payload=JOIN)
    p.update(kw)
    return p


class Parse(unittest.TestCase):
    def test_join_request(self):
        p = lorawan.parse(bytes.fromhex(JOIN))
        self.assertEqual((p["mtype"], p["join_eui"], p["dev_eui"], p["dev_nonce"], p["mic"]),
                         ("join_request", "0102030405060708", "0123456789abcdef", 0x1234, "aabbccdd"))

    def test_data(self):
        p = lorawan.parse(bytes.fromhex(DATA))
        self.assertEqual((p["mtype"], p["dev_addr"], p["fcnt"], p["fport"], p["adr"], p["frm_payload"]),
                         ("unconfirmed_up", "016dba35", 0x73b3, 3, True, "6c05a38d551358"))

    def test_never_raises(self):
        for n in range(40):
            for first in range(256):
                lorawan.parse((bytes([first]) + os.urandom(40))[:n])


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.s = Store(":memory:", retain_hours=1, max_packets=50)

    def test_duplicates_keep_strongest(self):
        a = self.s.add(pkt(time=1000.0, rssi_dbfs=-60))
        self.assertEqual(self.s.add(pkt(time=1000.001, rssi_dbfs=-20, freq=868300000)), a)
        self.assertIsNone(self.s.add(pkt(time=1000.0, rssi_dbfs=-70)))
        self.assertNotEqual(self.s.add(pkt(time=1001.0)), a)  # genuine retransmission
        self.assertEqual([p["freq"] for p in self.s.query({})], [868100000, 868300000])

    def test_retention(self):
        now = time.time()
        self.s.add(pkt(time=now - 4000))
        self.s.add(pkt(time=now))
        self.assertEqual(self.s.purge(), 1)
        for i in range(60):
            self.s.add(pkt(time=now + i))
        self.s.purge()
        self.assertEqual(len(self.s.query({}, 1000)), 50)

    def test_bad_crc_is_kept_but_not_interpreted(self):
        self.s.add(pkt(crc_ok=False))
        p, = self.s.query({})
        self.assertEqual((p["status"], p["payload"], p["lorawan"]), ("crc_error", JOIN, None))


class Api(unittest.TestCase):
    """Full server path with a scripted stand-in for the engine."""

    def start(self, script):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        exe = os.path.join(d.name, "engine")
        with open(exe, "w") as f:
            f.write("#!/bin/bash\n" + script)
        os.chmod(exe, os.stat(exe).st_mode | stat.S_IXUSR)
        self.store = Store(os.path.join(d.name, "p.db"))
        self.rx = Receiver([exe], self.store)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.store, self.rx))
        self.url = "http://127.0.0.1:%d" % srv.server_port
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.addCleanup(self.rx.shutdown)
        self.rx.start()

    def get(self, path):
        try:
            with urllib.request.urlopen(self.url + path, timeout=5) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)

    def wait(self, cond):
        end = time.time() + 8
        while time.time() < end:
            if cond():
                return
            time.sleep(0.05)
        self.fail("timed out")

    STATUS = 'echo \'{"type":"status","time":1,"samples":1,"dropped":0,"clip":0,"channels":[]}\'\n'

    def test_queries(self):
        lines = [pkt(time=time.time() - i, payload=JOIN[:34] + "%02x00" % i + JOIN[38:]) for i in range(5)]
        lines += [pkt(payload=DATA, sf=9, freq=867500000), pkt(payload="", header_ok=False, has_crc=False, crc_ok=False)]
        self.start("".join("echo '%s'\n" % json.dumps(x) for x in lines) + "echo 'not json'\n" + self.STATUS + "exec sleep 60\n")
        self.wait(self.rx.healthy)
        self.assertEqual(self.get("/health")[0], 200)
        self.assertEqual(len(self.get("/packets")[1]["packets"]), 7)
        self.assertEqual(len(self.get("/packets?mtype=join_request&since=1h&limit=3")[1]["packets"]), 3)
        self.assertEqual(self.get("/packets?freq=867.5&sf=9")[1]["packets"][0]["dev_addr"], "016dba35")
        self.assertEqual(self.get("/packets?status=undecoded")[1]["packets"][0]["lorawan"], None)
        self.assertEqual(self.get("/packets?after_id=5&order=asc")[1]["packets"][0]["id"], 6)
        dev = self.get("/devices?mtype=join_request")[1]["devices"]
        self.assertEqual([(d["dev_eui"], d["join_requests"]) for d in dev], [("0123456789abcdef", 5)])
        self.assertEqual(self.get("/stats")[1]["by_mtype"], {"join_request": 5, "unconfirmed_up": 1, "unparsed": 1})
        self.assertEqual(self.get("/packets/1")[1]["lorawan"]["dev_nonce"], 0)
        for bad, code in (("/packets?limit=0", 400), ("/packets?sf=x", 400), ("/packets?nope=1", 400), ("/packets/99", 404),
                          ("/packets/x", 400), ("/nope", 404), ("/packets?since=yesterdayish", 400), ("/packets?since=nan", 400),
                          ("/packets?status=nope", 400), ("/devices?mtype=join", 400), ("/stats?since=1h&until=2h", 400),
                          ("/stats?since=2h&until=1h", 200), ("/packets?mtype=invalid", 200)):
            self.assertEqual(self.get(bad)[0], code, bad)

    def test_engine_crash_is_survived(self):
        self.start("echo '%s'\n" % json.dumps(pkt()) + self.STATUS + "echo boom >&2\nsleep 0.3\nexit 3\n")
        self.wait(lambda: self.rx.restarts >= 1 and self.store.query({}))
        self.assertEqual(self.get("/health")[0], 503 if not self.rx.healthy() else 200)
        self.wait(lambda: "exit code 3: boom" == self.rx.last_error)

    def test_hung_engine_is_killed(self):
        self.start(self.STATUS + "exec sleep 60\n")
        self.rx.SILENCE = 1
        self.wait(lambda: self.rx.restarts >= 1)


if __name__ == "__main__":
    unittest.main()
