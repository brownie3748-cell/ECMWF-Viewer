"""M8: KMA API Hub (KIM regional model) reachability and file format, measured from a GitHub runner.

Measurement only: nothing is rendered or published. The API key comes from the KMA_APIHUB_KEY secret and is
never printed (it is masked in the log and replaced by *** in every reported URL).

Inputs (environment):
  KMA_APIHUB_KEY   API Hub auth key (GitHub secret)
  M8_URLS          one or more API Hub request URLs, separated by spaces or newlines, copied from the
                   API Hub "API 활용" page WITHOUT the key; the script appends authKey=<key>.
"""

from __future__ import annotations

import os
import pathlib
import re
import time

import requests

from measure.common import DATA, guarded, md_table, save

TIMEOUT = 60
MAX_BYTES = 400_000_000
ATTEMPTS = 5            # connections from abroad are often reset; every attempt is counted in the report
HUB = "https://apihub.kma.go.kr/"
# Default requests when M8_URLS is empty: KIM global (KIMG) and regional (KIMR); yesterday 00 UTC, GRIB2, from the "KIM 경량화 다운로드" API
# (apihub.kma.go.kr/apiList.do?seqApi=9, section 1.1). Variable names follow the API's own examples and the
# "KIM 표준화 데이터 변수목록": global hgt/T/u/v/q/rh, psl/ps/prec_acc; regional GPH/T/U/V/RH/QVAPOR,
# MSLP/PSFC/RAIN. Global requests are cut to 100-180E, 10-55N (covers the IFS chart domains).
_DL = "https://apihub.kma.go.kr/api/typ06/url/nwp_nc_vars_down.php?tmfc={tmfc}&dataType=GB2"
_BOX = "&lon1=100&lat1=10&lon2=180&lat2=55"
DEFAULTS = [
    _DL + "&group=KIMG&hf=24&data=P&vars=hgt&lvl_lst=500" + _BOX,             # one field: size, grid
    _DL + "&group=KIMG&hf=24&data=P&vars=hgt,T,u,v&lvl_lst=850" + _BOX,       # several variables at once?
    _DL + "&group=KIMG&hf=24&data=P&vars=T&lvl_lst=925,850,700,500" + _BOX,   # several levels at once?
    _DL + "&group=KIMG&hf=24&data=U&vars=psl" + _BOX,
    _DL + "&group=KIMG&hf=24&data=U&vars=prec_acc" + _BOX,
    _DL + "&group=KIMG&hf=240&data=P&vars=hgt&lvl_lst=500" + _BOX,            # is +240 h available?
    _DL + "&group=KIMR&hf=24&data=P&vars=GPH&lvl_lst=500",                    # whole regional domain: grid, 3 or 12 km?
    _DL + "&group=KIMR&hf=24&data=P&vars=GPH,T,U,V&lvl_lst=850",              # several variables at once?
    _DL + "&group=KIMR&hf=24&data=P&vars=T&lvl_lst=925,850,700,500",          # several levels at once?
    _DL + "&group=KIMR&hf=24&data=U&vars=MSLP",
    _DL + "&group=KIMR&hf=24&data=U&vars=RAIN",
    _DL + "&group=KIMR&hf=87&data=U&vars=MSLP",                               # is +87 h available?
]


def _mask(s: str, key: str) -> str:
    return s.replace(key, "***") if key else s


def _with_key(url: str, key: str) -> str:
    url = re.sub(r"([?&])authKey=[^&]*", r"\1", url).rstrip("&?")
    return url + ("&" if "?" in url else "?") + "authKey=" + key


def _kind(head: bytes) -> str:
    if head.startswith(b"GRIB"):
        return "GRIB"
    if head.startswith(b"\x89HDF"):
        return "NetCDF4/HDF5"
    if head.startswith(b"CDF"):
        return "NetCDF3"
    if head.startswith(b"\x1f\x8b"):
        return "gzip"
    if head.startswith(b"PK"):
        return "zip"
    if head.lstrip()[:1] in (b"{", b"["):
        return "JSON"
    if head.lstrip()[:1] == b"<":
        return "XML/HTML"
    return "other"


def _grib_summary(path: pathlib.Path) -> tuple[list[list], dict]:
    import eccodes

    rows, grid = [], {}
    keys = ["shortName", "name", "typeOfLevel", "level", "stepRange", "units", "dataDate", "dataTime"]
    gkeys = ["gridType", "Nx", "Ny", "Ni", "Nj", "DxInMetres", "DyInMetres", "latitudeOfFirstGridPointInDegrees",
             "longitudeOfFirstGridPointInDegrees", "LoVInDegrees", "Latin1InDegrees", "Latin2InDegrees",
             "iDirectionIncrementInDegrees", "jDirectionIncrementInDegrees", "packingType", "bitsPerValue"]
    with open(path, "rb") as fh:
        while True:
            h = eccodes.codes_grib_new_from_file(fh)
            if h is None:
                break
            try:
                row = []
                for k in keys:
                    try:
                        row.append(eccodes.codes_get(h, k))
                    except Exception:  # noqa: BLE001
                        row.append(None)
                rows.append(row)
                if not grid:
                    for k in gkeys:
                        try:
                            grid[k] = eccodes.codes_get(h, k)
                        except Exception:  # noqa: BLE001
                            pass
            finally:
                eccodes.codes_release(h)
    return rows, grid


def _get_retry(url: str, rec: dict):
    last = None
    for attempt in range(1, ATTEMPTS + 1):
        try:
            return requests.get(url, timeout=TIMEOUT, stream=True)
        except Exception as e:  # noqa: BLE001
            last = e
            rec["failed_attempts"].append(f"get {attempt}: {type(e).__name__}")
            time.sleep(5)
    raise last


@guarded("m8", "M8 KMA API Hub (KIM)")
def main():
    key = os.environ.get("KMA_APIHUB_KEY", "")
    if key:
        print(f"::add-mask::{key}")
    urls = [u for u in re.split(r"\s+", os.environ.get("M8_URLS", "").strip()) if u]
    if not urls:
        import datetime as dt
        tmfc = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=1)).strftime("%Y%m%d00")
        urls = [u.format(tmfc=tmfc) for u in DEFAULTS]
    md = ["## M8 KMA API Hub (KIM global / regional) - measurement only", ""]
    data = {"key_present": bool(key), "requests": []}

    # 1) reachability of the hub itself from the runner (GitHub-hosted, outside Korea): 10 tries
    tries = []
    for _ in range(10):
        t0 = time.monotonic()
        try:
            r = requests.get(HUB, timeout=TIMEOUT)
            tries.append(f"{r.status_code} {time.monotonic() - t0:.1f}s")
        except Exception as e:  # noqa: BLE001
            tries.append(f"{type(e).__name__} {time.monotonic() - t0:.1f}s")
        time.sleep(2)
    hub = {"ok": sum(t.startswith("200") for t in tries), "of": len(tries), "tries": tries}
    data["hub"] = hub
    md += [f"Hub {HUB} from the runner: `{hub}`", f"API key secret present: {bool(key)}", ""]
    md.append(f"Requests: {'input m8_urls' if os.environ.get('M8_URLS', '').strip() else 'built-in KIM global/regional set'}")
    rows = []
    for i, u in enumerate(urls):
        full = _with_key(u, key) if key else u
        rec = {"url": _mask(full, key), "failed_attempts": []}
        for attempt in range(1, ATTEMPTS + 1):
            t0 = time.monotonic()
            try:
                requests.head(HUB, timeout=TIMEOUT)          # cheap probe; the real request follows
                break
            except Exception as e:  # noqa: BLE001
                rec["failed_attempts"].append(f"probe {attempt}: {type(e).__name__}")
                time.sleep(5)
        t0 = time.monotonic()
        try:
            with _get_retry(full, rec) as r:
                rec["status"] = r.status_code
                rec["content_type"] = r.headers.get("Content-Type")
                rec["content_disposition"] = r.headers.get("Content-Disposition")
                out = DATA / f"m8_{i}.bin"
                n = 0
                with open(out, "wb") as fh:
                    for chunk in r.iter_content(1 << 20):
                        fh.write(chunk)
                        n += len(chunk)
                        if n > MAX_BYTES:
                            rec["truncated"] = True
                            break
            rec["seconds"] = round(time.monotonic() - t0, 2)
            rec["bytes"] = n
            rec["mb_per_s"] = round(n / 1e6 / max(rec["seconds"], 1e-3), 2)
            head = out.read_bytes()[:2048]
            rec["kind"] = _kind(head)
            if rec["kind"] in ("JSON", "XML/HTML", "other"):
                rec["head_text"] = _mask(out.read_bytes()[:6000].decode("utf-8", "replace"), key)   # text APIs: room for help=1 variable lists
            if rec["kind"] == "JSON":                    # KIML grids: value statistics (max, share above 0)
                try:
                    import json as _json
                    it = _json.loads(out.read_bytes())["response"]["body"]["items"]["item"][0]
                    v = [float(x) for x in it["value"].split(",")]
                    rec["value_stats"] = {"n": len(v), "min": min(v), "max": max(v), "gt0": sum(x > 0 for x in v),
                                          "median": sorted(v)[len(v) // 2], "unit": it.get("unit"),
                                          "baseTime": it.get("baseTime"), "fcstTime": it.get("fcstTime")}
                    try:                                  # Cheongju cell (KMA Lambert grid, as render.kimgraph)
                        import numpy as _np
                        from render import config as _c, ens as _e, kimgraph as _k
                        g = {"a": _np.array(v).reshape(int(it["ydim"]), int(it["xdim"])), "x0": float(it["x0"]),
                             "y0": float(it["y0"]), "grid": float(it.get("gridKm", 1.0))}
                        rec["value_stats"]["cities"] = {q["id"]: _k.kiml_at(g, q["lat"], q["lon"])
                                                        for q in _e.graph_points(_c.load())}
                    except Exception as e:  # noqa: BLE001
                        rec["value_stats"]["cheongju"] = repr(e)
                except Exception as e:  # noqa: BLE001
                    rec["value_stats"] = repr(e)
            if rec["kind"] == "GRIB":
                msgs, grid = _grib_summary(out)
                rec["messages"] = len(msgs)
                rec["grid"] = grid
                rec["fields"] = msgs[:60]
            out.unlink(missing_ok=True)
        except Exception as e:  # noqa: BLE001
            rec["error"] = repr(e)
            rec["seconds"] = round(time.monotonic() - t0, 2)
        data["requests"].append(rec)
        rows.append([i, rec.get("status"), rec.get("kind"), rec.get("bytes"), rec.get("seconds"), rec.get("mb_per_s"),
                     rec.get("messages"), len(rec["failed_attempts"]), rec["url"][:140]])
    if rows:
        md += [md_table(["#", "HTTP", "kind", "bytes", "s", "MB/s", "GRIB msgs", "failed tries", "url (key masked)"], rows)]
    for i, rec in enumerate(data["requests"]):
        if rec.get("grid"):
            md += [f"### Request {i}: grid", "```", "\n".join(f"{k} = {v}" for k, v in rec["grid"].items()), "```"]
            md += [md_table(["shortName", "name", "typeOfLevel", "level", "step", "units", "date", "time"],
                            rec["fields"][:40])]
        if rec.get("head_text"):
            md += [f"### Request {i}: first bytes", "```", rec["head_text"], "```"]
        if rec.get("value_stats"):
            md.append(f"Request {i} value stats: `{rec['value_stats']}`")
        if rec.get("content_disposition"):
            md.append(f"Request {i} Content-Disposition: `{rec['content_disposition']}`")
    save("m8", data, "\n".join(md) + "\n")


if __name__ == "__main__":
    main()
