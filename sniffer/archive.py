"""Signal archive: waterfall rows, per-packet signals and optional raw recording, with retention."""
import bisect
import collections
import logging
import os
import re
import shutil
import struct
import threading
import time

log = logging.getLogger("sniffer")

BINS, ROW_RATE = 1024, 20
ROW = 8 + BINS              # little-endian double (epoch time), then one level per bin
RAW_RATE = 2_000_000        # samples/s, 2 bytes each
SEGMENT = 300               # s per waterfall file
GB = 1e9


class Viewer:
    """A live subscriber. Slow ones lose the oldest rows, nobody waits for them."""

    def __init__(self):
        self.rows = collections.deque(maxlen=ROW_RATE * 10)
        self.ready = threading.Event()

    def get(self, timeout):
        while True:
            try:
                return self.rows.popleft()
            except IndexError:
                self.ready.clear()
                if not self.rows and not self.ready.wait(timeout):
                    return None


class Archive:
    MAX_VIEWERS = 16

    def __init__(self, root, store, signal_hours=1.0, signal_max_gb=20.0, raw_hours=0.0, raw_dir=None, min_free_gb=10.0):
        self.store = store
        self.signal_s, self.raw_s = signal_hours * 3600, raw_hours * 3600
        self.max_bytes, self.min_free = signal_max_gb * GB, min_free_gb * GB
        self.signals, self.spectrum = os.path.join(root, "signals"), os.path.join(root, "spectrum")
        self.raw = raw_dir or os.path.join(root, "raw")
        for d in (self.signals, self.spectrum, self.raw):
            os.makedirs(d, exist_ok=True)
        self.viewers, self.lock = set(), threading.Lock()
        self.file, self.file_start, self.last = None, 0.0, 0.0

    def engine_args(self):
        a = ["--iq-dir", self.signals] if self.signal_s > 0 else []
        return a + (["--raw-dir", self.raw] if self.raw_s > 0 else [])

    # ---- waterfall ----

    def add_row(self, row):
        t, = struct.unpack_from("<d", row)
        if self.signal_s > 0:
            try:
                if not self.file or not 0 <= t - self.file_start < SEGMENT or t <= self.last:
                    self.close()
                    self.file = open(os.path.join(self.spectrum, "spec_%d.bin" % (t * 1e6)), "ab", buffering=0)
                    self.file_start = t
                self.file.write(row)
            except OSError as e:
                log.error("cannot store waterfall: %s", e)
                self.close()
        self.last = t
        with self.lock:
            for v in self.viewers:
                v.rows.append(row)
                v.ready.set()

    def close(self):
        if self.file:
            self.file.close()
        self.file = None

    def history(self, since, until):
        segs = self._list(self.spectrum, "spec_", ".bin")
        starts = [s[0] for s in segs]
        for _, path, _ in segs[max(0, bisect.bisect_right(starts, since) - 1):bisect.bisect_left(starts, until)]:
            try:
                with open(path, "rb") as f:
                    while len(row := f.read(ROW)) == ROW:
                        t, = struct.unpack_from("<d", row)
                        if t >= until:
                            break
                        if t >= since:
                            yield row
            except FileNotFoundError:
                pass  # expired meanwhile

    def rows(self, since=None, until=None, every=1):
        """Waterfall rows: history from `since`, then live unless `until` is given.
        `every` merges that many rows into one, keeping peaks. Yields None when idle."""
        src = self._rows(since, until)
        if every == 1:
            yield from src
            return
        group = []
        for r in src:
            if r is None:
                yield None
                continue
            group.append(r)
            if len(group) == every:
                yield group[0][:8] + bytes(map(max, *(g[8:] for g in group)))
                group = []

    def _rows(self, since, until):
        if until is not None:
            yield from self.history(since or 0, until)
            return
        v, last = Viewer(), 0.0
        with self.lock:
            if len(self.viewers) >= self.MAX_VIEWERS:
                raise RuntimeError("too many viewers")
            self.viewers.add(v)
        try:
            if since is not None:
                # Catch up from disk until the live queue takes over without a hole.
                while True:
                    n = 0
                    for row in self.history(since, float("inf")):
                        last, = struct.unpack_from("<d", row)
                        n += 1
                        yield row
                    since = last + 1e-3 if last else since
                    if n < ROW_RATE * 5:
                        break
            while True:
                row = v.get(5)
                if row is None or struct.unpack_from("<d", row)[0] > last:
                    yield row
        finally:
            with self.lock:
                self.viewers.discard(v)

    # ---- packet signals ----

    def signal_path(self, name):
        return os.path.join(self.signals, os.path.basename(name))

    def drop_signal(self, name):
        try:
            os.unlink(self.signal_path(name))
        except FileNotFoundError:
            pass

    # ---- raw recording ----

    def raw_slice(self, since, until):
        """Open files covering [since, until). Returns (start, bytes, [(file, bytes)]); stops at a gap."""
        parts, start, end, total = [], None, None, 0
        for t, path, size in self._list(self.raw, "raw_", ".cu8"):
            stop = t + size / 2 / RAW_RATE
            if stop <= since or t >= until:
                continue
            if end is not None and abs(t - end) > 0.05:
                break
            a = max(0, round((since - t) * RAW_RATE)) * 2 if end is None else 0
            b = min(size // 2, round((until - t) * RAW_RATE)) * 2
            if b <= a:
                continue
            try:
                f = open(path, "rb")
            except FileNotFoundError:
                continue
            f.seek(a)
            if start is None:
                start = t + a / 2 / RAW_RATE
            parts.append((f, b - a))
            total += b - a
            end = stop
        return start, total, parts

    # ---- retention ----

    @staticmethod
    def _list(d, prefix, suffix):
        """[(epoch time, path, size)] sorted by time."""
        out, pat = [], re.compile(re.escape(prefix) + r"(\d+)[^/]*" + re.escape(suffix) + "$")
        for e in os.scandir(d):
            m = pat.match(e.name)
            if m:
                try:
                    out.append((int(m[1]) / 1e6, e.path, e.stat().st_size))
                except FileNotFoundError:
                    pass
        return sorted(out)

    @staticmethod
    def _unlink(path):
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass

    def purge(self, now=None):
        now = now or time.time()
        kept = self.store.kept_signals()
        sig = [s for s in self._list(self.signals, "sig_", ".ci8") if os.path.basename(s[1]) not in kept]
        spec = self._list(self.spectrum, "spec_", ".bin")
        items = sorted([(t, p, n, True) for t, p, n in sig] + [(t + SEGMENT, p, n, False) for t, p, n in spec])
        total, gone = sum(i[2] for i in items), []
        current = self.file.name if self.file else None
        for t, path, size, is_sig in items:
            if path == current or (t >= now - self.signal_s and total <= self.max_bytes):
                continue
            self._unlink(path)
            total -= size
            if is_sig:
                gone.append(os.path.basename(path))
        self.store.forget_signals(gone)
        if not self.raw_s:
            return len(gone)  # recording is off: earlier recordings are left alone
        raw = self._list(self.raw, "raw_", ".cu8")
        while raw and raw[0][0] + raw[0][2] / 2 / RAW_RATE < now - self.raw_s:
            self._unlink(raw.pop(0)[1])
        while raw and shutil.disk_usage(self.raw).free < self.min_free:
            log.warning("disk nearly full, dropping the oldest raw recording")
            self._unlink(raw.pop(0)[1])
        return len(gone)

    def usage(self):
        size = lambda *a: sum(x[2] for x in self._list(*a))
        return {"signal_bytes": size(self.signals, "sig_", ".ci8"), "spectrum_bytes": size(self.spectrum, "spec_", ".bin"),
                "raw_bytes": size(self.raw, "raw_", ".cu8"), "signal_hours": self.signal_s / 3600, "raw_hours": self.raw_s / 3600,
                "viewers": len(self.viewers)}
