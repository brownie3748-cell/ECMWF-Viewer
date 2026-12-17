"""M11: can GFS be fetched region-cut from NOAA NOMADS (grib filter) from a GitHub runner?  Measurement only.

Reports: availability of the newest runs' steps, bytes / seconds of the app's field set cut to the app's read region vs the
same fields (global) from the AWS bucket by byte range, how many requests in a row NOMADS accepts, and the GRIB short names
and levels in a cut file (to map GFS onto the app's field names).
"""

from __future__ import annotations

import concurrent.futures as cf
import re
import time

import requests

from measure.common import DATA, guarded, md_table, now_utc, save

NOMADS = "https://nomads.ncep.noaa.gov/cgi-bin/filter_gfs_0p25.pl"
AWS = "https://noaa-gfs-bdp-pds.s3.amazonaws.com"
REGION = dict(subregion="", leftlon=90, rightlon=190, toplat=60, bottomlat=0)         # the app's read region
VARS = ["HGT", "TMP", "UGRD", "VGRD", "RH", "SPFH", "PRMSL", "DPT", "PRES", "APCP", "CSNOW"]
LEVS = ["1000_mb", "925_mb", "850_mb", "700_mb", "500_mb", "300_mb", "200_mb", "2_m_above_ground", "10_m_above_ground",
        "mean_sea_level", "surface"]
S = requests.Session()


def params(run, step, vars_=VARS, levs=LEVS, region=True):
    p = {"dir": f"/gfs.{run:%Y%m%d}/{run:%H}/atmos", "file": f"gfs.t{run:%H}z.pgrb2.0p25.f{step:03d}"}
    p.update({f"var_{v}": "on" for v in vars_})
    p.update({f"lev_{v}": "on" for v in levs})
    if region:
        p.update(REGION)
    return p


def get(url, p=None, tries=3):
    last = None
    for i in range(tries):
        t0 = time.monotonic()
        try:
            r = S.get(url, params=p, timeout=60)
            last = (r.status_code, len(r.content), time.monotonic() - t0, r.content if r.status_code == 200 else b"")
            if r.status_code == 200:
                return last + (i,)
        except Exception as e:  # noqa: BLE001
            last = (type(e).__name__, 0, time.monotonic() - t0, b"")
        time.sleep(3)
    return last + (tries,)


def runs():
    t = now_utc().replace(minute=0, second=0, microsecond=0)
    t = t.replace(hour=t.hour - t.hour % 6)
    return [t - __import__("datetime").timedelta(hours=6 * k) for k in range(0, 6)]


@guarded("m11", "M11 GFS from NOMADS (region cut)")
def main():
    md = ["## M11 GFS from NOMADS (region cut)", ""]
    data = {"status": "PASS"}
    # 1) which steps of the newest runs exist (tiny request: HGT 500 only)
    rows, avail = [], {}
    for run in runs():
        ok = []
        for step in (0, 24, 72, 144, 240, 384):
            r = get(NOMADS, params(run, step, ["HGT"], ["500_mb"]), tries=1)
            ok.append("ok" if r[0] == 200 else str(r[0]))
        avail[f"{run:%Y%m%d%H}"] = ok
        rows.append([f"{run:%Y%m%d%H}", f"{(now_utc() - run).total_seconds() / 3600:.1f} h"] + ok)
    md += ["Steps present on NOMADS (one tiny request each):", "", md_table(["run", "age", "f000", "f024", "f072", "f144", "f240", "f384"], rows)]
    data["avail"] = avail
    full = next((r for r in runs() if avail[f"{r:%Y%m%d%H}"][4] == "ok"), None)
    if full is None:
        data["status"] = "FAIL"
        md.append("No run with f240 found.")
        save("m11", data, "\n".join(md))
        return
    # 2) the app's field set, region cut, for 12 steps; and the same global from AWS for f024 (byte ranges)
    rows, tot, secs, fails = [], 0, 0.0, 0
    for step in range(0, 72, 6):
        r = get(NOMADS, params(full, step))
        rows.append([step, r[0], r[1], f"{r[2]:.1f}", r[4]])
        if r[0] == 200:
            tot += r[1]
            secs += r[2]
            if step == 24:
                (DATA / "gfs_region_f024.grb").write_bytes(r[3])
        else:
            fails += 1
    md += [f"Run {full:%Y%m%d%H}: app field set, region 0-60N 90-190E, one request per step:", "",
           md_table(["step", "HTTP", "bytes", "s", "retries"], rows),
           f"Mean {tot / max(1, 12 - fails) / 1e6:.1f} MB and {secs / max(1, 12 - fails):.1f} s per step ({fails} failed).", ""]
    data["region"] = {"mean_bytes": tot / max(1, 12 - fails), "mean_s": secs / max(1, 12 - fails), "fails": fails}
    idx = get(f"{AWS}/gfs.{full:%Y%m%d}/{full:%H}/atmos/gfs.t{full:%H}z.pgrb2.0p25.f024.idx")
    lines = idx[3].decode().splitlines()
    off = [int(x.split(":")[1]) for x in lines]
    want = re.compile(r":(HGT|TMP|UGRD|VGRD|RH|SPFH):(1000|925|850|700|500|300|200) mb:|:PRMSL:|:(TMP|DPT|RH):2 m above|:(UGRD|VGRD):10 m above|:PRES:surface|:APCP:surface|:CSNOW:surface")
    sel = [(off[i], off[i + 1] - 1) for i, l in enumerate(lines[:-1]) if want.search(l)]
    t0, got = time.monotonic(), 0
    for a, b in sel:
        r = S.get(f"{AWS}/gfs.{full:%Y%m%d}/{full:%H}/atmos/gfs.t{full:%H}z.pgrb2.0p25.f024", headers={"Range": f"bytes={a}-{b}"}, timeout=60)
        got += len(r.content)
    md += [f"Same fields, global, from AWS by byte range (f024): {len(sel)} messages, {got / 1e6:.1f} MB, {time.monotonic() - t0:.1f} s.", ""]
    data["aws_f024"] = {"messages": len(sel), "bytes": got}
    # 3) request rate: 60 small requests, 4 in parallel
    t0 = time.monotonic()
    with cf.ThreadPoolExecutor(4) as ex:
        res = list(ex.map(lambda k: get(NOMADS, params(full, 3 * (k % 40), ["TMP"], ["2_m_above_ground"]), tries=1)[0], range(60)))
    codes = {str(c): res.count(c) for c in set(res)}
    md += [f"60 small requests, 4 in parallel, {time.monotonic() - t0:.0f} s: {codes}", ""]
    data["burst"] = codes
    # 4) what is in a cut file
    p = DATA / "gfs_region_f024.grb"
    if p.exists():
        import eccodes
        seen = {}
        with open(p, "rb") as fh:
            while True:
                h = eccodes.codes_grib_new_from_file(fh)
                if h is None:
                    break
                k = (eccodes.codes_get(h, "shortName"), eccodes.codes_get(h, "typeOfLevel"), eccodes.codes_get(h, "level"))
                seen[k] = (eccodes.codes_get(h, "Ni"), eccodes.codes_get(h, "Nj"))
                eccodes.codes_release(h)
        names = sorted({k[0] for k in seen})
        md += [f"Messages: {len(seen)}; short names: {names}; grid {set(seen.values())}", "",
               "Levels per short name: " + "; ".join(f"{n}: {sorted(k[2] for k in seen if k[0] == n)}" for n in names), ""]
        data["names"] = names
    save("m11", data, "\n".join(md))


if __name__ == "__main__":
    main()
