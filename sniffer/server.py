"""LoRaWAN sniffer server: supervises the DSP engine, stores packets, serves a JSON API."""
import argparse
import json
import logging
import math
import os
import re
import signal
import subprocess
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, urlsplit

from . import archive as ar
from .archive import Archive
from .gateways import TtnFeed
from .lorawan import MTYPES
from .store import Store

log = logging.getLogger("sniffer")
HEARTBEAT = 5  # s between empty lines on an idle packet stream
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class Receiver(threading.Thread):
    """Keeps the engine running; restarts it with back-off if it exits or goes silent."""

    SILENCE = 20  # s without any line (status comes every 5 s)

    def __init__(self, cmd, store, on_row=None):
        super().__init__(daemon=True)
        self.cmd, self.store, self.on_row = cmd, store, on_row
        self.stop, self.proc = threading.Event(), None
        self.restarts, self.status, self.last_line, self.last_error = -1, None, 0.0, None

    def run(self):
        delay = 1
        while not self.stop.is_set():
            self.restarts += 1
            started = time.monotonic()
            try:
                self._session()
            except Exception as e:  # keep the service alive whatever the engine does
                self.last_error = repr(e)
                log.exception("receiver failed")
            self.status = None
            delay = 1 if time.monotonic() - started > 60 else min(delay * 2, 60)
            if not self.stop.is_set():
                log.warning("engine stopped (%s); restarting in %d s", self.last_error, delay)
                self.stop.wait(delay)

    def _session(self):
        self.last_line, self.last_error = time.monotonic(), None
        cmd, fds = self.cmd, ()
        if self.on_row:
            rfd, wfd = os.pipe()
            cmd, fds = cmd + ["--spectrum", "/dev/fd/%d" % wfd], (wfd,)
            threading.Thread(target=self._read_rows, args=(open(rfd, "rb"),), daemon=True).start()
        try:
            p = self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1, pass_fds=fds)
        finally:
            for fd in fds:
                os.close(fd)
        threading.Thread(target=self._read_stderr, args=(p,), daemon=True).start()
        threading.Thread(target=self._watchdog, args=(p,), daemon=True).start()
        for line in p.stdout:
            self.last_line = time.monotonic()
            try:
                m = json.loads(line)
                if m["type"] == "packet":
                    self.store.add(m)
                elif m["type"] == "status":
                    m.pop("type")
                    if self.status is None:
                        self.listening_since = time.time()
                    self.status = m
                    self.store.cover("sniffer", self.listening_since, time.time())
            except (ValueError, KeyError) as e:
                log.warning("bad engine line %r: %r", line[:200], e)
        rc = p.wait()
        if rc:
            self.last_error = "exit code %d: %s" % (rc, self.last_error)

    def _read_rows(self, f):
        with f:
            while len(row := f.read(ar.ROW)) == ar.ROW:
                try:
                    self.on_row(row)
                except Exception:
                    log.exception("waterfall row failed")

    def _read_stderr(self, p):
        for line in p.stderr:
            self.last_error = line.strip()
            log.info("engine: %s", line.strip())

    def _watchdog(self, p):
        while p.poll() is None:
            if time.monotonic() - self.last_line > self.SILENCE:
                log.error("engine silent for %d s, killing it", self.SILENCE)
                p.kill()
                return
            time.sleep(1)

    def healthy(self):
        return self.status is not None and time.monotonic() - self.last_line < self.SILENCE

    def shutdown(self):
        self.stop.set()
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                self.proc.kill()


class BadRequest(Exception):
    pass


class NotFound(Exception):
    pass


def when(v):
    """Epoch seconds, ISO-8601, or a relative age such as 90s, 15m, 2h, 7d."""
    try:
        if v[-1:] in "smhd" and v[:-1]:
            return time.time() - float(v[:-1]) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[v[-1]]
        t = float(v)
    except ValueError:
        pass
    else:
        if not math.isfinite(t):
            raise ValueError(v)
        return t
    d = datetime.fromisoformat(v)
    return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()


def direction(v):
    return {"up": 0, "down": 1}[v]


def one_of(*names):
    def check(v):
        if v not in names:
            raise BadRequest("%r is not one of: %s" % (v, ", ".join(names)))
        return v
    return check


def check_interval(t):
    if "since" in t and "until" in t and t["since"] > t["until"]:
        raise BadRequest("since must not be later than until")


FILTERS = {"since": when, "until": when, "mtype": one_of(*MTYPES, "invalid"), "dev_eui": str.lower, "dev_addr": str.lower, "sf": int,
           "freq": lambda v: round(float(v) * (1e6 if float(v) < 1e4 else 1)), "status": one_of("ok", "no_crc", "crc_error", "undecoded"), "direction": direction,
           "min_snr": float, "after_id": int, "before_id": int}


def parse_filters(q, without=()):
    f = {}
    for k, v in q.items():
        if k not in FILTERS or k in without:
            raise BadRequest("unknown parameter %r, see /" % k)
        try:
            f["inverted" if k == "direction" else k] = FILTERS[k](v)
        except (ValueError, KeyError, OverflowError):
            raise BadRequest("bad value for %s: %r" % (k, v))
    check_interval(f)
    return f


HELP = {
    "endpoints": {
        "GET /health": "receiver state; HTTP 503 when not receiving",
        "GET /packets": "newest first; filters: " + ", ".join(FILTERS) + "; limit (max 1000), order=asc|desc",
        "GET /packets/stream": "live, one JSON packet per line, sent again when it changes; same filters except until and before_id;"
                               " after_id=... or since=... first sends what was missed; empty lines mean alive",
        "GET /packets/stream?gateway=1": "also packets only the gateway heard, as {\"gateway_packet\": {...}}; not with status or direction;"
                                         " gateway_after_id=... resumes these",
        "GET /packets/stream?gateway=all": "every gateway report as a line of its own, at once; whichever comes second refers to the first:"
                                           " packet_id in gateway packets, gateway_packet_ids in packets",
        "GET /packets/{id}": "one packet",
        "GET /devices": "per-device activity, busiest first; same filters (e.g. mtype=join_request&since=10m)",
        "GET /stats": "totals by type, SF, channel, status; same filters",
        "GET /waterfall": "binary rows, live; since=... starts in the past, until=... ends there, every=N merges N rows",
        "GET /waterfall/info": "row format and frequency axis",
        "GET /packets/{id}/signal": "the packet's channel signal, int8 I/Q",
        "GET /packets/{id}/spectrogram": "levels computed from it; fft=128, step=32 (samples per row)",
        "POST /packets/{id}/keep": "exempt packet and signal from deletion; DELETE undoes it",
        "GET /compare": "sniffer versus gateway: heard by both or only one, by SF, channel, signal level and device; same filters",
        "GET /gateway/packets": "packets reported by the gateway; same filters, matched=0 for those the sniffer missed",
        "GET /raw": "recorded cu8 I/Q for since..until, at most 60 s (needs --raw-hours)",
        "GET /raw/spectrogram": "levels for since..until, at most 10 s; fft=2048, step=2048"},
    "time": "epoch seconds, ISO-8601 (UTC assumed), or age: 90s, 15m, 2h, 7d",
    "status": "ok | no_crc (normal for downlinks) | crc_error | undecoded (preamble and sync seen, header unreadable)"}


def whole(q, key, default, lo, hi, power=False):
    v = q.pop(key, str(default))
    if not v.isdigit() or not lo <= int(v) <= hi or (power and int(v) & (int(v) - 1)):
        raise BadRequest("%s must be %d..%d%s" % (key, lo, hi, ", a power of two" if power else ""))
    return int(v)


def make_handler(store, rx, archive=None, engine=None, center=867.8e6, origin=None, feeds=()):
    span = ar.RAW_RATE

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 30
        disable_nagle_algorithm = True  # live rows and packets are small and must not wait

        def log_message(self, fmt, *a):
            log.debug(fmt, *a)

        def end_headers(self):
            if origin:
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Access-Control-Expose-Headers", "*")
            super().end_headers()

        def binary(self, meta, length, chunks, ctype="application/octet-stream"):
            """Send a body in chunks; without a length it runs until the connection closes."""
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            for k, v in meta.items():
                self.send_header("X-" + k, str(v))
            if length is None:
                self.send_header("Connection", "close")
                self.close_connection = True
            else:
                self.send_header("Content-Length", str(length))
            self.end_headers()
            for c in chunks:
                if c:
                    self.wfile.write(c)
                elif self.client_gone():
                    break

        def client_gone(self):
            self.connection.setblocking(False)
            try:
                return self.connection.recv(1) == b""
            except BlockingIOError:
                return False
            finally:
                self.connection.settimeout(self.timeout)

        def spectrogram(self, data, fmt, scale, fft, step, start, rate, freq):
            n = len(data) // 2
            rows = max(0, (n - fft) // step + 1)
            if rows * fft > 64e6:
                raise BadRequest("result too large: use a larger step or a shorter interval")
            r = subprocess.run([engine, "--spectrogram", "-", "--format", fmt, "--scale", repr(scale), "--fft", str(fft), "--step", str(step)],
                               input=data, capture_output=True, timeout=60, check=True)
            return {"Bins": fft, "Rows": rows, "Row-Seconds": step / rate, "Start-Time": "%.6f" % start,
                    "Freq-Low": freq - rate / 2, "Bin-Hz": rate / fft}, r.stdout

        def packet_stream(self, q):
            gw = q.pop("gateway", "0")
            if gw not in ("0", "1", "all"):
                raise BadRequest("gateway must be 0, 1 or all")
            gw = {"0": None, "1": "missed", "all": "all"}[gw]
            gw_after = whole(q, "gateway_after_id", 0, 0, 10 ** 18) if gw and "gateway_after_id" in q else None
            f = parse_filters(q, ("until", "before_id") + (("status", "direction") if gw else ()))
            after = f.pop("after_id", None)
            sub = store.listen(gw)
            if not sub:
                self.reply(503, {"error": "too many packet streams"})
                return
            listener, last, gw_last = sub
            try:
                start = lambda v, newest: v if v is not None else 0 if "since" in f else newest
                after, gw_after = start(after, last), start(gw_after, gw_last)
                if not 0 <= after <= last:
                    raise BadRequest("after_id must be 0..%d, the newest packet" % last)
                if gw_after > gw_last:
                    raise BadRequest("gateway_after_id must be 0..%d, the newest gateway packet" % gw_last)
                self.binary({}, None, self.stream_lines(listener, f, after, gw_after, gw_last), "application/x-ndjson")
            finally:
                store.unlisten(listener)

        @staticmethod
        def stream_lines(listener, f, after, gw_after, gw_last):
            sent = time.monotonic()
            gw_start = sent + listener.hold  # the newest stored ones may still find their match
            while True:
                due = None
                with store.lock:  # one look at both, so that a reference never precedes the packet it points to
                    out, after, more = store.changes(listener, f, after)
                    if listener.gateway:
                        hold = gw_start - time.monotonic()
                        reports, gw_after, due = store.gateway_changes(listener, f, gw_after, gw_last if hold <= 0 else gw_after)
                if listener.gateway:
                    if listener.gateway == "all":
                        for p in out:
                            if "gateways" in p:
                                p["gateway_packet_ids"] = [g["id"] for g in p.pop("gateways")]
                    out += [{"gateway_packet": p} for p in reports]
                wait = sent + HEARTBEAT - time.monotonic()
                if listener.gateway and gw_after < gw_last:
                    wait = min(wait, hold)
                if due is not None:
                    wait = min(wait, due)
                if out:
                    yield "".join(json.dumps(p) + "\n" for p in out).encode()
                    sent = time.monotonic()
                elif time.monotonic() - sent >= HEARTBEAT:
                    yield b"\n"
                    sent = time.monotonic()
                elif not more:
                    listener.ready.wait(max(wait, 0))

        def media(self):
            """Binary and endless responses. Returns False if the path is not one of them."""
            u = urlsplit(self.path)
            path, q = u.path.rstrip("/"), dict(parse_qsl(u.query))
            if path == "/packets/stream":
                self.packet_stream(q)
                return True
            m = re.fullmatch(r"/packets/(\d{1,18})/(signal|spectrogram)", path)
            if not archive or not (m or path in ("/waterfall", "/raw", "/raw/spectrogram")):
                return False
            fft = step = every = None
            if path.endswith("spectrogram"):
                fft = whole(q, "fft", 128 if m else 2048, 16, 16384, True)
                step = whole(q, "step", 32 if m else 2048, 1, 1_000_000)
            if path == "/waterfall":
                every = whole(q, "every", 1, 1, 1200)
            t = {}
            for k in ("since", "until") if not m else ():
                if k in q:
                    try:
                        t[k] = when(q.pop(k))
                    except (ValueError, OverflowError):
                        raise BadRequest("bad value for %s" % k)
            if q:
                raise BadRequest("unknown parameter %r, see /" % next(iter(q)))
            check_interval(t)
            if m:
                s, data = store.signal(int(m[1])), None
                if s:
                    try:
                        with open(archive.signal_path(s["file"]), "rb") as f:
                            data = f.read()
                    except FileNotFoundError:
                        pass
                if data is None:
                    raise NotFound("no stored signal for this packet")
                if m[2] == "signal":
                    self.binary({"Sample-Rate": s["rate"], "Samples": s["samples"], "Scale": s["scale"],
                                 "Start-Time": "%.6f" % s["start"], "Center-Freq": s["freq"]}, len(data), [data])
                else:
                    meta, out = self.spectrogram(data, "ci8", s["scale"], fft, step, s["start"], s["rate"], s["freq"])
                    self.binary(meta, len(out), [out])
            elif path == "/waterfall":
                if "until" not in t and len(archive.viewers) >= archive.MAX_VIEWERS:
                    self.reply(503, {"error": "too many viewers"})
                    return True
                rows = archive.rows(t.get("since"), t.get("until"), every)
                try:
                    self.binary({"Bins": ar.BINS, "Row-Bytes": ar.ROW}, None, rows)
                finally:
                    rows.close()
            else:
                limit = 10 if fft else 60
                if len(t) < 2 or not 0 < t["until"] - t["since"] <= limit:
                    raise BadRequest("since and until are required, at most %d s apart" % limit)
                start, size, parts = archive.raw_slice(t["since"], t["until"])
                try:
                    if not parts:
                        raise NotFound("no raw recording for this interval")

                    def chunks():
                        for f, n in parts:
                            while n:
                                d = f.read(min(n, 1 << 20))
                                if not d:
                                    raise OSError("raw recording truncated")
                                n -= len(d)
                                yield d
                    if fft:
                        meta, out = self.spectrogram(b"".join(chunks()), "cu8", 1 / 128, fft, step, start, span, center)
                        self.binary(meta, len(out), [out])
                    else:
                        self.binary({"Sample-Rate": span, "Samples": size // 2, "Start-Time": "%.6f" % start, "Center-Freq": center}, size, chunks())
                finally:
                    for f, _ in parts:
                        f.close()
            return True

        def reply(self, code, obj):
            body = (json.dumps(obj) + "\n").encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            self.handle_with(self.route, self.media)

        def do_POST(self):
            self.handle_with(lambda: self.mark(True))

        def do_DELETE(self):
            self.handle_with(lambda: self.mark(False))

        def mark(self, kept):
            self.close_connection = True  # any request body is ignored
            m = re.fullmatch(r"/packets/(\d{1,18})/keep", self.path)
            if not m:
                raise NotFound("unknown path, see /")
            if not store.keep(int(m[1]), kept):
                raise NotFound("no stored signal for this packet")
            return 200, store.get(int(m[1]))

        def handle_with(self, route, media=None):
            try:
                if media and media():
                    return
                code, obj = route()
            except BadRequest as e:
                code, obj = 400, {"error": str(e)}
            except NotFound as e:
                code, obj = 404, {"error": str(e)}
            except OSError as e:
                log.debug("client went away: %s", e)
                self.close_connection = True
                return
            except Exception:
                log.exception("request failed: %s", self.path)
                code, obj = 500, {"error": "internal error"}
            try:
                self.reply(code, obj)
            except OSError:
                self.close_connection = True  # client went away

        def route(self):
            u = urlsplit(self.path)
            path, q = u.path.rstrip("/") or "/", dict(parse_qsl(u.query))
            if path == "/":
                return 200, HELP
            if path == "/health":
                ok = rx.healthy()
                return (200 if ok else 503), {"ok": ok, "restarts": max(rx.restarts, 0), "last_message": rx.last_error,
                                              "engine": rx.status, "storage": archive and archive.usage(),
                                              "gateways": [x.status() for x in feeds]}
            if path == "/waterfall/info" and archive:
                return 200, {"bins": ar.BINS, "rows_per_second": ar.ROW_RATE, "row_bytes": ar.ROW,
                             "row_format": "little-endian float64 epoch time, then one uint8 per bin, lowest frequency first",
                             "level_dbfs": "value / 2 - 127.5", "center_hz": center, "span_hz": span,
                             "freq_low_hz": center - span / 2, "bin_hz": span / ar.BINS}
            if path.startswith("/packets/"):
                try:
                    p = store.get(int(path[9:]))
                except ValueError:
                    raise BadRequest("packet id must be a number")
                return (200, p) if p else (404, {"error": "no such packet"})
            if path not in ("/packets", "/devices", "/stats", "/compare", "/gateway/packets"):
                return 404, {"error": "unknown path, see /"}
            limit, order, f = q.pop("limit", "100"), q.pop("order", "desc"), {}
            gw_side = path in ("/compare", "/gateway/packets")
            if path == "/gateway/packets" and "matched" in q:
                if q["matched"] not in ("0", "1"):
                    raise BadRequest("matched must be 0 or 1")
                f["matched"] = q.pop("matched") == "1"
            f.update(parse_filters(q, ("direction", "status") if gw_side else ()))
            if not limit.isdigit() or not 1 <= int(limit) <= 1000:
                raise BadRequest("limit must be 1..1000")
            if order not in ("asc", "desc"):
                raise BadRequest("order must be asc or desc")
            if path == "/stats":
                return 200, store.stats(f)
            if path == "/compare":
                return 200, store.compare(f, int(limit))
            if path == "/gateway/packets":
                return 200, {"packets": store.gateway_packets(f, int(limit), order == "asc")}
            if path == "/devices":
                return 200, {"devices": store.devices(f, int(limit))}
            return 200, {"packets": store.query(f, int(limit), order == "asc")}

    return Handler


class HttpServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        log.debug("connection from %s failed", client_address, exc_info=True)


def main():
    a = argparse.ArgumentParser(description=__doc__)
    a.add_argument("--db", default=os.path.join(ROOT, "data", "packets.db"))
    a.add_argument("--listen", default="127.0.0.1", help="API address (no authentication: keep it on a trusted network)")
    a.add_argument("--port", type=int, default=8868)
    a.add_argument("--retain-hours", type=float, default=168)
    a.add_argument("--max-packets", type=int, default=2_000_000)
    a.add_argument("--gain", type=float, default=40.2)
    a.add_argument("--ppm", type=int, default=0)
    a.add_argument("--center", type=float, default=867.8, help="MHz")
    a.add_argument("--channel", type=float, action="append", help="MHz, repeatable; within 0.875 MHz of the centre")
    a.add_argument("--signal-hours", type=float, default=1, help="keep packet signals and waterfall this long; 0 = do not store")
    a.add_argument("--signal-max-gb", type=float, default=20, help="cap for the above, oldest deleted first")
    a.add_argument("--raw-hours", type=float, default=0, help="also record the full raw signal, 14.4 GB per hour; 0 = off")
    a.add_argument("--raw-dir", help="where to record it, e.g. /dev/shm/lorawan-raw to spare the disk")
    a.add_argument("--min-free-gb", type=float, default=10, help="drop raw recordings when free space falls below this")
    a.add_argument("--allow-origin", help="let web pages from this origin use the API, e.g. http://localhost:3000")
    a.add_argument("--ttn-gateway", metavar="ID", help="compare with this gateway's traffic on The Things Stack")
    a.add_argument("--ttn-key-file", default="~/.ttn-gw-key", help="file with a gateway API key (right: view gateway traffic)")
    a.add_argument("--ttn-url", default="https://eu1.cloud.thethings.network", help="cluster of that gateway")
    a.add_argument("--engine", default=os.path.join(ROOT, "lora-engine"))
    a.add_argument("-v", "--verbose", action="store_true")
    o = a.parse_args()
    logging.basicConfig(level=logging.DEBUG if o.verbose else logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    os.makedirs(os.path.dirname(os.path.abspath(o.db)), exist_ok=True)
    store = Store(o.db, o.retain_hours, o.max_packets)
    archive = Archive(os.path.dirname(os.path.abspath(o.db)), store, o.signal_hours, o.signal_max_gb, o.raw_hours, o.raw_dir, o.min_free_gb)
    store.drop_signal = archive.drop_signal
    cmd = [o.engine, "--center", "%.0f" % (o.center * 1e6), "--gain", str(o.gain), "--ppm", str(o.ppm)]
    for c in o.channel or []:
        cmd += ["--channel", "%.0f" % (c * 1e6)]
    rx = Receiver(cmd + archive.engine_args(), store, archive.add_row)
    feeds = [TtnFeed(store, o.ttn_gateway, o.ttn_key_file, o.ttn_url)] if o.ttn_gateway else []
    httpd = HttpServer((o.listen, o.port), make_handler(store, rx, archive, o.engine, o.center * 1e6, o.allow_origin, feeds))
    for feed in feeds:
        feed.start()
    old = archive.usage()["raw_bytes"]
    if old and not o.raw_hours:
        log.info("raw recording is off; %.1f GB of earlier recordings remain in %s", old / 1e9, archive.raw)
    rx.start()
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    log.info("API on http://%s:%d, keeping %g h in %s", o.listen, o.port, o.retain_hours, o.db)
    stop = threading.Event()
    for s in (signal.SIGINT, signal.SIGTERM):
        signal.signal(s, lambda *_: stop.set())
    while not stop.wait(60):
        try:
            archive.purge()
            n = store.purge()
            if n:
                log.info("purged %d old packets", n)
        except Exception:
            log.exception("purge failed")
    rx.shutdown()
    httpd.shutdown()


if __name__ == "__main__":
    main()
