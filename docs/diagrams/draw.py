#!/usr/bin/env python3
"""Draws the diagrams of the README's use cases. Standard library only.

    python3 docs/diagrams/draw.py        # writes the .svg files beside this script
"""
import html
import pathlib

SANS = "system-ui, -apple-system, 'Segoe UI', Helvetica, Arial, sans-serif"
MONO = "ui-monospace, SFMono-Regular, Menlo, Consolas, 'DejaVu Sans Mono', monospace"
INK, GREY = "#1f2328", "#57606a"
KINDS = {  # fill, border, name in the legend
    "sniffer": ("#ddf4ff", "#0969da", "sniffer"),
    "webui": ("#dafbe1", "#1a7f37", "web interface (webui/)"),
    "proxy": ("#fff8c5", "#9a6700", "your own proxy, not part of this repository"),
    "other": ("#ffffff", GREY, None),
}


class Box:
    def __init__(self, x, cy, w, lines):
        self.h = 30 + 16 * lines + 8
        self.left, self.right, self.top, self.bottom = x, x + w, cy - self.h / 2, cy + self.h / 2
        self.cx, self.cy = x + w / 2, cy


class Diagram:
    def __init__(self, title, width, height):
        self.title, self.width, self.height = title, width, height
        self.items, self.used = [], []

    def text(self, x, y, words, size=11, anchor="middle", fill=INK, bold=False, mono=False):
        self.items.append(
            f'<text x="{x:g}" y="{y:g}" font-size="{size}" text-anchor="{anchor}" fill="{fill}" '
            f'font-family="{MONO if mono else SANS}"{" font-weight=\"600\"" if bold else ""}>{html.escape(words)}</text>')

    def zone(self, x, y, w, h, label):
        self.items.append(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="12" fill="#f6f8fa" stroke="#8c959f" '
                          f'stroke-dasharray="6 4"/>')
        self.text(x + 14, y + 21, label, 12, "start", GREY, bold=True)

    def box(self, x, cy, w, kind, title, *lines):
        """A line that starts with $ is a command or an address, shown in a fixed-width font."""
        box = Box(x, cy, w, len(lines))
        fill, border, _ = KINDS[kind]
        if kind not in self.used:
            self.used.append(kind)
        self.items.append(f'<rect x="{x}" y="{box.top:g}" width="{w}" height="{box.h}" rx="8" fill="{fill}" '
                          f'stroke="{border}" stroke-width="1.5"/>')
        self.text(box.cx, box.top + 23, title, 14, bold=True)
        for n, line in enumerate(lines):
            mono = line.startswith("$")
            self.text(box.cx, box.top + 41 + 16 * n, line.lstrip("$"), 10.5 if mono else 11.5, fill=GREY, mono=mono)
        return box

    def arrow(self, x1, y1, x2, y2, *label, uplink=False, dashed=False, side="above"):
        colour, width, head = ("#cf222e", 2.5, "big") if uplink else (GREY, 1.5, "small")
        dash = ' stroke-dasharray="5 4"' if dashed else ""
        self.items.append(f'<line x1="{x1:g}" y1="{y1:g}" x2="{x2:g}" y2="{y2:g}" stroke="{colour}" '
                          f'stroke-width="{width}"{dash} marker-end="url(#{head})"/>')
        for n, words in enumerate(label):
            if side == "above":
                self.text((x1 + x2) / 2, min(y1, y2) - 7 - 13 * (len(label) - 1 - n), words, fill=colour if uplink else GREY)
            else:  # beside a vertical arrow, on its left
                self.text(x1 - 14, (y1 + y2) / 2 - 6.5 * (len(label) - 1) + 13 * n + 4, words, 11.5, "end",
                          colour if uplink else GREY, bold=uplink)

    def link(self, a, b, *label, **how):
        """From box a to box b, in a row."""
        if b.left >= a.right:
            self.arrow(a.right + 3, a.cy, b.left - 6, b.cy, *label, **how)
        else:
            self.arrow(a.left - 3, a.cy, b.right + 6, b.cy, *label, **how)

    def legend(self, y):
        x = 24
        for kind in ("sniffer", "webui", "proxy"):
            if kind in self.used:
                fill, border, name = KINDS[kind]
                self.items.append(f'<rect x="{x}" y="{y - 10}" width="14" height="12" rx="3" fill="{fill}" stroke="{border}"/>')
                self.text(x + 20, y, name, 11, "start", GREY)
                x += 34 + 6.2 * len(name)

    def save(self, name):
        head = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {self.width} {self.height}" width="{self.width}" '
                f'height="{self.height}" role="img" aria-label="{html.escape(self.title)}">\n'
                f'<title>{html.escape(self.title)}</title>\n<defs>\n'
                f'<marker id="small" viewBox="0 0 10 10" refX="7" refY="5" markerWidth="9" markerHeight="9" '
                f'markerUnits="userSpaceOnUse" orient="auto"><path d="M0,0 L10,5 L0,10 z" fill="{GREY}"/></marker>\n'
                f'<marker id="big" viewBox="0 0 10 10" refX="7" refY="5" markerWidth="13" markerHeight="13" '
                f'markerUnits="userSpaceOnUse" orient="auto"><path d="M0,0 L10,5 L0,10 z" fill="#cf222e"/></marker>\n</defs>\n'
                f'<rect x="0.5" y="0.5" width="{self.width - 1}" height="{self.height - 1}" rx="10" fill="#ffffff" '
                f'stroke="#d0d7de"/>\n')
        path = pathlib.Path(__file__).with_name(name)
        path.write_text(head + "\n".join(self.items) + "\n</svg>\n", encoding="utf-8")
        print(path.name)


def sniffer_alone():
    d = Diagram("Case 1: the sniffer alone, read by your own programs", 960, 300)
    d.zone(20, 20, 920, 150, "One machine")
    dongle = d.box(60, 105, 140, "other", "dongle", "RTL-SDR, USB")
    sniffer = d.box(390, 105, 190, "sniffer", "sniffer", "$python3 -m sniffer.server", "$API on 127.0.0.1:8868")
    programs = d.box(730, 105, 180, "other", "your programs", "$curl", "$examples/follow.py")
    d.link(dongle, sniffer, "8 channels, SF7 to SF12")
    d.link(sniffer, programs, "HTTP: JSON packets,", "waterfall, signals")
    gateway = d.box(390, 228, 190, "other", "a gateway's reports", "optional, from The Things Stack")
    d.arrow(sniffer.cx, gateway.top - 3, sniffer.cx, sniffer.bottom + 6, dashed=True)
    d.text(sniffer.cx + 14, 190, "--ttn-gateway", 10.5, "start", GREY, mono=True)
    d.legend(282)
    d.save("case1-sniffer.svg")


def local_page():
    d = Diagram("Case 2: a live page on the machine itself", 960, 215)
    d.zone(20, 20, 920, 150, "One machine")
    dongle = d.box(40, 105, 120, "other", "dongle", "RTL-SDR, USB")
    sniffer = d.box(225, 105, 160, "sniffer", "sniffer", "$127.0.0.1:8868")
    bridge = d.box(460, 105, 190, "webui", "bridge", "$python3 -m webui.server", "$page on 127.0.0.1:8869")
    browser = d.box(735, 105, 185, "other", "browser", "on this machine, or through", "an SSH port forward")
    d.link(dongle, sniffer)
    d.link(sniffer, bridge, "HTTP")
    d.link(bridge, browser, "HTTP")
    d.legend(197)
    d.save("case2-local-page.svg")


def local_network():
    d = Diagram("Case 3: viewers on your own network, through an HTTPS proxy with a login", 960, 215)
    d.zone(20, 20, 728, 150, "Machine with the dongle, reachable by the viewers")
    dongle = d.box(36, 105, 105, "other", "dongle", "RTL-SDR, USB")
    sniffer = d.box(191, 105, 145, "sniffer", "sniffer", "$127.0.0.1:8868")
    bridge = d.box(386, 105, 145, "webui", "bridge", "$127.0.0.1:8869")
    proxy = d.box(581, 105, 150, "proxy", "HTTPS proxy", "login, no buffering", "port 443")
    browsers = d.box(840, 105, 105, "other", "browsers", "your network")
    d.link(dongle, sniffer)
    d.link(sniffer, bridge, "HTTP")
    d.link(bridge, proxy, "HTTP")
    d.link(proxy, browsers, "HTTPS")
    d.legend(197)
    d.save("case3-local-network.svg")


def relay_and_hub():
    d = Diagram("Case 4: viewers anywhere, through a relay beside the sniffer and a hub on an outside server", 960, 425)
    d.zone(20, 20, 920, 150, "Machine with the dongle: nothing can connect in, it only connects out")
    dongle = d.box(60, 105, 120, "other", "dongle", "RTL-SDR, USB")
    sniffer = d.box(335, 105, 160, "sniffer", "sniffer", "$127.0.0.1:8868")
    relay = d.box(725, 105, 190, "webui", "relay", "the bridge with --uplink", "$local page on 127.0.0.1:8869")
    d.link(dongle, sniffer)
    d.link(sniffer, relay, "HTTP")
    d.zone(222, 240, 718, 150, "Outside server, with a public address")
    front = d.box(735, 325, 170, "proxy", "TLS proxy", "requires the relay's", "client certificate")
    hub = d.box(480, 325, 160, "webui", "hub", "$--ingest 8871", "$--port 8869")
    login = d.box(240, 325, 155, "proxy", "HTTPS proxy", "login, no buffering", "port 443")
    browsers = d.box(25, 325, 105, "other", "browsers", "anywhere")
    d.arrow(relay.cx, relay.bottom + 3, front.cx, front.top - 8, "one outgoing TLS connection,", "opened by the relay",
            uplink=True, side="left")
    d.link(front, hub, "plain TCP,", "127.0.0.1")
    d.link(hub, login, "HTTP,", "127.0.0.1")
    d.link(login, browsers, "HTTPS")
    d.legend(408)
    d.save("case4-relay-hub.svg")


def try_on_one_machine():
    d = Diagram("Trying the relay and the hub on one machine, without certificates or proxies", 960, 215)
    d.zone(20, 20, 920, 150, "One machine, for trying only")
    dongle = d.box(35, 105, 105, "other", "dongle", "RTL-SDR, USB")
    sniffer = d.box(190, 105, 140, "sniffer", "sniffer", "$127.0.0.1:8868")
    relay = d.box(390, 105, 180, "webui", "relay", "$--uplink 127.0.0.1:8871", "$page on 127.0.0.1:8869")
    hub = d.box(645, 105, 150, "webui", "hub", "$--ingest 8871", "$--port 8870")
    browser = d.box(850, 105, 80, "other", "browser")
    d.link(dongle, sniffer)
    d.link(sniffer, relay, "HTTP")
    d.link(relay, hub, "no TLS")
    d.link(hub, browser, "HTTP")
    d.legend(197)
    d.save("try-relay-hub.svg")


if __name__ == "__main__":
    for draw in (sniffer_alone, local_page, local_network, relay_and_hub, try_on_one_machine):
        draw()
