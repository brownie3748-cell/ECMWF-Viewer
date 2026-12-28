"""ECCC GDPS 0.15 deg source (MSC Datamart): one global GRIB2 file per variable, level and step.

No key and no server-side cut: a step is 36 files of ~1 MB, downloaded in parallel and cropped to the read region.
Runs are 00 / 12Z only, to +240 h. Licence: "Data Source: Environment and Climate Change Canada" (NOTICE).

Same interface as sources.Sources / gfs.GfsSource (run_complete, fetch_step). Each step is written as an .npz of
(name, level) -> field, which render.grib.read already accepts; names are the app's (IFS) ones, with tp and sf (snow
water equivalent) in m accumulated from the run start.
"""

from __future__ import annotations

import concurrent.futures as cf
import datetime as dt
import logging
import pathlib
import threading
import time

import numpy as np
import requests

log = logging.getLogger(__name__)

BASE = "https://dd.weather.gc.ca/{run:%Y%m%d}/WXO-DD/model_gdps/15km/{run:%H}/{step:03d}/"
NAME = "{run:%Y%m%d}T{run:%H}Z_MSC_GDPS_{var}_LatLon0.15_PT{step:03d}H.grib2"
TIMEOUT = 60
ATTEMPTS = 4
ACCUM = ("tp", "sf")                     # accumulated from the run start; no file at +0 h
SURFACE = {"msl": "Pressure_MSL", "sp": "Pressure_Sfc", "2t": "AirTemp_AGL-2m", "2d": "DewPoint_AGL-2m",
           "10u": "WindU_AGL-10m", "10v": "WindV_AGL-10m", "tp": "Precip-Accum_Sfc", "sf": "Snow-Accum_Sfc"}
PRESSURE = {"gh": "GeopotentialHeight", "t": "AirTemp", "u": "WindU", "v": "WindV", "q": "SpecificHumidity",
            "r": "RelativeHumidity"}


def is_gdps(cfg: dict) -> bool:
    return cfg["data"].get("source") == "gdps"


def wanted(cfg: dict) -> dict:
    """{(name, level): datamart variable name} of the configured field groups (data.groups)."""
    out = {}
    for g in cfg["data"]["groups"]:
        if g["levtype"] == "sfc":
            out.update({(n, 0): SURFACE[n] for n in g["param"]})
        else:
            out.update({(n, lv): f"{PRESSURE[n]}_IsbL-{lv:04d}" for n in g["param"] for lv in g["levelist"]})
    return out


def read_message(blob: bytes, region: dict) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """(lat ascending, lon ascending, values) of the one GRIB message in `blob`, cropped to the read region."""
    import eccodes

    h = eccodes.codes_new_from_message(blob)
    try:
        ni, nj = eccodes.codes_get(h, "Ni"), eccodes.codes_get(h, "Nj")
        lat0 = eccodes.codes_get(h, "latitudeOfFirstGridPointInDegrees")
        lat1 = eccodes.codes_get(h, "latitudeOfLastGridPointInDegrees")
        lon0 = eccodes.codes_get(h, "longitudeOfFirstGridPointInDegrees")
        dx = eccodes.codes_get(h, "iDirectionIncrementInDegrees")
        v = eccodes.codes_get_values(h).reshape(nj, ni)
    finally:
        eccodes.codes_release(h)
    lat = np.round(np.linspace(lat0, lat1, nj), 6)
    lon = np.round((lon0 + dx * np.arange(ni)) % 360.0, 6)
    if lat[0] > lat[-1]:
        lat, v = lat[::-1], v[::-1]
    order = np.argsort(lon)
    lon, v = lon[order], v[:, order]
    iy = np.where((lat >= region["lat_min"] - 1e-6) & (lat <= region["lat_max"] + 1e-6))[0]
    ix = np.where((lon >= region["lon_min"] - 1e-6) & (lon <= region["lon_max"] + 1e-6))[0]
    return lat[iy], lon[ix], v[np.ix_(iy, ix)].astype(np.float32)


class GdpsSource:
    order = ["datamart"]

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.g = cfg["gdps"]
        self._local = threading.local()
        self._acc: dict = {}                      # (run, step) -> {tp, sf}: a window needs no new request
        self._grid = None                         # (lat, lon) of the read region

    def _session(self) -> requests.Session:
        s = getattr(self._local, "session", None)
        if s is None:
            s = self._local.session = requests.Session()
        return s

    def _get(self, url: str) -> bytes:
        last = None
        for attempt in range(ATTEMPTS):
            try:
                r = self._session().get(url, timeout=TIMEOUT)
                if r.status_code == 200:
                    return r.content
                last = RuntimeError(f"HTTP {r.status_code}")
                if r.status_code == 404:
                    break                                         # not published (yet): no point retrying
            except requests.RequestException as e:
                last = e
            time.sleep(min(20, 3 * 2 ** attempt))
        raise RuntimeError(f"GDPS request failed for {url.rsplit('/', 1)[-1]} ({last!r})")

    def run_complete(self, run: dt.datetime) -> str | None:
        """Complete when the last step's folder lists every needed file (one request); not asked before min_age_h."""
        if run.hour not in self.cfg["data"]["run_hours"]:
            return None
        if (dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) - run).total_seconds() / 3600 < self.g["min_age_h"]:
            return None
        step = self.cfg["data"]["max_step_main"]
        try:
            r = self._session().get(BASE.format(run=run, step=step), timeout=TIMEOUT)
        except requests.RequestException as e:
            log.info("gdps %s probe: %r", f"{run:%Y%m%d%H}", e)
            return None
        if r.status_code != 200:
            return None
        names = (NAME.format(run=run, step=step, var=v) for v in wanted(self.cfg).values())
        return "datamart" if all(n in r.text for n in names) else None

    def fetch_step(self, run: dt.datetime, step: int, outdir, tp_only: bool = False) -> dict:
        outdir = pathlib.Path(outdir)
        outdir.mkdir(parents=True, exist_ok=True)
        t0 = time.monotonic()
        target = outdir / f"{run:%Y%m%d%H}_{step:03d}{'_tp' if tp_only else ''}.npz"
        want = wanted(self.cfg)
        if tp_only:
            want = {k: v for k, v in want.items() if k[0] in ACCUM}
        cached = self._acc.get((run, step), {}) if tp_only else {}
        todo = {k: v for k, v in want.items() if k not in cached and not (step == 0 and k[0] in ACCUM)}
        region = self.cfg["data"]["read_region"]

        def one(item):
            key, var = item
            url = BASE.format(run=run, step=step) + NAME.format(run=run, step=step, var=var)
            lat, lon, v = read_message(self._get(url), region)
            return key, lat, lon, (v / 1000.0 if key[0] in ACCUM else v)         # kg m-2 (mm) -> m

        data, grid = dict(cached), None
        with cf.ThreadPoolExecutor(self.g["parallel"]) as pool:
            for key, lat, lon, v in pool.map(one, todo.items()):
                data[key], grid = v, (lat, lon)
        if grid is None:                                                          # nothing to download
            grid = self._grid
        self._grid = grid
        for key in want:
            if key not in data:                                                   # +0 h: nothing has fallen yet
                data[key] = np.zeros((grid[0].size, grid[1].size), np.float32)
        self._acc[(run, step)] = {k: v for k, v in data.items() if k[0] in ACCUM}
        for k in [k for k in self._acc if k[0] != run or k[1] < step - 12]:
            self._acc.pop(k, None)
        arrays = {"lat": grid[0], "lon": grid[1]}
        for (n, lv), a in data.items():
            if a.shape != (grid[0].size, grid[1].size):
                raise RuntimeError(f"GDPS {n}{lv} has shape {a.shape}")
            arrays[f"{n}|{lv}"] = a
        np.savez_compressed(target, **arrays)
        return {"path": str(target), "bytes": target.stat().st_size, "seconds": time.monotonic() - t0,
                "source": "datamart" if todo else "cache"}
