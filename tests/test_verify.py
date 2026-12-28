"""검증 tab: city values of a step, observations, lead days, and the at-most-every-5.5-hours file."""

import datetime as dt
import json
import tempfile
import unittest
from unittest import mock

import numpy as np

from render import config, grib, pipeline, site, store, tcomp, verify

CFG = config.load()
IFS = config.for_model(CFG, "ifs")
RUN = dt.datetime(2026, 12, 20, 0)


def fields(t_c=5.0, td_c=0.0, p=1020.0, tp_mm=12.3):
    lat, lon = np.arange(30, 45.01, 0.5), np.arange(118, 134.01, 0.5)
    F = grib.Fields(lat, lon)
    for k, x in (("2t", t_c + 273.15), ("2d", td_c + 273.15), ("msl", p * 100), ("tp", tp_mm / 1000)):
        F.data[(k, 0)] = np.full((lat.size, lon.size), x)
    return F


class Points(unittest.TestCase):
    def test_wanted_steps(self):
        self.assertEqual([s for s in range(0, 100, 3) if verify.wants(IFS, RUN, s)],
                         [18, 21, 24, 27, 30, 33, 42, 45, 48, 51, 54, 57, 66, 69, 72, 75, 78, 81])
        self.assertFalse(verify.wants(IFS, RUN.replace(hour=6), 24))
        self.assertFalse(verify.wants(config.for_model(CFG, "kimr"), RUN, 25))

    def test_values_and_meta(self):
        v = verify.point_values(IFS, fields())
        self.assertEqual(len(v), 9)
        self.assertEqual((v["seoul"][0], v["seoul"][2], v["seoul"][3]), (50, 10200, 123))
        self.assertAlmostEqual(v["seoul"][1] / 10, 70, delta=1)          # T 5 C, Td 0 C
        F = fields()
        del F.data[("2d", 0)]
        self.assertIsNone(verify.point_values(IFS, F)["jeju"][1])
        r = {"step": 24, "bytes": 1, "images": 1, "wpsh": None, "pt": v}
        s = pipeline.run_summary(IFS, RUN, [r])
        self.assertEqual(s["pt"]["24"], v)
        self.assertNotIn("pt", site.run_entry(dict(s, run="2026122000")))   # index.json stays small

    def test_obs_rows(self):
        text = ("# YYMMDDHHMI STN WD WS GST GST GST PA PS PT PR TA TD HM PV\n"
                "202612061200 131 27 2.1 -9 -9 -9 1012.3 1020.1 3 -0.5 8.4 1.2 61.0 6.7\n"
                "202612061200 108 27 2.1 -9 -9 -9 -9.0 -9.0 3 -0.5 -99.0 1.2 -9.0 -9\n")
        self.assertEqual(verify._obs_rows(text), {131: [84, 610, 10201]})


class File(unittest.TestCase):
    def test_series_lead_days_and_write_gap(self):
        def meta(run, t):
            return json.dumps({"run": run, "pt": {str(s): {"seoul": [t + s, 500, 10200]} for s in (24, 33, 48, 72)}}).encode()
        calls = []

        def hour(cfg, session, h, parse):
            calls.append(h)
            return {108: [40, 550, 10210]}
        with tempfile.TemporaryDirectory() as d, mock.patch.object(tcomp, "fetch_hour", hour):
            st = store.open_store(CFG, f"local:{d}")
            st.put_bytes("index.json", json.dumps({"models": [{"id": "ifs", "runs": [
                {"run": "2026122000"}, {"run": "2026122006"}, {"run": "2026122012", "partial": True}]}]}).encode(), "x")
            st.put_bytes("ifs/2026122000/meta.json", meta("2026122000", 0), "x")
            now = dt.datetime(2026, 12, 21, 13, 20)
            verify.run(CFG, st, now)
            doc = st.get_json("verify/index.json")
            i = {t: k for k, t in enumerate(doc["times"])}
            ifs = doc["fc"]["ifs"]
            self.assertEqual(ifs["1"]["seoul"]["t"][i["2026122109"]], 24)          # 20 00Z +24 h = 21 09 KST
            self.assertEqual(ifs["1"]["seoul"]["t"][i["2026122118"]], 33)
            self.assertEqual(ifs["2"]["seoul"]["t"][i["2026122209"]], 48)
            self.assertEqual(ifs["3"]["seoul"]["t"][i["2026122309"]], 72)
            self.assertEqual(doc["obs"]["seoul"]["t"][i["2026122112"]], 40)
            self.assertIsNone(doc["obs"]["seoul"]["t"][i["2026122115"]])           # not observed yet
            self.assertEqual((doc["runs"]["ifs"], len(calls)), (["2026122000"], 57))
            ops = st.ops["class_a"]
            verify.run(CFG, st, now + dt.timedelta(hours=1))
            self.assertEqual((st.ops["class_a"], len(calls)), (ops, 57))           # too soon: no write, no call
            verify.run(CFG, st, now + dt.timedelta(hours=6))
            doc = st.get_json("verify/index.json")
            i = {t: k for k, t in enumerate(doc["times"])}
            self.assertEqual((st.ops["class_a"], len(calls)), (ops + 1, 59))
            self.assertEqual(doc["fc"]["ifs"]["1"]["seoul"]["t"][i["2026122109"]], 24)   # kept
            self.assertEqual(doc["obs"]["seoul"]["p"][i["2026122118"]], 10210)

    def test_rain_of_the_6_h_before(self):
        pt = {"18": {"seoul": [0, 500, 10200, 20]}, "24": {"seoul": [0, 500, 10200, 75]}, "27": {"seoul": [0, 500, 10200, 90]}}
        rain = {f"20261221{h:02d}": 0.5 for h in range(4, 10)}                      # 04..09 KST: 3 mm; 10..15 KST not complete
        with tempfile.TemporaryDirectory() as d, mock.patch.object(tcomp, "fetch_hour", lambda *a: {}):
            st = store.open_store(CFG, f"local:{d}")
            st.put_bytes("index.json", json.dumps({"models": [{"id": "ifs", "runs": [{"run": "2026122000"}]}]}).encode(), "x")
            st.put_bytes("ifs/2026122000/meta.json", json.dumps({"run": "2026122000", "pt": pt}).encode(), "x")
            st.put_bytes("tcomp/obs.json", json.dumps({"r": {"seoul": rain}}).encode(), "x")
            verify.run(CFG, st, dt.datetime(2026, 12, 21, 13, 20))
            doc = st.get_json("verify/index.json")
            i = {t: k for k, t in enumerate(doc["times"])}
            r = doc["fc"]["ifs"]["1"]["seoul"]["r"]
            self.assertEqual(r[i["2026122109"]], 55)                                # +18..+24 h
            self.assertIsNone(doc["fc"]["ifs"]["1"]["seoul"]["t"][i["2026122103"]])  # +18 h is no forecast of its own
            self.assertEqual(doc["obs"]["seoul"]["r"][i["2026122109"]], 30)
            self.assertIsNone(doc["obs"]["seoul"]["r"][i["2026122115"]])

    def test_reuses_tcomp_obs_without_duplicate_calls(self):
        now = dt.datetime(2026, 12, 21, 13, 20)
        slots = [s for s in verify._slots(CFG, now) if s + dt.timedelta(minutes=CFG["tcomp"]["obs_delay_min"]) <= now]
        ver = {"seoul": {f"{s:%Y%m%d%H}": [45, 600, 10185] for s in slots}}
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(tcomp, "fetch_hour", side_effect=AssertionError("should reuse tcomp/obs.json")):
            st = store.open_store(CFG, f"local:{d}")
            st.put_bytes("tcomp/obs.json", json.dumps({"v": ver, "r": {}}).encode(), "x")
            verify.run(CFG, st, now)
            doc = st.get_json("verify/index.json")
            i = {t: k for k, t in enumerate(doc["times"])}
            self.assertEqual(doc["obs"]["seoul"]["t"][i["2026122112"]], 45)
            self.assertEqual(doc["obs"]["seoul"]["h"][i["2026122112"]], 600)
            self.assertEqual(doc["obs"]["seoul"]["p"][i["2026122112"]], 10185)


if __name__ == "__main__":
    unittest.main()
