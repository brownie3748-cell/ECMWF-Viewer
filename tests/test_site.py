"""Offline tests for steps, model configs, the storage guard, poll planning and the manifest (no network)."""

import datetime as dt
import json
import pathlib
import tempfile
import unittest

import numpy as np

from render import config, derive, fetch, kim, site
from render import store as store_mod
from render.__main__ import _newer_complete, _poll_plan, hires_candidates, recent_cycles

CFG = config.load()


def C(s):
    return dt.datetime.strptime(s, "%Y%m%d%H")


class Steps(unittest.TestCase):
    def test_published_steps(self):
        # IFS: every 3 h to 144 h, then every 6 h; AIFS: every 6 h
        self.assertEqual(len(fetch.published_steps(0, CFG)), 65)
        self.assertEqual(len(fetch.published_steps(6, CFG)), 49)
        self.assertEqual(fetch.published_steps(18, CFG)[-1], 144)
        self.assertEqual(fetch.published_steps(0, CFG)[47:51], [141, 144, 150, 156])
        aifs = config.for_model(CFG, "aifs")
        self.assertEqual(len(fetch.published_steps(0, aifs)), 51)      # owner 2026-12-29: no model beyond +300 h
        self.assertEqual(fetch.published_steps(6, aifs)[-1], 300)
        ifs = config.for_model(CFG, "ifs")
        self.assertEqual((len(fetch.published_steps(0, ifs)), fetch.published_steps(12, ifs)[-1]), (75, 300))
        self.assertEqual(fetch.published_steps(18, ifs)[-1], 144)       # 06/18Z: +144 h (+150 h: 404, measured)
        self.assertEqual(fetch.published_steps(0, config.for_model(CFG, "ifs01"))[-1], 300)   # 0.1 deg: same +300 h as IFS

    def test_tp_window(self):
        self.assertEqual(fetch.tp_window(144, CFG), 3)
        self.assertEqual(fetch.tp_window(150, CFG), 6)
        aifs = config.for_model(CFG, "aifs")
        self.assertEqual(fetch.tp_window(6, aifs), 6)      # AIFS output is 6-hourly

    def test_recent_cycles(self):
        c = recent_cycles(3, dt.datetime(2026, 11, 14, 13, 40))
        self.assertEqual([x.hour for x in c], [12, 6, 0])


class Models(unittest.TestCase):
    def test_model_ids(self):
        self.assertEqual(config.model_ids(CFG), ["ifs", "aifs", "aifsens", "ifsens", "gfs", "gdps", "gefs", "kimr"])   # ifs01 off 2026-12-07

    def test_chart_lists(self):
        ifs = config.for_model(CFG, "ifs")
        self.assertEqual(len(ifs["site"]["charts"]), 26)          # + theta-e 925/850/700 (2026-11-24), 8 편차 maps (2026-11-27)
        self.assertEqual(65 * 18 - 1, 1169)           # images per IFS 00Z run: no snow chart at +0h
        ids = [c["id"] for c in ifs["site"]["charts"]]
        self.assertEqual(ids[0], "msl")
        self.assertEqual([i for i in ids if not i.startswith("a_")][-1], "gz200")
        for mid in ("ifs", "ifs01", "aifs", "kimr"):     # 편차 maps (owner 2026-11-27)
            a = [c["id"] for c in config.for_model(CFG, mid)["site"]["charts"] if c["id"].startswith("a_")]
            self.assertEqual(len(a), 8, mid)
        hi = [c["id"] for c in config.for_model(CFG, "ifs01")["site"]["charts"]]
        self.assertEqual(hi, ids)                         # the 0.1 deg pass replaces every IFS chart (2026-12-18)
        self.assertEqual(len(config.for_model(CFG, "aifs")["site"]["charts"]), 26)
        for mid in ("ifs", "ifs01", "aifs", "kimr"):
            ids = [c["id"] for c in config.for_model(CFG, mid)["site"]["charts"]]
            self.assertTrue({"ept925", "ept850", "ept700"} <= set(ids), mid)
        for mid in ("ifs", "ifs01", "aifs"):           # 2d and gh 1000 are in the ECMWF open data (measured 2026-11-22)
            self.assertIn("snow", [c["id"] for c in config.for_model(CFG, mid)["site"]["charts"]])
        kimr = config.for_model(CFG, "kimr")
        self.assertIn("snow", [c["id"] for c in kimr["site"]["charts"]])          # owner 2026-11-23: RH2 + SNOW
        self.assertNotIn(1000, [lv for g in kimr["data"]["groups"] for lv in g.get("levelist", [])])  # no thickness

    def test_overrides(self):
        hi = config.for_model(CFG, "ifs01")
        self.assertEqual(hi["data"]["resolution"], "0p1")
        self.assertEqual(hi["domains"]["default"]["barb_every"], 20)
        self.assertEqual(hi["domains"]["default"]["extent_m"], CFG["domains"]["default"]["extent_m"])  # merged
        self.assertEqual(CFG["data"]["resolution"], "0p25")                                         # base intact
        ai = config.for_model(CFG, "aifs")
        self.assertEqual(ai["data"]["model"], "aifs-single")
        self.assertNotIn("r", [p for g in ai["data"]["groups"] for p in g["param"]])

    def test_overlays_point_at_published_charts(self):
        for mid in config.model_ids(CFG):
            ids = {c["id"] for c in config.for_model(CFG, mid)["site"]["charts"]}
            for c in config.for_model(CFG, mid)["site"]["charts"]:
                if c.get("overlay_of"):
                    self.assertIn(c["overlay_of"], ids, mid)


class Humidity(unittest.TestCase):
    def test_rh_from_q(self):
        t = np.array([283.15], dtype=np.float32)          # 10 C, water saturation
        es = 611.21 * np.exp(17.502 * (t - 273.16) / (t - 32.19))
        p = 70000.0
        qs = 0.622 * es / (p - 0.378 * es)
        self.assertAlmostEqual(float(derive.relative_humidity(qs, t, 700)[0]), 100.0, places=2)
        self.assertAlmostEqual(float(derive.relative_humidity(qs / 2, t, 700)[0]), 50.0, delta=0.5)


def fake_stage(root: pathlib.Path, model: str, run: str, n: int, size: int = 100) -> pathlib.Path:
    d = root / model / run
    d.mkdir(parents=True)
    for i in range(n):
        (d / f"msl_{i:03d}.png").write_bytes(b"x" * size)
    (d / "meta.json").write_text(json.dumps({"run": run, "steps": [0], "wpsh": None, "render_version": 5}))
    return d


class Storage(unittest.TestCase):
    def cfg(self, **kv):
        c = config.load()
        c["storage"].update(kv)
        return c

    def test_upload_and_cap(self):
        with tempfile.TemporaryDirectory() as t:
            t = pathlib.Path(t)
            st = store_mod.LocalStore(self.cfg(max_bytes=1000), t / "bucket")
            sizes = st.list_sizes()
            d = fake_stage(t / "stage", "ifs", "2026111500", 5)          # ~5x100 B + meta
            st.upload_dir(d, "ifs/2026111500/", sizes, last="meta.json")
            self.assertTrue((t / "bucket/ifs/2026111500/meta.json").exists())
            d2 = fake_stage(t / "stage2", "ifs", "2026111506", 5)
            with self.assertRaises(store_mod.StorageCapError):
                st.upload_dir(d2, "ifs/2026111506/", sizes, last="meta.json")
            self.assertFalse((t / "bucket/ifs/2026111506").exists())       # nothing uploaded past the cap

    def test_reupload_replaces_and_drops_stale(self):
        with tempfile.TemporaryDirectory() as t:
            t = pathlib.Path(t)
            st = store_mod.LocalStore(self.cfg(), t / "bucket")
            sizes = st.list_sizes()
            st.upload_dir(fake_stage(t / "a", "ifs", "2026111500", 5), "ifs/2026111500/", sizes, last="meta.json")
            st.upload_dir(fake_stage(t / "b", "ifs", "2026111500", 3), "ifs/2026111500/", sizes, last="meta.json")
            self.assertEqual(sum(1 for k in sizes if k.startswith("ifs/2026111500/")), 4)
            self.assertEqual(st.list_sizes(), sizes)

    def test_keep_others_counts_only_replaced_keys(self):
        # a 0.1 deg pass overwrites the images of a stored run: the cap check must count the old ones once
        with tempfile.TemporaryDirectory() as t:
            t = pathlib.Path(t)
            st = store_mod.LocalStore(self.cfg(max_bytes=900), t / "bucket")
            sizes = st.list_sizes()
            st.upload_dir(fake_stage(t / "a", "ifs", "2026111500", 5), "ifs/2026111500/", sizes, last="meta.json")
            keep = sum(sizes.values())
            d = fake_stage(t / "b", "ifs", "2026111500", 5)
            (d / "meta.json").unlink()
            st.upload_dir(d, "ifs/2026111500/", sizes, keep_others=True)       # 500 B over 500 B stored, cap 900
            self.assertEqual(sum(sizes.values()), keep)
            self.assertIn("ifs/2026111500/meta.json", sizes)

    def test_request_budget(self):
        with tempfile.TemporaryDirectory() as t:
            t = pathlib.Path(t)
            st = store_mod.LocalStore(self.cfg(max_class_a_per_month=3), t / "bucket")
            sizes = {}
            with self.assertRaises(store_mod.StorageCapError):
                st.upload_dir(fake_stage(t / "a", "ifs", "2026111500", 5), "ifs/2026111500/", sizes, "meta.json")
            st.save_ops()
            st2 = store_mod.LocalStore(self.cfg(), t / "bucket")
            self.assertGreaterEqual(st2.month_ops()["class_a"], 1)        # counter persisted in _ops/


class Plan(unittest.TestCase):
    def test_plan_newest_first_all_models_and_prune(self):
        import copy
        cfg = copy.deepcopy(CFG)                     # with IFS 0.1 enabled (off in the config since 2026-12-07)
        next(m for m in cfg["models"] if m["id"] == "ifs01")["enabled"] = True
        complete = {m: [C("2026111506"), C("2026111500")] for m in ("ifs", "ifs01", "aifs")}
        rv = CFG["site"]["render_version"]
        have = {"ifs": {"2026111500": {"run": "2026111500", "rv": rv},
                        "2026111418": {"run": "2026111418", "rv": rv}},
                "aifs": {"2026111500": {"run": "2026111500", "rv": rv - 1}},
                "old": {"2026111400": {"run": "2026111400", "rv": rv}}}
        todo, remove = _poll_plan(cfg, have, complete, rv)
        self.assertEqual(_poll_plan(cfg, have, complete, {"ifs": rv, "ifs01": rv, "aifs": rv - 1})[0][-1:],
                         [(C("2026111500"), "ifs01")])       # per-model version: aifs rv-1 is current
        self.assertEqual([(f"{c:%Y%m%d%H}", m) for c, m in todo],
                         [("2026111506", "ifs"), ("2026111506", "aifs"), ("2026111506", "ifs01"),
                          ("2026111500", "aifs"), ("2026111500", "ifs01")])
        self.assertEqual(remove, {"ifs": ["2026111418"], "old": ["2026111400"]})


class LateRuns(unittest.TestCase):
    def test_newer_cycle_found_once(self):
        class Src:
            def __init__(self, ok): self.ok = ok
            def run_complete(self, c): return c in self.ok
        newest = recent_cycles(1)[0]
        older = newest - dt.timedelta(hours=6)
        sources = {"ifs": (None, Src({newest, older})), "ifs01": (None, Src({older})), "aifs": (None, Src({newest, older}))}
        complete = {m: [older] for m in sources}
        found = _newer_complete(CFG, sources, complete, [])
        self.assertEqual(found, [(newest, "ifs"), (newest, "aifs")])
        self.assertEqual(_newer_complete(CFG, sources, complete, found), [])     # already queued


class Manifest(unittest.TestCase):
    def test_manifest_roundtrip(self):
        with tempfile.TemporaryDirectory() as t:
            st = store_mod.LocalStore(CFG, t)
            runs = {"ifs": {r: site.run_entry({"run": r, "steps": [0, 6], "wpsh": None, "render_version": 5,
                                                 "bytes": 9})
                            for r in ("2026111506", "2026111500")}}
            m = site.write_manifest(CFG, st, runs)
            self.assertEqual(m["schema_version"], 2)
            self.assertEqual([x["id"] for x in m["models"]], ["ifs", "aifs", "aifsens", "ifsens", "gfs", "gdps", "gefs", "kimr"])   # ifs01 off 2026-12-07   # kimz gone 2026-11-24
            ifs = m["models"][0]
            self.assertEqual([r["run"] for r in ifs["runs"]], ["2026111500", "2026111506"])   # oldest first
            self.assertEqual(ifs["latest"], "2026111506")
            self.assertNotIn("bytes", ifs["runs"][0])
            back = site.runs_from_manifest(st.get_json("index.json"))
            self.assertEqual(set(back["ifs"]), {"2026111500", "2026111506"})
            self.assertIn("{model}", m["path"])


class Alarm(unittest.TestCase):
    def test_red_only_for_two_hours(self):
        from render.__main__ import _alarm_due
        c = dt.datetime(2026, 12, 24)
        self.assertEqual([h for h in range(12, 20) if _alarm_due(c, c + dt.timedelta(hours=h), 14)], [15, 16])


if __name__ == "__main__":
    unittest.main()


class Snow(unittest.TestCase):
    def test_wet_bulb(self):
        import numpy as np
        from render import derive
        tw = derive.wet_bulb_c(np.array([20.0, 1.2, 5.0]), np.array([9.26, 1.2, -10.0]), np.array([1013.0, 1000, 1000]))
        self.assertAlmostEqual(tw[0], 13.8, delta=0.2)      # psychrometric table: 20 C, RH 50 % -> about 13.8 C
        self.assertAlmostEqual(tw[1], 1.2, places=4)        # saturated: Tw = T
        self.assertTrue(-10 < tw[2] < 5)

    def test_kma_snow_ratio(self):
        import numpy as np
        from render import derive
        one = np.array([1.0])
        # RAIN 1 mm: log term 0, the ratio is the constant of each of the four cases
        for t850, tsfc, b in ((-5, 1, 9.4944), (-5, -1, 14.914), (-10, 1, 11.203), (-10, -1, 20.784)):
            self.assertAlmostEqual(float(derive.kma_snow_ratio(one, np.array([tsfc]), np.array([t850]))[0]), b, places=4)
        self.assertEqual(float(derive.kma_snow_ratio(np.array([100.0]), np.array([1.0]), np.array([-5.0]))[0]), 0.0)
        r10 = derive.kma_snow_ratio(np.array([10.0]), np.array([-1.0]), np.array([-5.0]))[0]
        self.assertAlmostEqual(float(r10), -3.688 * np.log(10) + 14.914, places=4)        # natural log

    def test_kma_snow_condition_and_cm(self):
        import numpy as np
        from render import derive
        rain = np.array([1.0, 1.0, 1.0, 0.0])
        t = np.array([-1.0, 3.0, 3.0, -1.0])
        rh = np.array([90.0, 90.0, 60.0, 90.0])     # cold+moist: (1); warm+moist: none; warm+dry 60 < 66.4: (2)
        cond = derive.kma_snow_condition(rain, t, rh)
        self.assertEqual(cond.tolist(), [True, False, True, False])
        mask, cm = derive.kma_snow_cm(rain, 3, t, rh, np.full(4, -5.0))
        self.assertEqual(mask.tolist(), [True, False, True, False])                   # no rain: no snow
        self.assertAlmostEqual(float(cm[0]), 1.4914, places=4)                         # 1 mm x 14.914 / 10
        self.assertEqual(float(cm[1]), 0.0)
        self.assertAlmostEqual(float(derive.rh_from_dewpoint(np.array([5.0]), np.array([5.0]))[0]), 100.0)


class SnowArea(unittest.TestCase):
    def test_snow_area_from_model_snowfall(self):
        import numpy as np
        from render import derive
        m = derive.snow_area(np.array([0.05, 2.0, 2.0, 0.0]), np.array([0.05, 0.8, 1.2, 0.0]), 0.1, 0.5)
        self.assertEqual(m.tolist(), [False, False, True, False])
        for mid in ("ifs", "ifs01", "aifs"):
            self.assertIn("sf", config.for_model(CFG, mid)["data"]["accum_params"])


class SnowCutoff(unittest.TestCase):
    def test_rain_cutoff_removes_packing_noise(self):
        import numpy as np
        from render import derive
        rain = np.array([0.12, 0.3, 0.4])                 # 0.12 mm: packing noise of the cumulative tp at +123 h
        t, rh, t850 = np.full(3, -3.0), np.full(3, 90.0), np.full(3, -10.0)
        m, cm = derive.kma_snow_cm(rain, 3, t, rh, t850, min_rain3h_mm=0.25)
        self.assertEqual(m.tolist(), [False, True, True])
        m6, _ = derive.kma_snow_cm(rain, 6, t, rh, t850, min_rain3h_mm=0.25)   # 6 h: compared as a 3 h mean
        self.assertEqual(m6.tolist(), [False, False, False])
        self.assertEqual(config.for_model(CFG, "ifs")["charts"]["snow"]["rain_cutoff_mm3h"], 0.25)


class WpshSearch(unittest.TestCase):
    def _grid(self, centres):
        import numpy as np
        lat, lon = np.arange(-1.0, 46.01, 0.25), np.arange(109.0, 176.01, 0.25)
        LON, LAT = np.meshgrid(lon, lat)
        gh = 5800.0 + 0 * LAT
        for la, lo, amp, r in centres:
            gh = gh + amp * np.exp(-((LAT - la) ** 2 + (LON - lo) ** 2) / (2 * r * r))
        return gh, lat, lon

    def test_box_reaches_170e(self):
        from render import derive
        gh, lat, lon = self._grid([(25, 165, 150, 6)])       # centre east of the old 160E limit
        r = derive.wpsh_centre(gh, lat, lon, CFG)
        self.assertEqual(r["centre"], (25.0, 165.0))
        self.assertFalse(r["secondary"])

    def test_secondary_centre_when_main_is_outside(self):
        from render import derive
        # heights keep rising eastwards out of the box (main high beyond 170E): a small high at 20N 135E is the
        # highest point within +/- 2.5 deg but not within +/- 5 deg
        import numpy as np
        gh, lat, lon = self._grid([(20, 135, 10, 1.0)])
        gh = gh + (np.meshgrid(lon, lat)[0] - 109) * 3.0
        r = derive.wpsh_centre(gh, lat, lon, CFG)
        self.assertTrue(r["secondary"])
        self.assertAlmostEqual(r["centre"][0], 20.0)
        self.assertAlmostEqual(r["centre"][1], 135.0, delta=0.5)      # the ramp shifts the peak slightly east


class KimKoreaOnly(unittest.TestCase):
    def test_kim_cut_covers_the_korea_map(self):
        import numpy as np
        import pyproj
        r = config.for_model(CFG, "kimr")
        self.assertNotIn("zoom", r["site"])
        d = r["domains"]["default"]
        self.assertEqual(d["extent_m"], CFG["domains"]["korea"]["extent_m"])
        p = pyproj.Proj(proj="lcc", lat_1=30, lat_2=60, lat_0=30, lon_0=126, R=6371229.0)
        x0, x1, y0, y1 = d["extent_m"]
        xs, ys = np.linspace(x0, x1, 40), np.linspace(y0, y1, 40)
        lon, lat = p(np.r_[xs, xs, [x0] * 40, [x1] * 40], np.r_[[y0] * 40, [y1] * 40, ys, ys], inverse=True)
        lon1, lat1, lon2, lat2 = r["kma"]["box"]
        self.assertTrue(lon1 <= lon.min() - 1 and lon.max() + 1 <= lon2 + 0.2)   # map + 1 deg crop margin
        self.assertTrue(lat1 <= lat.min() - 1 and lat.max() + 1 <= lat2 + 0.2)


class KimHourly(unittest.TestCase):
    """Owner 2026-11-24: KIM regional surface charts every hour; the other models unchanged."""

    def test_steps(self):
        k = config.for_model(CFG, "kimr")
        h = fetch.hourly_steps(0, k)
        self.assertEqual(len(fetch.published_steps(0, k)) + len(h), 61)          # hourly to +48 h, then 3-hourly (2026-12-26)
        self.assertEqual(h[-1], 47)
        self.assertTrue(fetch.is_hourly_only(49, k))       # left in a partial run from before the change
        self.assertEqual(h[:4], [1, 2, 4, 5])
        self.assertTrue(fetch.is_hourly_only(1, k) and not fetch.is_hourly_only(3, k))
        self.assertEqual(fetch.hourly_steps(0, CFG), [])
        self.assertEqual([fetch.tp_window(s, k) for s in (1, 2, 48, 51, 84)], [1, 1, 1, 3, 3])   # 3 h totals after the hourly steps

    def test_cost_and_fields(self):
        k = config.for_model(CFG, "kimr")
        calls, nbytes = kim.run_cost(k, 29, 32)
        self.assertEqual(calls, 783 + 32 * 13)          # 8 surface + 5 pl fields (hourly snow)
        self.assertLess(nbytes, 1.9e9)                 # owner budget about 1.8 GB per run (estimated 1.36 GB)
        src = kim.KimSource(k)
        self.assertEqual(len(src.field_keys(step=1)), 13)
        self.assertIn(("t", 850), src.field_keys(step=1))
        self.assertEqual(len(src.field_keys(step=3)), 27)
        self.assertEqual(src.field_keys(True, 1), [("tp", 0), ("sf", 0)])

    def test_manifest_flags(self):
        m = site.manifest(CFG, {"kimr": {"2026112400": {"run": "2026112400", "steps": [0, 3],
                                                       "hourly_steps": [1, 2], "wpsh": None, "rv": 15}}})
        k = next(x for x in m["models"] if x["id"] == "kimr")
        hourly = [c["id"] for c in k["charts"] if c.get("hourly")]
        self.assertEqual(sorted(hourly), ["msl", "snow", "t2m"])
        self.assertEqual(next(c for c in k["charts"] if c["id"] == "snow")["min_step"], 1)
        i = next(x for x in m["models"] if x["id"] == "ifs")
        self.assertEqual(next(c for c in i["charts"] if c["id"] == "snow")["min_step"], 3)
        self.assertEqual(site.run_entry({"run": "x", "steps": [0], "wpsh": None, "hourly_steps": [1]})["hourly_steps"], [1])


    def test_manifest_ens_end_step(self):
        e = {"steps": [0], "wpsh": None, "rv": 3}
        m = site.manifest(CFG, {"aifsens": {"2026112518": dict(e, run="2026112518")},
                                "ifsens": {"2026112512": dict(e, run="2026112512")},
                                "ifs": {"2026112512": dict(e, run="2026112512")}})
        by = {x["id"]: x["runs"][-1] for x in m["models"] if x["runs"]}
        self.assertEqual(by["aifsens"]["end_step"], 300)   # AIFS-ENS 18Z also to +300 h
        self.assertEqual(by["ifsens"]["end_step"], 300)
        self.assertNotIn("end_step", by["ifs"])


class DerivedNew(unittest.TestCase):
    def test_theta_e(self):
        import numpy as np
        from render import derive
        te = derive.theta_e(np.array([293.15]), np.array([0.012]), 850.0)[0]
        self.assertTrue(336 < te < 344, te)            # about 340 K (classic form; Bolton 1980 gave 344 K)
        q = derive.specific_humidity(np.array([80.0]), np.array([270.0]), 700.0)
        self.assertAlmostEqual(float(derive.relative_humidity(q, np.array([270.0]), 700.0)[0]), 80.0, places=2)

    def test_vorticity_sign(self):
        import numpy as np
        from render import derive
        lat = np.arange(30, 40.01, 0.25)
        lon = np.arange(120, 130.01, 0.25)
        u = np.repeat(-2.0 * (lat - 35)[:, None], len(lon), axis=1)   # westerly to the south: cyclonic shear
        z = derive.relative_vorticity(u, np.zeros_like(u), lat, lon)[20, 20]
        self.assertAlmostEqual(z * 1e5, 1.8, delta=0.1)
        z2 = derive.relative_vorticity(u[::-1], np.zeros_like(u), lat[::-1], lon)[20, 20]   # N->S grid (ECMWF)
        self.assertAlmostEqual(z2 * 1e5, 1.8, delta=0.1)


class AifsEns(unittest.TestCase):
    """Owner 2026-11-25: AIFS-ENS plume (all members' 850 hPa and 2 m temperature) as its own model."""

    def test_config(self):
        from render import ens, sources
        e = config.for_model(CFG, "aifsens")
        ids = [c["id"] for c in e["site"]["charts"]]
        self.assertEqual(ids, [f"{g}_{p['id']}" for g in ("plume", "rain") for p in e["ens"]["points"]])  # 2 per point
        for city in ("seoul", "cheongju", "daejeon", "gangneung", "jeju"):
            self.assertIn(f"plume_{city}", ids)
        self.assertEqual(len(ens.steps(e)), 51)                       # 0-300 h every 6 h
        self.assertIsInstance(sources.make_sources(e), ens.EnsSource)
        for mid in ("ifs", "aifs"):                                    # map models do not get the graph chart
            self.assertNotIn("plume_seoul", [c["id"] for c in config.for_model(CFG, mid)["site"]["charts"]])

    def test_bilinear(self):
        import numpy as np
        from render import ens
        ni, nj = 1440, 721
        lat = np.linspace(90, -90, nj)[:, None] * np.ones((1, ni))
        lon = np.arange(ni)[None, :] * 0.25 * np.ones((nj, 1))
        v = (lat * 2 + lon).ravel()
        self.assertAlmostEqual(ens.bilinear(v, ni, nj, 37.57, 126.97), 37.57 * 2 + 126.97, places=6)

    def test_plume_draws(self):
        import datetime as dt
        from render import ens
        e = config.for_model(CFG, "aifsens")
        series = {s: {"t850": {m: -5 + 0.1 * m - 0.01 * s for m in range(51)},
                      "t2m": {m: 3 + 0.1 * m for m in range(51)},
                      "z500": {m: 5500 + m for m in range(51)}} for s in ens.steps(e)}
        g = {}
        png = ens.plume(e, dt.datetime(2026, 11, 25, 0), series, "Seoul", "plume", None, g)
        self.assertEqual(png[:4], b"\x89PNG")
        # plot area for the app's 근무 표시 bands: 3 panels, x span inside the image, hours of the x axis
        self.assertEqual(len(g["y"]), 3)
        self.assertTrue(0 < g["x"][0] < g["x"][1] < 1)
        self.assertTrue(all(0 < a < b < 1 for a, b in g["y"]))
        self.assertEqual(g["h"], max(ens.steps(e)))
        i = g["keys"].index("t2m")                   # the app's observed line goes on this panel, in this y range
        self.assertTrue(g["ylim"][i][0] < 3 < 8 < g["ylim"][i][1])
        self.assertEqual(site.run_entry({"run": "2026112500", "steps": [0], "wpsh": None,
                                         "geom": {"plume_seoul": g}})["geom"]["plume_seoul"], g)
        old = {s: {k: v for k, v in x.items() if k != "z500"} for s, x in series.items()}   # stored before z500
        self.assertEqual(ens.plume(e, dt.datetime(2026, 11, 25, 0), old, "Seoul")[:4], b"\x89PNG")

    def test_rain_graph(self):
        """850 / 925 hPa theta-e and 6 h precipitation (owner 2026-11-27); tp accumulated from the start."""
        import datetime as dt
        from render import ens
        e = config.for_model(CFG, "ifsens")
        st = ens.steps(e, 0)                                           # 3-hourly to +144 h, then 6-hourly
        series = {s: {"t850": {m: 5.0 for m in range(1, 51)}, "t925": {m: 283.15 for m in range(1, 51)},
                      "q850": {m: 0.006 for m in range(1, 51)}, "q925": {m: 0.008 for m in range(1, 51)},
                      "tp": {m: 0.5 * s + (m % 3) for m in range(1, 51)}} for s in st}
        d = ens.derived(series)
        self.assertNotIn("pr6", d[0])
        self.assertNotIn("pr6", d[3])                                  # 6-hourly amounts only
        self.assertAlmostEqual(d[6]["pr6"][1], 3.0)
        self.assertAlmostEqual(d[150]["pr6"][2], 3.0)
        self.assertTrue(300 < d[24]["te850"][1] < 320, d[24]["te850"][1])   # ~305 K for 5 C, 6 g/kg
        png = ens.plume(e, dt.datetime(2026, 11, 26, 0), d, "Seoul", "rain")
        self.assertEqual(png[:4], b"\x89PNG")

    def test_tp_units(self):
        """tp: IFS ENS in m, AIFS-ENS in kg m-2 (measured 2026-11-26)."""
        from render import ens
        src = ens.EnsSource(config.for_model(CFG, "aifsens"))
        k, conv = src._wanted({"param": "tp", "levelist": None})
        self.assertEqual((k, conv(0.0015, "m"), conv(1.5, "kg m**-2")), ("tp", 1.5, 1.5))
        with self.assertRaises(RuntimeError):
            conv(1.0, "kg m**-2 s**-1")
        self.assertEqual(src._wanted({"param": "q", "levelist": "925"})[0], "q925")

    def test_manifest_charts_per_run(self):
        e = {"steps": [0], "wpsh": None, "rv": 3}
        m = site.manifest(CFG, {"aifsens": {"2026112600": dict(e, run="2026112600"),
                                            "2026112700": dict(e, run="2026112700",
                                                               charts=["plume_seoul", "rain_seoul"])}})
        r = next(x for x in m["models"] if x["id"] == "aifsens")["runs"]
        self.assertFalse(any(c.startswith("rain_") for c in r[0]["charts"]))      # rendered before rain_*
        self.assertEqual(r[1]["charts"], ["plume_seoul", "rain_seoul"])
        self.assertEqual(site.run_entry({"run": "x", "steps": [0], "wpsh": None, "charts": ["a"]})["charts"], ["a"])

    def test_clim_lines(self):
        """KMA normals parsing (format measured 2026-11-27) and the climate values at valid times."""
        import datetime as dt
        from render import clim, ens
        text = ("#START7777\n# ST,STN, MM, DD,    TA,TA_MAX,TA_MIN,\n"
                "2021,108,  2, 29,   3.6,   8.2,  -0.4,   0.4,=\n2021,108, 11, 27,   4.4,   8.5,   0.8,   1.0,=\n"
                "2021,108, 11, 28, -99.0,   8.0,   0.5,   1.0,=\n#7777END\n")
        k = clim.parse_kma(text)
        self.assertEqual(k[108]["1127"], [4.4, 8.5, 0.8])
        self.assertEqual(k[108]["0229"], [3.6, 8.2, -0.4])
        self.assertNotIn("1128", k[108])                               # missing value
        e = {"t850": [[float(d * 10 + h) for h in range(4)] for d in range(366)]}
        v = clim.era5_at({"era5": e}, "t850", [dt.datetime(2026, 1, 1, 0), dt.datetime(2026, 1, 1, 3),
                                                 dt.datetime(2026, 1, 1, 21)])
        self.assertEqual(v, [0.0, 0.5, 3 * 0.5 + 10 * 0.5])           # 18Z -> next day 00Z
        mx, mn, tmst = clim.kma_at({"kma": {"tmst": 2021, "days": k[108]}}, [dt.datetime(2026, 11, 27)])
        self.assertEqual((mx, mn, tmst), ([8.5], [0.8], 2021))
        e = config.for_model(CFG, "aifsens")
        series = {s: {"t850": {m: -5.0 for m in range(51)}, "t2m": {m: 3.0 for m in range(51)},
                      "z500": {m: 5500.0 for m in range(51)}} for s in ens.steps(e)}
        pc = {"era5": {"t850": [[-3.0] * 4] * 366, "z500": [[5550.0] * 4] * 366},
              "kma": {"tmst": 2011, "days": {f"{m:02d}{d:02d}": [4.0, 8.0, 0.0] for m in range(1, 13)
                                             for d in range(1, 32)}}}
        self.assertEqual(ens.plume(e, dt.datetime(2026, 11, 26, 0), series, "Seoul", "plume", pc)[:4], b"\x89PNG")

    def test_anomaly_map(self):
        """편차 map from a synthetic climatology on the 0.25 deg grid (the real one is built by clim.yml)."""
        import datetime as dt
        import io
        import tempfile
        import numpy as np
        from render import clim, grib, plot
        c = config.for_model(CFG, "ifs")
        lat = np.arange(20, 55.01, 0.25, dtype=np.float32)
        lon = np.arange(100, 152.01, 0.25, dtype=np.float32)
        shp = (len(lat), len(lon))
        gf = [f for f in CFG["clim"]["era5_fields"] if f.get("grid")]
        with tempfile.TemporaryDirectory() as t:
            for doy in (331, 332):
                arrs = {"lat": lat, "lon": lon}
                for f in gf:
                    base = {"t": 0.0, "z": 5500.0, "q": 0.004}[f["key"][0]]
                    arrs[f["key"]] = np.round(np.full((4,) + shp, base) * f["pack"]).astype(np.int16)
                    arrs[f["key"] + "_pack"] = np.float64(f["pack"])
                np.savez_compressed(f"{t}/{doy:03d}.npz", **arrs)
            g = clim.grid_at(CFG, dt.datetime(2026, 11, 27, 21), t)            # 27 Nov = day 331
            self.assertAlmostEqual(float(g["z500"][10, 10]), 5500.0, places=3)
            F = grib.Fields(np.arange(15, 60.01, 0.5), np.arange(95, 160.01, 0.5))
            sh = (len(F.lat), len(F.lon))
            for k, v in {("2t", 0): 278.15, ("msl", 0): 101300.0, ("sp", 0): 101000.0, ("gh", 500): 5560.0,
                         ("gh", 925): 760.0, ("gh", 850): 1450.0, ("gh", 700): 3000.0,
                         ("t", 925): 280.0, ("t", 850): 276.0, ("t", 700): 268.0,
                         ("q", 925): 0.005, ("q", 850): 0.004, ("q", 700): 0.002}.items():
                F.data[k] = np.full(sh, v, np.float32) + np.linspace(0, 3, sh[1], dtype=np.float32)
            for kind, lev in (("t2m", None), ("gz500", None), ("t", 850), ("ept", 700)):
                fr = plot.chart_anom(c, F, kind, lev, dt.datetime(2026, 11, 27, 0), 21, g)
                self.assertEqual(fr.png_bytes()[:4], b"\x89PNG")
            # KIM 한반도 (Korea map, q from its own field, owner 2026-11-27: "KIM still has no anomaly images")
            k = config.for_model(CFG, "kimr")
            self.assertTrue(any(x["id"] == "a_t850" for x in k["site"]["charts"]))
            for kind, lev in (("t2m", None), ("ept", 850)):
                self.assertEqual(plot.chart_anom(k, F, kind, lev, dt.datetime(2026, 11, 27, 12), 6, g)
                                 .png_bytes()[:4], b"\x89PNG")
        lv, cols = plot.anom_bands(CFG["charts"]["anom"]["t"]["levels"], CFG["charts"]["anom"]["colors"], 1)
        self.assertEqual((lv[0], lv[-1], len(cols)), (-21.0, 21.0, 42))           # 1 C bands
        self.assertEqual(cols[20:22], ["#ffffff", "#ffffff"])                     # -1..1 stays white
        self.assertEqual(cols[22], "#fdd5c2")                                     # 1..2: the old first warm colour
        reg = clim.regrid({"lat": lat, "lon": lon, "x": np.add.outer(lat, lon * 0)}, "x",
                          np.array([30.1]), np.array([120.3]))
        self.assertAlmostEqual(float(reg[0, 0]), 30.1, places=3)

    def test_z500_fields(self):
        """500 hPa height: IFS ENS gh (gpm), AIFS-ENS z (geopotential / g), measured 2026-11-25."""
        from render import ens
        src = ens.EnsSource(config.for_model(CFG, "aifsens"))
        k, conv = src._wanted({"param": "z", "levelist": "500"})
        self.assertEqual(k, "z500")
        self.assertAlmostEqual(conv(5500 * 9.80665), 5500)
        k, conv = src._wanted({"param": "gh", "levelist": "500"})
        self.assertEqual((k, conv(5500)), ("z500", 5500))
        self.assertIsNone(src._wanted({"param": "z", "levelist": "850"}))

    def test_bilinear_grid_from_180w(self):
        """Open-data grids start at 180W (assuming 0E put Seoul in the Atlantic, 2026-11-25)."""
        import numpy as np
        from render import ens
        ni, nj = 1440, 721
        lat = np.linspace(90, -90, nj)[:, None] * np.ones((1, ni))
        lon = (-180 + np.arange(ni) * 0.25)[None, :] * np.ones((nj, 1))
        v = (lat * 2 + lon).ravel()
        self.assertAlmostEqual(ens.bilinear(v, ni, nj, 37.57, 126.97, 90, -180, 0.25, 0.25), 37.57 * 2 + 126.97, places=6)

    def test_ifs_ens(self):
        """ECMWF ENS: one ef file per step, 3-hourly to +144 h then 6-hourly, 06/18Z to +144 h (measured 2026-11-25)."""
        from render import ens
        a, m = config.for_model(CFG, "aifsens"), config.for_model(CFG, "ifsens")
        self.assertEqual([c["id"] for c in m["site"]["charts"]], [c["id"] for c in a["site"]["charts"]])  # same cities
        self.assertEqual(len(ens.steps(m, 0)), 75)
        self.assertEqual(ens.steps(m, 0)[47:50], [141, 144, 150])
        self.assertEqual(ens.steps(m, 6)[-1], 144)
        self.assertEqual(m["ens"]["files"], ["ef"])
        self.assertEqual(len(ens.steps(a, 6)), 51)                    # AIFS-ENS 06/18Z also to +300 h


class WebpAndLive(unittest.TestCase):
    """2026-11-27: webp8 (png8 pixels in lossless WebP) and runs published step by step."""

    def test_webp8_keeps_the_png8_pixels(self):
        import io

        from PIL import Image

        from render import encode
        rng = np.random.default_rng(0)
        a = (rng.integers(0, 6, (60, 80, 3)) * 50).astype("uint8")        # few colours, like a chart
        buf = io.BytesIO()
        Image.fromarray(a).save(buf, format="PNG")
        p8, w8 = encode.encode(buf.getvalue(), "png8"), encode.encode(buf.getvalue(), "webp8")
        self.assertEqual(w8[8:12], b"WEBP")
        dec = [np.asarray(Image.open(io.BytesIO(b)).convert("RGB")) for b in (p8, w8)]
        self.assertTrue((dec[0] == dec[1]).all())
        self.assertEqual(encode.with_ext("ifs/2026112700/msl_024.png", "webp8"), "ifs/2026112700/msl_024.webp")
        self.assertEqual(encode.with_ext("ifs/2026112700/msl_024.png", "png8"), "ifs/2026112700/msl_024.png")

    def test_entry_ext_and_partial(self):
        base = {"run": "2026112700", "steps": [0, 3], "wpsh": None, "render_version": 5}
        self.assertNotIn("ext", site.run_entry(dict(base, ext="png")))         # old apps: unchanged entries
        e = site.run_entry(dict(base, ext="webp", partial=True, final_step=360))
        self.assertEqual((e["ext"], e["partial"], e["final_step"]), ("webp", True, 360))
        self.assertNotIn("partial", site.run_entry(dict(base, ext="webp")))
        m = site.manifest(CFG, {"ifs": {"2026112700": e}})
        r = m["models"][0]["runs"][0]
        self.assertEqual((r["ext"], r["partial"]), ("webp", True))

    def test_run_summary(self):
        from render import pipeline
        ifs = config.for_model(CFG, "ifs")
        res = [{"step": s, "bytes": 2, "images": 1, "wpsh": [5900, 5850], "charts": ["msl", "a_t2m"]} for s in (3, 0)]
        s = pipeline.run_summary(ifs, C("2026112700"), res)
        self.assertEqual((s["steps"], s["images"], s["bytes"], s["ext"]), ([0, 3], 2, 4, "webp"))
        self.assertEqual(s["wpsh"], {"0": [5900, 5850], "3": [5900, 5850]})
        self.assertIn("a_t2m", s["charts"])
        self.assertNotIn("a_t850", s["charts"])           # not in every step: not listed
        self.assertEqual(pipeline.run_summary(ifs, C("2026112706"), res)["wpsh"], s["wpsh"])    # 06/18Z too (2026-12-17)


class Hires(unittest.TestCase):
    def test_config(self):
        h = config.for_model(CFG, "ifs01")
        self.assertEqual([c["id"] for c in h["site"]["charts"]], [c["id"] for c in config.for_model(CFG, "ifs")["site"]["charts"]])
        self.assertEqual((h["data"]["resolution"], h["data"]["max_step_main"], h["data"]["run_hours"]), ("0p1", 300, [0, 12]))
        self.assertEqual(CFG["hires"]["pairs"], {"ifs": "ifs01"})
        self.assertNotIn("ifs01", CFG["sounding"]["models"])             # the soundings stay 0.25 deg
        self.assertFalse(next(m for m in CFG["models"] if m["id"] == "ifs01")["enabled"])

    def test_run_entry_flag(self):
        meta = {"run": "2026121800", "steps": [0], "wpsh": None}
        self.assertNotIn("hr", site.run_entry(meta))
        self.assertEqual(site.run_entry(dict(meta, hires="ifs01"))["hr"], 1)

    def test_step_bundle(self):
        from render import encode
        parts = {"msl": b"a" * 10, "z_msl": b"", "gz500": bytes(range(256))}
        raw = encode.pack(parts)
        self.assertEqual(raw[:4], b"WVB1")
        self.assertEqual(encode.unpack(raw), parts)
        self.assertEqual(encode.bundle_name(3), "b_003.bin")
        self.assertTrue(CFG["output"]["bundle"])
        self.assertEqual(site.run_entry({"run": "2026121900", "steps": [0], "wpsh": None, "bundle": 1})["bnd"], 1)
        self.assertNotIn("bnd", site.run_entry({"run": "2026121900", "steps": [0], "wpsh": None}))

    def test_candidates(self):
        runs = {"ifs": {"2026121800": {"bnd": 1}, "2026121706": {"bnd": 1}, "2026121700": {"hr": 1, "bnd": 1}, "2026121712": {"partial": True, "bnd": 1},
                        "2026121612": {"bnd": 1}}, "aifs": {"2026121800": {"bnd": 1}}}
        now = dt.datetime(2026, 12, 18, 12)
        self.assertEqual(hires_candidates(CFG, runs, ["ifs", "aifs"], now), [("ifs", C("2026121800"))])   # 06Z, done, partial, old: no
        self.assertEqual(hires_candidates(CFG, runs, ["aifs"], now), [])
        self.assertEqual(hires_candidates(CFG, {"ifs": {"2026121800": {}}}, ["ifs"], now), [])     # rendered before bundles
        self.assertEqual(hires_candidates(CFG, runs, ["ifs"], dt.datetime(2026, 12, 18, 23, 0))[0], ("ifs", C("2026121800")))

    def test_ens_coalesce_ranges(self):
        from render import ens
        items = [(100, 50, "a"), (160, 40, "b"), (1_000_000, 80, "c")]
        groups = ens.EnsSource._coalesce_ranges(items)
        self.assertEqual([(s, e, len(g)) for s, e, g in groups], [(100, 199, 2), (1_000_000, 1_000_079, 1)])

    def test_grib_crop_and_accum_extract(self):
        import eccodes
        from render import grib, sources
        h = eccodes.codes_grib_new_from_samples("regular_ll_sfc_grib2")
        eccodes.codes_set(h, "Ni", 360)
        eccodes.codes_set(h, "Nj", 181)
        eccodes.codes_set(h, "latitudeOfFirstGridPointInDegrees", 90.0)
        eccodes.codes_set(h, "latitudeOfLastGridPointInDegrees", -90.0)
        eccodes.codes_set(h, "longitudeOfFirstGridPointInDegrees", -180.0)
        eccodes.codes_set(h, "longitudeOfLastGridPointInDegrees", 179.0)
        eccodes.codes_set(h, "iDirectionIncrementInDegrees", 1.0)
        eccodes.codes_set(h, "jDirectionIncrementInDegrees", 1.0)
        eccodes.codes_set(h, "shortName", "tp")
        eccodes.codes_set_values(h, np.arange(181 * 360, dtype=np.float64))
        with tempfile.NamedTemporaryFile(suffix=".grib2") as f:
            eccodes.codes_write(h, f)
            f.flush()
            eccodes.codes_release(h)
            blob = sources._extract_accum_messages(f.name, {"tp"})
            self.assertGreater(len(blob), 0)
            reg = {"lat_min": 20.0, "lat_max": 50.0, "lon_min": 100.0, "lon_max": 150.0}
            direct = grib.read(f.name, region=reg)
            ref = grib.read(f.name).crop(**reg)
            self.assertTrue(np.array_equal(direct.lat, ref.lat))
            self.assertTrue(np.array_equal(direct.lon, ref.lon))
            self.assertTrue(np.array_equal(direct[("tp", 0)], ref[("tp", 0)]))
