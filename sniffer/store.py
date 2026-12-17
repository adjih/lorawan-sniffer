"""SQLite packet store with time- and size-based retention."""
import json
import sqlite3
import threading
import time

from . import lorawan

COLS = ["time", "freq", "bw", "sf", "cr", "sync", "inverted", "header_ok", "has_crc", "crc_ok",
        "snr", "rssi_dbfs", "cfo", "airtime", "payload"]
BOOLS = ("inverted", "header_ok", "has_crc", "crc_ok")
SCHEMA = """
CREATE TABLE IF NOT EXISTS packets(
  id INTEGER PRIMARY KEY AUTOINCREMENT, time REAL NOT NULL, freq INTEGER, bw INTEGER, sf INTEGER, cr INTEGER,
  sync INTEGER, inverted INTEGER, header_ok INTEGER, has_crc INTEGER, crc_ok INTEGER, snr REAL, rssi_dbfs REAL,
  cfo REAL, airtime REAL, payload TEXT, status TEXT, mtype TEXT, dev_eui TEXT, dev_addr TEXT, detail TEXT);
CREATE INDEX IF NOT EXISTS p_time ON packets(time);
CREATE INDEX IF NOT EXISTS p_eui ON packets(dev_eui, time) WHERE dev_eui IS NOT NULL;
CREATE INDEX IF NOT EXISTS p_addr ON packets(dev_addr, time) WHERE dev_addr IS NOT NULL;
CREATE INDEX IF NOT EXISTS p_type ON packets(mtype, time);
CREATE TABLE IF NOT EXISTS signals(
  packet_id INTEGER PRIMARY KEY, file TEXT NOT NULL UNIQUE, start REAL, rate INTEGER, samples INTEGER, scale REAL,
  kept INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS p_payload ON packets(payload, time);
CREATE TABLE IF NOT EXISTS gateway_packets(
  id INTEGER PRIMARY KEY AUTOINCREMENT, time REAL NOT NULL, received_at REAL, source TEXT, gateway_id TEXT, freq INTEGER, bw INTEGER,
  sf INTEGER, rssi REAL, snr REAL, airtime REAL, payload TEXT, mtype TEXT, dev_eui TEXT, dev_addr TEXT, detail TEXT,
  packet_id INTEGER, match TEXT);
CREATE INDEX IF NOT EXISTS g_time ON gateway_packets(time);
CREATE INDEX IF NOT EXISTS g_payload ON gateway_packets(payload, time);
CREATE INDEX IF NOT EXISTS g_packet ON gateway_packets(packet_id) WHERE packet_id IS NOT NULL;
CREATE TABLE IF NOT EXISTS coverage(source TEXT, start REAL, end REAL, PRIMARY KEY(source, start));
"""
KEEP = " AND id NOT IN (SELECT packet_id FROM signals WHERE kept)"
DUP_WINDOW = 0.02  # s; copies of one transmission seen on another channel (leakage, mirror image)


SELECT = ("SELECT packets.*, s.start s_start, s.rate s_rate, s.samples s_samples, s.scale s_scale, s.kept s_kept"
          " FROM packets LEFT JOIN signals s ON s.packet_id = packets.id")


MATCH_WINDOW = 5.0  # s between the two receivers' times for one transmission


def lora_airtime(n, sf, bw, cr=1):
    """Duration of an uplink (8-symbol preamble, explicit header, CRC)."""
    de = 2 if (1 << sf) / bw > 0.016 else 0
    num = 8 * n - 4 * sf + 44
    return (20.25 + max(0, -(-num // (4 * (sf - de)))) * (cr + 4)) * (1 << sf) / bw


def similar(a, b):
    """Same length and at most 20 % of the bits different: one packet, damaged on one side."""
    if not a or len(a) != len(b):
        return False
    return (int(a, 16) ^ int(b, 16)).bit_count() <= len(a) * 4 * 0.2


class Listener:
    """Collects the ids of packets that were added or changed. Guarded by the store's lock."""

    HOLD = 1.0  # s to wait for the sniffer's copy before calling a packet gateway-only

    def __init__(self, gateway=None):
        self.ids, self.ready = set(), threading.Event()
        self.gateway = gateway  # None, "missed" (packets only a gateway heard) or "all" (every report, at once)
        self.hold = self.HOLD if gateway == "missed" else 0.0
        self.held = {}       # gateway packet id -> when to announce it, unless the sniffer reports it first
        self.linked = set()  # gateway packets that turned out, after that, to be known to the sniffer


class Store:
    MAX_LISTENERS = 16

    def __init__(self, path, retain_hours=168.0, max_packets=2_000_000):
        self.retain, self.max_packets = retain_hours * 3600, max_packets
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        if self.db.execute("PRAGMA auto_vacuum").fetchone()[0] != 2 and not self.db.execute(
                "SELECT count(*) FROM sqlite_master").fetchone()[0]:
            self.db.execute("PRAGMA auto_vacuum=INCREMENTAL")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript(SCHEMA)
        self.recent = []  # (time, sf, payload, rssi, id)
        self.listeners = set()
        self.drop_signal = lambda name: None  # called with files that are no longer needed

    def add(self, p):
        """Store one engine packet. Returns its id, or None if it was a weaker duplicate."""
        row = [int(p[c]) if c in BOOLS else p[c] for c in COLS]
        info, status = {}, "undecoded"
        if p["header_ok"]:
            status = "ok" if p["crc_ok"] else "crc_error" if p["has_crc"] else "no_crc"
            if status != "crc_error":
                info = lorawan.parse(bytes.fromhex(p["payload"]))
        row += [status, info.get("mtype"), info.get("dev_eui"), info.get("dev_addr"), json.dumps(info)]
        names = COLS + ["status", "mtype", "dev_eui", "dev_addr", "detail"]
        sig = p.get("signal")
        with self.lock, self.db:
            self.recent = [r for r in self.recent if r[0] > p["time"] - 30]
            if p["payload"]:
                for i, (t, sf, pl, rssi, rid) in enumerate(self.recent):
                    if sf == p["sf"] and pl == p["payload"] and abs(t - p["time"]) < DUP_WINDOW:
                        if p["rssi_dbfs"] <= rssi:
                            if sig:
                                self.drop_signal(sig["file"])
                            return None
                        self.db.execute("UPDATE packets SET %s WHERE id=?" % ",".join(n + "=?" for n in names), row + [rid])
                        self.recent[i] = (p["time"], sf, pl, p["rssi_dbfs"], rid)
                        if sig:
                            self._add_signal(rid, sig)
                        self._changed(rid)
                        return rid
            cur = self.db.execute("INSERT INTO packets(%s) VALUES(%s)" % (",".join(names), ",".join("?" * len(names))), row)
            self.recent.append((p["time"], p["sf"], p["payload"], p["rssi_dbfs"], cur.lastrowid))
            if sig:
                self._add_signal(cur.lastrowid, sig)
            if status in ("ok", "crc_error") and not p["inverted"]:
                self._match_packet(cur.lastrowid, p, status)
            self._changed(cur.lastrowid)
            return cur.lastrowid

    # ---- live stream ----

    def _changed(self, pid, gateway_report=False):
        for x in self.listeners:
            if not (gateway_report and x.gateway == "all"):  # there the report itself is sent
                x.ids.add(pid)
                x.ready.set()

    def listen(self, gateway=None):
        """Subscribe to changes. Returns (listener, newest packet id, newest gateway packet id), or None if there are too many."""
        with self.lock:
            if len(self.listeners) >= self.MAX_LISTENERS:
                return None
            x = Listener(gateway)
            self.listeners.add(x)
            return x, self._last_id("packets"), self._last_id("gateway_packets")

    def unlisten(self, x):
        with self.lock:
            self.listeners.discard(x)

    def _last_id(self, table):
        r = self.db.execute("SELECT seq FROM sqlite_sequence WHERE name=?", (table,)).fetchone()
        return r[0] if r else 0

    def changes(self, x, f, after, limit=200):
        """Packets with an id above `after`, plus older ones that changed since the last call.
        Returns (packets, next value for `after`, whether more are waiting)."""
        w, a = self._where(dict(f, after_id=after))
        with self.lock:
            ids, x.ids = [i for i in x.ids if i <= after], set()
            x.ready.clear()
            rows = self.db.execute(SELECT + w + " ORDER BY id LIMIT ?", a + [limit]).fetchall()
            more = len(rows) == limit
            after = rows[-1]["id"] if more else max(after, self._last_id("packets"))
            if ids:
                w, a = self._where(f)
                w += (" AND " if w else " WHERE ") + "id IN (%s)" % ",".join("?" * len(ids))
                rows = self.db.execute(SELECT + w + " ORDER BY id", a + ids).fetchall() + rows
        return self._attach([self._out(r) for r in rows]), after, more

    def gateway_changes(self, x, f, after, upto, limit=200):
        """Gateway packets: stored ones with after < id <= upto, then new ones that were held long enough. Unless the
        listener wants all, only those the sniffer missed, then announced ones that it reported after all (with packet_id).
        Returns (packets, next value for `after`, seconds until the next one is due or None)."""
        w, a = self._where(f)
        w = "SELECT * FROM gateway_packets" + (w + " AND " if w else " WHERE ")
        rows = []
        with self.lock:
            now = time.monotonic()
            ids = [i for i, t in x.held.items() if t <= now]
            for i in ids:
                del x.held[i]
            ids += x.linked
            x.linked = set()
            if after < upto:
                rows = self.db.execute(w + ("" if x.gateway == "all" else "packet_id IS NULL AND ") + "id>? AND id<=? ORDER BY id LIMIT ?", a + [after, upto, limit]).fetchall()
                after = rows[-1]["id"] if len(rows) == limit else upto
            if ids:
                rows += self.db.execute(w + "id IN (%s) ORDER BY id" % ",".join("?" * len(ids)), a + ids).fetchall()
            due = min(x.held.values()) - now if x.held else None
        return [self._gw_out(r) for r in rows], after, due

    # ---- comparison with gateways ----
    # Either receiver may report a transmission first, so both insertions look for the other side.
    # Only a difference in payload, SF or time tells repeats apart; frequency just breaks ties.

    def _match_packet(self, pid, p, status):
        t = (p["time"] - MATCH_WINDOW, p["time"] + MATCH_WINDOW)
        sql = "SELECT id, gateway_id, freq, time, payload FROM gateway_packets WHERE packet_id IS NULL AND sf=? AND time BETWEEN ? AND ?"
        rows = self.db.execute(sql + (" AND payload=?" if status == "ok" else ""), (p["sf"], *t) + ((p["payload"],) if status == "ok" else ())).fetchall()
        if status != "ok":
            rows = [r for r in rows if similar(r["payload"], p["payload"])]
        done = set()
        for r in sorted(rows, key=lambda r: (r["freq"] != p["freq"], abs(r["time"] - p["time"]))):
            if r["gateway_id"] not in done:
                done.add(r["gateway_id"])
                self.db.execute("UPDATE gateway_packets SET packet_id=?, match=? WHERE id=?", (pid, "exact" if status == "ok" else "damaged", r["id"]))
                for x in self.listeners:
                    if x.gateway == "missed" and x.held.pop(r["id"], None) is None:
                        x.linked.add(r["id"])

    def add_gateway(self, u):
        """Store one gateway uplink (see gateways.py) and link it to the sniffer's copy if there is one."""
        raw = bytes.fromhex(u["payload"])
        air = lora_airtime(len(raw), u["sf"], u["bw"])
        t = u["received_at"] - air  # estimated start; includes the gateway's network delay
        info = lorawan.parse(raw)
        with self.lock, self.db:
            gid = self.db.execute(
                "INSERT INTO gateway_packets(time,received_at,source,gateway_id,freq,bw,sf,rssi,snr,airtime,payload,mtype,dev_eui,dev_addr,detail)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (t, u["received_at"], u["source"], u["gateway_id"], u["freq"], u["bw"], u["sf"], u["rssi"], u["snr"], air, u["payload"],
                 info.get("mtype"), info.get("dev_eui"), info.get("dev_addr"), json.dumps(info))).lastrowid
            base = ("SELECT id, freq, time, payload FROM packets WHERE inverted=0 AND time BETWEEN ? AND ? AND sf=? AND status=?%s"
                    " AND id NOT IN (SELECT packet_id FROM gateway_packets WHERE packet_id IS NOT NULL AND gateway_id=?)")
            win = (t - MATCH_WINDOW, t + MATCH_WINDOW, u["sf"])
            rows, kind = self.db.execute(base % " AND payload=?", win + ("ok", u["payload"], u["gateway_id"])).fetchall(), "exact"
            if not rows:
                rows, kind = self.db.execute(base % "", win + ("crc_error", u["gateway_id"])).fetchall(), "damaged"
                rows = [r for r in rows if similar(r["payload"], u["payload"])]
            if rows:
                r = min(rows, key=lambda r: (r["freq"] != u["freq"], abs(r["time"] - t)))
                self.db.execute("UPDATE gateway_packets SET packet_id=?, match=? WHERE id=?", (r["id"], kind, gid))
                self._changed(r["id"], gateway_report=True)
            for x in self.listeners:
                if x.gateway == "all" or (x.gateway and not rows):
                    x.held[gid] = time.monotonic() + x.hold
                    x.ready.set()
        return gid

    def cover(self, source, start, end):
        """Record that a receiver has been listening from start to end."""
        with self.lock, self.db:
            self.db.execute("INSERT INTO coverage VALUES(?,?,?) ON CONFLICT DO UPDATE SET end=excluded.end", (source, start, end))

    def gateway_packets(self, f, limit=100, ascending=False):
        f = dict(f)
        matched = f.pop("matched", None)
        w, a = self._where(f)
        if matched is not None:
            w += (" AND " if w else " WHERE ") + "packet_id IS %s NULL" % ("NOT" if matched else "")
        with self.lock:
            rows = self.db.execute("SELECT * FROM gateway_packets%s ORDER BY id %s LIMIT ?" % (w, "ASC" if ascending else "DESC"), a + [limit]).fetchall()
        return [self._gw_out(r) for r in rows]

    @staticmethod
    def _gw_out(r):
        d = dict(r)
        d["lorawan"] = json.loads(d.pop("detail"))
        return {k: v for k, v in d.items() if v is not None}

    def compare(self, f, limit=100):
        """Who heard what, counting only the time when both the sniffer and the gateway feed were listening."""
        w, a = self._where(f)
        w = w[7:] or "1"
        # Margins: a transmission near the edge of a session may have been cut off, or still be in flight.
        cov = " AND EXISTS(SELECT 1 FROM coverage c WHERE c.source%s AND {t} BETWEEN c.start + 1 AND c.end - 8)"
        both = cov % "='sniffer'" + cov % "<>'sniffer'"
        with self.lock:
            gw = self.db.execute("SELECT time, freq, sf, rssi, snr, dev_eui, dev_addr, gateway_id, match FROM gateway_packets WHERE " + w +
                                 both.replace("{t}", "gateway_packets.time"), a).fetchall()
            sn = self.db.execute("SELECT time, freq, sf, snr, dev_eui, dev_addr FROM packets WHERE " + w + both.replace("{t}", "packets.time") +
                                 " AND status='ok' AND inverted=0 AND NOT EXISTS(SELECT 1 FROM gateway_packets g WHERE g.packet_id=packets.id)", a).fetchall()
            iv = [self.db.execute("SELECT start, end FROM coverage WHERE source%s'sniffer'" % op).fetchall() for op in ("=", "<>")]
        groups = {k: {} for k in ("total", "sf", "freq", "rssi", "device")}

        def count(r, what, rssi=None):
            keys = {"total": "", "sf": r["sf"], "freq": r["freq"], "device": r["dev_eui"] or r["dev_addr"] or "unknown"}
            if rssi is not None:
                keys["rssi"] = int(rssi // 5 * 5)
            for g, k in keys.items():
                groups[g].setdefault(k, {"both": 0, "damaged": 0, "gateway_only": 0, "sniffer_only": 0})[what] += 1

        for r in gw:
            count(r, {"exact": "both", "damaged": "damaged"}.get(r["match"], "gateway_only"), r["rssi"])
        for r in sn:
            count(r, "sniffer_only")

        def share(c):
            n, m = c["both"] + c["damaged"] + c["gateway_only"], c["both"] + c["sniffer_only"]
            c["sniffer_caught"] = round(c["both"] / n, 3) if n else None  # of the gateway's packets
            c["gateway_caught"] = round(c["both"] / m, 3) if m else None  # of the sniffer's packets
            return c

        table = lambda g, name: [{name: k, **share(v)} for k, v in sorted(groups[g].items())]
        lo, hi = f.get("since") or 0, f.get("until") or float("inf")
        listening = sum(max(0, min(a1, b1, hi) - max(a0, b0, lo)) for a0, a1 in iv[0] for b0, b1 in iv[1])
        dev = sorted(table("device", "device"), key=lambda d: -(d["both"] + d["damaged"] + d["gateway_only"] + d["sniffer_only"]))
        zero = {"both": 0, "damaged": 0, "gateway_only": 0, "sniffer_only": 0}
        return {"both_listening_seconds": round(listening), "total": share(groups["total"].get("", zero)), "by_sf": table("sf", "sf"),
                "by_freq": table("freq", "freq"), "by_gateway_rssi": table("rssi", "rssi_from"), "by_device": dev[:limit]}

    def _attach(self, packets):
        """Add the gateways' view to sniffer packets."""
        ids = {p["id"]: p for p in packets}
        marks = ",".join("?" * len(ids))
        with self.lock:
            rows = self.db.execute("SELECT * FROM gateway_packets WHERE packet_id IN (%s)" % marks, list(ids)).fetchall()
        for r in rows:
            p = ids[r["packet_id"]]
            g = {k: r[k] for k in ("id", "source", "gateway_id", "rssi", "snr", "received_at", "match")}
            g["delay"] = round(r["received_at"] - p["time"] - r["airtime"], 3)
            if r["match"] == "damaged":
                g["payload"] = r["payload"]  # the intact version
            p.setdefault("gateways", []).append(g)
        return packets

    def _add_signal(self, pid, s):
        old = self.db.execute("SELECT file, kept FROM signals WHERE packet_id=?", (pid,)).fetchone()
        if old:
            self.drop_signal(old["file"])
        self.db.execute("INSERT OR REPLACE INTO signals VALUES(?,?,?,?,?,?,?)",
                        (pid, s["file"], s["start"], s["rate"], s["samples"], s["scale"], old["kept"] if old else 0))

    def keep(self, pid, kept):
        """Exempt a packet and its signal from retention (or undo). False if it has no signal."""
        with self.lock, self.db:
            found = self.db.execute("UPDATE signals SET kept=? WHERE packet_id=?", (int(kept), pid)).rowcount > 0
            if found:
                self._changed(pid)
            return found

    def kept_signals(self):
        with self.lock:
            return {r[0] for r in self.db.execute("SELECT file FROM signals WHERE kept")}

    def forget_signals(self, files):
        with self.lock, self.db:
            self.db.executemany("DELETE FROM signals WHERE file=? AND NOT kept", [(f,) for f in files])

    def purge(self, now=None):
        now = now or time.time()
        with self.lock, self.db:
            n = self.db.execute("DELETE FROM packets WHERE time < ?" + KEEP, (now - self.retain,)).rowcount
            n += self.db.execute("DELETE FROM packets WHERE id <= (SELECT max(id) FROM packets) - ?" + KEEP, (self.max_packets,)).rowcount
            self.db.execute("DELETE FROM gateway_packets WHERE time < ?", (now - self.retain,))
            self.db.execute("DELETE FROM gateway_packets WHERE id <= (SELECT max(id) FROM gateway_packets) - ?", (self.max_packets,))
            self.db.execute("DELETE FROM coverage WHERE end < ?", (now - self.retain,))
        with self.lock:
            self.db.execute("PRAGMA incremental_vacuum(2000)").fetchall()
        return n

    @staticmethod
    def _out(r):
        d = dict(r)
        for b in BOOLS:
            d[b] = bool(d[b])
        d["sync"] = "0x%02x" % d["sync"]
        d["direction"] = "down" if d.pop("inverted") else "up"
        d["lorawan"] = json.loads(d.pop("detail") or "{}") or None
        for k in ("mtype", "dev_eui", "dev_addr"):
            if d[k] is None:
                del d[k]
        sig = {k[2:]: d.pop(k) for k in ("s_start", "s_rate", "s_samples", "s_scale", "s_kept")}
        if sig["start"] is not None:
            sig["kept"] = bool(sig["kept"])
            d["signal"] = sig
        return d

    @staticmethod
    def _where(f):
        w, a = [], []
        for key, sql in (("since", "time>=?"), ("until", "time<?"), ("mtype", "mtype=?"), ("dev_eui", "dev_eui=?"),
                         ("dev_addr", "dev_addr=?"), ("sf", "sf=?"), ("freq", "freq=?"), ("status", "status=?"),
                         ("inverted", "inverted=?"), ("min_snr", "snr>=?"), ("after_id", "id>?"), ("before_id", "id<?")):
            if f.get(key) is not None:
                w.append(sql)
                a.append(f[key])
        return (" WHERE " + " AND ".join(w) if w else ""), a

    def query(self, f, limit=100, ascending=False):
        w, a = self._where(f)
        with self.lock:
            rows = self.db.execute(SELECT + "%s ORDER BY id %s LIMIT ?" % (w, "ASC" if ascending else "DESC"),
                                   a + [limit]).fetchall()
        return self._attach([self._out(r) for r in rows])

    def get(self, pid):
        with self.lock:
            r = self.db.execute(SELECT + " WHERE id=?", (pid,)).fetchone()
        return self._attach([self._out(r)])[0] if r else None

    def signal(self, pid):
        with self.lock:
            r = self.db.execute("SELECT s.*, p.freq FROM signals s JOIN packets p ON p.id = s.packet_id WHERE packet_id=?", (pid,)).fetchone()
        return dict(r) if r else None

    def devices(self, f, limit=100):
        """Per-device activity, busiest first. Join traffic is keyed by DevEUI, data by DevAddr."""
        w, a = self._where(f)
        w = (w + " AND " if w else " WHERE ") + "coalesce(dev_eui,dev_addr) IS NOT NULL"
        with self.lock:
            rows = self.db.execute(
                "SELECT dev_eui, dev_addr, count(*) packets, sum(mtype='join_request') join_requests, min(time) first_seen,"
                " max(time) last_seen, sum(airtime) airtime, avg(snr) avg_snr, max(rssi_dbfs) max_rssi_dbfs,"
                " group_concat(DISTINCT sf) sfs, group_concat(DISTINCT freq) freqs FROM packets" + w +
                " GROUP BY dev_eui, dev_addr ORDER BY packets DESC LIMIT ?", a + [limit]).fetchall()
        out = []
        for r in rows:
            d = {k: v for k, v in dict(r).items() if v is not None}
            span = d["last_seen"] - d["first_seen"]
            d["per_minute"] = round((d["packets"] - 1) / span * 60, 2) if span > 0 else None
            d["airtime"] = round(d["airtime"], 3)
            d["avg_snr"] = round(d["avg_snr"], 1)
            for k in ("sfs", "freqs"):
                d[k] = sorted(int(x) for x in d[k].split(","))
            out.append(d)
        return out

    def stats(self, f):
        w, a = self._where(f)
        with self.lock:
            q = lambda s: self.db.execute(s, a).fetchall()
            tot = q("SELECT count(*) n, min(time) first, max(time) last, sum(airtime) airtime FROM packets" + w)[0]
            group = lambda c: {str(r[0]): r[1] for r in q("SELECT %s, count(*) FROM packets%s GROUP BY 1 ORDER BY 1" % (c, w))}
            return {"packets": tot["n"], "first": tot["first"], "last": tot["last"], "airtime": round(tot["airtime"] or 0, 3),
                    "by_status": group("status"), "by_mtype": group("coalesce(mtype,'unparsed')"), "by_sf": group("sf"),
                    "by_freq": group("freq"), "by_direction": group("CASE inverted WHEN 1 THEN 'down' ELSE 'up' END")}
