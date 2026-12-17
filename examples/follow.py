#!/usr/bin/env python3
"""Follow the sniffer live: waterfall, packets and gateway reports, resuming after any interruption.

This is the input side of a web server (docs/WEBSERVER.md): replace the three callbacks in main().
Standard library only. Usage: examples/follow.py [http://127.0.0.1:8868]
"""
import json
import struct
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

ROW = 1032          # 8 bytes time, 1024 levels
CATCH_UP = 300      # s of waterfall to ask for at most after an interruption


def get(url, timeout=10, **params):
    return urllib.request.urlopen(url + "?" + urllib.parse.urlencode(params), timeout=timeout)


def follow_waterfall(base, on_row):
    """on_row(time, 1024 levels), 20 times per second, in order and without repeats."""
    last = 0.0
    while True:
        try:
            params = {"since": repr(max(last, time.time() - CATCH_UP))} if last else {}
            with get(base + "/waterfall", timeout=5, **params) as r:
                while len(row := r.read(ROW)) == ROW:
                    t, = struct.unpack_from("<d", row)
                    if t > last:
                        last = t
                        on_row(t, row[8:])
        except OSError as e:  # includes timeouts and HTTP errors
            print("waterfall:", e, file=sys.stderr)
        time.sleep(1)


def newest(base, path):
    with get(base + path, limit=1) as r:
        p = json.load(r)["packets"]
    return p[0]["id"] if p else 0


def follow_packets(base, on_packet, on_report):
    """on_packet(packet) and on_report(gateway packet). A packet may come again with the same id: replace it."""
    after = gateway_after = None
    while True:
        try:
            if after is None:
                after, gateway_after = newest(base, "/packets"), newest(base, "/gateway/packets")
            # An empty line comes every 5 s at least, so a longer silence means a dead connection.
            with get(base + "/packets/stream", timeout=12, gateway="all", after_id=after, gateway_after_id=gateway_after) as r:
                for line in r:
                    if not line.endswith(b"\n"):
                        break  # cut off in the middle
                    if line == b"\n":
                        continue
                    m = json.loads(line)
                    if "gateway_packet" in m:
                        on_report(m["gateway_packet"])
                        gateway_after = max(gateway_after, m["gateway_packet"]["id"])
                    else:
                        on_packet(m)
                        after = max(after, m["id"])
        except urllib.error.HTTPError as e:
            print("packets:", e, file=sys.stderr)
            if e.code == 400:
                after = None  # ids beyond the newest: the database was replaced
        except OSError as e:
            print("packets:", e, file=sys.stderr)
        time.sleep(1)


class Light:
    """Merges 2 rows and 2 bins, keeping peaks: 10 rows per second of 512 levels."""

    def __init__(self, out):
        self.out, self.t, self.row = out, 0.0, None

    def __call__(self, t, levels):
        levels = bytes(map(max, levels[0::2], levels[1::2]))
        if self.row and t - self.t < 0.075:
            self.out(self.t, bytes(map(max, self.row, levels)))
            self.row = None
        else:
            if self.row:  # its partner was lost
                self.out(self.t, self.row)
            self.t, self.row = t, levels


def main():
    base = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8868").rstrip("/")
    rows = [0]

    def on_light_row(t, levels):
        rows[0] += 1

    def on_packet(p):
        print("%.3f  packet %d  %.1f MHz SF%d %s  SNR %.1f dB  seen by gateway: %s" % (
            p["time"], p["id"], p["freq"] / 1e6, p["sf"], p["status"], p["snr"], "yes" if "gateway_packet_ids" in p else "not yet"))

    def on_report(g):
        print("%.3f  gateway report %d  SF%d  %.0f dBm  sniffer packet: %s" % (g["time"], g["id"], g["sf"], g["rssi"], g.get("packet_id", "none so far")))

    threading.Thread(target=follow_waterfall, args=(base, Light(on_light_row)), daemon=True).start()
    threading.Thread(target=follow_packets, args=(base, on_packet, on_report), daemon=True).start()
    try:
        while True:
            time.sleep(10)
            print("-- %d light waterfall rows so far" % rows[0])
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
