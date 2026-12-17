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

    def test_several_stations_in_one_response(self):
        raw = (HEAD + ROWS + ROWS.replace("47102", "47122").replace("3.2", "9.9")).encode()
        got = sonde.parse_all(raw)
        self.assertEqual(sorted(got), ["47102", "47122"])
        self.assertEqual(got["47122"]["t"][0], 9.9)
        self.assertEqual(got["47102"]["t"][0], 3.2)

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
    """One call per time (stn=0): the rows of every station that has a sonde at that time."""

    def __init__(self, have):
        self.have = have                   # {tm10: {stn: text}}
        self.calls = 0
        self.asked = []

    def get(self, url, params):
        self.calls += 1
        if url == C["list_url"]:
            return ("47102 124.63 37.97 0 136.0 4 백령도  Baengnyeongdo\n"
                    "47122 127.03 37.09 0 52.0 4 오산  Osan\n").encode("euc-kr")
        assert params["stn"] == 0
        tm = params["tm"][:10]
        self.asked.append(tm)
        return (HEAD + "".join(self.have.get(tm, {}).values())).encode()


def rows(stn, tm):
    return ROWS.replace("202612170000", tm + "00").replace("47102", stn)


class Run(unittest.TestCase):
    def test_bulk_fetch_polling_and_prune(self):
        # 47102 and 47122 launch at 00Z and 12Z; nobody at 06Z / 18Z
        have = {}
        for d in ("20261215", "20261216", "20261217"):
            for h in ("00", "12"):
                have[d + h] = {s: rows(s, d + h) for s in ("47102", "47122")}
        with tempfile.TemporaryDirectory() as t:
            st = store_mod.LocalStore(CFG, pathlib.Path(t))
            per_day, now = {}, dt.datetime(2026, 12, 15, 1, 5)
            while now < dt.datetime(2026, 12, 18, 0, 0):
                hub = FakeHub(have)
                sonde.run(CFG, st, now=now, hub=hub)
                per_day[now.day] = per_day.get(now.day, 0) + hub.calls
                now += dt.timedelta(minutes=30)
            idx = st.get_json("sonde/index.json")
            self.assertEqual(sorted(idx["obs"]), ["47102", "47122"])
            self.assertEqual(idx["obs"]["47102"][:2], ["2026121712", "2026121700"])
            self.assertEqual(idx["stations"]["47102"]["ko"], "백령도")
            one = st.get_json("sonde/47102/2026121712.json")
            self.assertEqual(one["p"], [1000.0, 850.0, 500.0])
            # about a dozen calls a day, not hundreds (the 15th is the start: it also looks back over the earlier times)
            self.assertLessEqual(per_day[16], 20)
            self.assertLessEqual(per_day[17], 20)

    def test_complete_time_is_not_asked_again(self):
        have = {"2026121700": {s: rows(s, "2026121700") for s in ("47102", "47122")}}
        with tempfile.TemporaryDirectory() as t:
            st = store_mod.LocalStore(CFG, pathlib.Path(t))
            asked = []
            for hh, mm in ((1, 30), (2, 0), (2, 30), (3, 0)):
                hub = FakeHub(have)
                sonde.run(CFG, st, now=dt.datetime(2026, 12, 17, hh, mm), hub=hub)
                asked.append(hub.asked.count("2026121700"))
            # asked every run until an answer 2.5 h after the time brought nothing new, then never again
            self.assertEqual(asked, [1, 1, 1, 0])
            # a station that arrives late is picked up, then the time is done again
            have["2026121700"]["47122"] = ""
            st2 = store_mod.LocalStore(CFG, pathlib.Path(t) / "b")
            asked = []
            for i, (hh, mm) in enumerate(((1, 30), (2, 0), (2, 30), (3, 0), (3, 30))):
                if i == 2:
                    have["2026121700"]["47122"] = rows("47122", "2026121700")
                hub = FakeHub(have)
                sonde.run(CFG, st2, now=dt.datetime(2026, 12, 17, hh, mm), hub=hub)
                asked.append(hub.asked.count("2026121700"))
            self.assertEqual(asked, [1, 1, 1, 1, 0])
            self.assertEqual(sorted(st2.get_json("sonde/index.json")["obs"]), ["47102", "47122"])

    def test_old_files_go(self):
        have = {"2026121700": {"47102": rows("47102", "2026121700")}}
        with tempfile.TemporaryDirectory() as t:
            st = store_mod.LocalStore(CFG, pathlib.Path(t))
            sonde.run(CFG, st, now=dt.datetime(2026, 12, 17, 2, 0), hub=FakeHub(have))
            self.assertTrue((pathlib.Path(t) / "sonde/47102/2026121700.json").exists())
            sonde.run(CFG, st, now=dt.datetime(2026, 12, 23, 12, 5), hub=FakeHub({}))
            self.assertFalse((pathlib.Path(t) / "sonde/47102/2026121700.json").exists())
            self.assertEqual(st.get_json("sonde/index.json")["obs"], {})


if __name__ == "__main__":
    unittest.main()
