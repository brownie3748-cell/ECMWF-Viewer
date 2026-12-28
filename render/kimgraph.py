"""그래프 tab: KIMG (8 km) and KIML deterministic meteograms of the ENS cities (owner 2026-12-07), and GDPS ones (owner
2026-12-29) drawn from the city values its map run leaves in meta.json.

Only what the graphs need is fetched (owner: "only fetch data you need to draw"):
- KIMG (KMA API Hub nph-kim_nc_xy_txt2, group KIMG, nwp NE57): per step one small box around the cities for each of
  hgt 500, T 850 / 925, q 850 / 925 (data P) and t2m, prec_acc (data U). Text reply, measured 2026-12-07 (M8): rows
  "# j = k" south to north, X = lon * 12 + 1, Y = (lat + 90) * 12 + 0.5 (the reply's X / Y for 127.44 E 36.64 N and its
  box corner "lat1 = 32.9" for Y 1475 fit only this latitude offset).
- KIML (getKIMLdapsUnisAll, single-level Korea grid, 1 km): temp and prec (rain accumulated from the run start, mm) every
  3 h, one whole grid per request, about 2 MB (measured). dataTypeCd rain is all zeros, also in a wet window
  (measured 2026-12-07, M8), so it is not used. Its grid is KMA's Lambert conformal grid (30 / 60 N, 126 E / 38 N origin at x0, y0
  km from the first point; rows south to north, an assumption checked against KIMG in the job log).

Graphs: graphs/<model>/<run>/<chart>_<city>.<ext>, listed in graphs/index.json; the app draws them in the 그래프 tab
with the observed line. KMA usage goes to _ops/kmagraph-<KST day>.json (read by the other KMA jobs).
`python -m render kimgraph` runs hourly in tcomp.yml.
"""

from __future__ import annotations

import concurrent.futures as cf
import datetime as dt
import json
import logging
import math
import os
import pathlib
import re
import tempfile
import threading
import time

import numpy as np
import requests

from . import ens
from .gefs import bilinear

log = logging.getLogger(__name__)
KST = dt.timedelta(hours=9)
XY_URL = "https://apihub.kma.go.kr/api/typ01/cgi-bin/url/nph-kim_nc_xy_txt2"
PT_URL = "https://apihub.kma.go.kr/api/typ01/cgi-bin/url/nph-kim_nc_pt_txt2"
KIML_URL = "https://apihub.kma.go.kr/api/typ02/openApi/KIMModelInfoService/getKIMLdapsUnisAll"
# KIMG fields: (data, name, level) -> series key, unit change
KIMG_FIELDS = {("P", "hgt", 500): ("z500", 0.0), ("P", "T", 850): ("t850", -273.15), ("P", "T", 925): ("t925", 0.0),
               ("P", "q", 850): ("q850", 0.0), ("P", "q", 925): ("q925", 0.0), ("U", "t2m", 0): ("t2m", -273.15),
               ("U", "prec_acc", 0): ("tp", 0.0)}


class Hub:
    """KMA API Hub requests with retries and this job's own usage count."""

    def __init__(self, cfg: dict, usage: dict):
        self.c = cfg["kimgraph"]
        self.key = os.environ.get("KMA_APIHUB_KEY", "")
        self.usage = usage
        self._lock = threading.Lock()
        self._local = threading.local()

    def _session(self) -> requests.Session:
        s = getattr(self._local, "session", None)
        if s is None:
            s = self._local.session = requests.Session()
        return s

    def get(self, url: str, params: dict) -> bytes:
        last = None
        s = self._session()
        for i in range(self.c["retries"]):
            try:
                r = s.get(url, params=dict(params, authKey=self.key), timeout=self.c["timeout_s"])
                with self._lock:
                    self.usage["calls"] += 1
                    self.usage["bytes"] += len(r.content)
                if r.status_code == 200:
                    return r.content
                last = f"HTTP {r.status_code}"
            except Exception as e:  # noqa: BLE001
                with self._lock:
                    self.usage["calls"] += 1
                last = type(e).__name__
            time.sleep(3 * (i + 1))
        raise RuntimeError(f"{url.rsplit('/', 1)[-1]}: {last}")


# ------------------------------------------------------------------ graphs from a map model's own fields (GDPS)
def from_maps(cfg: dict) -> bool:
    return bool(cfg.get("kimgraph", {}).get(cfg.get("model_id"), {}).get("from_maps"))


def point_series(cfg: dict, F) -> dict[str, dict[str, float]]:
    """{city: {series key: value}} of one rendered step, in the units of the KIMG series (bilinear)."""
    out: dict = {}
    for p in ens.graph_points(cfg):
        row = {}
        for key, field, off, scale in (("z500", ("gh", 500), 0.0, 1.0), ("t850", ("t", 850), -273.15, 1.0),
                                       ("t925", ("t", 925), 0.0, 1.0), ("q850", ("q", 850), 0.0, 1.0),
                                       ("q925", ("q", 925), 0.0, 1.0), ("t2m", ("2t", 0), -273.15, 1.0),
                                       ("tp", ("tp", 0), 0.0, 1000.0)):
            if field in F.data:
                v = bilinear(F[field], F.lat, F.lon, p["lat"], p["lon"]) * scale + off
                if np.isfinite(v):
                    row[key] = round(v, 6 if key.startswith("q") else 2)
        out[p["id"]] = row
    return out


# ------------------------------------------------------------------ KIMG
def kimg_box(points: list[dict]) -> tuple[int, int, int, int]:
    xs = [p["lon"] * 12 + 1 for p in points]
    ys = [(p["lat"] + 90) * 12 + 0.5 for p in points]
    return math.floor(min(xs)) - 1, math.floor(min(ys)) - 1, math.ceil(max(xs)) + 1, math.ceil(max(ys)) + 1


def parse_xy(text: str) -> np.ndarray:
    """Rows of a nph-kim_nc_xy_txt2 reply (south to north); values <= -900 are missing."""
    head = re.search(r"i\s*=\s*(\d+),\s*j\s*=\s*(\d+)", text)
    if not head:
        raise ValueError("no grid header: " + text[:200].replace("\n", " "))
    ni, nj = int(head.group(1)), int(head.group(2))
    rows, cur = [], None
    for line in text.splitlines():
        if line.startswith("# j"):
            cur = []
            rows.append(cur)
        elif cur is not None and line.strip() and not line.startswith("#"):
            cur += [float(v) for v in line.split()]
    a = np.array([r[:ni] for r in rows[:nj]], dtype=np.float64)
    if a.shape != (nj, ni):
        raise ValueError(f"grid {a.shape} != {(nj, ni)}")
    a[a <= -900] = np.nan
    return a


def kimg_at(a: np.ndarray, box, lat: float, lon: float) -> float | None:
    fx, fy = lon * 12 + 1 - box[0], (lat + 90) * 12 + 0.5 - box[1]
    i, j = int(fx), int(fy)
    if not (0 <= i < a.shape[1] - 1 and 0 <= j < a.shape[0] - 1):
        return None
    dx, dy = fx - i, fy - j
    v = (1 - dy) * ((1 - dx) * a[j, i] + dx * a[j, i + 1]) + dy * ((1 - dx) * a[j + 1, i] + dx * a[j + 1, i + 1])
    return float(v) if np.isfinite(v) else None


def kimg_ready(hub: Hub, run: dt.datetime, last: int, p: dict) -> bool:
    """The run's last step has a 2 m T at one city (a ~1 kB request)."""
    try:
        t = hub.get(PT_URL, {"group": "KIMG", "nwp": "NE57", "data": "U", "name": "t2m", "tmfc": f"{run:%Y%m%d%H}",
                             "hf": last, "disp": "A", "help": 0, "lat": p["lat"], "lon": p["lon"]}).decode("utf-8", "replace")
    except RuntimeError:
        return False
    return bool(re.search(r"^\d{10}\s+\d{10}\s", t, re.M))


def kimg_series(cfg: dict, hub: Hub, run: dt.datetime, steps: list[int], points: list[dict]) -> dict:
    box = kimg_box(points)
    jobs = [(s, f) for s in steps for f in KIMG_FIELDS]

    def one(job):
        s, (data, name, level) = job
        q = {"group": "KIMG", "nwp": "NE57", "data": data, "name": name, "map": "S", "sub": ",".join(map(str, box)),
             "tmfc": f"{run:%Y%m%d%H}", "hf": s, "disp": "A", "help": 0, "level": level}
        try:
            return job, parse_xy(hub.get(XY_URL, q).decode("utf-8", "replace"))
        except (RuntimeError, ValueError) as e:         # HTTP 504 etc.: a gap in the graph, not a lost run
            log.warning("kimg %s +%d %s: %s", f"{run:%Y%m%d%H}", s, f[1], str(e)[:100])
            return job, None

    out: dict = {p["id"]: {} for p in points}
    failed = 0
    with cf.ThreadPoolExecutor(cfg["kimgraph"]["parallel"]) as ex:
        for (s, f), a in ex.map(one, jobs):
            if a is None:
                failed += 1
                continue
            key, add = KIMG_FIELDS[f]
            for p in points:
                v = kimg_at(a, box, p["lat"], p["lon"])
                if v is not None:
                    out[p["id"]].setdefault(s, {})[key] = round(v + add, 5)
    if failed > cfg["kimgraph"]["kimg"]["max_failed_share"] * len(jobs):
        raise RuntimeError(f"{failed} of {len(jobs)} requests failed")     # too many gaps: the next hour tries again
    return out


# ------------------------------------------------------------------ KIML
def lcc_xy(lat: float, lon: float, x0: float, y0: float, grid_km: float) -> tuple[float, float]:
    """KMA Lambert conformal grid (Re 6371.00877 km, 30 / 60 N, origin 126 E 38 N at x0, y0 km): 0-based x, y."""
    d = math.pi / 180
    re_ = 6371.00877 / grid_km
    s1, s2, olon, olat = 30 * d, 60 * d, 126 * d, 38 * d
    sn = math.log(math.cos(s1) / math.cos(s2)) / math.log(math.tan(math.pi / 4 + s2 / 2) / math.tan(math.pi / 4 + s1 / 2))
    sf = math.tan(math.pi / 4 + s1 / 2) ** sn * math.cos(s1) / sn
    ro = re_ * sf / math.tan(math.pi / 4 + olat / 2) ** sn
    ra = re_ * sf / math.tan(math.pi / 4 + lat * d / 2) ** sn
    th = (lon * d - olon) * sn
    return ra * math.sin(th) + x0 / grid_km, ro - ra * math.cos(th) + y0 / grid_km


def parse_kiml(raw: bytes) -> dict:
    item = json.loads(raw)["response"]["body"]["items"]["item"][0]
    nx, ny = int(item["xdim"]), int(item["ydim"])
    v = np.fromstring(item["value"], dtype=np.float64, sep=",", count=nx * ny)
    if v.size != nx * ny:
        raise ValueError(f"kiml grid {v.size} != {nx * ny}")
    v[v <= -90] = np.nan
    return {"a": v.reshape(ny, nx), "x0": float(item["x0"]), "y0": float(item["y0"]),
            "grid": float(item.get("gridKm", 1.0))}


def kiml_at(g: dict, lat: float, lon: float) -> float | None:
    x, y = lcc_xy(lat, lon, g["x0"], g["y0"], g["grid"])
    i, j = int(round(x)), int(round(y))
    a = g["a"]
    if not (0 <= i < a.shape[1] and 0 <= j < a.shape[0]):
        return None
    v = a[j, i]
    return float(v) if np.isfinite(v) else None


def kiml_series(cfg: dict, hub: Hub, run: dt.datetime, points: list[dict]) -> dict:
    c = cfg["kimgraph"]["kiml"]
    base = f"{run + KST:%Y%m%d%H}00"                  # baseTime is KST (a run is available hours after it, measured)
    hours = range(0, c["max_lead_h"] + 1, c["step_h"])
    jobs = [("temp", h) for h in hours] + [("prec", h) for h in hours if h > 0]

    def one(job):
        code, h = job
        raw = hub.get(KIML_URL, {"baseTime": base, "leadHour": h, "dataTypeCd": code, "dataType": "JSON"})
        return job, parse_kiml(raw)

    out: dict = {p["id"]: {0: {"tp": 0.0}} for p in points}
    with cf.ThreadPoolExecutor(cfg["kimgraph"]["parallel"]) as ex:
        for (code, h), g in ex.map(one, jobs):
            for p in points:
                v = kiml_at(g, p["lat"], p["lon"])
                if v is None:
                    continue
                if code == "temp":
                    out[p["id"]].setdefault(h, {})["t2m"] = round(v, 2)
                else:                                       # accumulated rain since the run start, mm
                    out[p["id"]].setdefault(h, {})["tp"] = round(max(0.0, v), 2)
    return out


# ------------------------------------------------------------------ job
def usage_key(day: str) -> str:
    return f"_ops/kmagraph-{day}.json"


def _draw(cfg: dict, st, have: dict, run_time: dt.datetime, series: dict, mc: dict, clim: dict) -> dict:
    """Draw one run's graphs, store them and add the run to the model's index entry `have`."""
    c, rs = cfg["kimgraph"], f"{run_time:%Y%m%d%H}"
    with tempfile.TemporaryDirectory() as t:
        res = ens.render_det(cfg, run_time, series, mc["model_label"], mc["credit"], clim, pathlib.Path(t))
        st.check_budget(len(res["charts"]) + 2)
        for cid in res["charts"]:
            st.put_bytes(f"{c['prefix']}{have['id']}/{rs}/{cid}.{res['ext']}",
                         (pathlib.Path(t) / f"{cid}.{res['ext']}").read_bytes(), cfg["storage"]["image_cache_control"])
    have["runs"].append({"run": rs, "ext": res["ext"], "charts": res["charts"], "geom": res["geom"],
                         "end_step": max((s for row in series.values() for s in row), default=0)})
    return res


def _prune(cfg: dict, st, have: dict, keep: int) -> bool:
    have["runs"].sort(key=lambda r: r["run"])
    old = have["runs"][:-keep]
    for r in old:
        st.delete_keys([f"{cfg['kimgraph']['prefix']}{have['id']}/{r['run']}/{cid}.{r['ext']}" for cid in r["charts"]], {})
    have["runs"] = have["runs"][-keep:]
    return bool(old)


def _from_maps(cfg: dict, st, mid: str, mc: dict, have: dict, clim: dict, lines: list) -> bool:
    """Graphs of the model's finished map runs that have none yet, from the city values in their meta.json."""
    man = {m["id"]: m for m in (st.get_json("index.json") or {}).get("models", [])}
    done, changed = {r["run"] for r in have["runs"]}, False
    for e in man.get(mid, {}).get("runs", [])[-mc["keep_runs"]:]:
        rs = e["run"]
        if e.get("partial") or rs in done:
            continue
        gs = (st.get_json(f"{mid}/{rs}/meta.json") or {}).get("gs") or {}
        series: dict = {}
        for step, cities in gs.items():
            for city, vals in cities.items():
                series.setdefault(city, {})[int(step)] = vals
        if not series:
            continue
        res = _draw(cfg, st, have, dt.datetime.strptime(rs, "%Y%m%d%H"), series, mc, clim)
        lines.append(f"- {mid} {rs}: {len(res['charts'])} graphs from the map run")
        changed = True
    return changed


def run(cfg: dict, st, now: dt.datetime | None = None) -> list[str]:
    from . import kim
    c = cfg["kimgraph"]
    now = now or dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    day = kim.kst_day()
    usage = st.get_json(usage_key(day)) or {}
    if usage.get("day") != day:
        usage = {"day": day, "calls": 0, "bytes": 0}
    saved_calls = usage["calls"]
    other = st.get_json(f"_ops/kma-{day}.json") or {}
    other_dfs = st.get_json(f"_ops/kmadfs-{day}.json") or {}
    used_other = sum(x.get("bytes", 0) for x in (other, other_dfs) if x.get("day") == day)
    calls_other = sum(x.get("calls", 0) for x in (other, other_dfs) if x.get("day") == day)
    hub = Hub(cfg, usage)
    points = ens.graph_points(cfg)
    idx = st.get_json(c["prefix"] + "index.json") or {}
    models = {m["id"]: m for m in idx.get("models", [])}
    clim = st.get_json(cfg["clim"]["key"]) or {}
    lines, changed = [], False
    for mid in ("kimg", "kiml"):
        mc = c[mid]
        have = models.setdefault(mid, {"id": mid, "label": mc["label"], "runs": []})
        have["label"] = mc["label"]
        done = {r["run"] for r in have["runs"]}
        for back in range(0, 49, 6):                    # newest run first, at most 2 days back
            rt = (now - dt.timedelta(hours=back)).replace(minute=0, second=0, microsecond=0)
            rt = rt.replace(hour=rt.hour - rt.hour % 6)
            if rt.hour not in mc["run_hours"] or (now - rt).total_seconds() < mc["min_age_h"] * 3600:
                continue
            rs = f"{rt:%Y%m%d%H}"
            if rs in done:
                break                                  # newest available run already drawn
            if usage["bytes"] + used_other + mc["est_bytes"] > cfg["kma_quota"]["max_bytes_per_day"] or \
                    usage["calls"] + calls_other + mc["est_calls"] > cfg["kma_quota"]["max_calls_per_day"]:
                lines.append(f"- {mid} {rs}: skipped, KMA daily guard (this job {usage['bytes'] / 1e6:.0f} MB, "
                             f"others {used_other / 1e9:.2f} GB, estimated)")
                break
            t0, b0, c0 = time.monotonic(), usage["bytes"], usage["calls"]
            try:
                if mid == "kimg":
                    if not kimg_ready(hub, rt, mc["steps"][-1], points[0]):
                        lines.append(f"- kimg {rs}: not complete yet")
                        continue
                    series = kimg_series(cfg, hub, rt, mc["steps"], points)
                else:
                    series = kiml_series(cfg, hub, rt, points)
            except Exception as e:  # noqa: BLE001        # e.g. not published yet: the next hour tries again
                lines.append(f"- {mid} {rs}: {str(e)[:160]}")
                if usage["calls"] != saved_calls:
                    st.check_budget(1)
                    st.put_bytes(usage_key(day), json.dumps(usage).encode(), "no-cache")
                    saved_calls = usage["calls"]
                continue
            res = _draw(cfg, st, have, rt, series, mc, clim)
            cj = series.get("cheongju", {})
            changed = True
            lines.append(f"- {mid} {rs}: {len(res['charts'])} graphs, {usage['calls'] - c0} calls, "
                         f"{(usage['bytes'] - b0) / 1e6:.1f} MB from the hub, {time.monotonic() - t0:.0f} s (measured); "
                         f"Cheongju t2m +0..: {[cj.get(s, {}).get('t2m') for s in sorted(cj)[:4]]}")
            break
        changed = _prune(cfg, st, have, c["keep_runs"]) or changed
    for mid, mc in c.items():                            # graphs from a map model's run (GDPS)
        if not (isinstance(mc, dict) and mc.get("from_maps")):
            continue
        have = models.setdefault(mid, {"id": mid, "label": mc["label"], "runs": []})
        have.update(label=mc["label"], attribution=mc["attribution"])
        try:
            changed = _from_maps(cfg, st, mid, mc, have, clim, lines) or changed
        except Exception as e:  # noqa: BLE001
            lines.append(f"- {mid}: {str(e)[:160]}")
        changed = _prune(cfg, st, have, mc["keep_runs"]) or changed
    if usage["calls"] != saved_calls:
        st.check_budget(1)
        st.put_bytes(usage_key(day), json.dumps(usage).encode(), "no-cache")
    if changed or not idx:
        st.check_budget(1)
        doc = {"schema": 1, "generated_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
               "models": [models[m] for m in ("kimg", "kiml", "gdps") if m in models]}
        st.put_bytes(c["prefix"] + "index.json", json.dumps(doc, separators=(",", ":")).encode(), "no-cache, max-age=0")
    lines.append(f"- KMA API Hub today (this job): {usage['calls']} calls, {usage['bytes'] / 1e6:.1f} MB")
    return lines
