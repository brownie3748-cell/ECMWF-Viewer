"""강수 비교 (2026-11-28): the radar image's box, forecast-grid parsing / issuances, the models' comparison maps."""

import copy
import datetime as dt
import json
import pathlib
import tempfile
import unittest
from unittest import mock

import numpy as np

from render import compare, config, forecast_grid, pipeline, site
from render import store as store_mod

CFG = config.load()


class RadarBox(unittest.TestCase):
    def test_box_is_the_kim_map(self):
        """Measured M10: the KIM Korea map in the radar's projection, upper-left corner 118.79E 42.81N."""
        b = compare.radar_box(CFG)
        x0, x1, y0, y1 = b["extent"]
        self.assertAlmostEqual(x1 - x0, 1129680, delta=2000)
        self.assertAlmostEqual(y1 - y0, 1278594, delta=2000)
        self.assertAlmostEqual(b["lu"][0], 118.79, places=1)
        self.assertAlmostEqual(b["lu"][1], 42.81, places=1)
        u = compare.radar_url(CFG, dt.datetime(2026, 11, 28, 23), 3)
        self.assertIn("ACC=180", u)
        self.assertIn("DATE=202611282300", u)
        self.assertIn(f"IMG_XDIM={b['w']}", u)

    def test_wanted_hours(self):
        h = compare.wanted_hours(CFG, dt.datetime(2026, 11, 28, 23, 5))
        self.assertEqual(len(h), CFG["compare"]["keep_hours"])
        self.assertEqual(h[-1], dt.datetime(2026, 11, 28, 22))       # 23 h not finished before HH:12


class RadarNow(unittest.TestCase):
    """최신 radar frame (owner 2026-11-28): 22:40-23:40 goes with 24:00, 22:10-23:10 with 23:00."""

    def test_slot(self):
        d = dt.datetime
        self.assertEqual(compare.now_slot(d(2026, 11, 28, 23, 40)), d(2026, 11, 29, 0))
        self.assertEqual(compare.now_slot(d(2026, 11, 28, 23, 10)), d(2026, 11, 28, 23))
        self.assertEqual(compare.now_slot(d(2026, 11, 28, 23, 30)), d(2026, 11, 29, 0))
        self.assertEqual(compare.now_slot(d(2026, 11, 28, 23, 0)), d(2026, 11, 28, 23))

    def test_times(self):
        t = compare.now_times(CFG, dt.datetime(2026, 11, 28, 23, 25))
        self.assertEqual(t[0], dt.datetime(2026, 11, 28, 23, 20))      # as of 23:25: 22:20-23:20
        self.assertEqual(t[1], dt.datetime(2026, 11, 28, 23, 10))

    @staticmethod
    def _png(mask: bool) -> bytes:
        import io
        from PIL import Image
        a = np.zeros((40, 40, 4), np.uint8)
        a[..., :3] = 255
        if mask:
            a[:20] = (0, 0, 0, 54)                          # outside radar coverage
        b = io.BytesIO()
        Image.fromarray(a).save(b, "PNG")
        return b.getvalue()

    def test_ready(self):
        self.assertTrue(compare.radar_ready(self._png(True)))
        self.assertFalse(compare.radar_ready(self._png(False)))   # "not there yet" image
        self.assertFalse(compare.radar_ready(b"junk"))

    def test_run_now(self):
        cfg = dict(CFG, compare=dict(CFG["compare"], radar_enabled=True))
        got = []

        def fake(c, t, w, session=None, tries=3):
            got.append((t, w))
            return None if t.minute == 20 else self._png(True)   # 23:20 not there yet -> 23:10
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(compare, "fetch_radar", fake), \
                mock.patch.object(compare, "radar_frame", lambda c, png, t, w: f"{t:%H%M}-{w}".encode()):
            st = store_mod.LocalStore(cfg, tmp)
            compare.run_now(cfg, st, dt.datetime(2026, 11, 28, 23, 25))
            doc = st.get_json("compare/now.json")
            self.assertEqual((doc["tm"], doc["slot"]), ("202611282310", "2026112823"))
            self.assertEqual(st.get_bytes("compare/" + doc["frames"]["3"]), b"2310-3")
            self.assertIn("202611282310", doc["series"]["1"])
            n = len(doc["series"]["1"])
            self.assertGreater(n, 1)                                  # older marks filled (not 23:20: missing)
            self.assertNotIn("202611282320", doc["series"]["1"])
            lines = compare.run_now(cfg, st, dt.datetime(2026, 11, 28, 23, 26), )     # nothing newer
            doc2 = st.get_json("compare/now.json")
            self.assertEqual(doc2["tm"], "202611282310")
            compare.run_now(cfg, st, dt.datetime(2026, 11, 28, 23, 45))              # 23:40 is new, 23:10 kept
            doc = st.get_json("compare/now.json")
            self.assertEqual((doc["tm"], doc["slot"]), ("202611282340", "2026112900"))
            self.assertIn("202611282310", doc["series"]["1"])
            ext = doc["frames"]["1"].rsplit(".", 1)[1]
            self.assertIsNotNone(st.get_bytes("compare/radar/now/1h_202611282310." + ext))
            compare.run_now(cfg, st, dt.datetime(2026, 11, 29, 6, 5))                # window moved on: old frames pruned
            doc = st.get_json("compare/now.json")
            self.assertNotIn("202611282310", doc["series"]["1"])
            self.assertIsNone(st.get_bytes("compare/radar/now/1h_202611282310." + ext))

    def test_run_now_with_one_empty_window(self):
        cfg = dict(CFG, compare=dict(CFG["compare"], radar_enabled=True))
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(compare, "fetch_radar", lambda c, t, w, session=None, tries=3: self._png(True) if w == 3 else None), \
                mock.patch.object(compare, "radar_frame", lambda c, png, t, w: f"{t:%H%M}-{w}".encode()):
            st = store_mod.LocalStore(cfg, tmp)
            compare.run_now(cfg, st, dt.datetime(2026, 11, 28, 23, 25))
            doc = st.get_json("compare/now.json")
            self.assertEqual(doc["series"]["1"], {})
            self.assertIn("3", doc["frames"])
            self.assertEqual(doc["tm"], max(doc["series"]["3"]))


class ForecastGrid(unittest.TestCase):
    def test_parse(self):
        v = np.full(forecast_grid.NX * forecast_grid.NY, -99.0)
        v[5] = 1.0
        text = ",\n".join(", ".join(f"{x:7.2f}" for x in v[i:i + 20]) for i in range(0, v.size, 20)).encode()
        g = forecast_grid.parse(text)
        self.assertEqual(g.shape, (253, 149))
        self.assertEqual(g[0, 5], 1.0)                               # row 0 = south (measured)
        self.assertIsNone(forecast_grid.parse(b"<html>504</html>"))

    def test_issuances_and_urls(self):
        hours = [dt.datetime(2026, 11, 28, 23) - dt.timedelta(hours=i) for i in range(24)][::-1]
        self.assertEqual(CFG["compare"]["forecast"]["products"], [])   # 단기 (2026-12-19), 초단기 (2026-12-26) left out
        vs = forecast_grid.issuances(CFG, "vsrt", hours)
        self.assertTrue(all(f.minute == 30 for f in vs))
        self.assertEqual(len(forecast_grid.valid_hours(CFG, "vsrt", vs[-1], hours)), 1)
        u = forecast_grid.url(CFG, "vsrt", dt.datetime(2026, 11, 28, 22, 30), dt.datetime(2026, 11, 28, 23))
        self.assertIn("nph-dfs_vsrt_grd?tmfc=202611282230&tmef=2026112823&vars=RN1", u)

    def test_no_products_deletes_old_frames_without_calls(self):
        hours = [dt.datetime(2026, 11, 28, 23) - dt.timedelta(hours=i) for i in range(3)][::-1]
        with tempfile.TemporaryDirectory() as t, mock.patch.object(forecast_grid, "fetch", side_effect=AssertionError):
            st = store_mod.LocalStore(CFG, t)
            old = ["compare/fcst/vsrt/202611282030/1h_2026112823.webp", "compare/grid/vsrt/202611282030/2026112823.npz"]
            for k in old:
                st.put_bytes(k, b"x", "no-cache")
            prev = {"vsrt": {"202611282030": {"1": ["2026112823"], "3": []}}}
            _, out = forecast_grid.run(CFG, st, prev, hours, st.list_sizes())
            self.assertEqual(out, {})
            self.assertEqual(st.list_sizes(), {})                    # frames and grids gone, no usage file written

    def test_run_deletes_the_former_forecast_images(self):
        with tempfile.TemporaryDirectory() as t, mock.patch.object(compare, "fetch_radar", return_value=None):
            st = store_mod.LocalStore(CFG, t)
            for k in ("dfs/index.json", "dfs/vsrt/202611282000/b_036.bin", "ifs/2026112800/meta.json"):
                st.put_bytes(k, b"x", "no-cache")
            st.save_inventory(st.list_sizes())
            compare.run(CFG, st, dt.datetime(2026, 11, 28, 23, 40))
            self.assertEqual(st.list_sizes("dfs/"), {})
            self.assertIn("ifs/2026112800/meta.json", st.list_sizes("ifs/"))

    def test_run_sums_windows_and_indexes(self):
        cfg = copy.deepcopy(CFG)
        cfg["compare"]["forecast"]["products"] = ["vsrt"]
        hours = [dt.datetime(2026, 11, 28, 23) - dt.timedelta(hours=i) for i in range(3)][::-1]
        g = np.full((253, 149), -99.0, np.float32)
        g[100:120, 50:70] = 1.0
        with tempfile.TemporaryDirectory() as t, \
                mock.patch.object(forecast_grid, "fetch", lambda *a: g), \
                mock.patch.object(forecast_grid, "frame", lambda c, p, fc, ef, w, acc: acc.tobytes()[:8] +
                                  np.float32(np.nanmax(acc)).tobytes()):
            st = store_mod.LocalStore(CFG, t)
            old = "compare/fcst/shrt/202611282000/3h_2026112823.webp"      # a 단기 frame from before 2026-12-19
            st.put_bytes(old, b"x", "no-cache")
            sizes = st.list_sizes()
            lines, out = forecast_grid.run(cfg, st, {"shrt": {"202611282000": {"3": ["2026112823"]}}}, hours, sizes)
            self.assertNotIn("shrt", out)
            self.assertIsNone(st.get_bytes(old))                            # 단기 frames deleted
            vs = out["vsrt"]["202611282030"]
            self.assertEqual(vs["1"], ["2026112821", "2026112822", "2026112823"])
            self.assertEqual(vs["3"], ["2026112823"])                # 21-23 h, all after 20:30
            b = (pathlib.Path(t) / "compare/fcst/vsrt/202611282030/3h_2026112823.webp").read_bytes()
            self.assertEqual(np.frombuffer(b[8:12], np.float32)[0], 3.0)   # three 1 h grids summed
            self.assertTrue(lines[-1].startswith("- forecast:"))


class ModelMaps(unittest.TestCase):
    def test_compare_frames_from_step_and_earlier_files(self):
        """KIM: 1 h maps from the step's own input, 3 h maps from an earlier step's file; IFS: 3 h from its own input."""
        class Fields:
            def __init__(self, mm):
                self.lat, self.lon = np.arange(30, 45.01, 0.5), np.arange(118, 134.01, 0.5)
                self.data = {("tp", 0): np.full((self.lat.size, self.lon.size), mm / 1000.0)}

            def crop(self, *a):
                return self

            def __getitem__(self, k):
                return self.data[k]
        kim, ifs, run = config.for_model(CFG, "kimr"), config.for_model(CFG, "ifs"), dt.datetime(2026, 11, 28)
        with tempfile.TemporaryDirectory() as t, \
                mock.patch.object(pipeline.plot, "chart_compare", lambda c, la, lo, acc, r, s, w: round(float(acc.max()), 2)):
            d = pathlib.Path(t) / "tp"
            got = {s: pipeline.compare_frames(kim, Fields(s), Fields(s - 1) if s else None, run, s, d, 0)[0] for s in range(5)}
            self.assertEqual(got, {0: [], 1: [(1, 1.0)], 2: [(1, 1.0)], 3: [(1, 1.0), (3, 3.0)], 4: [(1, 1.0), (3, 3.0)]})
            self.assertEqual(pipeline.compare_frames(kim, Fields(9), Fields(8), run, 9, d, 0)[0], [(1, 1.0)])   # +6 h missing
            self.assertEqual(pipeline.compare_frames(kim, Fields(73), Fields(72), run, 73, d, 0), ([], None))
            e = pathlib.Path(t) / "ifs"
            self.assertEqual(pipeline.compare_frames(ifs, Fields(9), Fields(6), run, 9, e, 0)[0], [(3, 3.0)])
            self.assertFalse(e.exists())                                     # nothing kept for other steps
        tp = np.array([[0.0, 0.01234567]], np.float32)
        self.assertLess(np.abs(pipeline.unpack_tp(pipeline.pack_tp(tp)) - tp).max(), 1e-5)
        self.assertEqual(pipeline.compare_windows(config.for_model(CFG, "ifs")), [3])
        self.assertEqual(pipeline.compare_windows(config.for_model(CFG, "aifs")), [])   # owner: AIFS left out

    def test_chart_and_manifest(self):
        ifs = config.for_model(CFG, "ifs")
        lat, lon = np.arange(30, 45.01, 0.25), np.arange(118, 134.01, 0.25)
        acc = np.random.default_rng(0).gamma(0.5, 2.0, (lat.size, lon.size))
        fr = pipeline.plot.chart_compare(ifs, lat, lon, acc, dt.datetime(2026, 11, 28, 0), 6, 3)
        self.assertEqual(fr.png_bytes()[:4], b"\x89PNG")
        e = site.run_entry({"run": "2026112800", "steps": [0], "wpsh": None, "cmp": {"3": [3, 6]}})
        self.assertEqual(e["cmp"], {"3": [3, 6]})
        self.assertEqual(len(CFG["compare"]["levels"]), len(CFG["compare"]["colors"]))


if __name__ == "__main__":
    unittest.main()
