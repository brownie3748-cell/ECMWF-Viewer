"""Command line: python -m render {poll,render-run,latest}."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import os
import pathlib
import sys
import time

from . import config, encode, fetch, kim, pipeline, site
from . import sources as sources_mod
from . import store as store_mod

log = logging.getLogger("render")


def recent_cycles(n: int, now: dt.datetime | None = None) -> list[dt.datetime]:
    now = now or dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    base = now.replace(minute=0, second=0, microsecond=0, hour=(now.hour // 6) * 6)
    return [base - dt.timedelta(hours=6 * i) for i in range(n)]


def _gh_output(**kv):
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a") as fh:
            for k, v in kv.items():
                fh.write(f"{k}={v}\n")


def _summary(text: str):
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a") as fh:
            fh.write(text + "\n")
    print(text)


def process_order(cfg) -> list[str]:
    """Models in processing order within a cycle (lightest first), from site.process_order."""
    order = [m for m in cfg["site"].get("process_order", []) if m in config.model_ids(cfg)]
    return order + [m for m in config.model_ids(cfg) if m not in order]


GROUPS = ("all", "ecmwf", "kim")
# Each group's request counter in _ops/ (store.month): the jobs never write the same counter file.
COUNTERS = {"all": "", "ecmwf": "", "kim": "kim-", "dfs": "dfs-", "clim": "clim-", "radar": "radar-", "tcomp": "tcomp-", "kimgraph": "tcomp-", "sonde": "tcomp-"}


def group_models(cfg, group: str) -> list[str]:
    """Models one poll job handles: all, ecmwf (everything but the KMA API Hub models) or kim (publish.yml and
    kim.yml run as separate jobs, so a two-hour KIM run never holds back the ECMWF runs)."""
    ids = config.model_ids(cfg)
    if group == "all":
        return ids
    is_k = {m: kim.is_kma(config.for_model(cfg, m)) for m in ids}
    return [m for m in ids if is_k[m] == (group == "kim")]


def owns_dropped(group: str) -> bool:
    """Runs of a model dropped from the config are removed by the all / ecmwf job."""
    return group != "kim"


def use_own_counter(st, name: str) -> int:
    """Count this job's requests in _ops/<prefix><month>.json and lower its Class A limit by what the other jobs
    counted this month (their files are read once, at the start). Returns the other jobs' Class A count."""
    month = st.month
    others = sum((st.get_json(f"_ops/{pre}{month}.json") or {}).get("class_a", 0)
                 for pre in set(COUNTERS.values()) - {COUNTERS[name]})
    st.month, st._month_ops = COUNTERS[name] + month, None
    st.scfg = dict(st.scfg, max_class_a_per_month=st.scfg["max_class_a_per_month"] - others)
    return others


def write_manifest(cfg, st, runs, mine) -> None:
    """index.json with this job's models from `runs` and every other model as the store has it now: the other
    poll job (publish.yml / kim.yml) may have published or pruned a run since this job started."""
    if set(mine) >= set(config.model_ids(cfg)):
        site.write_manifest(cfg, st, runs)
        return
    fresh = site.runs_from_manifest(st.get_json("index.json"))
    merged = {m: (runs.get(m, {}) if m in mine else fresh.get(m, runs.get(m, {})))
              for m in set(runs) | set(fresh)}
    site.write_manifest(cfg, st, merged)


def _poll_plan(cfg, store_runs, complete_by_model, rv, models=None, dropped=True):
    """Work for one poll: (todo [(cycle, model)], remove {model: [run]}).

    Newest cycle first; within a cycle the models in process_order (lightest first).
    rv: render_version, an int for all models or {model: int}. models: the models this job handles (default all);
    dropped: also remove the runs of models no longer in the config."""
    rv_of = (lambda m: rv[m]) if isinstance(rv, dict) else (lambda m: rv)
    models = config.model_ids(cfg) if models is None else models
    todo, remove = [], {}
    cycles = sorted({c for cs in complete_by_model.values() for c in cs}, reverse=True)
    for c in cycles:
        rs = f"{c:%Y%m%d%H}"
        for mid in process_order(cfg):
            if mid in models and c in complete_by_model.get(mid, []):
                have = store_runs.get(mid, {}).get(rs)
                if not have or have.get("partial") or (have.get("rv") != rv_of(mid) and not _quota_model(cfg, mid)):
                    todo.append((c, mid))
    for mid in models:
        target = {f"{c:%Y%m%d%H}" for c in complete_by_model.get(mid, [])}
        gone = sorted(set(store_runs.get(mid, {})) - target)
        if gone:
            remove[mid] = gone
    for mid in set(store_runs) - set(config.model_ids(cfg)) if dropped else ():     # model dropped from the config
        remove[mid] = sorted(store_runs[mid])
    return todo, remove


def _quota_model(cfg, mid) -> bool:
    """KIM (KMA API Hub): every download costs daily quota, so a stored run is never fetched again just to
    re-render it with a newer render_version (one KIMR run is about 1.9 GB of the 5 GB a day); new runs get it."""
    return kim.is_kma(config.for_model(cfg, mid))


PARTIAL = "partial.json"                  # <model>/<run>/partial.json: steps of a run still being rendered


def _resumable(mcfg, st, mid, c) -> bool:
    """A KIM run an earlier job partly rendered (and that is still young enough to finish). ECMWF runs: False (a
    partly rendered ECMWF run is in the manifest as partial and goes back into the poll's todo list)."""
    if not kim.is_kma(mcfg):
        return False
    age_h = (dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) - c).total_seconds() / 3600
    if age_h > mcfg["kma"].get("max_fetch_age_h", 1e9) + mcfg["kma"].get("resume_extra_h", 12):
        return False
    return bool(st.get_json(f"{mid}/{c:%Y%m%d%H}/{PARTIAL}"))


TP_DIR = "_tp/"


class LiveRun:
    """A run published step by step (owner 2026-11-27: "like Tropical Tidbits"): each rendered step's images go to
    the store at once (upload threads, so downloads and rendering do not wait), and the run's manifest entry
    (partial = true, the steps uploaded so far) is rewritten at most every site.live_publish_s seconds. The
    app shows those steps and refreshes the manifest while a run is partial. partial.json (the steps' results)
    lets the next poll resume a run a job did not finish (KIM: the downloads cost daily API quota).

    `runs` is the job's {model: {run: entry}} (updated in place); the caller replaces the partial entry with the
    one from meta.json when the run is finished, as before."""

    def __init__(self, cfg, mcfg, st, mid, run, rv, sizes, runs, mine, usage=None, deadline=None):
        import concurrent.futures as cf
        import threading

        self.cfg, self.mcfg, self.st, self.mid, self.run = cfg, mcfg, st, mid, run
        self.rs = f"{run:%Y%m%d%H}"
        self.prefix, self.key = f"{mid}/{self.rs}/", f"{mid}/{self.rs}/{PARTIAL}"
        self.sizes, self.runs, self.mine, self.usage, self.deadline = sizes, runs, mine, usage, deadline
        part = st.get_json(self.key) or {}
        self.part = part if part.get("rv") == rv else {"rv": rv, "done": {}}
        self.done = dict(self.part["done"])             # resumed steps, then every step whose upload finished
        self.cmp = {w: list(v) for w, v in (self.part.get("cmp") or {}).items()}   # 강수 비교 maps stored so far
        self.cmp_dirty = False
        self.total = sum(sizes.values())
        self.cap = st.scfg["max_bytes"]
        self.cc = st.scfg["image_cache_control"]
        self.every = 0 if usage is not None else mcfg["site"].get("live_publish_s", 60)   # KIM: every step
        self.last_pub = None                            # None: the first finished step is published at once
        self.published = set()                          # resumed steps are published with the first new one
        self.lock, self.pub_lock = threading.Lock(), threading.Lock()
        self.pool = cf.ThreadPoolExecutor(st.scfg["upload_threads"])
        self.futures = []
        self.final_step = max(fetch.published_steps(run.hour, mcfg))

    def resume(self) -> dict:
        return {"done": self.part["done"], "on_step": self.on_step, "deadline": self.deadline,
                "tp_put": self.tp_put, "tp_get": self.tp_get, "on_cmp": self.on_cmp, "cmp": self.cmp}

    def on_cmp(self, result, path):
        """render_run: one 강수 비교 map drawn while the run is rendered (owner 2026-12-07): stored now and listed in
        the partial run, so the 강수 비교 tab has the newest run's hours before the whole run is done."""
        data = path.read_bytes()
        if self.total + len(data) > self.cap:
            raise store_mod.StorageCapError(f"{self.prefix}: 강수 비교 map would pass the storage cap")
        self.total += len(data)
        self.st.check_budget(1)
        self.st.put_bytes(self.prefix + path.name, data, self.cc)
        path.unlink()
        with self.lock:
            self.sizes[self.prefix + path.name] = len(data)
            ss = self.cmp.setdefault(str(result["window"]), [])
            if result["step"] not in ss:
                ss.append(result["step"])
            self.cmp_dirty = True
        self.maybe_publish()

    # 강수 비교 (2026-12-02): each step's precipitation (tp/<step>.npz) is kept in the store until the run is
    # finished, so a resumed run can still draw the comparison maps of the steps rendered before the stop.
    def tp_put(self, step, path):
        data = path.read_bytes()
        k = f"{self.prefix}{TP_DIR}{step}.npz"
        self.futures.append(self.pool.submit(self.st.put_bytes, k, data, "no-cache"))

    def tp_get(self, d, steps):
        d.mkdir(parents=True, exist_ok=True)
        n = 0
        for s in steps:
            raw = self.st.get_bytes(f"{self.prefix}{TP_DIR}{s}.npz")
            if raw:
                (d / f"{s}.npz").write_bytes(raw)
                n += 1
        log.info("%s: %d stored precipitation steps restored for 강수 비교", self.prefix, n)

    def _upload(self, result, files):
        for p in files:
            data = p.read_bytes()
            self.st.put_bytes(self.prefix + p.name, data, self.cc)
            with self.lock:
                self.sizes[self.prefix + p.name] = len(data)
            p.unlink()
        with self.lock:
            self.done[str(result["step"])] = result

    def on_step(self, result, files):
        """render_run: step result rendered, its image files on disk (deleted here once uploaded)."""
        new = sum(p.stat().st_size for p in files)
        if self.total + new > self.cap:
            raise store_mod.StorageCapError(f"{self.prefix}: step +{result['step']} would pass the storage cap")
        self.total += new
        self.st.check_budget(len(files))
        fut = self.pool.submit(self._upload, result, files)
        self.futures.append(fut)
        if self.usage is not None:                       # KIM: the step is recorded once its upload is done
            fut.result()
            self._raise_failed()
            self.maybe_publish()
            return
        fut.add_done_callback(self._published_after_upload)   # e.g. the first step: in the app at once
        self._raise_failed()

    def _published_after_upload(self, fut):
        if fut.exception() is None:
            try:
                self.maybe_publish()
            except Exception as e:  # noqa: BLE001
                log.warning("%s: live manifest update failed (%r); the next step tries again", self.prefix, e)

    def _raise_failed(self):
        for f in self.futures:
            if f.done() and f.exception():
                raise f.exception()

    def entry(self) -> dict | None:
        with self.lock:
            results = list(self.done.values())
        if not results:
            return None
        s = pipeline.run_summary(self.mcfg, self.run, results)
        with self.lock:
            cmp = {w: sorted(v) for w, v in sorted(self.cmp.items()) if v}
        return site.run_entry(dict(s, run=self.rs, render_version=self.part["rv"], partial=True,
                                   final_step=self.final_step, cmp=cmp or None))

    def maybe_publish(self, force: bool = False):
        with self.pub_lock:                              # upload threads and the main thread
            self._publish(force)

    def _publish(self, force: bool):
        now = time.monotonic()
        with self.lock:
            new = set(self.done) - self.published
        if not (new or self.cmp_dirty) or (not force and self.last_pub is not None and now - self.last_pub < self.every):
            return
        e = self.entry()
        if e is None:
            return
        with self.lock:
            self.part["done"] = dict(self.done)
            self.part["cmp"] = {w: sorted(v) for w, v in self.cmp.items()}
            self.published |= set(self.done)
            self.cmp_dirty = False
        raw = json.dumps(self.part).encode()
        self.st.put_bytes(self.key, raw, "no-cache")
        with self.lock:
            self.sizes[self.key] = len(raw)
        if self.usage is not None:
            kim.save_usage(self.st, self.usage)         # the quota count survives a cancelled job too
        self.runs.setdefault(self.mid, {})[self.rs] = e
        write_manifest(self.cfg, self.st, self.runs, self.mine)
        self.last_pub = now

    def close(self, finished: bool) -> None:
        """Wait for the uploads. finished: meta.json follows (the caller writes the final entry); otherwise the
        steps uploaded so far stay published as a partial run for the next poll."""
        self.pool.shutdown(wait=True)
        errors = [f.exception() for f in self.futures if f.exception()]
        if not finished:
            try:
                self.maybe_publish(force=True)
            except Exception as e:  # noqa: BLE001
                log.warning("%s: could not record the steps rendered so far (%s)", self.prefix, e)
        if errors:
            raise errors[0]
        if finished:                                    # the comparison maps are drawn: drop the kept steps
            try:
                keys = [f"{self.prefix}{TP_DIR}{st}.npz" for st in self.done]    # deleting a missing key is fine
                if keys:
                    self.st.delete_keys(keys, self.sizes)
            except Exception as e:  # noqa: BLE001
                log.warning("%s: could not delete %s (%s)", self.prefix, TP_DIR, e)


def _complete_runs(mcfg, st, mid, src, cycles, stored: dict, keep: int, notes: list) -> list[dt.datetime]:
    """Complete runs of one model among cycles (newest first), at most keep of them."""
    out, quota_stop = [], False
    for c in cycles:
        rs = f"{c:%Y%m%d%H}"
        if stored.get(rs):
            out.append(c)                  # already published: complete, no need to ask the source again
        elif _resumable(mcfg, st, mid, c):
            out.append(c)                  # partly rendered by an earlier job: complete, no probe
        elif not quota_stop:
            try:
                if src.run_complete(c):
                    out.append(c)
            except kim.QuotaError as e:
                # stop probing, but keep walking the stored runs: a 'break' here left the stored KIM runs out
                # of the window and the prune step deleted all of them (2026-11-22)
                notes.append(f"{mid}: {e}")
                quota_stop = True
        if len(out) >= keep:
            break
    return out


def _newer_complete(cfg, sources, complete, queue):
    """[(cycle, model)] for cycles newer than each model's newest known complete run that are now complete."""
    now_cycles = recent_cycles(2)
    found = []
    for c in sorted(now_cycles, reverse=True):
        for mid in process_order(cfg):
            if mid not in sources:
                continue
            known = complete.get(mid, [])
            if (known and c <= known[0]) or (c, mid) in queue:
                continue
            if sources[mid][1].run_complete(c):
                found.append((c, mid))
    return found


def _anom_clim(st, cfg, mcfg, c, work) -> None:
    """편차 maps: the climatology days a run needs, read by the render workers (ANOM_CLIM_DIR)."""
    if not any(x["id"].startswith("a_") for x in mcfg["site"]["charts"]):
        return
    from . import clim as clim_mod
    cdir = work / "clim_grid"
    steps_all = fetch.published_steps(c.hour, mcfg) + fetch.hourly_steps(c.hour, mcfg)
    if clim_mod.fetch_grid(st, cfg, c, max(steps_all), cdir):
        log.warning("%s %s: map climatology missing in the store (run clim.yml): no 편차 maps", mcfg["model_id"], f"{c:%Y%m%d%H}")
    os.environ["ANOM_CLIM_DIR"] = str(cdir)


def hires_candidates(cfg, runs, mine, now=None) -> list[tuple[str, dt.datetime]]:
    """[(model, cycle)] of published runs that still have to be re-rendered from the 0.1 deg data, newest first
    (cfg["hires"]: pairs {model: hires model id}, max_age_h; the hires model's run_hours decide which cycles)."""
    h = cfg.get("hires")
    if not h:
        return []
    now = now or dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    out = []
    for mid, hid in h["pairs"].items():
        if mid not in mine:
            continue
        hours = config.for_model(cfg, hid)["data"].get("run_hours", [0, 6, 12, 18])
        for rs, e in runs.get(mid, {}).items():
            c = dt.datetime.strptime(rs, "%Y%m%d%H")
            if bool(e.get("bnd")) != bool(cfg["output"].get("bundle")):
                continue                     # rendered before / after step bundles: the new images would not fit it
            if e.get("hr") or e.get("partial") or c.hour not in hours or (now - c).total_seconds() > h["max_age_h"] * 3600:
                continue
            out.append((c, mid))
    out.sort(reverse=True)
    return [(mid, c) for c, mid in out]


def _hires_pass(args, cfg, st, ready, runs, mine, sizes, work, stage, t_start) -> tuple[list, list]:
    """Re-render published runs from the 0.1 deg data and overwrite their images (same names, so nothing of the
    0.25 deg render is left). Nothing is uploaded unless the whole run rendered with the same steps; a failure is
    retried by the next poll. Returns (done, notes)."""
    h = cfg["hires"]
    done, notes = [], []
    for mid, c in ready[: h["per_poll"]]:
        rs = f"{c:%Y%m%d%H}"
        if (time.monotonic() - t_start) / 60 > args.time_budget_min - h["reserve_min"]:
            notes.append(f"{mid}/{rs}: not started (time budget)")
            break
        hid = h["pairs"][mid]
        hcfg = config.for_model(cfg, hid)
        store_mod.clear_dir(stage)
        try:
            hsrc = sources_mod.make_sources(hcfg)
            _anom_clim(st, cfg, hcfg, c, work)
            hmeta = pipeline.render_run(hcfg, hsrc, c, stage, work, cfg_path=args.config,
                                        resume={"deadline": t_start + args.hard_stop_min * 60})
            old = st.get_json(f"{mid}/{rs}/meta.json")
            if not old or hmeta.get("missing_steps") or old.get("steps") != hmeta["steps"] \
                    or old.get("hourly_steps", []) != hmeta.get("hourly_steps", []):
                raise RuntimeError("0.1 deg render does not match the stored run (steps)")
            rdir = stage / hid / rs
            if bool(old.get("bundle")) != bool(hmeta.get("bundle")):
                raise RuntimeError("0.1 deg render does not match the stored run (step bundles)")
            if hmeta.get("bundle") and old.get("snd") == 2:      # the 0.25 deg soundings live inside the bundles: carry them over
                for p in rdir.glob("b_*.bin"):
                    raw = st.get_bytes(f"{mid}/{rs}/{p.name}")
                    snd = encode.unpack(raw).get("snd") if raw else None
                    if snd:
                        p.write_bytes(encode.pack(dict(encode.unpack(p.read_bytes()), snd=snd)))
            keep = ".bin" if hmeta.get("bundle") else "." + old.get("ext", "png")
            for p in rdir.rglob("*"):          # images only: soundings and the 강수 비교 maps stay as published
                if p.is_file() and (p.suffix != keep or p.name.startswith("snd_")):
                    p.unlink()
            up = st.upload_dir(rdir, f"{mid}/{rs}/", sizes, keep_others=True)
            old.update({"hires": hid, "wpsh": hmeta["wpsh"], "hires_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "bytes": sum(v for k, v in sizes.items() if k.startswith(f"{mid}/{rs}/"))})
            st.put_bytes(f"{mid}/{rs}/meta.json", json.dumps(old, separators=(",", ":")).encode(), "no-cache, max-age=0")
        except (kim.QuotaError, RuntimeError) as e:
            notes.append(f"{mid}/{rs}: {str(e)[:200]}")
            if isinstance(e, store_mod.StorageCapError):
                break
            continue
        finally:
            store_mod.clear_dir(stage)
        runs[mid][rs] = site.run_entry(old)
        write_manifest(cfg, st, runs, mine)
        done.append(f"{mid}/{rs} ({up / 1e6:.0f} MB, {hmeta['wall_seconds']:.0f} s)")
    return done, notes


def cmd_poll(args, cfg):
    work = pathlib.Path(args.work)
    stage = work / "stage"
    t_start = time.monotonic()
    st = store_mod.open_store(cfg, args.store)
    mine = group_models(cfg, args.models)
    other_ops = use_own_counter(st, args.models) if args.models != "all" else 0
    rv = {mid: config.for_model(cfg, mid)["site"]["render_version"] for mid in mine}
    old = st.get_json("index.json")
    runs = site.runs_from_manifest(old)
    keep = cfg["site"]["retention_runs"]
    cycles = recent_cycles(cfg["site"]["lookback_runs"])
    complete, sources = {}, {}
    kma_usage = kim.load_usage(st)             # shared by the KIM models: one daily API Hub budget
    kma_usage["other_calls"] = kma_usage["other_bytes"] = 0
    for k in ("kmadfs", "kmagraph"):            # the 강수 비교 forecast grids (forecast.yml) and the KIM graphs (tcomp.yml)
        other = st.get_json(f"_ops/{k}-{kma_usage['day']}.json") or {}
        if other.get("day") == kma_usage["day"]:
            kma_usage["other_calls"] += other.get("calls", 0)
            kma_usage["other_bytes"] += other.get("bytes", 0)
    kma_calls0 = kma_usage["calls"]
    probe_notes = []
    clim = None
    for mid in mine:
        mcfg = config.for_model(cfg, mid)
        if mcfg["data"].get("source") == "ens":            # climate lines for the 기온 graphs (clim.yml builds them)
            if clim is None:
                clim = st.get_json(cfg["clim"]["key"]) or {}
            mcfg["ens"]["clim"] = clim
        src = sources_mod.make_sources(mcfg)
        if kim.is_kma(mcfg):
            src.usage = kma_usage
        sources[mid] = (mcfg, src)
        complete[mid] = _complete_runs(mcfg, st, mid, src, cycles, runs.get(mid, {}),
                                       mcfg["site"].get("retention_runs", keep), probe_notes)
    todo, remove = _poll_plan(cfg, runs, complete, rv, mine, owns_dropped(args.models))
    # a run whose meta.json is in the store but not in the manifest (the other poll job wrote index.json in
    # between, or a job stopped after the upload): adopt it instead of fetching it again (KIM: 1.9 GB of quota)
    adopted = []
    for c, mid in list(todo):
        meta = st.get_json(f"{mid}/{c:%Y%m%d%H}/meta.json")
        if meta and (meta.get("render_version", 1) == rv[mid] or _quota_model(cfg, mid)):
            runs.setdefault(mid, {})[f"{c:%Y%m%d%H}"] = site.run_entry(meta)
            todo.remove((c, mid))
            adopted.append(f"{mid}/{c:%Y%m%d%H}")
    manifest_stale = old is None or site.manifest(cfg, runs)["models"] != old.get("models") \
        or old.get("path") != cfg["site"]["path"]
    lines = ["## Poll result", "", f"Store: {st.name}; models: {args.models} ({', '.join(mine)})", ""]
    for mid in mine:
        lines.append(f"- {mid}: complete runs in window {[f'{c:%Y%m%d%H}' for c in complete[mid]]}")
    # published runs whose 0.1 deg data is out (one HEAD each): re-rendered after the normal queue
    hr_ready = []
    for mid, c in hires_candidates(cfg, runs, mine)[: (cfg.get("hires") or {}).get("per_poll", 1) + 2]:
        hsrc = sources_mod.make_sources(config.for_model(cfg, cfg["hires"]["pairs"][mid]))
        if hsrc.run_complete(c):
            hr_ready.append((mid, c))
    if not todo and not remove and not manifest_stale and not hr_ready:
        if kma_usage["calls"] != kma_calls0:
            kim.save_usage(st, kma_usage)       # completeness probes count against the daily budget
        lines.append("\nNothing to do.")
        _gh_output(changed="false")
        _summary("\n".join(lines))
        return

    sizes = st.list_sizes()
    st.save_inventory(sizes)
    error = None
    # 1) prune: drop runs from the manifest first, then delete their objects
    removed = []
    for mid, rlist in remove.items():
        for r in rlist:
            runs.get(mid, {}).pop(r, None)
            removed.append(f"{mid}/{r}")
    if removed:
        write_manifest(cfg, st, runs, mine)
    for key in removed:
        st.delete_prefix(key + "/", sizes)
    # orphans: run prefixes in the bucket that the manifest does not list (interrupted uploads). Only model
    # prefixes: dfs/ (forecast.yml) and _ops/ belong to other jobs (2026-11-26: every poll deleted dfs/vsrt/ and
    # dfs/shrt/ as "orphans", so the 예보 images were gone minutes after forecast.yml uploaded them)
    listed = {f"{m}/{r}/" for m, rs in runs.items() for r in rs}
    todo_prefixes = {f"{m}/{c:%Y%m%d%H}/" for c, m in todo}
    # a KIM run with partial.json is kept for a later poll (it is no longer in todo once the hub's daily limit
    # stops the probes); _resumable's age limit decides when it is given up
    resumable = {k[: -len(PARTIAL)] for k in sizes if k.endswith("/" + PARTIAL)
                 and _resumable(config.for_model(cfg, k.split("/")[0]), st, k.split("/")[0],
                                dt.datetime.strptime(k.split("/")[1], "%Y%m%d%H"))} \
        if any(kim.is_kma(config.for_model(cfg, m)) for m in config.model_ids(cfg)) else set()
    model_ids = set(mine) | ((set(runs) - set(config.model_ids(cfg))) if owns_dropped(args.models) else set())
    orphans = sorted({"/".join(k.split("/")[:2]) + "/" for k in sizes if k.count("/") >= 2
                      and k.split("/")[0] in model_ids} - listed - todo_prefixes - resumable)
    for pfx in orphans:
        st.delete_prefix(pfx, sizes)
    if "NOTICE.txt" not in sizes:
        site.write_notice(cfg, st)
    # 2) render + upload, newest cycle first, within the time budget
    rendered, skipped, late, failed = [], [], [], []
    queue = list(todo)
    while queue:
        c, mid = queue.pop(0)
        rs = f"{c:%Y%m%d%H}"
        if error or (time.monotonic() - t_start) / 60 > args.time_budget_min:
            skipped.append(f"{mid}/{rs}")
            continue
        mcfg, src = sources[mid]
        store_mod.clear_dir(stage)
        live = None
        try:
            if kim.is_kma(mcfg):               # do not start a KIM run the daily API budget cannot finish
                src.check_budget(*kim.run_cost(mcfg, len(fetch.published_steps(c.hour, mcfg)),
                                                len(fetch.hourly_steps(c.hour, mcfg))))
            if mcfg["data"].get("source") != "ens":      # map models: published step by step (ENS: one graph)
                live = LiveRun(cfg, mcfg, st, mid, c, rv[mid], sizes, runs, mine,
                               usage=kma_usage if kim.is_kma(mcfg) else None,
                               deadline=t_start + args.hard_stop_min * 60 if kim.is_kma(mcfg) else None)
            _anom_clim(st, cfg, mcfg, c, work)
            meta = pipeline.render_run(mcfg, src, c, stage, work, cfg_path=args.config,
                                       resume=live.resume() if live else None)
            if live:
                live.close(finished=True)
        except (kim.QuotaError, RuntimeError) as e:
            if live:
                try:
                    live.close(finished=False)  # the steps uploaded so far stay in the app; the next poll resumes
                except Exception as e2:  # noqa: BLE001
                    log.warning("%s %s: uploads after the failure: %r", mid, rs, e2)
            failed.append(f"{mid}/{rs}: {str(e)[:200]}")
            if isinstance(e, store_mod.StorageCapError):
                error = str(e)                 # storage cap / request budget: no further uploads this poll
            if isinstance(e, kim.QuotaError):  # hub or own daily limit: no other KIM run can start this poll
                queue = [(qc, qm) for qc, qm in queue if not kim.is_kma(sources[qm][0])]
            store_mod.clear_dir(stage)
            continue
        finally:
            if kim.is_kma(mcfg):
                kim.save_usage(st, kma_usage)   # after every KIM run: a cancelled job keeps its count
        try:
            meta["uploaded_bytes"] = st.upload_dir(stage / mid / rs, f"{mid}/{rs}/", sizes, last="meta.json",
                                                   keep_others=live is not None)
            if live is not None:
                st.delete_prefix(f"{mid}/{rs}/{PARTIAL}", sizes)
        except store_mod.StorageCapError as e:
            error = str(e)
            skipped.append(f"{mid}/{rs}")
            continue
        finally:
            store_mod.clear_dir(stage)
        runs.setdefault(mid, {})[rs] = site.run_entry(meta)
        write_manifest(cfg, st, runs, mine)      # each finished run appears in the app right away
        rendered.append(meta)
        # a run published while this job works (long backfills) goes to the front of the queue
        new = _newer_complete(cfg, sources, complete, queue)
        for item in reversed(new):
            queue.insert(0, item)
            complete[item[1]].insert(0, item[0])
            late.append(f"{item[1]}/{item[0]:%Y%m%d%H}")
    hr_done, hr_notes = [], []
    if hr_ready and not error:
        hr_done, hr_notes = _hires_pass(args, cfg, st, hr_ready, runs, mine, sizes, work, stage, t_start)
    if not rendered and not removed and not hr_done and manifest_stale:
        write_manifest(cfg, st, runs, mine)
    if any(kim.is_kma(m) for m, _ in sources.values()):
        kim.save_usage(st, kma_usage)
    st.save_ops()
    _gh_output(changed="true")
    used = sum(sizes.values())
    ops = st.month_ops()
    lines += ["", f"Removed: {removed or 'none'}; orphans deleted: {orphans or 'none'}; "
                  f"adopted from the store: {adopted or 'none'}",
              f"Skipped (time budget or cap, next poll): {skipped or 'none'}",
              f"Published while this job ran (moved to the front): {late or 'none'}",
              f"Failed (retried next poll): {failed or 'none'}",
              f"0.1 deg re-render: done {hr_done or 'none'}; waiting / failed {hr_notes or 'none'}",
              f"KMA API Hub today (KST): {kma_usage['calls']} calls, {kma_usage['bytes'] / 1e9:.2f} GB "
              f"(guard {cfg['kma_quota']['max_calls_per_day']} calls / {cfg['kma_quota']['max_bytes_per_day'] / 1e9:.1f} GB)"
              + (f"; {probe_notes}" if probe_notes else ""), ""]
    if rendered:
        lines += ["| model | run | images | MB | download s | wall s | render s (sum) | sources |",
                  "|---|---|---|---|---|---|---|---|"]
        for r in rendered:
            lines.append(f"| {r['model']} | {r['run']} | {r['images']} | {r['bytes'] / 1e6:.1f} | "
                         f"{r['download_seconds']} | {r['wall_seconds']} | {r['render_seconds_sum']} | "
                         f"{', '.join(r['sources'])} |")
    per_model = {}
    for k, v in sizes.items():
        per_model[k.split("/")[0]] = per_model.get(k.split("/")[0], 0) + v
    lines += ["", f"**Storage: {used / 1e9:.2f} GB of cap {cfg['storage']['max_bytes'] / 1e9:.1f} GB** "
                  f"({len(sizes)} objects; " + ", ".join(f"{k} {v / 1e6:.0f} MB" for k, v in sorted(per_model.items()))
              + ")",
              f"Requests this month (upper-bound count): Class A {ops['class_a']} (this job's counter) + "
              f"{other_ops} (other jobs) of {cfg['storage']['max_class_a_per_month']}, Class B {ops['class_b']}"]
    if error:
        lines += ["", f"**STOPPED: {error}**"]
    _summary("\n".join(lines))
    if error:
        sys.exit(f"storage guard: {error}")


def cmd_render_run(args, cfg):
    """Render one run of one model into a local directory (smoke tests, debugging)."""
    run = dt.datetime.strptime(args.run, "%Y%m%d%H")
    steps = [int(s) for s in args.steps.split(",")] if args.steps else None
    mcfg = config.for_model(cfg, args.model)
    meta = pipeline.render_run(mcfg, sources_mod.make_sources(mcfg), run, pathlib.Path(args.site), pathlib.Path(args.work),
                               steps=steps, cfg_path=args.config)
    print(json.dumps(meta, indent=1))


def cmd_latest(args, cfg):
    src = sources_mod.make_sources(config.for_model(cfg, args.model))
    for c in recent_cycles(cfg["site"]["lookback_runs"]):
        if (args.main_only and c.hour not in (0, 12)):
            continue
        if src.run_complete(c):
            print(f"{c:%Y%m%d%H}")
            _gh_output(run=f"{c:%Y%m%d%H}")
            return
    sys.exit("no complete run found")


def cmd_dfs(args, cfg):
    """KMA forecast images (차트 tab, 초단기 chip): fetch new issuances, upload, prune, write dfs/index.json."""
    from . import dfs
    st = store_mod.open_store(cfg, args.store)
    use_own_counter(st, "dfs")                       # own counter file; the limit counts the other jobs too
    lines = ["## KMA forecast images (초단기)", ""]
    try:
        lines += dfs.run(cfg, st, force=args.force)
    finally:
        st.save_ops()
        _summary("\n".join(lines))


def cmd_compare(args, cfg):
    """강수 비교: radar accumulation frames and KMA forecast-grid frames for the last hours (compare/index.json)."""
    from . import compare
    st = store_mod.open_store(cfg, args.store)
    use_own_counter(st, "dfs")                       # runs in forecast.yml after `dfs`: the same counter file
    lines = ["## 강수 비교 (radar / forecast frames)", ""]
    try:
        lines += compare.run(cfg, st)
    finally:
        st.save_ops()
        _summary("\n".join(lines))


def cmd_radar_now(args, cfg):
    """강수 비교 최신: the newest 1 h / 3 h radar accumulation (every 10 min, radar.yml), compare/now.json."""
    from . import compare
    st = store_mod.open_store(cfg, args.store)
    use_own_counter(st, "radar")
    lines = ["## 강수 비교 최신 radar frame", ""]
    try:
        lines += compare.run_now(cfg, st)
    finally:
        st.save_ops()
        _summary("\n".join(lines))


def cmd_tcomp(args, cfg):
    """Observed 2 m T for the 그래프 tab (tcomp/obs.json)."""
    from . import tcomp
    st = store_mod.open_store(cfg, args.store)
    use_own_counter(st, "tcomp")
    lines = ["## 관측 기온 (ASOS, 그래프 tab)", ""]
    try:
        lines += tcomp.run(cfg, st)
    finally:
        st.save_ops()
        _summary("\n".join(lines))


def cmd_kimgraph(args, cfg):
    """그래프 tab: KIMG / KIML meteograms of new runs (graphs/)."""
    from . import kimgraph
    st = store_mod.open_store(cfg, args.store)
    use_own_counter(st, "kimgraph")
    lines = ["## KIMG / KIML graphs", ""]
    try:
        lines += kimgraph.run(cfg, st)
    finally:
        st.save_ops()
        _summary("\n".join(lines))


def cmd_sonde(args, cfg):
    """고층 지점: radiosonde observations from the KMA API Hub (sonde/)."""
    from . import sonde
    st = store_mod.open_store(cfg, args.store)
    use_own_counter(st, "sonde")
    lines = ["## Radiosonde observations", ""]
    try:
        lines += sonde.run(cfg, st)
    finally:
        st.save_ops()
        _summary("\n".join(lines))


def cmd_clim(args, cfg):
    """Build clim/points.json (ERA5 climatology + KMA normals at the ENS points) and upload it to the store."""
    from . import clim as clim_mod
    st = store_mod.open_store(cfg, args.store)
    use_own_counter(st, "clim")
    t0 = time.monotonic()
    data, files = clim_mod.build(cfg)
    raw = json.dumps(data, separators=(",", ":")).encode()
    sizes = st.list_sizes()
    new = len(raw) + sum(len(b) for b in files.values())
    after = sum(v for k, v in sizes.items() if not k.startswith("clim/")) + new
    if after > st.scfg["max_bytes"]:
        sys.exit(f"storage guard: clim files ({new / 1e6:.0f} MB) would bring the bucket to {after / 1e9:.2f} GB")
    st.check_budget(len(files) + 2)
    with __import__("concurrent.futures").futures.ThreadPoolExecutor(cfg["storage"]["upload_threads"]) as ex:
        list(ex.map(lambda kv: st.put_bytes(kv[0], kv[1], "public, max-age=86400"), files.items()))
    st.put_bytes(cfg["clim"]["key"], raw, "no-cache, max-age=0")
    st.save_ops()
    k = data["kma"]["points"]
    _summary("\n".join(["## Climate (clim/points.json, clim/grid/)", "",
                        f"- ERA5: {len(data['era5']['points'])} points, {data['era5']['chunks']} chunks read",
                        f"- Map climatology: {len(files)} day files, {sum(len(b) for b in files.values()) / 1e6:.0f} MB, "
                        f"box {data['grid']['box']}",
                        "- KMA normals: " + ", ".join(f"{p} {v['stn']} ({v['tmst'] - 30}-{v['tmst'] - 1})"
                                                       for p, v in k.items()),
                        f"- {new / 1e6:.0f} MB uploaded, {time.monotonic() - t0:.0f} s (measured); bucket after: "
                        f"{after / 1e9:.2f} GB"]))


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m render")
    ap.add_argument("--config", default=None, help="path to config.toml (default: render/config.toml)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("poll", help="render missing complete runs of every model, upload, prune, manifest")
    p.add_argument("--store", default="r2", help="r2 (credentials from env) or local:<dir>")
    p.add_argument("--work", default="work")
    p.add_argument("--models", choices=GROUPS, default="all",
                   help="ecmwf: publish.yml; kim: kim.yml (KMA API Hub models); all: both in one job")
    p.add_argument("--time-budget-min", type=float, default=150)
    p.add_argument("--hard-stop-min", type=float, default=165,
                   help="a KIM run starts no new step after this (the job times out at 180 min)")
    p = sub.add_parser("render-run", help="render one run of one model locally (optionally selected steps)")
    p.add_argument("--run", required=True)
    p.add_argument("--model", default="ifs")
    p.add_argument("--steps", default=None, help="comma-separated, e.g. 0,6,150")
    p.add_argument("--site", default="site")
    p.add_argument("--work", default="work")
    p = sub.add_parser("latest", help="print the newest complete run")
    p.add_argument("--model", default="ifs")
    p.add_argument("--main-only", action="store_true", help="00/12Z runs only")
    p = sub.add_parser("dfs", help="KMA forecast images (초단기) for the 차트 tab")
    p.add_argument("--store", default="r2", help="r2 (credentials from env) or local:<dir>")
    p.add_argument("--force", action="store_true", help="fetch the newest issuance even if published")
    p = sub.add_parser("compare", help="강수 비교: radar accumulation + KMA forecast-grid frames (compare/)")
    p.add_argument("--store", default="r2", help="r2 (credentials from env) or local:<dir>")
    p = sub.add_parser("radar-now", help="강수 비교: the newest 1 h / 3 h radar accumulation (compare/now.json)")
    p.add_argument("--store", default="r2", help="r2 (credentials from env) or local:<dir>")
    p = sub.add_parser("tcomp", help="observed 2 m T for the 그래프 tab (tcomp/obs.json)")
    p.add_argument("--store", default="r2", help="r2 (credentials from env) or local:<dir>")
    p = sub.add_parser("kimgraph", help="그래프 tab: KIMG / KIML meteograms (graphs/)")
    p.add_argument("--store", default="r2", help="r2 (credentials from env) or local:<dir>")
    p = sub.add_parser("sonde", help="고층 지점: radiosonde observations from the KMA API Hub (sonde/)")
    p.add_argument("--store", default="r2", help="r2 (credentials from env) or local:<dir>")
    p = sub.add_parser("clim", help="climate lines for the ENS graphs (ERA5 climatology + KMA normals), once")
    p.add_argument("--store", default="r2", help="r2 (credentials from env) or local:<dir>")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = config.load(args.config)
    {"poll": cmd_poll, "render-run": cmd_render_run, "latest": cmd_latest, "dfs": cmd_dfs, "compare": cmd_compare,
     "radar-now": cmd_radar_now, "tcomp": cmd_tcomp, "kimgraph": cmd_kimgraph, "sonde": cmd_sonde, "clim": cmd_clim}[args.cmd](args, cfg)


if __name__ == "__main__":
    main()
