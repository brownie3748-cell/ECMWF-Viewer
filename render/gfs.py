"""NOAA GFS 0.25 deg source: NOMADS grib filter (region cut on the server), AWS open-data bucket as fallback.

Measured (M11, GitHub runner, 2026-12-17): the app's field set cut to the read region is ~8.5 MB per step
(global: 44 MB), one request takes ~1.5 s, 60 requests in a row were all accepted, a run's files appear ~4 h
after the cycle (f000..f384 of the 06Z run were still 404 at 3 h).

Same interface as sources.Sources / kim.KimSource (run_complete, fetch_step). Each step is written as an .npz of
(name, level) -> field on the regular lat/lon grid of the read region, which render.grib.read already accepts;
names are the app's (IFS) ones: msl, sp, 2t, 2d, 10u, 10v, tp (m, accumulated from the run start), csnow (share of the
chart's precipitation window with snow, 0..1; the msl chart's snow area), and
gh/t/u/v/q/r on pressure levels.
"""

from __future__ import annotations

import datetime as dt
import logging
import pathlib
import re
import tempfile
import time

import numpy as np
import requests

from . import fetch

log = logging.getLogger(__name__)

NOMADS = "https://nomads.ncep.noaa.gov/cgi-bin/filter_gfs_0p25.pl"
AWS = "https://noaa-gfs-bdp-pds.s3.amazonaws.com"
TIMEOUT = 90
ATTEMPTS = 4
SINGLE = {"prmsl": "msl", "sp": "sp", "2t": "2t", "2d": "2d", "10u": "10u", "10v": "10v"}
PL_NAMES = ("gh", "t", "u", "v", "q", "r")


def is_gfs(cfg: dict) -> bool:
    return cfg["data"].get("source") == "gfs"


def target_grid(cfg: dict) -> tuple[np.ndarray, np.ndarray]:
    r, s = cfg["data"]["read_region"], cfg["data"]["grid_deg"]
    lat = np.round(np.arange(r["lat_min"], r["lat_max"] + s / 2, s), 6)
    lon = np.round(np.arange(r["lon_min"], r["lon_max"] + s / 2, s), 6)
    return lat, lon


def read_fields(path, cfg: dict) -> dict:
    """{(name, level): float32 [lat ascending, lon ascending]} of the GRIB messages in `path`, cropped to the read
    region (works for the region-cut NOMADS file and for a global file). Messages the app does not use are skipped;
    precipitation is the accumulation from the run start (stepRange "0-N", GFS also sends "N-6 to N" ones)."""
    import eccodes

    r = cfg["data"]["read_region"]
    levels = {int(x) for x in cfg["gfs"]["levels"]}
    out: dict = {}
    with open(path, "rb") as fh:
        while True:
            h = eccodes.codes_grib_new_from_file(fh)
            if h is None:
                break
            try:
                short, tol = eccodes.codes_get(h, "shortName"), eccodes.codes_get(h, "typeOfLevel")
                lev = int(eccodes.codes_get(h, "level"))
                if tol == "isobaricInhPa":
                    key = (short, lev) if short in PL_NAMES and lev in levels else None
                elif short == "tp":
                    key = ("tp", 0) if str(eccodes.codes_get(h, "stepRange")).startswith("0-") else None
                elif short == "csnow":              # 6 h average of the categorical snow flag = share of the window with snow
                    key = ("csnow", 0) if eccodes.codes_get(h, "stepType") == "avg" else None
                else:
                    key = (SINGLE[short], 0) if short in SINGLE and tol in ("meanSea", "surface", "heightAboveGround") else None
                if key is None:
                    continue
                ni, nj = eccodes.codes_get(h, "Ni"), eccodes.codes_get(h, "Nj")
                lat = eccodes.codes_get_array(h, "latitudes").reshape(nj, ni)[:, 0]
                lon = eccodes.codes_get_array(h, "longitudes").reshape(nj, ni)[0, :] % 360.0
                v = eccodes.codes_get_values(h).reshape(nj, ni).astype(np.float32)
            finally:
                eccodes.codes_release(h)
            if key == ("tp", 0):
                v = v / 1000.0                                   # kg m-2 (mm) -> m, the IFS unit used downstream
            if lat[0] > lat[-1]:
                lat, v = lat[::-1], v[::-1]
            order = np.argsort(lon)
            lon, v = lon[order], v[:, order]
            iy = np.where((lat >= r["lat_min"] - 1e-6) & (lat <= r["lat_max"] + 1e-6))[0]
            ix = np.where((lon >= r["lon_min"] - 1e-6) & (lon <= r["lon_max"] + 1e-6))[0]
            out[key] = v[np.ix_(iy, ix)]
    return out


class GfsSource:
    """Downloads GFS steps; every call tries NOMADS first, then the AWS bucket (global file by byte range)."""

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.g = cfg["gfs"]
        self.lat, self.lon = target_grid(cfg)
        self.s = requests.Session()
        self._tp: dict = {}                       # (run, step) -> tp array: a precipitation window needs no new request
        self._cs: dict = {}                       # (run, step) -> CSNOW as sent (average since the last 6 h reset)

    # ------------------------------------------------------------------ requests
    def _params(self, run, step, names, levels, box=True) -> dict:
        p = {"dir": f"/gfs.{run:%Y%m%d}/{run:%H}/atmos", "file": f"gfs.t{run:%H}z.pgrb2.0p25.f{step:03d}"}
        p.update({f"var_{n}": "on" for n in names})
        p.update({f"lev_{lv}": "on" for lv in levels})
        r = self.cfg["data"]["read_region"]
        if box:
            p.update(subregion="", leftlon=r["lon_min"], rightlon=r["lon_max"], toplat=r["lat_max"], bottomlat=r["lat_min"])
        return p

    def _get(self, url: str, params=None, headers=None) -> bytes:
        last = None
        for attempt in range(ATTEMPTS):
            try:
                r = self.s.get(url, params=params, headers=headers, timeout=TIMEOUT)
                if r.status_code in (200, 206) and r.content[:4] == b"GRIB":
                    return r.content
                last = RuntimeError(f"HTTP {r.status_code}: {r.content[:100]!r}")
                if r.status_code == 404:
                    break                                         # not published (yet): no point retrying
            except requests.RequestException as e:
                last = e
            time.sleep(min(20, 3 * 2 ** attempt))
        raise RuntimeError(f"GFS request failed ({last!r})")

    def _nomads(self, run, step, tp_only: bool) -> bytes:
        names, levels = (["APCP"], ["surface"]) if tp_only else (self.g["vars"], self.g["nomads_levels"])
        return self._get(NOMADS, self._params(run, step, names, levels))

    def _aws(self, run, step, tp_only: bool) -> bytes:
        base = f"{AWS}/gfs.{run:%Y%m%d}/{run:%H}/atmos/gfs.t{run:%H}z.pgrb2.0p25.f{step:03d}"
        idx = requests.get(base + ".idx", timeout=TIMEOUT)
        if idx.status_code != 200:
            raise RuntimeError(f"AWS idx HTTP {idx.status_code}")
        lines = idx.text.splitlines()
        want = re.compile(self.g["aws_tp_pattern"] if tp_only else self.g["aws_pattern"])
        spans = []
        for i, ln in enumerate(lines):
            if want.search(ln):
                a = int(ln.split(":")[1])
                b = int(lines[i + 1].split(":")[1]) - 1 if i + 1 < len(lines) else ""
                if spans and spans[-1][1] == a - 1 and b != "":
                    spans[-1][1] = b                              # neighbouring messages: one range
                else:
                    spans.append([a, b])
        if not spans:
            raise RuntimeError("AWS idx has none of the fields")
        return b"".join(self._get(base, headers={"Range": f"bytes={a}-{b}"}) for a, b in spans)

    # ------------------------------------------------------------------ Sources interface
    def run_complete(self, run: dt.datetime) -> str | None:
        """Complete when the last step's MSLP downloads (a tiny request); not asked before min_age_h."""
        if run.hour not in self.cfg["data"].get("run_hours", [0, 6, 12, 18]):
            return None
        age_h = (dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) - run).total_seconds() / 3600
        if age_h < self.g["min_age_h"]:
            return None
        last = self.cfg["data"]["max_step_main"] if run.hour in (0, 12) else self.cfg["data"]["max_step_short"]
        p = self._params(run, last, ["PRMSL"], ["mean_sea_level"])
        p.update(leftlon=120, rightlon=121, toplat=36, bottomlat=35)      # a few points: ~1 KB
        try:
            r = self.s.get(NOMADS, params=p, timeout=TIMEOUT)
            if r.status_code == 200 and r.content[:4] == b"GRIB":
                return "nomads"
        except requests.RequestException as e:
            log.info("gfs %s +%d probe: %r", f"{run:%Y%m%d%H}", last, e)
        try:                                                              # NOMADS down: ask the bucket
            base = f"{AWS}/gfs.{run:%Y%m%d}/{run:%H}/atmos/gfs.t{run:%H}z.pgrb2.0p25.f{last:03d}.idx"
            if requests.head(base, timeout=TIMEOUT).status_code == 200:
                return "aws"
        except requests.RequestException:
            pass
        return None

    def _snow_share(self, run: dt.datetime, step: int, avg: np.ndarray) -> np.ndarray:
        """Share of the chart's precipitation window with snow. GFS averages CSNOW from the last 6 h reset (+3 h:
        0-3 h, +6 h: 0-6 h, +9 h: 6-9 h ...); with 3 h windows (owner 2026-12-19) the second half of a 6 h period is
        2 x avg(0-6) - avg(0-3), from the step before. Without that step (a resumed run) the 6 h share is used."""
        self._cs[(run, step)] = avg
        self._cs.pop((run, step - 6), None)
        period = (step - 1) % 6 + 1 if step > 0 else 0
        window = fetch.tp_window(step, self.cfg)
        prev = self._cs.get((run, step - 3))
        if period == 6 and window == 3 and prev is not None:
            return np.clip(2.0 * avg - prev, 0.0, 1.0)
        return avg

    def fetch_step(self, run: dt.datetime, step: int, outdir, tp_only: bool = False) -> dict:
        outdir = pathlib.Path(outdir)
        outdir.mkdir(parents=True, exist_ok=True)
        t0 = time.monotonic()
        target = outdir / f"{run:%Y%m%d%H}_{step:03d}{'_tp' if tp_only else ''}.npz"
        zero = np.zeros((self.lat.size, self.lon.size), np.float32)
        used = "cache"
        if tp_only and (run, step) in self._tp:
            data = {("tp", 0): self._tp[(run, step)]}
        elif tp_only and step == 0:
            data = {("tp", 0): zero}                                      # nothing has fallen at the run start
        else:
            data, used = None, ""
            for name, get in (("nomads", self._nomads), ("aws", self._aws)):
                try:
                    blob = get(run, step, tp_only)
                    with tempfile.NamedTemporaryFile(suffix=".grib2") as tf:
                        tf.write(blob)
                        tf.flush()
                        got = read_fields(tf.name, self.cfg)
                    if step == 0 and ("tp", 0) not in got:
                        got[("tp", 0)] = zero                             # nothing has fallen at the run start
                    need = {("tp", 0)} if tp_only else {("msl", 0), ("gh", 500), ("2t", 0), ("tp", 0)}
                    if not need <= set(got):
                        raise RuntimeError(f"fields missing: {sorted(need - set(got))}")
                    data = got
                    used = name
                    break
                except Exception as e:  # noqa: BLE001
                    log.warning("gfs %s +%d%s via %s failed: %r", f"{run:%Y%m%d%H}", step, " (tp)" if tp_only else "", name, e)
            if data is None:
                raise RuntimeError(f"all GFS sources failed for {run:%Y%m%d%H}+{step}")
            self._tp[(run, step)] = data[("tp", 0)]
            if not tp_only and ("csnow", 0) in data:
                data[("csnow", 0)] = self._snow_share(run, step, data[("csnow", 0)])
        arrays = {"lat": self.lat, "lon": self.lon}
        for (n, lv), a in data.items():
            if a.shape != (self.lat.size, self.lon.size):
                raise RuntimeError(f"GFS {n}{lv} has shape {a.shape}, expected {(self.lat.size, self.lon.size)}")
            arrays[f"{n}|{lv}"] = a
        np.savez_compressed(target, **arrays)
        return {"path": str(target), "bytes": target.stat().st_size, "seconds": time.monotonic() - t0, "source": used}
