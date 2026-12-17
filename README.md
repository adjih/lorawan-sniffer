# LoRaWAN sniffer

Receive-only LoRaWAN monitor for an RTL-SDR. Listens to the 8 usual EU868 uplink channels
(867.1-868.5 MHz, 125 kHz) at once, SF7-SF12, uplink and downlink polarity.

- `engine/` - C++ DSP (`lora-engine`): samples in, one JSON object per packet out
- `sniffer/` - Python server (standard library only): runs the engine, stores to SQLite, serves the API
- `tests/` - independent LoRa modulator, engine and server tests, sensitivity bench
- `examples/follow.py` - follows everything live and resumes after interruptions; a starting point for clients

Further reading: [how it works and why](docs/ARCHITECTURE.md), [brief for the planned web server](docs/WEBSERVER.md).

## Setup

Needs g++ with C++20, make, Python 3.10 or later, and the `rtl-sdr` package (for `librtlsdr.so.2` and the device permissions;
no `-dev` package). The kernel's TV driver `dvb_usb_rtl28xxu` must not claim the dongle. If opening the device is refused
although the package is installed, replug the dongle.

## Run

    make
    python3 -m sniffer.server            # API on 127.0.0.1:8868, keeps 7 days in data/packets.db
    python3 -m sniffer.server --help     # gain, channels, retention, listen address...

`lorawan-sniffer.service` is a ready-made systemd user unit (not installed; add `--ttn-gateway` to its command to compare with a
gateway). The API has no authentication.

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

    python3 -m sniffer.server --ttn-gateway iot-lab-saclay-gateway      # key in ~/.ttn-gw-key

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
