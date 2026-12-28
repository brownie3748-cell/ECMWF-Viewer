"""Source handling for Stage 1: run completeness checks and downloads with fallback."""

from __future__ import annotations

import datetime as dt
import logging
import pathlib
import time

import eccodes
import requests
from ecmwf.opendata.client import SPLIT_RESOLUTIONS
from ecmwf.opendata.urls import URLS

from . import fetch

log = logging.getLogger(__name__)
SAS_URL = "https://planetarycomputer.microsoft.com/api/sas/v1/token/ai4edataeuwest/ecmwf"
SAS_TTL_S = 2400            # Planetary Computer SAS tokens last ~1 h; refresh well before expiry
TIMEOUT = 20


def _extract_accum_messages(path: str, wanted: set[str]) -> bytes:
    """Raw GRIB2 message bytes of the accumulated surface fields (tp, sf) in `path`."""
    chunks = []
    with open(path, "rb") as fh:
        while True:
            h = eccodes.codes_grib_new_from_file(fh)
            if h is None:
                break
            try:
                if eccodes.codes_get(h, "typeOfLevel") != "isobaricInhPa" \
                        and eccodes.codes_get(h, "shortName") in wanted:
                    chunks.append(eccodes.codes_get_message(h))
            finally:
                eccodes.codes_release(h)
    return b"".join(chunks)


class Sources:
    """Ordered list of data sources; every call falls back to the next source on failure."""

    def __init__(self, cfg: dict, order: list[str] | None = None):
        self.cfg = cfg
        self.order = order or cfg["data"]["source_order"]
        self._clients: dict = {}
        self._sas: dict = {}
        self._tp: dict = {}                 # (run, step) -> raw GRIB2 bytes for accum_params

    # ---------------------------------------------------------------- urls
    def _sas_token(self, source: str) -> str:
        if source != "azure":
            return ""
        now = time.monotonic()
        if "t" not in self._sas or now >= self._sas.get("exp", 0):
            self._sas = {"t": requests.get(SAS_URL, timeout=TIMEOUT).json()["token"], "exp": now + SAS_TTL_S}
        return self._sas["t"]

    def index_url(self, source: str, run: dt.datetime, step: int) -> str:
        stream = "oper"
        if run.date() < dt.date(2026, 5, 12) and run.hour in (6, 18):
            stream = "scda"   # pre-50r1 layout (see ecmwf-opendata client.patch_stream)
        resol = self.cfg["data"]["resolution"]
        split = "-sfc" if resol in SPLIT_RESOLUTIONS else ""   # 0p1: separate -sfc / -pl files
        u = (f"{URLS[source]}/{run:%Y%m%d}/{run:%H}z/{self.cfg['data']['model']}/"
             f"{resol}/{stream}/{run:%Y%m%d%H}0000-{step}h-{stream}-fc{split}.index")
        t = self._sas_token(source)
        return f"{u}?{t}" if t else u

    # ---------------------------------------------------------- completeness
    def final_step(self, run: dt.datetime) -> int:
        d = self.cfg["data"]
        return d["max_step_main"] if run.hour in (0, 12) else d["max_step_short"]

    def run_complete(self, run: dt.datetime) -> str | None:
        """Return the first source on which the run's final step is published, else None."""
        if run.hour not in self.cfg["data"].get("run_hours", [0, 6, 12, 18]):
            return None                                  # run hour switched off for this model (config)
        step = self.final_step(run)
        for src in self.order:
            try:
                r = requests.head(self.index_url(src, run, step), timeout=TIMEOUT, allow_redirects=True)
                if r.status_code == 200:
                    return src
            except Exception as e:  # noqa: BLE001
                log.warning("HEAD %s %s+%d: %r", src, f"{run:%Y%m%d%H}", step, e)
        return None

    # ------------------------------------------------------------- download
    def _client(self, source: str):
        if source not in self._clients:
            self._clients[source] = fetch.make_client(source, self.cfg, retries=2, retry_after=5)
        return self._clients[source]

    def fetch_step(self, run: dt.datetime, step: int, outdir, tp_only: bool = False) -> dict:
        if tp_only and (run, step) in self._tp:
            t0 = time.monotonic()
            out = pathlib.Path(outdir)
            out.mkdir(parents=True, exist_ok=True)
            target = out / f"{run:%Y%m%d%H}_{step:03d}_tp.grib2"
            blob = self._tp[(run, step)]
            target.write_bytes(blob)
            return {"path": str(target), "bytes": len(blob), "seconds": time.monotonic() - t0, "source": "cache"}
        wanted = set(self.cfg["data"].get("accum_params", ["tp"]))
        last = None
        for src in self.order:
            try:
                r = fetch.fetch_step(self._client(src), run, step, outdir, self.cfg, tp_only=tp_only)
                r["source"] = src
                if not tp_only and wanted:
                    blob = _extract_accum_messages(r["path"], wanted)
                    if blob:
                        self._tp[(run, step)] = blob
                        for k in [k for k in self._tp if k[0] != run or k[1] < step - 12]:
                            self._tp.pop(k, None)
                return r
            except Exception as e:  # noqa: BLE001
                last = e
                log.warning("fetch %s+%d%s via %s failed: %r", f"{run:%Y%m%d%H}", step,
                            " (tp)" if tp_only else "", src, e)
        raise RuntimeError(f"all sources failed for {run:%Y%m%d%H}+{step}: {last!r}")


def make_sources(cfg: dict):
    """Sources for an ECMWF model, kim.KimSource for a KMA model (data.source = "kma"), gfs.GfsSource for GFS
    (data.source = "gfs"), gdps.GdpsSource for GDPS
    (data.source = "gdps"), ens.EnsSource for the AIFS-ENS plume (data.source = "ens")."""
    from . import ens, gdps, gefs, gfs, kim

    if ens.is_ens(cfg):
        return gefs.GefsSource(cfg) if cfg["ens"].get("provider") == "gefs" else ens.EnsSource(cfg)
    if gfs.is_gfs(cfg):
        return gfs.GfsSource(cfg)
    if gdps.is_gdps(cfg):
        return gdps.GdpsSource(cfg)
    return kim.KimSource(cfg) if kim.is_kma(cfg) else Sources(cfg)
