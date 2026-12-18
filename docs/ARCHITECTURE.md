# Architecture of the sniffer

How it works inside, and why. Usage and the API are in the [README](../README.md). The web interface on top of it
(`webui/`), and its optional relay and hub for viewers outside, are in [WEBSERVER.md](WEBSERVER.md).

## Overview

    RTL-SDR ─USB─▶ lora-engine (C++) ──stdout: one JSON object per line──▶ sniffer.server (Python) ──HTTP──▶ clients
                        │                                                      ▲        │
                        ├──pipe: waterfall rows────────────────────────────────┘        ├─ data/packets.db   (SQLite)
                        ├──files: data/signals/  one per packet                         └─ data/spectrum/    (waterfall)
                        └──files: data/raw/      only with --raw-hours
                                                            The Things Stack ──HTTPS events──▶ TtnFeed (optional)

Two processes. The engine does all signal processing and knows nothing about storage or LoRaWAN. The server starts it,
restarts it if needed, interprets the packets, stores them and answers requests. The server uses only Python's standard
library; numpy is needed for the tests alone.

## Engine (`engine/`)

The dongle delivers 2 million samples per second centred on 867.8 MHz, in blocks of 33 ms. Each block is shared by:

- **8 channel workers**, one thread per channel (867.1 to 868.5 MHz), each searching SF7-SF12 in both polarities (uplink
  and gateway downlink) at the same time;
- **the waterfall thread**: 1024-point FFTs with half overlap, keeping the peak per bin over 50 ms;
- **the raw recorder**, if enabled.

Reception never waits. If a channel worker falls about 4 s behind, samples are dropped, counted in `dropped`, and replaced
by silence, so that sample time stays correct. The waterfall loses rows before decoding loses samples.

In a channel (`channel.hpp`), a packet goes through these steps:

1. **Filter** the channel and reduce it to 250 kHz. The last 16 s stay in memory, so later steps can look back.
2. **Search** for a preamble: de-chirp each symbol, then add the power of 5 symbols per FFT bin. Each symbol is normalised
   and capped, so a short burst cannot trigger alone. The threshold is low on purpose; step 3 rejects false alarms.
3. **Synchronise**: find the start-of-frame delimiter, then measure frequency and timing error from up- and down-chirps.
   A quality gate requires at least 4 of 5 preamble symbols and 1 of 2 delimiter symbols at the expected place. Without it,
   the payload of strong packets is mistaken for new preambles.
4. **Header**: decode and check its checksum. If it is unreadable the packet is reported as `undecoded`.
5. **Payload**: decode with soft decisions, correcting clock drift, then check the CRC.
6. **Deliver**: write the packet's signal to a file and print the JSON line.

`phy.hpp` has the building blocks: FFT, chirps, Gray mapping, interleaving, Hamming code, whitening, header and CRC.

The engine also works offline: `--file` replays a recording, `--spectrogram` computes one (the server uses this for the
spectrogram endpoints).

### Time

One clock serves everything: the time of sample 0, plus the number of samples received. The time of sample 0 is
re-estimated with every USB block from the system clock, following the least delayed blocks. Packets, waterfall rows, signals
and raw recordings therefore line up with each other. The error against real time is expected to be milliseconds to tens of
milliseconds; it has not been measured against a reference.

## Server (`sniffer/`)

| File | Role |
|---|---|
| `server.py` | `Receiver` (runs and supervises the engine), HTTP API, command line |
| `store.py` | SQLite: packets, gateway packets, matching, statistics, retention, live notifications |
| `archive.py` | waterfall files and live viewers, packet signals, raw recordings, retention |
| `gateways.py` | `TtnFeed`: uplinks seen by a real gateway |
| `lorawan.py` | parses the LoRaWAN frame (no decryption) |

**Supervision.** The engine reports its status every 5 s. If it exits, or says nothing for 20 s, it is killed and restarted,
waiting 1 to 60 s between attempts. `/health` returns 503 meanwhile.

**HTTP.** One thread per connection. Live waterfall viewers and packet streams are limited to 16 each. Slow clients never
hold up reception: a waterfall viewer keeps at most 10 s of rows and then loses the oldest; a packet stream that cannot be
written to for 30 s is closed. There is no authentication or encryption, so it listens on 127.0.0.1.

**Database.** Tables `packets`, `signals` (file and scale of each packet's signal, and whether it is kept),
`gateway_packets` (linked by `packet_id`), and `coverage` (when each receiver was listening). Ids only ever increase, also
after old packets are deleted, so they can be used to resume.

**Duplicates.** A strong packet can leak into other channels. Copies with the same payload and SF within 20 ms are one
packet: the strongest is kept, under the id of the first.

**Retention**, checked every minute: packets 7 days and at most 2 million; signals and waterfall 1 hour and at most 20 GB;
raw recordings as configured. A packet marked "keep" never expires, nor does its signal.

### Matching with a gateway

A gateway report and a sniffer packet are the same transmission if SF and payload are equal and their times differ by less
than 5 s. A sniffer packet with a CRC error matches if at most 20 % of its bits differ. Either one may come first. Each
packet takes at most one report per gateway, preferring the same frequency and then the closest time.

The report's time is when the network server received it, minus the time on air. A slow connection between that server and
the sniffer therefore does no harm, but a gateway that reaches its server more than 5 s late is not matched. In practice the
delay was 0.05 to 0.3 s. A wider window would risk matching repeated transmissions wrongly. Reports sent while the feed is
disconnected are lost; `coverage` keeps `/compare` fair in that case.

The feed reads the stack's event stream. Its gateway MQTT interface is not used on purpose: it is meant for the gateway
itself, and a second client could interfere with the real one.

### Packet stream

Every change to a packet marks its id for each open stream. The stream then reads the current state from the database, so
several quick changes give one line, and stored and live packets come through the same path without a gap or repeat. New
packets and gateway reports are read under one lock, so a reference never arrives before the packet it points to.

## Measured

On this machine (24 threads), with this antenna:

| | |
|---|---|
| Engine load | about 1.3 cores |
| Waterfall row available | 0.07 s after it begins (0.05 s of which is the row itself) |
| SF7 packet available | 0.04 s after it ends |
| Sensitivity (`tests/bench.py`) | at the datasheet SNR limit: 85 % decoded at SF7, 98 to 100 % at SF8-SF12 |
| Compared with the TTN gateway | about 85 % of its packets decoded, leaving out the flooding node (below) |

Times on air for a 20-byte packet, which is how long after its start it can be decoded at the earliest: SF7 0.06 s,
SF10 0.37 s, SF12 1.32 s.

## Decisions

- **CPU, not GPU.** The load is small and a GPU would add a large dependency.
- **C++ engine as a separate process.** A crash or a hung USB device cannot take the server down.
- **SQLite and files.** Nothing to administer; the bulky data are plain files with the time in their name.
- **Spectrum and packet signals by default, raw recording as a switch.** An hour of raw signal is 14.4 GB.
- **The API stays general.** Anything specific to a user interface belongs in the web server.

## Where to change things

- Other channels or centre frequency: `--channel`, `--center`. Other bandwidths: `BW` in `main.cpp`, untested.
- Another gateway source, such as ChirpStack: a class like `TtnFeed` calling `store.add_gateway()` and `store.cover()`.
- A new packet field: engine `on_packet()`, then `COLS` and `SCHEMA` in `store.py`. Existing databases are not migrated.
- After any change to the engine: `make test`, which checks it against an independent modulator in `tests/lora_mod.py`.

## Things to know on site

- At the first site, an unknown node floods 868.1 MHz with SF9 join requests, about 2.7 per second, occupying the channel
  about half the time. The gateway hears it, this dongle does not. Packets sent at SF9 on that channel may be lost at the
  gateway.
- Being heard by the gateway does not mean being heard by the dongle. Test each node.
