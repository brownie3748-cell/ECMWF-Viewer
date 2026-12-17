"""Radiosonde observations (고층관측) for the app's skew-T comparison (owner 2026-12-17).

Source: KMA API Hub, measured 2026-12-17 from a GitHub runner (measure.yml M8):
  upp_temp.php?tm=YYYYMMDDHHMM&stn=0&pa=0&help=1       text rows `YYYYMMDDHHMI STN PA GH TA TD WD WS FLAG`, UTC, one row per level
                                                       (mandatory, significant temperature, significant wind), -999 = missing;
                                                       stn=0 returns every station in ONE call (61 KB at 00Z, 0.6 KB = header only at
                                                       06Z when nobody launched), so one call per synoptic time is enough
  stn_inf.php?inf=UPP&stn=0&tm=...&help=0              station list (EUC-KR): id, lon, lat, sp, height, adm, name, English name
Stored in the bucket (config [sonde]): sonde/index.json {stations: {id: {...}}, obs: {id: [tm, ...]}} and one small file
per sonde, sonde/<id>/<tm>.json = {"stn", "tm", "p", "gh", "t", "td", "wd", "ws"} (parallel arrays, null = missing, p high -> low).
Only stations that actually answered with data are kept; the last `keep_days` days stay.
API Hub calls (owner 2026-12-17: keep them few): one call per synoptic time, repeated every run only while the time is still
incomplete (fewer stations than the same hour on earlier days, or the last answer still brought a new station) and younger than `poll_h`; a time nobody launches at (06 / 18Z)
is asked `empty_tries` times; the station list is fetched once a week or when an unknown station shows up.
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


def _levels(rows: list[list[str]]) -> dict | None:
    """The sonde of one station as parallel arrays (p high -> low) from its split data rows."""
    levels: dict[float, dict] = {}
    stn = tm = None
    for f in rows:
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


def parse_all(raw: bytes) -> dict[str, dict]:
    """{station: sonde} from one upp_temp response (any number of stations; none for a header-only answer)."""
    by: dict[str, list[list[str]]] = {}
    for line in raw.decode("ascii", errors="replace").splitlines():
        if not _ROW.match(line):
            continue
        f = line.split()
        if len(f) >= 8:
            by.setdefault(f[1], []).append(f)
    out = {}
    for stn, rows in by.items():
        s = _levels(rows)
        if s:
            out[stn] = s
    return out


def parse_levels(raw: bytes) -> dict | None:
    """The first station's sonde of a response, or None without data rows."""
    got = parse_all(raw)
    return next(iter(got.values())) if got else None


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


def _expected(rec: dict, hh: str, tm: str) -> int:
    """How many stations launched at this UTC hour on the last two earlier days (what a complete time looks like)."""
    prev = sorted((k for k in rec if k[8:10] == hh and k < tm), reverse=True)[:2]
    return max((rec[k].get("got", 0) for k in prev), default=0)


def _settled(c: dict, rec: dict | None, age_h: float, expected: int) -> bool:
    """True when asking again would not bring anything new (the time is complete, hopeless or too old)."""
    if rec is None:
        return False
    if rec.get("done") or age_h >= c["poll_h"]:
        return True
    if rec["got"] > 0:
        # complete, the last answer brought nothing new, and that answer came late enough for the slow stations
        return rec["got"] >= expected and rec.get("added", 0) == 0 and rec.get("at", 0) >= c["settle_h"]
    return expected == 0 and rec["tries"] >= c["empty_tries"]


def run(cfg: dict, st, now: dt.datetime | None = None, hub=None) -> list[str]:
    c = cfg["sonde"]
    now = now or dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    hub = hub or Hub(c)
    ikey = c["prefix"] + "index.json"
    idx = st.get_json(ikey) or {}
    stations = idx.get("stations", {})
    obs = {k: list(v) for k, v in idx.get("obs", {}).items()}
    rec = {k: dict(v) for k, v in idx.get("cyc", {}).items()}
    list_at = idx.get("list_at", "")
    t0, calls0 = time.monotonic(), hub.calls
    new, changed, lines = 0, False, []
    for t in cycles(now, c):                                   # newest first
        tm = f"{t:%Y%m%d%H}"
        age_h = (now - t).total_seconds() / 3600
        exp = _expected(rec, tm[8:10], tm)
        if _settled(c, rec.get(tm), age_h, exp):
            if tm in rec and not rec[tm].get("done"):
                rec[tm]["done"], changed = True, True
            continue
        if hub.calls - calls0 >= c["max_calls"]:
            lines.append(f"- sonde: call limit ({c['max_calls']}) reached")
            break
        raw = hub.get(c["data_url"], {"tm": f"{tm}00", "stn": 0, "pa": 0, "help": 1})
        if raw is None:
            continue                                           # network trouble: not a try, the next run asks again
        r = rec.setdefault(tm, {"got": 0, "tries": 0})
        r["tries"] += 1
        r["at"] = round(age_h, 2)
        r["added"] = 0
        for stn, s in parse_all(raw).items():
            if tm in obs.get(stn, []):
                continue
            st.check_budget(2)
            st.put_bytes(f"{c['prefix']}{stn}/{tm}.json", json.dumps(s, separators=(",", ":")).encode(), "public, max-age=86400")
            obs.setdefault(stn, []).append(tm)
            new += 1
            r["added"] += 1
        r["got"] = sum(1 for v in obs.values() if tm in v)
        r["done"] = _settled(c, r, age_h, exp)
        changed = True
    # the station list: once a week, or when a station without a name shows up (one call)
    stale = not list_at or (now - dt.datetime.strptime(list_at, "%Y%m%d%H")).total_seconds() > c["rediscover_h"] * 3600
    if obs and (stale or any(k not in stations for k in obs)) and hub.calls - calls0 < c["max_calls"]:
        raw = hub.get(c["list_url"], {"inf": "UPP", "stn": 0, "tm": f"{now:%Y%m%d%H%M}", "help": 0})
        got = parse_stations(raw) if raw else {}
        if got:
            stations = {k: dict(stations.get(k, {}), **v) for k, v in got.items()}
            list_at, changed = f"{now:%Y%m%d%H}", True
    # prune the old ones
    cut = f"{now - dt.timedelta(days=c['keep_days']):%Y%m%d%H}"
    gone = []
    for stn in list(obs):
        for tm in [x for x in obs[stn] if x < cut]:
            obs[stn].remove(tm)
            gone.append(f"{c['prefix']}{stn}/{tm}.json")
        if not obs[stn]:
            del obs[stn]
    for tm in [k for k in rec if k < cut]:
        del rec[tm]
    if gone:
        st.delete_keys(gone, {})
        changed = True
    if changed:
        doc = {"schema": 1, "generated_utc": f"{dt.datetime.now(dt.timezone.utc):%Y-%m-%dT%H:%M:%SZ}", "list_at": list_at,
               "stations": {k: v for k, v in stations.items() if k in obs},
               "obs": {k: sorted(v, reverse=True) for k, v in sorted(obs.items())}, "cyc": rec}
        st.put_bytes(ikey, json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode(), "no-cache, max-age=0")
    lines.insert(0, f"- sonde: {new} new, {len(gone)} pruned, {len(obs)} stations with data, {hub.calls - calls0} API Hub calls, "
                    f"{time.monotonic() - t0:.0f} s (measured)")
    return lines
