"""Sounding data for the app's click-a-point skew-T (owner 2026-12-17).

One small file per rendered step, <model>/<run>/snd_<step>.bin: the profile at every grid point of a Korea box
(config [sounding].box, the model's own 0.25 deg grid). Content: b"SND1" + uint16 nvar, ny, nx, then zlib of the
int16 planes [var][lat ascending][lon ascending], byte-shuffled (all high bytes, then all low bytes). The variables
and their order are `layout(cfg)` (also written to the manifest); values are scaled to int16 (SCALE), -32768 = missing.
Everything comes from fields the pipeline already downloads (no extra request): 2 m and 10 m values, sp, and
T / u / v / gh at 925, 850, 700, 500, 300, 200 hPa; the dew point only where moisture is given (925, 850: q;
700: r, derived for AIFS). The instability indices are computed in the app from these profiles.
"""

from __future__ import annotations

import struct
import zlib

import numpy as np

from . import derive

NODATA = -32768
MAGIC = b"SND1"
SCALE = {"t": 50.0, "w": 100.0, "sp": 20.0, "gh": 2.0}      # K, m/s, hPa, gpm -> int16 steps per unit


def enabled(cfg: dict) -> bool:
    return cfg.get("model_id") in (cfg.get("sounding") or {}).get("models", [])


def layout(cfg: dict) -> list[str]:
    s = cfg["sounding"]
    names = ["t2", "td2", "u10", "v10", "sp"]
    for lev in s["levels"]:
        names += [f"t{lev}", f"u{lev}", f"v{lev}", f"gh{lev}"]
        if lev in s["moist_levels"]:
            names.append(f"td{lev}")
    return names


def _kind(name: str) -> str:
    return "sp" if name == "sp" else "gh" if name.startswith("gh") else "w" if name[0] in "uv" else "t"


def dewpoint_k(e_hpa: np.ndarray) -> np.ndarray:
    """Dew point (K) from vapour pressure (hPa), Bolton (1980) inverse over water."""
    x = np.log(np.maximum(e_hpa, 1e-4) / 6.112)
    return (243.5 * x / (17.67 - x) + 273.15).astype(np.float32)


def vapour_pressure_from_q(q: np.ndarray, p_hpa: float) -> np.ndarray:
    return q * p_hpa / (0.622 + 0.378 * q)


def _field(F, name: str, cfg: dict):
    """The 2D field (full read region) of a layout variable, or None."""
    d = F.data
    if name == "t2":
        return d.get(("2t", 0))
    if name == "td2":
        return d.get(("2d", 0))
    if name == "u10":
        return d.get(("10u", 0))
    if name == "v10":
        return d.get(("10v", 0))
    if name == "sp":
        sp = d.get(("sp", 0))
        return None if sp is None else sp / 100.0                 # Pa -> hPa
    kind, lev = name.rstrip("0123456789"), int(name.lstrip("abcdefghijklmnopqrstuvwxyz"))
    if kind in ("t", "u", "v", "gh"):
        return d.get((kind, lev))
    if kind == "td":
        t = d.get(("t", lev))
        if t is None:
            return None
        if ("q", lev) in d and lev != 700:
            return dewpoint_k(vapour_pressure_from_q(d[("q", lev)], float(lev)))
        r = d.get(("r", lev))
        if r is None and ("q", lev) in d:
            r = derive.relative_humidity(d[("q", lev)], t, float(lev))
        if r is None:
            return None
        e = np.clip(r, 0.5, 100.0) / 100.0 * derive._es_ifs_pa(t) / 100.0
        return dewpoint_k(e)
    return None


def box_fields(F, cfg: dict):
    b = cfg["sounding"]["box"]
    return F.crop(b["lat_min"], b["lat_max"], b["lon_min"], b["lon_max"])


def build(cfg: dict, F) -> bytes | None:
    """The step's sounding file from the read fields F (grib.Fields), or None when the box has no data."""
    S = box_fields(F, cfg)
    names = layout(cfg)
    ny, nx = len(S.lat), len(S.lon)
    if ny < 2 or nx < 2:
        return None
    planes = np.full((len(names), ny, nx), NODATA, np.int16)
    got = 0
    for i, n in enumerate(names):
        f = _field(S, n, cfg)
        if f is None:
            continue
        v = np.asarray(f, np.float64) * SCALE[_kind(n)]
        ok = np.isfinite(v) & (np.abs(v) < 32000)
        planes[i][ok] = np.round(v[ok]).astype(np.int16)
        got += 1
    if not got:
        return None
    raw = planes.astype("<i2").view(np.uint8).reshape(-1, 2)
    shuffled = np.concatenate([raw[:, 1], raw[:, 0]])             # high bytes first, then low bytes
    return MAGIC + struct.pack("<HHH", len(names), ny, nx) + zlib.compress(shuffled.tobytes(), 9)


def decode(data: bytes) -> np.ndarray:
    """Inverse of build (tests): int16 planes [var, ny, nx]."""
    assert data[:4] == MAGIC
    nv, ny, nx = struct.unpack("<HHH", data[4:10])
    sh = np.frombuffer(zlib.decompress(data[10:]), np.uint8)
    n = nv * ny * nx
    out = np.empty((n, 2), np.uint8)
    out[:, 1], out[:, 0] = sh[:n], sh[n:]
    return out.reshape(-1).view("<i2").reshape(nv, ny, nx).astype(np.int16)


def meta(cfg: dict) -> dict:
    """The manifest block the app needs: box, grid, variable order, scales, levels."""
    s = cfg["sounding"]
    b = s["box"]
    return {"box": [b["lon_min"], b["lon_max"], b["lat_min"], b["lat_max"]], "step_deg": cfg["data"]["grid_deg"],
            "vars": layout(cfg), "scale": SCALE, "levels": s["levels"], "moist_levels": s["moist_levels"]}
