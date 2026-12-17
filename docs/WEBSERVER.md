# Web server: design brief

**Status: designed, not built.** This records what was decided, what is only suggested, and what is still open. The sniffer
already provides everything needed; it should not have to change. See [ARCHITECTURE.md](ARCHITECTURE.md) for how it works and
the [README](../README.md) for the API.

## Purpose

Online lectures. About 20 students in Tunisia, on unreliable WiFi, type shell commands on microcontroller boards with LoRa.
Each must see their packet on a live waterfall **immediately after pressing Enter**, then its decoded details.

## Decided

- A separate process between the sniffer and the students. Students never reach the sniffer's API.
- The sniffer is read once, whatever the number of students. The web server reduces, filters and distributes.
- No deliberate display delay. Data is shown as it arrives; what an interruption swallowed is filled in afterwards.
- Other people's devices are hidden: no DevEUI, JoinEUI, DevAddr or payloads of devices outside the course.
- HTTPS, with a login for the course.

## Data flow

    sniffer ──/waterfall──────────────────────▶ web server ──WebSocket──▶ each browser ──▶ canvas
            ──/packets/stream?gateway=all─────▶  merge rows and bins,
                                                 replace identities, keep 5 min

### From the sniffer

[`examples/follow.py`](../examples/follow.py) is a working input side: both connections, reconnection, resuming, and merging
to the light waterfall. It was tested with connections cut every few seconds, without losing or repeating anything.

| Need | Request |
|---|---|
| Live waterfall | `/waterfall`, resume with `since` |
| Frequency axis | `/waterfall/info` |
| Packets and gateway reports | `/packets/stream?gateway=all`, resume with `after_id` and `gateway_after_id` |
| Chirps of one packet, on click | `/packets/{id}/spectrogram` (kept 1 hour) |
| State of the receiver and of the TTN feed | `/health` |
| Keep a good example for later | `POST /packets/{id}/keep` (lecturer only) |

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

### To the students (suggested)

One WebSocket per student, carrying both streams:

- binary message: one row, float64 time then 512 levels of one byte; 10 per second;
- JSON message: packet or report, reduced to chosen fields.

| Waterfall | Per student |
|---|---|
| As the sniffer sends it: 1024 bins, 20 rows/s | 165 kbit/s |
| Light: 512 bins, 10 rows/s | 42 kbit/s, about 50 with overhead |
| Very light: 256 bins, 5 rows/s | 11 kbit/s, but up to 0.2 s of extra delay |

When merging, keep the maximum, or short packets disappear. Merging raises the noise floor slightly, so contrast should be
adjustable. Colours are applied in the browser.

For unreliable connections:

1. Keep the last 5 minutes in memory (1.6 MB). On reconnecting, the browser says what it has and gets the rest.
2. Each student has their own queue. If one falls more than about 1 s behind, skip to live and fill the gap later;
   otherwise the delay grows and they no longer see their packet in time.
3. Ping every few seconds, and show "reconnecting" rather than a frozen picture.
4. Draw rows at their own time, not in order of arrival, so gaps show and can be filled.
5. Do not trust the students' clocks; send the server's time with the ping.

### Expected delay from Enter to the trace

| | |
|---|---|
| Command to the board | about 0.05 s, not measured |
| Sniffer | 0.07 s, measured |
| Merging two rows | up to 0.05 s |
| Network to the student | about 0.05 s, not measured |
| **Total** | **0.2 to 0.3 s on a decent connection** |

## Privacy and security

- Build messages from a list of allowed fields. Do not copy a packet and remove fields: whatever is forgotten would leak.
- `dev_eui`, `dev_addr`, `payload` and everything under `lorawan` identify devices. So does the join request inside a packet's
  signal, which can be decoded: do not offer `/packets/{id}/signal`, and offer spectrograms of course packets only.
- Map the course's boards to names ("Board 7"); show others as anonymous traffic.
- Never forward requests to the sniffer as they come. Offer a fixed set of functions: its API has no login, and accepts changes.
- The flooding node (see ARCHITECTURE.md) is about 99 % of gateway-only reports. Hide it or show a counter.

## Suggested beyond the minimum

- **Mark Enter on the waterfall**, if commands pass through the web server.
- **Highlight "my packet"** for each student.
- **Replay**: play a stored hour as if it were live, in case the radio or network fails on the day.
- **Offline pack**: the page with a recorded example, downloaded before the lecture.

## Check first

1. **Does the dongle hear the students' boards?** Not tested. If not, nothing else helps until the antenna or boards move.
2. **What do the boards send?** 125 kHz LoRa on the eight channels is decoded. Anything else between 866.8 and 868.8 MHz only
   shows on the waterfall.
3. **Does the firmware enforce the 1 % duty cycle?** Then a second Enter may be delayed or refused, and look like a missed
   packet.
4. **Is the sniffer running on its own?** The systemd unit exists but is not installed.

## Open

- How students reach the boards, and whether that passes through this web server.
- Where the web server runs. On another machine, an SSH tunnel to port 8868 is enough.
- Whether students are in one room, sharing one WiFi, or each at home.
- Framework. Python's standard library has no WebSocket support; `aiohttp` was suggested.
- How students log in, and how boards are assigned to them.
