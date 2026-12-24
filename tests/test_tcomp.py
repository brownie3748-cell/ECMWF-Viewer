"""Observed 2 m T for the 앙상블 meteograms (2026-12-06): ASOS hourly parsing."""

import unittest

from render import config, tcomp

CFG = config.load()


class Tcomp(unittest.TestCase):
    def test_hour_rows(self):
        text = ("# YYMMDDHHMI STN WD WS GST GST GST PA PS PT PR TA TD\n"
                "202612061200 131 27 2.1 -9 -9 -9 1012.3 1020.1 3 -0.5 8.4 1.2\n"
                "202612061200 108 27 2.1 -9 -9 -9 1012.3 1020.1 3 -0.5 -99.0 1.2\n")
        self.assertEqual(tcomp._hour_rows(text), {131: 8.4})            # -99 = missing

    def test_hour_rain(self):
        row = "202612061200 {} 27 2.1 -9 -9 -9 1012.3 1020.1 3 -0.5 {} 1.2 61.0 6.7 {}\n"
        text = row.format(131, 8.4, "-9.0") + row.format(108, 7.0, 1.5) + row.format(143, -99.0, "-9.0")
        self.assertEqual(tcomp._hour_both(text), {"t": {131: 8.4, 108: 7.0}, "r": {131: 0.0, 108: 1.5}})


if __name__ == "__main__":
    unittest.main()
