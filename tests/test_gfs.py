"""GFS source: config, step list, tp window handling and the NOMADS -> AWS fallback (no network)."""

import datetime as dt

import numpy as np

from render import config, fetch, gfs, sources

RUN = dt.datetime(2026, 12, 17, 0)


def _cfg():
    return config.for_model(config.load(), "gfs")


def _fields(cfg, tp=None):
    lat, lon = gfs.target_grid(cfg)
    a = np.zeros((lat.size, lon.size), np.float32)
    d = {("msl", 0): a, ("gh", 500): a, ("2t", 0): a}
    if tp is not None:
        d[("tp", 0)] = a + tp
    return d


def test_gfs_model_config():
    cfg = _cfg()
    assert gfs.is_gfs(cfg) and isinstance(sources.make_sources(cfg), gfs.GfsSource)
    steps = fetch.published_steps(0, cfg)
    assert steps[:3] == [0, 6, 12] and steps[-1] == 384 and len(steps) == 65
    assert fetch.tp_window(150, cfg) == 6 and cfg["site"]["retention_runs"] == 6
    assert cfg["data"]["run_hours"] == [0, 12] and not cfg["site"].get("zoom")
    assert cfg["model_id"] not in cfg["sounding"]["models"]
    assert len(cfg["site"]["charts"]) == 26


def test_run_hours_gate():
    assert gfs.GfsSource(_cfg()).run_complete(dt.datetime(2026, 12, 17, 6)) is None


def test_tp_window_from_cache_and_run_start(tmp_path, monkeypatch):
    cfg = _cfg()
    src = gfs.GfsSource(cfg)
    monkeypatch.setattr(src, "_nomads", lambda run, step, tp_only: b"x")
    monkeypatch.setattr(gfs, "read_fields", lambda path, c: _fields(c, tp=0.002 * 1))
    z0 = np.load(src.fetch_step(RUN, 0, tmp_path, tp_only=True)["path"])
    assert float(z0["tp|0"].max()) == 0.0                         # run start: nothing fell, no request
    src.fetch_step(RUN, 6, tmp_path)
    monkeypatch.setattr(src, "_nomads", lambda *a: (_ for _ in ()).throw(AssertionError("no request expected")))
    z6 = np.load(src.fetch_step(RUN, 6, tmp_path, tp_only=True)["path"])      # served from the cache
    assert abs(float(z6["tp|0"].max()) - 0.002) < 1e-9
    assert z6["tp|0"].shape == (src.lat.size, src.lon.size)


def test_fallback_to_aws_and_incomplete_file(tmp_path, monkeypatch):
    cfg = _cfg()
    src = gfs.GfsSource(cfg)

    def nomads(run, step, tp_only):
        raise RuntimeError("503")
    monkeypatch.setattr(src, "_nomads", nomads)
    monkeypatch.setattr(src, "_aws", lambda run, step, tp_only: b"x")
    monkeypatch.setattr(gfs, "read_fields", lambda path, c: _fields(c, tp=0.0))
    assert src.fetch_step(RUN, 12, tmp_path)["source"] == "aws"
    monkeypatch.setattr(gfs, "read_fields", lambda path, c: _fields(c))       # no APCP in either source
    try:
        src.fetch_step(RUN, 18, tmp_path)
        raise AssertionError("expected a failure")
    except RuntimeError as e:
        assert "all GFS sources failed" in str(e)
