"""Observed 2 m temperature of the meteogram cities (owner 2026-12-06), drawn by the app as a red line over the
2 m T panel of the 앙상블 meteograms (their plot area and y range are in the manifest's run geom).

- Observations (tcomp/obs.json): ASOS hourly TA of the cities (API Hub kma_sfctm2, all stations, one request per
  hour), the last `obs_days` days. The app reads it, so the observed line follows every hour without new images
  (2 R2 writes an hour instead of re-rendering the meteograms; measured 2026-12-06: ~200k Class A writes in the
  month's first 6 days already).

`python -m render tcomp` (tcomp.yml, hourly) keeps it current.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import time

import requests


log = logging.getLogger(__name__)
KST = dt.timedelta(hours=9)


def _ens_points(cfg: dict) -> list[dict]:
    """The graph cities (also from a config already reduced to one model, as the render workers have it)."""
    return next(m for m in cfg["models"] if m["id"] == cfg["tcomp"]["cities_from"])["override"]["ens"]["points"]


# ------------------------------------------------------------------ observations
def _hour_rows(text: str) -> dict[int, float]:
    """{stn: TA} from a kma_sfctm2 reply (whitespace columns: [1] STN, [11] TA; -50 or lower = missing)."""
    out = {}
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        c = line.split()
        if len(c) > 11:
            try:
                stn, ta = int(c[1]), float(c[11])
            except ValueError:
                continue
            if ta > -50:
                out[stn] = ta
    return out


def _rain_rows(text: str) -> dict[int, float]:
    """{stn: mm in the hour} from the same reply: column [15] RN; -9 = no rain, taken as 0 where the station reports TA."""
    ta, out = _hour_rows(text), {}
    for line in text.splitlines():
        c = line.split()
        if line.startswith("#") or len(c) < 16:
            continue
        try:
            stn, rn = int(c[1]), float(c[15])
        except ValueError:
            continue
        if stn in ta and rn < 200:
            out[stn] = max(rn, 0.0)
    return out


def _hour_both(text: str) -> dict | None:
    t = _hour_rows(text)
    return {"t": t, "r": _rain_rows(text)} if t else None


def _verif_rows(text: str) -> dict[int, list[int | None]]:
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


def _hour_all(text: str) -> dict | None:
    both = _hour_both(text)
    return dict(both, v=_verif_rows(text)) if both else None


def fetch_hour(cfg: dict, session, hour_kst: dt.datetime, parse=_hour_rows) -> dict | None:
    """One hour of every ASOS station, read by `parse` ({stn: value}); None when the hub does not answer."""
    key = os.environ.get("KMA_APIHUB_KEY", "")
    if not key:
        raise RuntimeError("KMA_APIHUB_KEY is not set")
    u = cfg["tcomp"]["obs_url"].format(tm=f"{hour_kst:%Y%m%d%H}00") + "&authKey=" + key
    for attempt in range(cfg["tcomp"]["retries"]):
        try:
            r = session.get(u, timeout=cfg["tcomp"]["timeout_s"])
            if r.status_code == 200:
                rows = parse(r.content.decode("utf-8", "replace"))
                if rows:
                    return rows
            log.warning("ASOS %s: HTTP %s %r", f"{hour_kst:%m%d%H}", r.status_code, r.content[:80])
        except Exception as e:  # noqa: BLE001
            log.warning("ASOS %s: %s", f"{hour_kst:%m%d%H}", type(e).__name__)
        time.sleep(3 * (attempt + 1))
    return None


def update_obs(cfg: dict, st, now_kst: dt.datetime) -> tuple[dict, str]:
    c = cfg["tcomp"]
    pts = _ens_points(cfg)
    obs = st.get_json(c["prefix"] + "obs.json") or {}
    prev_t = {p["id"]: dict(obs.get("t", {}).get(p["id"], {})) for p in pts}
    prev_r = {p["id"]: dict(obs.get("r", {}).get(p["id"], {})) for p in pts}
    prev_v = {p["id"]: dict(obs.get("v", {}).get(p["id"], {})) for p in pts}
    data = {k: dict(d) for k, d in prev_t.items()}
    rain = {k: dict(d) for k, d in prev_r.items()}       # 검증 tab (render/verify.py)
    ver = {k: dict(d) for k, d in prev_v.items()}
    every_h = cfg.get("verify", {}).get("every_h", 3)
    v_days = max(c["obs_days"], cfg.get("verify", {}).get("days", c["obs_days"]))
    last = now_kst.replace(minute=0, second=0, microsecond=0)
    if now_kst.minute < c["obs_delay_min"]:
        last -= dt.timedelta(hours=1)
    first = last - dt.timedelta(days=c["obs_days"])
    hours = [first + dt.timedelta(hours=i) for i in range(int((last - first).total_seconds() // 3600) + 1)]
    want = [h for h in hours if any(f"{h:%Y%m%d%H}" not in data[p["id"]] for p in pts)]
    want = want[-c["max_hours_per_run"]:]                    # backfill in steps (newest first matters most)
    session, got, t0 = requests.Session(), 0, time.monotonic()
    for h in reversed(want):
        if time.monotonic() - t0 > c["time_budget_min"] * 60:
            break
        rows = fetch_hour(cfg, session, h, _hour_all)
        if rows is None:
            continue
        got += 1
        hk = f"{h:%Y%m%d%H}"
        for p in pts:
            for d, new in ((data, rows["t"]), (rain, rows["r"])):
                if p["stn"] in new:
                    d[p["id"]][hk] = new[p["stn"]]
            if h.hour % every_h == 0 and p["stn"] in rows.get("v", {}):
                ver[p["id"]][hk] = rows["v"][p["stn"]]
    keep = f"{first:%Y%m%d%H}"
    v_keep = f"{last - dt.timedelta(days=v_days):%Y%m%d%H}"
    data, rain = ({k: dict(sorted((h, v) for h, v in d.items() if h >= keep)) for k, d in x.items()} for x in (data, rain))
    ver = {k: dict(sorted((h, v) for h, v in d.items() if h >= v_keep)) for k, d in ver.items()}
    newest = max((h for d in data.values() for h in d), default="")
    doc = {"schema": 1, "tz": "KST", "generated_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
           "stn": {p["id"]: p["stn"] for p in pts}, "t": data, "r": rain, "v": ver}
    if not obs or (data, rain, ver) != (prev_t, prev_r, prev_v):
        st.check_budget(1)
        st.put_bytes(c["prefix"] + "obs.json", json.dumps(doc, separators=(",", ":")).encode(), "no-cache, max-age=0")
    return doc, f"- obs: {got} / {len(want)} hours fetched, newest {newest or '-'} KST, {time.monotonic() - t0:.0f} s (measured)"


# ------------------------------------------------------------------ graphs
def run(cfg: dict, st, now_kst: dt.datetime | None = None) -> list[str]:
    c = cfg["tcomp"]
    now_kst = now_kst or (dt.datetime.utcnow() + KST)
    obs, line = update_obs(cfg, st, now_kst)
    idx = st.get_json(c["prefix"] + "index.json")
    if idx:                                    # graphs of the removed 기온 비교 tab (2026-12-06): delete once
        pts = idx.get("cities", [])
        gone = [f"{c['prefix']}{m['id']}/{r['run']}/{p}.{r.get('ext', 'png')}"
                for m in idx.get("models", []) for r in m.get("runs", []) for p in pts]
        st.delete_keys(gone + [c["prefix"] + "index.json"], {})
        line += f"; removed {len(gone)} old 기온 비교 graphs"
    return [line]
