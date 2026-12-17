"""고층 지점 (2026-12-17): KMA radiosonde parsing and the sonde/ store."""

import datetime as dt
import pathlib
import tempfile
import unittest

from render import config, sonde, store as store_mod

CFG = config.load()
C = CFG["sonde"]

HEAD = "# YYMMDDHHMI STN PA GH TA TD WD WS FLAG\n"
ROWS = (
    "202612170000 47102 1000.0 -999.0 3.2 0.1 -999.0 -999.0 0\n"
    "202612170000 47102 850.0 1460.0 4.5 -1.5 290.0 12.0 0\n"
    "202612170000 47102 850.0 -999.0 -999.0 -999.0 295.0 13.5 1\n"          # same level, wind only: merged
    "202612170000 47102 500.0 5560.0 -22.1 -999.0 270.0 31.0 0\n"
    "202612170000 47102 -999.0 -999.0 -999.0 -999.0 -999.0 -999.0 0\n"
)


class Parse(unittest.TestCase):
    def test_levels_merge_and_missing(self):
        s = sonde.parse_levels((HEAD + ROWS).encode())
        self.assertEqual((s["stn"], s["tm"]), ("47102", "2026121700"))
        self.assertEqual(s["p"], [1000.0, 850.0, 500.0])
        self.assertEqual(s["t"], [3.2, 4.5, -22.1])
        self.assertEqual(s["td"], [0.1, -1.5, None])
        self.assertEqual(s["wd"], [None, 295.0, 270.0])
        self.assertEqual(s["ws"], [None, 13.5, 31.0])

    def test_header_only_is_none(self):
        self.assertIsNone(sonde.parse_levels(HEAD.encode()))

    def test_stations_euckr(self):
        raw = ("# STN_ID LON LAT STN_SP HT ADM  NAME_KO  NAME_EN\n"
               "47102 124.63 37.97 0 136.0 4 백령도  Baengnyeongdo\n"
               "47000 0.0 0.0 0 0.0 0 없음  None\n").encode("euc-kr")
        got = sonde.parse_stations(raw)
        self.assertEqual(list(got), ["47102"])
        self.assertEqual(got["47102"]["ko"], "백령도")
        self.assertAlmostEqual(got["47102"]["lat"], 37.97)

    def test_cycles(self):
        now = dt.datetime(2026, 12, 17, 6, 30)
        cyc = sonde.cycles(now, dict(C, min_age_min=60, lookback_h=25))
        self.assertEqual(cyc[0], dt.datetime(2026, 12, 17, 0))                # 06Z is only 30 min old
        self.assertEqual(len(cyc), 4)
        cyc = sonde.cycles(dt.datetime(2026, 12, 17, 7, 0), dict(C, min_age_min=60, lookback_h=24))
        self.assertEqual(cyc[0], dt.datetime(2026, 12, 17, 6))


class FakeHub:
    def __init__(self, have):
        self.have = have                   # {(stn, tm10): text}
        self.calls = 0
        self.asked = []

    def get(self, url, params):
        self.calls += 1
        if url == C["list_url"]:
            return ("47102 124.63 37.97 0 136.0 4 백령도  Baengnyeongdo\n"
                    "47122 127.03 37.09 0 52.0 4 오산  Osan\n").encode("euc-kr")
        self.asked.append((params["stn"], params["tm"]))
        text = self.have.get((str(params["stn"]), params["tm"][:10]))
        return (HEAD + text).encode() if text else HEAD.encode()


class Run(unittest.TestCase):
    def test_discover_fetch_then_no_refetch_and_prune(self):
        now = dt.datetime(2026, 12, 17, 7, 30)
        have = {("47102", "2026121706"): ROWS.replace("202612170000", "202612170600"),
                ("47102", "2026121700"): ROWS}
        with tempfile.TemporaryDirectory() as t:
            st = store_mod.LocalStore(CFG, pathlib.Path(t))
            hub = FakeHub(have)
            sonde.run(CFG, st, now=now, hub=hub)
            idx = st.get_json("sonde/index.json")
            self.assertEqual(idx["obs"], {"47102": ["2026121706", "2026121700"]})
            self.assertEqual(list(idx["stations"]), ["47102"])                # Osan has no data: not listed
            one = st.get_json("sonde/47102/2026121706.json")
            self.assertEqual(one["p"], [1000.0, 850.0, 500.0])
            # the next run backfills the older cycles of the stations with data (once), never the finished ones
            hub2 = FakeHub(have)
            sonde.run(CFG, st, now=now + dt.timedelta(minutes=30), hub=hub2)
            self.assertEqual({a[0] for a in hub2.asked}, {"47102"})
            self.assertTrue(all(a[1][:10] < "2026121700" for a in hub2.asked))
            hub2 = FakeHub(have)
            sonde.run(CFG, st, now=now + dt.timedelta(minutes=60), hub=hub2)
            self.assertEqual(hub2.asked, [])
            # a new cycle: only 47102 is asked
            hub3 = FakeHub(have)
            sonde.run(CFG, st, now=dt.datetime(2026, 12, 17, 13, 5), hub=hub3)
            self.assertEqual({a[0] for a in hub3.asked}, {"47102"})
            # old files go
            hub4 = FakeHub({})
            sonde.run(CFG, st, now=dt.datetime(2026, 12, 23, 12, 5), hub=hub4)
            self.assertFalse((pathlib.Path(t) / "sonde/47102/2026121706.json").exists())


if __name__ == "__main__":
    unittest.main()
