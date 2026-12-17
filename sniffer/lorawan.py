"""LoRaWAN 1.0/1.1 frame parsing (MAC layer, no keys: FRMPayload stays encrypted)."""

MTYPES = ["join_request", "join_accept", "unconfirmed_up", "unconfirmed_down",
          "confirmed_up", "confirmed_down", "rejoin_request", "proprietary"]


def _eui(b):
    return b[::-1].hex()


def parse(p):
    """Parse a PHYPayload. Returns a dict with at least 'mtype'; 'error' if malformed."""
    if not p:
        return {"mtype": "invalid", "error": "empty"}
    kind, major = p[0] >> 5, p[0] & 3
    out = {"mtype": MTYPES[kind]}
    if kind == 7:
        return out
    if major != 0 or p[0] & 0x1C:
        return {"mtype": "invalid", "error": "unsupported MHDR 0x%02x" % p[0]}
    if len(p) < 5:
        return {"mtype": "invalid", "error": "too short"}
    out["mic"] = p[-4:].hex()
    body = p[1:-4]
    if kind == 0:
        if len(p) != 23:
            return {"mtype": "invalid", "error": "join request of %d bytes" % len(p)}
        out.update(join_eui=_eui(body[0:8]), dev_eui=_eui(body[8:16]),
                   dev_nonce=int.from_bytes(body[16:18], "little"))
    elif kind == 1:
        if len(p) not in (17, 33):
            return {"mtype": "invalid", "error": "join accept of %d bytes" % len(p)}
        out.pop("mic")  # encrypted along with the rest
        out["encrypted"] = p[1:].hex()
    elif kind == 6:
        t = body[0] if body else -1
        if t in (0, 2) and len(p) == 19:
            out.update(rejoin_type=t, net_id=_eui(body[1:4]), dev_eui=_eui(body[4:12]),
                       rj_count=int.from_bytes(body[12:14], "little"))
        elif t == 1 and len(p) == 24:
            out.update(rejoin_type=t, join_eui=_eui(body[1:9]), dev_eui=_eui(body[9:17]),
                       rj_count=int.from_bytes(body[17:19], "little"))
        else:
            return {"mtype": "invalid", "error": "malformed rejoin request"}
    else:
        if len(body) < 7:
            return {"mtype": "invalid", "error": "data frame too short"}
        ctrl, up = body[4], kind in (2, 4)
        n = ctrl & 15
        if len(body) < 7 + n:
            return {"mtype": "invalid", "error": "truncated FOpts"}
        out.update(dev_addr=_eui(body[0:4]), fcnt=int.from_bytes(body[5:7], "little"),
                   adr=bool(ctrl & 0x80), ack=bool(ctrl & 0x20))
        out["adr_ack_req" if up else "fpending"] = bool(ctrl & (0x40 if up else 0x10))
        if n:
            out["fopts"] = body[7:7 + n].hex()
        rest = body[7 + n:]
        if rest:
            out["fport"] = rest[0]
            out["frm_payload"] = rest[1:].hex()
    return out
