# Web interface: design notes

The web interface in [`webui/`](../webui/README.md) shows the sniffer's waterfall and packets live in a browser. These
notes say how it is built and why. How to run it, case by case and with diagrams, is in the
[README](../README.md#use-cases); the sniffer is described in [ARCHITECTURE.md](ARCHITECTURE.md).

**What exists:**

- **The bridge** (`webui/server.py`): one process beside the sniffer that serves a monitor page on a local port.
- **An optional relay and hub** (`webui/uplink.py`), for viewers who cannot reach the sniffer's machine: the bridge sends
  what it shows to a second copy of itself on an outside server.
- **Tests** in `tests/test_webui.py`, `tests/test_uplink.py` and `tests/test_show_all.py`. They need no radio.

**What was checked:** the relay and hub ran together on one machine against a live sniffer, which is where the figures
below come from. They also run across the internet at one installation, behind the proxies that the hub needs; no
delays were measured there.

The sniffer does not change for any of this.

## What it is for

People send LoRa packets from their own devices and watch the band live. Each wants to see the trace of a packet as soon
as it is sent, then its decoded details. Viewers may be far away and on unreliable connections.

## Principles

- A separate process stands between the sniffer and the viewers. Viewers never reach the sniffer's API.
- The sniffer is read once, whatever the number of viewers.
- No deliberate display delay. Data is shown as it arrives; what an interruption swallowed is filled in afterwards.
- Other people's devices are hidden by default: no DevEUI, JoinEUI, DevAddr or payload of a device outside the roster.
  The `--show-all` option switches this off for every viewer.
- **The relay and hub are optional.** Without their options the bridge runs in one process and connects to nothing but
  the sniffer.
- **When the hub is used, the sniffer's side opens the connection**, so nothing outside has to connect in.
- **Reducing, filtering and naming happen beside the sniffer** in every mode. The hub receives only what viewers may see.
- **The bridge has no login and does no TLS as a server.** Both belong to proxy software in front of it.

## Architecture

The bridge has a **source** (where its five minutes of rows and packets come from) and a **serving half** (the page and
its three requests). The modes differ only in the source, and in one optional outgoing connection.

**Default: one process, local.**

    sniffer ──local HTTP──▶ bridge ──HTTP, 127.0.0.1:8869──▶ browser
     :8868                  reduce, filter, name, keep 5 min, page

**Optional: relay and hub.**

    beside the sniffer                                              outside server                viewers
    sniffer ──local HTTP──▶ relay ══ one outgoing TLS connection ══▶ hub ──────HTTPS──────▶ each browser
     :8868                  the default bridge,    (ended by a TLS proxy that    keep 5 min,   (through an HTTPS
                            plus the uplink        requires a client certificate) page          proxy with a login)

| Mode | Source | Serves | Extra |
|---|---|---|---|
| Default | the sniffer | the page on `127.0.0.1:8869` | none |
| Relay | the sniffer | the page on `127.0.0.1:8869`, as in the default | sends its state to the hub |
| Hub | the relay | the page on a local port | listens for the relay on a second local port |

- **The relay is the default bridge with one more option.** It still serves the local page, which shows exactly what the
  hub is being sent.
- **One serving half for all modes.** The page and the browser protocol are the same, so a fault seen through the hub can
  be reproduced locally.
- **A lost or unreachable hub never disturbs the relay's own reading or its local page.**
- **Standard library only in every mode.**

### The bridge

| Part | What it does |
|---|---|
| Reading | `/waterfall?every=2`, `/packets/stream?since=300s`, `/health` every 2 s, `/waterfall/info`; each reconnects |
| Reducing | 512 bins and 10 rows per second, keeping the maximum |
| Filtering | `public_packet()` builds each packet from a list of allowed fields |
| Naming | a roster file (`--boards`, kept outside the repository) maps DevEUI and DevAddr to board names |
| Memory | the last 5 minutes of rows and packets |
| Serving | the page, `/stream` (live), `/history` (rows of a time range), `/chirps/{id}` (preamble of one packet) |

The browser gets one streaming HTTP response, not a WebSocket, so no library is needed on either side.

### The uplink

One connection, opened by the relay, encrypted, two-way.

- **Relay to hub:** the frames that `/stream` already produces: a 4-byte length, then either a 520-byte row (length 0) or a
  JSON event (state, or packets). Plus answers to preamble requests.
- **Hub to relay:** two messages only: the time of its newest row, once, and a preamble request by packet id.

The relay uses Python's `ssl` as a client only. It checks the hub's certificate and presents its own; its key and
certificate are files kept outside the repository.

Considered and not chosen:

- a TLS port served by the hub's own Python code: a server written here should not face the internet;
- SSH port forwarding;
- a WebSocket: needs a library on both sides;
- a chunked HTTP upload: one-way.

### What the hub needs in front of it

The hub listens on 127.0.0.1 only, on two ports. It trusts whatever reaches them, so it must never be exposed directly.

| For | In front | It must |
|---|---|---|
| The uplink (`--ingest`) | a proxy that ends TLS | require the relay's client certificate, and pass plain bytes on |
| The viewers (`--port`) | an HTTPS proxy with a login | not buffer responses, and not cut a response that sends something every 2 s |

- Limiting the uplink port to the relay's address in the firewall is a useful second barrier.
- The bridge sends `X-Accel-Buffering: no` with its stream, which some proxies understand.
- The page is served at fixed paths from the root, so the proxy has to route by host name, not by a path prefix.
- The proxy should remove the password before passing a request on. The hub's log shows the `X-Forwarded-For` and
  `X-Remote-User` headers if the proxy sets them.
- The hub keeps sending its state every 2 s even when it has lost the relay. The page gives up on a stream that is silent
  for 6.5 s.

Which software does this, and how it is configured, belongs to each installation and is not recorded here.

### Resume

The relay keeps its own 5 minutes, as the bridge does, and rebuilds them from the sniffer when it restarts (the sniffer
keeps 1 hour of waterfall and 7 days of packets). The hub says what it has on each connection:

1. The relay connects. The hub sends the time of its newest row.
2. The relay sends the rows after that time, oldest first and at most five minutes back, then continues live. The hub's
   rows are therefore always in order and without holes behind its newest one.
3. The relay sends all its packets of the last five minutes again; the hub replaces them by id.

Neither side queues without limit. The relay sends from the bridge's own bounded memory, like a browser's stream. If a
send blocks for 10 s it drops the connection and starts again from what the hub says it has. The hub drops a relay that
is silent for 6 s; the relay sends its state every 2 s.

| What fails | What happens |
|---|---|
| Uplink cut | the hub shows "source disconnected" (at once, or after 6 s of silence); the relay retries and fills the gap |
| Relay restarts | the same; it first rebuilds its 5 minutes from the sniffer |
| Hub restarts | its memory is lost; it reports "nothing", and the relay sends its 5 minutes again (1.6 MB) |
| Sniffer restarts | a hole in the waterfall; packet ids continue |

The relay waits longer after each failed attempt, up to 30 s, and starts again at 1 s after a connection that held.

Measured with relay and hub on one machine: a hub started empty had its five minutes within seconds, and a relay stopped
for 12 s left no hole after it came back.

### Preamble views

In the default and relay modes the bridge fetches a packet's preamble from the sniffer itself. The hub cannot, so it asks
the relay: browser → hub → relay → sniffer and back, with a cache of 32 entries on the hub. The relay answers only for
packets that it already marked as viewable, so the rule stays with the relay. One preamble is at most about 200 KB (SF12).

### Load on the hub

Estimates for 20 viewers, not measured: about 100 MB of memory (the Python process 40 to 60 MB, 5 minutes of rows 1.6 MB)
and about 1 Mbit/s of outgoing traffic. The hub does no signal processing, runs as one process and needs no database.
All viewers read the same bounded buffers, each at their own pace.

## Reading the sniffer

Both the bridge and [`examples/follow.py`](../examples/follow.py) do this. This section says what any reader needs.

`examples/follow.py` covers both connections, reconnection, resuming, and merging to the light waterfall. It was tested with
connections cut every few seconds, without losing or repeating anything. The bridge reads the default packet stream, where
gateway reports come attached to the sniffer's packets; `gateway=all` adds the packets that only the gateway heard.

| Need | Request |
|---|---|
| Live waterfall | `/waterfall`, resume with `since` |
| Frequency axis | `/waterfall/info` |
| Packets and gateway reports | `/packets/stream?gateway=all`, resume with `after_id` and `gateway_after_id` |
| Chirps of one packet, on click | `/packets/{id}/spectrogram` (kept 1 hour) |
| State of the receiver and of the gateway feed | `/health` |
| Keep a good example for later | `POST /packets/{id}/keep` (operator only) |

Things to get right:

- **The two streams are independent.** Join them by time: a packet covers `time` to `time + airtime`, and `freq` ± 62.5 kHz.
- **The trace comes before the packet.** At SF12 the trace is visible 1.3 s before anything is decoded. Place the label by the
  packet's own time, not its arrival.
- **Store packets by `id` and replace.** A packet can come again, for example with a corrected frequency.
- **Sniffer ids and gateway report ids are separate.** The reports arrive as `{"gateway_packet": {...}}`.
- **"Not yet reported" is not "not received".** Wait about 2 s before saying that the gateway did not hear a packet, and correct
  it if a report comes later. If `/health` shows the feed disconnected, say that instead.
- **Failed receptions are useful.** `crc_error` and `undecoded` packets, and traces without any packet, show collisions and
  weak signals.
- **Gateway report times** are typically 0.05 to 0.2 s late. If the sniffer has the packet, use the sniffer's time.

## To the viewers

One connection per viewer carries both streams (the `/stream` response):

- one row: float64 time, then 512 levels of one byte; 10 per second;
- JSON: packets reduced to chosen fields, and the state of the receiver every 2 s.

| Waterfall | Per viewer |
|---|---|
| As the sniffer sends it: 1024 bins, 20 rows/s | 165 kbit/s |
| Light: 512 bins, 10 rows/s (what the bridge sends) | 42 kbit/s, about 50 with overhead |
| Very light: 256 bins, 5 rows/s | 11 kbit/s, but up to 0.2 s of extra delay |

When merging, keep the maximum, or short packets disappear. Merging raises the noise floor slightly, so contrast should be
adjustable. Colours are applied in the browser.

For unreliable connections:

1. Keep the last 5 minutes in memory (1.6 MB). On reconnecting, the browser says what it has and gets the rest.
2. A viewer who falls behind skips to live and fills the gap later; otherwise the delay grows and a packet is no longer
   seen in time.
3. Show "reconnecting" rather than a frozen picture.
4. Draw rows at their own time, not in order of arrival, so gaps show and can be filled.
5. Do not trust the viewers' clocks; send the server's time.

## Delay from the packet to the trace on screen

| | |
|---|---|
| Sniffer | 0.07 s, measured |
| Merging two rows | up to 0.05 s |
| Relay to hub, in the optional mode | 0.01 to 0.03 s, not measured over a network |
| Network to the viewer | about 0.05 s, not measured |

Rows were 0.13 s old when they left the bridge, measured locally; a hub on the same machine added about 1 ms.

## Privacy and security

- Build messages from a list of allowed fields. Do not copy a packet and remove fields: whatever is forgotten would leak.
- `dev_eui`, `dev_addr`, `payload` and everything under `lorawan` identify devices. So does the join request inside a packet's
  signal, which can be decoded: the bridge does not offer `/packets/{id}/signal`, and offers preambles of roster packets only.
- Roster boards get names ("Board 7"); everything else is anonymous traffic.
- **Roster boards are shown with their identifiers**: all viewers see their DevEUI, DevAddr and encrypted application
  bytes. Put only your own devices in the roster.
- **With `--show-all` none of the above holds**: every viewer sees the identifiers, frame bytes and preamble of every
  device, and through the relay they are also held by the hub. The fields are still chosen one by one in
  `public_packet()`; file names, gateway identifiers and the sniffer's API stay out.
- Never forward requests to the sniffer as they come. Offer a fixed set of functions: its API has no login, and accepts changes.
- **The hub is outside and less trusted.** It receives only what viewers may see, and can ask the relay for one thing
  only, a preamble. Nothing on the hub can open a connection towards the sniffer. If it were taken over, it could at
  worst fetch preambles of packets that viewers may already open.
- **No code of this repository should listen on the internet.** The hub is reached through its two proxies only.

## Ideas, not built

- **Highlight "my packet"** for each viewer.
- **Replay**: play a stored hour as if it were live, in case the radio or network fails on the day.
- **Offline pack**: the page with a recorded example, downloaded in advance.
- **Gateway-only packets**: the bridge leaves them out today (`gateway=all` on the sniffer provides them).
- **Raw LoRa packets of roster boards**: the roster recognises LoRaWAN frames only, by DevEUI and DevAddr.

## Check on each installation

1. **Relay and hub across a real network**, with TLS and a client certificate in between. Check that a client without
   the certificate is refused.
2. **The viewers' stream behind the login proxy.** Measure the age of rows in a browser: a proxy that buffers makes them
   arrive in bursts.
3. **The hub's port from where the viewers are**, not only from the operator's own connection.
4. **The page in a browser**, after any change to `webui/static/`.
