"""Offline tests for the click-a-point sounding files (render/sounding.py) and the map geometry for the app."""

import datetime as dt
import unittest

import numpy as np

from render import config, grib, pipeline, plot, site, sounding

CFG = config.load()


def fields():
    lat = np.arange(30.0, 42.01, 0.25)
    lon = np.arange(120.0, 135.01, 0.25)
    F = grib.Fields(lat, lon)
    shape = (len(lat), len(lon))
    full = lambda v: np.full(shape, v, np.float32)       # noqa: E731
    F.data.update({("2t", 0): full(280.0), ("2d", 0): full(275.0), ("10u", 0): full(3.0), ("10v", 0): full(-2.0),
                   ("sp", 0): full(101300.0)})
    for lev, t, gh in [(925, 275.0, 800.0), (850, 270.0, 1500.0), (700, 262.0, 3000.0), (500, 246.0, 5500.0),
                       (300, 229.0, 9000.0), (200, 226.0, 11700.0)]:
        F.data[("t", lev)], F.data[("gh", lev)] = full(t), full(gh)
        F.data[("u", lev)], F.data[("v", lev)] = full(10.0 + lev / 100), full(-1.0)
    F.data[("q", 925)], F.data[("q", 850)] = full(0.004), full(0.003)
    F.data[("q", 500)], F.data[("q", 300)], F.data[("q", 200)] = full(0.0005), full(0.00004), full(0.000005)
    F.data[("r", 700)] = full(40.0)
    return F


class Profiles(unittest.TestCase):
    def test_layout_and_enabled(self):
        names = sounding.layout(CFG)
        self.assertEqual(names[:5], ["t2", "td2", "u10", "v10", "sp"])
        self.assertEqual(len(names), 35)
        self.assertIn("td700", names)
        self.assertIn("td200", names)                       # dew point up to 200 hPa (q downloaded at 500/300/200)
        self.assertTrue(sounding.enabled(config.for_model(CFG, "ifs")))
        self.assertTrue(sounding.enabled(config.for_model(CFG, "aifs")))
        self.assertFalse(sounding.enabled(config.for_model(CFG, "kimr")))

    def test_dewpoint(self):
        # q = 8 g/kg at 850 hPa -> e = 10.9 hPa -> dew point about 8 C
        td = sounding.dewpoint_k(sounding.vapour_pressure_from_q(np.array([0.008]), 850.0))[0] - 273.15
        self.assertAlmostEqual(float(td), 8.0, delta=0.3)

    def test_roundtrip(self):
        cfg = config.for_model(CFG, "ifs")
        blob = sounding.build(cfg, fields())
        a = sounding.decode(blob)
        names = sounding.layout(cfg)
        self.assertEqual(a.shape, (35, 33, 37))               # 32-40 N, 123-132 E at 0.25 deg
        sc = sounding.SCALE

        def v(n):
            return a[names.index(n)][5, 5] / sc[sounding._kind(n)]
        self.assertAlmostEqual(v("t2"), 280.0, delta=0.02)
        self.assertAlmostEqual(v("sp"), 1013.0, delta=0.06)
        self.assertAlmostEqual(v("gh500"), 5500.0, delta=0.5)
        self.assertAlmostEqual(v("u850"), 18.5, delta=0.01)
        self.assertAlmostEqual(v("td925"), 272.7, delta=0.3)   # q = 4 g/kg at 925 hPa
        self.assertAlmostEqual(v("td500") - 273.15, -32.6, delta=0.6)   # q = 0.5 g/kg at 500 hPa
        self.assertLess(v("td200"), v("td300"))                 # drier aloft
        self.assertLess(v("td700"), 262.0)                    # dew point below the temperature
        self.assertLess(len(blob), 12000)                     # smooth fields compress well (real fields: ~40 KB, measured)

    def test_missing_fields(self):
        F = fields()
        del F.data[("q", 850)]
        a = sounding.decode(sounding.build(config.for_model(CFG, "ifs"), F))
        self.assertTrue((a[sounding.layout(CFG).index("td850")] == sounding.NODATA).all())

    def test_outside_data(self):
        F = fields()
        F2 = grib.Fields(np.array([50.0, 51.0]), np.array([10.0, 11.0]))
        F2.data = {k: v[:2, :2] for k, v in F.data.items()}
        self.assertIsNone(sounding.build(config.for_model(CFG, "ifs"), F2))


class AppGeometry(unittest.TestCase):
    def test_map_layout(self):
        g = plot.map_layout(CFG, "default")
        self.assertEqual((g["w"], g["h"]), (1056, 844))        # as the app's picture aspect ratio (measured)
        self.assertEqual(g["ax"], [56, 62, 900, 718])
        self.assertEqual(g["lcc"][:2], [126.0, 30.0])
        w = plot.map_layout(CFG, "wide")
        self.assertNotIn("lcc", w)
        self.assertEqual(w["extent"][:2], [100.0, 180.0])

    def test_manifest_and_run_entry(self):
        m = site.manifest(CFG, {})
        s = m["sounding"]
        self.assertEqual(s["box"], [123.0, 132.0, 32.0, 40.0])
        self.assertEqual(len(s["vars"]), 35)
        self.assertEqual(set(s["maps"]), {"default", "wide"})
        self.assertEqual(site.run_entry({"run": "2026121700", "steps": [0], "wpsh": None, "snd": 1})["snd"], 1)
        res = [{"step": 0, "images": 1, "bytes": 1, "wpsh": None, "snd": 100, "charts": []}]
        ifs = config.for_model(CFG, "ifs")
        self.assertEqual(pipeline.run_summary(ifs, dt.datetime(2026, 12, 17), res)["snd"], 1)
        res[0]["snd_in_bundle"] = True                       # 2026-12-21: sounding inside the step bundle
        self.assertEqual(pipeline.run_summary(ifs, dt.datetime(2026, 12, 17), res)["snd"], 2)
        self.assertEqual(site.run_entry({"run": "2026122100", "steps": [0], "wpsh": None, "snd": 2})["snd"], 2)


if __name__ == "__main__":
    unittest.main()
