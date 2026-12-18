"""Local read-only bridge. Run with python3 -m webui.server behind the course proxy.

Two optional modes serve viewers who cannot reach this machine (see uplink.py): --uplink also sends
the public feed to a hub elsewhere, and --ingest is that hub. Without them nothing changes."""
import argparse
import collections
import functools
import itertools
import json
import logging
import re
import struct
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).parent / "static"
STATIC = {"/": "index.html", "/style.css": "style.css", "/timeline.js": "timeline.js",
          "/chart.js": "chart.js", "/monitor.js": "monitor.js", "/demo.js": "demo.js"}
WINDOW = 300
# Each browser stream message starts with a little-endian uint32. Zero means
# a 520-byte radio row follows, otherwise it's the byte length of a JSON event.
ROW = struct.Struct("<d512s")
RADIO_FIELDS = ("id", "time", "freq", "bw", "sf", "cr", "airtime", "snr", "rssi_dbfs", "direction", "status", "mtype")
MAC_FIELDS = ("fcnt", "fport", "adr", "ack", "dev_nonce", "frm_payload")
OPEN_MAC_FIELDS = ("join_eui",)


def boards_from(entries):
    lookup = {}
    for entry in entries:
        name = entry["name"].strip()
        if not name or len(name) > 40:
            raise ValueError("Board name must have 1–40 characters")
        board = {"name": name}
        for field, size in (("dev_eui", 16), ("dev_addr", 8)):
            if entry.get(field):
                key = re.sub(r"[ :\-]", "", entry[field]).lower()
                if not re.fullmatch(f"[0-9a-f]{{{size}}}", key) or key in lookup:
                    raise ValueError(f"Bad or repeated {field} for {name}")
                board[field] = key.upper()
                lookup[key] = board
        if len(board) == 1:
            raise ValueError(f"Need a dev_eui or dev_addr for {name}")
    return lookup


def public_packet(packet, boards, everything=False):
    """No unfiltered dictionaries, device identifiers or arbitrary upstream errors cross the boundary.

    With everything (--show-all) the identifiers, frame fields, bytes and preamble of every packet do cross,
    those of devices outside the roster included. The fields are still chosen here, one by one."""
    item = {key: packet[key] for key in RADIO_FIELDS if key in packet}
    if packet.get("payload"):
        item["size"] = len(packet["payload"]) // 2
    reports = packet.get("gateways") or []
    if reports:
        best = max(reports, key=lambda g: g["snr"])
        item["gateway"] = {key: best[key] for key in ("rssi", "snr", "match")}
    identity = packet.get("dev_eui") or packet.get("dev_addr")
    mac = packet.get("lorawan") or {}
    if identity and identity.lower() in boards and packet["status"] in ("ok", "no_crc"):
        item["board"] = boards[identity.lower()]
        item["mac"] = {key: mac[key] for key in MAC_FIELDS if key in mac}
        item["signal"] = bool(packet.get("signal"))
    if everything:
        if identity and "board" not in item:
            # A device outside the roster goes by its own identifier.
            item["board"] = {"name": identity.upper(), "dev_eui" if packet.get("dev_eui") else "dev_addr": identity.upper()}
        item["mac"] = {key: mac[key] for key in MAC_FIELDS + OPEN_MAC_FIELDS if key in mac}
        item["signal"] = bool(packet.get("signal"))
        if packet.get("payload"):
            item["payload"] = packet["payload"]
    return item


def event(data):
    payload = json.dumps(data, separators=(",", ":"), allow_nan=False).encode()
    return struct.pack("<I", len(payload)) + payload


class Monitor:
    def __init__(self, base, boards, everything=False):
        self.base, self.boards, self.everything = base.rstrip("/"), boards, everything
        self.changed = threading.Condition()
        self.rows = collections.deque(maxlen=WINDOW * 10 + 2)
        self.packets = {}
        self.sequence = 0
        self.health = {"radio": False, "gateway": None}
        self.decoder = False
        self.low = 866800000
        self.span = 2000000
        self.chirp_lock = threading.Lock()

    def open(self, path, timeout=6):
        return urllib.request.urlopen(self.base + path, timeout=timeout)

    # The hub mode replaces these two: there the time and the roster are the relay's.
    configured = property(lambda self: bool(self.boards) or self.everything)

    def clock(self):
        return time.time()

    @functools.lru_cache(maxsize=32)
    def preamble(self, pid, stamp, sf, bw):
        # Share the FFT work when everyone follows the same transmission.
        # Return only the first 12 symbol periods, excluding the leading margin.
        with self.open(f"/packets/{pid}/spectrogram?fft=64&step=32") as response:
            step = float(response.headers["X-Row-Seconds"])
            start = float(response.headers["X-Start-Time"])
            offset = max(0, round((stamp - start) / step))
            size = round(12 * 2 ** sf / bw / step)
            response.read(offset * 64)
            return response.read(size * 64)

    def spectrum(self):
        with self.open("/waterfall/info") as response:
            info = json.load(response)
        if info["bins"] != 1024 or info["rows_per_second"] != 20:
            raise ValueError("Unsupported waterfall format")
        self.low, self.span = info["freq_low_hz"], info["span_hz"]
        since = max(time.time() - WINDOW, self.rows[-1][0] + .09 if self.rows else 0)
        # Upstream merges adjacent time slices by peak. Do the same for frequency.
        with self.open(f"/waterfall?every=2&since={since}") as response:
            while len(raw := response.read(1032)) == 1032:
                stamp, = struct.unpack_from("<d", raw)
                levels = bytes(map(max, raw[8::2], raw[9::2]))
                with self.changed:
                    self.rows.append((stamp, ROW.pack(stamp, levels)))
                    self.changed.notify_all()

    def decode(self):
        # The default stream reissues a packet, including its matching reports,
        # when TTN catches up. Gateway-only reports have no SDR trace to inspect.
        with self.open(f"/packets/stream?since={WINDOW}s", timeout=12) as response:
            self.decoder = True
            try:
                for line in response:
                    if line.strip():
                        item = public_packet(json.loads(line), self.boards, self.everything)
                        with self.changed:
                            self.sequence += 1
                            self.packets[item["id"]] = (self.sequence, item)
                            self.changed.notify_all()
            finally:
                self.decoder = False

    def check(self):
        try:
            with self.open("/health", timeout=3) as response:
                info = json.load(response)
            feeds = info.get("gateways", [])
            self.health = {"radio": info["ok"], "gateway": any(g["connected"] for g in feeds) if feeds else None}
        except OSError:
            self.health = {"radio": False, "gateway": None}
        with self.changed:
            cutoff = time.time() - WINDOW
            self.packets = {k: v for k, v in self.packets.items() if v[1]["time"] >= cutoff}
            while self.rows and self.rows[0][0] < cutoff:
                self.rows.popleft()

    def start(self):
        def repeat(fn):
            while True:
                try:
                    fn()
                except (OSError, ValueError, KeyError) as error:
                    logging.warning("%s interrupted (%s)", fn.__name__, type(error).__name__)
                time.sleep(2 if fn == self.check else 1)
        for fn in (self.spectrum, self.decode, self.check):
            threading.Thread(target=repeat, args=(fn,), daemon=True).start()

    def stream(self):
        # Prioritize the live edge. Each client reads the same bounded buffers
        # at its own pace. Older rows are requested separately by timestamp.
        last, revision, heartbeat = self.clock() - 12, -1, 0
        while True:
            with self.changed:
                self.changed.wait_for(lambda: self.sequence != revision or (self.rows and self.rows[-1][0] > last),
                                      timeout=max(0, heartbeat - self.clock()))
                now = self.clock()
                frames = []
                if now >= heartbeat:
                    frames.append(event({"now": now, "low": self.low, "span": self.span, "decoder": self.decoder,
                                         "configured": self.configured, **self.health}))
                    heartbeat = now + 2
                if self.rows and self.rows[-1][0] > last:
                    recent = itertools.takewhile(lambda r: r[0] > last, reversed(self.rows))
                    batch = list(itertools.islice(recent, 120 if revision < 0 else 10))
                    if batch:
                        last = batch[0][0]
                        frames.extend(b"\0" * 4 + row for _, row in reversed(batch))
                if revision != self.sequence:
                    frames.append(event({"packets": [p for seq, p in self.packets.values() if seq > revision]}))
                    revision = self.sequence
            if frames:
                yield b"".join(frames)


def handler(monitor):
    class Handler(BaseHTTPRequestHandler):
        timeout = 8
        disable_nagle_algorithm = True

        def send(self, mime, body=None, headers=None):
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; object-src 'none'")
            if body is not None:
                self.send_header("Content-Length", str(len(body)))
            else:
                self.send_header("X-Accel-Buffering", "no")
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.end_headers()
            if body:
                self.wfile.write(body)

        def do_GET(self):
            try:
                self.route()
            except (BrokenPipeError, ConnectionResetError, TimeoutError):
                return

        def route(self):
            url = urlsplit(self.path)
            if url.path in STATIC:
                asset = ROOT / STATIC[url.path]
                mime = {".html": "text/html", ".js": "text/javascript", ".css": "text/css"}[asset.suffix]
                self.send(mime + "; charset=utf-8", asset.read_bytes())
            elif url.path == "/stream":
                self.send("application/octet-stream")
                for frame in monitor.stream():
                    self.wfile.write(frame)
            elif url.path == "/history":
                try:
                    query = parse_qs(url.query)
                    start = float(query.get("from", ["0"])[0])
                    end = float(query["until"][0])
                except (ValueError, KeyError):
                    self.send_error(400)
                    return
                with monitor.changed:
                    rows = [row for t, row in monitor.rows if start < t < end]
                self.send("application/octet-stream", b"".join(rows))
            elif match := re.fullmatch(r"/chirps/(\d{1,18})", url.path):
                pid = int(match[1])
                with monitor.changed:
                    _, packet = monitor.packets.get(pid, (None, {}))
                if not packet.get("signal"):
                    self.send_error(404)
                    return
                try:
                    with monitor.chirp_lock:
                        data = monitor.preamble(pid, packet["time"], packet["sf"], packet["bw"])
                except (OSError, ValueError, KeyError):
                    self.send_error(404)
                    return
                self.send("application/octet-stream", data)
            else:
                self.send_error(404)

    return Handler


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sniffer", default="http://127.0.0.1:8868")
    parser.add_argument("--port", type=int, default=8869)
    parser.add_argument("--boards", type=Path, help="Local JSON roster of course boards")
    parser.add_argument("--show-all", action="store_true",
                        help="No filtering: every viewer sees the identifiers, frame bytes and preamble of every "
                             "packet, other people's devices included")
    parser.add_argument("--uplink", metavar="HOST:PORT", help="Relay mode: also send the public feed to a hub")
    parser.add_argument("--uplink-cert", type=Path, help="Relay's client certificate, PEM")
    parser.add_argument("--uplink-key", type=Path, help="Its private key, PEM")
    parser.add_argument("--uplink-ca", type=Path, help="Authority that signed the hub's certificate (default: system)")
    parser.add_argument("--ingest", type=int, metavar="PORT",
                        help="Hub mode: take the feed from a relay on this local port. No sniffer, no roster")
    args = parser.parse_args()
    relay, make = None, handler
    if args.ingest is not None:
        if args.uplink or args.boards or args.show_all:
            parser.error("--ingest takes no --uplink, --boards or --show-all: the relay decides what is shown")
        from webui import uplink
        monitor, make = uplink.HubMonitor(args.ingest), uplink.hub_handler
    else:
        boards = boards_from(json.loads(args.boards.read_text())) if args.boards else {}
        monitor = Monitor(args.sniffer, boards, args.show_all)
        if args.show_all:
            logging.warning("--show-all: identifiers and frames of every device are shown to every viewer")
        if args.uplink:
            from webui import uplink
            try:
                relay = uplink.Relay(monitor, args.uplink, args.uplink_cert, args.uplink_key, args.uplink_ca)
            except (ValueError, OSError) as error:
                parser.error(str(error))
        elif args.uplink_cert or args.uplink_key or args.uplink_ca:
            parser.error("--uplink-cert, --uplink-key and --uplink-ca need --uplink")
    with ThreadingHTTPServer(("127.0.0.1", args.port), make(monitor)) as server:
        monitor.start()
        if relay:
            relay.start()
        print(f"LoRa Lab on http://127.0.0.1:{server.server_port}/", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
