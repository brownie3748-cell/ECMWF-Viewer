"""The app (app/www) in a real browser on a small made-up data site: maps from step bundles, failures, new runs, Android Back.
Skipped without the playwright package (not in requirements.lock; ci.yml installs it)."""

import datetime as dt
import functools
import http.server
import io
import json
import os
import pathlib
import re
import shutil
import tempfile
import threading
import unittest

from PIL import Image

from render import encode

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None

WWW = pathlib.Path(__file__).resolve().parents[1] / "app/www"
CHROMIUM = "/opt/pw-browsers/chromium"                         # preinstalled in some environments
STEPS = list(range(0, 49, 6))


class Handler(http.server.SimpleHTTPRequestHandler):
    """Static files with byte ranges, like the storage."""

    def do_GET(self):
        m = re.fullmatch(r"bytes=(\d+)-(\d+)", self.headers.get("Range") or "")
        f = pathlib.Path(self.translate_path(self.path))
        if not m or not f.is_file():
            return super().do_GET()
        raw = f.read_bytes()
        part = raw[int(m[1]):int(m[2]) + 1]
        self.send_response(206)
        self.send_header("Content-Range", f"bytes {m[1]}-{int(m[1]) + len(part) - 1}/{len(raw)}")
        self.send_header("Content-Length", str(len(part)))
        self.end_headers()
        self.wfile.write(part)

    def log_message(self, *a):
        pass


def webp(width: int) -> bytes:
    b = io.BytesIO()
    Image.new("RGB", (width, 80), (width % 256, 90, 90)).save(b, "WEBP", lossless=True)
    return b.getvalue()


@unittest.skipUnless(sync_playwright, "playwright not installed")
class App(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch(executable_path=CHROMIUM if os.path.exists(CHROMIUM) else None)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name)
        shutil.copytree(WWW, self.root / "www")
        now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
        self.new = now.replace(hour=now.hour // 6 * 6, minute=0, second=0, microsecond=0) - dt.timedelta(hours=6)
        self.runs = [f"{self.new - dt.timedelta(hours=h):%Y%m%d%H}" for h in (12, 6)]
        for r in self.runs:
            self.bundles(r)
        self.manifest()
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Handler, directory=str(self.root)))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        ctx = self.browser.new_context(viewport={"width": 390, "height": 844})
        self.addCleanup(ctx.close)
        self.page = ctx.new_page()
        self.errors = []
        self.page.on("pageerror", lambda e: self.errors.append(str(e)))
        self.page.add_init_script("""localStorage.setItem("model", "ifs"); localStorage.setItem("chart", "msl");
          window.Capacitor = { Plugins: { App: { addListener: (n, f) => { window["on_" + n] = f; }, exitApp: () => { window.exited = true; } } } };""")
        self.url = f"http://127.0.0.1:{srv.server_port}/www/index.html?data=/site/"

    def tearDown(self):
        self.assertEqual(self.errors, [])

    def bundles(self, run, extra=0):
        d = self.root / "site/ifs" / run
        d.mkdir(parents=True, exist_ok=True)
        for s in STEPS:
            parts = {"msl": webp(100 + s + extra), "gz500": webp(200 + s + extra)}
            if extra:                                            # another order: old byte ranges point elsewhere
                parts = dict(reversed(parts.items()))
            (d / f"b_{s:03d}.bin").write_bytes(encode.pack(parts))

    def manifest(self):
        runs = [{"run": r, "steps": STEPS, "wpsh": {}, "rv": 1, "charts": ["msl", "gz500"], "bnd": 1, "ext": "webp"} for r in self.runs]
        charts = [{"id": c, "title": c, "domain": "default"} for c in ("msl", "gz500")]
        (self.root / "site/index.json").write_text(json.dumps({
            "schema_version": 2, "generated_utc": f"{dt.datetime.now(dt.timezone.utc):%Y-%m-%dT%H:%M:%S.%fZ}", "attribution": "test",
            "kst_offset_h": 9, "path": "{model}/{run}/{chart}_{step:03d}.png", "default_model": "ifs",
            "models": [{"id": "ifs", "label": "IFS", "title": "IFS", "attribution": "test", "charts": charts, "latest": runs[-1]["run"], "runs": runs}]}))

    def open(self):
        self.page.goto(self.url)
        self.shown(100)

    def shown(self, base):
        """The map on screen is the one of `base` + the step."""
        self.page.wait_for_function(
            "b => { const i = $('img-base'); return i.complete && i.naturalWidth === b + state.step && !$('viewer').classList.contains('failed'); }", arg=base)

    def test_opens_at_the_time_nearest_now(self):
        self.open()
        off = self.page.evaluate("Math.abs(currentValid() - Date.now()) / 3600e3")
        self.assertLessEqual(off, 3.01)
        self.assertEqual(self.page.evaluate("run().run"), self.runs[-1])
        self.assertRegex(self.page.inner_text("#valid-sub"), r"UTC · \+\d+h · 6시간 강수")
        self.assertTrue(self.page.is_visible("#valid-sub"))

    def test_failed_map_is_not_left_on_screen(self):
        self.open()
        s = STEPS[-1]
        self.page.evaluate("() => { pf.queue = []; bndHead.clear(); }")
        for r in self.runs:
            (self.root / f"site/ifs/{r}/b_{s:03d}.bin").write_bytes(b"broken")
        self.page.evaluate("s => { state.step = s; state.chart = 'gz500'; render(); }", s)
        self.page.wait_for_selector("#viewer.failed", state="attached")
        self.assertEqual(self.page.evaluate("getComputedStyle($('zoom')).visibility"), "hidden")
        self.assertIn("불러오지 못했어요", self.page.inner_text("#status"))
        self.page.evaluate("s => { state.step = s; render(); }", STEPS[-3])
        self.shown(200)

    def test_bundles_replaced_after_the_index_was_read(self):
        self.open()
        self.bundles(self.runs[-1], extra=300)                   # the 0.1 deg pass, same names
        self.page.evaluate("selectChart('gz500')")
        self.shown(500)

    def test_new_run_appears(self):
        self.open()
        self.runs.append(f"{self.new:%Y%m%d%H}")
        self.bundles(self.runs[-1])
        self.manifest()
        self.page.evaluate("() => { live.all = 0; return refreshLive(); }")
        self.assertEqual(self.page.evaluate("M().runs.map((r) => r.run)")[-1], self.runs[-1])
        self.assertEqual(self.page.evaluate("run().run"), self.runs[-2])         # the map being read stays

    def test_zoom_stays_on_the_same_map(self):
        self.open()
        self.page.evaluate("() => { $('zoom').style.transform = 'scale(2)'; selectChart('gz500'); }")
        self.shown(200)
        self.assertEqual(self.page.evaluate("$('zoom').style.transform"), "scale(2)")

    def test_android_back(self):
        self.open()
        for dlg in ("info-dlg", "snd-dlg"):
            self.page.evaluate("d => { $(d).showModal(); on_backButton(); }", dlg)
            self.assertFalse(self.page.evaluate("d => $(d).open", dlg))
            self.assertFalse(self.page.evaluate("!!window.exited"))
        self.page.evaluate("on_backButton()")
        self.assertTrue(self.page.evaluate("window.exited"))

    def test_short_slice_eviction_and_double_tap_zoom(self):
        self.open()
        ok = self.page.evaluate("""() => {
            if (isPng(new Uint8Array([1, 2])) || isWebp(new Uint8Array([1, 2]))) return false;
            for (let i = 0; i < BND_KEEP; i++) {
              const k = 'bnd:test/' + i + '#msl';
              loaded.add(k);
              bndBlob.set(k, Promise.resolve('blob:fake-' + i));
            }
            const cur = url(run().run, state.chart, state.step);
            bndBlob.delete(cur);
            bndSrc(cur);
            return !loaded.has('bnd:test/0#msl') && bndBlob.size <= BND_KEEP;
        }""")
        self.assertTrue(ok)
        box = self.page.locator("#viewer").bounding_box()
        cx, cy = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
        self.page.mouse.click(cx, cy)
        self.page.mouse.click(cx, cy)
        self.page.wait_for_timeout(350)
        self.assertIn("scale(2.5)", self.page.evaluate("$('zoom').style.transform"))
        self.assertTrue(self.page.evaluate("$('toast').hidden"))
        self.assertFalse(self.page.evaluate("$('snd-dlg').open"))

    def test_compare_dialog_error_stays_in_dialog(self):
        self.open()
        old_step = self.page.evaluate("(currentValid() - parseRun(M().runs[0].run)) / 3600e3")
        (self.root / f"site/ifs/{self.runs[0]}/b_{int(old_step):03d}.bin").write_bytes(b"short")
        self.page.evaluate("() => { pf.queue = []; bndHead.clear(); bndBlob.clear(); loaded.clear(); openCompare(); state.cmp.idx = 0; cmpRender(); }")
        self.page.wait_for_function("$('cmp-loading').textContent.includes('이미지를 불러오지 못했어요')")
        self.assertFalse(self.page.evaluate("$('cmp-loading').hidden"))
        self.assertEqual(self.page.inner_text("#status"), "")


if __name__ == "__main__":
    unittest.main()
