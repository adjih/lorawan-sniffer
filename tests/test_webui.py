"""Public data, time slicing and the shared student feed. No real SDR needed."""
import io
import json
import struct
import time
import unittest
from unittest.mock import Mock

from webui.server import Monitor, ROW, boards_from, handler, public_packet


def frame(**kw):
    packet = dict(id=45, time=100, freq=867900000, bw=125000, sf=7, status="ok", direction="up",
                  dev_addr="260b7c07", mtype="unconfirmed_up", payload="aabbccdd",
                  signal={"file": "private"}, lorawan={"fcnt": 0, "adr": True, "frm_payload": "bbcc", "mic": "secret"},
                  gateways=[{"snr": 3.2, "rssi": -71, "payload": "private", "gateway_id": "private", "match": "exact"}])
    packet.update(kw)
    return packet


def unpack(data):
    while data:
        n, = struct.unpack_from("<I", data)
        data = data[4:]
        yield json.loads(data[:n]) if n else ROW.unpack_from(data)
        data = data[n or ROW.size:]


class WebUI(unittest.TestCase):
    def setUp(self):
        self.boards = boards_from([{"name": "Board 07", "dev_eui": "02:00:00:00:ab:cd:00:07", "dev_addr": "260B7C07"}])
        self.monitor = Monitor("http://local", self.boards)

    def test_only_course_frames_carry_identifiers(self):
        p = public_packet(frame(), {})
        self.assertEqual(p["gateway"], {"snr": 3.2, "rssi": -71, "match": "exact"})
        self.assertEqual(p["size"], 4)
        for key in ["board", "mac", "dev_addr", "dev_eui", "payload", "lorawan", "signal"]:
            self.assertNotIn(key, p)
        self.assertNotIn("private", json.dumps(p))
        self.assertNotIn("board", public_packet(frame(status="crc_error"), self.boards))

    def test_join_and_data_have_the_same_name(self):
        p = public_packet(frame(), self.boards)
        join = public_packet(frame(dev_addr=None, dev_eui="02000000abcd0007", mtype="join_request"), self.boards)
        self.assertEqual(p["board"], join["board"])
        self.assertEqual(join["board"]["name"], "Board 07")
        self.assertEqual(p["mac"], {"fcnt": 0, "adr": True, "frm_payload": "bbcc"})
        self.assertIs(p["signal"], True)
        self.assertNotIn("private", json.dumps(p))
        self.assertNotIn("secret", json.dumps(p))

    def test_bad_roster(self):
        for addr in ["260B7C07", "23", "zzzzzzzz", ""]:
            with self.assertRaises(ValueError):
                boards_from([{"name": "A", "dev_addr": "260b7c07"}, {"name": "B", "dev_addr": addr}])

    def test_peak_merge_and_stream_update(self):
        now = time.time()
        raw = struct.pack("<d", now) + bytes([0, 3, 5, 1]) * 256
        info = dict(bins=1024, rows_per_second=20, freq_low_hz=866800000, span_hz=2000000)
        self.monitor.open = Mock(side_effect=[io.BytesIO(json.dumps(info).encode()), io.BytesIO(raw)])
        self.monitor.spectrum()
        a, b = self.monitor.stream(), self.monitor.stream()
        for client in (a, b):
            status, row, packets = unpack(next(client))
            self.assertEqual(row, (now, bytes([3,5]) * 256))
            self.assertEqual(packets["packets"], [])
            self.assertTrue(status["configured"])
        updates = [frame(gateways=[]), frame()]
        self.monitor.open = Mock(return_value=io.BytesIO(b"".join(json.dumps(p).encode()+b"\n" for p in updates)))
        self.monitor.decode()
        for client in (a, b):
            update = list(unpack(next(client)))[-1]["packets"]
            self.assertEqual(len(update), 1)
            self.assertEqual(update[0]["gateway"]["rssi"], -71)

    def request(self, path):
        h = object.__new__(handler(self.monitor))
        h.path, h.send, h.send_error = path, Mock(), Mock()
        h.route()
        return h

    def test_routes_are_closed_and_history_has_strict_bounds(self):
        self.monitor.open = Mock()
        for path in ["/packets", "/raw", "/packets/45/signal", "/chirps/45", "/../server.py", "/health"]:
            self.request(path).send_error.assert_called_once_with(404)
        self.monitor.open.assert_not_called()
        self.monitor.rows.extend([(10, b"a"), (11, b"b"), (12, b"c")])
        self.request("/history?from=10&until=12").send.assert_called_once_with("application/octet-stream", b"b")

    def test_spectrogram_only_for_rostered_packets_and_reused(self):
        self.monitor.packets[45] = 1, public_packet(frame(), self.boards)
        response = io.BytesIO(b"x"*64*2 + b"y"*64*120)
        response.headers = {"X-Start-Time": "99.999744", "X-Row-Seconds": ".000128"}
        self.monitor.open = Mock(return_value=response)
        for _ in range(2):
            h = self.request("/chirps/45")
            h.send.assert_called_once_with("application/octet-stream", b"y"*64*96)
        self.monitor.open.assert_called_once_with("/packets/45/spectrogram?fft=64&step=32")
        self.monitor.packets.clear()
        self.request("/chirps/45").send_error.assert_called_once_with(404)
