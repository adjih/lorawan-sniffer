"""Optional relay and hub modes, for viewers who cannot reach the bridge's own machine.

Nothing here is loaded unless --uplink or --ingest is given.

The relay is the ordinary bridge plus one outgoing connection. On it the relay sends what the bridge
already gives browsers: after a little-endian uint32, a 520-byte radio row (zero) or a JSON event of
that length. The hub is the ordinary request handler, with a Monitor filled from that connection
instead of from the sniffer. Only public data crosses: the roster and the sniffer stay with the relay.

Relay to hub:  rows, {"state": {...}}, {"packets": [...]}, and {"chirps": id, "size": n} followed by n bytes.
Hub to relay:  {"have": time of its newest row} once, then {"chirps": id} when a viewer opens a preamble.

The hub listens on 127.0.0.1 without encryption: put a TLS relay that requires the relay's client
certificate in front of it. The relay checks the hub's certificate and presents its own.
"""
import functools
import ipaddress
import itertools
import json
import logging
import queue
import re
import select
import socket
import ssl
import struct
import threading
import time

from webui.server import ROW, WINDOW, Monitor, event, handler

MAX_EVENT = 1 << 20      # bytes of one JSON event
MAX_CHIRPS = 1 << 20     # bytes of one preamble; the longest (SF12) is about 200 KB
MAX_PACKETS = 20000      # packets the hub keeps, whatever the relay sends
BATCH = 300              # rows or packets per round, so that state and answers are never held up
SILENCE = 6              # seconds without anything from the relay before the hub gives up on it
PATIENCE = 10            # seconds a blocked send or an unfinished message may take


def exactly(sock, size):
    data = bytearray()
    while len(data) < size:
        part = sock.recv(size - len(data))
        if not part:
            raise ConnectionError("closed")
        data += part
    return bytes(data)


def read(sock):
    """One message: bytes for a radio row, a dict for an event."""
    size, = struct.unpack("<I", exactly(sock, 4))
    if size == 0:
        return exactly(sock, ROW.size)
    if size > MAX_EVENT:
        raise ValueError("event too long")
    item = json.loads(exactly(sock, size))
    if not isinstance(item, dict):
        raise ValueError("not an event")
    return item


def loopback(host):
    try:
        return host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class Relay:
    """Sends a Monitor's public state to the hub. It never disturbs the Monitor: a slow or lost hub
    only makes this connection start again from what the hub says it has."""

    def __init__(self, monitor, target, cert=None, key=None, ca=None):
        self.monitor = monitor
        self.host, _, port = target.rpartition(":")
        if not self.host or not port.isdigit():
            raise ValueError("--uplink needs HOST:PORT")
        self.port = int(port)
        self.context = None
        if cert or key or ca or not loopback(self.host):
            if not (cert and key):
                raise ValueError("--uplink to another machine needs --uplink-cert and --uplink-key")
            self.context = ssl.create_default_context(cafile=ca and str(ca))
            self.context.minimum_version = ssl.TLSVersion.TLSv1_2
            self.context.load_cert_chain(str(cert), str(key))
        self.answers = queue.Queue()
        self.fetching = threading.BoundedSemaphore(4)
        self.connected = False
        self.closed = False
        self.sock = None

    def start(self):
        threading.Thread(target=self.run, daemon=True).start()

    def close(self):
        self.closed = True
        if self.sock:
            self.sock.close()

    def connect(self):
        sock = socket.create_connection((self.host, self.port), timeout=PATIENCE)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        if self.context:
            sock = self.context.wrap_socket(sock, server_hostname=self.host)
        return sock

    def run(self):
        pause = 1
        while not self.closed:
            began = time.monotonic()
            try:
                with self.connect() as self.sock:
                    self.serve(self.sock)
            except (OSError, ValueError, KeyError, TypeError) as error:
                if not self.closed:
                    logging.warning("uplink interrupted (%s)", type(error).__name__)
            finally:
                self.connected = False
            # Retry soon after a connection that worked for a while, more and more slowly otherwise.
            pause = 1 if time.monotonic() - began > 30 else min(pause * 2, 30)
            time.sleep(0 if self.closed else pause)

    def serve(self, sock):
        m = self.monitor
        last = max(float(read(sock)["have"]), m.clock() - WINDOW)
        revision, beat = -1, 0
        self.connected = True
        while True:
            frames = []
            with m.changed:
                m.changed.wait_for(lambda: m.sequence != revision or (m.rows and m.rows[-1][0] > last), timeout=.1)
                now = m.clock()
                if now >= beat:
                    frames.append(event({"state": {"now": now, "low": m.low, "span": m.span, "decoder": m.decoder,
                                                   "configured": m.configured, **m.health}}))
                    beat = now + 2
                # Oldest first, so that the hub's rows are always in order and it can say where it stopped.
                rows = list(itertools.takewhile(lambda r: r[0] > last, reversed(m.rows)))[-BATCH:]
                if rows:
                    last = rows[0][0]
                    frames.extend(b"\0" * 4 + row for _, row in reversed(rows))
                if revision != m.sequence:
                    changed = sorted((seq, p) for seq, p in m.packets.values() if seq > revision)[:BATCH]
                    revision = changed[-1][0] if len(changed) == BATCH else m.sequence
                    frames.append(event({"packets": [p for _, p in changed]}))
            while not self.answers.empty():
                pid, data = self.answers.get()
                frames.append(event({"chirps": pid, "size": len(data)}) + data)
            if frames:
                sock.sendall(b"".join(frames))
            while getattr(sock, "pending", int)() or select.select([sock], [], [], 0)[0]:
                self.asked(read(sock))

    def asked(self, request):
        pid = request["chirps"]
        if isinstance(pid, int) and self.fetching.acquire(blocking=False):
            threading.Thread(target=self.fetch, args=(pid,), daemon=True).start()

    def fetch(self, pid):
        # The rule stays here: only a rostered packet has "signal", and only such a packet is fetched.
        m, data = self.monitor, b""
        try:
            with m.changed:
                _, packet = m.packets.get(pid, (None, {}))
            if packet.get("signal"):
                with m.chirp_lock:
                    data = m.preamble(pid, packet["time"], packet["sf"], packet["bw"])[:MAX_CHIRPS]
        except (OSError, ValueError, KeyError):
            pass
        finally:
            self.fetching.release()
        self.answers.put((pid, data))


class HubMonitor(Monitor):
    """A Monitor whose rows and packets come from a relay. It never contacts a sniffer."""
    configured = False

    def __init__(self, port):
        super().__init__("", {})
        self.health = {"radio": False, "gateway": None, "source": False}
        self.skew = 0.0          # the relay's clock minus ours: row times are the relay's
        self.link = None
        self.link_lock = threading.Lock()
        self.waiting = {}
        self.server = socket.create_server(("127.0.0.1", port), backlog=2)
        self.port = self.server.getsockname()[1]

    def clock(self):
        return time.time() + self.skew

    def start(self):
        def expire():
            while True:
                self.check()
                time.sleep(2)
        threading.Thread(target=self.accept, daemon=True).start()
        threading.Thread(target=expire, daemon=True).start()

    def close(self):
        try:
            self.server.shutdown(socket.SHUT_RDWR)   # close() alone leaves a thread waiting in accept()
        except OSError:
            pass
        self.server.close()
        with self.link_lock:
            if self.link:
                self.link.close()

    def check(self):
        with self.changed:
            cutoff = self.clock() - WINDOW
            self.packets = {k: v for k, v in self.packets.items() if v[1]["time"] >= cutoff}
            while self.rows and self.rows[0][0] < cutoff:
                self.rows.popleft()

    def accept(self):
        while True:
            try:
                sock, _ = self.server.accept()
            except OSError:
                return
            try:
                with sock:
                    self.receive(sock)
            except (OSError, ValueError, KeyError, TypeError, OverflowError, struct.error) as error:
                logging.warning("relay connection ended (%s)", type(error).__name__)
            finally:
                self.lost()

    def receive(self, sock):
        sock.settimeout(SILENCE)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        with self.changed:
            have = self.rows[-1][0] if self.rows else 0
        sock.sendall(event({"have": have}))
        with self.link_lock:
            self.link = sock
        while True:
            item = read(sock)
            if isinstance(item, bytes):
                self.row(item)
            elif "state" in item:
                self.state(item["state"])
            elif "packets" in item:
                self.update(item["packets"])
            elif "chirps" in item:
                size = item["size"]
                if not isinstance(size, int) or not 0 <= size <= MAX_CHIRPS:
                    raise ValueError("bad preamble size")
                waiter = self.waiting.get(item["chirps"])
                data = exactly(sock, size)
                if waiter:
                    waiter[1].append(data)
                    waiter[0].set()
            else:
                raise ValueError("unknown message")

    def row(self, raw):
        stamp, = struct.unpack_from("<d", raw)
        with self.changed:
            now = self.clock()
            # In order, and within the window: anything else is a repeat or a mistake, and is left out.
            if now - WINDOW < stamp < now + 2 and (not self.rows or stamp > self.rows[-1][0]):
                self.rows.append((stamp, raw))
                self.changed.notify_all()

    def state(self, info):
        sample = float(info["now"]) - time.time()
        # A message can only arrive late, so the largest recent difference is the closest to the truth.
        self.skew = sample if abs(sample - self.skew) > 1 or not self.health["source"] else max(sample, self.skew - .001)
        gateway = info["gateway"]
        with self.changed:
            self.low, self.span = int(info["low"]), int(info["span"])
            self.decoder, self.configured = info["decoder"] is True, info["configured"] is True
            self.health = {"radio": info["radio"] is True, "gateway": gateway if gateway is None else gateway is True,
                           "source": True}

    def update(self, packets):
        with self.changed:
            for item in packets:
                if not isinstance(item["id"], int) or not isinstance(item["time"], (int, float)):
                    raise ValueError("bad packet")
                self.sequence += 1
                self.packets[item["id"]] = (self.sequence, item)
            for pid in sorted(self.packets, key=lambda k: self.packets[k][1]["time"])[:-MAX_PACKETS]:
                del self.packets[pid]
            self.changed.notify_all()

    def lost(self):
        with self.link_lock:
            self.link = None
        with self.changed:
            gateway = self.health["gateway"]
            self.health = {"radio": False, "gateway": gateway and False, "source": False}
            self.decoder = False
            self.changed.notify_all()
        for waiter in list(self.waiting.values()):
            waiter[0].set()

    @functools.lru_cache(maxsize=32)
    def preamble(self, pid, stamp, sf, bw):
        # The request handler holds chirp_lock, so one question is on its way at a time.
        waiter = self.waiting[pid] = threading.Event(), []
        try:
            with self.link_lock:
                if self.link is None:
                    raise OSError("no relay")
                self.link.sendall(event({"chirps": pid}))
            waiter[0].wait(8)
            if not waiter[1] or not waiter[1][0]:
                raise OSError("no preamble")
            return waiter[1][0]
        finally:
            del self.waiting[pid]


def hub_handler(monitor):
    class HubHandler(handler(monitor)):
        def address_string(self):
            # Behind the proxies every client is 127.0.0.1; they report the real address and the login.
            headers = getattr(self, "headers", None) or {}
            return " ".join(re.sub(r"[^\w.:@,-]", "?", headers.get(name, "-"))[:60]
                            for name in ("X-Forwarded-For", "X-Remote-User"))

    return HubHandler
