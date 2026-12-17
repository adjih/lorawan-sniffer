"""The live packet stream: /packets/stream."""
import http.client
import json
import os
import tempfile
import threading
import time
import unittest
from unittest import mock

from sniffer.server import HttpServer, make_handler
from sniffer.store import Store
from tests.test_gateways import data, gw
from tests.test_server import JOIN, pkt


class Stream(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.store = Store(os.path.join(d.name, "p.db"))
        srv = HttpServer(("127.0.0.1", 0), make_handler(self.store, None))
        self.port = srv.server_port
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

    def open(self, query=""):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("GET", "/packets/stream" + query)
        r = c.getresponse()
        self.addCleanup(r.close)
        return r

    def add(self, i, **kw):
        return self.store.add(pkt(time=1000.0 + i, payload=data(i), **kw))

    def next(self, r):
        while True:
            line = r.readline()
            self.assertTrue(line.endswith(b"\n"), "stream ended")
            if line != b"\n":
                return json.loads(line)

    def wait_closed(self):
        end = time.time() + 5
        while self.store.listeners and time.time() < end:
            time.sleep(0.02)
        self.assertEqual(self.store.listeners, set())

    def test_live_only_by_default_and_same_content_as_packets(self):
        self.add(1)
        r = self.open()
        self.assertEqual((r.status, r.getheader("Content-Type")), (200, "application/x-ndjson"))
        i = self.add(2)
        self.assertEqual(self.next(r), self.store.get(i))

    def test_resume_then_live(self):
        for i in range(1, 6):
            self.add(i)
        r = self.open("?after_id=3")
        self.assertEqual([self.next(r)["id"] for _ in range(2)], [4, 5])
        self.add(6)
        self.assertEqual(self.next(r)["id"], 6)
        self.assertEqual(self.next(self.open("?since=1003.5"))["id"], 4)

    def test_updates_are_sent_again(self):
        i = self.add(1, rssi_dbfs=-60)
        r = self.open()
        self.add(1, rssi_dbfs=-20, freq=868300000)  # stronger copy on another channel
        p = self.next(r)
        self.assertEqual((p["id"], p["freq"]), (i, 868300000))
        self.assertIsNone(self.add(1, rssi_dbfs=-70))  # weaker copy: nothing changes
        self.store.add_gateway(gw(1001.0, data(1)))
        p = self.next(r)
        self.assertEqual((p["id"], p["gateways"][0]["rssi"]), (i, -90.0))
        self.store.add_gateway(gw(1002.0, data(2)))  # gateway first: its report is there from the start
        self.add(2)
        self.assertIn("gateways", self.next(r))

    def test_filters(self):
        r = self.open("?sf=9&mtype=unconfirmed_up")
        a = self.add(1, sf=7)
        self.store.add(pkt(time=1002.0, sf=9, payload=JOIN))
        b = self.add(3, sf=9)
        self.assertEqual(self.next(r)["id"], b)
        self.store.add_gateway(gw(1001.0, data(1)))  # update of a packet that is filtered out
        self.store.add_gateway(gw(1003.0, data(3), sf=9))
        self.assertEqual(self.next(r)["id"], b)
        self.assertEqual(len(self.store.get(a)["gateways"]), 1)

    def test_update_can_make_a_packet_match(self):
        r = self.open("?freq=868.3")
        i = self.add(1, rssi_dbfs=-60)
        time.sleep(0.2)  # let the stream move past it
        self.add(1, rssi_dbfs=-20, freq=868300000)
        self.assertEqual(self.next(r)["id"], i)

    def test_nothing_lost_or_out_of_order_while_packets_pour_in(self):
        n = 1500
        for i in range(500):
            self.add(i)
        t = threading.Thread(target=lambda: [self.add(i) for i in range(500, n)])
        t.start()
        self.assertEqual([self.next(r)["id"] for r in [self.open("?after_id=0")] for _ in range(n)], list(range(1, n + 1)))
        t.join()

    def test_gateway_only_packets_are_optional(self):
        r, g = self.open(), self.open("?gateway=1")
        t = time.time()
        gid = self.store.add_gateway(gw(1001.0, data(1), rssi=-110.0))
        p = self.next(g)
        self.assertGreater(time.time() - t, 0.9)  # waited for the sniffer's copy
        self.assertEqual(list(p), ["gateway_packet"])
        self.assertEqual(p["gateway_packet"], self.store.gateway_packets({})[0])
        self.assertEqual((p["gateway_packet"]["id"], p["gateway_packet"]["rssi"]), (gid, -110.0))
        i = self.add(2)
        self.assertEqual([self.next(x)["id"] for x in (r, g)], [i, i])

    def test_gateway_report_before_sniffer_is_not_gateway_only(self):
        g = self.open("?gateway=1")
        self.store.add_gateway(gw(1001.0, data(1)))
        i = self.add(1)
        self.assertEqual((lambda p: (p["id"], len(p["gateways"])))(self.next(g)), (i, 1))
        only = self.store.add_gateway(gw(1009.0, data(9)))
        self.assertEqual(self.next(g)["gateway_packet"]["id"], only)

    def test_gateway_only_is_corrected_if_sniffer_reports_later(self):
        g = self.open("?gateway=1")
        gid = self.store.add_gateway(gw(1001.0, data(1)))
        self.assertNotIn("packet_id", self.next(g)["gateway_packet"])
        i = self.add(1)
        self.assertEqual(self.next(g)["id"], i)
        p = self.next(g)["gateway_packet"]
        self.assertEqual((p["id"], p["packet_id"]), (gid, i))

    def test_gateway_resume(self):
        ids = [self.store.add_gateway(gw(1000.0 + 10 * i, data(i))) for i in range(450)]
        self.store.add(pkt(time=1000.0 + 10 * 440, payload=data(440)))
        want = [x for x in ids if x != ids[440]]
        g = self.open("?gateway=1&gateway_after_id=0")
        self.assertEqual([self.next(g)["gateway_packet"]["id"] for _ in want], want)
        g = self.open("?gateway=1&gateway_after_id=%d" % ids[439])
        new = self.store.add_gateway(gw(9000.0, data(500)))
        self.assertEqual([self.next(g)["gateway_packet"]["id"] for _ in range(10)], ids[441:] + [new])
        g = self.open("?gateway=1&since=5475")
        self.assertEqual(self.next(g)["gateway_packet"]["id"], ids[448])

    def test_gateway_filters(self):
        g = self.open("?gateway=1&sf=7")
        self.store.add_gateway(gw(1001.0, data(1), sf=9))
        b = self.store.add_gateway(gw(1002.0, data(2)))
        self.assertEqual(self.next(g)["gateway_packet"]["id"], b)

    def test_all_receptions_separately(self):
        s = self.open("?gateway=all")
        i = self.add(1)
        p = self.next(s)
        self.assertEqual((p["id"], "gateways" in p, "gateway_packet_ids" in p), (i, False, False))
        t = time.time()
        g = self.store.add_gateway(gw(1001.0, data(1)))  # sniffer first: the report refers to its packet
        p = self.next(s)["gateway_packet"]
        self.assertLess(time.time() - t, 0.5)
        self.assertEqual((p["id"], p["packet_id"], p["match"]), (g, i, "exact"))
        g = self.store.add_gateway(gw(1002.0, data(2)))  # gateway first: the packet refers to the report
        self.assertNotIn("packet_id", self.next(s)["gateway_packet"])
        i = self.add(2)
        p = self.next(s)
        self.assertEqual((p["id"], p["gateway_packet_ids"], "gateways" in p), (i, [g], False))
        only = self.store.add_gateway(gw(1003.0, data(3)))
        self.assertEqual(self.next(s)["gateway_packet"]["id"], only)  # and nothing was sent twice before it

    def test_all_receptions_resume(self):
        for i in range(5):
            self.add(i)
            self.store.add_gateway(gw(1000.0 + i, data(i)))
        s = self.open("?gateway=all&after_id=3&gateway_after_id=2")
        got = [self.next(s) for _ in range(5)]
        self.assertEqual([p["id"] for p in got if "id" in p], [4, 5])
        self.assertEqual([(p["gateway_packet"]["id"], p["gateway_packet"]["packet_id"]) for p in got if "id" not in p], [(3, 3), (4, 4), (5, 5)])

    def test_reference_never_precedes_its_packet(self):
        """Both copies arrive at nearly the same time, in either order, many times."""
        s, n = self.open("?gateway=all"), 400

        def reports():
            for i in range(n):
                self.store.add_gateway(gw(1000.0 + i, data(i)))
        t = threading.Thread(target=reports)
        t.start()
        for i in range(n):
            self.add(i)
        t.join()
        packets, gws, pairs = [], [], set()
        while len(packets) < n or len(gws) < n:
            p = self.next(s)
            if "id" in p:
                packets.append(p["id"])
                pairs |= {(p["id"], g) for g in p.get("gateway_packet_ids", ())}
            else:
                g = p["gateway_packet"]
                gws.append(g["id"])
                if "packet_id" in g:
                    self.assertIn(g["packet_id"], packets)
                    pairs.add((g["packet_id"], g["id"]))
        self.assertEqual((packets, gws), (list(range(1, n + 1)),) * 2)  # each exactly once, in order
        self.assertEqual(pairs, {(g["packet_id"], g["id"]) for g in self.store.gateway_packets({}, 1000)})
        self.assertEqual(len(pairs), n)

    def test_modes_do_not_affect_each_other(self):
        plain, missed, every = self.open(), self.open("?gateway=1"), self.open("?gateway=all")
        i = self.add(1)
        for s in (plain, missed, every):
            self.assertEqual(self.next(s)["id"], i)
        self.store.add_gateway(gw(1001.0, data(1)))
        for s in (plain, missed):
            self.assertEqual(len(self.next(s)["gateways"]), 1)
        self.assertIn("gateway_packet", self.next(every))
        j = self.add(2)
        for s in (plain, missed, every):
            self.assertEqual(self.next(s)["id"], j)

    def test_alive_while_everything_is_filtered_out(self):
        with mock.patch("sniffer.server.HEARTBEAT", 0.5):
            g, stop = self.open("?gateway=1&sf=12"), threading.Event()

            def flood():
                i = 0
                while not stop.wait(0.05):
                    i += 1
                    self.add(i)
                    self.store.add_gateway(gw(5000.0 + i, data(i)))
            t = threading.Thread(target=flood)
            t.start()
            try:
                began = time.time()
                self.assertEqual([g.readline() for _ in range(3)], [b"\n"] * 3)
                self.assertAlmostEqual(time.time() - began, 1.5, delta=0.6)
            finally:
                stop.set()
                t.join()

    def test_bad_requests(self):
        self.add(1)
        for q in ("?after_id=2", "?after_id=-1", "?until=5", "?before_id=5", "?limit=5", "?status=nope", "?x=1",
                  "?gateway=2", "?gateway=all&direction=up", "?gateway=1&status=ok", "?gateway=1&gateway_after_id=1", "?gateway_after_id=0"):
            self.assertEqual(self.open(q).status, 400, q)
        self.wait_closed()

    def test_idle_stream_is_alive_and_frees_its_place(self):
        with mock.patch("sniffer.server.HEARTBEAT", 0.1):
            rs = [self.open() for _ in range(Store.MAX_LISTENERS)]
            self.assertEqual(self.open().status, 503)
            self.assertEqual(rs[0].readline(), b"\n")
            for r in rs:
                r.close()
            self.wait_closed()
            self.assertEqual(self.open().status, 200)

    def test_stalled_client_does_not_block(self):
        r = self.open("?after_id=0")  # never read
        t = time.time()
        for i in range(3000):
            self.add(i)
        self.assertLess(time.time() - t, 10)
        self.assertEqual(self.next(self.open("?after_id=2999"))["id"], 3000)
        r.close()


if __name__ == "__main__":
    unittest.main()
