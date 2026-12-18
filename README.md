# LoRaWAN sniffer

Receive-only LoRaWAN monitor for an RTL-SDR dongle, with a live web page. It listens to the 8 usual EU868 uplink
channels (867.1-868.5 MHz, 125 kHz) at once, SF7-SF12, uplink and downlink polarity.

![The live page: waterfall and decoded packets](docs/screenshots/lab-live.png)

- `engine/` - C++ DSP (`lora-engine`): samples in, one JSON object per packet out
- `sniffer/` - Python server (standard library only): runs the engine, stores to SQLite, serves the API
- `webui/` - the live page, and its optional relay and hub (standard library only); see [its README](webui/README.md)
- `tests/` - independent LoRa modulator, engine, server and web interface tests, sensitivity bench
- `examples/follow.py` - follows everything live and resumes after interruptions; a starting point for clients

Further reading: [how the sniffer works and why](docs/ARCHITECTURE.md), [design of the web interface](docs/WEBSERVER.md).

## Setup

On the machine with the dongle: g++ with C++20, make, Python 3.10 or later, and the `rtl-sdr` package (for
`librtlsdr.so.2` and the device permissions; no `-dev` package). The kernel's TV driver `dvb_usb_rtl28xxu` must not claim
the dongle. If opening the device is refused although the package is installed, replug the dongle.

    make

Nothing else is needed to run it: no Python package, no web framework, no JavaScript build.

## Use cases

Pick the smallest one that reaches your viewers. Each case is the one before with one more piece.

| | You want | Runs | Who can watch |
|---|---|---|---|
| [1](#1-the-sniffer-alone) | packets and signals for your own programs | sniffer | programs on the machine |
| [2](#2-a-live-page-on-the-machine) | the live page, for yourself | sniffer + bridge | you, on the machine or through SSH |
| [3](#3-viewers-on-your-own-network) | the live page for people who can reach the machine | sniffer + bridge + your HTTPS proxy | your network |
| [4](#4-viewers-anywhere-relay-and-hub) | the live page for people anywhere, although nothing can connect to the machine | sniffer + relay, then hub + your two proxies on an outside server | anyone with a login |

In the diagrams, arrows show where the data goes.

### 1. The sniffer alone

![Case 1: dongle, sniffer, your programs](docs/diagrams/case1-sniffer.svg)

    python3 -m sniffer.server            # API on 127.0.0.1:8868, keeps 7 days in data/packets.db
    python3 -m sniffer.server --help     # gain, channels, retention, listen address...
    curl -N localhost:8868/packets/stream

Everything the sniffer knows is in its [API](#api). `lorawan-sniffer.service` is a ready-made systemd user unit (not
installed). With `--ttn-gateway` the sniffer also [compares itself with a gateway](#comparing-with-a-gateway-optional).

**The API has no authentication and accepts changes.** Keep it on 127.0.0.1; viewers get the page of the next cases instead.

### 2. A live page on the machine

![Case 2: the bridge serves a page on the same machine](docs/diagrams/case2-local-page.svg)

With the sniffer running:

    python3 -m webui.server              # page on http://127.0.0.1:8869/

The bridge reads the sniffer once, keeps the last five minutes, and serves the page. It listens on 127.0.0.1 only and has
no login. From another computer, forward the port: `ssh -L 8869:127.0.0.1:8869 you@machine`, then open
`http://127.0.0.1:8869/`. Add `?demo` to see sample traffic instead of the live band.

Two options decide what the page shows, in this case and the following ones:

| Option | Effect |
|---|---|
| none | all traffic is anonymous: traces and radio parameters, no identifiers, no frame content |
| `--boards boards.json` | your own devices get a name, their frame details and a preamble view; the rest stays anonymous |
| `--show-all` | every device is shown with its identifiers, frame bytes and preamble. **This shows other people's devices to every viewer** |

The roster file is described in [webui/README.md](webui/README.md).

### 3. Viewers on your own network

![Case 3: an HTTPS proxy with a login in front of the bridge](docs/diagrams/case3-local-network.svg)

The bridge stays as in case 2. In front of it you put an HTTPS proxy of your choice that asks for a login. It must

- not buffer responses: the page reads one long response that carries 10 waterfall rows per second;
- pass only port 8869, never the sniffer's 8868;
- serve the page from the root of a host name: the page uses fixed paths, so a path prefix does not work.

For example with [Caddy](https://caddyserver.com/), which can also obtain the certificate:

    monitor.example.org {
        basic_auth {
            viewer <output of: caddy hash-password>
        }
        reverse_proxy 127.0.0.1:8869 {
            flush_interval -1
        }
    }

(`basicauth` before Caddy 2.8.) This was tried with Caddy 2.6 over plain HTTP: requests without the login were refused,
and rows arrived every 0.1 s as without a proxy.

### 4. Viewers anywhere: relay and hub

For when the machine with the dongle cannot be reached from outside, as behind most firewalls. It needs a second
machine with a public address. That one needs only Python and the `webui/` directory: no dongle, no `make`.

![Case 4: relay beside the sniffer, hub on an outside server behind two proxies](docs/diagrams/case4-relay-hub.svg)

**Beside the sniffer**, the bridge of case 2 with one more option. It still serves its local page, which shows exactly
what is sent out:

    python3 -m webui.server --uplink hub.example.org:8443 --uplink-cert relay.crt --uplink-key relay.key

**On the outside server**, the hub. It reads no sniffer and takes no roster: it shows what the relay sends.

    python3 -m webui.server --ingest 8871 --port 8869

**The hub does no TLS and has no login. Both its ports listen on 127.0.0.1 and trust whatever reaches them.** Two
proxies of your choice stand in front, and nothing else may reach those ports:

| Proxy | Listens on | Passes to | It must |
|---|---|---|---|
| TLS proxy | a public port, 8443 here | `--ingest`, as plain TCP | **require a client certificate** signed by your own authority |
| HTTPS proxy | port 443 | `--port`, as HTTP | ask for a login, and not buffer responses (as in case 3) |

- **The TLS proxy** can be any that ends TLS for a plain TCP service and can demand a client certificate, such as
  HAProxy or stunnel (neither was tried here). Allowing only the relay's address on that port in the firewall is a useful second barrier.
- **The HTTPS proxy** is the one of case 3, on the outside server.
- **The relay checks the hub's certificate** against the system's authorities, or against `--uplink-ca` if you made it
  yourself. The name in `--uplink` must be a name in that certificate.

The relay's certificate comes from a small authority of your own, made once:

    openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 365 \
        -keyout uplink-ca.key -out uplink-ca.crt -subj "/CN=uplink authority"
    openssl req -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes \
        -keyout relay.key -out relay.csr -subj "/CN=relay"
    openssl x509 -req -in relay.csr -CA uplink-ca.crt -CAkey uplink-ca.key -CAcreateserial -out relay.crt -days 365

`uplink-ca.crt` goes to the TLS proxy as the authority it accepts. `relay.crt` and `relay.key` stay with the relay.
`uplink-ca.key` is needed again only to make another certificate: keep it off both machines.

What to expect:

- **What leaves the machine** is what the local page shows, nothing more: reduced waterfall rows, the packets as the
  options of case 2 present them, and the receiver's state. With `--show-all` that includes other people's identifiers.
- **After a cut** the relay retries, more and more slowly up to every 30 s, and sends what the hub is missing, up to
  five minutes. Meanwhile the hub keeps serving what it has and the page says that the receiver's site is disconnected.
- **A lost hub never disturbs** the sniffer, the relay's own reading or its local page.
- **Load on the outside server** is small: about 50 kbit/s per viewer and, as an estimate, 100 MB of memory for 20 viewers.

#### Trying case 4 on one machine

![The relay and the hub on one machine](docs/diagrams/try-relay-hub.svg)

An uplink to 127.0.0.1 needs no certificate, which is meant for trying both halves before setting up the proxies:

    python3 -m webui.server --ingest 8871 --port 8870        # hub: page on http://127.0.0.1:8870/
    python3 -m webui.server --uplink 127.0.0.1:8871          # relay: page on http://127.0.0.1:8869/

Both pages show the same thing. Stop the relay and the hub's page reports the disconnection; start it again and the gap
is filled.

### What was run

| Case | |
|---|---|
| 1 and 2 | run on live traffic |
| 3 | tried with the Caddy example above |
| 4 | runs across the internet at one installation; the one-machine trial was run as written |

The diagrams are drawn by `python3 docs/diagrams/draw.py`.

## API

    curl 'localhost:8868/'                                        # help, all filters
    curl 'localhost:8868/health'                                  # 503 when not receiving
    curl 'localhost:8868/packets?since=15m&mtype=join_request'
    curl -N 'localhost:8868/packets/stream'                       # live, one JSON packet per line
    curl -N 'localhost:8868/packets/stream?after_id=120'          # what came after packet 120, then live
    curl 'localhost:8868/packets?after_id=120&order=asc'          # the same, once, without waiting
    curl 'localhost:8868/devices?mtype=join_request&since=10m'    # who floods: busiest first
    curl 'localhost:8868/stats?since=1h'

**Packet stream**: each line is a packet as in `/packets`, sent as soon as it is decoded. It is sent again, with the
same `id`, when it changes: a gateway reports it too, a stronger copy turns up on another channel, or it is marked to
keep. So store packets by `id` and replace. Empty lines (every 5 s when idle) only show that the connection is alive.
All filters work except `until` and `before_id`. To resume, pass the last `id` as `after_id`; going back a few more ids
also picks up changes made to them while disconnected. At most 16 streams at a time; a client that stops reading for
30 s is disconnected.

With `gateway=1` the stream also has the packets that only the gateway heard (see "Comparing with a gateway"):

    curl -N 'localhost:8868/packets/stream?gateway=1'
    {"gateway_packet": {"id": 812, "time": ..., "sf": 9, "rssi": -115, ...}}

They are sent about 1 s after the report, in case the sniffer is still decoding its own copy. If that copy turns up even
later, the line is sent again with a `packet_id`: drop it, the packet itself is in the stream. These ids are separate from
packet ids; resume with `gateway_after_id`. Their `time` is estimated from the report and typically 0.05-0.2 s late.
`status` and `direction` cannot be combined with `gateway=1`, and `min_snr` then means the gateway's SNR for these lines.

With `gateway=all` the two receivers are kept apart: every sniffer packet and every gateway report is a line of its own,
sent at once. Whichever comes second says so by pointing to the first:

    {"id": 3050, ...}                                        the sniffer's copy, nothing from the gateway yet
    {"gateway_packet": {"id": 812, "packet_id": 3050, ...}}  the gateway's copy of packet 3050

or, if the report came first, `{"gateway_packet": {"id": 812, ...}}` and then `{"id": 3050, "gateway_packet_ids": [812], ...}`.
No reference means the other copy has not been seen so far; it may still come. When both are sent together, as when
catching up, both have the reference. Reports never cause a packet to be sent again in this mode, so resuming from exactly
the last `after_id` and `gateway_after_id` misses none.

**Packet fields**

| Field | Meaning |
|---|---|
| `id` | increasing, never reused |
| `time`, `airtime` | start of the preamble (epoch seconds, UTC) and duration (s) |
| `freq`, `bw`, `sf`, `cr` | channel (Hz), bandwidth (Hz), spreading factor, coding rate 4/(4+cr) |
| `status` | `ok`; `no_crc`: sent without one, normal for downlinks; `crc_error`: damaged; `undecoded`: header unreadable |
| `header_ok`, `has_crc`, `crc_ok` | the checks behind `status` |
| `snr` | dB, within the channel's 125 kHz |
| `rssi_dbfs` | level relative to the receiver's full scale, not dBm |
| `cfo` | frequency offset from the channel's centre (Hz), including the dongle's own error |
| `sync` | sync word; `0x34` for LoRaWAN, often `0x12` for private LoRa |
| `direction` | `up`, or `down` for a gateway's transmission (inverted polarity) |
| `payload` | the whole frame, hex |
| `mtype`, `dev_eui`, `dev_addr` | when the frame has them; not for damaged packets |
| `lorawan` | the parsed frame, or null |
| `signal` | the stored signal, while there is one |
| `gateways` | reports of the same packet: `rssi` (dBm), `snr`, `received_at`, `delay`, `match` |

## Signals and waterfall

Kept for 1 hour by default (`--signal-hours`), capped at 20 GB (`--signal-max-gb`), oldest deleted first.
Roughly 75 MB/h of waterfall plus 35 KB per SF7 packet. Packets themselves stay 7 days.

    curl 'localhost:8868/waterfall' -o live.bin                       # live, until you disconnect
    curl 'localhost:8868/waterfall?since=10m'                         # last 10 minutes, then live
    curl 'localhost:8868/waterfall?since=1h&until=0s&every=20'        # past hour, 1 row/s, then ends
    curl 'localhost:8868/packets/42/signal' -o p.ci8                  # the packet's own signal
    curl 'localhost:8868/packets/42/spectrogram?fft=64&step=32'       # zoom: chirps visible
    curl -X POST 'localhost:8868/packets/42/keep'                     # never expire (DELETE undoes it)

**Waterfall row**: 1032 bytes, 20 rows/s. Little-endian float64 start time (epoch seconds, same clock as
packet times), then 1024 uint8 levels, lowest frequency first. `dBFS = value / 2 - 127.5`. Each level is the
peak over the row, so short bursts stay visible. Bin k is centred on `freq_low_hz + k * bin_hz`; get both from
`/waterfall/info`. A viewer that reads too slowly loses rows: use the row times, do not count rows.

**Spectrograms** are bare uint8 rows (same scale); the size and axes are in the headers `X-Bins`, `X-Rows`,
`X-Row-Seconds`, `X-Start-Time`, `X-Freq-Low`, `X-Bin-Hz`.

**Packet signal**: interleaved int8 I/Q at 250 kHz, centred on the packet's channel, 8 ms margin either side;
multiply by `X-Scale` for full-scale units. Decode it again with
`./lora-engine --file p.ci8 --format ci8 --rate 250000 --center FREQ --channel FREQ`.

Overlaying packets: a packet covers `time` to `time + airtime` and `freq` +- 62.5 kHz. (For `undecoded`
packets the airtime only covers the part up to the header.)

Reading rows in a browser:

    const res = await fetch('/waterfall');
    const reader = res.body.getReader();
    let buf = new Uint8Array(0);
    for (;;) {
      const {done, value} = await reader.read();
      if (done) break;
      const b = new Uint8Array(buf.length + value.length); b.set(buf); b.set(value, buf.length); buf = b;
      while (buf.length >= 1032) {
        const time = new DataView(buf.buffer, buf.byteOffset).getFloat64(0, true);
        drawRow(time, buf.subarray(8, 1032));       // yours
        buf = buf.slice(1032);
      }
    }

A page served from elsewhere needs `--allow-origin http://that-host:port`.

## Comparing with a gateway (optional)

    python3 -m sniffer.server --ttn-gateway my-gateway-id               # key in ~/.ttn-gw-key

Reads the gateway's uplinks from The Things Stack event stream (read-only; needs a gateway API key with the
"view gateway traffic" right, and `--ttn-url` if the cluster is not eu1) and links each one to the sniffer's copy.

    curl 'localhost:8868/compare?since=1h'                            # who heard what
    curl 'localhost:8868/gateway/packets?matched=0&since=10m'         # what the sniffer missed
    curl 'localhost:8868/packets?since=10m'                           # packets heard by both have "gateways": [...]

- A match needs the same payload and SF within 5 s. `damaged` means the sniffer had a CRC error; the gateway's
  intact payload is then included.
- `/compare` only counts time when both sides were listening, so an outage is not reported as missed packets.
- `sniffer_caught` is the share of the gateway's packets that the sniffer decoded, `gateway_caught` the reverse.
- `delay` is the gateway-to-server network delay (s). Gateway `time` values include it.
- Uplinks only: the gateway's own downlinks are not imported.

Another source, such as ChirpStack, is a class like `TtnFeed` in `sniffer/gateways.py` that produces the same
small dictionary per uplink; matching, storage and API stay the same.

## Raw recording

`--raw-hours N` also records the complete 2 MHz signal: 14.4 GB per hour, whatever the traffic. `--raw-dir
/dev/shm/lorawan-raw` keeps it in RAM instead (lost on reboot). Old segments are dropped when the disk has less
than `--min-free-gb` left. Without the switch nothing is recorded, and earlier recordings are left alone.

    curl 'localhost:8868/raw?since=60s&until=30s' -o x.cu8            # at most 60 s; replay with --file
    curl 'localhost:8868/raw/spectrogram?since=12s&until=10s'         # at most 10 s

## Tests

    make test                                # needs numpy in .venv
    .venv/bin/python -m tests.bench 40       # decoded share vs SNR for each SF
    ./lora-engine --file capture.cu8         # replay an rtl_sdr recording (2 Msps, 867.8 MHz)

## Limits

- Application payloads are stored as sent, i.e. still encrypted (no keys are used); MICs are not checked.
- Not covered: 869.525 MHz (RX2 downlinks), 250 kHz LoRa, FSK, implicit-header frames.
- `rssi_dbfs` is relative to the receiver's full scale, not dBm.
- Very strong signals 2 MHz away can fold into the band and appear on the wrong channel.
