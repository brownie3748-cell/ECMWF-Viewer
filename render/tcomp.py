"""기온 비교 (owner 2026-12-06): each ENS run's 2 m temperature forecast at the meteogram cities next to the
observed temperature.

- Graphs (tcomp/<model>/<run>/<city>.<ext>): member range, ensemble mean, control, KMA normal max / min and 0 C,
  drawn once per run from the run's series.json (the ENS render keeps it in the store). Each graph's plot area and
  y range go into tcomp/index.json ("geom"), so the app draws the observed line over the image.
- Observations (tcomp/obs.json): ASOS hourly TA of the cities (API Hub kma_sfctm2, all stations, one request per
  hour), the last `obs_days` days. The app reads it, so the observed line follows every hour without new images
  (2 R2 writes an hour instead of re-rendering ~180 graphs; measured 2026-12-06: ~200k Class A writes in the
  month's first 6 days already).

`python -m render tcomp` (tcomp.yml, hourly) keeps both current.
"""

from __future__ import annotations

import datetime as dt
import io
import json
import logging
import os
import time

import numpy as np
import requests

from . import encode

log = logging.getLogger(__name__)
KST = dt.timedelta(hours=9)


def _ens_points(cfg: dict) -> list[dict]:
    from . import config as config_mod
    return config_mod.for_model(cfg, cfg["tcomp"]["cities_from"])["ens"]["points"]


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


def fetch_hour(cfg: dict, session, hour_kst: dt.datetime) -> dict[int, float] | None:
    key = os.environ.get("KMA_APIHUB_KEY", "")
    if not key:
        raise RuntimeError("KMA_APIHUB_KEY is not set")
    u = cfg["tcomp"]["obs_url"].format(tm=f"{hour_kst:%Y%m%d%H}00") + "&authKey=" + key
    for attempt in range(cfg["tcomp"]["retries"]):
        try:
            r = session.get(u, timeout=cfg["tcomp"]["timeout_s"])
            if r.status_code == 200:
                rows = _hour_rows(r.content.decode("utf-8", "replace"))
                if rows:
                    return rows
            log.warning("ASOS %s: HTTP %s %r", f"{hour_kst:%m%d%H}", r.status_code, r.content[:80])
        except Exception as e:  # noqa: BLE001
            log.warning("ASOS %s: %r", f"{hour_kst:%m%d%H}", e)
        time.sleep(3 * (attempt + 1))
    return None


def update_obs(cfg: dict, st, now_kst: dt.datetime) -> tuple[dict, str]:
    c = cfg["tcomp"]
    pts = _ens_points(cfg)
    obs = st.get_json(c["prefix"] + "obs.json") or {}
    data = {p["id"]: dict(obs.get("t", {}).get(p["id"], {})) for p in pts}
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
        rows = fetch_hour(cfg, session, h)
        if rows is None:
            continue
        got += 1
        for p in pts:
            if p["stn"] in rows:
                data[p["id"]][f"{h:%Y%m%d%H}"] = rows[p["stn"]]
    keep = f"{first:%Y%m%d%H}"
    data = {k: dict(sorted((h, v) for h, v in d.items() if h >= keep)) for k, d in data.items()}
    newest = max((h for d in data.values() for h in d), default="")
    doc = {"schema": 1, "tz": "KST", "generated_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
           "stn": {p["id"]: p["stn"] for p in pts}, "t": data}
    st.put_bytes(c["prefix"] + "obs.json", json.dumps(doc, separators=(",", ":")).encode(), "no-cache, max-age=0")
    return doc, f"- obs: {got} / {len(want)} hours fetched, newest {newest or '-'} KST, {time.monotonic() - t0:.0f} s (measured)"


# ------------------------------------------------------------------ graphs
def t2m_series(series: dict, city: str) -> tuple[list[int], np.ndarray, list]:
    """(steps, values [member, step], member ids) of 2 m T at one city from a run's series.json."""
    steps = sorted((int(s) for s in series if series[s].get(city, {}).get("t2m")), key=int)
    members = sorted({m for s in steps for m in series[str(s)][city]["t2m"]}, key=int)
    a = np.array([[series[str(s)][city]["t2m"].get(m, np.nan) for s in steps] for m in members], float)
    return steps, a, members


def graph(cfg: dict, model_label: str, run: dt.datetime, name: str, steps: list[int], a: np.ndarray,
          members: list, clim_pt: dict | None, obs: dict, geom: dict) -> bytes:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.dates as mdates
    import matplotlib.pyplot as plt
    from matplotlib.lines import Line2D

    from . import clim as clim_mod
    c = cfg["tcomp"]
    span = min(c["span_h"], steps[-1])
    sel = [i for i, s in enumerate(steps) if s <= span]
    x = [run + KST + dt.timedelta(hours=steps[i]) for i in sel]
    a = a[:, sel]
    pf = a[[i for i, m in enumerate(members) if str(m) != "0"]] if len(members) > 1 else a
    fig, ax = plt.subplots(figsize=(10.56, 4.6), dpi=100)
    for row in pf:                                   # same look as the 앙상블 plume (ens.plume, t2m panel)
        ax.plot(x, row, color="#9a9a9a", lw=0.5, alpha=0.6)
    ax.fill_between(x, np.nanpercentile(pf, 10, axis=0), np.nanpercentile(pf, 90, axis=0),
                    color="#7fb3e6", alpha=0.35, lw=0, label="10-90 %")
    if "0" in [str(m) for m in members]:
        ax.plot(x, a[[str(m) for m in members].index("0")], color="#1f5fbf", lw=1.4, label="control")
    ax.plot(x, np.nanmean(pf, axis=0), color="k", lw=2.0, label="mean")
    ccol = cfg.get("clim", {}).get("color", "#ff5a1f")
    t0, t1 = x[0], run + KST + dt.timedelta(hours=span)
    kv = clim_mod.kma_at(clim_pt, [t0.replace(hour=0) + dt.timedelta(days=i) for i in range((t1 - t0).days + 2)])
    if kv:
        mx, mn, tmst = kv
        days = [t0.replace(hour=0) + dt.timedelta(days=i) for i in range(len(mx))]
        xs = [d + dt.timedelta(days=k) for d in days for k in (0, 1)]
        ax.plot(xs, [v for v in mx for _ in (0, 1)], color=ccol, lw=1.3, label=f"clim max/min (KMA {tmst - 30}-{tmst - 1})")
        ax.plot(xs, [v for v in mn for _ in (0, 1)], color=ccol, lw=1.3)
    ov = [v for h, v in obs.items() if t0 <= dt.datetime.strptime(h, "%Y%m%d%H") <= t1]
    lo = min(np.nanmin(pf), min(ov, default=np.inf))
    hi = max(np.nanmax(pf), max(ov, default=-np.inf))
    pad = max(1.5, (hi - lo) * 0.08)
    ax.set_ylim(np.floor(lo - pad), np.ceil(hi + pad))
    if ax.get_ylim()[0] < 0 < ax.get_ylim()[1]:
        ax.axhline(0, color="#e00000", lw=0.9, ls="--", alpha=0.6)
    ax.set_xlim(t0, t1)
    ax.xaxis.set_major_locator(mdates.DayLocator())
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%m/%d"))
    ax.set_ylabel("2 m temperature (C)")
    ax.set_xlabel("valid time (KST, 00 KST ticks)")
    ax.grid(alpha=0.3)
    h, lab = ax.get_legend_handles_labels()
    h.append(Line2D([], [], color="#d0006f", lw=1.0, marker="o", ms=3))
    lab.append("obs (ASOS, hourly)")
    ax.legend(h, lab, loc="upper right", fontsize=8, ncol=5)
    ax.set_title(f"{name} 2 m temperature: {model_label} forecast (run {run:%d %b %H} UTC) vs observed",
                 fontsize=11, loc="left", fontweight="bold")
    fig.text(0.01, 0.01, c["credit"], fontsize=6.5, color="#555")
    fig.tight_layout(rect=(0, 0.03, 1, 1))
    p = ax.get_position()
    geom.update(x=[round(float(p.x0), 4), round(float(p.x1), 4)], h=int(span),
                y=[[round(float(1 - p.y1), 4), round(float(1 - p.y0), 4)]],
                ylim=[float(ax.get_ylim()[0]), float(ax.get_ylim()[1])])
    buf = io.BytesIO()
    fig.savefig(buf, format="png")
    plt.close(fig)
    out = cfg["output"]
    return encode.encode(buf.getvalue(), out["format"], out["png8_colors"], out["webp_quality"])


def run(cfg: dict, st, now_kst: dt.datetime | None = None) -> list[str]:
    from . import config as config_mod
    c = cfg["tcomp"]
    now_kst = now_kst or (dt.datetime.utcnow() + KST)
    obs, line = update_obs(cfg, st, now_kst)
    lines = [line]
    man = st.get_json("index.json") or {}
    idx = st.get_json(c["prefix"] + "index.json") or {}
    old = {m["id"]: {r["run"]: r for r in m["runs"]} for m in idx.get("models", [])}
    clim = st.get_json(cfg["clim"]["key"]) or {}
    kma = clim.get("kma", {}).get("points", {})
    ext = encode.EXT[cfg["output"]["format"]]
    pts = _ens_points(cfg)
    models, new, gone = [], 0, []
    for mid in c["models"]:
        mod = next((m for m in man.get("models", []) if m["id"] == mid), None)
        if not mod:
            continue
        label = config_mod.for_model(cfg, mid)["style"]["model_label"].replace("ECMWF ", "").replace(" 0.25deg", "")
        runs = []
        for r in mod["runs"]:
            rs = r["run"]
            if rs in old.get(mid, {}):
                runs.append(old[mid][rs])
                continue
            series = st.get_json(f"{mid}/{rs}/series.json")
            if not series:
                continue
            rt = dt.datetime.strptime(rs, "%Y%m%d%H")
            geoms = {}
            for p in pts:
                try:
                    steps, a, members = t2m_series(series, p["id"])
                    if not steps:
                        continue
                    g: dict = {}
                    data = graph(cfg, label, rt, p["name"], steps, a, members, {"kma": kma.get(p["id"])},
                                 obs["t"].get(p["id"], {}), g)
                except Exception as e:  # noqa: BLE001
                    log.warning("%s %s %s: %r", mid, rs, p["id"], e)
                    continue
                st.check_budget(1)
                st.put_bytes(f"{c['prefix']}{mid}/{rs}/{p['id']}.{ext}", data, cfg["storage"]["image_cache_control"])
                geoms[p["id"]] = g
                new += 1
            if geoms:
                runs.append({"run": rs, "ext": ext, "geom": geoms})
        kept = {r["run"] for r in runs}
        gone += [f"{c['prefix']}{mid}/{rs}/{p['id']}.{old[mid][rs].get('ext', ext)}"
                 for rs in old.get(mid, {}) if rs not in kept for p in pts]
        models.append({"id": mid, "label": label, "runs": runs})
    if gone:
        st.delete_keys(gone, {})
    doc = {"schema": 1, "generated_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
           "cities": [p["id"] for p in pts], "models": models}
    st.put_bytes(c["prefix"] + "index.json", json.dumps(doc, separators=(",", ":")).encode(), "no-cache, max-age=0")
    lines.append(f"- graphs: {new} new, {len(gone)} removed; runs " +
                 ", ".join(f"{m['id']} {len(m['runs'])}" for m in models))
    return lines
