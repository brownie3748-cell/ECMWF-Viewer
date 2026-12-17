"""Radiosonde observations (고층관측) for the app's skew-T comparison (owner 2026-12-17).

Source: KMA API Hub, measured 2026-12-17 from a GitHub runner (measure.yml M8):
  upp_temp.php?tm=YYYYMMDDHHMM&stn=<id>&pa=0&help=1   text rows `YYMMDDHHMI STN PA GH TA TD WD WS FLAG`, UTC, one row per
                                                       level (mandatory, significant temperature, significant wind), -999 = missing
  stn_inf.php?inf=UPP&stn=0&tm=...&help=0              station list (EUC-KR): id, lon, lat, sp, height, adm, name, English name
Stored in the bucket (config [sonde]): sonde/index.json {stations: {id: {...}}, obs: {id: [tm, ...]}} and one small file
per sonde, sonde/<id>/<tm>.json = {"stn", "tm", "p", "gh", "t", "td", "wd", "ws"} (parallel arrays, null = missing, p high -> low).
Only stations that actually answered with data are kept; the last `keep_days` days stay.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import re
import time

import requests

log = logging.getLogger(__name__)
MISSING = -900.0                 # the API uses -999
_ROW = re.compile(r"^\d{12}\s+\d+\s+")
_STN = re.compile(r"^(\d+)\s+([\d.]+)\s+([\d.]+)\s+(\d+)\s+(-?[\d.]+)\s+(\d+)\s+(.*)$")


def parse_stations(raw: bytes) -> dict[str, dict]:
    """{id: {"ko", "en", "lat", "lon"}} from stn_inf.php?inf=UPP (EUC-KR text); entries without a position are dropped."""
    out = {}
    for line in raw.decode("euc-kr", errors="replace").splitlines():
        m = _STN.match(line.strip())
        if not m:
            continue
        lon, lat = float(m.group(2)), float(m.group(3))
        if lon == 0.0 and lat == 0.0:
            continue
        names = re.split(r"\s{2,}", m.group(7).strip())
        out[m.group(1)] = {"ko": names[0], "en": names[1] if len(names) > 1 else "", "lat": lat, "lon": lon}
    return out


def parse_levels(raw: bytes) -> dict | None:
    """The sonde of one station and time as parallel arrays (p high -> low), or None without data rows."""
    levels: dict[float, dict] = {}
    stn = tm = None
    for line in raw.decode("ascii", errors="replace").splitlines():
        if not _ROW.match(line):
            continue
        f = line.split()
        if len(f) < 8:
            continue
        stn, tm = f[1], f[0][:10]
        p = float(f[2])
        vals = [None if float(x) <= MISSING else float(x) for x in f[3:8]]          # GH TA TD WD WS
        if all(v is None for v in vals):
            continue
        cur = levels.setdefault(p, {})
        for k, v in zip(("gh", "t", "td", "wd", "ws"), vals):
            if v is not None:
                cur[k] = v
    if not levels or stn is None:
        return None
    ps = sorted(levels, reverse=True)
    out = {"stn": stn, "tm": tm, "p": ps}
    for k in ("gh", "t", "td", "wd", "ws"):
        out[k] = [levels[p].get(k) for p in ps]
    return out


def cycles(now: dt.datetime, c: dict) -> list[dt.datetime]:
    """Synoptic times (UTC, newest first) at least min_age_min old, back lookback_h."""
    last = now - dt.timedelta(minutes=c["min_age_min"])
    t = last.replace(minute=0, second=0, microsecond=0)
    t -= dt.timedelta(hours=t.hour % 6 if t.hour % 6 else 0)
    out = []
    while (now - t).total_seconds() <= c["lookback_h"] * 3600:
        if t.hour in c["cycles"] and t <= last:
            out.append(t)
        t -= dt.timedelta(hours=6)
    return out


class Hub:
    def __init__(self, c: dict):
        self.c = c
        self.key = os.environ.get("KMA_APIHUB_KEY", "")
        self.s = requests.Session()
        self.calls = 0

    def get(self, url: str, params: dict) -> bytes | None:
        for i in range(self.c["retries"]):
            try:
                self.calls += 1
                r = self.s.get(url, params=dict(params, authKey=self.key), timeout=self.c["timeout_s"])
                if r.status_code == 200:
                    return r.content
            except Exception as e:  # noqa: BLE001
                log.warning("sonde request failed: %s", type(e).__name__)
            time.sleep(2 * (i + 1))
        return None


def run(cfg: dict, st, now: dt.datetime | None = None, hub=None) -> list[str]:
    c = cfg["sonde"]
    now = now or dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    hub = hub or Hub(c)
    ikey = c["prefix"] + "index.json"
    idx = st.get_json(ikey) or {}
    stations = idx.get("stations", {})
    obs = {k: list(v) for k, v in idx.get("obs", {}).items()}
    none = {k: list(v) for k, v in idx.get("none", {}).items()}
    t0 = time.monotonic()
    cyc = cycles(now, c)
    lines, new, calls0 = [], 0, hub.calls
    if not cyc:
        return ["- sonde: no cycle to look at"]
    # station list, and which stations answer with data (rediscovery every rediscover_h)
    probed = idx.get("probed", "")
    stale = (not probed) or (now - dt.datetime.strptime(probed, "%Y%m%d%H")).total_seconds() > c["rediscover_h"] * 3600
    if not stations or stale:
        raw = hub.get(c["list_url"], {"inf": "UPP", "stn": 0, "tm": f"{cyc[0]:%Y%m%d%H%M}", "help": 0})
        got = parse_stations(raw) if raw else {}
        if got:
            stations = {k: dict(stations.get(k, {}), **v) for k, v in got.items()}
    probing_all = bool(stale or not obs)
    candidates = list(stations) if probing_all else list(obs)
    if probing_all:
        cyc = cyc[:4]                                   # a day back is enough to see who has a sonde
    changed = False
    budget = c["max_calls"]
    store_new = []
    for t in cyc:
        tm = f"{t:%Y%m%d%H}"
        young = (now - t).total_seconds() < c["retry_recent_h"] * 3600
        for stn in candidates:
            if tm in obs.get(stn, []) or (not young and not probing_all and tm in none.get(stn, [])):
                continue
            if hub.calls - calls0 >= budget:
                lines.append(f"- sonde: call limit ({budget}) reached")
                break
            raw = hub.get(c["data_url"], {"tm": f"{tm}00", "stn": stn, "pa": 0, "help": 1})
            if raw is None:
                continue
            s = parse_levels(raw)
            if not s:
                if not young and tm not in none.setdefault(stn, []):
                    none[stn].append(tm)
                    changed = True
                continue
            key = f"{c['prefix']}{stn}/{tm}.json"
            st.check_budget(2)
            st.put_bytes(key, json.dumps(s, separators=(",", ":")).encode(), "public, max-age=86400")
            obs.setdefault(stn, []).append(tm)
            store_new.append(key)
            new += 1
            changed = True
    # prune the old ones
    cut = f"{now - dt.timedelta(days=c['keep_days']):%Y%m%d%H}"
    gone = []
    for stn in list(obs):
        for tm in [x for x in obs[stn] if x < cut]:
            obs[stn].remove(tm)
            gone.append(f"{c['prefix']}{stn}/{tm}.json")
        if not obs[stn]:
            del obs[stn]
    for stn in list(none):
        none[stn] = [x for x in none[stn] if x >= cut]
    if gone:
        st.delete_keys(gone, {})
        changed = True
    if probing_all and stations:
        probed = f"{now:%Y%m%d%H}"
        changed = True
    if changed or new:
        doc = {"schema": 1, "generated_utc": f"{dt.datetime.now(dt.timezone.utc):%Y-%m-%dT%H:%M:%SZ}",
               "probed": probed, "stations": {k: v for k, v in stations.items() if k in obs or k in idx.get("obs", {})},
               "obs": {k: sorted(v, reverse=True) for k, v in sorted(obs.items())}, "none": none}
        st.put_bytes(ikey, json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode(), "no-cache, max-age=0")
    lines.insert(0, f"- sonde: {new} new, {len(gone)} pruned, {len(obs)} stations with data, {hub.calls - calls0} calls, "
                    f"{time.monotonic() - t0:.0f} s (measured)")
    return lines
