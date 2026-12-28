"""GEFS (NOAA GFS ensemble, 0.5 deg) point series for the 그래프 tab: control + 30 members at the ENS cities.

Same interface as ens.EnsSource (run_complete, point_step, order), so ens.render_run draws the plume charts.
NOMADS grib filter (filter_gefs_atmos_0p50a.pl, one file per member and step) cuts a small box around the cities on the
server: ~7.7 KB and ~0.5 s per member and step (measured 2026-12-17, sandbox). 31 members x 65 steps are ~2,000 requests
per run, so they are paced to `rate_per_min` (NOMADS asks for fewer than ~120 a minute); a refusal (HTTP 403 / 429 / 503)
backs off for a minute.

pgrb2a has no specific humidity: q at 850 / 925 hPa is computed from RH and T. Its APCP is already the 6 h accumulation
(stepRange "N-6 to N", measured), so the series carries `pr6` directly (ens.derived keeps it) and no `tp`.
"""

from __future__ import annotations

import datetime as dt
import logging
import tempfile
import threading
import time

import numpy as np
import requests

from . import derive

log = logging.getLogger(__name__)
NOMADS = "https://nomads.ncep.noaa.gov/cgi-bin/filter_gefs_atmos_0p50a.pl"
TIMEOUT = 60
ATTEMPTS = 4
VARS = ["HGT", "TMP", "RH", "APCP"]
LEVELS = ["500_mb", "850_mb", "925_mb", "2_m_above_ground", "surface"]


def member_name(member: int) -> str:
    return "gec00" if member == 0 else f"gep{member:02d}"


def bilinear(vals: np.ndarray, lat: np.ndarray, lon: np.ndarray, la: float, lo: float) -> float:
    """Value at (la, lo) on a regular grid with 1-D lat (either order) and ascending lon (degrees)."""
    if lat[0] > lat[-1]:
        lat, vals = lat[::-1], vals[::-1]
    lo = lo % 360.0
    y = np.interp(la, lat, np.arange(lat.size))
    x = np.interp(lo, lon, np.arange(lon.size))
    j0, i0 = int(min(np.floor(y), lat.size - 2)), int(min(np.floor(x), lon.size - 2))
    fy, fx = y - j0, x - i0
    return float((1 - fy) * ((1 - fx) * vals[j0, i0] + fx * vals[j0, i0 + 1])
                 + fy * ((1 - fx) * vals[j0 + 1, i0] + fx * vals[j0 + 1, i0 + 1]))


class _Pacer:
    """At most `per_min` requests a minute over all threads."""

    def __init__(self, per_min: float):
        self.gap, self.next, self.lock = 60.0 / per_min, 0.0, threading.Lock()

    def wait(self) -> None:
        with self.lock:
            now = time.monotonic()
            t = max(now, self.next)
            self.next = t + self.gap
        if t > now:
            time.sleep(t - now)


class GefsSource:
    order = ["nomads"]

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.e = cfg["ens"]
        self.members = list(range(int(self.e.get("members", 30)) + 1))     # 0 = control
        self.session = requests.Session()
        self._local = threading.local()
        self.pacer = _Pacer(float(self.e.get("rate_per_min", 100)))
        pts = self.e["points"]
        pad = 1.0                                                          # box around the cities, deg
        self.box = dict(subregion="", leftlon=int(min(p["lon"] for p in pts) - pad), rightlon=int(max(p["lon"] for p in pts) + pad + 1),
                        bottomlat=int(min(p["lat"] for p in pts) - pad), toplat=int(max(p["lat"] for p in pts) + pad + 1))

    def _session(self) -> requests.Session:
        s = getattr(self._local, "session", None)
        if s is None:
            s = self._local.session = requests.Session()
        return s

    def _params(self, run: dt.datetime, step: int, member: int) -> dict:
        p = {"dir": f"/gefs.{run:%Y%m%d}/{run:%H}/atmos/pgrb2ap5", "file": f"{member_name(member)}.t{run:%H}z.pgrb2a.0p50.f{step:03d}"}
        p.update({f"var_{v}": "on" for v in VARS})
        p.update({f"lev_{v}": "on" for v in LEVELS})
        p.update(self.box)
        return p

    def _get(self, params: dict) -> bytes:
        last = None
        sess = self._session()
        for attempt in range(ATTEMPTS):
            self.pacer.wait()
            try:
                r = sess.get(NOMADS, params=params, timeout=TIMEOUT)
                if r.status_code == 200 and r.content[:4] == b"GRIB":
                    return r.content
                last = RuntimeError(f"HTTP {r.status_code}: {r.content[:80]!r}")
                if r.status_code == 404:
                    break
                if r.status_code in (403, 429, 503):
                    time.sleep(60)
            except requests.RequestException as e:
                last = e
            time.sleep(min(20, 3 * 2 ** attempt))
        raise RuntimeError(f"GEFS request failed ({last!r})")

    def run_complete(self, run: dt.datetime) -> str | None:
        """Complete when the last member's last step exists (a tiny request); not asked before min_age_h."""
        if run.hour not in self.cfg["data"].get("run_hours", [0, 6, 12, 18]):
            return None
        age_h = (dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) - run).total_seconds() / 3600
        if age_h < self.e.get("min_age_h", 5):
            return None
        from . import ens
        last = ens.steps(self.cfg, run.hour)[-1]
        p = self._params(run, last, self.members[-1])
        p = {k: v for k, v in p.items() if not k.startswith(("var_", "lev_"))} | {"var_HGT": "on", "lev_500_mb": "on"}
        self.pacer.wait()
        try:
            r = self._session().get(NOMADS, params=p, timeout=TIMEOUT)
            if r.status_code == 200 and r.content[:4] == b"GRIB":
                return "nomads"
        except requests.RequestException as e:
            log.info("gefs %s +%d probe: %r", f"{run:%Y%m%d%H}", last, e)
        return None

    def _member(self, run: dt.datetime, step: int, member: int) -> dict:
        """{point id: {key: value}} of one member and step (plume units: gpm, deg C, K, kg/kg, mm)."""
        import eccodes

        blob = self._get(self._params(run, step, member))
        got: dict = {}
        with tempfile.NamedTemporaryFile(suffix=".grib2") as tf:
            tf.write(blob)
            tf.flush()
            with open(tf.name, "rb") as fh:
                while True:
                    h = eccodes.codes_grib_new_from_file(fh)
                    if h is None:
                        break
                    try:
                        short, lev = eccodes.codes_get(h, "shortName"), int(eccodes.codes_get(h, "level"))
                        ni, nj = eccodes.codes_get(h, "Ni"), eccodes.codes_get(h, "Nj")
                        lat = eccodes.codes_get_array(h, "latitudes").reshape(nj, ni)[:, 0]
                        lon = eccodes.codes_get_array(h, "longitudes").reshape(nj, ni)[0, :] % 360.0
                        vals = eccodes.codes_get_values(h).reshape(nj, ni)
                        rng = str(eccodes.codes_get(h, "stepRange"))
                    finally:
                        eccodes.codes_release(h)
                    got[(short, lev, rng)] = (lat, lon, vals)
        out: dict = {}
        for pt in self.e["points"]:
            def at(short, lev, rng=None):
                for (s, lv, r), (la, lo, v) in got.items():
                    if s == short and lv == lev and (rng is None or r.startswith(rng)):
                        return bilinear(v, la, lo, pt["lat"], pt["lon"])
                return None
            row = {}
            z, t8, t9, t2 = at("gh", 500), at("t", 850), at("t", 925), at("2t", 2)
            if z is not None:
                row["z500"] = z
            if t8 is not None:
                row["t850"] = t8 - 273.15
            if t2 is not None:
                row["t2m"] = t2 - 273.15
            if t9 is not None:
                row["t925"] = t9
            for lev, tk in ((850, t8), (925, t9)):
                r = at("r", lev)
                if r is not None and tk is not None:
                    row[f"q{lev}"] = float(derive.specific_humidity(np.float64(r), np.float64(tk), float(lev)))
            if step % 6 == 0 and step > 0:
                pr = None
                for (s, lv, r), (la, lo, v) in got.items():
                    if s == "tp" and r.split("-")[-1] == str(step) and int(r.split("-")[0]) == step - 6:
                        pr = bilinear(v, la, lo, pt["lat"], pt["lon"])
                if pr is None:                                  # f006: the "0-6" message is also the 6 h window
                    pr = at("tp", 0, "0-")
                if pr is not None:
                    row["pr6"] = max(0.0, pr)
            out[pt["id"]] = row
        return out

    def point_step(self, run: dt.datetime, step: int) -> dict:
        """{point id: {field: {member: value}}} for one step; member 0 = control."""
        pts = self.e["points"]
        out: dict = {p["id"]: {} for p in pts}
        missing = 0
        for m in self.members:
            try:
                row = self._member(run, step, m)
            except RuntimeError as e:
                missing += 1
                log.warning("gefs %s +%d member %d: %s", f"{run:%Y%m%d%H}", step, m, str(e)[:120])
                if missing > self.e.get("max_missing_members", 3):
                    raise RuntimeError(f"GEFS step {step}: more than {missing - 1} members failed") from e
                continue
            for pid, vals in row.items():
                for k, v in vals.items():
                    out[pid].setdefault(k, {})[m] = v
        return out
