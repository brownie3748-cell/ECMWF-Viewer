"""Read GRIB2 messages with eccodes into cropped numpy arrays."""

from __future__ import annotations

from dataclasses import dataclass, field

import eccodes
import numpy as np


@dataclass
class Fields:
    lat: np.ndarray            # ascending
    lon: np.ndarray            # ascending, 0..360 convention
    data: dict = field(default_factory=dict)   # (shortName, level) -> 2D float32 [lat, lon]
    meta: dict = field(default_factory=dict)   # (shortName, level) -> metadata dict

    def __getitem__(self, key):
        return self.data[key]

    def crop(self, lat_min, lat_max, lon_min, lon_max):
        iy = np.where((self.lat >= lat_min - 1e-6) & (self.lat <= lat_max + 1e-6))[0]
        ix = np.where((self.lon >= lon_min - 1e-6) & (self.lon <= lon_max + 1e-6))[0]
        sub = Fields(self.lat[iy], self.lon[ix])
        for k, v in self.data.items():
            sub.data[k] = v[np.ix_(iy, ix)]
        sub.meta = dict(self.meta)
        return sub


META_KEYS = ["shortName", "units", "typeOfLevel", "level", "stepRange", "stepType",
             "dataDate", "dataTime", "name", "packingType", "bitsPerValue"]


def read(path: str, region: dict | None = None) -> Fields:
    """Read every message of a regular lat/lon GRIB file.

    The global grid (lon -180..179.75 or 0..359.75) is rolled to 0..360 so that
    domains crossing 180E work; then the read region is cropped.
    A .npz written by render.kim (KIM fields already on a regular lat/lon grid) is read as well.
    """
    if str(path).endswith(".npz"):
        with np.load(path) as z:
            out = Fields(z["lat"], z["lon"])
            for k in z.files:
                if "|" in k:
                    n, lv = k.split("|")
                    out.data[(n, int(lv))] = z[k]
        return out.crop(region["lat_min"], region["lat_max"], region["lon_min"], region["lon_max"]) if region else out
    out = None
    grid_key, grid_plan = None, None
    with open(path, "rb") as fh:
        while True:
            h = eccodes.codes_grib_new_from_file(fh)
            if h is None:
                break
            try:
                ni = eccodes.codes_get(h, "Ni")
                nj = eccodes.codes_get(h, "Nj")
                lat0 = eccodes.codes_get(h, "latitudeOfFirstGridPointInDegrees")
                lat1 = eccodes.codes_get(h, "latitudeOfLastGridPointInDegrees")
                lon0 = eccodes.codes_get(h, "longitudeOfFirstGridPointInDegrees")
                dx = eccodes.codes_get(h, "iDirectionIncrementInDegrees")
                raw = eccodes.codes_get_values(h).reshape(nj, ni)
                meta = {k: eccodes.codes_get(h, k) for k in META_KEYS}
            finally:
                eccodes.codes_release(h)
            gk = (ni, nj, lat0, lat1, lon0, dx)
            if gk != grid_key:
                lat = np.linspace(lat0, lat1, nj)
                flip = bool(lat[0] > lat[-1])
                if flip:
                    lat = lat[::-1]
                lon_raw = (lon0 + dx * np.arange(ni)) % 360.0
                order = np.argsort(lon_raw)
                lon = np.append(lon_raw[order], 360.0)
                col_idx = np.append(order, order[0])
                if region:
                    iy = np.where((lat >= region["lat_min"] - 1e-6) & (lat <= region["lat_max"] + 1e-6))[0]
                    ix = np.where((lon >= region["lon_min"] - 1e-6) & (lon <= region["lon_max"] + 1e-6))[0]
                    row_sel = slice(int(iy[0]), int(iy[-1]) + 1) if iy.size else iy
                    lat, lon, col_idx = lat[iy], lon[ix], col_idx[ix]
                else:
                    row_sel = slice(None)
                grid_key, grid_plan = gk, (lat, lon, flip, row_sel, col_idx)
            lat, lon, flip, row_sel, col_idx = grid_plan
            view = raw[::-1] if flip else raw
            vals = view[row_sel][:, col_idx].astype(np.float32)
            if out is None:
                out = Fields(lat, lon)
            if meta["shortName"] == "tp" and meta["units"] == "kg m**-2":
                vals = vals / 1000.0         # AIFS: kg m-2 (= mm) -> m, the IFS unit used downstream
                meta["units"] = "m"
            # single-level fields (msl, 2t at 2 m, 10u at 10 m ...) are keyed with level 0, like KIM fields
            lev = int(meta["level"]) if meta["typeOfLevel"] == "isobaricInhPa" else 0
            key = (meta["shortName"], lev)
            out.data[key] = vals
            out.meta[key] = meta
    if out is None:
        raise ValueError(f"no GRIB messages in {path}")
    return out
