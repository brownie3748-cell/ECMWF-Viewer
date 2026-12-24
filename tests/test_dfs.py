"""KMA forecast images (차트 tab, 초단기 chip): issuance times, range probe, publish / prune, against a fake hub."""

import datetime as dt
import hashlib
import tempfile
import unittest
from unittest import mock

from render import config, dfs, encode, kim, store

CFG = config.load(None)

def _png(tag: str) -> bytes:
    return b"\x89PNG" + hashlib.sha1(tag.encode()).digest() * 40       # > 400 bytes, unique per tag

class FakeResp:
    def __init__(self, content, status=200):
        self.content, self.status_code = content, status

class FakeSession:
    """Ultra-short: data to fc + 5 h; beyond: the "no data" map."""

    def __init__(self):
        self.calls = []

    def get(self, url, timeout=None):
        q = dict(p.split("=", 1) for p in url.split("?", 1)[1].split("&"))
        self.calls.append(q)
        fc = dt.datetime.strptime(q["tm_fc"], "%Y%m%d%H%M")
        ef = dt.datetime.strptime(q["tm_ef"], "%Y%m%d%H%M")
        if ef > fc + dt.timedelta(hours=5):
            return FakeResp(_png("nodata"))
        return FakeResp(_png(url))

class Vsrt(unittest.TestCase):
    def test_config(self):
        self.assertEqual(CFG["dfs"]["products"], ["vsrt"])                 # 단기 left out (owner 2026-12-19)
        self.assertEqual(dfs.element_vars(CFG, "vsrt"), ["T1H", "PTY", "SKY", "RN1", "REH", "WSD"])
        self.assertEqual(dfs.latest_issue("vsrt", CFG, dt.datetime(2026, 11, 26, 10, 14)), dt.datetime(2026, 11, 26, 9))

    def test_run_and_prune(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict("os.environ", {"KMA_APIHUB_KEY": "k"}), \
                mock.patch.object(dfs.requests, "Session", FakeSession), mock.patch.object(dfs.time, "sleep"):
            st = store.open_store(CFG, f"local:{d}")
            now = dt.datetime(2026, 11, 26, 10, 14)
            dfs.run(CFG, st, now=now)
            man = st.get_json("dfs/index.json")
            self.assertEqual(list(man["products"]), ["vsrt"])
            v = man["products"]["vsrt"][-1]
            self.assertEqual(v["fc"], "202611260900")
            self.assertEqual(v["frames"]["T1H"], [f"20261126{h:02d}" for h in range(10, 15)])
            self.assertTrue(v["complete"])
            parts = encode.unpack(st._get("dfs/vsrt/202611260900/" + v["pack"]))       # one file per issuance
            self.assertEqual(len(parts), 30)
            self.assertEqual(parts["RN1_2026112610"][:4], b"\x89PNG")
            self.assertLessEqual(st.ops["class_a"], 3)                 # pack, usage, index
            self.assertTrue(any("already published" in x for x in dfs.run(CFG, st, now=now)))
            for h in (11, 12):                                         # newer issuances: the oldest is pruned
                dfs.run(CFG, st, now=dt.datetime(2026, 11, 26, h, 20))
            man = st.get_json("dfs/index.json")
            self.assertEqual([x["fc"] for x in man["products"]["vsrt"]], ["202611261100", "202611261200"])
            self.assertIsNone(st._get("dfs/vsrt/202611260900/" + v["pack"]))
            self.assertGreater(st.get_json("_ops/kmadfs-2026-11-26.json")["calls"], 0)

    def test_legend(self):
        """The colours follow the scale; the numbers of the same hour say what each stands for."""
        import io

        import numpy as np
        from PIL import Image

        def png(a):
            im = Image.fromarray(a.astype(np.uint8), "P")
            im.putpalette([*(c for i in range(10) for c in (i, 200 - i, 0)), 51, 51, 51, 9, 9, 9])
            b = io.BytesIO()
            im.save(b, "PNG")
            return b.getvalue()
        a = np.repeat(np.arange(10), 4)[None, :].repeat(20, 0)                       # ten colour columns, 4 px each
        g = np.repeat(np.arange(10) * 2.0 - 5, 2)[None, :].repeat(10, 0)              # -5 .. 13 by 2
        leg = dfs.make_legend("T1H", [png(a)], g)
        self.assertEqual([v for _, v in leg], [i * 2.0 - 5 for i in range(10)])
        self.assertEqual(leg[1][0], "#01c700")
        self.assertIsNone(dfs.make_legend("T1H", [png(a)], g[:, ::-1]))              # does not go together: no legend
        self.assertEqual(dfs.make_legend("PTY", [png(a // 5)], np.where(g < 5, 0.0, 3.0)), [["#00c800", 0], ["#01c700", 3]])

    def test_stopped_run_is_completed_by_the_next(self):
        class Quota(FakeSession):
            def get(self, url, timeout=None):
                if "data1=SKY" in url:
                    raise kim.QuotaError("daily limit")
                return super().get(url, timeout)
        with tempfile.TemporaryDirectory() as d, mock.patch.dict("os.environ", {"KMA_APIHUB_KEY": "k"}), \
                mock.patch.object(dfs.time, "sleep"):
            st = store.open_store(CFG, f"local:{d}")
            now = dt.datetime(2026, 11, 26, 10, 14)
            with mock.patch.object(dfs.requests, "Session", Quota), self.assertRaises(kim.QuotaError):
                dfs.run(CFG, st, now=now)
            v = st.get_json("dfs/index.json")["products"]["vsrt"][-1]
            self.assertEqual((v["done"], v["pack"], v["complete"]), (["T1H", "PTY"], "b_010.bin", False))
            with mock.patch.object(dfs.requests, "Session", FakeSession):
                dfs.run(CFG, st, now=now)
            v = st.get_json("dfs/index.json")["products"]["vsrt"][-1]
            self.assertEqual((v["pack"], v["complete"]), ("b_030.bin", True))
            self.assertEqual(len(encode.unpack(st._get("dfs/vsrt/202611260900/b_030.bin"))), 30)

    def test_reference_lost_skips(self):
        """2026-11-26: connection resets lost the "no data" reference and the grey +6 h map was taken as data."""
        class Flaky(FakeSession):
            def get(self, url, timeout=None):
                q = dict(p.split("=", 1) for p in url.split("?", 1)[1].split("&"))
                if dt.datetime.strptime(q["tm_ef"], "%Y%m%d%H%M") - dt.datetime.strptime(q["tm_fc"], "%Y%m%d%H%M") \
                        > dt.timedelta(days=5):
                    raise ConnectionResetError(104, "Connection reset by peer")
                return super().get(url, timeout)
        with tempfile.TemporaryDirectory() as d, mock.patch.dict("os.environ", {"KMA_APIHUB_KEY": "k"}), \
                mock.patch.object(dfs.requests, "Session", Flaky), mock.patch.object(dfs.time, "sleep"):
            st = store.open_store(CFG, f"local:{d}")
            lines = dfs.run(CFG, st, now=dt.datetime(2026, 11, 26, 10, 42))
            self.assertIsNone(st.get_json("dfs/index.json"))
            self.assertTrue(any("not available yet" in x for x in lines), lines)

if __name__ == "__main__":
    unittest.main()
