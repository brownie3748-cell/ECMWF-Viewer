"""Published site layout and the index.json manifest (schema 2: several models).

Layout in the store (R2 bucket or local directory):
    index.json                       manifest, written after every change (last)
    NOTICE.txt                       licence / attribution notice
    <model>/<run>/<chart>_<step>.png images (.webp for runs whose entry has ext = webp)
    <model>/<run>/meta.json          written after the run's images (= run complete)
    <model>/<run>/partial.json       steps of a run still being rendered (its entry has partial = true)
    _ops/<YYYY-MM-DD>.json           request counter per R2 billing period (starts on storage.billing_day)
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import pathlib

from . import config as config_mod

log = logging.getLogger(__name__)
ROOT = pathlib.Path(__file__).resolve().parents[1]


def run_entry(meta: dict) -> dict:
    """The part of a run's meta.json that goes into the manifest."""
    e = {"run": meta["run"], "steps": meta["steps"], "wpsh": meta["wpsh"],
         "rv": meta.get("render_version", 1), "bytes": meta.get("bytes", 0)}
    if meta.get("hourly_steps"):
        e["hourly_steps"] = meta["hourly_steps"]     # surface-only steps; old apps ignore them
    if meta.get("charts"):
        e["charts"] = meta["charts"]                 # ENS: the graphs this run has (rain_* from 2026-11-27)
    if meta.get("geom"):
        e["geom"] = meta["geom"]                     # ENS: plot area per graph, for the app's time bands (app 0.18)
    if meta.get("snd"):
        e["snd"] = 2 if meta["snd"] == 2 else 1      # 1: snd_<step>.bin files (2026-12-17; app 0.27); 2: "snd" part of the step bundle
    if meta.get("bundle"):
        e["bnd"] = 1                                 # images in b_<step>.bin step bundles (2026-12-19; app 0.29)
    if meta.get("hires"):
        e["hr"] = 1                                  # images re-rendered from the 0.1 deg data (2026-12-18; app adds ?v=h)
    if meta.get("cmp"):
        e["cmp"] = meta["cmp"]                       # 강수 비교 maps: {window h: [steps]} (2026-11-28; app 0.13)
        if meta.get("cmp_bundle"):
            e["cmpb"] = 1                            # ... inside the step bundles (2026-12-22; app 1.1)
    if meta.get("ext", "png") != "png":
        e["ext"] = meta["ext"]                       # image file type of this run (webp from 2026-11-27; app 0.12)
    if meta.get("partial"):
        e["partial"] = True                          # still being rendered: steps so far (app 0.12 refreshes)
        e["final_step"] = meta["final_step"]
    return e


def runs_from_manifest(m: dict | None) -> dict[str, dict[str, dict]]:
    """{model: {run: entry}} from a schema-2 manifest (empty for none or an older schema)."""
    out: dict[str, dict[str, dict]] = {}
    if not m or m.get("schema_version") != 2:
        return out
    for mod in m.get("models", []):
        if mod.get("data_model"):              # virtual model (KIM zoom): its runs belong to the data model
            continue
        out[mod["id"]] = {r["run"]: r for r in mod.get("runs", [])}
    return out


def manifest(cfg: dict, runs: dict[str, dict[str, dict]]) -> dict:
    """index.json: per model its charts and complete runs (oldest first) with steps and WPSH per step."""
    models = []
    for mid in config_mod.model_ids(cfg):
        mc = config_mod.for_model(cfg, mid)
        rs = [dict(r) for _, r in sorted(runs.get(mid, {}).items())]
        for r in rs:
            r.pop("bytes", None)
            if mc["data"].get("source") == "ens":        # plume: the app shows "<last valid time>까지"
                drawn = next((g.get("h") for g in (r.get("geom") or {}).values()), None)    # older runs may go further
                r["end_step"] = drawn or config_mod.ens_last_step(mc, int(r["run"][8:10]))
                # runs rendered before the rain_* graphs (2026-11-27) have the temperature graphs only
                r.setdefault("charts", [c["id"] for c in mc["site"]["charts"] if c["id"].startswith("plume_")])
            elif any(c["id"].startswith("a_") for c in mc["site"]["charts"]):     # runs rendered before 편차 maps
                r.setdefault("charts", [c["id"] for c in mc["site"]["charts"] if not c["id"].startswith("a_")])
        models.append({
            "id": mid,
            "label": mc["model_label_short"],
            "title": mc["style"]["model_label"],
            "attribution": mc["style"]["credit"],
            "charts": [dict(c, hourly=True) if c["id"] in (mc["data"].get("hourly") or {}).get("charts", [])
                       else dict(c) for c in mc["site"]["charts"]],
            "runs": rs,
            "latest": rs[-1]["run"] if rs else None,
        })
        z = mc["site"].get("zoom")
        if z:                                           # virtual model: the same runs drawn on the zoom map
            by_id = {c["id"]: c for c in mc["site"]["charts"]}
            models.append(dict(models[-1], id=z["model_id"], label=z["label"], data_model=mid,
                               chart_prefix=z["prefix"], charts=[dict(by_id[c]) for c in z["charts"]]))
    snd = None
    if cfg.get("sounding"):                                 # click-a-point sounding: box, variable order, map geometry
        from . import plot, sounding
        snd = sounding.meta(cfg)
        snd["maps"] = {d: plot.map_layout(cfg, d) for d in ("default", "wide")}
        snd["models"] = list(cfg["sounding"]["models"])
    return {
        "schema_version": cfg["site"]["schema_version"],
        "generated_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "attribution": cfg["style"]["credit"],
        "kst_offset_h": cfg["style"]["kst_offset_h"],
        "path": cfg["site"]["path"],
        "default_model": config_mod.model_ids(cfg)[0],
        "models": models,
        **({"sounding": snd} if snd else {}),
    }


def write_manifest(cfg: dict, store, runs: dict[str, dict[str, dict]]) -> dict:
    m = manifest(cfg, runs)
    store.put_bytes("index.json", json.dumps(m, separators=(",", ":")).encode(),
                    cfg["storage"]["manifest_cache_control"])
    return m


def write_notice(cfg: dict, store) -> None:
    store.put_bytes("NOTICE.txt", (ROOT / "NOTICE").read_bytes(), "public, max-age=3600")
