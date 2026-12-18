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
