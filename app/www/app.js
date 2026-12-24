/* ECMWF 뷰어: static chart viewer for the manifest (schema 2) stored in Cloudflare R2.
 * Runs both in a browser (GitHub Pages <site>/app/) and inside the Capacitor Android app.
 */
"use strict";

// Chart images and index.json live in Cloudflare R2 (public bucket URL); `?data=<url>` overrides it.
const DATA_BASE = "https://pub-07aea3ace26c452cbe6112df32e49088.r2.dev/";
const SCHEMA = 2;
const PREFETCH_PARALLEL = 4;      // background downloads at a time
const WEEKDAY = ["일", "월", "화", "수", "목", "금", "토"];

// Chart chips (top, horizontally scrollable): 500 hPa first, then the other levels from the surface up.
// Charts not listed are appended in manifest order.
const CHIPS = [
  ["gz500", "500"], ["gz500_wide", "500 광역"],
  ["msl", "지상·강수"], ["snow", "강설"], ["t2m", "지상 기온"],
  ["gz925", "925"], ["mfc925", "925 수분속"], ["ept925", "925 상당온위"],
  ["gz850", "850"], ["mfc850", "850 수분속"], ["ept850", "850 상당온위"],
  ["gz700", "700"], ["rh700", "700 습도"], ["ept700", "700 상당온위"],
  ["gz300", "300"], ["gz200", "200"],
  // Ensemble meteograms (lower model row): only these chips show while an ensemble model is open.
  ["plume_seoul", "서울"], ["plume_cheongju", "청주"], ["plume_daejeon", "대전"], ["plume_gangneung", "강릉"], ["plume_daegu", "대구"], ["plume_jeonju", "전주"], ["plume_gwangju", "광주"], ["plume_busan", "부산"], ["plume_jeju", "제주"],
  ["rain_seoul", "서울"], ["rain_cheongju", "청주"], ["rain_daejeon", "대전"], ["rain_gangneung", "강릉"], ["rain_daegu", "대구"], ["rain_jeonju", "전주"], ["rain_gwangju", "광주"], ["rain_busan", "부산"], ["rain_jeju", "제주"],
];
// 강수 비교 (owner 2026-11-28): accumulation window chips of the radar / model / forecast comparison.
const CMP_CHIPS = [["cmp1", "1시간"], ["cmp3", "3시간"]];
// 편차 tab (anomaly maps a_*): the map chips are split into two tabs, 차트 and 편차.
const ANOM_CHIPS = [
  ["a_t2m", "지상 기온"], ["a_gz500", "500 고도"],
  ["a_t925", "925 기온"], ["a_t850", "850 기온"], ["a_t700", "700 기온"],
  ["a_ept925", "925 상당온위"], ["a_ept850", "850 상당온위"], ["a_ept700", "700 상당온위"],
];
const isAnom = (id) => (id || "").startsWith("a_");
// Chips of one level form one long button: the level on the left, its elements as segments (owner 2026-11-27).
// [group label, [[chart id, segment label], ...]]; charts in no group stay single chips (cities).
const CHIP_GROUPS = [
  ["500", [["gz500", "고도"], ["gz500_wide", "광역"]]],
  ["지상", [["msl", "강수"], ["snow", "강설"], ["t2m", "기온"]]],
  ["925", [["gz925", "고도"], ["mfc925", "수분속"], ["ept925", "상당온위"]]],
  ["850", [["gz850", "고도"], ["mfc850", "수분속"], ["ept850", "상당온위"]]],
  ["700", [["gz700", "고도"], ["rh700", "습도"], ["ept700", "상당온위"]]],
  ["상층", [["gz300", "300"], ["gz200", "200"]]],
  ["지상", [["a_t2m", "기온"]]],
  ["500", [["a_gz500", "고도"]]],
  ["925", [["a_t925", "기온"], ["a_ept925", "상당온위"]]],
  ["850", [["a_t850", "기온"], ["a_ept850", "상당온위"]]],
  ["700", [["a_t700", "기온"], ["a_ept700", "상당온위"]]],
  ["누적", CMP_CHIPS],
];
// Ensemble meteogram groups: each ENS model button is split into these halves (chart id = <group>_<city>).
const ENS_GROUPS = [["plume", "기온"], ["rain", "강수"]];
const ensGroup = (id) => (id || "").split("_")[0];
const ensCity = (id) => (id || "").split("_").slice(1).join("_");
const LABELS = Object.fromEntries(CHIPS.concat(ANOM_CHIPS, CMP_CHIPS));
// 기온 비교 chips: tc_<city>, named and ordered like the meteogram cities

const $ = (id) => document.getElementById(id);

function dataBase() {
  const q = new URLSearchParams(location.search).get("data");
  if (q) return new URL(q, location.href).href;
  return DATA_BASE;
}

const state = {
  snd: null,                 // the sounding window (see sndOpen)
  base: dataBase(),
  m: null,            // manifest
  model: localStorage.getItem("model") || "",
  runIdx: 0,
  chart: localStorage.getItem("chart") || "gz500",
  step: 0,
  wpsh: localStorage.getItem("wpsh") !== "0",
  timer: null,
  cmp: { frames: [], idx: 0, timer: null },
  views: {},
  cmpRun: {},         // 강수 비교 source -> run last shown
  cmpChart: {},       // 강수 비교 source -> 누적 window (cmp1 / cmp3) last shown          // main tab -> {model, run, valid, chart} of its last view
};

// ------------------------------------------------------------------ theme
function applyTheme() {
  const saved = localStorage.getItem("theme");
  const dark = saved ? saved === "dark" : window.matchMedia("(prefers-color-scheme: dark)").matches;
  document.documentElement.dataset.theme = dark ? "dark" : "light";
  $("theme").textContent = dark ? "☀" : "🌙";
  $("theme").setAttribute("aria-label", dark ? "밝은 테마로" : "어두운 테마로");
  document.querySelector('meta[name="theme-color"]').content = dark ? "#121417" : "#0f8f80";
}
function toggleTheme() {
  const dark = document.documentElement.dataset.theme === "dark";
  localStorage.setItem("theme", dark ? "light" : "dark");
  applyTheme();
}

// ------------------------------------------------------------------ time helpers
function parseRun(s) {
  return new Date(Date.UTC(+s.slice(0, 4), +s.slice(4, 6) - 1, +s.slice(6, 8), +s.slice(8, 10)));
}
function addH(d, h) { return new Date(d.getTime() + h * 3600e3); }
// A run's step unit: hours, except the radar "run" (강수 비교), whose steps are 10-minute marks (r.unitMs).
const stepMs = (r) => (r && r.unitMs) || 3600e3;
function kstTmDate(tm) {                 // "YYYYMMDDHHMM" (KST) -> Date
  return new Date(Date.UTC(+tm.slice(0, 4), +tm.slice(4, 6) - 1, +tm.slice(6, 8), +tm.slice(8, 10) - 9, +tm.slice(10, 12)));
}
function nearestHour(d) {                // the model hour nearest a time (04:20 -> 04:00, 05:20 -> 05:00; :30 -> the later hour)
  return new Date(Math.floor((d.getTime() + 1800e3) / 3600e3) * 3600e3);
}
function kstParts(d) {
  const k = addH(d, state.m ? state.m.kst_offset_h : 9);
  return { mo: k.getUTCMonth() + 1, d: k.getUTCDate(), h: k.getUTCHours(), wd: WEEKDAY[k.getUTCDay()] };
}
function fmtKst(d) { const p = kstParts(d), m = d.getUTCMinutes(); return `${p.mo}/${p.d}(${p.wd}) ${p.h}시${m ? ` ${m}분` : ""}`; }   // radar frames end on 10-minute marks
function fmtUtc(d) {
  return `${d.getUTCMonth() + 1}/${d.getUTCDate()} ${String(d.getUTCHours()).padStart(2, "0")}UTC`;
}
// Run name in the top bar: UTC date and cycle, e.g. "11/15 18Z" (the newest run is shown in lemon colour).
function runShort(s) {
  const d = parseRun(s);
  return `${d.getUTCMonth() + 1}/${d.getUTCDate()} ${String(d.getUTCHours()).padStart(2, "0")}Z`;
}
function runLabel(s) {
  const d = parseRun(s);
  return `${fmtKst(d)} 발표 (${String(d.getUTCHours()).padStart(2, "0")}UTC 런)`;
}

// 차트 tab: 초단기 elements <-> map charts (owner 2026-11-30: switching keeps the valid time and the nearest element).
const DFS_TO_MAP = { dfs_tmp: "t2m", dfs_pty: "msl", dfs_sky: "msl", dfs_pcp: "msl", dfs_reh: "t2m", dfs_wsd: "msl" };
const MAP_TO_DFS = { t2m: "dfs_tmp", a_t2m: "dfs_tmp", msl: "dfs_pcp" };
// Model buttons in this order (owner 2026-12-19); models not listed follow in manifest order.
const MODEL_ORDER = ["aifs", "ifs", "gfs", "kimr", "dfs"];

// ------------------------------------------------------------------ manifest helpers
const M = () => state.m.models.find((x) => x.id === state.model) || state.m.models[0];
const chartIn = (mod, id) => mod.charts.find((c) => c.id === id && !c.overlay_of);
const chartDef = (id) => M().charts.find((c) => c.id === id);
// Ensemble meteogram models (graph charts only): lower model row, own chips, always the newest run.
const isEns = (mod) => mod.charts.length > 0 && mod.charts.every((c) => c.domain === "graph");
// Model kinds: map charts, ensemble meteograms (lower row), KMA 초단기 images (dfs), 강수 비교 sources. Each kind has its own chips.
const kindOf = (mod) => (["dfs", "cmp"].includes(mod.kind) ? mod.kind : isEns(mod) ? "ens" : "map");
// Main tabs (owner 2026-11-28): 차트 (map models), 그래프 (meteograms; was 앙상블 until 2026-12-07), 강수 비교. Each tab keeps its own view
// (model, run, valid time, chart) while another tab is open.
const tabOf = (mod) => ({ ens: "ens", cmp: "cmp" })[kindOf(mod)] || "map";
function chartKind(id) {
  const mod = state.m.models.find((x) => x.charts.some((c) => c.id === id));
  return mod ? kindOf(mod) : "map";
}
// WPSH line overlay for any chart on the same map domain (the overlay is drawn on the identical pixel frame).
function overlayOf(id) {
  const c = chartDef(id);
  if (!c) return null;
  return M().charts.find((o) => o.overlay_of && (chartDef(o.overlay_of) || {}).domain === c.domain) || null;
}
const run = () => M().runs[state.runIdx];
// Hourly charts (KIM 한반도 surface charts) also have the run's surface-only hourly steps.
function stepsFor(r, chartId) {
  if (r.charts && !r.charts.includes(chartId)) return [];   // ENS: a run rendered before this graph existed
  if (r.urls) return Object.keys(r.urls[chartId] || {}).map(Number).sort((a, b) => a - b);   // 강수 비교: per-chart frames
  const c = chartDef(chartId);
  const min = c.min_step || 0;
  const all = c.hourly && r.hourly_steps ? [...r.steps, ...r.hourly_steps].sort((a, b) => a - b) : r.steps;
  return all.filter((s) => s >= min);
}
function url(runId, chartId, step) {
  // A zoom model (KIM 지역 확대) reads the images of its data model with a chart prefix (z_msl_...).
  const mod = M();
  const fr = mod.runs.find((x) => x.run === runId);
  if (fr && fr.urls) return (fr.urls[chartId] || {})[step] || "";
  const p = state.m.path.replace("{model}", mod.data_model || mod.id).replace("{run}", runId)
    .replace("{chart}", (mod.chart_prefix || "") + chartId)
    .replace("{step:03d}", String(step).padStart(3, "0"));
  const v = fr && fr.hr ? "?v=h" : "";      // re-rendered from the 0.1 deg data under the same name: a new URL beats the browser cache
  // step bundles (2026-12-19): every chart of a step in b_<step>.bin, read with Range requests (bndSrc)
  if (fr && fr.bnd) return `bnd:${state.base}${p.slice(0, p.lastIndexOf("/") + 1)}b_${pad3(step)}.bin${v}#${(mod.chart_prefix || "") + chartId}`;
  // runs rendered as WebP (2026-11-27 on) say so; older runs keep .png
  return state.base + (fr && fr.ext ? p.replace(/\.png$/, "." + fr.ext) : p) + v;
}

// ------------------------------------------------------------------ step bundles
// A bundle starts with "WVB1", a uint32 LE header length n and n bytes of JSON {chart: [offset, length]} (offsets
// from the end of the header). The header of each bundle is read once; each image becomes a blob URL, and only the
// newest BND_KEEP of those are kept (about 100 KB each).
const BND_KEEP = 400;
const bndHead = new Map(), bndBlob = new Map();
async function bndRange(bu, a, b, fresh) {
  const res = await fetch(bu, { headers: { Range: `bytes=${a}-${b}` }, cache: fresh ? "reload" : "default" });
  if (!res.ok) throw new Error("HTTP " + res.status);
  const buf = new Uint8Array(await res.arrayBuffer());
  return res.status === 206 ? buf : buf.slice(a, b + 1);     // a server that ignores Range sends the whole file
}
function bndHeader(bu, fresh) {
  if (!bndHead.has(bu)) {
    const p = (async () => {
      let b = await bndRange(bu, 0, 4095, fresh);
      if (String.fromCharCode(...b.slice(0, 4)) !== "WVB1") throw new Error("bad bundle");
      const n = new DataView(b.buffer, b.byteOffset).getUint32(4, true);
      if (b.length < 8 + n) b = await bndRange(bu, 0, 7 + n, fresh);
      return { base: 8 + n, idx: JSON.parse(new TextDecoder().decode(b.slice(8, 8 + n))) };
    })();
    bndHead.set(bu, p);
    p.catch(() => bndHead.delete(bu));
  }
  return bndHead.get(bu);
}
// One part of a bundle. The 0.1 deg pass replaces a run's bundles under the same names, so an index read before that points
// at the wrong bytes: a part that is not what it should be (`good`) is read once more with a fresh index.
async function bndPart(bu, key, good) {
  for (const fresh of [false, true]) {
    if (fresh) bndHead.delete(bu);
    const h = await bndHeader(bu, fresh), e = h.idx[key];
    if (!e) continue;
    const b = await bndRange(bu, h.base + e[0], h.base + e[0] + e[1] - 1, fresh);
    if (b.length === e[1] && good(b)) return b;
  }
  throw new Error("no part " + key);
}
const isPng = (b) => b[0] === 0x89 && b[1] === 0x50 && b[2] === 0x4e && b[3] === 0x47;
const isWebp = (b) => String.fromCharCode(...b.slice(0, 4)) === "RIFF"               // its own length must fit too
  && Math.abs(new DataView(b.buffer, b.byteOffset).getUint32(4, true) + 8 - b.length) <= 1;
function bndSrc(u) {
  let p = bndBlob.get(u);
  if (p) { bndBlob.delete(u); bndBlob.set(u, p); return p; }      // most recently used last
  const i = u.lastIndexOf("#"), bu = u.slice(4, i), key = u.slice(i + 1);
  p = (async () => {
    const b = await bndPart(bu, key, (x) => isPng(x) || isWebp(x));
    return URL.createObjectURL(new Blob([b], { type: isPng(b) ? "image/png" : "image/webp" }));   // 초단기 images are PNG
  })();
  bndBlob.set(u, p);
  p.catch(() => bndBlob.delete(u));
  while (bndBlob.size > BND_KEEP) {
    const [k, old] = bndBlob.entries().next().value;
    bndBlob.delete(k);
    old.then((x) => URL.revokeObjectURL(x), () => {});
  }
  return p;
}
// Every image goes through setSrc: a plain URL as before, a bundled one once its bytes have arrived.
function setSrc(img, u) {
  img.dataset.u = u;                                         // u: asked for; s: what src holds (a bundle's bytes come later)
  if (!u.startsWith("bnd:")) { img.dataset.s = u; img.src = u; return; }
  bndSrc(u).then((b) => { if (img.dataset.u === u) { img.dataset.s = u; img.src = b; } },
    () => { if (img.dataset.u === u && img.onerror) img.onerror(); });
}
function clearSrc(img) {
  delete img.dataset.u;
  delete img.dataset.s;
  img.removeAttribute("src");
}
function wpshFor(r, step) {
  if (!r.wpsh) return { drawn: false, why: "06·18UTC 런은 선을 그리지 않아요" };
  const v = r.wpsh[String(step)];
  if (!v) return { drawn: false, why: "이 시각엔 고기압 중심이 없어요" };
  return { drawn: true, H: v[0], line: v[1] };
}
function ensGroupLabel(id) { return (ENS_GROUPS.find(([g]) => g === ensGroup(id)) || [])[1] || ""; }
function chartLabel(id) {
  if (isAnom(id)) return `${LABELS[id]} 편차`; return LABELS[id] || (chartDef(id) || {}).title || id; }
function chartTitle(id) {
  for (const mod of state.m.models) { const c = mod.charts.find((x) => x.id === id); if (c) return c.title || id; }
  return id;
}

// ------------------------------------------------------------------ 근무 표시 (shift work; owner 2026-11-29)
// The owner's shift pattern is kept on this device only (localStorage "shift"; the repository and the images are
// public). 주 = day shift 08-19 KST, 야 = night shift 19 KST to 08 the next day, 휴 / 비 = off (비: the whole day).
// Meteograms get light bands (yellow / grey; off time stays white) over the plot area the renderer reports (run.geom); map views
// get a (주) / (야) / (휴) / (비) badge next to the valid time.
const SHIFT_CLASS = { "주": "day", "야": "night", "휴": "off", "비": "off" };
const SHIFT_DAY = [8, 19];
function shiftCfg() {
  try {
    const c = JSON.parse(localStorage.getItem("shift") || "null");
    return c && c.pattern && /^[주야휴비]+$/.test(c.pattern) && /^\d{4}-\d\d-\d\d$/.test(c.start || "") ? c : null;
  } catch (e) {
    return null;
  }
}
const ymdDay = (ymd) => Math.round(Date.UTC(+ymd.slice(0, 4), +ymd.slice(5, 7) - 1, +ymd.slice(8, 10)) / 864e5);
const kstDay = (d) => Math.floor(addH(d, 9).getTime() / 864e5);
function shiftCode(c, day) {               // the pattern letter of a KST day; null past the pattern's last day
  if (c.end && day > ymdDay(c.end)) return null;
  const p = [...c.pattern];
  return p[(((day - ymdDay(c.start)) % p.length) + p.length) % p.length];
}
function shiftAt(d) {                      // "주" | "야" | "휴" | "비" | null for the hour starting at d
  const c = shiftCfg();
  if (!c) return null;
  const day = kstDay(d), h = addH(d, 9).getUTCHours();
  const prev = shiftCode(c, day - 1);
  if (h < SHIFT_DAY[0] && prev === "야") return "야";
  const today = shiftCode(c, day);
  if (!today) return null;
  if (today === "주" && h >= SHIFT_DAY[0] && h < SHIFT_DAY[1]) return "주";
  if (today === "야" && h >= SHIFT_DAY[1]) return "야";
  if (today === "휴" || today === "비") return today;
  // a work day's off hours: before the shift they continue the day before (비 -> 비, owner 2026-11-29: off "by
  // 12/4 18 KST" after 12/1-3 비), after it they are 휴
  const before = today === "주" ? h < SHIFT_DAY[0] : h < SHIFT_DAY[1];
  return before && prev === "비" ? "비" : "휴";
}
function shiftBadge(d) {
  const c = shiftAt(d);
  if (!c) return null;
  const b = document.createElement("span");
  b.className = "shift-badge " + SHIFT_CLASS[c];
  b.textContent = `(${c})`;
  return b;
}
// Bands over a meteogram: layer sits on the image's box (object-fit: contain), one band per shift spell and panel.
function drawShift(layer, img, r, chartId) {
  layer.innerHTML = "";
  const g = r && r.geom && r.geom[chartId];
  if (!g || !shiftCfg() || !img.naturalWidth || !img.clientWidth) { layer.hidden = true; return; }
  const W = img.clientWidth, H = img.clientHeight;
  const k = Math.min(W / img.naturalWidth, H / img.naturalHeight);
  const w = img.naturalWidth * k, h = img.naturalHeight * k;
  Object.assign(layer.style, { left: `${(W - w) / 2}px`, top: `${(H - h) / 2}px`, width: `${w}px`, height: `${h}px` });
  const t0 = parseRun(r.run), [x0, x1] = g.x, span = g.h;
  const spells = [];
  for (let i = 0; i < span; i++) {
    const c = shiftAt(addH(t0, i));
    const last = spells[spells.length - 1];
    if (last && last.c === c) last.b = i + 1; else spells.push({ c, a: i, b: i + 1 });
  }
  for (const sp of spells) {
    if (!sp.c || SHIFT_CLASS[sp.c] === "off") continue;         // off time stays white (owner 2026-11-29)
    for (const [yt, yb] of g.y) {
      const d = document.createElement("div");
      d.className = "band " + SHIFT_CLASS[sp.c];
      Object.assign(d.style, { left: `${(x0 + (x1 - x0) * sp.a / span) * 100}%`, width: `${(x1 - x0) * (sp.b - sp.a) / span * 100}%`,
                               top: `${yt * 100}%`, height: `${(yb - yt) * 100}%` });
      layer.append(d);
    }
  }
  layer.hidden = false;
}
function refreshShift() {
  if (!state.m || !run()) return;
  sndRefresh();
  drawObs();
  if (isEns(M())) drawShift($("shift-layer"), $("img-base"), run(), state.chart);
  else { $("shift-layer").hidden = true; $("shift-layer").innerHTML = ""; }
}
function shiftForm() {                     // info sheet: fill the form and show what today and tomorrow are
  const c = shiftCfg() || {};
  $("shift-pattern").value = c.pattern || "";
  $("shift-start").value = c.start || "";
  $("shift-end").value = c.end || "";
  shiftPreview();
}
function shiftPreview() {
  if (!shiftCfg()) { $("shift-preview").textContent = "꺼져 있어요."; return; }
  const now = new Date(), day = kstDay(now), c = shiftCfg();
  const lab = (n) => { const d = new Date((day + n) * 864e5); return `${d.getUTCMonth() + 1}/${d.getUTCDate()}(${WEEKDAY[d.getUTCDay()]}) ${shiftCode(c, day + n) || "–"}`; };
  $("shift-preview").textContent = `확인: ${[0, 1, 2, 3, 4, 5, 6].map(lab).join(" · ")}`;
}
function shiftSave() {
  const pattern = $("shift-pattern").value.replace(/\s/g, ""), start = $("shift-start").value, end = $("shift-end").value;
  if (!/^[주야휴비]+$/.test(pattern) || !start) { $("shift-preview").textContent = "패턴(주·야·휴·비)과 첫 글자의 날짜를 넣어 주세요."; return; }
  localStorage.setItem("shift", JSON.stringify({ pattern, start, end: end || null }));
  shiftPreview();
  if (state.m) render();
}

// ------------------------------------------------------------------ loading
async function loadManifest() {
  const res = await fetch(state.base + "index.json?t=" + Date.now(), { cache: "no-store" });
  if (!res.ok) throw new Error("HTTP " + res.status);
  const m = await res.json();
  if (m.schema_version !== SCHEMA) throw new Error("자료 형식이 앱과 달라요(" + m.schema_version + "). 앱을 업데이트해 주세요");
  if (!m.models || !m.models.some((x) => x.runs.length)) throw new Error("no runs");
  return m;
}

// ------------------------------------------------------------------ KST time keys
function kstKey(d) {                      // Date -> "YYYYMMDDHH" in KST
  const k = addH(d, 9);
  return `${k.getUTCFullYear()}${String(k.getUTCMonth() + 1).padStart(2, "0")}${String(k.getUTCDate()).padStart(2, "0")}${String(k.getUTCHours()).padStart(2, "0")}`;
}
function kstKeyDate(s) {                  // "YYYYMMDDHH" (KST) -> Date
  return addH(parseRun(s), -9);
}
function issueLabel(product, fc) {        // fc "YYYYMMDDHHMM" KST
  return `${product === "vsrt" ? "초단기예보" : "단기예보"} ${+fc.slice(4, 6)}/${+fc.slice(6, 8)} ${fc.slice(8, 10)}:${fc.slice(10, 12)} 발표`;
}
// ------------------------------------------------------------------ 초단기 (KMA forecast images)
// dfs/index.json (forecast.yml): the newest 초단기예보 issuances and their frames (owner 2026-12-19: a 초단기 button in
// the 차트 tab; 단기예보 is not fetched any more). One "run" from the current hour (KST) on, each frame from the newest
// issuance that has it.
function buildForecastRun(dfs, now) {
  const base = kstKeyDate(kstKey(now));   // the current hour
  const r = { run: utcKey(base) + "f", label: "초단기예보", steps: [], urls: {}, srcs: {}, legs: {}, wpsh: null };
  for (const e of dfs.elements) {
    const id = "dfs_" + e.id, urls = (r.urls[id] = {}), srcs = (r.srcs[id] = {}), legs = (r.legs[id] = {});
    for (const iss of dfs.products.vsrt || []) {          // oldest first: a newer issuance replaces its hours
      for (const ef of iss.frames[e.vsrt] || []) {
        const step = Math.round((kstKeyDate(ef) - base) / 3600e3);
        if (step < 0) continue;
        const dir = `${state.base}dfs/vsrt/${iss.fc}/`, name = `${e.vsrt}_${ef}`;
        urls[step] = iss.pack ? `bnd:${dir}${iss.pack}#${name}` : `${dir}${name}.png`;      // one file per issuance since 2026-12-22
        srcs[step] = issueLabel("vsrt", iss.fc);
        legs[step] = (iss.legend || {})[e.vsrt] || null;
      }
    }
  }
  r.steps = [...new Set(Object.values(r.urls).flatMap((u) => Object.keys(u).map(Number)))].sort((a, b) => a - b);
  return r;
}
// The colours of the 초단기 image on screen (render/dfs.py make_legend: [[colour, value or code], ...]).
const DFS_UNIT = { dfs_tmp: "℃", dfs_pcp: "mm", dfs_reh: "%", dfs_wsd: "m/s" };
const DFS_CODES = { dfs_pty: ["없음", "비", "비/눈", "눈", "소나기", "빗방울", "빗방울·눈날림", "눈날림"], dfs_sky: { 1: "맑음", 3: "구름많음", 4: "흐림" } };
function renderDfsLegend(r) {
  const box = $("dfs-legend"), leg = r && r.legs ? (r.legs[state.chart] || {})[state.step] : null;
  box.hidden = !r || !r.legs;
  box.innerHTML = "";
  if (box.hidden) return;
  if (!leg || !leg.length) { box.textContent = "이 발표에는 범례가 없어요"; return; }
  const add = (cls, text, color) => { const d = document.createElement("span"); d.className = cls; d.textContent = text || ""; if (color) d.style.background = color; box.append(d); return d; };
  const codes = DFS_CODES[state.chart];
  if (codes) {
    leg.forEach(([c, v]) => { if (codes[v]) { add("sw", "", c); add("nm", codes[v]); } });
    return;
  }
  const rain = state.chart === "dfs_pcp", items = rain ? leg.slice(1) : leg;       // the first rain colour is "no rain"
  if (!items.length) { box.textContent = "비 없음"; return; }
  let every = Math.ceil(items.length / 7);                   // about 7 numbers, whatever the range
  if (state.chart === "dfs_tmp") every += every % 2;         // half-degree colours: whole degrees only
  const lab = (v) => (rain && v < 1 ? "<1" : String(Math.round(v)));
  let last = null;
  items.forEach(([c, v], i) => {
    const t = i % every === 0 && lab(v) !== last ? lab(v) : "";
    if (t) last = t;
    add("bar", t, "").style.setProperty("--c", c);
  });
  add("nm", DFS_UNIT[state.chart] || "");
}
async function addForecastModel(m) {
  try {
    const res = await fetch(state.base + "dfs/index.json?t=" + Date.now(), { cache: "no-store" });
    if (!res.ok) return;
    const dfs = await res.json();
    const r = buildForecastRun(dfs, new Date());
    if (!r.steps.length) return;
    m.models.push({ id: "dfs", kind: "dfs", label: "초단기", attribution: dfs.attribution, latest: null, runs: [r],
                    charts: dfs.elements.filter((e) => e.vsrt).map((e) => ({ id: "dfs_" + e.id, title: e.label, domain: "dfs" })) });
  } catch (e) {
    console.warn("초단기 자료 없음", e);    // the other models work without it
  }
}

// ------------------------------------------------------------------ 강수 비교 (radar vs models vs 예보)
// compare/index.json (forecast.yml): the Radar Center's 1 h / 3 h accumulation images and the KMA forecast-grid maps
// per issuance, for the last hours (KST). Model maps (cmp<window>_<step>) are in each run (manifest r.cmp). Every
// source becomes one model of kind "cmp" with runs whose urls are keyed by step; the valid time is kept when the
// source changes, so 레이더 -> KIM shows the same hour.
// Button order (owner 2026-12-19): 레이더, IFS, GFS, KIM, 초단기 (단기 left out)
const CMP_SOURCES = [["radar", "레이더"], ["ifs", "IFS"], ["gfs", "GFS"], ["kimr", "KIM"], ["vsrt", "초단기"]];
const pad3 = (n) => String(n).padStart(3, "0");
const nowHm = (tm) => `${+tm.slice(8, 10)}:${tm.slice(10, 12)}`;          // "202611290030" -> "0:30"
function nowRange(tm, w) {                                                 // KST "23:30~0:30"
  const end = new Date(Date.UTC(+tm.slice(0, 4), +tm.slice(4, 6) - 1, +tm.slice(6, 8), +tm.slice(8, 10), +tm.slice(10, 12)));
  const st = addH(end, -w);
  return `${st.getUTCHours()}:${String(st.getUTCMinutes()).padStart(2, "0")}~${nowHm(tm)}`;
}
function tmOf(d) {                                                         // Date -> KST "YYYYMMDDHHMM"
  const k = addH(d, 9), z = (n) => String(n).padStart(2, "0");
  return `${k.getUTCFullYear()}${z(k.getUTCMonth() + 1)}${z(k.getUTCDate())}${z(k.getUTCHours())}${z(k.getUTCMinutes())}`;
}
function utcKey(d) {
  return `${d.getUTCFullYear()}${String(d.getUTCMonth() + 1).padStart(2, "0")}${String(d.getUTCDate()).padStart(2, "0")}${String(d.getUTCHours()).padStart(2, "0")}`;
}
// compare/now.json (radar.yml, every 10 min): the newest 1 h / 3 h radar accumulation to a 10-minute time (tm), shown at
// the model hour nearest its end (slot: 22:40-23:40 -> 24시, 22:10-23:10 -> 23시), in place of that hour's frame.
function cmpNowOk(idx, now) {
  return now && now.slot && now.frames && kstKeyDate(now.slot) >= kstKeyDate(idx.hours[idx.hours.length - 1]);
}
function buildCompareModels(m, idx, now) {
  if (!idx || !idx.hours || !idx.hours.length) return [];
  const hours = new Set(idx.hours.map((h) => kstKeyDate(h).getTime()));
  if (cmpNowOk(idx, now)) hours.add(kstKeyDate(now.slot).getTime());
  state.cmpHours = [...hours].sort((a, b) => a - b);
  const charts = (ws) => ws.map((w) => ({ id: "cmp" + w, title: `${w}시간 누적`, domain: "cmp" }));
  const ext = idx.ext || "png";
  const out = [];
  const model = (id, label, attribution, runs) => {
    runs = runs.filter((r) => r.steps.length);
    const ws = [...new Set(runs.flatMap((r) => Object.keys(r.urls).filter((k) => Object.keys(r.urls[k]).length)))]
      .map((k) => +k.slice(3)).sort((a, b) => a - b);
    if (runs.length) out.push({ id: "cmp_" + id, kind: "cmp", label, attribution, runs, charts: charts(ws), latest: null });
  };
  const finish = (r) => {
    r.steps = [...new Set(Object.values(r.urls).flatMap((u) => Object.keys(u).map(Number)))].sort((a, b) => a - b);
    return r;
  };
  // radar: one "run" starting at the first hour, a step per 10 minutes (hourly frames + the 10-minute series of
  // compare/now.json, which wins at the same time); each frame keeps its real end time
  const r0 = kstKeyDate(idx.hours[0]);
  const radar = { run: utcKey(r0), label: "레이더 관측", urls: {}, wpsh: null, unitMs: 600e3 };
  const rs = (d) => Math.round((d - r0) / 600e3);
  for (const [w, frames] of Object.entries(idx.radar || {})) {
    const u = (radar.urls["cmp" + w] = {});
    for (const [h, path] of Object.entries(frames)) u[rs(kstKeyDate(h))] = state.base + "compare/" + path;
  }
  if (cmpNowOk(idx, now)) {                // 최신: every 10-minute frame of the last hours, the newest one is "nowStep"
    const series = now.series || Object.fromEntries(Object.entries(now.frames).map(([w, p]) => [w, { [now.tm]: p }]));
    for (const [w, frames] of Object.entries(series)) {
      const u = (radar.urls["cmp" + w] ||= {});
      for (const [tm, path] of Object.entries(frames)) u[rs(kstTmDate(tm))] = state.base + "compare/" + path;
    }
    radar.nowStep = rs(kstTmDate(now.tm));
    radar.nowTm = now.tm;
  }
  model("radar", "레이더", idx.radar_credit, [finish(radar)]);
  // models: the runs' own 강수 비교 maps whose valid hour is among the radar hours
  for (const mid of Object.keys(idx.models || {})) {
    const mod = m.models.find((x) => x.id === mid);
    if (!mod) continue;
    const runs = mod.runs.filter((r) => r.cmp).map((r) => {
      const d = parseRun(r.run);
      const rr = { run: r.run, urls: {}, wpsh: null, short: `${d.getUTCDate()}일 ${String(d.getUTCHours()).padStart(2, "0")}Z` };
      const t0 = parseRun(r.run).getTime();
      for (const [w, steps] of Object.entries(r.cmp)) {
        const u = (rr.urls["cmp" + w] = {});
        for (const s of steps) {
          if (!hours.has(t0 + s * 3600e3)) continue;
          const dir = `${state.base}${mid}/${r.run}/`;      // cmpb (2026-12-22): a part of the step bundle
          u[s] = r.cmpb ? `bnd:${dir}b_${pad3(s)}.bin${r.hr ? "?v=h" : ""}#cmp${w}` : `${dir}cmp${w}_${pad3(s)}.${r.ext || "png"}`;
        }
      }
      return finish(rr);
    });
    const label = (CMP_SOURCES.find(([k]) => k === mid) || [])[1] || mod.label;
    model(mid, label, mod.attribution, runs);
  }
  // KMA forecast issuances (초단기 at HH:30: the run is the hour before, the label tells the issue time)
  for (const p of ["vsrt"]) {
    const runs = Object.entries((idx.forecast || {})[p] || {}).sort().map(([fc, ent]) => {
      const t0 = kstKeyDate(fc.slice(0, 10));
      const rr = { run: utcKey(t0) + "f" + p, label: issueLabel(p, fc), urls: {}, wpsh: null,
                   short: `${+fc.slice(6, 8)}일 ${fc.slice(8, 10)}:${fc.slice(10, 12)}` };
      for (const [w, efs] of Object.entries(ent)) {
        const u = (rr.urls["cmp" + w] = {});
        for (const ef of efs) u[Math.round((kstKeyDate(ef) - t0) / 3600e3)] = state.base + `compare/fcst/${p}/${fc}/${w}h_${ef}.${ext}`;
      }
      return finish(rr);
    });
    model(p, (CMP_SOURCES.find(([k]) => k === p) || [])[1], idx.forecast_credit, runs);
  }
  return out;
}
async function fetchCmpNow() {
  try {
    const res = await fetch(state.base + "compare/now.json?t=" + Date.now(), { cache: "no-store" });
    return res.ok ? await res.json() : null;
  } catch (e) {
    return null;
  }
}
async function addCompareModels(m) {
  try {
    const res = await fetch(state.base + "compare/index.json?t=" + Date.now(), { cache: "no-store" });
    if (!res.ok) return;
    state.cmpIndex = await res.json();
    state.cmpNow = await fetchCmpNow();
    m.models.push(...buildCompareModels(m, state.cmpIndex, state.cmpNow));
  } catch (e) {
    console.warn("강수 비교 자료 없음", e);   // the other models work without it
  }
}

// ------------------------------------------------------------------ 그래프 tab: KIMG / KIML meteograms
// graphs/index.json (tcomp.yml, hourly; owner 2026-12-07): per model its runs' graphs (one image per run, city and
// 기온 / 강수) and their plot areas (geom), shown next to the ENS models with the same play bar and observed line.
function buildGraphModels(idx) {
  if (!idx || !idx.models) return [];
  const titles = Object.fromEntries(state.m.models.flatMap((x) => x.charts).filter((c) => c.domain === "graph").map((c) => [c.id, c.title]));
  return idx.models.filter((m) => m.runs.length).map((m) => {
    const ids = [...new Set(m.runs.flatMap((r) => r.charts))];
    const order = CHIPS.map(([id]) => id).filter((id) => ids.includes(id));
    return {
      id: "g_" + m.id, label: m.label, latest: null, attribution: "기상청 API허브 KIM (공공누리 제1유형)",
      charts: order.concat(ids.filter((id) => !order.includes(id))).map((id) => ({ id, title: titles[id] || id, domain: "graph" })),
      runs: m.runs.map((r) => ({                    // oldest first, as in the manifest
        run: r.run, steps: [0], wpsh: null, ext: r.ext, charts: r.charts, geom: r.geom, end_step: r.end_step,
        urls: Object.fromEntries(r.charts.map((c) => [c, { 0: `${state.base}graphs/${m.id}/${r.run}/${c}.${r.ext}` }])),
      })),
    };
  });
}
async function addGraphModels(m) {
  state.graphModels = buildGraphModels(await fetchJson("graphs/index.json"));
  m.models.push(...state.graphModels);
}

// ------------------------------------------------------------------ observed 2 m T on the 그래프 meteograms
// tcomp/obs.json: ASOS hourly 2 m T per city (KST), updated every hour (tcomp.yml). The red line is drawn here over
// the 2 m T panel (run.geom: panel keys, plot area and y range), so it follows the newest hour without new images.
async function fetchJson(path) {
  try {
    const res = await fetch(state.base + path + "?t=" + Date.now(), { cache: "no-store" });
    return res.ok ? await res.json() : null;
  } catch (e) {
    return null;
  }
}
async function loadObs() { state.tcObs = await fetchJson("tcomp/obs.json"); }
const obsCity = () => state.chart.replace(/^[a-z0-9]+_/, "");
function hasObs() {                        // this run's graph has a 2 m T panel with its y range, and the city has obs
  const r = run(), g = isEns(M()) && r && r.geom && r.geom[state.chart];
  return !!(g && g.keys && g.ylim && g.keys.includes("t2m") && state.tcObs && state.tcObs.t[obsCity()]);
}
function obsUpTo() {                       // "6일 21시까지" of the city on screen
  const t = state.tcObs && state.tcObs.t[obsCity()];
  const last = t && Object.keys(t).sort().pop();
  return last ? `${+last.slice(6, 8)}일 ${+last.slice(8, 10)}시까지` : "없음";
}
// Observed line over the 2 m T panel: x from the run's time axis (geom.x, geom.h), y from that panel's ylim.
function drawObs() {
  const svg = $("obs-layer");
  svg.innerHTML = "";
  const r = run(), img = $("img-base");
  const g = isEns(M()) && r && r.geom && r.geom[state.chart];
  const pi = g && g.keys && g.ylim ? g.keys.indexOf("t2m") : -1;     // meteograms rendered before 2026-12-06: none
  const t = pi >= 0 && state.tcObs && state.tcObs.t[obsCity()];
  if (!t || !img.naturalWidth || !img.clientWidth) { svg.setAttribute("hidden", ""); return; }
  const W = img.clientWidth, H = img.clientHeight;
  const k = Math.min(W / img.naturalWidth, H / img.naturalHeight);
  const w = img.naturalWidth * k, h = img.naturalHeight * k;
  Object.assign(svg.style, { left: `${(W - w) / 2}px`, top: `${(H - h) / 2}px`, width: `${w}px`, height: `${h}px` });
  svg.setAttribute("viewBox", `0 0 ${w} ${h}`);
  const t0 = parseRun(r.run), [x0, x1] = g.x, [yt, yb] = g.y[pi], [lo, hi] = g.ylim[pi];
  const pts = Object.keys(t).sort().map((key) => {
    const hrs = (kstKeyDate(key) - t0) / 3600e3;
    return hrs < 0 || hrs > g.h ? null : [(x0 + (x1 - x0) * hrs / g.h) * w, (yb - (yb - yt) * (t[key] - lo) / (hi - lo)) * h];
  }).filter(Boolean);
  if (!pts.length) { svg.setAttribute("hidden", ""); return; }
  const ns = "http://www.w3.org/2000/svg";
  const clip = document.createElementNS(ns, "clipPath");
  clip.id = "obs-clip";
  const rect = document.createElementNS(ns, "rect");
  Object.entries({ x: x0 * w, y: yt * h, width: (x1 - x0) * w, height: (yb - yt) * h }).forEach(([a, v]) => rect.setAttribute(a, v));
  clip.append(rect);
  const gEl = document.createElementNS(ns, "g");
  gEl.setAttribute("clip-path", "url(#obs-clip)");
  const line = document.createElementNS(ns, "polyline");
  line.setAttribute("points", pts.map((q) => q.join(",")).join(" "));
  line.setAttribute("class", "obs-line");
  gEl.append(line);
  pts.forEach(([x, y], i) => {
    if (i % 3) return;                      // a dot every 3 h, as in the owner's example
    const c = document.createElementNS(ns, "circle");
    c.setAttribute("cx", x); c.setAttribute("cy", y); c.setAttribute("r", 2);
    gEl.append(c);
  });
  const [ex] = pts[pts.length - 1];         // where the observations end
  const end = document.createElementNS(ns, "line");
  Object.entries({ x1: ex, x2: ex, y1: yt * h, y2: yb * h, class: "obs-end" }).forEach(([a, v]) => end.setAttribute(a, v));
  svg.append(clip, gEl, end);
  svg.removeAttribute("hidden");               // an <svg> has no .hidden property
}
async function refreshObs() {              // every 10 min while 그래프 is open
  if (document.hidden || !state.m || !isEns(M())) return;
  const obs = await fetchJson("tcomp/obs.json");
  if (obs && (!state.tcObs || obs.generated_utc !== state.tcObs.generated_utc)) { state.tcObs = obs; render(); }
}

// keepView: stay on the same run and valid time (app resume). toLatest: jump to the newest run but keep the
// valid time as close as possible (the ⟳ button).
async function init(keepView, toLatest) {
  try {
    const prev = state.m && run() ? run().run : null;
    const prevValid = state.m && prev ? currentValid() : null;
    setStatus("");
    state.m = await loadManifest();
    live.checked = live.all = Date.now();
    await addForecastModel(state.m);
    await addCompareModels(state.m);
    await addGraphModels(state.m);
    await loadObs();
    $("notice-link").href = state.base + "NOTICE.txt";
    buildModels();
    buildChartPicker();
    selectModel(state.model, keepView && !toLatest ? prev : null, keepView ? prevValid : null);
    if (state.verif) await loadVerif();
  } catch (e) {
    console.error(e);
    setStatus("자료를 불러오지 못했어요. 인터넷 연결을 확인하고 ⟳ 를 눌러 주세요. (" + e.message + ")");
  }
}

// New runs: the manifest is fetched again every 5 minutes, every minute while a run is still being rendered (partial:
// its steps so far). The view keeps its run, valid time and zoom; the time card offers the newer run (renderAge).
const LIVE_REFRESH_MS = 60e3, IDLE_REFRESH_MS = 5 * 60e3;
const live = { checked: 0, all: 0, busy: false };            // last good check of the manifest / of every index
const anyPartial = () => state.m && state.m.models.some((x) => x.runs.some((r) => r.partial));
async function refreshLive() {
  const paused = () => document.hidden || state.timer || $("compare-dlg").open;
  const now = Date.now(), all = now - live.all >= IDLE_REFRESH_MS - 5e3;
  if (!state.m) return;
  renderAge();
  if (live.busy || paused() || (!all && !anyPartial())) return;
  live.busy = true;
  const before = state.m;
  try {
    const m = await loadManifest();
    live.checked = Date.now();
    if (!all && m.generated_utc === before.generated_utc) return;
    const graphs = state.graphModels || [];
    if (all) {                                  // 초단기, 강수 비교 and KIMG / KIML graphs have their own index files
      await addForecastModel(m);
      await addCompareModels(m);
      await addGraphModels(m);
      live.all = now;
    }
    // not fetched this time, or the fetch failed: keep what the app has
    if (!m.models.some((x) => x.kind === "dfs")) m.models.push(...before.models.filter((x) => x.kind === "dfs"));
    if (!m.models.some((x) => x.kind === "cmp")) m.models.push(...buildCompareModels(m, state.cmpIndex, state.cmpNow));
    if (!all || !state.graphModels.length) { state.graphModels = graphs; m.models.push(...graphs); }
    if (paused() || state.m !== before) return;            // started, or reloaded, while the files loaded
    if (JSON.stringify(m.models) === JSON.stringify(before.models)) return;
    const r = run(), onNewest = r && r.nowStep != null && state.step === r.nowStep;   // 레이더 최신 moves on
    const valid = !r ? null : onNewest && cmpNowOk(state.cmpIndex, state.cmpNow) ? kstKeyDate(state.cmpNow.slot) : currentValid();
    state.m = m;
    buildModels();
    buildChartPicker();
    selectModel(state.model, r ? r.run : null, valid, false, true);
  } catch (e) {
    console.warn("새로고침 실패", e);
  } finally {
    live.busy = false;
    renderAge();
  }
}

// <run-age>
// A model's newest run is late when the next one should have been out: the usual gap between its runs + 11 h (the
// slowest, the ensembles, are out about 9 h after the run time; estimated).
function runAge(runs, now) {                    // runs: ["YYYYMMDDHH"], oldest first -> hours since the newest, late?
  const t = runs.map((r) => parseRun(r).getTime()), gaps = t.slice(1).map((x, i) => (x - t[i]) / 3600e3).filter((g) => g > 0);
  const h = (now - t[t.length - 1]) / 3600e3;
  return { h, late: h > (gaps.length ? Math.min(...gaps) : 12) + 11 };
}
// </run-age>
// Time card: the age of the run on screen, a button to a newer run, and a warning when the newest run is late or
// the app could not check for new runs.
function renderAge() {
  const box = $("run-age"), mod = state.m && M(), r = mod && run();
  box.hidden = !r || !["map", "ens"].includes(kindOf(mod));
  if (box.hidden) return;
  const now = Date.now(), newest = mod.runs[mod.runs.length - 1];
  box.innerHTML = "";
  const line = (cls, text) => { const d = document.createElement("div"); d.className = cls; d.textContent = text; box.append(d); };
  line("age", `${runShort(r.run)} 런 · 초기시각 ${Math.max(0, Math.floor((now - parseRun(r.run)) / 3600e3))}시간 전`);
  if (r !== newest) {
    const b = document.createElement("button");
    b.className = "btn";
    b.textContent = `최신 런 보기: ${runShort(newest.run)}${newest.partial ? " (나오는 중)" : ""}`;
    b.onclick = () => { stop(); selectModel(state.model, newest.run, currentValid(), false, true); };
    box.append(b);
  }
  if (now - live.checked > 3 * IDLE_REFRESH_MS) line("late", "⚠ 새 런이 나왔는지 확인하지 못하고 있어요");
  else if (runAge(mod.runs.map((x) => x.run), now).late) line("late", "⚠ 새 런이 늦어지고 있어요");
}

// 강수 비교 open: fetch compare/now.json every minute; a new 최신 frame rebuilds the 강수 비교 sources. Whoever was on
// the newest radar frame moves on to the new one.
async function refreshCmpNow() {
  if (document.hidden || state.timer || $("compare-dlg").open || !state.m || kindOf(M()) !== "cmp" || !state.cmpIndex) return;
  const now = await fetchCmpNow();
  if (!now || (state.cmpNow && now.tm === state.cmpNow.tm) || state.timer || kindOf(M()) !== "cmp") return;
  const r = run();
  const onNewest = r && r.nowStep != null && state.step === r.nowStep;
  const prevValid = r ? currentValid() : null;
  state.cmpNow = now;
  state.m.models = state.m.models.filter((x) => x.kind !== "cmp").concat(buildCompareModels(state.m, state.cmpIndex, now));
  buildModels();
  buildChartPicker();
  selectModel(state.model, r ? r.run : null, onNewest && cmpNowOk(state.cmpIndex, now) ? kstKeyDate(now.slot) : prevValid);
}

// 강수 비교 model sources (KIM, IFS, 단기, 초단기; owner 2026-11-29): the hour boxes pick the valid hour, the play bar
// steps through the runs that have it (old -> new), so an old radar hour is compared with the runs made before it.
// 기온 비교 (2026-12-06) works the same way with one image per run: every run is a frame (rstep 0).
// 강수 비교 models and the 그래프 meteograms (owner 2026-12-06): the play bar moves through the runs
const cmpRunMode = () => isEns(M()) || (M().kind === "cmp" && M().id !== "cmp_radar");
const rstep = (r, valid) => (isEns(M()) ? 0 : (valid - parseRun(r.run)) / stepMs(r));
function cmpFrames(valid) {                  // indices of the runs with an image for this valid time, oldest first
  const out = [];
  M().runs.forEach((r, i) => { if (stepsFor(r, state.chart).includes(rstep(r, valid))) out.push(i); });
  return out;
}
function cmpRunFor(valid) {                  // the run on screen if it has the hour, else the newest that has it
  const f = cmpFrames(valid);
  return f.includes(state.runIdx) ? state.runIdx : f[f.length - 1];
}
function setRun(i, valid) {
  state.runIdx = i;
  $("run").value = String(i);
  state.step = rstep(run(), valid);
}

// True if run r has an image for exactly this valid time on the current chart.
function hasValid(r, valid) {
  return stepsFor(r, state.chart).includes((valid - parseRun(r.run)) / stepMs(r));
}

// Switch model, keeping the run (if that model has it) and the valid time as close as possible.
// findValid (model buttons): use the newest run of the new model that has the exact valid time, e.g.
// AIFS 00Z +168h -> IFS 12Z +180h (IFS 18Z stops at +144h), IFS 12Z +180h -> AIFS 00Z +168h.
// Falls back to the kept run / nearest step when no run has that exact time.
// The map area on screen: the same for every chart of a domain, except that KIM has its own Korea map; null for graphs.
function mapKey() {
  const mod = state.m && M(), c = mod && chartDef(state.chart);
  return c && kindOf(mod) === "map" ? `${c.domain}|${mod.id.startsWith("kim")}` : null;
}
function selectModel(id, keepRun, keepValid, findValid, keepZoom) {
  const wasMap = mapKey();
  const has = (x) => x && x.runs.length;
  let mod = state.m.models.find((x) => x.id === id);
  if (!has(mod)) mod = state.m.models.find((x) => x.id === state.m.default_model && has(x)) || state.m.models.find(has);
  // radar frames end on 10-minute marks, the other sources on whole hours: show the hour nearest the radar time
  if (keepValid && mod.id !== "cmp_radar") keepValid = nearestHour(keepValid);
  state.model = mod.id;
  localStorage.setItem("model", mod.id);
  localStorage.setItem("model_" + tabOf(mod), mod.id);
  $("attribution").textContent = mod.attribution || state.m.attribution;
  buildRuns();
  state.runIdx = mod.runs.length - 1;
  if (keepRun) {
    const i = mod.runs.findIndex((r) => r.run === keepRun);
    if (i >= 0) state.runIdx = i;
  }
  const kind = kindOf(mod);
  if (chartKind(state.chart) !== kind) {
    // switching between map charts and meteograms: back to the last chart of that kind
    const last = localStorage.getItem("chart_" + kind);
    if (last && chartIn(mod, last)) state.chart = last;
  }
  if (!chartIn(mod, state.chart)) {
    // nearest chart the model has: 강설 -> 지상·강수 (KIM has no snowfall), wide/upper levels -> 500
    const near = { snow: "msl", gz500_wide: "gz500", gz300: "gz500", gz200: "gz500" }[state.chart];
    const anom = isAnom(state.chart) && mod.charts.find((c) => isAnom(c.id));
    state.chart = anom ? anom.id : near && chartIn(mod, near) ? near
      : chartIn(mod, "gz500") ? "gz500" : mod.charts.find((c) => !c.overlay_of).id;
  }
  if (kind === "ens" && !keepRun) {             // newest run that has this graph (강수: runs from 2026-11-27 on)
    for (let i = mod.runs.length - 1; i >= 0; i--) {
      if (stepsFor(mod.runs[i], state.chart).length) { state.runIdx = i; break; }
    }
  }
  // a kept run that has the exact valid time wins (강수 비교: the run picked before, owner 2026-11-29)
  if (findValid && keepValid && !(keepRun && mod.runs[state.runIdx].run === keepRun && hasValid(mod.runs[state.runIdx], keepValid))) {
    for (let i = mod.runs.length - 1; i >= 0; i--) {
      if (hasValid(mod.runs[i], keepValid)) { state.runIdx = i; break; }
    }
  }
  $("run").value = String(state.runIdx);
  if (state.resetZoom && !keepZoom && (!wasMap || wasMap !== mapKey())) state.resetZoom();   // another map starts unzoomed
  setStepNear(keepValid);
  render();
}

function selectChart(id) {
  stop();
  const v = currentValid(), wasMap = mapKey();
  state.chart = id;
  if (state.resetZoom && (!wasMap || wasMap !== mapKey())) state.resetZoom();
  localStorage.setItem("chart", id);
  localStorage.setItem("chart_" + kindOf(M()), id);
  if (kindOf(M()) === "map") localStorage.setItem("chart_tab_" + (isAnom(id) ? "anom" : "map"), id);
  setStepNear(v);
  render();
}

// 차트 | 편차 tab: back to the last chart of that tab, on the newest run that has it at the same valid time
// (runs rendered before the 편차 maps have none).
// 차트 <-> 편차 (owner 2026-11-27): the other tab opens on the same level. 상당온위 <-> 상당온위 편차; any other chart
// of a level <-> that level's 기온 편차 (지상 강수 / 강설 / 기온 -> 지상 기온 편차; 500 고도 / 광역 -> 500 고도 편차;
// 300 / 200 -> 500 고도 편차, the nearest level with one). Back from 편차: 기온 -> the level's 고도 (지상: 기온).
function tabLink(id) {
  if (isAnom(id)) {
    const m = id.match(/^a_(t|ept|gz)(\d+)$/);
    if (id === "a_t2m") return "t2m";
    if (!m) return null;
    return m[1] === "ept" ? `ept${m[2]}` : `gz${m[2]}`;
  }
  if (["msl", "snow", "t2m"].includes(id)) return "a_t2m";
  if (["gz500", "gz500_wide", "gz300", "gz200"].includes(id)) return "a_gz500";
  const m = id.match(/^(gz|mfc|rh|ept)(\d+)$/);
  if (!m) return null;
  return m[1] === "ept" ? `a_ept${m[2]}` : `a_t${m[2]}`;
}

function selectTab(tab) {
  if ((tab === "anom") === isAnom(state.chart)) return;
  stop();
  const v = currentValid();
  const last = localStorage.getItem("chart_tab_" + tab);
  const first = M().charts.find((c) => !c.overlay_of && isAnom(c.id) === (tab === "anom"));
  const link = tabLink(state.chart);               // same level (and element where there is one)
  const id = link && chartIn(M(), link) ? link : last && chartIn(M(), last) ? last : first && first.id;
  if (!id) return;
  state.chart = id;
  localStorage.setItem("chart", id);
  localStorage.setItem("chart_map", id);
  if (!stepsFor(run(), id).length) {
    for (let i = M().runs.length - 1; i >= 0; i--) {
      if (stepsFor(M().runs[i], id).length) { state.runIdx = i; $("run").value = String(i); break; }
    }
  }
  setStepNear(v);
  render();
}

// Main tab: back to that tab's last view; the first time, its last model (강수 비교: 레이더) at its newest time.
function selectMain(tab) {
  if (tab === "verif") { openVerif(); return; }
  if (state.verif) closeVerif();
  if (tabOf(M()) === tab) return;
  const leaving = tabOf(M());
  stop();
  if (run()) state.views[tabOf(M())] = { model: state.model, run: run().run, valid: currentValid(), chart: state.chart };
  const mods = state.m.models.filter((x) => tabOf(x) === tab && x.runs.length);
  if (!mods.length) return;
  const v = state.views[tab];
  const want = v ? v.model : localStorage.getItem("model_" + tab);
  const def = mods.find((x) => x.id === state.m.default_model) || mods[0];
  const id = mods.some((x) => x.id === want) ? want : def.id;
  // 강수 비교 -> 차트 (owner 2026-12-07): open the model and run picked there, at the same valid time; 초단기 opens the
  // 초단기 images on 강수량 when the 차트 tab had no 초단기 element yet
  const from = state.views.cmp && state.views.cmp.model;
  if (tab === "map" && leaving === "cmp" && from && from.startsWith("cmp_") && from !== "cmp_radar" && state.views.cmp.run) {
    const src = from.slice(4), fc = src === "vsrt";
    const target = state.m.models.find((x) => (fc ? x.kind === "dfs" : x.id === src) && x.runs.length);
    if (target) {
      if (v && chartIn(target, v.chart)) state.chart = v.chart;
      else if (fc && chartIn(target, "dfs_pcp")) state.chart = "dfs_pcp";
      else if (v) state.chart = v.chart;
      selectModel(target.id, fc ? target.runs[0].run : state.views.cmp.run, state.views.cmp.valid);
      return;
    }
  }
  if (v) { state.chart = v.chart; selectModel(id, v.run, v.valid); return; }
  if (tab === "cmp") {
    const hours = (state.cmpIndex || {}).hours || [];
    const n = state.cmpNow;                               // 레이더 opens on its newest 10-minute frame
    const last = n && n.tm && cmpNowOk(state.cmpIndex, n) ? kstTmDate(n.tm) : hours.length ? kstKeyDate(hours[hours.length - 1]) : null;
    selectModel(id, null, last, true);
  } else selectModel(id, null, null, false);
}

function setStatus(msg) { const s = $("status"); s.textContent = msg; s.hidden = !msg; }

// ------------------------------------------------------------------ UI builders
function buildModels() {
  $("models").innerHTML = "";
  $("ens-models").innerHTML = "";
  $("cmp-models").innerHTML = "";
  ENS_GROUPS.forEach(([g, label]) => $("ens-models").appendChild(ensRow(g, label)));
  const rank = (mod) => {
    const i = mod.kind === "cmp" ? CMP_SOURCES.findIndex(([k]) => "cmp_" + k === mod.id) : MODEL_ORDER.indexOf(mod.id);
    return i < 0 ? 99 : i;
  };
  state.m.models.slice().sort((a, b) => rank(a) - rank(b)).forEach((mod) => {   // stable: unlisted keep their order
    if (isEns(mod)) return;
    const nav = mod.kind === "cmp" ? $("cmp-models") : $("models");
    const b = document.createElement("button");
    b.className = "model";
    b.textContent = mod.label;
    b.dataset.id = mod.id;
    b.onclick = () => {
      if (mod.id === state.model || b.disabled) return;
      stop();
      if (isEns(mod)) selectModel(mod.id, null, null, false);     // meteograms: newest run
      else if (mod.kind === "dfs") {               // map -> 초단기: the nearest element, same valid time
        if (kindOf(M()) === "map") {
          const want = MAP_TO_DFS[state.chart] || localStorage.getItem("chart_dfs") || "dfs_pcp";
          if (chartIn(mod, want)) state.chart = want;
        }
        selectModel(mod.id, null, isEns(M()) ? null : currentValid(), false);
      }
      // 강수 비교: the same valid hour in the newest run of the new source that has it
      // 강수 비교: the run last picked for this source if it has the valid hour, else the newest that has it
      else if (mod.kind === "cmp") {
        const w = state.cmpChart[mod.id];             // its 누적 window last shown (KIM 1h -> IFS 3h -> KIM 1h)
        const v = kindOf(M()) === "cmp" ? currentValid() : null;
        if (w && chartIn(mod, w)) state.chart = w;
        selectModel(mod.id, state.cmpRun[mod.id] || null, v, true);
      }
      // from another map model: keep the run and valid time; from a graph: the newest run (owner 2026-11-27:
      // AIFS-ENS 18Z -> AIFS stayed on 18Z although 00Z was there)
      else if (kindOf(M()) === "map") selectModel(mod.id, run() ? run().run : null, currentValid(), true);
      // 초단기 -> map (owner 2026-11-30): the matching chart, on the newest run that has the same valid time
      else if (kindOf(M()) === "dfs") {
        const want = DFS_TO_MAP[state.chart];
        const v = currentValid();
        if (want && chartIn(mod, want)) state.chart = want;
        selectModel(mod.id, null, v, true);
      }
      else selectModel(mod.id, null, null, false);
    };
    nav.appendChild(b);
  });
}

// ENS model: one pill split in two halves, 기온 (plume_<city>) | 강수 (rain_<city>); the city is kept.
// 그래프 tab (owner 2026-12-07): one row per element, 기온 / 강수, then a button per model (short names)
const GRAPH_SHORT = { aifsens: "AIFS", ifsens: "ECMWF", gefs: "GFS" };
const graphShort = (mod) => GRAPH_SHORT[mod.id] || mod.label;
function ensRow(g, label) {
  const box = document.createElement("div");
  box.className = "model-split";
  const name = document.createElement("span");
  name.className = "ms-name";
  name.textContent = label;
  box.appendChild(name);
  state.m.models.filter(isEns).forEach((mod) => {
    const b = document.createElement("button");
    b.className = "model seg";
    b.textContent = graphShort(mod);
    b.dataset.id = mod.id;
    b.dataset.group = g;
    b.onclick = () => {
      if (b.disabled || (mod.id === state.model && ensGroup(state.chart) === g)) return;
      stop();
      const prev = isEns(M()) ? state.chart : localStorage.getItem("chart_ens");
      const want = `${g}_${ensCity(prev) || "seoul"}`;
      const target = chartIn(mod, want) ? want : (mod.charts.find((c) => ensGroup(c.id) === g) || {}).id;
      if (target) { state.chart = target; localStorage.setItem("chart_ens", target); }
      selectModel(mod.id, null, null, false);
    };
    box.appendChild(b);
  });
  return box;
}

// A model button is disabled only while it has no runs. A model without the chart on screen stays
// selectable and opens its nearest chart (KIM on 강설 -> 지상·강수); the button is marked .other.
function updateModels() {
  const tab = tabOf(M());
  $("models").hidden = tab !== "map";
  $("ens-models").hidden = tab !== "ens";
  $("cmp-models").hidden = tab !== "cmp";
  document.querySelectorAll("#main-tabs button").forEach((b) => {
    b.classList.toggle("on", b.dataset.main === (state.verif ? "verif" : tab));
    b.disabled = b.dataset.main !== "verif" && !state.m.models.some((x) => tabOf(x) === b.dataset.main && x.runs.length);
  });
  document.querySelectorAll(".model").forEach((b) => {
    const mod = state.m.models.find((x) => x.id === b.dataset.id);
    const has = chartIn(mod, state.chart) || kindOf(mod) !== kindOf(M());   // other kind: no "nearest chart" mark
    b.disabled = !mod.runs.length;
    b.classList.toggle("other", !!mod.runs.length && !has);
    b.title = !mod.runs.length ? "자료 준비 중" : (has ? "" : `${mod.label}에는 이 차트가 없어 비슷한 차트로 열어요`);
    b.classList.toggle("on", mod.id === state.model && (!b.dataset.group || b.dataset.group === ensGroup(state.chart)));
    if (b.dataset.group) {                      // 강수: disabled until a run has the graph (runs from 2026-11-27 on)
      const g = mod.charts.filter((c) => ensGroup(c.id) === b.dataset.group);
      if (!mod.runs.some((r) => g.some((c) => !r.charts || r.charts.includes(c.id)))) {
        b.disabled = true;
        b.title = "다음 런부터 나와요";
      }
    }
  });
}

function buildRuns() {
  const sel = $("run");
  sel.innerHTML = "";
  M().runs.forEach((r, i) => {
    const o = document.createElement("option");
    o.value = String(i);
    o.textContent = r.label || runShort(r.run) + (r.partial ? " ⏳" : "");   // ⏳: still being rendered
    sel.appendChild(o);
  });
}

function buildChartPicker() {
  const nav = $("charts");
  nav.innerHTML = "";
  const all = [];
  state.m.models.forEach((mod) => mod.charts.forEach((c) => { if (!c.overlay_of && !all.includes(c.id)) all.push(c.id); }));
  const chip = (id, text, seg) => {
    const b = document.createElement("button");
    b.className = seg ? "chip seg" : "chip";
    b.dataset.id = id;
    b.textContent = text;
    b.onclick = () => { if (!b.disabled && id !== state.chart) selectChart(id); };
    return b;
  };
  const grouped = new Set(CHIP_GROUPS.flatMap(([, items]) => items.map(([id]) => id)));
  const done = new Set();
  const order = CHIPS.concat(ANOM_CHIPS, CMP_CHIPS).map(([id]) => id).filter((id) => all.includes(id))
    .concat(all.filter((id) => !LABELS[id]));
  order.forEach((id) => {
    if (!grouped.has(id)) { nav.append(chip(id, LABELS[id] || chartTitle(id), false)); return; }
    const g = CHIP_GROUPS.findIndex(([, items]) => items.some(([x]) => x === id));
    if (done.has(g)) return;
    done.add(g);
    const [label, items] = CHIP_GROUPS[g];
    const box = document.createElement("div");
    box.className = "chip-group";
    const name = document.createElement("span");
    name.className = "cg-name";
    name.textContent = label;
    box.append(name);
    items.filter(([x]) => all.includes(x)).forEach(([x, text]) => box.append(chip(x, text, true)));
    nav.append(box);
  });
}

function updateChartPicker() {
  document.querySelectorAll(".chip").forEach((b) => {
    const ok = !!chartIn(M(), b.dataset.id);
    b.hidden = chartKind(b.dataset.id) !== kindOf(M())      // map chips / cities (meteograms)
      || (isEns(M()) && ensGroup(b.dataset.id) !== ensGroup(state.chart))    // ENS: cities of 기온 or 강수 only
      || (kindOf(M()) === "map" && isAnom(b.dataset.id) !== isAnom(state.chart));   // 차트 or 편차 tab
    b.disabled = !ok;
    b.title = ok ? "" : `${M().label}에는 없는 차트`;
    b.classList.toggle("on", b.dataset.id === state.chart);
  });
  document.querySelectorAll(".chip-group").forEach((g) => {      // a group shows while any of its chips shows
    g.hidden = [...g.querySelectorAll(".chip")].every((b) => b.hidden);
    g.classList.toggle("on", !!g.querySelector(".chip.on"));
  });
  const tabs = $("map-tabs");                    // 차트 | 편차: map models that have anomaly maps
  tabs.hidden = kindOf(M()) !== "map" || !M().charts.some((c) => isAnom(c.id));
  tabs.querySelectorAll("button").forEach((b) => b.classList.toggle("on", (b.dataset.tab === "anom") === isAnom(state.chart)));
  const on = document.querySelector(".chip.on");
  if (on) on.scrollIntoView({ inline: "nearest", block: "nearest" });
}

function currentValid() { return new Date(parseRun(run().run).getTime() + state.step * stepMs(run())); }

function setStepNear(valid) {
  const steps = stepsFor(run(), state.chart);
  if (!valid) valid = new Date();               // nothing to keep: the time nearest now
  const want = (valid - parseRun(run().run)) / stepMs(run());
  let best = steps[0];
  for (const s of steps) if (Math.abs(s - want) < Math.abs(best - want)) best = s;
  state.step = best;
}

// ------------------------------------------------------------------ step grid + background prefetch
const loaded = new Set();                 // image URLs known to be in the browser cache
const pf = { gen: 0, queue: [], active: 0 };

// Every step any run of this model has (so a short 06/18Z run shows the later steps as unavailable).
function gridSteps() {
  const s = new Set();
  M().runs.forEach((r) => stepsFor(r, state.chart).forEach((x) => s.add(x)));
  return [...s].sort((a, b) => a - b);
}

function overlayUrl(r, step) {
  const ov = overlayOf(state.chart);
  return ov && state.wpsh && wpshFor(r, step).drawn ? url(r.run, ov.id, step) : null;
}

function buildStepGrid() {
  const grid = $("steps");
  grid.innerHTML = "";
  const runMode = cmpRunMode();
  grid.classList.toggle("runs", runMode);
  const tc = isEns(M());
  $("cmp-hours").hidden = $("cmp-hours-title").hidden = !runMode || tc;
  $("cmp-hours").innerHTML = "";
  $("steps-title").textContent = tc ? "런" : runMode ? `런 (${kstParts(currentValid()).h}시까지 누적)`
    : M().kind === "cmp" ? "시각 (누적 끝)" : "예보 시간";
  if (runMode) {
    // owner 2026-11-29: the boxes under the play bar are the runs with this valid hour (old -> new); the smaller
    // row below picks another hour (the run stays if it has it)
    const valid = currentValid();
    cmpFrames(valid).forEach((i) => {
      const r = M().runs[i];
      const b = document.createElement("button");
      b.className = "step";
      b.dataset.run = String(i);
      b.textContent = r.short || runShort(r.run);
      b.title = r.label || runLabel(r.run);
      b.onclick = () => { stop(); setRun(i, currentValid()); render(); };
      grid.append(b);
    });
    (tc ? [] : state.cmpHours || []).forEach((ms) => {
      const v = new Date(ms);
      const b = document.createElement("button");
      b.className = "step";
      b.dataset.valid = String(ms);
      b.textContent = `${kstParts(v).h}시`;
      if (!cmpFrames(v).length) { b.classList.add("na"); b.disabled = true; }
      b.onclick = () => { if (!b.disabled) { stop(); setRun(cmpRunFor(v), v); render(); } };
      $("cmp-hours").append(b);
    });
    updateStepGrid();
    return;
  }
  const r = run();
  const avail = new Set(stepsFor(r, state.chart));
  gridSteps().forEach((s) => {
    const b = document.createElement("button");
    b.className = "step";
    b.dataset.step = String(s);
    // 강수 비교: the hour (KST) the accumulation ends, e.g. "21시"; elsewhere the forecast hour (+h)
    b.textContent = M().kind !== "cmp" ? String(s).padStart(3, "0") : cmpStepLabel(r, s);
    if (!avail.has(s)) { b.classList.add("na"); b.disabled = true; }
    b.onclick = () => { if (!b.disabled) { stop(); state.step = s; render(); } };
    grid.append(b);
  });
  updateStepGrid();
}

function cmpStepLabel(r, s) {              // 강수 비교 step box: the hour (KST) the accumulation ends, radar: "4:20" off the hour
  const tm = tmOf(new Date(parseRun(r.run).getTime() + s * stepMs(r)));
  return tm.slice(10) === "00" ? `${+tm.slice(8, 10)}시` : nowHm(tm);
}

function updateStepGrid() {
  const r = run();
  let n = 0, total = 0;
  if (cmpRunMode()) {
    const v = currentValid();
    document.querySelectorAll("#steps .step").forEach((b) => {
      const i = +b.dataset.run, rr = M().runs[i];
      b.classList.toggle("cur", i === state.runIdx);
      total++;
      const ok = loaded.has(url(rr.run, state.chart, rstep(rr, v)));
      b.classList.toggle("ok", ok);
      if (ok) n++;
    });
    document.querySelectorAll("#cmp-hours .step").forEach((b) => b.classList.toggle("cur", +b.dataset.valid === v.getTime()));
    $("steps-count").textContent = `${n} / ${total}`;
    return;
  }
  document.querySelectorAll("#steps .step").forEach((b) => {
    const s = +b.dataset.step;
    b.classList.toggle("cur", s === state.step);
    if (b.disabled) return;
    total++;
    const ok = loaded.has(url(r.run, state.chart, s));
    b.classList.toggle("ok", ok);
    if (ok) n++;
  });
  $("steps-count").textContent = `${n} / ${total}`;
}

// Mobile data or the browser's data saver: only the steps around the one on screen are fetched ahead.
const PREFETCH_NEAR = 6;
const onMobileData = () => { const c = navigator.connection; return !!c && (c.saveData || c.type === "cellular"); };
// Download every step of the chart on screen, nearest to the current step first.
function prefetch() {
  const gen = ++pf.gen;
  const r = run();
  if (cmpRunMode()) {                       // every run of this hour (newest first), then the other hours
    const v = currentValid();
    pf.queue = cmpFrames(v).reverse().map((i) => url(M().runs[i].run, state.chart, rstep(M().runs[i], v)));
    for (const ms of M().kind === "cmp" ? state.cmpHours || [] : []) {
      const w = new Date(ms), i = cmpFrames(w).length ? cmpRunFor(w) : -1;
      if (i >= 0) pf.queue.push(url(M().runs[i].run, state.chart, (w - parseRun(M().runs[i].run)) / 3600e3));
    }
    pump(gen);
    return;
  }
  const steps = stepsFor(r, state.chart).slice().sort((a, b) => Math.abs(a - state.step) - Math.abs(b - state.step));
  if (onMobileData()) steps.splice(2 * PREFETCH_NEAR + 1);         // the rest follows as the view moves on
  pf.queue = [];
  steps.forEach((s) => {
    pf.queue.push(url(r.run, state.chart, s));
    const o = overlayUrl(r, s);
    if (o) pf.queue.push(o);
  });
  pump(gen);
}
function pump(gen) {
  while (gen === pf.gen && pf.active < PREFETCH_PARALLEL && pf.queue.length) {
    const u = pf.queue.shift();
    if (loaded.has(u)) continue;
    pf.active++;
    const im = new Image();
    const done = (ok) => {
      pf.active--;
      if (ok) loaded.add(u);
      updateStepGrid();
      pump(pf.gen);
    };
    im.onload = () => done(true);
    im.onerror = () => done(false);
    setSrc(im, u);
  }
}

// ------------------------------------------------------------------ main render
// " · 3시간 강수": the accumulation of the rain and snow charts differs between models (KIM 1 h, IFS 3 h then 6 h, AIFS 6 h); it
// ends at the step on screen and starts at the step before.
function rainWindow(steps, i) {
  const name = { msl: "강수", snow: "강설" }[state.chart];
  return name && i > 0 ? ` · ${steps[i] - steps[i - 1]}시간 ${name}` : "";
}
let gridKey = "";
function render() {
  const r = run();
  $("run").classList.toggle("latest", M().kind !== "dfs" && state.runIdx === M().runs.length - 1);
  const steps = stepsFor(r, state.chart);
  if (!steps.length) {                       // e.g. a 강수 비교 source without frames yet
    updateModels();
    updateChartPicker();
    $("valid-kst").textContent = "–";
    $("valid-sub").textContent = `${chartLabel(state.chart)} · ${r.label || ""}`;
    clearSrc($("img-base"));
    $("viewer").classList.remove("wait", "failed");
    $("loading").hidden = true;
    $("img-overlay").hidden = true;
    $("dfs-legend").hidden = true;
    renderAge();
    $("steps").innerHTML = "";
    $("steps-count").textContent = "0";
    gridKey = "";
    setStatus(isEns(M()) ? "이 런에는 이 그래프가 없어요. 다른 런을 골라 주세요."
      : M().kind !== "dfs" ? "이 런에는 이 차트가 없어요. 다른 런을 골라 주세요."
      : "이 요소의 초단기예보 그림이 아직 없어요. 잠시 뒤 ⟳ 를 눌러 주세요.");
    return;
  }
  if (/^이 (방식의|런에는)/.test($("status").textContent)) setStatus("");
  const i = Math.max(0, steps.indexOf(state.step));
  state.step = steps[i];

  updateModels();
  updateChartPicker();

  const valid = currentValid();
  const runMode = cmpRunMode();               // 강수 비교 models: the play bar moves through the runs
  if (runMode) state.cmpRun[M().id] = r.run;  // remembered per source while 레이더 / others are open
  if (M().kind === "cmp") state.cmpChart[M().id] = state.chart;   // and its 누적 window (owner 2026-11-30)
  const frames = runMode ? cmpFrames(valid) : null;
  const pos = runMode ? frames.indexOf(state.runIdx) : i;
  const n = runMode ? frames.length : steps.length;
  const slider = $("slider");
  slider.max = String(n - 1);
  slider.value = String(pos);
  $("prev").disabled = pos === 0;
  $("next").disabled = pos === n - 1;
  $("prev").setAttribute("aria-label", runMode ? "이전 런" : "이전 시각");
  $("next").setAttribute("aria-label", runMode ? "다음 런" : "다음 시각");

  const ens = isEns(M());                     // meteogram: one image per run, the play bar moves through the runs
  ["controls", "slider", "steps-card"].forEach((id) => { $(id).hidden = false; });
  $("toggles").hidden = ens || M().kind === "cmp";      // no WPSH line
  $("compare").hidden = ens || ["dfs", "cmp"].includes(M().kind);   // 그래프: the play bar steps through runs (owner 2026-12-07)
  $("compare").textContent = ens ? "과거 런 비교" : "과거 런 비교 (같은 시각)";
  // meteogram: the end of the forecast ("12/11(금) 3시까지"); older manifests without end_step: the run time
  $("valid-kst").textContent = ens && r.end_step != null ? `${fmtKst(addH(parseRun(r.run), r.end_step))}까지`
    : fmtKst(valid);
  const badge = ens ? null : shiftBadge(valid);      // 근무 표시: (주) / (야) / (휴) after the valid time
  if (badge) $("valid-kst").append(badge);
  $("valid-sub").textContent = ens ? `${fmtUtc(valid)} 런 ${pos + 1}/${n} · ${M().label} ${chartLabel(state.chart)} ${ensGroupLabel(state.chart)} ${M().id.startsWith("g_") ? "그래프" : "앙상블"}`
      + (hasObs() ? ` · 빨간 선: 관측 ${obsUpTo()}` : "")
    : r.srcs ? `${chartLabel(state.chart)} · ${(r.srcs[state.chart] || {})[state.step] || ""}`
    : M().id === "cmp_radar" ? `${nowRange(tmOf(valid), +state.chart.slice(3))} ${chartLabel(state.chart)} 누적 · 레이더${state.step === r.nowStep ? " 최신" : ""} (10분마다)`
    : runMode ? `${chartLabel(state.chart)} 누적 · ${M().label} · ${r.label || runShort(r.run) + " 런"} (+${state.step}h) · 런 ${pos + 1}/${n}`
    : M().kind === "cmp" ? `${fmtUtc(valid)}까지 ${chartLabel(state.chart)} 누적 · ${M().label} · ${r.label || runShort(r.run) + " 런"}`
    : `${fmtUtc(valid)} · +${state.step}h${rainWindow(steps, i)}`
      + (r.partial && r.steps.length ? ` · 나오는 중 (+${Math.max(...r.steps)}h / +${r.final_step}h)` : "");

  renderDfsLegend(r);

  // WPSH overlay (any chart on the same map domain as a WPSH overlay)
  const ov = overlayOf(state.chart);
  const wrap = $("wpsh-wrap");
  wrap.hidden = !ov;
  $("wpsh").checked = state.wpsh;
  let info = "";
  if (ov) {
    const w = wpshFor(r, state.step);
    info = w.drawn ? `H = ${w.H} gpm · 빨간 선 = ${w.line} gpm (500 hPa)` : w.why;
    wrap.classList.toggle("disabled", !w.drawn);
  }
  $("wpsh-info").textContent = ov ? info : "";
  const baseUrl = url(r.run, state.chart, state.step);
  showImages($("img-base"), $("img-overlay"), baseUrl, overlayUrl(r, state.step), true, refreshShift);
  renderAge();
  refreshShift();

  const key = runMode ? `${M().id}|runs|${state.chart}|${valid.getTime()}|${(state.cmpHours || []).length}|${M().runs.length}`
    : `${M().id}|${r.run}|${state.chart}|${state.wpsh}|${steps.length}|${r.nowTm || ""}`;   // a live run gains steps
  if (key !== gridKey) { gridKey = key; buildStepGrid(); prefetch(); } else { updateStepGrid(); if (onMobileData()) prefetch(); }
}

// The labels change at once, so the picture of another time must not stay behind them: it is dimmed until the asked-for
// image arrives ("wait") and hidden if that fails ("failed"). Events of an image asked for earlier are ignored (dataset.s).
function showImages(base, overlay, baseUrl, ovUrl, withSpinner, after) {
  const view = base.closest(".viewer");
  const spin = (on) => { if (withSpinner) $("loading").hidden = !on; };
  base.onload = () => {
    if (base.dataset.s !== baseUrl) return;
    loaded.add(baseUrl);
    view.classList.remove("wait", "failed");
    if ($("status").textContent.startsWith("이미지를")) setStatus("");   // an earlier failed image
    // zoom charts are nearly square: the viewer follows the image's own shape
    if (base.naturalWidth) view.style.aspectRatio = `${base.naturalWidth} / ${base.naturalHeight}`;
    spin(false);
    if (withSpinner) updateStepGrid();
    if (after) after();
  };
  base.onerror = (e) => {                                    // no event: the bundle could not be read (setSrc)
    if (e && base.dataset.s !== baseUrl) return;
    view.classList.remove("wait");
    view.classList.add("failed");
    clearSrc(base);                                          // the next render asks for it again
    spin(false);
    setStatus("이미지를 불러오지 못했어요. 인터넷 연결을 확인하고 ⟳ 를 눌러 주세요.");
  };
  if (base.dataset.u !== baseUrl) {
    view.classList.remove("failed");
    view.classList.add("wait");
    spin(!loaded.has(baseUrl));
    setSrc(base, baseUrl);
  }
  if (!ovUrl) { overlay.hidden = true; clearSrc(overlay); return; }
  overlay.onload = () => { if (overlay.dataset.s === ovUrl) overlay.hidden = false; };
  overlay.onerror = (e) => {
    if (e && overlay.dataset.s !== ovUrl) return;
    clearSrc(overlay);
    if (withSpinner) $("wpsh-info").textContent = "고기압선을 불러오지 못했어요.";
  };
  if (overlay.dataset.u !== ovUrl) { overlay.hidden = true; setSrc(overlay, ovUrl); }
}

// ------------------------------------------------------------------ time controls
function move(d) {
  if (cmpRunMode()) {                       // 강수 비교 models: the next / previous run with this valid hour
    const v = currentValid(), f = cmpFrames(v), k = f.indexOf(state.runIdx) + d;
    if (k < 0 || k >= f.length) return false;
    setRun(f[k], v);
    render();
    return true;
  }
  const steps = stepsFor(run(), state.chart);
  const i = steps.indexOf(state.step) + d;
  if (i < 0 || i >= steps.length) return false;
  state.step = steps[i];
  render();
  return true;
}
function stop() {
  if (state.timer) { clearInterval(state.timer); state.timer = null; }
}
// ------------------------------------------------------------------ past-run comparison
function openCompare() {
  stop();
  const valid = currentValid();
  const frames = [];
  const ens = isEns(M());
  for (const r of M().runs) {
    // meteograms: one graph per run (step 0), so compare every run's graph; maps: the same valid time
    const step = ens ? 0 : (valid - parseRun(r.run)) / 3600e3;
    if (stepsFor(r, state.chart).includes(step)) frames.push({ run: r, step });
  }
  state.cmp.frames = frames;                       // oldest -> newest
  state.cmp.idx = frames.length - 1;
  $("cmp-title").textContent = `과거 런 비교 · ${M().label} ${chartLabel(state.chart)}${ens ? " " + ensGroupLabel(state.chart) : ""}`;
  $("cmp-sub").textContent = ens ? `런별 그래프 · 런 ${frames.length}개`
    : `${fmtKst(valid)} (${fmtUtc(valid)}) 예상 · 런 ${frames.length}개`;
  const dots = $("cmp-dots");
  dots.innerHTML = "";
  frames.forEach((f, i) => {
    const b = document.createElement("button");
    b.className = "dot" + (i === frames.length - 1 ? " last" : "");
    b.setAttribute("aria-label", runLabel(f.run.run));
    b.onclick = () => { cmpStop(); state.cmp.idx = i; cmpRender(); };
    dots.appendChild(b);
  });
  frames.forEach((f) => {                         // download every frame up front
    preloadUrl(url(f.run.run, state.chart, f.step));
    const o = overlayUrl(f.run, f.step);
    if (o) preloadUrl(o);
  });
  $("cmp-slider").max = String(Math.max(0, frames.length - 1));
  cmpRender();                                     // opens on the newest run; play only when asked
  $("compare-dlg").showModal();
  requestAnimationFrame(() => {               // 근무 표시: the sheet has its size only now
    const f = state.cmp.frames[state.cmp.idx];
    if (f && isEns(M())) drawShift($("cmp-shift"), $("cmp-base"), f.run, state.chart);
  });
}

function preloadUrl(u) {
  if (loaded.has(u)) return;
  const im = new Image();
  im.onload = () => { loaded.add(u); if ($("compare-dlg").open) cmpRender(true); };
  setSrc(im, u);
}
const cmpReady = (f) => loaded.has(url(f.run.run, state.chart, f.step));

function cmpRender(fromLoad) {
  const { frames, idx } = state.cmp;
  const f = frames[idx];
  if (!f) return;
  // Until the frame's image has arrived, dim the previous picture and say so (it is not this run).
  const ready = cmpReady(f);
  document.querySelector("#compare-dlg .viewer").classList.toggle("stale", !ready);
  $("cmp-loading").hidden = ready;
  if (fromLoad && !ready) return;
  const newest = idx === frames.length - 1;
  const ov = overlayOf(state.chart);
  const w = ov ? wpshFor(f.run, f.step) : null;
  const cmpShift = () => { if (isEns(M())) drawShift($("cmp-shift"), $("cmp-base"), f.run, state.chart); else $("cmp-shift").hidden = true; };
  showImages($("cmp-base"), $("cmp-overlay"), url(f.run.run, state.chart, f.step), overlayUrl(f.run, f.step), false, cmpShift);
  cmpShift();
  const lbl = $("cmp-label");
  lbl.className = "cmp-label" + (newest ? " newest" : "");
  lbl.innerHTML = "";
  lbl.append(isEns(M()) ? runLabel(f.run.run) : `${runLabel(f.run.run)} · +${f.step}h`);
  if (newest) { const b = document.createElement("span"); b.className = "badge"; b.textContent = "최신"; lbl.append(b); }
  // The WPSH line is always there (blank when not shown) so the sheet keeps its height: the dialog sits on
  // the bottom edge, so a label that changes height would move the picture up and down between runs.
  const d = document.createElement("div");
  d.className = "cmp-wpsh";
  d.textContent = ov && state.wpsh ? (w.drawn ? `H−50 = ${w.line} gpm (H ${w.H})` : w.why) : "\u00a0";
  lbl.append(d);
  document.querySelector("#compare-dlg .viewer").classList.toggle("newest", newest);
  document.querySelectorAll("#cmp-dots .dot").forEach((d, i) => d.classList.toggle("on", i === idx));
  $("cmp-slider").value = String(idx);
  $("cmp-prev").disabled = idx === 0;
  $("cmp-next").disabled = idx === frames.length - 1;
}
function cmpStop() {
  if (state.cmp.timer) { clearInterval(state.cmp.timer); state.cmp.timer = null; }
}
function closeCompare() { cmpStop(); $("compare-dlg").close(); }

// ------------------------------------------------------------------ 단열선도 (click-a-point sounding, owner 2026-12-17)
// <sounding-math> pure functions, no DOM (checked against MetPy offline)
const SM = { Rd: 287.04, cp: 1005.7, Lv: 2.5e6, eps: 0.622, g: 9.80665 };
const esw = (tc) => 6.112 * Math.exp(17.67 * tc / (tc + 243.5));            // hPa, over water (Bolton 1980)
const mixr = (p, tc) => { const e = esw(tc); return SM.eps * e / (p - e); };
const virt = (tk, r) => tk * (1 + 0.608 * r);                                // virtual temperature (K), r kg/kg
function lclOf(tk, tdk, p) {                                                // Bolton (1980) eq. 15, 22
  const tl = 1 / (1 / (tdk - 56) + Math.log(tk / tdk) / 800) + 56;
  return { t: tl, p: p * Math.pow(tl / tk, SM.cp / SM.Rd) };
}
function moistSlope(p, tk) {                                                // dT/dp (K/hPa) along a pseudo-adiabat
  const rs = mixr(p, tk - 273.15);
  return ((SM.Rd * tk + SM.Lv * rs) / p) / (SM.cp + SM.Lv * SM.Lv * rs * SM.eps / (SM.Rd * tk * tk));
}
function parcelPath(p0, tk, tdk, ptop = 200, dp = 5) {                      // [{p, t}] from p0 up to ptop (K)
  const l = lclOf(tk, Math.min(tdk, tk), p0), out = [];
  let p = p0, t = tk;
  while (p >= ptop - 1e-9) {
    out.push({ p, t });
    const np = Math.max(ptop, p - dp);
    if (np === p) break;
    if (np >= l.p) t = tk * Math.pow(np / p0, SM.Rd / SM.cp);               // dry adiabat below the LCL
    else if (p > l.p) { p = l.p; t = l.t; out.push({ p, t }); const k = np - p; t += moistSlope(p, t) * k; p = np; continue; }
    else {                                                                  // RK4 on the moist adiabat
      const h = np - p, k1 = moistSlope(p, t), k2 = moistSlope(p + h / 2, t + k1 * h / 2),
        k3 = moistSlope(p + h / 2, t + k2 * h / 2), k4 = moistSlope(p + h, t + k3 * h);
      t += h * (k1 + 2 * k2 + 2 * k3 + k4) / 6;
    }
    p = np;
  }
  return { path: out, lcl: l };
}
function interpLn(pts, p, key) {                                            // pts sorted by p descending, linear in ln p
  for (let i = 0; i < pts.length - 1; i++) {
    const a = pts[i], b = pts[i + 1];
    if (p <= a.p && p >= b.p && a[key] != null && b[key] != null) {
      const f = Math.log(a.p / p) / Math.log(a.p / b.p);
      return a[key] + (b[key] - a[key]) * f;
    }
  }
  return null;
}
// Positive areas above the LCL are kept as separate layers: a thin one under a lid is not the LFC. The LFC is the base
// of the lowest layer with at least 10 % of all positive area; CAPE is the positive area from there up, CIN the
// negative area below it (the lid included), EL the top of the highest such layer. Buoyancy uses virtual temperature.
function capeCin(env, p0, tk, tdk) {                                        // env: [{p, t, tv}] (K; no tv: t), parcel from p0
  const { path, lcl } = parcelPath(p0, tk, tdk), pos = [], r0 = mixr(p0, Math.min(tdk, tk) - 273.15);
  env = env.map((e) => ({ p: e.p, tv: e.tv || e.t }));
  let neg = 0, open = false, prev = null;
  for (const q of path) {
    const te = interpLn(env, q.p, "tv");
    if (te == null) { prev = null; open = false; continue; }
    const d = virt(q.t, q.p >= lcl.p ? r0 : mixr(q.p, q.t - 273.15)) - te;
    if (prev) {
      const m = (d + prev.d) / 2, a = SM.Rd * m * Math.log(prev.p / q.p);
      if (m > 0 && q.p <= lcl.p + 1e-6) {
        if (!open) { pos.push({ a: 0, lfc: q.p, el: q.p, cin: neg }); open = true; }
        const l = pos[pos.length - 1];
        l.a += a; l.el = q.p;
      } else { open = false; if (m < 0) neg += a; }
    }
    prev = { p: q.p, d };
  }
  const total = pos.reduce((x, l) => x + l.a, 0), main = pos.filter((l) => l.a >= 0.1 * total);
  if (total < 1) return { cape: 0, cin: 0, lfc: null, el: null, lcl, path };      // no usable positive area
  const cape = pos.slice(pos.indexOf(main[0])).reduce((x, l) => x + l.a, 0);
  return { cape, cin: main[0].cin, lfc: main[0].lfc, el: main[main.length - 1].el, lcl, path };
}
// profile: {sp, t2, td2, u10, v10, lev: [{p, t, td, u, v, gh}] } temperatures in K, wind m/s; levels above ground only
function analyse(pr) {
  const c = (k) => k - 273.15, out = {};
  const tv = (p, t, td) => (td == null ? t : virt(t, mixr(p, td - 273.15)));      // no dew point (dry upper air): t
  const env = [{ p: pr.sp, t: pr.t2, tv: tv(pr.sp, pr.t2, pr.td2) }, ...pr.lev.map((l) => ({ p: l.p, t: l.t, tv: tv(l.p, l.t, l.td) }))];
  const at = (p) => pr.lev.find((l) => l.p === p);
  const sfc = capeCin(env, pr.sp, pr.t2, pr.td2);
  out.sb = sfc;
  out.cape = sfc.cape; out.cin = sfc.cin;
  let best = { ...sfc, p0: pr.sp, name: "지상" };
  for (const l of pr.lev) {
    if (l.td == null || l.p < 700) continue;
    const r = capeCin(env, l.p, l.t, l.td);
    if (r.cape > best.cape) best = { ...r, p0: l.p, name: `${l.p} hPa` };
  }
  out.mu = best;
  const t500 = interpLn(env, 500, "t"), pt500 = interpLn(sfc.path, 500, "t");
  out.li = t500 != null && pt500 != null ? c(t500) - c(pt500) : null;
  const l850 = at(850), l700 = at(700), l500 = at(500);
  if (l850 && l850.td != null && t500 != null) {
    const r = interpLn(parcelPath(850, l850.t, l850.td).path, 500, "t");
    out.ssi = r != null ? c(t500) - c(r) : null;
    out.tt = c(l850.t) + c(l850.td) - 2 * c(t500);
    if (l700 && l700.td != null) out.k = (c(l850.t) - c(t500)) + c(l850.td) - (c(l700.t) - c(l700.td));
  }
  out.lclAgl = Math.max(0, 125 * (c(pr.t2) - c(pr.td2)));
  // surface height (gpm) from the lowest level above ground, then the 0 C level
  const low = pr.lev.find((l) => l.gh != null);
  if (low) {
    const zs = low.gh - SM.Rd * ((pr.t2 + low.t) / 2) / SM.g * Math.log(pr.sp / low.p);
    out.zsfc = zs;
    const pts = [{ p: pr.sp, t: pr.t2, gh: zs }, ...pr.lev.filter((l) => l.gh != null)];
    out.frz = null;
    for (let i = 0; i < pts.length - 1; i++) {
      const a = pts[i], b = pts[i + 1];
      if ((a.t - 273.15) * (b.t - 273.15) <= 0 && a.t !== b.t) {
        const f = (273.15 - a.t) / (b.t - a.t);
        out.frz = { gpm: a.gh + (b.gh - a.gh) * f, p: Math.exp(Math.log(a.p) + (Math.log(b.p) - Math.log(a.p)) * f) };
        break;
      }
    }
    if (pr.t2 <= 273.15 && !out.frz) out.frz = { gpm: zs, p: pr.sp, ground: true };       // below freezing at the ground
    if (l850 && l500 && l850.gh != null && l500.gh != null) out.lapse = (c(l850.t) - c(l500.t)) / ((l500.gh - l850.gh) / 1000);
  }
  if (l500) out.shear = Math.hypot(l500.u - pr.u10, l500.v - pr.v10);
  return out;
}
// </sounding-math>

// ---- map position <-> lon/lat (Lambert conformal on a sphere, as the charts; or plate carree)
const D2R = Math.PI / 180;
function lccConst(lcc) {
  const [lon0, lat0, lat1, lat2, R] = lcc, f1 = lat1 * D2R, f2 = lat2 * D2R, f0 = lat0 * D2R;
  const n = Math.log(Math.cos(f1) / Math.cos(f2)) / Math.log(Math.tan(Math.PI / 4 + f2 / 2) / Math.tan(Math.PI / 4 + f1 / 2));
  const F = Math.cos(f1) * Math.pow(Math.tan(Math.PI / 4 + f1 / 2), n) / n;
  return { lon0, n, F, R, r0: R * F / Math.pow(Math.tan(Math.PI / 4 + f0 / 2), n) };
}
function mapToLonLat(map, u, v) {            // u, v: 0..1 across the map (v down)
  const [x0, x1, y0, y1] = map.extent, x = x0 + u * (x1 - x0), y = y1 - v * (y1 - y0);
  if (!map.lcc) return { lon: x, lat: y };
  const c = lccConst(map.lcc), rho = Math.hypot(x, c.r0 - y), th = Math.atan2(x, c.r0 - y);
  return { lon: c.lon0 + th / c.n / D2R, lat: (2 * Math.atan(Math.pow(c.R * c.F / rho, 1 / c.n)) - Math.PI / 2) / D2R };
}
function lonLatToMap(map, lon, lat) {        // -> {u, v}
  const [x0, x1, y0, y1] = map.extent;
  let x = lon, y = lat;
  if (map.lcc) {
    const c = lccConst(map.lcc), rho = c.R * c.F / Math.pow(Math.tan(Math.PI / 4 + lat * D2R / 2), c.n), th = c.n * (lon - c.lon0) * D2R;
    x = rho * Math.sin(th); y = c.r0 - rho * Math.cos(th);
  }
  return { u: (x - x0) / (x1 - x0), v: (y1 - y) / (y1 - y0) };
}
// the part of the screen the picture itself covers (object-fit: contain), as fractions of the chart image
function pictureRect() {
  const img = $("img-base"), r = img.getBoundingClientRect(), nw = img.naturalWidth, nh = img.naturalHeight;
  if (!nw || !nh || !r.width) return null;
  const k = Math.min(r.width / nw, r.height / nh), iw = nw * k, ih = nh * k;
  return { r, ox: r.left + (r.width - iw) / 2, oy: r.top + (r.height - ih) / 2, iw, ih };
}

// ---- which pictures can be clicked, and the profile data
const SND_NA = -32768;
const sndCache = new Map();
const sndKind = (n) => (n === "sp" ? "sp" : n.startsWith("gh") ? "gh" : "uv".includes(n[0]) ? "w" : "t");
function sndAvailable() {                    // the picture on screen supports a click-a-point sounding
  const sc = state.m && state.m.sounding, mod = state.m && M();
  if (!sc || !mod || !run() || kindOf(mod) !== "map" || mod.data_model || !sc.models.includes(mod.id)) return null;
  const r = run();
  if (!r.snd || !r.steps.includes(state.step)) return null;
  const ch = mod.charts.find((c) => c.id === state.chart), map = ch && sc.maps[ch.domain];
  return map ? { sc, map, r, mod, domain: ch.domain } : null;
}
async function sndLoad(model, runId, step, r) {
  const key = `${model}/${runId}/${step}`;
  if (!sndCache.has(key)) {
    sndCache.set(key, (async () => {
      let buf = null;
      if (r && r.snd === 2 && r.bnd) {            // 2026-12-21: the sounding is the "snd" part of the step bundle
        try {
          buf = await bndPart(`${state.base}${model}/${runId}/b_${pad3(step)}.bin${r.hr ? "?v=h" : ""}`, "snd",
            (x) => String.fromCharCode(...x.slice(0, 4)) === "SND1");
        } catch (err) { buf = null; }             // a step rendered before the switch: snd_<step>.bin below
      }
      if (!buf) {
        const res = await fetch(`${state.base}${model}/${runId}/snd_${pad3(step)}.bin`);
        if (!res.ok) throw new Error("HTTP " + res.status);
        buf = new Uint8Array(await res.arrayBuffer());
      }
      if (String.fromCharCode(...buf.slice(0, 4)) !== "SND1") throw new Error("bad file");
      const dv = new DataView(buf.buffer, buf.byteOffset), nv = dv.getUint16(4, true), ny = dv.getUint16(6, true), nx = dv.getUint16(8, true);
      const raw = new Uint8Array(await new Response(new Blob([buf.slice(10)]).stream().pipeThrough(new DecompressionStream("deflate"))).arrayBuffer());
      const n = nv * ny * nx, a = new Int16Array(n);
      for (let k = 0; k < n; k++) a[k] = (raw[k] << 8) | raw[n + k];       // high bytes first, then low bytes
      return { nv, ny, nx, a };
    })());
    sndCache.get(key).catch(() => sndCache.delete(key));
    if (sndCache.size > 40) sndCache.delete(sndCache.keys().next().value);
  }
  return sndCache.get(key);
}
// Files of runs rendered before the dew point reached 200 hPa have no td500 / td300 / td200 planes: read them with that layout.
function sndVars(sc, nv) {
  if (nv === sc.vars.length) return sc.vars;
  const old = sc.vars.filter((n) => !["td500", "td300", "td200"].includes(n));
  if (nv === old.length) return old;
  throw new Error("unknown layout");
}
function sndProfile(sc, g, i, j) {
  const vars = sndVars(sc, g.nv);
  const val = (n) => {
    const k = vars.indexOf(n);
    if (k < 0) return null;
    const v = g.a[(k * g.ny + i) * g.nx + j];
    return v === SND_NA ? null : v / sc.scale[sndKind(n)];
  };
  const sp = val("sp");
  if (sp == null || val("t2") == null) return null;
  const pr = { sp, t2: val("t2"), td2: val("td2") ?? val("t2") - 10, u10: val("u10") ?? 0, v10: val("v10") ?? 0, lev: [] };
  for (const p of sc.levels) {
    if (p >= sp - 3 || val("t" + p) == null) continue;                    // below the ground
    pr.lev.push({ p, t: val("t" + p), td: val("td" + p), u: val("u" + p) ?? 0, v: val("v" + p) ?? 0, gh: val("gh" + p) });
  }
  return pr;
}

// ---- the data of the window: model profiles, and the radiosonde observations (sonde/, KMA 고층관측)
const SND_MODELS = [
  { id: "ifs", name: "IFS", t: "#d32f2f", td: "#2e7d32", dash: "" },
  { id: "aifs", name: "AIFS", t: "#7b1fa2", td: "#1565c0", dash: "7 4" },
  { id: "gfs", name: "GFS", t: "#e65100", td: "#00838f", dash: "2 3" },
];
const SND_OBS = { id: "obs", name: "관측", t: "#111111", td: "#6b7280", dash: "" };
const KT0 = 273.15;
const tmDay = (tm) => `${+tm.slice(6, 8)}일 ${tm.slice(8, 10)}Z`;          // run in the select: "16일 18Z"
const tmMs = (tm) => parseRun(tm).getTime();                          // "YYYYMMDDHH" (UTC)
const sonde = { idx: null, at: 0, files: new Map() };
async function sondeIndex() {
  if (sonde.idx && Date.now() - sonde.at < 300e3) return sonde.idx;
  const j = await fetchJson("sonde/index.json");                        // 404 until the sonde workflow has run once
  sonde.at = Date.now();
  sonde.idx = j && j.stations && j.obs ? j : { stations: {}, obs: {} };
  return sonde.idx;
}
function sondeLoad(stn, tm) {
  const key = `${stn}/${tm}`;
  if (!sonde.files.has(key)) {
    const p = fetch(`${state.base}sonde/${stn}/${tm}.json`).then((r) => { if (!r.ok) throw new Error("HTTP " + r.status); return r.json(); });
    sonde.files.set(key, p);
    p.catch(() => sonde.files.delete(key));
  }
  return sonde.files.get(key);
}
// <sonde-math>
// value at pressure p from points sorted by p (descending) that all have `key`; null across a gap wider than maxRatio
function interpGap(pts, p, key, maxRatio = 1.6) {
  for (let i = 0; i < pts.length; i++) {
    if (Math.abs(pts[i].p - p) < 0.5) return pts[i][key];
    if (i + 1 < pts.length && p < pts[i].p && p > pts[i + 1].p) {
      const a = pts[i], b = pts[i + 1];
      if (a.p / b.p > maxRatio) return null;
      return a[key] + (b[key] - a[key]) * Math.log(a.p / p) / Math.log(a.p / b.p);
    }
  }
  return null;
}
// raw sonde file -> {pts: every reported level (K, m/s), pr: surface + the model's levels for analyse()}
function sondeBuild(raw, levels) {
  const rows = raw.p.map((p, k) => {
    const dir = raw.wd[k], ws = raw.ws[k], w = dir != null && ws != null;
    return { p, gh: raw.gh[k], t: raw.t[k] == null ? null : raw.t[k] + KT0, td: raw.td[k] == null ? null : raw.td[k] + KT0,
      u: w ? -ws * Math.sin(dir * D2R) : null, v: w ? -ws * Math.cos(dir * D2R) : null };
  }).sort((a, b) => b.p - a.p);
  const col = (key) => rows.filter((q) => q[key] != null), T = col("t"), TD = col("td"), U = col("u"), V = col("v"), GH = col("gh");
  if (!T.length) return null;
  const sp = T[0].p, w0 = U.find((q) => sp - q.p <= 40);
  const pr = { sp, t2: T[0].t, td2: TD.length && sp - TD[0].p <= 40 ? TD[0].td : T[0].t - 10, u10: w0 ? w0.u : 0, v10: w0 ? w0.v : 0, lev: [] };
  for (const p of levels) {
    if (p >= sp - 3) continue;
    const t = interpGap(T, p, "t");
    if (t == null) continue;
    pr.lev.push({ p, t, td: interpGap(TD, p, "td"), u: interpGap(U, p, "u") ?? 0, v: interpGap(V, p, "v") ?? 0, gh: interpGap(GH, p, "gh") });
  }
  return { pts: rows, pr };
}
// </sonde-math>
// the model grid point of a place (null outside the dotted box)
function sndCell(sc, lon, lat) {
  const [lon0, lon1, lat0, lat1] = sc.box, h = sc.step_deg;
  if (lon < lon0 - h / 2 || lon > lon1 + h / 2 || lat < lat0 - h / 2 || lat > lat1 + h / 2) return null;
  const nx = Math.round((lon1 - lon0) / h) + 1, ny = Math.round((lat1 - lat0) / h) + 1;
  const j = Math.min(nx - 1, Math.max(0, Math.round((lon - lon0) / h))), i = Math.min(ny - 1, Math.max(0, Math.round((lat - lat0) / h)));
  return { i, j, lat: lat0 + i * h, lon: lon0 + j * h };
}
// runs of a model that have a profile file for a valid time (UTC ms), newest first
function sndRunsFor(id, valid) {
  const mod = state.m.models.find((x) => x.id === id), out = [];
  if (!mod) return out;
  for (const r of mod.runs) {
    const h = (valid - tmMs(r.run)) / 3600e3;
    if (r.snd && Number.isInteger(h) && r.steps.includes(h)) out.push({ r, step: h });
  }
  return out.sort((a, b) => (a.r.run < b.r.run ? 1 : -1));
}
function sndResolve(S) {                       // which run each model shows at the window's valid time
  S.res = {};
  for (const sm of SND_MODELS) {
    const runs = sndRunsFor(sm.id, S.valid);
    let pick = runs.find((x) => x.r.run === S.run[sm.id]);
    if (!pick) pick = (S.mode === "pt" && runs.find((x) => x.r.run === S.prim.run)) || runs[0];
    S.res[sm.id] = { runs, pick: pick || null };
  }
}
function sndValids(S) {                        // valid times (UTC ms, ascending) the ◀ ▶ buttons and the slider move through
  if (S.mode === "stn") return (S.obsList || []).map(tmMs).sort((a, b) => a - b);
  // Every step of every run of the switched-on models, not only of the runs shown now: the list must not change while
  // stepping (it did when a model had no run at a 3-hourly time: the list shrank and the slider thumb went back and forth)
  const all = (onlyOn) => {
    const set = new Set();
    for (const sm of SND_MODELS) {
      const mod = onlyOn && !S.on[sm.id] ? null : state.m.models.find((x) => x.id === sm.id);
      if (mod) for (const r of mod.runs) if (r.snd) for (const h of r.steps) set.add(tmMs(r.run) + h * 3600e3);
    }
    return set;
  };
  let set = all(true);
  if (!set.size) set = all(false);                       // everything is switched off: keep the time buttons working
  if (!set.size) return [S.valid];
  return [...set].sort((a, b) => a - b);
}

// ---- the skew-T drawing (SVG). The view is a window on the (skewed temperature, ln p) plane: zoom, pan and the level
// buttons change the window and the SVG is drawn again, so labels, wind barbs and the clip stay where they are.
const SK = { W: 480, H: 520, L: 46, T: 26, PW: 300, PH: 440, PB: 1050, K: 24, BX0: 376, BDX: 36 };
const SK_DEF = { x0: -46, x1: 46, y0: Math.log(100), y1: Math.log(1050) };
const SK_LIM = { x0: -110, x1: 80, y0: Math.log(50), y1: Math.log(1060), minY: 0.1 };
const skX = (v, tc, p) => SK.L + (tc + SK.K * Math.log(SK.PB / p) - v.x0) / (v.x1 - v.x0) * SK.PW;
const skY = (v, p) => SK.T + (Math.log(p) - v.y0) / (v.y1 - v.y0) * SK.PH;
function barb(x, y, u, v) {                  // wind barb (kt): staff points to where the wind comes from
  const kt = Math.hypot(u, v) * 1.94384;
  if (kt < 2.5) return `<circle cx="${x}" cy="${y}" r="3" fill="none" stroke="currentColor"/>`;
  const dir = Math.atan2(-u, -v), len = 26, dx = Math.sin(dir), dy = -Math.cos(dir);
  const px = -dy, py = dx;                   // perpendicular (barbs on the clockwise side)
  let s = `<line x1="${x}" y1="${y}" x2="${x + dx * len}" y2="${y + dy * len}" stroke="currentColor" stroke-width="1.3"/>`;
  let n = Math.round(kt / 5) * 5, pos = len;
  const at = (d) => [x + dx * d, y + dy * d];
  while (n >= 50) { const [a, b] = at(pos), [c, d] = at(pos - 5); s += `<polygon points="${a},${b} ${a + px * 9},${b + py * 9} ${c},${d}" fill="currentColor"/>`; pos -= 7; n -= 50; }
  while (n >= 10) { const [a, b] = at(pos); s += `<line x1="${a}" y1="${b}" x2="${a + px * 9}" y2="${b + py * 9}" stroke="currentColor" stroke-width="1.3"/>`; pos -= 4; n -= 10; }
  if (n >= 5) { if (pos === len) pos -= 4; const [a, b] = at(pos); s += `<line x1="${a}" y1="${b}" x2="${a + px * 4.5}" y2="${b + py * 4.5}" stroke="currentColor" stroke-width="1.3"/>`; }
  return s;
}
let skAdi = null;                              // dry adiabats (every 10 K of potential temperature) and moist adiabats (labelled by their 1000 hPa temperature)
function skAdiabats() {
  if (skAdi) return skAdi;
  const dry = [], moist = [];
  for (let th = 250; th <= 470; th += 10) {
    const pts = [];
    for (let p = 1060; p >= 45; p -= 25) pts.push({ p, t: th * Math.pow(p / 1000, SM.Rd / SM.cp) });
    dry.push(pts);
  }
  for (let tc = -20; tc <= 40; tc += 4) {
    let p = 1000, t = tc + KT0;
    const pts = [{ p, t }];
    while (p > 45) {
      const np = Math.max(45, p - 20), h = np - p, k1 = moistSlope(p, t), k2 = moistSlope(p + h / 2, t + k1 * h / 2),
        k3 = moistSlope(p + h / 2, t + k2 * h / 2), k4 = moistSlope(np, t + k3 * h);
      t += h * (k1 + 2 * k2 + 2 * k3 + k4) / 6; p = np;
      pts.push({ p, t });
    }
    moist.push(pts);
  }
  skAdi = { dry, moist };
  return skAdi;
}
function skTicks(v) {                         // isobars: the usual ones, every 50 hPa when zoomed in, every 25 hPa closer still
  const span = v.y1 - v.y0, step = span < 0.5 ? 25 : span < 1.0 ? 50 : 0, out = [];
  if (!step) return [1000, 925, 850, 700, 500, 400, 300, 250, 200, 150, 100];
  for (let p = 1000; p >= 100; p -= step) out.push(p);
  return out;
}
function skPolys(v, pts, key, maxRatio) {     // polylines of one variable, broken where the levels are further apart than maxRatio
  const out = [], f = (n) => n.toFixed(1);
  let cur = [], prev = null;
  for (const q of pts) {
    if (q[key] == null) continue;
    if (prev && prev.p / q.p > maxRatio) { if (cur.length > 1) out.push(cur); cur = []; }
    cur.push(`${f(skX(v, q[key] - KT0, q.p))},${f(skY(v, q.p))}`);
    prev = q;
  }
  if (cur.length > 1) out.push(cur);
  return out;
}
function skewTSvg(list, S) {
  const v = S.view, f = (n) => n.toFixed(1), top = SK.T, bot = SK.T + SK.PH, pbot = Math.exp(v.y1);
  let s = `<svg viewBox="0 0 ${SK.W} ${SK.H}" role="img" aria-label="단열선도"><defs><clipPath id="sk-clip"><rect x="${SK.L}" y="${top}" width="${SK.PW}" height="${SK.PH}"/></clipPath></defs>`;
  s += `<rect x="${SK.L}" y="${top}" width="${SK.PW}" height="${SK.PH}" class="sk-bg"/><g clip-path="url(#sk-clip)">`;
  const stepT = v.x1 - v.x0 < 20 ? 2 : v.x1 - v.x0 < 45 ? 5 : 10;
  for (let tc = -150; tc <= 70; tc += stepT) s += `<line x1="${f(skX(v, tc, 1060))}" y1="${f(skY(v, 1060))}" x2="${f(skX(v, tc, 90))}" y2="${f(skY(v, 90))}" class="${tc === 0 ? "sk-zero" : "sk-iso"}"/>`;
  const adi = skAdiabats();
  for (const pts of adi.dry) for (const pl of skPolys(v, pts, "t", 99)) s += `<polyline points="${pl.join(" ")}" class="sk-dry"/>`;
  for (const pts of adi.moist) for (const pl of skPolys(v, pts, "t", 99)) s += `<polyline points="${pl.join(" ")}" class="sk-moist"/>`;
  const ticks = skTicks(v);
  for (const p of ticks) s += `<line x1="${SK.L}" y1="${f(skY(v, p))}" x2="${SK.L + SK.PW}" y2="${f(skY(v, p))}" class="sk-isobar"/>`;
  // CAPE area (one profile only): where the surface parcel is warmer than the air around it
  if (list.length === 1) {
    const sr = list[0], an = sr.an, env = [{ p: sr.pr.sp, t: sr.pr.t2 }, ...sr.pr.lev.map((l) => ({ p: l.p, t: l.t }))], area = [];
    for (const q of an.sb.path) { const te = interpLn(env, q.p, "t"); if (te != null && q.t > te && an.sb.lfc != null && q.p <= an.sb.lfc + 1e-6) area.push([q, te]); }
    if (area.length > 1) {
      const up = area.map(([q]) => `${f(skX(v, q.t - KT0, q.p))},${f(skY(v, q.p))}`), dn = area.slice().reverse().map(([q, te]) => `${f(skX(v, te - KT0, q.p))},${f(skY(v, q.p))}`);
      s += `<polygon points="${up.join(" ")} ${dn.join(" ")}" class="sk-cape"/>`;
    }
  }
  if (S.parcel) for (const sr of list) {
    const pp = sr.an.sb.path.map((q) => ({ p: q.p, t: q.t }));
    for (const pl of skPolys(v, pp, "t", 99)) s += `<polyline points="${pl.join(" ")}" class="sk-parcel" style="stroke:${sr.tcol}"/>`;
  }
  for (const sr of list) {                    // dew point first, so the temperature stays on top
    const gap = sr.obs ? 1.8 : 99, dash = sr.dash ? ` stroke-dasharray="${sr.dash}"` : "";
    for (const pl of skPolys(v, sr.pts, "td", gap)) s += `<polyline points="${pl.join(" ")}" class="sk-line${sr.obs ? " obs" : ""}" style="stroke:${sr.dcol}"${dash}/>`;
    for (const pl of skPolys(v, sr.pts, "t", 99)) s += `<polyline points="${pl.join(" ")}" class="sk-line${sr.obs ? " obs" : ""}" style="stroke:${sr.tcol}"${dash}/>`;
    if (!sr.obs) for (const q of sr.pts) {
      if (q.t != null) s += `<circle cx="${f(skX(v, q.t - KT0, q.p))}" cy="${f(skY(v, q.p))}" r="2.4" fill="${sr.tcol}"/>`;
      if (q.td != null) s += `<circle cx="${f(skX(v, q.td - KT0, q.p))}" cy="${f(skY(v, q.p))}" r="2.4" fill="${sr.dcol}"/>`;
    }
  }
  s += `</g>`;
  if (list.length === 1) {
    const l = list[0].an.sb.lcl, y = l && skY(v, l.p);
    if (l && l.p < list[0].pr.sp && y > top && y < bot) s += `<line x1="${SK.L}" y1="${f(y)}" x2="${SK.L + 26}" y2="${f(y)}" class="sk-lcl"/><text x="${SK.L + 29}" y="${f(y + 4)}" class="sk-lbl">LCL</text>`;
  }
  for (const p of ticks) { const y = skY(v, p); if (y > top - 2 && y < bot + 2) s += `<text x="${SK.L - 5}" y="${f(y + 4)}" class="sk-lbl" text-anchor="end">${p}</text>`; }
  for (let tc = -150; tc <= 70; tc += stepT) {                  // temperature scale along the bottom edge of the window
    const x = skX(v, tc, pbot);
    if (x >= SK.L - 1 && x <= SK.L + SK.PW + 1) s += `<text x="${f(x)}" y="${bot + 15}" class="sk-lbl" text-anchor="middle">${tc}</text>`;
  }
  s += `<text x="${SK.L + SK.PW / 2}" y="${bot + 33}" class="sk-lbl" text-anchor="middle">기온 (°C · 선은 오른쪽으로 기울어 있어요, 아래 눈금 기준)</text>`;
  s += `<text x="${SK.L - 30}" y="${top - 8}" class="sk-lbl">hPa</text><text x="${SK.BX0 - 14}" y="${top - 14}" class="sk-lbl">바람(kt)</text>`;
  (S.all.length ? S.all : list).forEach((sr, ci) => {     // wind barbs, one column per switched-on profile (kept even without data), thinned to one per 20 px
    const x = SK.BX0 + ci * SK.BDX;
    s += `<text x="${x}" y="${top - 3}" class="sk-lbl" text-anchor="middle" style="fill:${sr.tcol}">${sr.name}</text>`;
    let last = -1e9;
    for (const q of sr.pts || []) {
      if (q.u == null) continue;
      const y = skY(v, q.p);
      if (y < top + 6 || y > bot - 2 || Math.abs(y - last) < 20) continue;
      last = y;
      s += `<g class="sk-barb" style="color:${sr.tcol}">${barb(x, y, q.u, q.v)}</g>`;
    }
  });
  return s + "</svg>";
}
function sndClamp(v) {
  const ys = v.y1 - v.y0, xs = v.x1 - v.x0;
  if (v.y0 < SK_LIM.y0) { v.y0 = SK_LIM.y0; v.y1 = v.y0 + ys; }
  if (v.y1 > SK_LIM.y1) { v.y1 = SK_LIM.y1; v.y0 = v.y1 - ys; }
  if (v.x0 < SK_LIM.x0) { v.x0 = SK_LIM.x0; v.x1 = v.x0 + xs; }
  if (v.x1 > SK_LIM.x1) { v.x1 = SK_LIM.x1; v.x0 = v.x1 - xs; }
}
function sndDraw() {                          // the chart again from the loaded profiles (zoom / pan: no new download)
  const S = state.snd;
  if (!S || S.raf) return;
  S.raf = requestAnimationFrame(() => {
    S.raf = 0;
    if (state.snd === S) $("snd-chart").innerHTML = S.list.length ? skewTSvg(S.list, S) : `<div class="snd-empty">${S.empty || ""}</div>`;
  });
}
function sndZoom(factor, fx = 0.5, fy = 0.5) {   // fx, fy: the fixed point as a fraction of the plot (0..1)
  const S = state.snd;
  if (!S) return;
  const v = S.view, xs = v.x1 - v.x0, ys = v.y1 - v.y0, nys = Math.min(SK_LIM.y1 - SK_LIM.y0, Math.max(SK_LIM.minY, ys / factor)), k = nys / ys;
  const px = v.x0 + fx * xs, py = v.y0 + fy * ys;
  v.x1 = px + (1 - fx) * xs * k; v.x0 = px - fx * xs * k; v.y1 = py + (1 - fy) * nys; v.y0 = py - fy * nys;
  sndClamp(v);
  sndDraw();
}
function sndPan(dx, dy) {                     // dx, dy: fractions of the plot (right / down)
  const S = state.snd;
  if (!S) return;
  const v = S.view, xs = v.x1 - v.x0, ys = v.y1 - v.y0;
  v.x0 += dx * xs; v.x1 += dx * xs; v.y0 += dy * ys; v.y1 += dy * ys;
  sndClamp(v);
  sndDraw();
}
function sndGestures(box) {                   // wheel, drag and pinch on the chart
  const pts = new Map();
  const geom = () => { const sv = box.querySelector("svg"); if (!sv) return null; const r = sv.getBoundingClientRect(); return { r, k: r.width / SK.W }; };
  const frac = (g, cx, cy) => [Math.min(1, Math.max(0, ((cx - g.r.left) / g.k - SK.L) / SK.PW)), Math.min(1, Math.max(0, ((cy - g.r.top) / g.k - SK.T) / SK.PH))];
  box.addEventListener("wheel", (e) => {
    const g = geom();
    if (!g || !state.snd) return;
    e.preventDefault();
    const [fx, fy] = frac(g, e.clientX, e.clientY);
    sndZoom(Math.exp(-e.deltaY * 0.0015), fx, fy);
  }, { passive: false });
  box.addEventListener("pointerdown", (e) => { box.setPointerCapture(e.pointerId); pts.set(e.pointerId, { x: e.clientX, y: e.clientY }); });
  box.addEventListener("pointermove", (e) => {
    const old = pts.get(e.pointerId), g = geom();
    if (!old || !g || !state.snd) return;
    const before = [...pts.values()].map((p) => ({ ...p }));
    pts.set(e.pointerId, { x: e.clientX, y: e.clientY });
    if (pts.size === 1) sndPan(-(e.clientX - old.x) / g.k / SK.PW, -(e.clientY - old.y) / g.k / SK.PH);
    else if (pts.size === 2) {
      const now = [...pts.values()], d0 = Math.hypot(before[0].x - before[1].x, before[0].y - before[1].y), d1 = Math.hypot(now[0].x - now[1].x, now[0].y - now[1].y);
      const [fx, fy] = frac(g, (now[0].x + now[1].x) / 2, (now[0].y + now[1].y) / 2);
      if (d0 > 4) sndZoom(d1 / d0, fx, fy);
    }
  });
  let lastTap = 0;
  const up = (e) => {
    const was = pts.size;
    pts.delete(e.pointerId);
    if (e.pointerType === "touch" && was === 1 && e.type === "pointerup") {       // double tap: back to the first view
      const now = Date.now();
      if (now - lastTap < 350 && state.snd) { Object.assign(state.snd.view, SK_DEF); sndDraw(); lastTap = 0; } else lastTap = now;
    }
  };
  box.addEventListener("pointerup", up);
  box.addEventListener("pointercancel", up);
  box.addEventListener("dblclick", () => { if (state.snd) { Object.assign(state.snd.view, SK_DEF); sndDraw(); } });
}

// ---- the instability numbers, in words for non-experts
const SND_CLS = ["ok", "low", "mid", "high"];
const rateCape = (v) => (v < 100 ? 0 : v < 1000 ? 1 : v < 2500 ? 2 : 3);
const rateLi = (v) => (v >= 0 ? 0 : v > -3 ? 1 : v > -6 ? 2 : 3);
const rateSsi = (v) => (v > 3 ? 0 : v > 0 ? 1 : v > -3 ? 2 : 3);
const rateK = (v) => (v < 20 ? 0 : v < 30 ? 1 : v < 35 ? 2 : 3);
const rateTt = (v) => (v < 44 ? 0 : v < 50 ? 1 : v < 55 ? 2 : 3);
const SND_ROWS = [                            // id, name (the value and its colour come from the analysis)
  ["cape", "CAPE"],
  ["mu", "CAPE 최대층"],
  ["cin", "CIN"],
  ["li", "LI"],
  ["ssi", "SSI"],
  ["k", "K 지수"],
  ["tt", "TT"],
];
function sndIndexCells(an) {                  // {id: {text, cls}} of one analysis
  const n0 = (v, d = 0) => v.toFixed(d), out = {};
  out.cape = { text: `${n0(an.cape)} J/kg`, cls: rateCape(an.cape) };
  out.mu = { text: `${n0(an.mu.cape)} J/kg`, cls: rateCape(an.mu.cape), show: an.mu.cape > an.cape + 50 };
  out.cin = { text: an.cin ? `${n0(an.cin)} J/kg` : "없음", cls: an.cape < 100 || an.cin < -100 ? 0 : an.cin < -25 ? 1 : 2 };
  if (an.li != null) out.li = { text: `${n0(an.li, 1)} °C`, cls: rateLi(an.li) };
  if (an.ssi != null) out.ssi = { text: `${n0(an.ssi, 1)} °C`, cls: rateSsi(an.ssi) };
  if (an.k != null) out.k = { text: n0(an.k, 1), cls: rateK(an.k) };
  if (an.tt != null) out.tt = { text: n0(an.tt, 1), cls: rateTt(an.tt) };
  return out;
}
function sndExtras(pr, an) {
  const out = [];
  out.push(["구름 바닥(LCL)", `약 ${Math.round(an.lclAgl / 10) * 10} m`]);
  if (an.frz) out.push(["0 °C 층 높이", an.frz.ground ? "지면 이하" : `약 ${Math.round(an.frz.gpm / 10) * 10} m`]);
  if (an.lapse != null) out.push(["기온감률 850–500", `${an.lapse.toFixed(1)} °C/km`]);
  if (an.shear != null) out.push(["바람 차 지상–500", `${an.shear.toFixed(0)} m/s`]);
  if (an.zsfc != null) out.push(["지면 높이", `${Math.round(an.zsfc)} m`]);
  out.push(["지면 기압", `${pr.sp.toFixed(0)} hPa`]);
  return out;
}
function sndSummary(an) {
  const lv = Math.max(rateCape(an.cape), an.li != null ? rateLi(an.li) : 0, an.k != null ? rateK(an.k) : 0);
  const txt = ["이 시각·지점의 공기는 안정한 편이라 소나기·뇌우가 생기기 어려워요.",
    "조금 불안정해요. 다른 조건(전선·수증기)이 있으면 소나기가 생길 수 있어요.",
    "불안정해요. 소나기나 뇌우가 생길 여지가 있어요.",
    "매우 불안정해요. 강한 소나기·뇌우가 생길 수 있는 환경이에요."][lv];
  return { lv, txt };
}
const SND_EX = ["구름 바닥(LCL)", "0 °C 층 높이", "기온감률 850–500", "바람 차 지상–500", "지면 높이", "지면 기압"];
function sndTable(all) {                      // one column per switched-on profile (also one without data), every row always there: the layout never jumps
  const cells = all.map((sr) => (sr.err ? {} : sndIndexCells(sr.an))), ex = all.map((sr) => (sr.err ? {} : Object.fromEntries(sndExtras(sr.pr, sr.an))));
  const col = (sr) => (sr.obs ? "var(--ink)" : sr.tcol);
  let h = `<div class="snd-tbl" style="--n:${all.length}"><div class="snd-row snd-head"><div></div>${all.map((sr) => `<div class="snd-colh" style="color:${col(sr)}">${sr.name}</div>`).join("")}</div>`;
  for (const [id, name] of SND_ROWS) {
    h += `<div class="snd-row"><div class="snd-name">${name}</div>${cells.map((c) => (c[id] ? `<div class="snd-val c${c[id].cls}">${c[id].text}</div>` : `<div class="snd-val">–</div>`)).join("")}</div>`;
  }
  h += `<div class="snd-row snd-xhead"><div class="snd-name">그 밖의 값</div></div>`;
  for (const k of SND_EX) h += `<div class="snd-row snd-ex"><div>${k}</div>${ex.map((e) => `<div class="snd-xv">${e[k] ?? "–"}</div>`).join("")}</div>`;
  return h + "</div>";
}

// ---- the window
const snd = { lon: null, lat: null, domain: null };
function sndOpen(mode, pt) {                  // from a click on the picture (mode "pt") or from the 고층 지점 button
  const av = sndAvailable();
  if (!av) return;
  stop();
  const S = {
    sc: av.sc, mode, pt: pt || null, prim: { id: av.mod.id, run: av.r.run }, valid: tmMs(av.r.run) + state.step * 3600e3, ptValid: null,
    on: { ifs: av.mod.id === "ifs", aifs: av.mod.id === "aifs", gfs: av.mod.id === "gfs" }, run: {}, res: {}, stn: null, stnList: [], obsList: null, obsTm: null, obsOn: true,
    view: { ...SK_DEF }, parcel: true, seq: 0, raf: 0, list: [], all: [], empty: "",
  };
  state.snd = S;
  snd.domain = av.domain;
  snd.lon = pt ? pt.lon : null; snd.lat = pt ? pt.lat : null;
  sndRefresh();
  if (!$("snd-dlg").open) $("snd-dlg").showModal();
  sndUpdate();
}
const SND_DEFAULT_STN = "47135";
async function sndStnPrep(S) {                // station list and observation time of the 고층 지점 tab
  const idx = await sondeIndex();
  if (state.snd !== S) return;
  S.idx = idx;
  S.stnList = Object.keys(idx.obs).filter((id) => idx.obs[id].length && idx.stations[id] && sndCell(S.sc, idx.stations[id].lon, idx.stations[id].lat))
    .sort((a, b) => idx.stations[a].ko.localeCompare(idx.stations[b].ko, "ko"));
  if (!S.stnList.length) { S.stn = null; S.obsList = []; S.obsTm = null; return; }
  if (!S.stn || !S.stnList.includes(S.stn)) {
    // vehicle (차량) stations are not always on air: never the default. Opened from the 🎈 button: 47135 (청주).
    const fixed = S.stnList.filter((id) => !/차량/.test(idx.stations[id].ko));
    let best = (S.pt ? null : fixed.includes(SND_DEFAULT_STN) ? SND_DEFAULT_STN : null) || (fixed[0] || S.stnList[0]), bd = 1e9;
    if (S.pt) for (const id of fixed.length ? fixed : S.stnList) {      // the station nearest to the clicked point
      const st = idx.stations[id], d = Math.hypot((st.lon - S.pt.lon) * Math.cos(S.pt.lat * D2R), st.lat - S.pt.lat);
      if (d < bd) { bd = d; best = id; }
    }
    S.stn = best; S.obsTm = null;
  }
  S.obsList = idx.obs[S.stn];                    // newest first
  if (!S.obsTm || !S.obsList.includes(S.obsTm)) {
    S.obsTm = S.obsList.reduce((a, b) => (Math.abs(tmMs(b) - S.valid) < Math.abs(tmMs(a) - S.valid) ? b : a), S.obsList[0]);
  }
  S.valid = tmMs(S.obsTm);
}
function sndCellNow(S) {
  if (S.mode === "stn") { const st = S.idx && S.stn && S.idx.stations[S.stn]; return st ? sndCell(S.sc, st.lon, st.lat) : null; }
  return S.pt;
}
function sndRenderHead(S) {                   // title, tabs, station pickers and the model buttons with their run selects
  const valid = new Date(S.valid), cell = sndCellNow(S);
  document.querySelectorAll("#snd-tabs button").forEach((b) => b.setAttribute("aria-selected", String(b.dataset.mode === S.mode)));
  $("snd-stn").hidden = S.mode !== "stn";
  let where = "";
  if (S.mode === "stn") {
    const st = S.idx && S.stn && S.idx.stations[S.stn];
    where = st ? `${st.ko}(${S.stn}) 고층 관측` + (cell ? ` · 모델은 가장 가까운 격자점` : "") : "";
  } else where = cell ? `${cell.lat.toFixed(2)}°N ${cell.lon.toFixed(2)}°E 에서 가장 가까운 격자점` : "";
  $("snd-sub").textContent = where;
  const sv = $("snd-valid");                    // the time over the playback bar, like the time card of the main view
  sv.textContent = fmtKst(valid);
  const badge = shiftBadge(valid);
  if (badge) sv.append(badge);
  const u = document.createElement("small");
  u.textContent = ` ${fmtUtc(valid)}`;
  sv.append(u);
  const v = sndValids(S);
  $("snd-prev").disabled = !v.some((x) => x < S.valid);
  $("snd-next").disabled = !v.some((x) => x > S.valid);
  const sl = $("snd-slider"), at = v.findIndex((x) => x >= S.valid);
  sl.max = String(Math.max(0, v.length - 1)); sl.value = String(at < 0 ? v.length - 1 : at); sl.disabled = v.length < 2;
  if (S.mode === "stn") {
    const idx = S.idx || { stations: {}, obs: {} };
    $("snd-stn-sel").innerHTML = S.stnList.map((id) => `<option value="${id}"${id === S.stn ? " selected" : ""}>${idx.stations[id].ko} (${id})</option>`).join("");
    $("snd-obs-sel").innerHTML = (S.obsList || []).map((tm) => { const d = new Date(tmMs(tm)); return `<option value="${tm}"${tm === S.obsTm ? " selected" : ""}>${fmtKst(d)} · ${fmtUtc(d)}</option>`; }).join("");
    $("snd-stn-sel").disabled = $("snd-obs-sel").disabled = !S.stnList.length;
    $("snd-stn-msg").textContent = S.stnList.length ? "" : "고층 관측 자료가 아직 없어요.";
  }
  let h = SND_MODELS.map((sm) => {
    const res = S.res[sm.id], on = S.on[sm.id];
    const opts = res.runs.length
      ? res.runs.map((x) => `<option value="${x.r.run}"${res.pick && x.r.run === res.pick.r.run ? " selected" : ""}>${tmDay(x.r.run)}</option>`).join("")
      : `<option>없음</option>`;
    return `<div class="snd-ser${on ? " on" : ""}"><button type="button" class="snd-tog" data-tog="${sm.id}" aria-pressed="${on}"><i style="background:${sm.t}"></i><i style="background:${sm.td}"></i>${sm.name}</button>`
      + `<select data-run="${sm.id}" aria-label="${sm.name} 발표 런"${on && res.runs.length ? "" : " disabled"}>${opts}</select></div>`;
  }).join("");
  if (S.mode === "stn") h += `<div class="snd-ser${S.obsOn ? " on" : ""}"><button type="button" class="snd-tog" data-tog="obs" aria-pressed="${S.obsOn}"><i style="background:${SND_OBS.t}"></i><i style="background:${SND_OBS.td}"></i>관측</button></div>`;
  $("snd-series").innerHTML = h;
}
async function sndUpdate() {                  // (re)load what the window shows
  const S = state.snd;
  if (!S) return;
  const seq = ++S.seq;
  sndResolve(S);
  if (S.mode === "stn") { await sndStnPrep(S); if (state.snd !== S || seq !== S.seq) return; sndResolve(S); }
  sndRenderHead(S);
  const cell = sndCellNow(S);
  if (S.mode === "stn" && cell) { S.pt = cell; snd.lon = cell.lon; snd.lat = cell.lat; sndRefresh(); }     // the clicked point follows the station
  S.list = []; S.all = [];
  if (!cell) {
    S.empty = S.mode === "stn" ? "고를 수 있는 고층 관측소가 없어요." : "지도의 점선 상자 안을 눌러 지점을 고르면 여기에 나와요.";
    $("snd-sum").innerHTML = ""; $("snd-idx").innerHTML = "";
    sndDraw();
    return;
  }
  $("snd-body").classList.add("busy");
  const jobs = [];
  for (const sm of SND_MODELS) {
    if (!S.on[sm.id]) continue;
    const pick = S.res[sm.id].pick;
    jobs.push((async () => {
      const gone = { key: sm.id, name: sm.name, tcol: sm.t, dcol: sm.td, err: "" };
      if (!pick) return { ...gone, err: `이 시각 자료가 없어요${sm.id !== "ifs" ? ` (${sm.name}는 6시간 간격)` : ""}` };
      try {
        const pr = sndProfile(S.sc, await sndLoad(sm.id, pick.r.run, pick.step, pick.r), cell.i, cell.j);
        if (!pr) throw new Error("no data");
        return { key: sm.id, name: sm.name, tcol: sm.t, dcol: sm.td, dash: sm.dash, pts: [{ p: pr.sp, t: pr.t2, td: pr.td2, u: pr.u10, v: pr.v10 }, ...pr.lev], pr, an: analyse(pr) };
      } catch (e) { console.warn("단열선도", e); return { ...gone, err: "불러오지 못했어요" }; }
    })());
  }
  if (S.mode === "stn" && S.obsOn && S.stn && S.obsTm) {
    jobs.push((async () => {
      try {
        const b = sondeBuild(await sondeLoad(S.stn, S.obsTm), S.sc.levels);
        if (!b) throw new Error("no data");
        return { key: "obs", name: SND_OBS.name, tcol: SND_OBS.t, dcol: SND_OBS.td, dash: "", obs: true, pts: b.pts, pr: b.pr, an: analyse(b.pr) };
      } catch (e) { console.warn("고층 관측", e); return { key: "obs", name: SND_OBS.name, tcol: SND_OBS.t, dcol: SND_OBS.td, obs: true, err: "아직 올라오지 않았거나 불러오지 못했어요" }; }
    })());
  }
  const out = await Promise.all(jobs);
  if (state.snd !== S || seq !== S.seq) return;
  S.all = out;
  S.list = out.filter((x) => !x.err);
  S.empty = out.filter((x) => x.err).map((x) => `${x.name}: ${x.err}`).join(" · ") || "켜진 자료가 없어요. 위의 버튼을 눌러 켜 보세요.";
  $("snd-body").classList.remove("busy");
  const col = (sr) => (sr.obs ? "var(--ink)" : sr.tcol);
  $("snd-sum").innerHTML = out.map((sr) => {
    const m = sr.err ? null : sndSummary(sr.an);
    return `<div class="snd-sum ${m ? "c" + m.lv : "cx"}"><b style="color:${col(sr)}">${sr.name}</b> ${m ? m.txt : sr.err}</div>`;
  }).join("");
  $("snd-idx").innerHTML = out.length ? sndTable(out) : "";
  sndDraw();
}
function sndMove(d) {
  const S = state.snd;
  if (!S) return;
  const v = sndValids(S), nv = d > 0 ? v.find((x) => x > S.valid) : [...v].reverse().find((x) => x < S.valid);
  if (nv == null) return;
  S.valid = nv;
  if (S.mode === "stn") S.obsTm = (S.obsList || []).find((tm) => tmMs(tm) === nv) || S.obsTm;
  return sndUpdate();
}
function sndWire() {                          // the window's buttons
  const S = () => state.snd;
  $("snd-close").onclick = () => $("snd-dlg").close();
  $("snd-prev").onclick = () => { sndMove(-1); };
  $("snd-next").onclick = () => { sndMove(1); };
  $("snd-slider").oninput = (e) => {
    const s = S();
    if (!s) return;
    const v = sndValids(s), nv = v[+e.target.value];
    if (nv == null || nv === s.valid) return;
    s.valid = nv;
    if (s.mode === "stn") s.obsTm = (s.obsList || []).find((tm) => tmMs(tm) === nv) || s.obsTm;
    sndUpdate();
  };
  $("snd-open").onclick = () => sndOpen("stn", null);
  for (const ev of ["pointerdown", "pointerup"]) $("snd-open").addEventListener(ev, (e) => e.stopPropagation());     // not a tap on the picture
  $("snd-zin").onclick = () => sndZoom(1.4);
  $("snd-zout").onclick = () => sndZoom(1 / 1.4);
  $("snd-up").onclick = () => sndPan(0, -0.3);
  $("snd-down").onclick = () => sndPan(0, 0.3);
  $("snd-reset").onclick = () => { if (S()) { Object.assign(S().view, SK_DEF); sndDraw(); } };
  $("snd-tabs").addEventListener("click", (e) => {
    const b = e.target.closest("button[data-mode]"), s = S();
    if (!b || !s || b.dataset.mode === s.mode) return;
    if (s.mode === "pt") s.ptValid = s.valid;
    s.mode = b.dataset.mode;
    if (s.mode === "pt" && s.ptValid != null) s.valid = s.ptValid;
    sndUpdate();
  });
  $("snd-series").addEventListener("click", (e) => {
    const b = e.target.closest("button[data-tog]"), s = S();
    if (!b || !s) return;
    const id = b.dataset.tog, key = id === "obs" ? "obsOn" : null, now = key ? s.obsOn : s.on[id];
    if (key) s.obsOn = !now; else s.on[id] = !now;
    sndUpdate();
  });
  $("snd-series").addEventListener("change", (e) => {
    const sel = e.target.closest("select[data-run]"), s = S();
    if (!sel || !s) return;
    s.run[sel.dataset.run] = sel.value;
    sndUpdate();
  });
  $("snd-stn-sel").onchange = (e) => { const s = S(); if (s) { s.stn = e.target.value; s.obsTm = null; sndUpdate(); } };
  $("snd-obs-sel").onchange = (e) => { const s = S(); if (s) { s.obsTm = e.target.value; s.valid = tmMs(s.obsTm); sndUpdate(); } };
  sndGestures($("snd-chart"));
  $("snd-dlg").addEventListener("close", () => { state.snd = null; snd.lon = snd.lat = null; sndRefresh(); });
}
function toast(msg) {
  const t = $("toast");
  t.textContent = msg;
  t.hidden = false;
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => { t.hidden = true; }, 3500);
}
function onPictureTap(cx, cy) {                // a click / tap on the picture
  const av = sndAvailable();
  if (!av) return;
  const pic = pictureRect();
  if (!pic) return;
  const fx = (cx - pic.ox) / pic.iw, fy = (cy - pic.oy) / pic.ih;
  const [ax, ay, aw, ah] = av.map.ax;
  const u = (fx * av.map.w - ax) / aw, v = (fy * av.map.h - ay) / ah;
  if (fx < 0 || fx > 1 || fy < 0 || fy > 1 || u < 0 || u > 1 || v < 0 || v > 1) return;
  const { lon, lat } = mapToLonLat(av.map, u, v), cell = sndCell(av.sc, lon, lat);
  if (!cell) {
    toast("점선 상자(한국 근처) 안을 눌러 주세요. 거기에서만 단열선도를 볼 수 있어요.");
    return;
  }
  sndOpen("pt", cell);
}
function sndRefresh() {                        // cursor hint, the 고층 지점 button and the marker of the chosen point on the picture
  const av = sndAvailable(), viewer = $("viewer"), mk = $("snd-marker");
  viewer.classList.toggle("snd", !!av);
  $("snd-hint").hidden = !av;
  $("snd-open").hidden = !av;
  if (!av || snd.lon == null || snd.domain !== av.domain) { mk.hidden = true; return; }
  const pic = pictureRect();
  if (!pic) { mk.hidden = true; return; }
  const m = lonLatToMap(av.map, snd.lon, snd.lat), [ax, ay, aw, ah] = av.map.ax;
  const fx = (ax + m.u * aw) / av.map.w, fy = (ay + m.v * ah) / av.map.h;
  const x = pic.ox + fx * pic.iw - pic.r.left, y = pic.oy + fy * pic.ih - pic.r.top;
  mk.style.left = `${(x / pic.r.width * 100).toFixed(2)}%`;
  mk.style.top = `${(y / pic.r.height * 100).toFixed(2)}%`;
  mk.hidden = false;
}

// ------------------------------------------------------------------ pinch / pan / double-tap zoom
function enableZoom(viewer, layer, onTap) {
  const pts = new Map();
  let s = 1, x = 0, y = 0, start = null, lastTap = 0, down = null, tapTimer = null;
  const apply = () => {
    const w = viewer.clientWidth, h = viewer.clientHeight;
    s = Math.min(5, Math.max(1, s));
    x = Math.min(0, Math.max(w - w * s, x));
    y = Math.min(0, Math.max(h - h * s, y));
    layer.style.transform = `translate(${x}px, ${y}px) scale(${s})`;
  };
  const reset = () => { s = 1; x = 0; y = 0; apply(); };
  viewer.addEventListener("pointerdown", (e) => {
    viewer.setPointerCapture(e.pointerId);
    pts.set(e.pointerId, { x: e.clientX, y: e.clientY });
    start = snapshot();
    if (tapTimer) { clearTimeout(tapTimer); tapTimer = null; }       // a second tap: zoom, not a click
    down = pts.size === 1 ? { x: e.clientX, y: e.clientY, t: Date.now(), moved: false } : null;
    const now = Date.now();
    if (pts.size === 1 && now - lastTap < 300) {         // double tap
      const r = viewer.getBoundingClientRect();
      if (s > 1) reset(); else { const px = e.clientX - r.left, py = e.clientY - r.top; s = 2.5; x = px - px * s; y = py - py * s; apply(); }
    }
    lastTap = now;
  });
  const end = (e) => { pts.delete(e.pointerId); start = snapshot(); };
  viewer.addEventListener("pointerup", (e) => {
    if (onTap && down && !down.moved && Date.now() - down.t < 500 && Math.hypot(e.clientX - down.x, e.clientY - down.y) < 6) {
      const cx = e.clientX, cy = e.clientY;
      tapTimer = setTimeout(() => { tapTimer = null; onTap(cx, cy); }, 300);   // after the double-tap window
    }
    down = null;
    end(e);
  });
  viewer.addEventListener("pointercancel", end);
  viewer.addEventListener("pointermove", (e) => {
    if (!pts.has(e.pointerId)) return;
    if (down && Math.hypot(e.clientX - down.x, e.clientY - down.y) >= 6) down.moved = true;
    const was = pts.get(e.pointerId);
    pts.set(e.pointerId, { x: e.clientX, y: e.clientY });
    if (pts.size === 1 && s <= 1) {                  // not zoomed: a drag scrolls the page (or the sheet)
      (viewer.closest("dialog") || document.scrollingElement).scrollBy(0, was.y - e.clientY);
      return;
    }
    const cur = snapshot();
    if (!start) return;
    if (pts.size === 1 && s > 1) { x = start.x + (cur.cx - start.cx); y = start.y + (cur.cy - start.cy); apply(); }
    if (pts.size === 2 && start.d > 0) {
      const r = viewer.getBoundingClientRect();
      const ns = start.s * (cur.d / start.d);
      const cx = start.cx - r.left, cy = start.cy - r.top;
      x = cx - (cx - start.x) * (ns / start.s) + (cur.cx - start.cx);
      y = cy - (cy - start.y) * (ns / start.s) + (cur.cy - start.cy);
      s = ns; apply();
    }
  });
  const zoomAt = (f, px, py) => {
    const ns = Math.min(5, Math.max(1, s * f));
    x = px - (px - x) * (ns / s); y = py - (py - y) * (ns / s); s = ns; apply();
  };
  viewer.addEventListener("wheel", (e) => {          // desktop: the wheel over the picture zooms (the page scrolls on the right side)
    e.preventDefault();
    const r = viewer.getBoundingClientRect();
    zoomAt(e.deltaY < 0 ? 1.2 : 1 / 1.2, e.clientX - r.left, e.clientY - r.top);
  }, { passive: false });
  const btns = document.createElement("div");        // PC: big zoom buttons (shown by CSS on wide screens only)
  btns.className = "zoom-btns";
  [["＋", "확대", () => zoomAt(1.5, viewer.clientWidth / 2, viewer.clientHeight / 2)],
   ["－", "축소", () => zoomAt(1 / 1.5, viewer.clientWidth / 2, viewer.clientHeight / 2)],
   ["↺", "원래 크기", reset]].forEach(([t, label, fn]) => {
    const b = document.createElement("button");
    b.type = "button"; b.textContent = t; b.title = label; b.setAttribute("aria-label", label);
    b.onclick = fn;
    btns.append(b);
  });
  btns.addEventListener("pointerdown", (e) => e.stopPropagation());
  (viewer.id === "viewer" ? viewer.parentElement : viewer).append(btns);   // main picture: buttons beside it, not over it
  function snapshot() {
    const p = [...pts.values()];
    const cx = p.reduce((a, q) => a + q.x, 0) / (p.length || 1);
    const cy = p.reduce((a, q) => a + q.y, 0) / (p.length || 1);
    const d = p.length === 2 ? Math.hypot(p[0].x - p[1].x, p[0].y - p[1].y) : 0;
    return { s, x, y, cx, cy, d };
  }
  return reset;
}

// ------------------------------------------------------------------ 검증 tab (owner 2026-12-22)
// verify/index.json (render/verify.py, ~4 times a day): 3-hourly series (x 10) of the ASOS observations and of each model's
// forecast 1 / 2 / 3 days ahead at the graph cities. The scores are worked out here. AIFS has 6-hourly steps only, so every
// model is scored at 03 / 09 / 15 / 21 KST, and at the times that all of them have.
const VF_MODELS = [["ifs", "IFS", ""], ["aifs", "AIFS", "7 4"], ["gfs", "GFS", "2 3"], ["kimr", "KIM", "9 3 2 3"]];
const VF_VARS = [["t", "기온", "℃", "높게", "낮게"], ["h", "습도", "%p", "높게", "낮게"], ["p", "해면기압", "hPa", "높게", "낮게"], ["r", "강수", "mm", "많게", "적게"]];
const VF_LEADS = [["1", "1일 전 예보"], ["2", "2일 전 예보"], ["3", "3일 전 예보"]];
const VF_CITIES = CHIPS.filter(([id]) => id.startsWith("plume_")).map(([id, name]) => [id.slice(6), name]);
const VF_MIN = 8;            // fewer common times than this (2 days): no scores yet
const VF_WET = 10;           // 강수: 1 mm (x 10) or more in the 6 h ending at the time counts as rain
const VF_WET_MIN = 4;        // fewer rainy times than this (observed or forecast): too few to compare
const VF_SHARE = 0.7;        // a model with fewer forecasts than this share of the best-covered one is listed apart
const vf = { data: null, off: new Set() };
["city", "var", "lead"].forEach((k) => { vf[k] = localStorage.getItem("vf_" + k); });
async function loadVerif() {
  const d = await fetchJson("verify/index.json");
  if (!d || !vf.data || d.times[0] !== vf.data.times[0]) vf.win = null;      // other valid times: show the whole period again
  if (d) {                                       // 강수 is missing in files written before 2026-12-24
    const none = d.times.map(() => null);
    [d.obs, ...Object.values(d.fc).flatMap((x) => Object.values(x))].forEach((s) => Object.values(s).forEach((c) => { c.r = c.r || none; }));
  }
  vf.data = d;
  renderVerif();
}
function openVerif() {
  if (state.verif) return;
  stop();
  state.verif = true;
  document.body.classList.add("verif");
  $("verif").hidden = false;
  setStatus("");
  updateModels();
  renderVerif();
  loadVerif();
}
function closeVerif() {
  state.verif = false;
  document.body.classList.remove("verif");
  $("verif").hidden = true;
  updateModels();
  render();
}
// Scores of one city, element and lead: [{id, name, n, mae, bias, few}], best first; `few` ones last, unranked.
function verifScores(d, city, v, lead) {
  const obs = ((d.obs[city] || {})[v]) || [];
  const lastObs = obs.reduce((a, x, i) => (x === null ? a : i), -1);
  const first = lastObs - d.days * 8 + 1;                       // 8 times a day
  const at = d.times.map((t, i) => i).filter((i) => i >= first && i <= lastObs && obs[i] !== null && +d.times[i].slice(8) % 6 === 3);
  const all = VF_MODELS.map(([id, name]) => {
    const s = (((d.fc[id] || {})[lead] || {})[city] || {})[v] || [];
    return { id, name, s, at: at.filter((i) => s[i] !== null && s[i] !== undefined) };
  }).filter((m) => m.at.length);
  const most = Math.max(0, ...all.map((m) => m.at.length));
  const main = all.filter((m) => m.at.length >= VF_SHARE * most);
  const common = at.filter((i) => main.every((m) => m.at.includes(i)));
  return all.map((m) => {
    const few = !main.includes(m), use = few ? m.at : common;
    const e = use.map((i) => (m.s[i] - obs[i]) / 10);
    const mean = (a) => a.reduce((x, y) => x + y, 0) / a.length;
    const rain = (t) => use.filter((i) => t(m.s[i] >= VF_WET, obs[i] >= VF_WET)).length;
    const hit = rain((f, o) => f && o), miss = rain((f, o) => !f && o), false_ = rain((f, o) => f && !o);
    return { id: m.id, name: m.name, n: e.length, few, days: use.map((i) => d.times[i].slice(0, 8)), abs: e.map(Math.abs),
      hit, miss, false_, csi: hit + miss + false_ ? hit / (hit + miss + false_) : null, mae: e.length ? mean(e.map(Math.abs)) : null, bias: e.length ? mean(e) : null };
  }).filter((m) => m.n).sort((a, b) => a.few - b.few || (v === "r" ? (b.csi || 0) - (a.csi || 0) : 0) || a.mae - b.mae);
}
// Is a really better than b (both at the same times)? The errors of one day go together, so the daily means of the difference
// are compared: at least 4 days, and a mean beyond 2.5 standard errors.
function verifClear(a, b) {
  const day = {};
  a.days.forEach((k, i) => { (day[k] = day[k] || []).push(b.abs[i] - a.abs[i]); });
  const x = Object.values(day).map((q) => q.reduce((s, y) => s + y, 0) / q.length), n = x.length;
  if (n < 4) return false;
  const m = x.reduce((s, y) => s + y, 0) / n, sd = Math.sqrt(x.reduce((s, y) => s + (y - m) ** 2, 0) / (n - 1));
  return m > 0 && m > 2.5 * sd / Math.sqrt(n);
}
function renderVerif() {
  if (!state.verif) return;
  const pick = (key, list) => {
    if (!list.some(([id]) => id === vf[key])) vf[key] = list[0][0];
    const box = $("vf-" + key);
    box.innerHTML = "";
    list.forEach(([id, name]) => {
      const b = document.createElement("button");
      b.textContent = name;
      b.classList.toggle("on", id === vf[key]);
      b.setAttribute("aria-pressed", String(id === vf[key]));
      b.onclick = () => { vf[key] = id; localStorage.setItem("vf_" + key, id); renderVerif(); };
      box.appendChild(b);
    });
  };
  pick("city", VF_CITIES); pick("var", VF_VARS); pick("lead", VF_LEADS);
  const d = vf.data, [, , unit, hi, lo] = VF_VARS.find(([id]) => id === vf.var);
  $("vf-list").innerHTML = "";
  if (!d) {
    $("vf-head").textContent = "검증 자료를 준비하고 있어요";
    $("vf-svg").innerHTML = "";
    $("vf-zoom").hidden = true;
    $("vf-note").textContent = "새 런이 쌓이면 하루쯤 뒤부터 점수가 나와요.";
    return;
  }
  const sc = verifScores(d, vf.city, vf.var, vf.lead), ranked = sc.filter((m) => !m.few);
  const ready = ranked.length > 1 && ranked[0].n >= VF_MIN;
  const rain = vf.var === "r", wet = Math.max(0, ...ranked.map((m) => m.hit + m.miss + m.false_));
  $("vf-head").textContent = !sc.length ? "아직 비교할 예보가 없어요"
    : !ready ? `자료를 모으는 중이에요 (${ranked.length ? ranked[0].n : 0} / ${VF_MIN}회)`
    : rain ? (wet < VF_WET_MIN ? "비가 온 때가 적어 아직 비교하기 어려워요" : "강수 적중 (6시간 1 mm 이상)")
    : !verifClear(ranked[0], ranked[1]) ? "모델 차이가 뚜렷하지 않아요" : `최근 가장 잘 맞은 모델: ${ranked[0].name}`;
  const max = Math.max(...sc.map((m) => m.mae), 0.1);
  (ready ? sc : []).forEach((m) => {
    const b = document.createElement("button");
    b.className = "vf-item" + (vf.off.has(m.id) ? " off" : "");
    b.style.setProperty("--c", `var(--${m.id})`);
    b.setAttribute("aria-pressed", String(!vf.off.has(m.id)));
    const bias = Math.abs(m.bias) < 0.05 ? "치우침 없음" : `평균 ${Math.abs(m.bias).toFixed(1)}${unit} ${m.bias > 0 ? hi : lo} 예보`;
    if (rain) b.innerHTML = `<b>${m.name}</b><span class="bar"><i style="width:${(100 * (m.csi || 0)).toFixed(0)}%"></i></span>` +
      `<span class="mae">${m.csi === null ? "–" : (100 * m.csi).toFixed(0) + "%"}</span>` +
      `<small>맞음 ${m.hit} · 놓침 ${m.miss} · 헛예보 ${m.false_} · ${m.n}회 비교${m.few ? " · 자료 적음" : ""}</small>`;
    else b.innerHTML = `<b>${m.name}</b><span class="bar"><i style="width:${(100 * m.mae / max).toFixed(0)}%"></i></span>` +
      `<span class="mae">±${m.mae.toFixed(1)}${unit}</span><small>${bias} · ${m.n}회 비교${m.few ? " · 자료 적음" : ""}</small>`;
    b.onclick = () => { if (!vf.off.delete(m.id)) vf.off.add(m.id); renderVerif(); };      // show / hide its line
    $("vf-list").appendChild(b);
  });
  verifDraw();
  const u = d.updated;
  $("vf-note").textContent = (rain ? "%는 맞음 ÷ (맞음+놓침+헛예보), 클수록 좋아요. " : "±는 평균 오차, 작을수록 좋아요. 고도 차이는 보정하지 않았어요. ") +
    `최근 ${d.days}일, 00·12Z 런. 모델을 누르면 선을 숨겨요. 관측: 기상청 ASOS · ${+u.slice(4, 6)}/${+u.slice(6, 8)} ${u.slice(8, 10)}시 갱신`;
}
// The graph shows the valid times vf.win = [first, last] (indices, fractions while zooming; null = the whole period). Zooming and
// panning move along the time axis; the value axis follows the lines on screen. The period is kept when the city, element or lead changes.
const VF_BOX = { W: 400, H: 230, L: 36, R: 6, T: 20, B: 22 };
const VF_SPAN_MIN = 8;                    // 24 hours
function verifExtent(d) {
  const lastObs = d.obs[vf.city][vf.var].reduce((a, x, i) => (x === null ? a : i), -1);
  return lastObs < 0 ? null : [Math.max(0, lastObs - d.days * 8 + 1), Math.min(d.times.length - 1, lastObs + 8)];     // and the next 24 h
}
function verifWin(d) {
  const ext = verifExtent(d);
  if (!ext || !vf.win) return ext;
  const span = Math.min(ext[1] - ext[0], Math.max(VF_SPAN_MIN, vf.win[1] - vf.win[0]));
  const a = Math.min(ext[1] - span, Math.max(ext[0], vf.win[0]));
  return [a, a + span];
}
function verifDraw() {
  const d = vf.data, ext = d && verifExtent(d);
  $("vf-zoom").hidden = !ext;
  if (!ext) { $("vf-svg").innerHTML = ""; return; }
  const win = verifWin(d), span = win[1] - win[0], full = span >= ext[1] - ext[0] - 1e-6;
  vf.win = full ? null : win;
  $("vf-svg").innerHTML = verifGraph(d, ext, win);
  $("vf-zin").disabled = span <= VF_SPAN_MIN + 1e-6;
  $("vf-zout").disabled = $("vf-reset").disabled = full;
}
// Zoom by f around the valid time at `at` (default: the middle).
function verifZoom(f, at) {
  const [a, b] = verifWin(vf.data), ext = verifExtent(vf.data), c = at === undefined ? (a + b) / 2 : at;
  const span = Math.min(ext[1] - ext[0], Math.max(VF_SPAN_MIN, (b - a) / f)), k = (c - a) / (b - a);
  vf.win = [c - k * span, c + (1 - k) * span];
  verifDraw();
}
function verifWire() {
  const box = $("vf-svg"), pts = new Map();
  let grab = null, lastTap = null, frame = 0;
  const ready = () => vf.data && verifExtent(vf.data) && box.firstChild;
  const frac = (clientX) => {                        // position along the time axis, 0..1 inside the plot
    const m = box.firstChild.getScreenCTM(), { W, L, R } = VF_BOX;
    return ((clientX - m.e) / m.a - L) / (W - L - R);
  };
  const timeAt = (clientX) => { const [a, b] = verifWin(vf.data); return a + frac(clientX) * (b - a); };
  const hold = () => { grab = pts.size && ready() ? [...pts.values()].slice(0, 2).map(timeAt) : null; };   // the times under the fingers
  box.addEventListener("pointerdown", (e) => {
    if (!ready() || e.button > 0) return;
    box.setPointerCapture(e.pointerId);
    pts.set(e.pointerId, e.clientX);
    const tap = { t: Date.now(), x: e.clientX, y: e.clientY };
    if (pts.size === 1 && lastTap && tap.t - lastTap.t < 300 && Math.hypot(tap.x - lastTap.x, tap.y - lastTap.y) < 30) {
      if (vf.win) { vf.win = null; verifDraw(); } else verifZoom(3, timeAt(e.clientX));       // double tap: zoom in / whole period
      lastTap = null;
    } else lastTap = pts.size === 1 ? tap : null;
    hold();
  });
  box.addEventListener("pointermove", (e) => {
    if (!pts.has(e.pointerId)) return;
    pts.set(e.pointerId, e.clientX);
    if (frame) return;
    frame = requestAnimationFrame(() => {
      frame = 0;
      if (!grab || !ready() || grab.length !== Math.min(2, pts.size)) return;
      const f = [...pts.values()].slice(0, 2).map(frac), [a, b] = verifWin(vf.data);
      let span = b - a;
      if (f.length === 2) {
        const df = f[1] - f[0], dt = grab[1] - grab[0];
        if (Math.abs(df) < 0.04 || dt / df <= 0) return;             // fingers (nearly) above each other
        span = Math.min(1e3, Math.max(VF_SPAN_MIN, dt / df));
      }
      vf.win = [grab[0] - f[0] * span, grab[0] + (1 - f[0]) * span];
      verifDraw();
    });
  });
  const end = (e) => { if (pts.delete(e.pointerId)) hold(); };
  ["pointerup", "pointercancel", "lostpointercapture"].forEach((n) => box.addEventListener(n, end));
  box.addEventListener("wheel", (e) => {
    if (!ready()) return;
    e.preventDefault();
    verifZoom(e.deltaY < 0 ? 1.2 : 1 / 1.2, timeAt(e.clientX));
  }, { passive: false });
  $("vf-zin").onclick = () => verifZoom(1.6);
  $("vf-zout").onclick = () => verifZoom(1 / 1.6);
  $("vf-reset").onclick = () => { vf.win = null; verifDraw(); };
}
function verifGraph(d, ext, win) {
  const { W, H, L, R, T, B } = VF_BOX, [w0, w1] = win;
  const obs = d.obs[vf.city][vf.var];
  const lines = VF_MODELS.filter(([id]) => !vf.off.has(id)).map(([id, , dash]) => [id, dash, ((d.fc[id] || {})[vf.lead] || {})[vf.city]]).filter((x) => x[2]);
  const i0 = Math.max(ext[0], Math.floor(w0)), i1 = Math.min(ext[1], Math.ceil(w1));
  const all = [obs, ...lines.map((x) => x[2][vf.var])];
  const seen = (a, b) => all.flatMap((s) => s.slice(a, b + 1)).filter((x) => x !== null).map((x) => x / 10);
  let vals = seen(i0, i1);
  if (!vals.length) vals = seen(ext[0], ext[1]);
  let lo = Math.min(...vals), hi = Math.max(...vals);
  const step = [1, 2, 5, 10, 20, 50].find((s) => (hi - lo) / s <= 5) || 50;
  lo = Math.floor(lo / step) * step; hi = Math.max(lo + step, Math.ceil(hi / step) * step);
  if (vf.var === "h") hi = Math.min(hi, 100);
  const x = (i) => L + (W - L - R) * (i - w0) / (w1 - w0), y = (v) => T + (H - T - B) * (hi - v) / (hi - lo);
  const j0 = Math.max(ext[0], i0 - 2), j1 = Math.min(ext[1], i1 + 2);        // lines run on past the edges (clipped)
  const path = (a, gap) => {                       // a missing value breaks the line, except between 6-hourly steps
    let p = "", last = -99;
    for (let i = j0; i <= j1; i++) if (a[i] !== null) { p += `${i - last > gap ? "M" : "L"}${x(i).toFixed(1)} ${y(a[i] / 10).toFixed(1)}`; last = i; }
    return p;
  };
  const close = w1 - w0 <= 28;                     // 3.5 days or less: hours on the axis and a dot at each value
  const dots = (a, c) => (close ? a.slice(i0, i1 + 1).map((v, k) => (v === null ? "" : `<circle class="dot" style="--c:${c}" r="2" cx="${x(i0 + k).toFixed(1)}" cy="${y(v / 10).toFixed(1)}"/>`)).join("") : "");
  let s = `<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="예보와 관측 비교 그래프"><clipPath id="vf-clip"><rect x="${L}" y="${T - 4}" width="${W - L - R}" height="${H - T - B + 8}"/></clipPath>`;
  for (let v = lo; v <= hi + 1e-6; v += step) s += `<line class="grid" x1="${L}" x2="${W - R}" y1="${y(v)}" y2="${y(v)}"/><text x="${L - 4}" y="${y(v) + 4}" text-anchor="end">${v}</text>`;
  for (let i = i0; i <= i1; i++) {
    if (i < w0 || i > w1) continue;
    const t = d.times[i], h = +t.slice(8), day = `${+t.slice(6, 8)}일`;
    if (h === 0) s += `<line class="day" x1="${x(i)}" x2="${x(i)}" y1="${T}" y2="${H - B}"/>`;
    const label = close ? (h === 0 ? day : h % 6 === 0 ? `${h}시` : "") : h === 12 ? day : "";
    if (label && x(i) > L + 4 && x(i) < W - R - 8) s += `<text x="${x(i)}" y="${H - 6}" text-anchor="middle">${label}</text>`;
  }
  s += `<text x="${L}" y="12">${VF_VARS.find(([id]) => id === vf.var)[2].replace("%p", "%")}</text><text x="${W - R}" y="12" text-anchor="end">굵은 선: 관측</text><g clip-path="url(#vf-clip)">`;
  for (const [id, dash, c] of lines) s += `<path class="fc" style="--c:var(--${id})" stroke-dasharray="${dash}" d="${path(c[vf.var], 2)}"/>${dots(c[vf.var], `var(--${id})`)}`;
  return s + `<path class="ob" d="${path(obs, 1)}"/>${dots(obs, "var(--ink)")}</g></svg>`;
}

// ------------------------------------------------------------------ wiring
// PC: the run selector sits in the play bar card (small); elsewhere it stays in the top bar
function placeRunSelect() {
  const mq = window.matchMedia("(min-width: 1000px) and (hover: hover)");
  const lab = document.querySelector(".run-select");
  const move = () => { if (mq.matches) document.querySelector("main > .timebar").append(lab); else document.querySelector(".topbar").insertBefore(lab, $("reload")); };
  move();
  mq.addEventListener("change", move);
}
function wire() {
  placeRunSelect();
  applyTheme();
  window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", applyTheme);
  $("theme").onclick = toggleTheme;
  $("info").onclick = () => { shiftForm(); $("info-dlg").showModal(); };
  $("shift-save").onclick = shiftSave;
  $("shift-off").onclick = () => { localStorage.removeItem("shift"); shiftForm(); if (state.m) render(); };
  window.addEventListener("resize", refreshShift);
  $("info-close").onclick = () => $("info-dlg").close();
  $("run").onchange = (e) => {
    stop();
    const v = currentValid();
    state.runIdx = +e.target.value;
    setStepNear(v);
    render();
  };
  $("reload").onclick = () => { stop(); init(true, true); };
  document.querySelectorAll("#map-tabs button").forEach((b) => { b.onclick = () => selectTab(b.dataset.tab); });
  document.querySelectorAll("#main-tabs button").forEach((b) => { b.onclick = () => { if (!b.disabled) selectMain(b.dataset.main); }; });
  $("prev").onclick = () => { stop(); move(-1); };
  $("next").onclick = () => { stop(); move(1); };
  $("slider").oninput = (e) => {
    stop();
    if (cmpRunMode()) { const v = currentValid(); setRun(cmpFrames(v)[+e.target.value], v); } else state.step = stepsFor(run(), state.chart)[+e.target.value];
    render();
  };
  $("wpsh").onchange = (e) => { state.wpsh = e.target.checked; localStorage.setItem("wpsh", state.wpsh ? "1" : "0"); render(); };
  $("compare").onclick = openCompare;
  $("cmp-close").onclick = closeCompare;
  sndWire();
  verifWire();
  window.addEventListener("resize", sndRefresh);
  $("cmp-prev").onclick = () => { cmpStop(); state.cmp.idx -= 1; cmpRender(); };
  $("cmp-next").onclick = () => { cmpStop(); state.cmp.idx += 1; cmpRender(); };
  $("cmp-slider").oninput = (e) => { cmpStop(); state.cmp.idx = +e.target.value; cmpRender(); };
  $("compare-dlg").addEventListener("close", cmpStop);
  state.resetZoom = enableZoom($("viewer"), $("zoom"), onPictureTap);
  enableZoom(document.querySelector("#compare-dlg .viewer"), $("cmp-zoom"));
  document.addEventListener("visibilitychange", () => { if (document.hidden) { stop(); cmpStop(); } else refreshLive(); });

  // Android back button (Capacitor App plugin): close an open sheet first, then leave the app.
  const App = window.Capacitor && window.Capacitor.Plugins && window.Capacitor.Plugins.App;
  if (App) {
    App.addListener("backButton", () => {
      if ($("compare-dlg").open) closeCompare();
      else if ($("snd-dlg").open) $("snd-dlg").close();
      else if ($("info-dlg").open) $("info-dlg").close();
      else App.exitApp();
    });
    App.addListener("resume", () => init(true));
  }
}

wire();
init(false);
setInterval(refreshLive, LIVE_REFRESH_MS);
setInterval(refreshCmpNow, LIVE_REFRESH_MS);
setInterval(refreshObs, 10 * LIVE_REFRESH_MS);
