#!/usr/bin/env node
/*
 * FootEdge pick tracker.
 *
 * Runs after update_data.py (in the daily GitHub workflow). It:
 *   1. loads index.html and runs the page's own pick engine (so the saved
 *      picks are exactly the ones the site shows),
 *   2. saves every pick for matches that have not kicked off yet,
 *   3. grades saved picks once the final score is in: won, lost or void,
 *   4. writes picks.json and puts the record into index.html for the site.
 *
 * A pick is locked as soon as it is saved: later updates never change or
 * remove it (only its bookmaker odds are refreshed until kick-off). So the
 * record only ever contains picks exactly as they were published.
 *
 * Usage: node track.js [--html index.html] [--store picks.json] [--today YYYY-MM-DD]
 * BSD_TOKEN (optional) lets it check goal times for "1UP" picks.
 */
'use strict';
const fs = require('fs');
const vm = require('vm');

const arg = (n, d) => { const i = process.argv.indexOf('--' + n); return i > 0 ? process.argv[i + 1] : d; };
const HTML = arg('html', 'index.html'), STORE = arg('store', 'picks.json');
const TODAY = arg('today', new Date().toISOString().slice(0, 10));
const BASE = 'https://sports.bzzoiro.com/api/v2';
const MON = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];

/* ---------- 1. run the page's engine ---------- */
function stub() {
  const f = function () { return P; };
  const P = new Proxy(f, {
    get(t, k) {
      if (k === Symbol.toPrimitive) return h => (h === 'number' ? 0 : '');
      if (k === Symbol.iterator) return function* () {};
      if (k === 'length') return 0;
      return P;
    },
    set() { return true; },
    apply() { return P; },
    construct() { return P; },
  });
  return P;
}
function loadEngine(html) {
  const s = html.indexOf('<script>'), e = html.lastIndexOf('</script>');
  if (s < 0 || e < 0) throw new Error('no <script> block in ' + HTML);
  let code = html.slice(s + 8, e);
  const init = code.lastIndexOf('\nbuild();run();mx();');
  if (init < 0) throw new Error('page init line not found');
  code = code.slice(0, init) +
    '\n;globalThis.__T={D,MR,MF,OD,LIVE,analyse,tierOf,PK,setStats:s=>{STATS=s}};';
  const S = stub();
  const ctx = { document: S, window: S, history: S, navigator: S, localStorage: S, location: S,
    setTimeout: () => 0, clearTimeout: () => 0, requestAnimationFrame: () => 0, console,
    // browser-only features the page uses for animations; harmless stand-ins here
    matchMedia: () => ({ matches: true, addEventListener() {}, addListener() {} }),
    MutationObserver: class { observe() {} disconnect() {} }, performance: { now: () => 0 } };
  vm.createContext(ctx);
  vm.runInContext(code, ctx, { filename: HTML });
  return ctx.__T;
}

/* ---------- helpers ---------- */
function isoOf(label) { // "19 Dec" -> "2026-12-19", picking the year closest to TODAY
  const m = /^(\d{1,2}) ([A-Z][a-z]{2})/.exec(label || '');
  if (!m) return null;
  const mo = MON.indexOf(m[2]), t = new Date(TODAY + 'T12:00:00Z');
  let best = null;
  for (const y of [t.getUTCFullYear() - 1, t.getUTCFullYear(), t.getUTCFullYear() + 1]) {
    const d = new Date(Date.UTC(y, mo, +m[1], 12));
    if (!best || Math.abs(d - t) < Math.abs(best - t)) best = d;
  }
  return best.toISOString().slice(0, 10);
}
const daysBetween = (a, b) => Math.round((new Date(b) - new Date(a)) / 864e5);
const r2 = x => Math.round(x * 100) / 100;

/* settle a market from the final score: 'won' | 'lost' | 'void' | null (needs goal times) */
/* corner bets need the corner count from stats.json (sm = this match there): null = not collected yet */
function settleCorners(key, sm) {
  const m = /^C([OU])(\d+\.5)$/.exec(key); if (!m) return undefined;
  const c = sm && sm.f && sm.f.cor; if (!c) return null;
  const t = c[0] + c[1]; return (m[1] === 'O' ? t > +m[2] : t < +m[2]) ? 'won' : 'lost';
}
function settle(key, hs, as) {
  const d = hs - as, t = hs + as;
  const ah = (x) => (x > 0 ? 'won' : x < 0 ? 'lost' : 'void'); // integer Asian handicap
  const yes = c => (c ? 'won' : 'lost');
  let m;
  switch (key) {
    case 'H': return yes(d > 0);
    case 'A': return yes(d < 0);
    case 'X': return yes(d === 0);
    case 'DNBH': return ah(d);
    case 'DNBA': return ah(-d);
    case 'BTTS': return yes(hs > 0 && as > 0);
    case 'NBTS': return yes(!(hs > 0 && as > 0));
    case 'BTTS2': return yes(hs >= 2 && as >= 2);
    case '1UPH': return d > 0 ? 'won' : hs === 0 ? 'lost' : null;
    case '1UPA': return d < 0 ? 'won' : as === 0 ? 'lost' : null;
  }
  if (key.includes('&')) { const r = key.split('&').map(k => settle(k, hs, as)); return yes(r.every(x => x === 'won')); }
  if (key === '1X') return yes(d >= 0);
  if (key === 'X2') return yes(d <= 0);
  if (key === '12') return yes(d !== 0);
  if ((m = /^([OU])(\d+\.5)$/.exec(key))) return yes(m[1] === 'O' ? t > +m[2] : t < +m[2]);
  if ((m = /^([HA])([OU])(\d+\.5)$/.exec(key))) { const g = m[1] === 'H' ? hs : as; return yes(m[2] === 'O' ? g > +m[3] : g < +m[3]); }
  if ((m = /^([HA])([+-]\d+(?:\.5)?)$/.exec(key))) { const x = (m[1] === 'H' ? d : -d) + +m[2]; return ah(x); }
  throw new Error('unknown market ' + key);
}

/* did a side lead at any moment? reads goal incidents; null if unknown */
async function ledAtSomePoint(id, side) {
  const tok = process.env.BSD_TOKEN;
  if (!tok || !id || typeof fetch !== 'function') return null;
  try {
    const r = await fetch(`${BASE}/events/${id}/incidents/`, { headers: { Authorization: 'Token ' + tok } });
    if (!r.ok) return null;
    let j = await r.json();
    const list = Array.isArray(j) ? j : j.results || j.incidents || j.data || [];
    const goals = list.filter(x => /goal/i.test(String(x.type || x.incident_type || '')) && !/miss|disallow|cancel/i.test(String(x.type || '') + String(x.detail || '')));
    goals.sort((a, b) => (a.period_second ?? a.minute ?? 0) - (b.period_second ?? b.minute ?? 0));
    let h = 0, a = 0;
    for (const g of goals) {
      const hs = g.home_score ?? (g.score && g.score.home), as = g.away_score ?? (g.score && g.score.away);
      if (Number.isFinite(+hs) && Number.isFinite(+as) && hs !== null && as !== null) { h = +hs; a = +as; }
      else {
        let home = g.is_home ?? (g.side ? /home/i.test(g.side) : g.team ? /home/i.test(String(g.team)) : undefined);
        if (home === undefined) return null;
        if (/own/i.test(String(g.type))) home = !home; // an own goal counts for the other side, if the feed tags the scorer's side
        home ? h++ : a++;
      }
      if (side === 'H' ? h > a : a > h) return true;
    }
    return goals.length ? false : null;
  } catch (e) { return null; }
}

/* closing pre-match consensus odds of a finished match, for picks saved without odds
   (the same market mapping as update_data.py's odds_key) */
function oddsKey(r) {
  const m = String(r.market ?? r.market_key ?? '').toLowerCase(), o = String(r.outcome ?? r.selection ?? '').toLowerCase();
  if (/half|1h|2h/.test(String(r.period || '').toLowerCase())) return null;
  if (['1x2', 'match_winner', 'full_time_result'].includes(m)) return { home: 'H', draw: 'X', away: 'A', 1: 'H', x: 'X', 2: 'A' }[o] || null;
  if (m === 'draw_no_bet') return { home: 'DNBH', away: 'DNBA', 1: 'DNBH', 2: 'DNBA' }[o] || null;
  if (m === 'btts') return { yes: 'BTTS', no: 'NBTS' }[o] || null;
  if (m === 'double_chance') return { '1x': '1X', x2: 'X2', 12: '12' }[o] || null;
  if (m === 'total_corners') {
    const side = { over: 'CO', under: 'CU' }[o], l = +r.line;
    return side && l >= 5 && l <= 15 && l % 1 === 0.5 ? side + l : null;
  }
  if (m.startsWith('over_under')) {
    const side = { over: 'O', under: 'U' }[o], t = m.slice(11), line = /^\d+$/.test(t) ? +t / 10 : +r.line;
    return side && [0.5, 1.5, 2.5, 3.5].includes(line) ? side + line : null;
  }
  if (m === 'asian_handicap') {
    const side = { home: 'H', away: 'A', 1: 'H', 2: 'A' }[o], l = +r.line;
    if (!side || !Number.isFinite(l)) return null;
    const v = side === 'H' ? l : -l;
    return side + (v > 0 ? '+' : '-') + Math.abs(v);
  }
  return null;
}
/* estimated prices for bets the API has no market for (1UP, one team's goals): the same method as
   update_data.py's estimate_odds. Fit the bookmakers' expected goals to their 1X2 and over/under 2.5
   prices, work out each bet's chance from them, and add the margin of that match's 1X2. */
// two-part single markets bookmakers sell (result & BTTS, result & goals, BTTS & goals): score test per key
const SB_TESTS = {
  'H&BTTS': (i, j) => i > j && j > 0, 'A&BTTS': (i, j) => j > i && i > 0,
  '1X&BTTS': (i, j) => i >= j && i > 0 && j > 0, 'X2&BTTS': (i, j) => j >= i && i > 0 && j > 0,
  '12&BTTS': (i, j) => i !== j && i > 0 && j > 0,
  'H&O1.5': (i, j) => i > j && i + j >= 2, 'H&O2.5': (i, j) => i > j && i + j >= 3, 'H&U3.5': (i, j) => i > j && i + j <= 3,
  'A&O1.5': (i, j) => j > i && i + j >= 2, 'A&O2.5': (i, j) => j > i && i + j >= 3, 'A&U3.5': (i, j) => j > i && i + j <= 3,
  'BTTS&O2.5': (i, j) => i > 0 && j > 0 && i + j >= 3, 'BTTS&U3.5': (i, j) => i > 0 && j > 0 && i + j <= 3,
  'BTTS2': (i, j) => i >= 2 && j >= 2,
};
const EST_KEYS = ['1UPH', '1UPA', 'HO1.5', 'AO1.5', 'HU1.5', 'AU1.5', 'HO2.5', 'AO2.5', 'DNBH', 'DNBA', ...Object.keys(SB_TESTS)];
function poisRow(l, n = 11) { const r = []; let t = Math.exp(-l); for (let k = 0; k < n; k++) { r.push(t); t *= l / (k + 1); } return r; }
function matchProbs(lh, la) {
  const ph = poisRow(lh), pa = poisRow(la); let H = 0, X = 0, O = 0;
  ph.forEach((a, i) => pa.forEach((b, j) => { const v = a * b; if (i > j) H += v; else if (i === j) X += v; if (i + j >= 3) O += v; }));
  return [H, X, 1 - H - X, O];
}
function fitGoals(pH, pX, pA, pO) {
  const err = (lh, la) => { const [H, X, A, O] = matchProbs(lh, la); return (H - pH) ** 2 + (X - pX) ** 2 + (A - pA) ** 2 + (pO == null ? 0 : (O - pO) ** 2); };
  let best = [Infinity, 0, 0];
  for (let i = 1; i <= 45; i++) for (let j = 1; j <= 45; j++) { const e = err(i / 10, j / 10); if (e < best[0]) best = [e, i / 10, j / 10]; }
  for (const st of [0.02, 0.005]) {
    const [, lh, la] = best;
    for (let a = -5; a <= 5; a++) for (let b = -5; b <= 5; b++) {
      const x = lh + a * st, y = la + b * st; if (x <= 0.02 || y <= 0.02) continue;
      const e = err(x, y); if (e < best[0]) best = [e, x, y];
    }
  }
  return [best[1], best[2]];
}
function oneUp(a, b, n = 90) { // chance the side with expected goals a leads by one at some point
  a /= n; b /= n; let st = new Array(16).fill(0); st[8] = 1; let hit = 0;
  for (let m = 0; m < n; m++) {
    const nx = new Array(16).fill(0);
    for (let d = 0; d < 16; d++) { const v = st[d]; if (!v) continue; nx[d] += v * ((1 - a) * (1 - b) + a * b); const up = v * a * (1 - b), dn = v * (1 - a) * b; if (d === 8) hit += up; else nx[d + 1] += up; if (d > 0) nx[d - 1] += dn; }
    st = nx;
  }
  return hit;
}
function estimateOdds(od) {
  if (!(od.H && od.X && od.A)) return od;
  const ov = 1 / od.H + 1 / od.X + 1 / od.A, pO = od['O2.5'] && od['U2.5'] ? (1 / od['O2.5']) / (1 / od['O2.5'] + 1 / od['U2.5']) : null;
  const [lh, la] = fitGoals(1 / od.H / ov, 1 / od.X / ov, 1 / od.A / ov, pO), ph = poisRow(lh), pa = poisRow(la);
  const ge = (r, x) => r.slice(x).reduce((s, v) => s + v, 0);
  const pr = { '1UPH': oneUp(lh, la), '1UPA': oneUp(la, lh), 'HO1.5': ge(ph, 2), 'AO1.5': ge(pa, 2), 'HU1.5': 1 - ge(ph, 2), 'AU1.5': 1 - ge(pa, 2), 'HO2.5': ge(ph, 3), 'AO2.5': ge(pa, 3) };
  for (const [k, t] of Object.entries(SB_TESTS)) { let s = 0; ph.forEach((a, i) => pa.forEach((b, j) => { if (t(i, j)) s += a * b; })); pr[k] = s; }
  const est = [];
  // draw no bet straight from the real 1X2: a win bet plus enough on the draw to get the stake back
  for (const [k, w] of [['DNBH', 'H'], ['DNBA', 'A']]) if (!od[k]) { od[k] = Math.max(1.01, r2(od[w] * (od.X - 1) / od.X)); est.push(k); }
  for (const k of EST_KEYS) if (!est.includes(k) && !od[k] && pr[k] > 0) { od[k] = Math.max(1.01, r2(1 / (pr[k] * ov))); est.push(k); }
  if (est.length) od.est = est;
  return od;
}

/* closing price of one bet: {v, est} (est = worked out from the closing 1X2 and goals odds), or null */
async function closingOdds(id, key) {
  const tok = process.env.BSD_TOKEN;
  if (!tok || !id || typeof fetch !== 'function') return null;
  try {
    const r = await fetch(`${BASE}/odds/?event_id=${id}&bookmaker_slug=consensus&is_live=false&limit=200`, { headers: { Authorization: 'Token ' + tok } });
    if (!r.ok) return null;
    const j = await r.json(), rows = Array.isArray(j) ? j : j.results || [], od = {};
    for (const x of rows) {
      const k = oddsKey(x), v = +(x.closing_decimal_odds ?? x.decimal_odds);
      if (k && v > 1 && !od[k]) od[k] = r2(v);
    }
    if (od[key]) return { v: od[key], est: false };
    if (!EST_KEYS.includes(key)) return null;
    estimateOdds(od);
    return od[key] ? { v: od[key], est: true } : null;
  } catch (e) { return null; }
}

/* ---------- 2. main ---------- */
(async () => {
  const html = fs.readFileSync(HTML, 'utf8');
  let T;
  try { T = loadEngine(html); } catch (e) {
    // never leave the page without its track record: put the saved picks in as they are
    if (fs.existsSync(STORE)) {
      const blob = JSON.stringify(JSON.parse(fs.readFileSync(STORE, 'utf8'))).replace(/<\//g, '<\\/');
      fs.writeFileSync(HTML, html.replace(/\/\*PICKS_START\*\/[\s\S]*?\/\*PICKS_END\*\//, () => '/*PICKS_START*/const PICKS=' + blob + ';/*PICKS_END*/'));
      console.error('Engine could not load; saved picks were put in the page without grading.');
    }
    throw e;
  }
  if (!T.LIVE) { console.log('No live data in ' + HTML + ', nothing to track.'); return; }
  // corner stats for the engine (corner picks) and corner counts for grading
  let SM = {};
  try { const st = JSON.parse(fs.readFileSync('stats.json', 'utf8')); SM = st.m || {}; if (T.setStats) T.setStats(st); } catch (e) { /* no stats yet */ }
  const leagues = Object.keys(T.LIVE.D || {});
  const store = fs.existsSync(STORE) ? JSON.parse(fs.readFileSync(STORE, 'utf8')) : { since: TODAY, picks: [] };
  const P = store.picks;
  const keyOf = (lg, iso, h, a) => `${lg}|${iso}|${h}|${a}`;
  const byKey = new Map(P.map(p => [p.k, p]));
  const upcoming = new Set();
  let added = 0, updated = 0, graded = 0;

  // save or refresh picks for matches that have not started
  for (const lg of leagues) {
    for (const f of T.MF[lg] || []) {
      const iso = isoOf(f[0]); if (!iso) continue;
      const k = keyOf(lg, iso, f[1], f[2]); upcoming.add(k);
      const old = byKey.get(k);
      if (old && old.st !== 'pending') continue;
      const o = (T.OD[lg] || {})[f[1] + '|' + f[2]] || {};
      if (old) { // locked: the pick never changes once published; keep its odds current until kick-off
        if (o[old.key]) { old.odds = r2(o[old.key]); if ((o.est || []).includes(old.key)) old.oddsSrc = 'est'; else delete old.oddsSrc; }
        if (f[6] != null) old.id = f[6];
        old.upd = TODAY; updated++; continue;
      }
      const an = T.analyse(lg, f[1], f[2]), p = an.pick;
      if (!p) continue;
      const rec = {
        k, id: f[6] ?? null, lg, date: iso, h: f[1], a: f[2], key: p.key, label: p.label,
        rule: an.rule, tier: T.tierOf(p)[0], c: r2(p.c), fair: r2(p.f), min: r2(an.minOdds),
        odds: o[p.key] ? r2(o[p.key]) : null, made: TODAY, upd: TODAY, st: 'pending',
      };
      if (rec.odds && (o.est || []).includes(p.key)) rec.oddsSrc = 'est';
      P.push(rec); byKey.set(k, rec); added++;
    }
  }

  // Big odds picks (the two-part bets): their own list and track record, saved and locked the same way
  const B = store.big || (store.big = []);
  const byKeyB = new Map(B.map(p => [p.k, p]));
  let addedB = 0;
  for (const lg of leagues) {
    for (const f of T.MF[lg] || []) {
      const iso = isoOf(f[0]); if (!iso) continue;
      const k = keyOf(lg, iso, f[1], f[2]);
      const old = byKeyB.get(k);
      if (old && old.st !== 'pending') continue;
      const o = (T.OD[lg] || {})[f[1] + '|' + f[2]] || {};
      if (old) {
        if (o[old.key]) { old.odds = r2(o[old.key]); if ((o.est || []).includes(old.key)) old.oddsSrc = 'est'; else delete old.oddsSrc; }
        if (f[6] != null) old.id = f[6];
        old.upd = TODAY; continue;
      }
      const an = T.analyse(lg, f[1], f[2]), p = an.bpick;
      if (!p) continue;
      const rec = {
        k, id: f[6] ?? null, lg, date: iso, h: f[1], a: f[2], key: p.key, label: p.label,
        rule: an.brule, tier: 'Big odds', c: r2(p.c), fair: r2(p.f), min: r2(an.bmin),
        odds: o[p.key] ? r2(o[p.key]) : null, made: TODAY, upd: TODAY, st: 'pending',
      };
      if (rec.odds && (o.est || []).includes(p.key)) rec.oddsSrc = 'est';
      B.push(rec); byKeyB.set(k, rec); addedB++;
    }
  }

  // grade picks whose match is over
  for (const p of [...P, ...B]) {
    if (p.st !== 'pending' || upcoming.has(p.k)) continue;
    const res = (T.MR[p.lg] || []).find(m => !String(m[0]).includes('live') && m[1] === p.h && m[2] === p.a && isoOf(m[0]) === p.date);
    if (!res) {
      if (daysBetween(p.date, TODAY) > 7) { p.st = 'void'; p.note = 'Match not played (postponed or cancelled)'; p.pl = 0; graded++; }
      continue;
    }
    const hs = +res[3], as = +res[4];
    const cr = settleCorners(p.key, SM[String(res[5] ?? p.id)]);
    if (cr === null) { // corners not collected yet: wait, about 3 days at most, then void (stake back)
      p.tries = (p.tries || 0) + 1; if (p.tries < 72) continue;
      p.st = 'void'; p.note = 'Corner count not available'; p.pl = 0; p.sc = [hs, as]; graded++; continue;
    }
    let st = cr !== undefined ? cr : settle(p.key, hs, as);
    if (st === null) { // 1UP: the side drew or lost after scoring; did it lead at some point?
      const led = await ledAtSomePoint(res[5] ?? p.id, p.key === '1UPH' ? 'H' : 'A');
      if (led === null) { p.tries = (p.tries || 0) + 1; if (p.tries < 3) continue; st = 'void'; p.note = 'Could not check goal times'; }
      else st = led ? 'won' : 'lost';
    }
    p.st = st; p.sc = [hs, as];
    // profit for a 1-unit stake at the saved bookmaker odds; null when no odds were saved
    p.pl = !p.odds ? (st === 'void' ? 0 : null) : st === 'won' ? r2(p.odds - 1) : st === 'lost' ? -1 : 0;
    graded++;
  }

  // finished picks saved without odds: use the match's closing pre-match odds (3 tries)
  let filled = 0;
  for (const p of [...P, ...B]) {
    // bets the API has no market for get 6 tries (their price is estimated from the closing odds)
    const lim = EST_KEYS.includes(p.key) ? 6 : 3;
    if ((p.st !== 'won' && p.st !== 'lost') || p.odds || (p.otries || 0) >= lim) continue;
    const o = await closingOdds(p.id, p.key);
    if (!o) { p.otries = (p.otries || 0) + 1; continue; }
    p.odds = o.v; p.oddsSrc = o.est ? 'est-closing' : 'closing'; delete p.otries;
    p.pl = p.st === 'won' ? r2(o.v - 1) : -1; filled++;
  }

  P.sort((x, y) => (y.date > x.date ? 1 : y.date < x.date ? -1 : 0));
  B.sort((x, y) => (y.date > x.date ? 1 : y.date < x.date ? -1 : 0));
  store.updated = TODAY;
  fs.writeFileSync(STORE, JSON.stringify(store, null, 1) + '\n');

  // put the record into the page
  const blob = JSON.stringify(store).replace(/<\//g, '<\\/');
  const out = html.replace(/\/\*PICKS_START\*\/[\s\S]*?\/\*PICKS_END\*\//, () => '/*PICKS_START*/const PICKS=' + blob + ';/*PICKS_END*/');
  if (out === html && !html.includes('/*PICKS_START*/const PICKS=' + blob)) throw new Error('PICKS markers not found in ' + HTML);
  fs.writeFileSync(HTML, out);

  const s = P.reduce((a, p) => (a[p.st] = (a[p.st] || 0) + 1, a), {});
  console.log(`Picks: +${added} new, ${updated} locked (odds refreshed), ${graded} graded, ${filled} closing odds added. ` +
    `Record: ${s.won || 0} won, ${s.lost || 0} lost, ${s.void || 0} void, ${s.pending || 0} pending.`);
  const sb = B.reduce((a, p) => (a[p.st] = (a[p.st] || 0) + 1, a), {});
  console.log(`Big odds picks: +${addedB} new. Record: ${sb.won || 0} won, ${sb.lost || 0} lost, ${sb.void || 0} void, ${sb.pending || 0} pending.`);
})().catch(e => { console.error('track.js failed:', e.message); process.exit(1); });
