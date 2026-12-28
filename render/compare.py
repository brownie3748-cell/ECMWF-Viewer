"""강수 비교 (owner 2026-11-28): observed radar accumulation next to the models' and the KMA forecast's rainfall.

- Radar: the Radar Center's own accumulation image (radar.kma.go.kr 누적, 1 h / 3 h), requested for exactly the KIM
  Korea map (config [compare]; geometry measured in M10) and put on that map with our coastlines, the radar's colour
  bar and its credit. One frame per window and hour (KST, on the hour), the last `keep_hours` hours.
- Models: drawn by the render pipeline (pipeline.compare_charts, cmp<window>_<step> in each run); not here.
- KMA forecast (단기 PCP / 초단기 RN1 grids from the API Hub): drawn on the same map in the same colours, per
  issuance and valid hour (see forecast_frames).

- Radar 최신 (owner 2026-11-28, 12-16): every 10 min (radar.yml via tick.yml, `python -m render radar-now`) the 1 h / 3 h
  accumulations ending on 10-minute marks, the last now_keep_min minutes, listed in compare/now.json ("series").
  The app steps through them by their real end time; switching to a model shows the model hour nearest the
  radar end (04:20-05:20 -> 05:00; :30 -> the later hour), see now_slot.

Everything goes under compare/ with compare/index.json; `python -m render compare` (forecast.yml) keeps it current.
Measured numbers are in docs/STAGE3.md.
"""

from __future__ import annotations

import datetime as dt
import io
import json
import logging
import time

import numpy as np
import requests

from . import encode, plot

log = logging.getLogger(__name__)
KST = dt.timezone(dt.timedelta(hours=9))
# The radar image's map: LCC 30/60N, 126E, lat_0 38N on WGS84 (radar.kma.go.kr EPSG:980201; measured M10)
RADAR_PROJ = "+proj=lcc +lat_1=30 +lat_2=60 +lat_0=38 +lon_0=126 +x_0=0 +y_0=0 +datum=WGS84 +units=m +no_defs"


def kst_now() -> dt.datetime:
    return dt.datetime.now(KST).replace(tzinfo=None, second=0, microsecond=0)


_RADAR_BOX: dict = {}


def radar_box(cfg: dict) -> dict:
    """The KIM Korea map's rectangle in the radar image's projection: extent (x0, x1, y0, y1 in m), the upper-left
    corner's lon / lat and the image size in pixels (the map area of a chart)."""
    c = cfg["compare"]
    dom = cfg["domains"][c["domain"]]
    cache_key = (c["domain"], json.dumps(dom, sort_keys=True))
    if cache_key in _RADAR_BOX:
        return _RADAR_BOX[cache_key]
    import cartopy.crs as ccrs
    from pyproj import CRS, Transformer
    geom = plot.domain_geometry(dom)
    x0, x1, y0, y1 = geom["extent"]
    ours = CRS.from_user_input(geom["crs"].proj4_init)
    rp = CRS.from_proj4(RADAR_PROJ)
    t = Transformer.from_crs(ours, rp, always_xy=True)
    xs, ys = t.transform([x0, x0, x1, x1], [y0, y1, y0, y1])
    ex = [float(np.mean([xs[0], xs[1]])), float(np.mean([xs[2], xs[3]])),
          float(np.mean([ys[0], ys[2]])), float(np.mean([ys[1], ys[3]]))]
    to_ll = Transformer.from_crs(rp, "EPSG:4326", always_xy=True)
    lu, rl = to_ll.transform(ex[0], ex[3]), to_ll.transform(ex[1], ex[2])
    w = int(dom["map_width_px"])
    h = int(round(w * (y1 - y0) / (x1 - x0)))
    crs = ccrs.LambertConformal(central_longitude=126.0, central_latitude=38.0, standard_parallels=(30.0, 60.0),
                                globe=ccrs.Globe(datum="WGS84", ellipse="WGS84"))
    if len(_RADAR_BOX) >= 8:
        _RADAR_BOX.clear()
    _RADAR_BOX[cache_key] = {"extent": ex, "lu": lu, "rl": rl, "w": w, "h": h, "crs": crs}
    return _RADAR_BOX[cache_key]



def radar_url(cfg: dict, valid_kst: dt.datetime, window_h: int) -> str:
    """The Radar Center's accumulation image (`window_h` hours ending at valid_kst) for the KIM map's rectangle."""
    b = radar_box(cfg)
    x0, x1, y0, y1 = b["extent"]
    return cfg["compare"]["radar_url"].format(
        acc=window_h * 60, tm=f"{valid_kst:%Y%m%d%H%M}", lu_lon=f"{b['lu'][0]:.5f}", lu_lat=f"{b['lu'][1]:.5f}",
        rl_lon=f"{b['rl'][0]:.5f}", rl_lat=f"{b['rl'][1]:.5f}",
        x_dist=int(round(x1 - x0)), y_dist=int(round(y1 - y0)), w=b["w"], h=b["h"])


def _header(cfg, fr, title, right, valid_kst, credit):
    st = cfg["style"]
    f, W, H = fr.fig, fr.W, fr.H
    L = cfg["layout"]["margin_left_px"]
    f.text(L / W, (H - 26) / H, title, fontsize=st["title_size"], fontweight="bold", ha="left", va="baseline")
    f.text((L + fr.mw) / W, (H - 26) / H, right, fontsize=st["label_size"] + 1, ha="right", va="baseline")
    utc = valid_kst - dt.timedelta(hours=9)
    hm = "%H:%M" if valid_kst.minute else "%H"
    f.text(L / W, 24 / H, f"VALID: {utc:%Y-%m-%d {hm}}UTC ({valid_kst:%Y-%m-%d {hm}}KST)",
           color=st["utc_color"],
           fontsize=st["footer_size"], fontweight="bold", ha="left", va="baseline")
    f.text(L / W, 7 / H, credit, fontsize=st["credit_size"], color="#444444", ha="left", va="baseline")


def radar_frame(cfg: dict, png: bytes, valid_kst: dt.datetime, window_h: int) -> bytes:
    """The radar image on the KIM Korea map (our coastlines, the radar's colour bar), encoded like the charts."""
    from PIL import Image
    c = cfg["compare"]
    b = radar_box(cfg)
    im = np.asarray(Image.open(io.BytesIO(png)).convert("RGBA"))
    fr = plot.Frame(cfg, c["domain"], strong_coast=True)
    x0, x1, y0, y1 = b["extent"]
    fr.ax.imshow(im, extent=(x0, x1, y0, y1), transform=b["crs"], origin="upper", interpolation="nearest",
                 zorder=1, regrid_shape=(b["h"], b["w"]))
    cmap, norm, lv = plot.compare_cmap(cfg)
    import matplotlib.cm as mcm
    fr.colorbar(mcm.ScalarMappable(norm=norm, cmap=cmap), label="mm", ticks=lv)
    right = c["radar_label"]
    if valid_kst.minute:                                   # 최신 frame: say which minutes it covers
        right += f"  {valid_kst - dt.timedelta(hours=window_h):%H:%M}-{valid_kst:%H:%M} KST"
    _header(cfg, fr, c["radar_title"].format(window=window_h), right, valid_kst, c["radar_credit"])
    fmt = cfg["output"]["format"]
    return encode.encode(fr.png_bytes(), fmt, cfg["output"]["png8_colors"], cfg["output"]["webp_quality"])


def radar_ready(png: bytes) -> bool:
    """A real accumulation image has the grey outside-coverage mask (RGBA 0,0,0,54; measured M10). For a time the
    Radar Center does not have yet it returns a small image without it (measured 2026-11-29: 4242 bytes)."""
    from PIL import Image
    try:
        a = np.asarray(Image.open(io.BytesIO(png)).convert("RGBA"))
    except Exception:  # noqa: BLE001
        return False
    return float(np.mean((a[..., 3] == 54) & (a[..., :3].max(axis=-1) == 0))) > 0.05


def fetch_radar(cfg: dict, valid_kst: dt.datetime, window_h: int, session=None, tries: int = 3) -> bytes | None:
    s = session or requests
    u = radar_url(cfg, valid_kst, window_h)
    for attempt in range(tries):
        try:
            r = s.get(u, timeout=cfg["compare"]["timeout_s"])
            if r.status_code == 200 and r.content[:4] == b"\x89PNG":
                if radar_ready(r.content):
                    return r.content
                log.info("radar %s %dh: not there yet", f"{valid_kst:%m%d%H%M}", window_h)
                return None
            log.warning("radar %s %dh: HTTP %s %r", f"{valid_kst:%m%d%H}", window_h, r.status_code, r.content[:80])
        except Exception as e:  # noqa: BLE001
            log.warning("radar %s %dh: %r", f"{valid_kst:%m%d%H}", window_h, e)
        time.sleep(3 * (attempt + 1))
    return None


def radar_key(cfg: dict, window_h: int, valid_kst: dt.datetime) -> str:
    ext = encode.EXT[cfg["output"]["format"]]
    return f"{cfg['compare']['prefix']}radar/{window_h}h/{valid_kst:%Y%m%d%H}.{ext}"


def wanted_hours(cfg: dict, now_kst: dt.datetime) -> list[dt.datetime]:
    """Hours (KST, on the hour) to keep: the newest one the radar has had time to finish, back keep_hours."""
    c = cfg["compare"]
    last = (now_kst - dt.timedelta(minutes=c["radar_delay_min"])).replace(minute=0)
    return [last - dt.timedelta(hours=i) for i in range(c["keep_hours"])][::-1]


def now_slot(t: dt.datetime) -> dt.datetime:
    """The model hour a 최신 frame ending at t is shown at: the hour nearest its end, i.e. the hour that holds more of
    the window's last hour (22:40-23:40 -> 24:00, 22:10-23:10 -> 23:00; 23:30 -> 24:00)."""
    return (t + dt.timedelta(minutes=30)).replace(minute=0, second=0, microsecond=0)


def now_times(cfg: dict, now_kst: dt.datetime) -> list[dt.datetime]:
    """Candidate end times for the 최신 frame, newest first: 10-minute times from now - now_delay_min back 30 min."""
    c = cfg["compare"]
    t = now_kst - dt.timedelta(minutes=c["now_delay_min"])
    t = t.replace(minute=t.minute - t.minute % c["now_every_min"], second=0, microsecond=0)
    return [t - dt.timedelta(minutes=c["now_every_min"] * i) for i in range(4)]


def run_now(cfg: dict, st, now: dt.datetime | None = None) -> list[str]:
    """The 최신 radar frames: 1 h / 3 h accumulations ending on 10-minute marks, the newest one the Radar Center has plus
    any missing older marks of the last `now_keep_min` minutes (a late tick fills the gap), listed per window in
    compare/now.json ("series"; "tm" / "frames" = the newest). Frames older than the window are deleted."""
    c = cfg["compare"]
    if not c.get("radar_enabled", False):
        return ["- radar 최신: radar off (compare.radar_enabled)"]
    now = now or kst_now()
    key = c["prefix"] + "now.json"
    prev = st.get_json(key) or {}
    series = {str(w): dict((prev.get("series") or {}).get(str(w), {})) for w in c["windows"]}
    if not prev.get("series") and prev.get("tm"):           # first run after the series format: keep the old frame
        for w, path in (prev.get("frames") or {}).items():
            series.setdefault(w, {})[prev["tm"]] = path
    session = requests.Session()
    t0 = time.monotonic()
    ext = encode.EXT[cfg["output"]["format"]]
    cand = now_times(cfg, now)
    top = max(series[str(c["windows"][0])], default="")
    # window of marks to hold, newest candidate back now_keep_min
    first = cand[0] - dt.timedelta(minutes=c["now_keep_min"])
    marks = [cand[0] - dt.timedelta(minutes=c["now_every_min"] * i)
             for i in range(c["now_keep_min"] // c["now_every_min"] + 1)]
    todo = [t for t in marks if any(f"{t:%Y%m%d%H%M}" not in series[str(w)] for w in c["windows"])]
    # newest: walk the candidates until the Radar Center has both windows; then fill older gaps (a few per run)
    new, got, budget = 0, False, c.get("now_max_fetch", 4)
    for t in todo:
        if got:
            if budget <= 0:
                break
            budget -= 1
        tm = f"{t:%Y%m%d%H%M}"
        pngs = {w: fetch_radar(cfg, t, w, session, tries=2) for w in c["windows"] if tm not in series[str(w)]}
        if not got and not all(pngs.values()) and t in cand:
            continue                                        # not out yet: the next older candidate
        pngs = {w: png for w, png in pngs.items() if png}
        if not pngs:
            continue
        st.check_budget(len(pngs) + 2)
        for w, png in pngs.items():
            k = f"{c['prefix']}radar/now/{w}h_{tm}.{ext}"
            st.put_bytes(k, radar_frame(cfg, png, t, w), cfg["storage"]["image_cache_control"])
            series[str(w)][tm] = k.split("/", 1)[1]
            new += 1
        got = True
    if not new:
        return [f"- radar 최신: {top or '-'} is still the newest ({time.monotonic() - t0:.0f} s)"]
    cut = f"{first:%Y%m%d%H%M}"
    old = []
    for w in series:
        for tm in [x for x in series[w] if x < cut]:
            old.append(c["prefix"] + series[w].pop(tm))
    common = set.intersection(*(set(s) for s in series.values())) if all(series.values()) else set()
    newest = max(common) if common else max((tm for s in series.values() for tm in s), default="")
    if not newest:
        if old:
            st.delete_keys(old, {})
        return [f"- radar 최신: no frames in window ({time.monotonic() - t0:.0f} s)"]
    frames = {w: s[newest] for w, s in series.items() if newest in s}
    t = dt.datetime.strptime(newest, "%Y%m%d%H%M")
    doc = {"schema": 2, "generated_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
           "tz": "KST", "tm": newest, "slot": f"{now_slot(t):%Y%m%d%H}", "frames": frames,
           "series": {w: dict(sorted(s.items())) for w, s in series.items()}}
    st.put_bytes(key, json.dumps(doc, separators=(",", ":")).encode(), "no-cache, max-age=0")
    if old:
        st.delete_keys(old, {})
    lag = (now - t).total_seconds() / 60
    return [f"- radar 최신: {t:%H:%M} KST, {new} new frames, {len(old)} pruned, {lag:.0f} min behind now, "
            f"{time.monotonic() - t0:.0f} s (measured)"]


def run(cfg: dict, st, now: dt.datetime | None = None) -> list[str]:
    """Bring compare/ up to date: missing radar frames of the last keep_hours, prune older ones, write the index."""
    from . import forecast_grid
    c = cfg["compare"]
    now = now or kst_now()
    man_key = c["prefix"] + "index.json"
    man = st.get_json(man_key) or {}
    radar = {w: dict(man.get("radar", {}).get(str(w), {})) for w in c["windows"]}
    hours = wanted_hours(cfg, now)
    keep = {f"{h:%Y%m%d%H}" for h in hours}
    inv = st.inventory_bytes()                   # list only compare/ (Class A budget); the rest from the inventory
    if (inv or {}).get("dfs"):                   # images of the former 초단기 job (removed 2026-12-27, owner)
        st.delete_prefix("dfs/", st.list_sizes("dfs/"))
    top = c["prefix"].rstrip("/")
    sizes = st.list_sizes(c["prefix"]) if inv else st.list_sizes()
    used = sum(sizes.values()) + (sum(v for k, v in inv.items() if k != top) if inv else 0)
    session = requests.Session()
    lines, new, t0 = [], 0, time.monotonic()
    for w in (c["windows"] if c.get("radar_enabled", False) else []):
        for h in hours:
            k = f"{h:%Y%m%d%H}"
            if k in radar[w]:
                continue
            png = fetch_radar(cfg, h, w, session)
            if png is None:
                continue
            data = radar_frame(cfg, png, h, w)
            if used + len(data) > cfg["storage"]["max_bytes"]:
                lines.append("- radar: storage cap reached, stopped")
                break
            key = radar_key(cfg, w, h)
            st.check_budget(1)
            st.put_bytes(key, data, cfg["storage"]["image_cache_control"])
            used += len(data)
            radar[w][k] = key.split("/", 1)[1]
            new += 1
    gone = []
    for w in c["windows"]:
        for k in [k for k in radar[w] if k not in keep]:
            gone.append(c["prefix"] + radar[w].pop(k))
    fc_hours = hours + [hours[-1] + dt.timedelta(hours=1)]      # the 최신 frame's slot (now_slot) can be the next hour
    fc_lines, fcst = forecast_grid.run(cfg, st, man.get("forecast", {}), fc_hours, sizes)
    lines += fc_lines
    if gone:
        st.delete_keys(gone, sizes)
    m = {"schema": 1, "generated_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
         "tz": "KST", "windows": c["windows"], "hours": [f"{h:%Y%m%d%H}" for h in hours],
         "radar": {str(w): dict(sorted(radar[w].items())) for w in c["windows"]},
         "radar_credit": c["radar_credit"], "forecast": fcst, "forecast_credit": c["forecast"]["credit"],
         "ext": encode.EXT[cfg["output"]["format"]],
         "models": {m_: ws for m_, ws in c["models"].items()}}
    st.put_bytes(man_key, json.dumps(m, ensure_ascii=False, separators=(",", ":")).encode(), "no-cache, max-age=0")
    lines.insert(0, f"- radar: {new} new frames, {len(gone)} pruned, {time.monotonic() - t0:.0f} s (measured); "
                    f"hours {hours[0]:%m-%d %H} .. {hours[-1]:%m-%d %H} KST")
    return lines
