"""기온 비교 (2026-12-06): ASOS hourly parsing and the graph's plot-area geometry."""

import datetime as dt
import unittest

import numpy as np

from render import config, tcomp

CFG = config.load()


class Tcomp(unittest.TestCase):
    def test_hour_rows(self):
        text = ("# YYMMDDHHMI STN WD WS GST GST GST PA PS PT PR TA TD\n"
                "202612061200 131 27 2.1 -9 -9 -9 1012.3 1020.1 3 -0.5 8.4 1.2\n"
                "202612061200 108 27 2.1 -9 -9 -9 1012.3 1020.1 3 -0.5 -99.0 1.2\n")
        self.assertEqual(tcomp._hour_rows(text), {131: 8.4})            # -99 = missing

    def test_graph_geom(self):
        steps = list(range(0, 246, 6))
        a = np.array([[5 + 0.01 * m - 0.02 * s for s in steps] for m in range(51)])
        g = {}
        png = tcomp.graph(CFG, "AIFS ENS", dt.datetime(2026, 12, 6, 0), "Cheongju", steps, a,
                          [str(m) for m in range(51)], None, {"2026120609": 12.0}, g)
        self.assertTrue(len(png) > 1000)
        self.assertEqual(g["h"], 240)
        self.assertTrue(0 < g["x"][0] < g["x"][1] < 1 and 0 < g["y"][0][0] < g["y"][0][1] < 1)
        self.assertTrue(g["ylim"][0] < 0.2 and g["ylim"][1] > 12.0)    # forecast and observed both inside


if __name__ == "__main__":
    unittest.main()
