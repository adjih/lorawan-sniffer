"""Optional feeds of packets received by real LoRaWAN gateways, for comparison with the sniffer.

A feed turns its source into calls of store.add_gateway(uplink), where uplink is:
  source, gateway_id, received_at (epoch s), freq (Hz), bw (Hz), sf, rssi (dBm), snr (dB), payload (hex PHYPayload)
and reports when it was listening with store.cover(). Another source (ChirpStack...) only needs that.
"""
import base64
import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime

log = logging.getLogger("sniffer")


def epoch(s):
    """RFC 3339 with up to nanoseconds -> epoch seconds."""
    main, _, frac = s.rstrip("Z").partition(".")
    return datetime.fromisoformat(main + "+00:00").timestamp() + float("0." + (frac or "0"))


class TtnFeed(threading.Thread):
    """Reads a gateway's traffic from The Things Stack event stream.

    This only observes. The stack's gateway MQTT interface is deliberately not used: it is meant for the
    gateway itself, and a second client there could interfere with the real one. Needs a gateway API key
    with the "view gateway traffic" right."""

    source = "ttn"
    QUIET = 150  # s without any event (status comes about every 30 s) before reconnecting

    def __init__(self, store, gateway_id, key_file, url="https://eu1.cloud.thethings.network"):
        super().__init__(daemon=True)
        self.store, self.gateway_id, self.key_file = store, gateway_id, key_file
        self.url = (url if "://" in url else "https://" + url).rstrip("/")
        self.stop = threading.Event()
        self.connected, self.last_event, self.error, self.received = False, None, None, 0

    def status(self):
        return {"source": self.source, "gateway_id": self.gateway_id, "connected": self.connected, "last_event": self.last_event,
                "received": self.received, "error": self.error}

    def run(self):
        delay = 1
        while not self.stop.is_set():
            started = time.monotonic()
            try:
                self._session()
                self.error = "stream closed by server"
            except urllib.error.HTTPError as e:
                self.error = "HTTP %d: %s" % (e.code, e.read(300).decode("utf8", "replace"))
                if e.code in (401, 403, 404):
                    delay = 300  # wrong key or gateway: retrying quickly is pointless
            except Exception as e:
                self.error = repr(e)
            self.connected = False
            if time.monotonic() - started > 60:
                delay = 1
            if not self.stop.is_set():
                log.warning("gateway feed %s: %s; retrying in %d s", self.gateway_id, self.error, delay)
                self.stop.wait(delay)
                delay = min(delay * 2, 300)

    def _session(self):
        with open(os.path.expanduser(self.key_file)) as f:
            key = f.read().strip()
        body = json.dumps({"identifiers": [{"gateway_ids": {"gateway_id": self.gateway_id}}]}).encode()
        req = urllib.request.Request(self.url + "/api/v3/events", data=body, headers={
            "Authorization": "Bearer " + key, "Content-Type": "application/json", "Accept": "text/event-stream",
            "User-Agent": "lorawan-sniffer"})
        with urllib.request.urlopen(req, timeout=self.QUIET) as r:
            began = None
            for line in r:
                if self.stop.is_set():
                    return
                line = line.strip().removeprefix(b"data:").strip()
                if not line.startswith(b"{"):
                    continue
                try:
                    m = json.loads(line)
                    if "error" in m:
                        raise ConnectionError(m["error"].get("message", "stream error"))
                    e = m.get("result", m)
                    if not self.connected:
                        self.connected, self.error, began = True, None, time.time()
                        log.info("gateway feed %s connected", self.gateway_id)
                    self.last_event = time.time()
                    if e.get("name") == "gs.up.receive":
                        up = self.uplink(e)
                        if up:
                            self.store.add_gateway(up)
                            self.received += 1
                    self.store.cover(self.source + ":" + self.gateway_id, began, self.last_event)
                except (ValueError, KeyError, TypeError, AttributeError) as x:
                    log.warning("gateway feed: cannot use event: %r", x)

    def uplink(self, event):
        m = event["data"]["message"]
        s = m["settings"]
        lora = s["data_rate"].get("lora")
        if not lora or m.get("crc_status") is False:
            return None  # FSK, or damaged
        # Zero values are omitted from the JSON.
        meta = next((x for x in m.get("rx_metadata", []) if x.get("gateway_ids", {}).get("gateway_id") == self.gateway_id), {})
        return {"source": self.source, "gateway_id": self.gateway_id, "received_at": epoch(m.get("received_at") or event["time"]),
                "freq": int(s["frequency"]), "bw": lora["bandwidth"], "sf": lora["spreading_factor"], "rssi": meta.get("rssi", 0),
                "snr": meta.get("snr", 0), "payload": base64.b64decode(m["raw_payload"]).hex()}
