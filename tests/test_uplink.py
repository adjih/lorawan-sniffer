"""Relay and hub modes: what crosses the uplink, resuming, loss, preambles and certificates. No SDR needed."""
import json
import logging
import select
import shutil
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock

from webui import uplink
from webui.server import ROW, WINDOW, Monitor, boards_from, event, public_packet
from webui.uplink import HubMonitor, Relay, hub_handler

ROOT = Path(__file__).parent.parent


def setUpModule():
    logging.disable(logging.CRITICAL)    # every cut made on purpose below would be reported


def tearDownModule():
    logging.disable(logging.NOTSET)


def frame(**kw):
    packet = dict(id=45, time=time.time(), freq=867900000, bw=125000, sf=7, status="ok", direction="up",
                  dev_addr="260b7c07", mtype="unconfirmed_up", payload="aabbccdd",
                  signal={"file": "private"}, lorawan={"fcnt": 0, "adr": True, "frm_payload": "bbcc", "mic": "secret"},
                  gateways=[{"snr": 3.2, "rssi": -71, "payload": "private", "gateway_id": "private", "match": "exact"}])
    packet.update(kw)
    return packet


def wait(condition, seconds=6):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if condition():
            return True
        time.sleep(.02)
    return False


def unpack(data):
    while data:
        n, = struct.unpack_from("<I", data)
        data = data[4:]
        yield json.loads(data[:n]) if n else ROW.unpack_from(data)
        data = data[n or ROW.size:]


class Case(unittest.TestCase):
    def setUp(self):
        self.boards = boards_from([{"name": "Board 07", "dev_addr": "260B7C07"}])
        self.source = Monitor("http://local", self.boards)   # the relay's side; never started, so no sniffer is read
        self.source.health = {"radio": True, "gateway": True}
        self.source.decoder = True
        self.hub = HubMonitor(0)
        self.hub.start()
        self.relays = []
        self.addCleanup(self.close)

    def close(self):
        for relay in self.relays:
            relay.close()
        self.hub.close()

    def relay(self, target=None, **kw):
        relay = Relay(self.source, target or f"127.0.0.1:{self.hub.port}", **kw)
        self.relays.append(relay)
        relay.start()
        return relay

    def rows(self, *ages):
        now = time.time()
        with self.source.changed:
            for age in ages:
                self.source.rows.append((now - age, ROW.pack(now - age, bytes([int(age * 10) % 256]) * 512)))
            self.source.changed.notify_all()

    def packet(self, **kw):
        item = public_packet(frame(**kw), self.boards)
        with self.source.changed:
            self.source.sequence += 1
            self.source.packets[item["id"]] = (self.source.sequence, item)
            self.source.changed.notify_all()
        return item

    def raw(self):
        """A connection to the hub that is not a relay; returns it after the hub's first message."""
        sock = socket.create_connection(("127.0.0.1", self.hub.port), timeout=5)
        self.addCleanup(sock.close)
        self.assertIn("have", uplink.read(sock))
        return sock

    def closed_by_hub(self, sock):
        try:
            return sock.recv(1) == b""
        except OSError:
            return True


class Mirror(Case):
    def test_the_default_mode_loads_none_of_this(self):
        code = "import sys; sys.argv=['x']; import webui.server; sys.exit('webui.uplink' in sys.modules)"
        self.assertEqual(subprocess.run([sys.executable, "-c", code], cwd=ROOT).returncode, 0)

    def test_hub_gets_rows_packets_and_state(self):
        self.rows(.5, .4, .3, .2, .1)
        sent = self.packet()
        self.relay()
        self.assertTrue(wait(lambda: len(self.hub.rows) == 5 and self.hub.packets))
        self.assertEqual(list(self.hub.rows), list(self.source.rows))
        self.assertEqual(self.hub.packets[45][1], sent)
        self.assertEqual(self.hub.health, {"radio": True, "gateway": True, "source": True})
        self.assertTrue(self.hub.configured and self.hub.decoder)
        self.assertLess(abs(self.hub.skew), .5)
        status, *rows, packets = unpack(next(self.hub.stream()))
        self.assertEqual([ROW.pack(*row) for row in rows], [row for _, row in self.source.rows])
        self.assertEqual(packets["packets"], [sent])
        self.assertIs(status["source"], True)
        self.assertNotIn("private", json.dumps(packets))

    def test_the_bridge_itself_never_says_source(self):
        status = next(unpack(next(self.source.stream())))
        self.assertNotIn("source", status)
        self.assertTrue(status["configured"])

    def test_an_update_replaces_the_packet(self):
        self.relay()
        self.packet(gateways=[])
        self.assertTrue(wait(lambda: 45 in self.hub.packets))
        self.assertNotIn("gateway", self.hub.packets[45][1])
        self.packet()
        self.assertTrue(wait(lambda: "gateway" in self.hub.packets[45][1]))
        self.assertEqual(len(self.hub.packets), 1)

    def test_what_the_relay_shows_in_full_the_hub_shows_in_full(self):
        self.source.everything = True
        self.source.preamble = Mock(return_value=b"y" * 640)
        other = public_packet(frame(id=46, dev_addr="01020304"), self.boards, True)
        with self.source.changed:
            self.source.sequence += 1
            self.source.packets[46] = (self.source.sequence, other)
            self.source.changed.notify_all()
        self.relay()
        self.assertTrue(wait(lambda: 46 in self.hub.packets))
        self.assertEqual(self.hub.packets[46][1]["board"], {"name": "01020304", "dev_addr": "01020304"})
        self.assertEqual(self.hub.packets[46][1]["payload"], "aabbccdd")
        self.assertEqual(self.hub.preamble(46, 1.0, 7, 125000), b"y" * 640)   # no longer for rostered packets only

    def test_many_packets_cross_in_several_events(self):
        for pid in range(700):
            self.packet(id=pid)
        self.relay()
        self.assertTrue(wait(lambda: len(self.hub.packets) == 700))


class Resume(Case):
    def test_after_a_cut_only_the_missing_rows_are_sent(self):
        received = []
        accept = self.hub.row
        self.hub.row = lambda raw: (received.append(raw), accept(raw))
        self.rows(.5, .4, .3)
        first = self.relay()
        self.assertTrue(wait(lambda: len(self.hub.rows) == 3))
        first.close()
        self.assertTrue(wait(lambda: not self.hub.health["source"]))
        self.rows(.2, .1)
        del received[:]
        self.relay()
        self.assertTrue(wait(lambda: len(self.hub.rows) == 5))
        self.assertEqual(len(received), 2)
        stamps = [stamp for stamp, _ in self.hub.rows]
        self.assertEqual(stamps, sorted(set(stamps)))
        self.assertEqual(list(self.hub.rows), list(self.source.rows))

    def test_an_empty_hub_gets_the_window_and_no_more(self):
        self.rows(*range(400, 0, -10))
        self.relay()
        self.assertTrue(wait(lambda: len(self.hub.rows) == 29))
        time.sleep(.3)
        self.assertEqual(len(self.hub.rows), 29)
        self.assertGreater(self.hub.rows[0][0], time.time() - WINDOW)

    def test_a_long_backlog_arrives_whole_and_in_order(self):
        self.rows(*(n / 10 for n in range(2000, 0, -1)))
        self.relay()
        self.assertTrue(wait(lambda: len(self.hub.rows) == 2000))
        self.assertEqual(list(self.hub.rows), list(self.source.rows))


class Loss(Case):
    def test_a_lost_relay_is_shown_and_a_new_one_taken(self):
        self.rows(.1)
        first = self.relay()
        self.assertTrue(wait(lambda: self.hub.health["source"]))
        first.close()
        self.assertTrue(wait(lambda: not self.hub.health["source"]))
        status = next(unpack(next(self.hub.stream())))
        self.assertEqual((status["source"], status["radio"], status["gateway"], status["decoder"]),
                         (False, False, False, False))
        self.assertEqual(len(self.hub.rows), 1)          # what it had is still served
        self.relay()
        self.assertTrue(wait(lambda: self.hub.health["source"]))

    def test_a_silent_connection_is_dropped(self):
        uplink.SILENCE, old = .3, uplink.SILENCE
        self.addCleanup(setattr, uplink, "SILENCE", old)
        sock = self.raw()
        began = time.monotonic()
        self.assertTrue(self.closed_by_hub(sock))
        self.assertLess(time.monotonic() - began, 3)

    def test_the_relay_keeps_trying_while_the_hub_is_away(self):
        port = self.hub.port
        self.hub.close()
        relay = self.relay(f"127.0.0.1:{port}")
        time.sleep(.3)
        self.assertFalse(relay.connected)
        self.rows(.1)                                    # the bridge itself is not disturbed
        self.assertEqual(len(list(unpack(next(self.source.stream())))), 3)
        self.hub = HubMonitor(port)
        self.hub.start()
        self.assertTrue(wait(lambda: len(self.hub.rows) == 1, 8))


class Preamble(Case):
    def request(self, path):
        h = object.__new__(hub_handler(self.hub))
        h.path, h.send, h.send_error = path, Mock(), Mock()
        h.route()
        return h

    def test_only_rostered_packets_and_asked_once(self):
        self.source.preamble = Mock(return_value=b"y" * 640)
        self.packet()
        self.packet(id=46, dev_addr="01020304")
        self.relay()
        self.assertTrue(wait(lambda: len(self.hub.packets) == 2))
        for _ in range(2):
            self.request("/chirps/45").send.assert_called_once_with("application/octet-stream", b"y" * 640)
        self.source.preamble.assert_called_once()
        self.assertEqual(self.source.preamble.call_args[0][0], 45)
        self.request("/chirps/46").send_error.assert_called_once_with(404)
        with self.assertRaises(OSError):                 # even a hub that asked would get nothing
            self.hub.preamble(46, 1.0, 7, 125000)
        self.source.preamble.assert_called_once()

    def test_no_relay_no_preamble(self):
        self.hub.packets[45] = 1, public_packet(frame(), self.boards)
        self.request("/chirps/45").send_error.assert_called_once_with(404)


class Refusals(Case):
    def test_a_relay_elsewhere_needs_a_certificate(self):
        for target in ["hub.example:8443", "nonsense", ":8443", "hub.example:port"]:
            with self.assertRaises(ValueError):
                Relay(self.source, target)
        self.assertIsNone(Relay(self.source, "127.0.0.1:1").context)

    def test_nonsense_ends_the_connection(self):
        for message in [struct.pack("<I", uplink.MAX_EVENT + 1), event({"other": 1}), event({"packets": [{"id": "x"}]}),
                        struct.pack("<I", 2) + b"[]", event({"chirps": 1, "size": -1}), event({"state": {}})]:
            sock = self.raw()
            sock.sendall(message)
            self.assertTrue(self.closed_by_hub(sock), message[:40])
        self.assertFalse(self.hub.packets)

    def test_rows_out_of_order_or_out_of_the_window_are_left_out(self):
        now = time.time()
        sock = self.raw()
        state = {"now": now, "low": 866800000, "span": 2000000, "decoder": True, "configured": False,
                 "radio": True, "gateway": None}
        sock.sendall(event({"state": state}) + b"".join(
            b"\0" * 4 + ROW.pack(stamp, bytes(512)) for stamp in [now - 1, now - 2, now - 1, now - WINDOW - 5, now + 30, now - .5]))
        self.assertTrue(wait(lambda: len(self.hub.rows) == 2))
        self.assertEqual([stamp for stamp, _ in self.hub.rows], [now - 1, now - .5])
        self.assertIsNone(self.hub.health["gateway"])

    def test_the_hub_keeps_a_bounded_number_of_packets(self):
        uplink.MAX_PACKETS, old = 5, uplink.MAX_PACKETS
        self.addCleanup(setattr, uplink, "MAX_PACKETS", old)
        now = time.time()
        sock = self.raw()
        sock.sendall(event({"packets": [{"id": n, "time": now - n} for n in range(8)]}))
        self.assertTrue(wait(lambda: len(self.hub.packets) == 5))
        self.assertEqual(sorted(self.hub.packets), [0, 1, 2, 3, 4])

    def test_the_log_names_the_viewer_not_the_proxy(self):
        h = object.__new__(hub_handler(self.hub))
        h.headers = {"X-Forwarded-For": "192.0.2.7", "X-Remote-User": "alice\r\n[x]"}
        self.assertEqual(h.address_string(), "192.0.2.7 alice???x?")
        del h.headers
        self.assertEqual(h.address_string(), "- -")


class OverHTTP(Case):
    def test_a_viewer_of_the_hub_sees_the_relayed_feed(self):
        self.source.preamble = Mock(return_value=b"z" * 128)
        self.rows(.3, .2, .1)
        self.packet()
        self.relay()
        self.assertTrue(wait(lambda: len(self.hub.rows) == 3 and self.hub.packets))
        quiet = type("Quiet", (hub_handler(self.hub),), {"log_message": lambda *args: None})
        server = ThreadingHTTPServer(("127.0.0.1", 0), quiet)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        with urllib.request.urlopen(base + "/stream", timeout=5) as response:
            size, = struct.unpack("<I", response.read(4))
            status = json.loads(response.read(size))
            rows = [response.read(4 + ROW.size)[4:] for _ in range(3)]
        self.assertIs(status["source"], True)
        self.assertEqual(rows, [row for _, row in self.source.rows])
        now = time.time()
        with urllib.request.urlopen(f"{base}/history?from={now - .25}&until={now}", timeout=5) as response:
            self.assertEqual(len(response.read()), 2 * ROW.size)
        with urllib.request.urlopen(base + "/chirps/45", timeout=5) as response:
            self.assertEqual(response.read(), b"z" * 128)
        with urllib.request.urlopen(base + "/", timeout=5) as response:
            self.assertIn(b"<html", response.read())


def front(hub_port, cert, key, client_ca):
    """Stands in for the TLS relay in front of the hub: it requires a client certificate signed by
    client_ca, then passes plain bytes both ways."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    context.verify_mode = ssl.CERT_REQUIRED
    context.load_verify_locations(client_ca)
    server = socket.create_server(("127.0.0.1", 0))

    def pump(raw):
        try:
            with context.wrap_socket(raw, server_side=True) as tls, socket.create_connection(("127.0.0.1", hub_port)) as plain:
                while True:
                    if not tls.pending():
                        select.select([tls, plain], [], [])
                    if tls.pending() or select.select([tls], [], [], 0)[0]:
                        data = tls.recv(65536)
                        if not data:
                            return
                        plain.sendall(data)
                    if select.select([plain], [], [], 0)[0]:
                        data = plain.recv(65536)
                        if not data:
                            return
                        tls.sendall(data)
        except OSError:
            pass

    def accept():
        while True:
            try:
                raw, _ = server.accept()
            except OSError:
                return
            threading.Thread(target=pump, args=(raw,), daemon=True).start()

    threading.Thread(target=accept, daemon=True).start()
    return server


@unittest.skipUnless(shutil.which("openssl"), "needs the openssl command to make certificates")
class Certificates(Case):
    def setUp(self):
        super().setUp()
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        key = ["-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-days", "2"]
        self.openssl("req", "-x509", *key, "-keyout", "server.key", "-out", "server.crt", "-subj", "/CN=localhost",
                     "-addext", "subjectAltName=DNS:localhost")
        for name in ("course", "other"):
            self.openssl("req", "-x509", *key, "-keyout", name + "-ca.key", "-out", name + "-ca.crt", "-subj", "/CN=" + name)
            self.openssl("req", *key[:5], "-keyout", name + ".key", "-out", name + ".csr", "-subj", "/CN=relay")
            self.openssl("x509", "-req", "-in", name + ".csr", "-CA", name + "-ca.crt", "-CAkey", name + "-ca.key",
                         "-CAcreateserial", "-out", name + ".crt", "-days", "2")
        self.front = front(self.hub.port, self.dir / "server.crt", self.dir / "server.key", self.dir / "course-ca.crt")
        self.addCleanup(self.front.close)
        self.target = f"localhost:{self.front.getsockname()[1]}"

    def openssl(self, *args):
        subprocess.run(["openssl", *args], cwd=self.dir, check=True, capture_output=True)

    def test_the_relay_gets_through_with_its_certificate(self):
        self.rows(.3, .2, .1)
        relay = self.relay(self.target, cert=self.dir / "course.crt", key=self.dir / "course.key", ca=self.dir / "server.crt")
        self.assertTrue(wait(lambda: len(self.hub.rows) == 3))
        self.assertTrue(relay.connected)
        self.source.preamble = Mock(return_value=b"y" * 640)
        self.packet()
        self.assertTrue(wait(lambda: 45 in self.hub.packets))
        self.assertEqual(self.hub.preamble(45, 1.0, 7, 125000), b"y" * 640)    # and the hub's question gets back

    def test_another_authority_s_certificate_never_reaches_the_hub(self):
        self.rows(.1)
        relay = self.relay(self.target, cert=self.dir / "other.crt", key=self.dir / "other.key", ca=self.dir / "server.crt")
        time.sleep(1)
        self.assertFalse(relay.connected)
        self.assertIsNone(self.hub.link)
        self.assertFalse(self.hub.rows)

    def test_the_relay_refuses_a_hub_it_cannot_verify(self):
        self.rows(.1)
        relay = self.relay(self.target, cert=self.dir / "course.crt", key=self.dir / "course.key")   # system authorities
        time.sleep(1)
        self.assertFalse(relay.connected)
        self.assertFalse(self.hub.rows)


if __name__ == "__main__":
    unittest.main()
