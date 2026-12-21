"""Pipeline: render every published step of one run of one model into a local staging directory.

Downloads run in the main process (one step ahead of rendering); rendering and encoding run in
a process pool. GRIB files are deleted as soon as a step is rendered, so disk use stays small.
"""

from __future__ import annotations

import concurrent.futures as cf
import datetime as dt
import json
import logging
import pathlib
import shutil
import time

import numpy as np

from . import config as config_mod
from . import derive, encode, fetch, grib, plot, sounding

log = logging.getLogger(__name__)


class Deferred(RuntimeError):
    """The job's time limit came before the run was finished; the rendered steps are kept for the next poll."""

_CFG: dict | None = None


def _init_worker(cfg_path: str | None, model_id: str):
    global _CFG
    _CFG = config_mod.for_model(config_mod.load(cfg_path), model_id)


def chart_jobs(cfg, F, P, run, step, clim=None):
    """{chart_id: callable returning a plot.Frame} for one step (msl includes precipitation when P is given;
    the 편차 maps a_* only with the climatology of the valid time, see render.clim.grid_at)."""
    window = fetch.tp_window(step, cfg)
    jobs = {
        "msl": lambda: plot.chart_msl(cfg, F, run, step, P, window if P is not None else None),
        "rh700": lambda: plot.chart_rh700(cfg, F, run, step),
        "t2m": lambda: plot.chart_t2m(cfg, F, run, step),
        "mfc925": lambda: plot.chart_mfc(cfg, F, 925, run, step)[0],
        "mfc850": lambda: plot.chart_mfc(cfg, F, 850, run, step)[0],
        "ept925": lambda: plot.chart_ept(cfg, F, 925, run, step),
        "ept850": lambda: plot.chart_ept(cfg, F, 850, run, step),
        "ept700": lambda: plot.chart_ept(cfg, F, 700, run, step),
        "gz500_wide": lambda: plot.chart_gz(cfg, F, 500, run, step, domain="wide"),
    }
    if P is not None and ("2d", 0) in F.data:
        jobs["snow"] = lambda: plot.chart_snow(cfg, F, P, run, step, window)
    for lv in (925, 850, 700, 500, 300, 200):
        jobs[f"gz{lv}"] = (lambda lv=lv: plot.chart_gz(cfg, F, lv, run, step))
    if clim is not None:
        jobs["a_t2m"] = lambda: plot.chart_anom(cfg, F, "t2m", None, run, step, clim)
        jobs["a_gz500"] = lambda: plot.chart_anom(cfg, F, "gz500", None, run, step, clim)
        for lv in (925, 850, 700):
            jobs[f"a_t{lv}"] = (lambda lv=lv: plot.chart_anom(cfg, F, "t", lv, run, step, clim))
            jobs[f"a_ept{lv}"] = (lambda lv=lv: plot.chart_anom(cfg, F, "ept", lv, run, step, clim))
    return jobs


def compare_windows(cfg: dict) -> list[int]:
    """강수 비교 windows (h) this model draws: config compare.models (KIM 1 / 3 h, IFS 3 h)."""
    return list((cfg.get("compare") or {}).get("models", {}).get(cfg["model_id"], []))


def keep_tp_for_compare(cfg: dict, F, step: int, gdir: pathlib.Path) -> None:
    """Worker: the step's cumulative precipitation on the KIM map's lat/lon box (tp/<step>.npz next to the GRIB),
    read by compare_charts once every step is done (a window spans steps rendered by different workers)."""
    if not compare_windows(cfg) or step > cfg["compare"]["max_step"] or ("tp", 0) not in F.data:
        return
    b = plot.domain_geometry(cfg["domains"][cfg["compare"]["domain"]])["bbox"]
    S = F.crop(b["lat_min"] - 0.5, b["lat_max"] + 0.5, b["lon_min"] - 0.5, b["lon_max"] + 0.5)
    d = gdir / "tp"
    d.mkdir(exist_ok=True)
    np.savez_compressed(d / f"{step}.npz", lat=S.lat, lon=S.lon, tp=np.asarray(S[("tp", 0)], np.float32))


def render_compare(run_s: str, step: int, window: int, now_path: str, prev_path: str, outdir: str) -> dict:
    """Worker: one 강수 비교 map (precipitation of `window` hours ending at step, the radar's colours)."""
    cfg = _CFG
    run = dt.datetime.strptime(run_s, "%Y%m%d%H")
    a, b = np.load(now_path), np.load(prev_path)
    acc = derive.tp_accum_mm(a["tp"], b["tp"])
    fr = plot.chart_compare(cfg, a["lat"], a["lon"], acc, run, step, window)
    fmt = cfg["output"]["format"]
    data = encode.encode(fr.png_bytes(), fmt, cfg["output"]["png8_colors"], cfg["output"]["webp_quality"])
    path = pathlib.Path(outdir) / f"cmp{window}_{step:03d}.{encode.EXT[fmt]}"
    path.write_bytes(data)
    return {"step": step, "window": window, "bytes": len(data)}


def compare_pairs(cfg: dict, gdir: pathlib.Path, skip: set,
                  ready: set | None = None) -> list[tuple[int, int, pathlib.Path, pathlib.Path]]:
    """(window, step, tp at step, tp at step - window) of the 강수 비교 maps that can be drawn now and are not in skip
    (ready: only these steps, i.e. steps whose render finished)."""
    tdir = gdir / "tp"
    have = {int(p.stem): p for p in tdir.glob("*.npz")} if tdir.exists() else {}
    if ready is not None:
        have = {k: v for k, v in have.items() if k in ready}
    return [(w, s, have[s], have[s - w]) for w in compare_windows(cfg) for s in sorted(have)
            if s > 0 and s - w in have and (w, s) not in skip]


def compare_charts(cfg: dict, pool, run: dt.datetime, gdir: pathlib.Path, rdir: pathlib.Path,
                   skip: set | None = None) -> dict:
    """강수 비교 maps of a finished run: for each window, every step whose window start was also rendered here
    (except the (window, step) pairs in skip, drawn while the run was rendered).
    Returns {"cmp": {window: [steps]}, "images", "bytes"} (empty for a model without compare windows)."""
    futs = []
    for w, s, now_p, prev_p in compare_pairs(cfg, gdir, skip or set()):
        futs.append(pool.submit(render_compare, f"{run:%Y%m%d%H}", s, w, str(now_p), str(prev_p), str(rdir)))
    out = {}
    nbytes = 0
    for f in futs:
        try:
            r = f.result()
        except Exception as e:  # noqa: BLE001        # a 강수 비교 map never fails the run
            log.warning("%s %s: 강수 비교 map skipped (%r)", cfg["model_id"], f"{run:%Y%m%d%H}", e)
            continue
        out.setdefault(str(r["window"]), []).append(r["step"])
        nbytes += r["bytes"]
    return {"cmp": {k: sorted(v) for k, v in sorted(out.items())}, "images": sum(len(v) for v in out.values()),
            "bytes": nbytes} if out else {}


def render_step(run_s: str, step: int, grib_path: str, tp_prev_path: str | None, outdir: str) -> dict:
    """Worker: render all charts of one step, write images, delete the GRIB inputs."""
    cfg = _CFG
    if sounding.enabled(cfg):
        cfg = dict(cfg, _sounding_box=True)               # dotted Korea frame on the maps (plot.Frame)
    run = dt.datetime.strptime(run_s, "%Y%m%d%H")
    out = pathlib.Path(outdir)
    t0 = time.monotonic()
    fmt = cfg["output"]["format"]
    F = grib.read(grib_path, cfg["data"]["read_region"])
    P = grib.read(tp_prev_path, cfg["data"]["read_region"]) if tp_prev_path else None
    derive.ensure_rh(F, 700)
    keep_tp_for_compare(cfg, F, step, pathlib.Path(grib_path).parent)
    sizes = {}
    want = [c["id"] for c in cfg["site"]["charts"]]
    hourly_only = fetch.is_hourly_only(step, cfg)
    if hourly_only:                                    # surface-only step: surface charts, no WPSH
        want = [c for c in want if c in cfg["data"]["hourly"]["charts"]]

    bundle = {} if cfg["output"].get("bundle") else None     # one file per step (encode.pack), else one per chart

    def save(chart_id, frame):
        data = encode.encode(frame.png_bytes(), fmt, cfg["output"]["png8_colors"], cfg["output"]["webp_quality"])
        sizes[chart_id] = len(data)
        if bundle is not None:
            bundle[chart_id] = data
            return
        path = out / encode.with_ext(cfg["site"]["path"].format(model=cfg["model_id"], run=run_s, chart=chart_id,
                                                                step=step), fmt).split("/", 2)[-1]
        path.write_bytes(data)

    clim = None
    if any(c.startswith("a_") for c in want):
        from . import clim as clim_mod
        clim = clim_mod.grid_at(cfg, run + dt.timedelta(hours=step))     # None: no climatology, no 편차 maps
    jobs = chart_jobs(cfg, F, P, run, step, clim)
    for cid in want:
        if cid in jobs:
            if not cid.startswith("a_"):
                save(cid, jobs[cid]())
                continue
            try:                         # a 편차 map never fails the run (KIM: a lost run costs ~1.9 GB of quota)
                save(cid, jobs[cid]())
            except Exception as e:  # noqa: BLE001
                log.warning("%s %s +%d %s: skipped (%r)", cfg["model_id"], run_s, step, cid, e)
    z = None if hourly_only else cfg["site"].get("zoom")
    if z:                                               # Korea zoom: same charts on the zoom map, prefixed ids
        zcfg = dict(cfg, domains=dict(cfg["domains"], default=cfg["domains"][z["domain"]]))
        zjobs = chart_jobs(zcfg, F, P, run, step)
        for cid in z["charts"]:
            save(z["prefix"] + cid, zjobs[cid]())
    res = {}
    if not hourly_only:
        fr, res = plot.overlay_wpsh(cfg, F, run, step)     # also gives H / H-50 for the manifest
    if "wpsh500" in want:
        save("wpsh500", fr)
    if "wpsh500_wide" in want:
        save("wpsh500_wide", plot.overlay_wpsh(cfg, F, run, step, "wide")[0])
    snd, snd_in_bundle = 0, False
    if sounding.enabled(cfg) and not hourly_only:         # profiles of the Korea box for the app's click-a-point skew-T
        try:
            blob = sounding.build(cfg, F)
            if blob and bundle:
                bundle["snd"] = blob                      # 2026-12-21: inside the step bundle, one R2 write less per step
                snd, snd_in_bundle = len(blob), True
            elif blob:
                (out / f"snd_{step:03d}.bin").write_bytes(blob)
                snd = len(blob)
        except Exception as e:  # noqa: BLE001           # the sounding never fails the step
            log.warning("%s %s +%d: sounding skipped (%r)", cfg["model_id"], run_s, step, e)
    if bundle:
        (out / encode.bundle_name(step)).write_bytes(encode.pack(bundle))
    for p in (grib_path, tp_prev_path):
        if p:
            pathlib.Path(p).unlink(missing_ok=True)
    wpsh = [round(res["H"]), round(res["line_gpm"])] if res.get("drawn") else None
    return {"step": step, "seconds": time.monotonic() - t0, "bytes": sum(sizes.values()) + snd,
            "images": len(sizes), "wpsh": wpsh, "charts": sorted(sizes), "snd": snd, "snd_in_bundle": snd_in_bundle, "bundle": bundle is not None}


def run_summary(cfg: dict, run: dt.datetime, results: list[dict]) -> dict:
    """The manifest part of a run from its rendered steps: main / hourly steps, WPSH, images, the 편차 charts.
    Used for meta.json and for the entry of a run still being rendered (published step by step)."""
    results = sorted(results, key=lambda r: r["step"])
    hourly = [r["step"] for r in results if fetch.is_hourly_only(r["step"], cfg)]
    main = [r for r in results if r["step"] not in hourly]
    out = {
        "steps": [r["step"] for r in main],
        "hourly_steps": hourly,             # surface-only steps (data.hourly): only the hourly charts exist
        "wpsh": {str(r["step"]): r["wpsh"] for r in main} if run.hour in cfg["wpsh"]["run_hours"] else None,
        "images": sum(r["images"] for r in results),
        "bytes": sum(r["bytes"] for r in results),
        "ext": encode.EXT[cfg["output"]["format"]],
    }
    if any(r.get("bundle") for r in results):
        out["bundle"] = 1                   # images in b_<step>.bin step bundles (2026-12-19; app 0.29)
    if any(r.get("snd") for r in results):
        # the run has soundings for the app's click-a-point skew-T: 1 = snd_<step>.bin files, 2 = the "snd" part of the
        # step bundle (2026-12-21; the app falls back to snd_<step>.bin for a step rendered before the switch)
        out["snd"] = 2 if any(r.get("snd_in_bundle") for r in results) else 1
    # 편차 maps: listed only when every main step has them (the app then never asks for a missing image)
    want_a = [c["id"] for c in cfg["site"]["charts"] if c["id"].startswith("a_")]
    if want_a and main:
        have = set.intersection(*[set(r.get("charts", [])) for r in main])
        out["charts"] = [c["id"] for c in cfg["site"]["charts"] if not c["id"].startswith("a_") or c["id"] in have]
    return out


def render_run(cfg: dict, sources, run: dt.datetime, site: pathlib.Path, work: pathlib.Path,
               steps: list[int] | None = None, cfg_path: str | None = None, resume: dict | None = None) -> dict:
    """Render one run of cfg's model into site/<model>/<run>/ and write its meta.json (written last).

    resume (KIM, whose downloads cost daily API quota): {"done": {step: result} already rendered and stored,
    "on_step": callable(result, files) called as each step finishes (stores its images, then they may be
    deleted locally), "deadline": time.monotonic() value after which no new step starts (raises Deferred)}.
    A job cancelled or stopped mid-run then loses at most the steps in flight (2026-11-22: a whole KIMR run,
    about 1.9 GB of quota, was lost to the 180 min job timeout and downloaded again)."""
    from . import ens
    if ens.is_ens(cfg):                       # AIFS-ENS: one plume graph per run, no map steps
        return ens.render_run(cfg, sources, run, site, work)
    resume = resume or {}
    done = {int(k): v for k, v in (resume.get("done") or {}).items()}
    on_step, deadline = resume.get("on_step"), resume.get("deadline")
    run_s = f"{run:%Y%m%d%H}"
    model = cfg["model_id"]
    rdir = site / model / run_s
    if rdir.exists():
        shutil.rmtree(rdir)          # partial leftovers from an interrupted job
    rdir.mkdir(parents=True)
    gdir = work / "grib" / model / run_s
    gdir.mkdir(parents=True, exist_ok=True)
    tp_put, tp_get = resume.get("tp_put"), resume.get("tp_get")
    # 강수 비교 maps while the run is rendered (owner 2026-12-07: a KIM run still loading had none): each map is drawn
    # as soon as both of its steps are done and handed to on_cmp (stored and published with the partial run)
    on_cmp = resume.get("on_cmp")
    cmp_sub = {(int(w), s) for w, ss in (resume.get("cmp") or {}).items() for s in ss}
    cmp_done = {str(w): list(ss) for w, ss in (resume.get("cmp") or {}).items()}
    cmp_futs: list = []
    if done and tp_get:                  # 강수 비교: the resumed steps' precipitation, kept in the store
        tp_get(gdir / "tp", sorted(done))
    steps = steps if steps is not None else sorted(fetch.published_steps(run.hour, cfg)
                                                   + fetch.hourly_steps(run.hour, cfg))
    t0 = time.monotonic()
    results, dl_seconds, srcs = [dict(r) for _, r in sorted(done.items())], 0.0, set()
    if done:
        srcs.add("resumed")
        log.info("%s %s: resuming, %d steps already rendered", model, run_s, len(done))
    deferred = False
    with cf.ProcessPoolExecutor(cfg["site"]["workers"], initializer=_init_worker,
                                initargs=(cfg_path, model)) as pool:
        futures, handled = [], set()

        def flush(block: bool = False) -> None:
            for f in futures:
                if id(f) in handled or not (block or f.done()):
                    continue
                r = f.result()
                handled.add(id(f))
                results.append(r)
                if on_step:
                    on_step(r, sorted(p for p in rdir.glob(f"*_{r['step']:03d}.*") if not p.name.startswith("cmp")))
                tp = gdir / "tp" / f"{r['step']}.npz"
                if tp_put and tp.exists():
                    tp_put(r["step"], tp)
            if on_cmp:
                ready = {int(k) for k in done} | {x["step"] for x in results}
                for w, s, now_p, prev_p in compare_pairs(cfg, gdir, cmp_sub, ready):
                    cmp_sub.add((w, s))
                    cmp_futs.append(pool.submit(render_compare, run_s, s, w, str(now_p), str(prev_p), str(rdir)))
                for f in list(cmp_futs):
                    if not (block or f.done()):
                        continue
                    cmp_futs.remove(f)
                    try:
                        c = f.result()
                    except Exception as e:  # noqa: BLE001     # a 강수 비교 map never fails the run
                        log.warning("%s %s: 강수 비교 map skipped (%r)", model, run_s, e)
                        continue
                    p = rdir / f"cmp{c['window']}_{c['step']:03d}.{encode.EXT[cfg['output']['format']]}"
                    on_cmp(c, p)
                    cmp_done.setdefault(str(c["window"]), []).append(c["step"])

        # A step whose download keeps failing (KMA: 'HTTP 200 # ERROR: CGI ...' for one field, 2026-11-18) is put
        # aside and tried once more at the end; if it still fails, the run is published without it as long as
        # no more than site.max_missing_steps are missing (0 = any failure fails the run, as before).
        allow = cfg["site"].get("max_missing_steps", 0)
        try:
            pending, missing = [s for s in steps if s not in done], []
            for attempt in (1, 2):
                later = []
                for step in pending:
                    if deadline is not None and time.monotonic() > deadline:
                        deferred = True
                        break
                    try:
                        r = sources.fetch_step(run, step, gdir)
                    except RuntimeError as e:
                        if allow == 0 or type(e).__name__ == "QuotaError":    # daily limit: stop, do not skip
                            raise
                        log.warning("%s %s +%d: download failed (%s), %s", model, run_s, step, str(e)[:160],
                                    "retried at the end" if attempt == 1 else "left out")
                        later.append(step)
                        continue
                    dl_seconds += r["seconds"]
                    srcs.add(r["source"])
                    tp_prev = None
                    if step > 0:
                        try:
                            rp = sources.fetch_step(run, step - fetch.tp_window(step, cfg), gdir, tp_only=True)
                            dl_seconds += rp["seconds"]
                            tp_prev = rp["path"]
                        except RuntimeError as e:
                            if allow == 0 or type(e).__name__ == "QuotaError":
                                raise
                            log.warning("%s %s +%d: no precipitation window (%s)", model, run_s, step, str(e)[:160])
                    futures.append(pool.submit(render_step, run_s, step, r["path"], tp_prev, str(rdir)))
                    # keep at most 2 x workers steps of GRIB on disk
                    while sum(not f.done() for f in futures) > 2 * cfg["site"]["workers"]:
                        time.sleep(0.2)
                    flush()
                if deferred:
                    break
                pending = later
                if not pending:
                    break
        except Exception:
            try:
                flush(block=True)        # e.g. the hub's daily limit: keep the steps already rendered
            except Exception as e:  # noqa: BLE001
                log.warning("%s %s: could not store finished steps (%s)", model, run_s, e)
            raise
        flush(block=True)                # steps in flight are stored even when the run stops here
        if deferred:
            raise Deferred(f"job time limit: {len(results)} of {len(steps)} steps rendered and kept, "
                           "the rest follows next poll")
        missing = pending
        if len(missing) > allow:
            raise RuntimeError(f"{len(missing)} steps failed to download: {missing}")
        cmp = compare_charts(cfg, pool, run, gdir, rdir, cmp_sub)
        if cmp_done:                                     # maps drawn during the run (already stored)
            merged = {w: sorted(set(cmp.get("cmp", {}).get(w, [])) | set(ss)) for w, ss in cmp_done.items()}
            merged.update({w: ss for w, ss in cmp.get("cmp", {}).items() if w not in merged})
            cmp = {"cmp": dict(sorted(merged.items())), "images": cmp.get("images", 0), "bytes": cmp.get("bytes", 0)}
    shutil.rmtree(gdir, ignore_errors=True)
    meta = dict(run_summary(cfg, run, results), **{
        "model": model,
        "run": run_s,
        "missing_steps": missing,
        "render_version": cfg["site"]["render_version"],
        "rendered_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "sources": sorted(srcs),
        "download_seconds": round(dl_seconds, 1),
        "wall_seconds": round(time.monotonic() - t0, 1),
        "render_seconds_sum": round(sum(r["seconds"] for r in results), 1),
    })
    if cmp:                                              # 강수 비교 maps (cmp<window>_<step>), app 0.13
        meta["cmp"] = cmp["cmp"]
        meta["images"] += cmp["images"]
        meta["bytes"] += cmp["bytes"]
    if getattr(sources, "stats", None):
        meta["field_ranges"] = dict(sources.stats)      # KIM: min/max per field, a units sanity check
    if hasattr(sources, "request_summary"):
        meta["kma_requests"] = sources.request_summary()
    (rdir / "meta.json").write_text(json.dumps(meta, indent=1))
    log.info("%s run %s: %d images, %.0f MB, wall %.0f s", model, run_s, meta["images"], meta["bytes"] / 1e6,
             meta["wall_seconds"])
    return meta
