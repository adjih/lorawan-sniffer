# LoRa Lab monitor

Open [static/index.html](static/index.html) directly in a browser to explore simulated traffic offline. No build step or external assets are needed.

## Screenshots

[Live receiver](../docs/screenshots/lab-live.png) · [Compact history without a filter](../docs/screenshots/lab-compact.png) · [Mobile](../docs/screenshots/lab-mobile.png)

### Inspect a packet

![Sample board selected on the waterfall](../docs/screenshots/lab-demo.png)

Time advances to the right. Click a trace or packet row to pause and inspect it. **Locate** brings a selected packet into view. Drag or scroll over the waterfall, use the arrow keys, or drag the window on the five-minute overview. **Now** resumes following the stream. History expires after five minutes, even when paused.

### Follow one board

![Compact history and DevEUI filter on simulated data](../docs/screenshots/lab-filter.png)

Search by board, DevEUI or DevAddr. Filters apply to the list, packet outlines and overview. Simultaneous radio energy remains visible. **Compact history** gives 25%, 50% or 75% of the width to earlier matches. It keeps 350 ms of context on each side, combines adjacent windows and marks skipped time in seconds. The right side keeps a continuous time scale.

## Live receiver

From the repository root with the sniffer already running, use Python 3.10 or later.

```sh
python3 -m webui.server
```

Open [the monitor](http://127.0.0.1:8869/) or [sample mode](http://127.0.0.1:8869/?demo). Use an SSH port forward to reach a remote host. The server reads from `http://127.0.0.1:8868` by default. Use `--sniffer` to change the source.

Without a roster, live traffic is anonymous. To enable board filtering, save a private JSON file outside the repository and pass it with `--boards /path/to/boards.json`. Use only course identifiers. The following example is fictitious.

```json
[
  {"name":"Board 07", "dev_eui":"02000000ABCD0007", "dev_addr":"260B7C07"}
]
```

A join request carries a DevEUI. Data frames carry the session DevAddr. Supply both to associate them with one board, or just the identifier you know. Obtain the current address from TTN after joining. Restart this bridge and reload the page after roster changes. The sniffer cannot infer the mapping from the encrypted join accept. Never provide application keys. All viewers can see the configured board identifiers and encrypted application bytes of matching frames.

The bridge reads one shared waterfall and one packet stream with matched gateway updates. It keeps five minutes in memory and sends the newest samples first over a streaming HTTP response. The TTN column reflects reports matching SDR packets. Gateway-only reports are omitted. Only rostered frames have a preamble view. Unrelated devices have no identifiers or payloads in the public feed.

The listener is loopback-only and has no built-in authentication. For classroom access put an authenticated HTTPS proxy in front of **8869**, disable proxy stream buffering and keep the sniffer API private.

## Showing everything

By default only rostered boards have an identity, frame details and a preamble view. `--show-all` switches that filtering off:

```sh
python3 -m webui.server --show-all
```

Every device then appears under its own DevAddr or DevEUI unless the roster names it. Every packet shows its frame fields and its whole frame as bytes, and as text when it reads as text. Every packet with a recorded signal has a preamble view, damaged and undecoded ones included. LoRaWAN payloads stay encrypted as they are on the air.

**This shows other people's devices to every viewer.** With `--uplink` their identifiers also leave the machine and are held by the hub. The option is given to the bridge or the relay; the hub shows what it receives and refuses the option.

## Relay and hub (optional)

For viewers who cannot reach the bridge's machine. Without the options below nothing changes: the bridge runs as described above.

```
sniffer ──▶ relay ══ one outgoing TLS connection ══▶ TLS front ──▶ hub ◀── login proxy ◀── browsers
            (this bridge, with --uplink)             (requires the relay's certificate)   (--ingest)
```

On the receiver's side, the ordinary bridge with one more option. It still serves its local page.

```sh
python3 -m webui.server --boards /path/to/boards.json \
    --uplink hub.example.org:8443 --uplink-cert relay.crt --uplink-key relay.key
```

On the outside server, the hub. It reads no sniffer and holds no roster.

```sh
python3 -m webui.server --ingest 8871 --port 8869
```

The relay sends only what the page already shows: reduced radio rows, the public form of packets, and the receiver's state. It verifies the hub's certificate, against the system's authorities or `--uplink-ca`, and presents its own. After a cut it tries again, more and more slowly up to every 30 s, and sends what the hub is missing, up to five minutes. A lost hub never disturbs the relay's own reading or its local page.

The hub serves the same page from what it receives. While the relay is away it keeps serving its last five minutes and the page says that the receiver's site is disconnected. A preamble view is fetched through the relay, which answers only for rostered packets.

**The hub does no TLS and has no login.** Both its ports listen on 127.0.0.1 only, and it must stay behind two things:

- a TLS relay on the uplink port that **requires the relay's client certificate** and passes plain bytes to `--ingest`. Anything that reaches that local port is trusted as the relay;
- an HTTPS proxy with a login in front of `--port`, with response buffering off. The hub's log shows the `X-Forwarded-For` and `X-Remote-User` headers the proxy sets.

Certificates are only optional for an uplink to 127.0.0.1, which is meant for trying both modes on one machine.
