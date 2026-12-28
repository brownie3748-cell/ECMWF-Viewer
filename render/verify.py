"""검증 tab: how close each model's 2 m T, 2 m RH, MSLP and 6 h precipitation came to the ASOS observations at the graph cities.

    <model>/<run>/meta.json "pt"   the run's city values at +18..+81 h (render_step / run_summary; no R2 write of its own)
    verify/index.json              3-hourly series of the last days: observations, and per model and lead day the forecast

Lead day N is the 00 / 12Z run whose lead is 24N to 24N + 11 h, so every valid time has one forecast per model and lead day and
all models are compared at the same leads. The app computes the scores. Run by `python -m render tcomp` (hourly); the
file is rewritten at most every min_gap_h hours (R2 Class A: one write each time)."""

from __future__ import annotations

import datetime as dt
import json
import logging
import time

import numpy as np
import requests

from . import derive, tcomp
from .gefs import bilinear

log = logging.getLogger(__name__)
KST = dt.timedelta(hours=9)
VARS = ("t", "h", "p")                       # 2 m T (C), 2 m RH (%), MSLP (hPa), stored x 10 as integers
RAIN, RAIN_H = "r", 6                        # precipitation (mm x 10) of the 6 h ending at the valid time


def wants(cfg: dict, run: dt.datetime, step: int) -> bool:
    c = cfg["verify"]
    return cfg["model_id"] in c["models"] and run.hour in c["run_hours"] and step % c["every_h"] == 0 \
        and any(24 * d - RAIN_H <= step < 24 * d + 12 for d in c["lead_days"])


def point_values(cfg: dict, F) -> dict[str, list[int | None]]:
    """{city: [T, RH, MSLP, precipitation since the run start (mm)]} (x 10) of one step, bilinear on the model grid; None where a field is missing."""
    out = {}
    for p in tcomp._ens_points(cfg):
        v = {k: bilinear(F[(k, 0)], F.lat, F.lon, p["lat"], p["lon"]) if (k, 0) in F.data else np.nan
             for k in ("2t", "2d", "msl", "tp")}
        t, td = v["2t"] - 273.15, v["2d"] - 273.15
        vals = (t, float(derive.rh_from_dewpoint(t, td)), v["msl"] / 100.0, v["tp"] * 1000.0)
        out[p["id"]] = [round(x * 10) if np.isfinite(x) else None for x in vals]
    return out


def _obs_rows(text: str) -> dict[int, list[int | None]]:
    """{stn: [TA, HM, PS]} (x 10) of a kma_sfctm2 reply: columns [1] STN, [8] PS, [11] TA, [13] HM; out of range = missing."""
    out = {}
    for line in text.splitlines():
        c = line.split()
        if not c or line.startswith("#") or len(c) < 14:
            continue
        try:
            stn, ps, ta, hm = int(c[1]), float(c[8]), float(c[11]), float(c[13])
        except ValueError:
            continue
        row = [round(x * 10) if lo < x <= hi else None for x, lo, hi in ((ta, -50, 60), (hm, 0, 100), (ps, 850, 1100))]
        if any(x is not None for x in row):
            out[stn] = row
    return out


def _slots(cfg: dict, now_kst: dt.datetime) -> list[dt.datetime]:
    """Valid times (KST) of the file: 3-hourly over the scored days, and on to the last lead of the newest runs."""
    c = cfg["verify"]
    last = now_kst.replace(minute=0, second=0, microsecond=0)
    last -= dt.timedelta(hours=last.hour % c["every_h"])
    n0, n1 = c["days"] * 24 // c["every_h"], (24 * max(c["lead_days"]) + 12) // c["every_h"]
    return [last + dt.timedelta(hours=c["every_h"] * i) for i in range(-n0, n1 + 1)]


def _regrid(old: dict, t_old: list[str], keys: list[str]) -> dict:
    """{city: {var: [...]}} moved from the old valid times to the new ones."""
    return {city: {v: [s.get(k) for k in keys] for v, s in ((v, dict(zip(t_old, a))) for v, a in d.items())}
            for city, d in old.items()}


def _fill(base: dict, old: dict) -> dict:
    """The new file's series with what the old file has (an element added later stays empty)."""
    for city, d in old.items():
        if city in base:
            base[city].update({v: a for v, a in d.items() if v in base[city]})
    return base


def _rain_obs(hourly: dict, s: dt.datetime) -> int | None:
    """Observed mm (x 10) of the 6 h ending at s from tcomp/obs.json's hourly values; None if an hour is missing."""
    x = [hourly.get(f"{s - dt.timedelta(hours=h):%Y%m%d%H}") for h in range(RAIN_H)]
    return None if None in x else round(sum(x) * 10)


def run(cfg: dict, st, now_kst: dt.datetime | None = None) -> list[str]:
    c = cfg["verify"]
    now_kst = now_kst or (dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) + KST)
    key = c["prefix"] + "index.json"
    old = st.get_json(key) or {}
    if old and now_kst - dt.datetime.strptime(old["updated"], "%Y%m%d%H%M") < dt.timedelta(hours=c["min_gap_h"]):
        return [f"- 검증: written {old['updated']} KST, next after {c['min_gap_h']} h"]
    pts = tcomp._ens_points(cfg)
    slots = _slots(cfg, now_kst)
    keys = [f"{s:%Y%m%d%H}" for s in slots]
    at = {k: i for i, k in enumerate(keys)}
    t_old = old.get("times", [])
    empty = lambda: {p["id"]: {v: [None] * len(keys) for v in (*VARS, RAIN)} for p in pts}  # noqa: E731
    obs = _fill(empty(), _regrid(old.get("obs", {}), t_old, keys))
    tc_obs = st.get_json(cfg["tcomp"]["prefix"] + "obs.json") or {}
    tc_ver = tc_obs.get("v", {})
    for p in pts:
        for k, row in tc_ver.get(p["id"], {}).items():
            i = at.get(k)
            if i is not None and isinstance(row, list):
                for v, x in zip(VARS, row):
                    if obs[p["id"]][v][i] is None:
                        obs[p["id"]][v][i] = x
    # observations: one API Hub call per missing valid time (all stations in one reply), newest first
    session, calls, t0 = requests.Session(), 0, time.monotonic()
    for s in reversed(slots):
        i = at[f"{s:%Y%m%d%H}"]
        if s + dt.timedelta(minutes=cfg["tcomp"]["obs_delay_min"]) > now_kst or any(o["t"][i] is not None for o in obs.values()):
            continue
        if time.monotonic() - t0 > c["time_budget_min"] * 60:
            break
        rows = tcomp.fetch_hour(cfg, session, s, _obs_rows)
        calls += 1
        for p in pts:
            for v, x in zip(VARS, (rows or {}).get(p["stn"], [None] * 3)):
                obs[p["id"]][v][i] = x
    hourly = tc_obs.get("r", {})
    for i, s in enumerate(slots):
        for p in pts:
            if obs[p["id"]][RAIN][i] is None:
                obs[p["id"]][RAIN][i] = _rain_obs(hourly.get(p["id"], {}), s)
    # forecasts: the city values in the meta.json of the runs not read yet
    man = {m["id"]: m for m in (st.get_json("index.json") or {}).get("models", [])}
    fc, seen, new = {}, {}, 0
    cut = f"{slots[0] - KST - dt.timedelta(days=max(c['lead_days']) + 1):%Y%m%d%H}"
    for mid in c["models"]:
        was = old.get("fc", {}).get(mid, {})
        fc[mid] = {str(d): _fill(empty(), _regrid(was.get(str(d), {}), t_old, keys)) for d in c["lead_days"]}
        seen[mid] = [r for r in old.get("runs", {}).get(mid, []) if r >= cut]
        for e in man.get(mid, {}).get("runs", []):
            rs = e["run"]
            if e.get("partial") or rs in seen[mid] or int(rs[8:]) not in c["run_hours"]:
                continue
            pt = (st.get_json(f"{mid}/{rs}/meta.json") or {}).get("pt")
            if not pt:
                continue                                  # rendered before the 검증 tab
            t_run = dt.datetime.strptime(rs, "%Y%m%d%H") + KST
            for step, cities in pt.items():
                i = at.get(f"{t_run + dt.timedelta(hours=int(step)):%Y%m%d%H}")
                if i is None or int(step) % 24 >= 12:        # +18 / +21 h etc.: only the start of a 6 h window
                    continue
                for city, vals in cities.items():
                    if city not in obs:
                        continue
                    to = fc[mid][str(int(step) // 24)][city]
                    for v, x in zip(VARS, vals):
                        to[v][i] = x
                    ago = pt.get(str(int(step) - RAIN_H), {}).get(city, [])
                    if len(vals) > 3 and len(ago) > 3 and None not in (vals[3], ago[3]):
                        to[RAIN][i] = max(0, vals[3] - ago[3])
            seen[mid].append(rs)
            new += 1
    doc = {"schema": 1, "tz": "KST", "updated": f"{now_kst:%Y%m%d%H%M}", "days": c["days"], "times": keys,
           "obs": obs, "fc": fc, "runs": seen}
    st.check_budget(1)
    st.put_bytes(key, json.dumps(doc, separators=(",", ":")).encode(), "no-cache, max-age=0")
    return [f"- 검증: {new} new runs, {calls} observation calls, {time.monotonic() - t0:.0f} s (measured)"]
