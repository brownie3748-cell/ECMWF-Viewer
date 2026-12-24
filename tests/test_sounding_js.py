"""The app's sounding maths and map position helpers (app/www/app.js), run with node (skipped without it).
Reference values: MetPy 1.7 (CAPE, LI, LCL; offline check, not a dependency) and cartopy for the map position."""

import json
import pathlib
import shutil
import subprocess
import unittest

from render import config, plot

APP = (pathlib.Path(__file__).resolve().parents[1] / "app/www/app.js").read_text(encoding="utf-8")
CFG = config.load()


def block(start: str, end: str) -> str:
    a = APP.index(start)
    return APP[a:APP.index(end, a)]


def node(code: str):
    r = subprocess.run(["node", "-e", code], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def sounding_vars():
    from render import sounding
    return sounding.layout(CFG)


def lev(p, t, td, u, v, gh):
    return dict(p=p, t=t, td=td, u=u, v=v, gh=gh)


SUMMER = dict(sp=1005., t2=303.15, td2=297.15, u10=2., v10=1., lev=[
    lev(925, 297.0, 294.0, 5, 2, 770), lev(850, 292.5, 289.5, 8, 3, 1470), lev(700, 282.0, 277.0, 10, 4, 3120),
    lev(500, 266.5, None, 15, 5, 5900), lev(300, 243.0, None, 25, 5, 9650), lev(200, 219.0, None, 30, 5, 12350)])
WINTER = dict(sp=1014., t2=276.4, td2=272.1, u10=2.5, v10=-.2, lev=[
    lev(925, 271.06, 268.38, 12.8, -3.6, 826), lev(850, 265.18, 263.44, 15.6, -2.6, 1490.5),
    lev(700, 261.54, 240.72, 31, -5.2, 2989), lev(500, 245.92, None, 46.8, -5.7, 5493.5),
    lev(300, 228.82, None, 67, 8.4, 9011), lev(200, 225.86, None, 69.5, 12, 11712.5)])


@unittest.skipUnless(shutil.which("node"), "node not installed")
class SoundingMath(unittest.TestCase):
    def test_indices(self):
        math = block("// <sounding-math>", "// </sounding-math>")
        out = node(math + f"\nconst P={json.dumps({'s': SUMMER, 'w': WINTER})};const o={{}};"
                   "for(const k in P){const a=analyse(P[k]);o[k]={cape:a.cape,cin:a.cin,li:a.li,k:a.k,tt:a.tt,"
                   "lcl:a.sb.lcl.p,lclAgl:a.lclAgl,frz:a.frz&&a.frz.gpm,lfc:a.sb.lfc};}console.log(JSON.stringify(o));")
        s, w = out["s"], out["w"]
        self.assertAlmostEqual(s["cape"], 2952, delta=20)             # MetPy 2952, 5 hPa steps, virtual temperature, dry above 700 hPa
        self.assertAlmostEqual(s["cin"], -11.15, delta=0.3)           # MetPy -11.15
        self.assertAlmostEqual(s["li"], -7.0, delta=0.3)              # MetPy -7.00
        self.assertAlmostEqual(s["lcl"], 921, delta=2)                # MetPy 921
        self.assertAlmostEqual(s["k"], 37.35, delta=0.1)              # by hand
        self.assertAlmostEqual(s["tt"], 49.0, delta=0.1)
        self.assertIsNotNone(s["lfc"])
        self.assertEqual(w["cape"], 0)                                # cold dry winter air: no CAPE
        self.assertAlmostEqual(w["li"], 13.0, delta=0.3)              # MetPy 13.02
        self.assertAlmostEqual(w["k"], -11.27, delta=0.05)
        self.assertAlmostEqual(w["tt"], 36.78, delta=0.05)
        self.assertTrue(400 < w["frz"] < 700)                         # 0 C level between ground and 925 hPa

    def test_cape_under_a_lid(self):
        """A thin positive layer under a lid is not the LFC: the area above the lid is the CAPE, the lid is CIN."""
        math = block("// <sounding-math>", "// </sounding-math>")
        out = node(math + """
const tk=303.15, tdk=296.15, path=capeCin([{p:1000,t:300},{p:200,t:220}],1000,tk,tdk).path;
const r0=mixr(1000,tdk-273.15), lcl=lclOf(tk,tdk,1000).p;            // d: how much warmer the parcel is, virtual temperature
const env=(ds)=>ds.map(([p,d])=>{const t=interpLn(path,p,"t");return {p,t:t-d,tv:virt(t,p>=lcl?r0:mixr(p,t-273.15))-d};});
const run=(ds)=>{const r=capeCin(env(ds),1000,tk,tdk);return [r.cape,r.cin,r.lfc,r.el];};
const up=[[700,4],[500,7],[300,6],[200,-3]];
console.log(JSON.stringify({lid:run([[1000,0],[925,.6],[900,.3],[850,-2.5],[800,-.5],...up]),
  open:run([[1000,0],[925,.6],[900,.3],[850,1],[800,2],...up])}));""")
        cape, cin, lfc, el = out["lid"]
        self.assertTrue(1700 < cape < 2000, cape)                   # 0 before 2026-12-24
        self.assertTrue(-60 < cin < -10, cin)
        self.assertTrue(700 < lfc < 800, lfc)
        self.assertTrue(200 < el < 300, el)
        cape, cin, lfc, _ = out["open"]
        self.assertGreater(cape, out["lid"][0])
        self.assertEqual(cin, 0)
        self.assertGreater(lfc, 890)

    def test_run_age(self):
        """The newest run is late once the next one should have been out (gap between runs + 11 h)."""
        code = block("function parseRun", "function addH") + block("// <run-age>", "// </run-age>")
        out = node(code + """
const at=(s)=>parseRun(s).getTime(), six=["2026122306","2026122312","2026122318"], half=["2026122300","2026122312"];
console.log(JSON.stringify([runAge(six,at("2026122410")),runAge(six,at("2026122412")),runAge(half,at("2026122410")),
  runAge(half,at("2026122412")),runAge(["2026122318"],at("2026122416"))]));""")
        self.assertEqual([x["late"] for x in out], [False, True, False, True, False])
        self.assertEqual([x["h"] for x in out], [16, 18, 22, 24, 22])

    def test_sonde_profile(self):
        """A radiosonde file is reduced to the surface and the model's levels; Td is not interpolated across a gap."""
        code = ("const KT0=273.15,D2R=Math.PI/180;" + block("// <sonde-math>", "// </sonde-math>")
                + "const raw={p:[1000,925,900,850,700,500,400,300,200],gh:[100,770,null,1470,3120,5900,null,9650,12350],"
                "t:[10,5,null,0,-8,-25,-38,-52,-56],td:[8,4,null,-2,-12,-30,null,null,null],"
                "wd:[270,270,null,270,180,90,null,0,0],ws:[10,10,null,10,10,10,null,20,20]};"
                "const b=sondeBuild(raw,[925,850,700,500,300,200]);"
                "console.log(JSON.stringify({sp:b.pr.sp,t2:b.pr.t2,td2:b.pr.td2,u10:b.pr.u10,v10:b.pr.v10,"
                "lev:b.pr.lev.map(l=>[l.p,l.t,l.td,l.u,l.v,l.gh]),n:b.pts.length}));")
        o = node(code)
        self.assertEqual((o["sp"], o["n"]), (1000, 9))
        self.assertAlmostEqual(o["t2"], 283.15)
        self.assertAlmostEqual(o["u10"], 10.0, places=6)            # west wind: u > 0, v = 0
        self.assertAlmostEqual(o["v10"], 0.0, places=6)
        lev = {l[0]: l for l in o["lev"]}
        self.assertEqual(sorted(lev), [200, 300, 500, 700, 850, 925])
        self.assertAlmostEqual(lev[850][2], 271.15)                 # Td at a reported level
        self.assertIsNone(lev[300][2])                              # no Td above 500 hPa
        self.assertAlmostEqual(lev[500][3], -10.0, places=6)        # east wind: u < 0
        self.assertAlmostEqual(lev[700][4], 10.0, places=6)         # south wind: v > 0
        self.assertEqual(lev[300][5], 9650)

    def test_legacy_file_layout(self):
        """Files rendered before the dew point reached 200 hPa (32 planes) are read with their own layout."""
        vars_ = sounding_vars()
        code = (block("function sndVars", "function sndProfile") + f"const sc={{vars:{json.dumps(vars_)}}};"
                "const a=sndVars(sc,sc.vars.length), b=sndVars(sc,sc.vars.length-3);let e='';"
                "try{sndVars(sc,7)}catch(x){e=x.message}"
                "console.log(JSON.stringify({a:a.length,b:b,e}));")
        o = node(code)
        self.assertEqual(o["a"], len(vars_))
        self.assertEqual(len(o["b"]), 32)
        self.assertNotIn("td300", o["b"])
        self.assertIn("td700", o["b"])
        self.assertEqual(o["b"][:12], vars_[:12])                   # the planes before td500 keep their place
        self.assertEqual(o["e"], "unknown layout")

    def test_map_position(self):
        helpers = block("const D2R = Math.PI / 180;", "// the part of the screen")
        g = plot.map_layout(CFG, "default")
        geom = plot.domain_geometry(CFG["domains"]["default"])
        x0, x1, y0, y1 = g["extent"]
        pts = [(127.0, 37.5), (123.0, 32.0), (132.0, 40.0), (135.0, 45.0)]
        out = node(helpers + f"\nconst m={json.dumps(g)};const o=[];for(const [lo,la] of {json.dumps(pts)}){{"
                   "const q=lonLatToMap(m,lo,la),b=mapToLonLat(m,q.u,q.v);o.push([q.u,q.v,b.lon,b.lat]);}"
                   "console.log(JSON.stringify(o));")
        for (lo, la), (u, v, blo, bla) in zip(pts, out):
            xy = geom["crs"].transform_point(lo, la, plot.PC)
            self.assertAlmostEqual(u, (xy[0] - x0) / (x1 - x0), places=6)       # same as cartopy
            self.assertAlmostEqual(v, (y1 - xy[1]) / (y1 - y0), places=6)
            self.assertAlmostEqual(blo, lo, places=6)                            # and back
            self.assertAlmostEqual(bla, la, places=6)
        wide = plot.map_layout(CFG, "wide")
        q = node(helpers + f"\nconst q=lonLatToMap({json.dumps(wide)},130,30);console.log(JSON.stringify(q));")
        self.assertAlmostEqual(q["u"], (130 - 100) / 80, places=6)


if __name__ == "__main__":
    unittest.main()
