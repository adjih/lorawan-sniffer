import unittest

from tests.lora_mod import CHANNELS, Scene, airtime, join_request


def ok(pkts):
    return [p["payload"] for p in pkts if p["crc_ok"]]


class Engine(unittest.TestCase):
    def test_all_sf_cr_lengths(self):
        s = Scene(9, seed=3)
        sent = []
        i = 0
        ends = [0.01] * 8
        for sf in range(7, 13):
            for cr in (1, 2, 3, 4):
                p = s.rng.bytes(int(s.rng.integers(5, 222 if sf < 10 else 40)))
                ch = min(range(8), key=lambda c: ends[c])
                s.add(ends[ch], CHANNELS[ch], 5, p, sf, cr=cr, ppm=s.rng.uniform(-25, 25))
                ends[ch] += airtime(len(p), sf, cr) + 0.03
                sent.append((p.hex(), sf, cr))
        self.assertLess(max(ends), 9)
        got = [(p["payload"], p["sf"], p["cr"]) for p in s.run() if p["crc_ok"]]
        self.assertCountEqual(got, sent)

    def test_downlink_without_crc(self):
        s = Scene(1.5, seed=4)
        p = b"\x60" + s.rng.bytes(16)
        s.add(0.1, CHANNELS[2], 0, p, 9, inverted=True, crc=False, ppm=3)
        got = s.run()
        self.assertEqual([(g["payload"], g["inverted"], g["has_crc"]) for g in got], [(p.hex(), True, False)])

    def test_private_sync_word_and_reported_fields(self):
        s = Scene(1, seed=5)
        p = join_request(s.rng)
        s.add(0.3, CHANNELS[5], 3, p, 8, sync=0x12, ppm=10)
        g, = s.run()
        self.assertEqual((g["payload"], g["sync"], g["freq"], g["sf"]), (p.hex(), 0x12, CHANNELS[5], 8))
        self.assertAlmostEqual(g["time"], 0.3, delta=0.001)
        self.assertAlmostEqual(g["snr"], 3, delta=1.5)
        self.assertAlmostEqual(g["cfo"], 8681, delta=100)
        self.assertAlmostEqual(g["airtime"], airtime(23, 8), delta=1e-4)

    def test_overlapping_spreading_factors_same_channel(self):
        s = Scene(3, seed=6)
        sent = []
        for sf in range(7, 13):
            p = join_request(s.rng)
            s.add(0.2 + 0.01 * sf, CHANNELS[3], -2, p, sf)
            sent.append(p.hex())
        self.assertCountEqual(ok(s.run()), sent)

    def test_collision_stronger_packet_survives(self):
        s = Scene(1, seed=7)
        weak, strong = join_request(s.rng), join_request(s.rng)
        s.add(0.2, CHANNELS[4], 5, weak, 7, ppm=-5)
        s.add(0.215, CHANNELS[4], 17, strong, 7, ppm=8)
        self.assertIn(strong.hex(), ok(s.run()))

    def test_join_flood_back_to_back(self):
        s = Scene(6, seed=8)
        eui, sent, t = s.rng.bytes(8), [], 0.02
        while t < 5.8:
            p = join_request(s.rng, eui, len(sent))
            s.add(t, CHANNELS[5 + len(sent) % 3], 8, p, 7, ppm=-12)
            sent.append(p.hex())
            t += airtime(23, 7) + 0.0005
        self.assertGreater(len(sent), 90)
        self.assertCountEqual(ok(s.run()), sent)

    def test_strong_signal_yields_no_junk(self):
        s = Scene(2, seed=9, noise=0.004)
        p = s.rng.bytes(200)
        s.add(0.2, CHANNELS[6], 50, p, 7)
        got = s.run()
        self.assertEqual({g["payload"] for g in got}, {p.hex()})

    def test_noise_only(self):
        self.assertEqual(Scene(30, seed=10).run(), [])


if __name__ == "__main__":
    unittest.main()
