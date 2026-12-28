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
    assert steps[:3] == [0, 3, 6] and steps[-1] == 300 and len(steps) == 101       # owner 2026-12-19: 3-hourly; 12-29: to +300 h
    assert fetch.published_steps(6, cfg) == steps
    assert fetch.tp_window(150, cfg) == 3 and cfg["site"]["retention_runs"] == 10
    assert cfg["data"]["run_hours"] == [0, 6, 12, 18] and not cfg["site"].get("zoom")
    assert len(cfg["site"]["charts"]) == 26


def test_run_hours_gate():
    cfg = _cfg()
    cfg["data"]["run_hours"] = [0, 12]
    assert gfs.GfsSource(cfg).run_complete(dt.datetime(2026, 12, 17, 6)) is None


def test_snow_share_of_3h_window():
    src = gfs.GfsSource(_cfg())
    run = dt.datetime(2026, 12, 19, 0)
    a3, a6 = np.full((2, 2), 0.2, np.float32), np.full((2, 2), 0.5, np.float32)
    assert np.allclose(src._snow_share(run, 3, a3), 0.2)                  # +3 h: average 0-3 h = the window
    assert np.allclose(src._snow_share(run, 6, a6), 0.8)                  # 3-6 h = 2 x 0.5 - 0.2
    assert np.allclose(src._snow_share(run, 12, a6), 0.5)                 # no +9 h: the 6 h share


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


def test_gfs_snow_and_sounding_config():
    cfg = _cfg()
    assert "gfs" in cfg["sounding"]["models"]
    assert ":CSNOW:surface:" in cfg["gfs"]["aws_pattern"] and "CSNOW" in cfg["gfs"]["vars"]


def test_msl_snow_area_from_csnow():
    """Precipitation 2 mm in the window, snow share 0.8 in the west half, 0.2 in the east half: hatch only the west."""
    from render import derive
    acc = np.full((4, 4), 2.0)
    share = np.zeros((4, 4))
    share[:, :2] = 0.8
    share[:, 2:] = 0.2
    m = derive.snow_area(acc, acc * share, 0.1, 0.5)
    assert m[:, :2].all() and not m[:, 2:].any()


def test_gefs_config_and_bilinear():
    from render import ens, gefs
    cfg = config.for_model(config.load(), "gefs")
    assert ens.is_ens(cfg) and isinstance(sources.make_sources(cfg), gefs.GefsSource)
    st = ens.steps(cfg, 12)
    assert st[:3] == [0, 6, 12] and st[-1] == 300 and len(st) == 51
    assert len(cfg["site"]["charts"]) == 18 and cfg["data"]["run_hours"] == [0, 6, 12, 18]
    assert gefs.member_name(0) == "gec00" and gefs.member_name(7) == "gep07"
    lat, lon = np.array([38.0, 37.5, 37.0]), np.array([126.0, 126.5, 127.0])       # N -> S, like the NOMADS cut
    vals = np.add.outer(lat, lon * 0.0) + lon[None, :] * 10.0
    assert abs(gefs.bilinear(vals, lat, lon, 37.25, 126.75) - (37.25 + 1267.5)) < 1e-6


def test_gdps_config():
    from render import gdps
    cfg = config.for_model(config.load(), "gdps")
    assert gdps.is_gdps(cfg) and isinstance(sources.make_sources(cfg), gdps.GdpsSource)
    steps = fetch.published_steps(0, cfg)
    assert steps[47:51] == [141, 144, 150, 156] and steps[-1] == 240 and len(steps) == 65
    assert fetch.published_steps(12, cfg) == steps and len(gdps.wanted(cfg)) == 36
    assert cfg["site"]["retention_runs"] == 5 and cfg["data"]["run_hours"] == [0, 12]
