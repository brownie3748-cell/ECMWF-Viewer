"""그래프 tab KIM meteograms (2026-12-07): reply parsing, grid positions, deterministic graphs."""

import datetime as dt
import json
import pathlib
import tempfile
import unittest

from render import config, ens, kimgraph
from render import store as store_mod

CFG = config.load()

# Shape of a nph-kim_nc_xy_txt2 reply (measured M8 2026-12-07), shrunk to 3 x 2 points
XY = """# fname: x.nc, fsize: 1byte, level: 0
# name = t2m, unit = K, level =       0, i =      3, j =      2, map = S (lon1 = 124.0, lat1 = 32.9)
# j = 1
 2.80000e+02  2.81000e+02
 2.82000e+02
# j = 2
 2.90000e+02  -9.99000e+02  2.92000e+02
"""


class KimGraph(unittest.TestCase):
    def test_parse_xy(self):
        a = kimgraph.parse_xy(XY)
        self.assertEqual(a.shape, (2, 3))
        self.assertEqual(a[0, 2], 282.0)                    # first row = south
        self.assertTrue(a[1, 1] != a[1, 1])                 # -999: missing

    def test_kimg_box_and_value(self):
        pts = ens.graph_points(CFG)
        box = kimgraph.kimg_box(pts)
        p = next(x for x in pts if x["id"] == "cheongju")
        self.assertEqual(round(p["lon"] * 12 + 1), 1530)    # M8: X = 1530, Y = 1520 for 127.4 E, 36.6 N
        self.assertEqual(round((p["lat"] + 90) * 12 + 0.5), 1520)
        import numpy as np
        a = np.fromfunction(lambda j, i: i + 100 * j, (box[3] - box[1] + 1, box[2] - box[0] + 1))
        v = kimgraph.kimg_at(a, box, p["lat"], p["lon"])
        self.assertAlmostEqual(v, (p["lon"] * 12 + 1 - box[0]) + 100 * ((p["lat"] + 90) * 12 + 0.5 - box[1]), places=6)

    def test_kiml_grid(self):
        # KMA Lambert grid of the measured reply (1 km, 637 x 793, origin 124.59 / 664.62 km): cities inside
        for p in ens.graph_points(CFG):
            x, y = kimgraph.lcc_xy(p["lat"], p["lon"], 124.59275, 664.6191, 1.0)
            self.assertTrue(0 <= x < 637 and 0 <= y < 793, p["id"])
        x, y = kimgraph.lcc_xy(38.0, 126.0, 124.59275, 664.6191, 1.0)
        self.assertAlmostEqual(x, 124.59275, places=3)
        self.assertAlmostEqual(y, 664.6191, places=3)
        raw = json.dumps({"response": {"body": {"items": {"item": [{"xdim": "2", "ydim": "2", "x0": "1", "y0": "1",
                                                                     "gridKm": "1.0", "value": "1.0,2.0,3.0,-99.0"}]}}}})
        g = kimgraph.parse_kiml(raw.encode())
        self.assertEqual(g["a"][1, 0], 3.0)

    def test_render_det(self):
        run = dt.datetime(2026, 12, 7, 0)
        full = {"seoul": {s: {"z500": 5600 - s, "t850": -5.0, "t2m": 3.0 + s / 10, "t925": 273.0, "q850": 0.003,
                              "q925": 0.003, "tp": s / 6} for s in range(0, 49, 3)}}
        only_sfc = {"seoul": {s: {"t2m": 3.0, "tp": s / 3} for s in range(0, 49, 3)}}      # KIML: 2 m T and rain
        with tempfile.TemporaryDirectory() as t:
            r = ens.render_det(CFG, run, full, "KIM global 8km", "credit", None, pathlib.Path(t))
            self.assertEqual(sorted(r["charts"]), ["plume_seoul", "rain_seoul"])
            self.assertEqual(r["geom"]["plume_seoul"]["keys"], ["z500", "t850", "t2m"])
            r = ens.render_det(CFG, run, only_sfc, "KIM local", "credit", None, pathlib.Path(t))
            self.assertEqual(r["geom"]["plume_seoul"]["keys"], ["t2m"])
            self.assertEqual(r["geom"]["rain_seoul"]["keys"], ["pr6"])

    def test_graphs_from_map_run(self):
        """GDPS: the city values in the map run's meta.json become graphs, once."""
        mc = CFG["kimgraph"]["gdps"]
        self.assertTrue(kimgraph.from_maps(config.for_model(CFG, "gdps")))
        self.assertFalse(kimgraph.from_maps(config.for_model(CFG, "gfs")))
        row = {"z500": 5600.0, "t850": -5.0, "t925": 273.0, "q850": 0.003, "q925": 0.003, "t2m": 3.0, "tp": 1.0}
        with tempfile.TemporaryDirectory() as t:
            st = store_mod.open_store(CFG, f"local:{t}")
            man = {"models": [{"id": "gdps", "runs": [{"run": "2026122800"}]}]}
            st.put_bytes("index.json", json.dumps(man).encode(), "no-cache")
            meta = {"gs": {str(s): {"seoul": row} for s in range(0, 25, 3)}}
            st.put_bytes("gdps/2026122800/meta.json", json.dumps(meta).encode(), "no-cache")
            have = {"id": "gdps", "label": "GDPS", "runs": []}
            self.assertTrue(kimgraph._from_maps(CFG, st, "gdps", mc, have, {}, []))
            self.assertEqual(sorted(have["runs"][0]["charts"]), ["plume_seoul", "rain_seoul"])
            self.assertEqual(have["runs"][0]["end_step"], 24)
            self.assertFalse(kimgraph._from_maps(CFG, st, "gdps", mc, have, {}, []))


if __name__ == "__main__":
    unittest.main()
