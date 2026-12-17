"""Sensitivity sweep: share of join requests decoded with valid CRC, by SF and SNR."""
import sys

from tests.lora_mod import CHANNELS, Scene, airtime, join_request

LIMIT = {7: -7.5, 8: -10, 9: -12.5, 10: -15, 11: -17.5, 12: -20}  # Semtech demodulator floor

if __name__ == "__main__":
    per = int(sys.argv[1]) if len(sys.argv) > 1 else 40
    offs = [-2, -1, 0, 1, 2, 4]
    print("decoded % at (SNR - datasheet limit):", "  ".join("%+d dB" % o for o in offs), " junk")
    for sf, lim in LIMIT.items():
        row, junk = [], 0
        for o in offs:
            slot = airtime(23, sf) + 0.05
            s = Scene(slot * (per / 8 + 0.5), seed=sf * 100 + o)
            sent = set()
            for i in range(per):
                p = join_request(s.rng, nonce=i)
                sent.add(p.hex())
                s.add(0.02 + (i // 8) * slot + s.rng.random() * 0.02, CHANNELS[i % 8], lim + o, p, sf, ppm=s.rng.uniform(-20, 20))
            got = s.run()
            ok = {g["payload"] for g in got if g["crc_ok"]}
            junk += len(ok - sent)
            row.append(100 * len(ok & sent) / per)
        print("SF%-2d (%6.1f dB)                     " % (sf, lim), "  ".join("%4.0f " % r for r in row), "%4d" % junk, flush=True)
