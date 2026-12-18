"""--show-all: the filtering is off for every viewer, and only when asked. No real SDR needed."""
import io
import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock

from webui.server import Monitor, boards_from, handler, public_packet

ROOT = Path(__file__).parent.parent


def frame(**kw):
    packet = dict(id=45, time=100, freq=867900000, bw=125000, sf=7, status="ok", direction="up",
                  dev_addr="260b7c07", mtype="unconfirmed_up", payload="40077c0b26800000aabbccdd",
                  signal={"file": "private"}, lorawan={"fcnt": 0, "adr": True, "frm_payload": "bbcc", "mic": "secret"},
                  gateways=[{"snr": 3.2, "rssi": -71, "payload": "private", "gateway_id": "private", "match": "exact"}])
    packet.update(kw)
    return packet


class ShowAll(unittest.TestCase):
    def setUp(self):
        self.boards = boards_from([{"name": "Board 07", "dev_addr": "260B7C07"}])

    def test_off_unless_asked(self):
        p = public_packet(frame(dev_addr="01020304"), self.boards)
        for key in ["board", "mac", "payload", "signal"]:
            self.assertNotIn(key, p)
        self.assertFalse(Monitor("http://local", {}).everything)
        self.assertFalse(Monitor("http://local", {}).configured)

    def test_a_device_outside_the_roster_goes_by_its_identifier(self):
        p = public_packet(frame(dev_addr="01020304"), self.boards, True)
        self.assertEqual(p["board"], {"name": "01020304", "dev_addr": "01020304"})
        self.assertEqual(p["mac"], {"fcnt": 0, "adr": True, "frm_payload": "bbcc"})
        self.assertEqual(p["payload"], "40077c0b26800000aabbccdd")
        self.assertIs(p["signal"], True)

    def test_a_join_shows_both_identifiers(self):
        lorawan = {"join_eui": "0102030405060708", "dev_eui": "0123456789abcdef", "dev_nonce": 4660, "mic": "secret"}
        p = public_packet(frame(dev_addr=None, dev_eui="0123456789abcdef", mtype="join_request", lorawan=lorawan),
                          self.boards, True)
        self.assertEqual(p["board"], {"name": "0123456789ABCDEF", "dev_eui": "0123456789ABCDEF"})
        self.assertEqual(p["mac"], {"dev_nonce": 4660, "join_eui": "0102030405060708"})

    def test_the_roster_name_still_wins(self):
        p = public_packet(frame(), self.boards, True)
        self.assertEqual(p["board"]["name"], "Board 07")
        self.assertIn("payload", p)

    def test_packets_without_identity_get_their_bytes_and_preamble(self):
        raw = public_packet(frame(dev_addr=None, mtype=None, lorawan=None, payload="68656c6c6f"), self.boards, True)
        self.assertNotIn("board", raw)
        self.assertEqual((raw["payload"], raw["signal"], raw["mac"]), ("68656c6c6f", True, {}))
        damaged = public_packet(frame(dev_addr=None, status="crc_error", lorawan=None, signal=None), self.boards, True)
        self.assertIs(damaged["signal"], False)

    def test_what_was_never_shown_is_still_not(self):
        p = json.dumps(public_packet(frame(dev_addr="01020304"), self.boards, True))
        for word in ["private", "secret", "gateway_id", "file"]:
            self.assertNotIn(word, p)

    def test_the_bridge_applies_it_and_serves_any_preamble(self):
        monitor = Monitor("http://local", {}, True)
        self.assertTrue(monitor.configured)
        monitor.open = Mock(return_value=io.BytesIO(json.dumps(frame(dev_addr="01020304")).encode() + b"\n"))
        monitor.decode()
        self.assertEqual(monitor.packets[45][1]["board"]["name"], "01020304")
        response = io.BytesIO(b"x" * 64 * 2 + b"y" * 64 * 120)
        response.headers = {"X-Start-Time": "99.999744", "X-Row-Seconds": ".000128"}
        monitor.open = Mock(return_value=response)
        h = object.__new__(handler(monitor))
        h.path, h.send, h.send_error = "/chirps/45", Mock(), Mock()
        h.route()
        h.send.assert_called_once_with("application/octet-stream", b"y" * 64 * 96)

    def test_the_hub_cannot_ask_for_it(self):
        run = subprocess.run([sys.executable, "-m", "webui.server", "--ingest", "0", "--show-all"], cwd=ROOT,
                             capture_output=True, text=True, timeout=20)
        self.assertEqual(run.returncode, 2)
        self.assertIn("relay decides", run.stderr)


if __name__ == "__main__":
    unittest.main()
