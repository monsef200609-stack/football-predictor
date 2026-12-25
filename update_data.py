#!/usr/bin/env python3
"""
Daily updater for the football predictor.

Pulls standings (with goals), latest results and upcoming fixtures for the
top 5 leagues from the Bzzoiro Sports Data API, then writes a fresh
index.html from football-predictor.html.

Usage:
    export BSD_TOKEN="your-token"        # Windows: set BSD_TOKEN=your-token
    pip install requests
    python update_data.py                # writes index.html + football_data.json
    python update_data.py --debug        # also saves raw API replies to ./debug

The token is read from the BSD_TOKEN environment variable only.
Never paste it into the HTML file or commit it to a public repository.
"""
import argparse
import difflib
import json
import math
import os
import re
import sys
import unicodedata
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests

BASE = "https://sports.bzzoiro.com/api/v2"
LEAGUES = {"Premier League": 1, "La Liga": 3, "Serie A": 4, "Bundesliga": 5, "Ligue 1": 6, "Eredivisie": 10, "Saudi Pro League": 17}
CUPS = {"Champions League": 7, "Europa League": 8}   # European cups: live table, results, fixtures, odds, head-to-head
H2H_CACHE = Path("h2h.json")                          # head-to-head per upcoming cup match, fetched once a week
H2H_PROBE = Path("h2h_probe.json")                    # one raw reply, to check the format


def first(d, *keys, default=None):
    """Return the first non-null value among several possible field names."""
    for k in keys:
        v = d.get(k)
        if v is not None:
            return v
    return default


def team_name(v):
    if isinstance(v, dict):
        return first(v, "name", "team_name", "short_name")
    return v


def unwrap(data):
    """Find the list of rows inside a response (plain list, paginated, or nested)."""
    if isinstance(data, list):
        if data and isinstance(data[0], dict):
            for k in ("standings", "table", "rows"):
                if isinstance(data[0].get(k), list):
                    return unwrap(data[0][k])
        return data
    if isinstance(data, dict):
        for k in ("results", "standings", "table", "events", "data", "rows"):
            v = data.get(k)
            if isinstance(v, (list, dict)):
                inner = unwrap(v)
                if inner:
                    return inner
    return []


class Api:
    def __init__(self, token, debug=False):
        self.s = requests.Session()
        self.s.headers["Authorization"] = f"Token {token}"
        self.debug = Path("debug") if debug else None
        if self.debug:
            self.debug.mkdir(exist_ok=True)

    def get_all(self, path, tag, **params):
        url, rows, first_reply = BASE + path, [], None
        for _ in range(10):  # follow pagination, at most 10 pages
            r = self.s.get(url, params=params, timeout=30)
            r.raise_for_status()
            data = r.json()
            first_reply = first_reply if first_reply is not None else data
            rows += unwrap(data)
            nxt = data.get("next") if isinstance(data, dict) else None
            if not nxt:
                break
            url, params = nxt, {}
        if self.debug and tag:
            (self.debug / f"{tag}.json").write_text(json.dumps(first_reply, indent=2, ensure_ascii=False))
        return rows


def parse_standing(r):
    t = team_name(first(r, "team", "team_name", "name"))
    w = first(r, "won", "wins", "w")
    d = first(r, "drawn", "draws", "draw", "d")
    l = first(r, "lost", "losses", "loss", "l")
    gf = first(r, "goals_for", "gf", "scored", "goals_scored")
    ga = first(r, "goals_against", "ga", "conceded", "goals_conceded")
    if None in (t, w, d, l, gf, ga):
        raise ValueError("Unrecognised standings row: " + json.dumps(r, ensure_ascii=False)[:400])
    return [t, int(w), int(d), int(l), int(gf), int(ga)]


def season_start(today):
    """European seasons start in July or August."""
    return date(today.year if today.month >= 7 else today.year - 1, 7, 1)


def splits_from_results(api, name, lid, today, standings):
    """Real home and away records, counted from this season's league results
    (the standings endpoint has no home/away option). Used only when every team's
    count matches its games played in the table, so nothing is half-counted."""
    rows = api.get_all("/events/", f"{name}_season", league_id=lid, limit=200,
                       date_from=str(season_start(today)), date_to=str(today))
    out, seen = {}, set()
    for r in rows:
        try:
            e = parse_event(r)
        except ValueError:
            continue
        if not e["played"] or e["live"] or (e["d"], e["h"], e["a"]) in seen:
            continue
        seen.add((e["d"], e["h"], e["a"]))
        hs, as_ = int(e["hs"]), int(e["as"])
        for team, key, gf, ga in ((e["h"], "h", hs, as_), (e["a"], "a", as_, hs)):
            rec = out.setdefault(team, {"h": [0, 0, 0, 0, 0], "a": [0, 0, 0, 0, 0]})[key]
            rec[0 if gf > ga else 1 if gf == ga else 2] += 1
            rec[3] += gf
            rec[4] += ga
    played = {r[0]: r[1] + r[2] + r[3] for r in standings}
    bad = [t for t, n in played.items() if t not in out or sum(out[t]["h"][:3]) + sum(out[t]["a"][:3]) != n]
    if bad:
        print(f"      {name}: home/away not used, counts differ for {len(bad)} teams (e.g. {bad[0]})")
        return {}
    return {t: out[t] for t in played}


def forecast(e):
    """Provider win probabilities as [home, draw, away] in percent, or None."""
    for key in ("forecast", "prediction", "predictions", "probabilities", "odds"):
        v = e.get(key)
        if isinstance(v, dict):
            h = first(v, "home", "home_win", "prob_home", "prob_home_win", "p1", "1")
            d = first(v, "draw", "prob_draw", "px", "x", "X")
            a = first(v, "away", "away_win", "prob_away", "prob_away_win", "p2", "2")
            if None not in (h, d, a):
                h, d, a = float(h), float(d), float(a)
                k = 100 if max(h, d, a) <= 1.0 else 1
                return [round(h * k, 1), round(d * k, 1), round(a * k, 1)]
    return None


def parse_event(e):
    sc = e.get("score") if isinstance(e.get("score"), dict) else {}
    h = team_name(first(e, "home_team", "home", "home_team_name", "homeTeam"))
    a = team_name(first(e, "away_team", "away", "away_team_name", "awayTeam"))
    hs = first(e, "home_score", "home_goals", "homeScore", default=first(sc, "home", "home_score", "ft_home"))
    as_ = first(e, "away_score", "away_goals", "awayScore", default=first(sc, "away", "away_score", "ft_away"))
    when = first(e, "event_date", "date", "start_time", "kickoff", "start", "datetime", "starts_at")
    status = str(first(e, "status", "status_short", "state", default="")).lower()
    if None in (h, a, when):
        raise ValueError("Unrecognised event: " + json.dumps(e, ensure_ascii=False)[:400])
    d = date.fromisoformat(str(when)[:10])
    not_played = any(s in status for s in ("notstarted", "not_started", "scheduled", "postpon", "cancel", "tbd"))
    live = any(s in status for s in ("progress", "live", "half"))
    played = hs is not None and as_ is not None and not not_played
    return {"id": first(e, "id", "event_id", "pk"), "d": d, "h": h, "a": a, "hs": hs, "as": as_,
            "played": played, "live": live, "fc": forecast(e),
            "ko": kickoff(when)}


def kickoff(when):
    """The kick-off time in UTC as 2026-12-26T17:00, or None when the API gives only a date."""
    w = str(when or "")
    if "T" not in w:
        return None
    try:
        t = datetime.fromisoformat(w.replace("Z", "+00:00"))
    except ValueError:
        return None
    if t.tzinfo is not None:
        t = t.astimezone(timezone.utc)
    return t.strftime("%Y-%m-%dT%H:%M")


# --- real odds: the consensus price across bookmakers (free plan) ---
HALF = ("1st", "2nd", "first", "second", "half", "h1", "h2", "1h", "2h")
AH_KEEP = (1.0, 1.5)  # the handicap lines the app prices


def _num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _signed(v):
    a = abs(v)
    return ("+" if v > 0 else "-") + (str(int(a)) if a == int(a) else str(a))


def odds_key(r):
    """Map one API odds row to the app's market key (H, X, O2.5, BTTS, H-1.5 ...), or None."""
    m = str(first(r, "market", "market_key", "market_slug", default="")).lower()
    o = str(first(r, "outcome", "selection", "outcome_name", default="")).lower()
    if any(h in str(first(r, "period", default="")).lower() for h in HALF):
        return None
    if m in ("1x2", "match_winner", "full_time_result"):
        return {"home": "H", "draw": "X", "away": "A", "1": "H", "x": "X", "2": "A"}.get(o)
    if m == "draw_no_bet":
        return {"home": "DNBH", "away": "DNBA", "1": "DNBH", "2": "DNBA"}.get(o)
    if m.startswith("over_under") or m in ("total_goals", "totals"):
        side = {"over": "O", "under": "U"}.get(o)
        tail = m[len("over_under_"):] if m.startswith("over_under_") else ""
        line = int(tail) / 10 if tail.isdigit() else _num(first(r, "line", "total"))
        return side + str(line) if side and line in (0.5, 1.5, 2.5, 3.5) else None
    if m == "btts":
        return {"yes": "BTTS", "no": "NBTS"}.get(o)
    if m == "double_chance":
        return {"1x": "1X", "x2": "X2", "12": "12"}.get(o)
    if m == "total_corners":
        side = {"over": "CO", "under": "CU"}.get(o)
        line = _num(first(r, "line", "total"))
        return side + str(line) if side and line is not None and 5 <= line <= 15 and line % 1 == 0.5 else None
    if m == "asian_handicap":
        side = {"home": "H", "away": "A", "1": "H", "2": "A"}.get(o)
        line = _num(first(r, "line", "handicap"))
        if not side or line is None:
            return None
        v = line if side == "H" else -line  # the API's line is home-relative
        return side + _signed(v) if abs(v) in AH_KEEP else None
    return None


def parse_odds(rows):
    """{market key: decimal odds} for one match, plus 'n' = bookmakers in the consensus."""
    od, n = {}, 0
    for r in rows:
        k, p = odds_key(r), _num(first(r, "decimal_odds", "odds", "price"))
        if k and p and p > 1:
            od[k] = round(p, 2)
            n = max(n, int(_num(first(r, "bookmaker_count", default=0)) or 0))
    if od and n:
        od["n"] = n
    return od


# ---------- estimated odds for bets the API has no market for ----------
# 1UP (leads at any time) and one team's goals. Worked out from the match's real odds:
# 1) fit the bookmakers' expected goals for each team to their 1X2 and over/under 2.5 prices,
# 2) the chance of each bet from those expected goals (Poisson),
# 3) the same margin the bookmakers take on that match's 1X2.
# two-part single markets bookmakers sell (result & BTTS, result & goals, BTTS & goals): score test per key
SB_TESTS = {
    "H&BTTS": lambda i, j: i > j and j > 0, "A&BTTS": lambda i, j: j > i and i > 0,
    "1X&BTTS": lambda i, j: i >= j and i > 0 and j > 0, "X2&BTTS": lambda i, j: j >= i and i > 0 and j > 0,
    "12&BTTS": lambda i, j: i != j and i > 0 and j > 0,
    "H&O1.5": lambda i, j: i > j and i + j >= 2, "H&O2.5": lambda i, j: i > j and i + j >= 3, "H&U3.5": lambda i, j: i > j and i + j <= 3,
    "A&O1.5": lambda i, j: j > i and i + j >= 2, "A&O2.5": lambda i, j: j > i and i + j >= 3, "A&U3.5": lambda i, j: j > i and i + j <= 3,
    "BTTS&O2.5": lambda i, j: i > 0 and j > 0 and i + j >= 3, "BTTS&U3.5": lambda i, j: i > 0 and j > 0 and i + j <= 3,
    "BTTS2": lambda i, j: i >= 2 and j >= 2,
}
EST_KEYS = ("1UPH", "1UPA", "HO1.5", "AO1.5", "HU1.5", "AU1.5", "HO2.5", "AO2.5", "DNBH", "DNBA") + tuple(SB_TESTS)


def _pois_row(lam, n=11):
    r, t = [], math.exp(-lam)
    for k in range(n):
        r.append(t)
        t *= lam / (k + 1)
    return r


def _match_probs(lh, la):
    ph, pa = _pois_row(lh), _pois_row(la)
    H = X = O25 = 0.0
    for i, a in enumerate(ph):
        for j, b in enumerate(pa):
            v = a * b
            if i > j:
                H += v
            elif i == j:
                X += v
            if i + j >= 3:
                O25 += v
    return H, X, 1 - H - X, O25


def _fit_goals(pH, pX, pA, pO):
    """Expected goals (home, away) that best reproduce the bookmakers' probabilities."""
    def err(lh, la):
        H, X, A, O = _match_probs(lh, la)
        e = (H - pH) ** 2 + (X - pX) ** 2 + (A - pA) ** 2
        return e + ((O - pO) ** 2 if pO is not None else 0)
    best = min(((err(i / 10, j / 10), i / 10, j / 10) for i in range(1, 46) for j in range(1, 46)))
    _, lh, la = best
    for step in (0.02, 0.005):  # refine around the coarse answer
        c = [(err(lh + a * step, la + b * step), lh + a * step, la + b * step)
             for a in range(-5, 6) for b in range(-5, 6) if lh + a * step > 0.02 and la + b * step > 0.02]
        _, lh, la = min(c)
    return lh, la


def _one_up(a, b, n=90):
    """Chance the team with expected goals a leads by one at some point (same model as the page)."""
    a, b = a / n, b / n
    st = [0.0] * 16
    st[8] = 1.0
    hit = 0.0
    for _ in range(n):
        nx = [0.0] * 16
        for d, v in enumerate(st):
            if not v:
                continue
            nx[d] += v * ((1 - a) * (1 - b) + a * b)
            up, dn = v * a * (1 - b), v * (1 - a) * b
            if d == 8:
                hit += up
            else:
                nx[d + 1] += up
            if d > 0:
                nx[d - 1] += dn
        st = nx
    return hit


def estimate_odds(od):
    """Add estimated prices for EST_KEYS the bookmakers' data lacks; their keys go in od['est']."""
    if not all(od.get(k) for k in ("H", "X", "A")):
        return od
    ov = 1 / od["H"] + 1 / od["X"] + 1 / od["A"]
    pH, pX, pA = (1 / od["H"]) / ov, (1 / od["X"]) / ov, (1 / od["A"]) / ov
    pO = None
    if od.get("O2.5") and od.get("U2.5"):
        pO = (1 / od["O2.5"]) / (1 / od["O2.5"] + 1 / od["U2.5"])
    lh, la = _fit_goals(pH, pX, pA, pO)
    ph, pa = _pois_row(lh), _pois_row(la)
    hge = lambda r, x: sum(r[x:])
    probs = {"1UPH": _one_up(lh, la), "1UPA": _one_up(la, lh),
             "HO1.5": hge(ph, 2), "AO1.5": hge(pa, 2), "HU1.5": 1 - hge(ph, 2), "AU1.5": 1 - hge(pa, 2),
             "HO2.5": hge(ph, 3), "AO2.5": hge(pa, 3)}
    for k, t in SB_TESTS.items():
        probs[k] = sum(a * b for i, a in enumerate(ph) for j, b in enumerate(pa) if t(i, j))
    est = []
    # draw no bet straight from the real 1X2: a win bet plus enough on the draw to get the stake back
    for k, w in (("DNBH", "H"), ("DNBA", "A")):
        if not od.get(k):
            od[k] = max(1.01, round(od[w] * (od["X"] - 1) / od["X"], 2))
            est.append(k)
    for k in EST_KEYS:
        if k in est or od.get(k) or k not in probs or probs[k] <= 0:
            continue
        od[k] = max(1.01, round(1 / (probs[k] * ov), 2))
        est.append(k)
    if est:
        od["est"] = est
        od["xg"] = [round(lh, 2), round(la, 2)]
    return od


def fetch_odds(api, name, events):
    """Consensus pre-match odds for each upcoming event. Never raises: problems go into info."""
    out, info = {}, {"asked": 0, "priced": 0, "markets": set(), "row_fields": None, "error": None}
    for i, e in enumerate(events):
        if not e.get("id"):
            continue
        info["asked"] += 1
        try:
            rows = api.get_all("/odds/", f"{name}_odds" if i == 0 else None, event_id=e["id"],
                               is_live="false", bookmaker_slug="consensus", limit=200)
        except requests.HTTPError as ex:
            info["error"] = str(ex)
            if ex.response is not None and ex.response.status_code in (400, 401, 402, 403, 429):
                break  # the same problem would repeat for every match
            continue
        except Exception as ex:
            info["error"] = str(ex)
            continue
        if rows and info["row_fields"] is None:
            info["row_fields"] = sorted(rows[0].keys())
        info["markets"].update(str(first(r, "market", default="?")) for r in rows)
        od = parse_odds(rows)
        if od:
            estimate_odds(od)
            out[(e["h"], e["a"])] = od
            info["priced"] += 1
    info["markets"] = sorted(info["markets"])
    return out, info


def label(d):
    return f"{d.day} {d.strftime('%b')}"


def build_league(api, name, lid, today, cup=False):
    standings = [parse_standing(r) for r in api.get_all(f"/leagues/{lid}/standings/", f"{name}_standings")]
    if not standings:
        raise ValueError("no standings rows returned")
    past = api.get_all("/events/", f"{name}_past", league_id=lid, limit=200,  # 70 days: enough for each team's last 5
                       date_from=str(today - timedelta(days=70)), date_to=str(today))
    nxt = api.get_all("/events/", f"{name}_next", league_id=lid,  # cups pause for weeks between matchdays
                      date_from=str(today), date_to=str(today + timedelta(days=75 if cup else 21)))
    events = [parse_event(e) for e in past + nxt]
    seen, uniq = set(), []
    for e in events:  # drop duplicates from the two overlapping queries
        k = (e["d"], e["h"], e["a"])
        if k not in seen:
            seen.add(k)
            uniq.append(e)
    played = sorted((e for e in uniq if e["played"] and not e["live"]), key=lambda e: e["d"], reverse=True)
    results = sorted((e for e in uniq if e["played"]), key=lambda e: e["d"], reverse=True)[:10]
    fixtures = sorted((e for e in uniq if not e["played"] and e["d"] >= today), key=lambda e: e["d"])[:10]
    # ask every hour for every upcoming match (cups too), so odds reach the site as soon as they exist
    odds, odds_info = fetch_odds(api, name, fixtures)
    return (
        standings,
        [[label(e["d"]) + (" (live)" if e["live"] else ""), e["h"], e["a"], int(e["hs"]), int(e["as"]), e["id"]] for e in results],
        [[label(e["d"]), e["h"], e["a"], *(e["fc"] or [None, None, None]), e["id"], e.get("ko")] for e in fixtures],
        {} if cup else splits_from_results(api, name, lid, today, standings),
        odds,
        odds_info,
        [[label(e["d"]), e["h"], e["a"], int(e["hs"]), int(e["as"])] for e in played[:200]],
        fixtures,
    )


def comp_of(e):
    """Competition name of an event, when the reply says it."""
    lg = e.get("league")
    lid = first(e, "league_id") or (lg.get("id") if isinstance(lg, dict) else None)
    for d in (LEAGUES, CUPS):
        for k, v in d.items():
            if v == lid:
                return k
    name = first(e, "league_name", "competition_name", "tournament_name")
    if not name and isinstance(lg, dict):
        name = first(lg, "name")
    return name or ""


def match_dicts(v, depth=0):
    """Every object anywhere in a reply that looks like a match (has both teams and a date).
    The head-to-head reply format is not documented, so look everywhere."""
    out = []
    if depth > 6:
        return out
    if isinstance(v, dict):
        if first(v, "home_team", "home", "homeTeam") is not None and first(v, "away_team", "away", "awayTeam") is not None \
                and first(v, "event_date", "date", "start_time", "kickoff") is not None:
            return [v]
        for x in v.values():
            out += match_dicts(x, depth + 1)
    elif isinstance(v, list):
        for x in v:
            out += match_dicts(x, depth + 1)
    return out


def fetch_h2h(api, fixtures, canon, today):
    """Past meetings of the two teams for each upcoming cup match: {event id: [[iso, home, away, hs, as, comp], ...]}.
    Cached in h2h.json and refreshed weekly, so each match costs about one request. Never raises."""
    cache = json.loads(H2H_CACHE.read_text(encoding="utf-8")) if H2H_CACHE.exists() else {}
    ev = cache.setdefault("ev", {})
    info = {"asked": 0, "found": 0, "error": None}
    keep = {}
    for e in fixtures:
        k = str(e.get("id") or "")
        if not k:
            continue
        old = ev.get(k)
        if old and (today - date.fromisoformat(old["d"])).days < 7:
            keep[k] = old
            continue
        if info["error"] and "40" in info["error"]:
            continue  # a plan/permission problem would repeat for every match
        info["asked"] += 1
        try:
            r = api.s.get(f"{BASE}/events/{k}/h2h/", timeout=30)
            if r.status_code >= 400:
                info["error"] = f"HTTP {r.status_code}"
                continue
            data = r.json()
        except Exception as ex:
            info["error"] = str(ex)[:120]
            continue
        if not H2H_PROBE.exists():
            H2H_PROBE.write_text(json.dumps(data, indent=1, ensure_ascii=False)[:20000], encoding="utf-8")
        rows = []
        for x in match_dicts(data):
            try:
                m = parse_event(x)
            except Exception:
                continue
            if not m["played"] or m["live"] or str(m["id"]) == k or m["d"] >= today:
                continue
            rows.append([m["d"].isoformat(), canon(m["h"]), canon(m["a"]), int(m["hs"]), int(m["as"]), comp_of(x)])
        rows.sort(key=lambda r: r[0], reverse=True)
        keep[k] = {"d": today.isoformat(), "rows": rows[:10]}
        info["found"] += bool(rows)
    cache["ev"] = keep
    H2H_CACHE.write_text(json.dumps(cache, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    return {k: v["rows"] for k, v in keep.items()}, info


def inject(template, payload, out):
    html = Path(template).read_text(encoding="utf-8")
    blob = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    block = "/*DATA_START*/const LIVE=" + blob + ";/*DATA_END*/"
    new, n = re.subn(r"/\*DATA_START\*/.*?/\*DATA_END\*/", lambda m: block, html, flags=re.S)
    if n != 1:
        sys.exit(f"Could not find the data markers in {template}")
    Path(out).write_text(new, encoding="utf-8")



# --- make API team names match the names (and logos) used by the page ---
ALIASES = {
    "manchester city": "Man City", "manchester united": "Man United", "tottenham hotspur": "Tottenham",
    "newcastle united": "Newcastle", "brighton hove albion": "Brighton", "brighton and hove albion": "Brighton",
    "afc bournemouth": "Bournemouth", "wolverhampton wanderers": "Wolves", "west ham united": "West Ham",
    "internazionale": "Inter", "inter milan": "Inter", "ac milan": "AC Milan", "milan": "AC Milan",
    "bayern munchen": "Bayern Munich", "fc bayern munchen": "Bayern Munich", "borussia monchengladbach": "Mönchengladbach",
    "borussia m gladbach": "Mönchengladbach", "m gladbach": "Mönchengladbach", "gladbach": "Mönchengladbach",
    "bayer 04 leverkusen": "Bayer Leverkusen", "fsv mainz 05": "Mainz", "1 fsv mainz 05": "Mainz", "tsg hoffenheim": "Hoffenheim",
    "tsg 1899 hoffenheim": "Hoffenheim", "1 fc koln": "1. FC Köln", "fc koln": "1. FC Köln", "koln": "1. FC Köln",
    "paris saint germain": "Paris Saint-Germain", "psg": "Paris Saint-Germain", "olympique de marseille": "Marseille",
    "olympique marseille": "Marseille", "olympique lyonnais": "Lyon", "olympique lyon": "Lyon", "as monaco": "Monaco",
    "stade rennais": "Rennes", "stade rennais fc": "Rennes", "losc lille": "Lille", "stade brestois 29": "Brest",
    "rc lens": "Lens", "ogc nice": "Nice", "fc barcelona": "Barcelona", "atletico de madrid": "Atlético Madrid",
    "atletico madrid": "Atlético Madrid", "real betis balompie": "Real Betis", "deportivo alaves": "Alavés",
    "rcd espanyol barcelona": "Espanyol", "rcd espanyol": "Espanyol", "celta de vigo": "Celta Vigo",
    "deportivo a coruna": "Deportivo La Coruña", "rayo vallecano de madrid": "Rayo Vallecano", "athletic club": "Athletic Bilbao",
}
# European cup clubs: the API's spelling -> the site's name (which has the logo)
CUP_ALIASES = {
    "AC Sparta Praha": "Sparta Prague", "SK Slavia Praha": "Slavia Prague", "Club Brugge KV": "Club Brugge",
    "FC Ararat-Armenia": "Ararat-Armenia", "FC Viktoria Plzeň": "Viktoria Plzen", "Fenerbahçe": "Fenerbahce",
    "Beşiktaş JK": "Besiktas", "Ferencváros TC": "Ferencvaros", "GNK Dinamo Zagreb": "Dinamo Zagreb",
    "Hapoel Be'er Sheva": "Hapoel Beer Sheva", "Jagiellonia Białystok": "Jagiellonia Bialystok", "LASK": "LASK Linz",
    "Lech Poznań": "Lech Poznan", "Lillestrøm SK": "Lillestrom", "NEC Nijmegen": "NEC", "NK Celje": "Celje",
    "Olympiacos FC": "Olympiacos", "Omonia Nicosia": "Omonia", "RSC Anderlecht": "Anderlecht",
    "Royale Union Saint-Gilloise": "Union SG", "SK Sturm Graz": "Sturm Graz", "Sabah FK": "Sabah", "Viking FK": "Viking",
    "ŠK Slovan Bratislava": "Slovan Bratislava",
}
STOP = {"fc", "cf", "sc", "sk", "fk", "ac", "as", "us", "afc", "club", "de", "the", "ssc", "rc", "cd", "ud", "sv", "fsv", "tsg"}


def _norm(n):
    n = unicodedata.normalize("NFKD", n)
    n = "".join(c for c in n if not unicodedata.combining(c)).lower().replace("&", " and ").replace("ø", "o").replace("ł", "l")
    return re.sub(r"[^a-z0-9 ]", " ", n)


def known_names(template):
    """Every team the page has a logo for (the main LOGO list and the ones added later with Object.assign)."""
    html = Path(template).read_text(encoding="utf-8")
    names = []
    for m in re.finditer(r"(?:const LOGO=|Object\.assign\(LOGO,)(\{.*?\})\)?;", html, re.S):
        try:
            names += list(json.loads(m.group(1)).keys())
        except ValueError:
            pass
    return names


def make_canon(known):
    idx = {" ".join(t for t in _norm(k).split() if t not in STOP): k for k in known}
    CUP_AL = {" ".join(_norm(k).split()): v for k, v in CUP_ALIASES.items()}
    seen, unmatched = {}, set()

    def canon(name):
        if name in seen:
            return seen[name]
        n = " ".join(_norm(name).split())
        key = " ".join(t for t in n.split() if t not in STOP)
        out = ALIASES.get(n) or CUP_AL.get(n) or idx.get(key)
        if not out and idx:
            best = max(idx, key=lambda k: difflib.SequenceMatcher(None, key, k).ratio())
            if difflib.SequenceMatcher(None, key, best).ratio() >= 0.84:
                out = idx[best]
        if not out:
            out = name
            unmatched.add(name)
        seen[name] = out
        return out

    return canon, unmatched


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--template", default="football-predictor.html")
    p.add_argument("--out", default="index.html")
    p.add_argument("--debug", action="store_true", help="save raw API replies to ./debug")
    args = p.parse_args()

    token = os.environ.get("BSD_TOKEN")
    if not token:
        sys.exit("Set the BSD_TOKEN environment variable first.")
    api, today = Api(token, args.debug), date.today()
    canon, unmatched = make_canon(known_names(args.template))
    payload = {"D": {}, "MR": {}, "MF": {}, "HA": {}, "OD": {}, "LF": {}, "H2H": {}, "odds_info": {}, "updated": datetime.now(timezone.utc).strftime("%d %b %Y, %H:%M UTC")}

    for name, lid in {**LEAGUES, **CUPS}.items():
        try:
            cup = name in CUPS
            t, r, f, ha, od, oi, lf, fx = build_league(api, name, lid, today, cup)
            t = [[canon(x[0])] + x[1:] for x in t]
            r = [[x[0], canon(x[1]), canon(x[2])] + x[3:] for x in r]
            f = [[x[0], canon(x[1]), canon(x[2])] + x[3:] for x in f]
            payload["LF"][name] = [[x[0], canon(x[1]), canon(x[2])] + x[3:] for x in lf]
            ha = {canon(k): v for k, v in ha.items()}
            payload["D"][name], payload["MR"][name], payload["MF"][name] = t, r, f
            if ha:
                payload["HA"][name] = ha
            if od:
                payload["OD"][name] = {canon(h) + "|" + canon(a): v for (h, a), v in od.items()}
            payload["odds_info"][name] = oi
            if cup:
                h2h, hi = fetch_h2h(api, fx, canon, today)
                payload["H2H"][name] = {canon(e["h"]) + "|" + canon(e["a"]):
                                        [[r[0], canon(r[1]), canon(r[2])] + r[3:] for r in h2h[str(e["id"])]]
                                        for e in fx if str(e.get("id")) in h2h}
                print(f"      {name} head-to-head: {hi['found']} with past meetings, {hi['asked']} asked this run"
                      + (f" (error: {hi['error']})" if hi["error"] else ""))
            print(f"OK    {name}: {len(t)} teams, {len(r)} results, {len(f)} fixtures, "
                  f"home/away records: {'yes' if ha else 'NOT FOUND'}, "
                  f"odds: {oi['priced']}/{oi['asked']} fixtures, form: {len(lf)} past results"
                  + (f" (last error: {oi['error']})" if oi["error"] else ""))
        except Exception as ex:  # keep going; that league keeps its built-in data
            print(f"FAIL  {name}: {ex}")

    if unmatched:
        print("Team names not matched to a known logo (kept as the API spells them):", ", ".join(sorted(unmatched)))
    if not payload["D"]:
        sys.exit("No league updated. Run with --debug and send me the files in ./debug.")
    Path("football_data.json").write_text(json.dumps(payload, indent=1, ensure_ascii=False), encoding="utf-8")
    inject(args.template, payload, args.out)
    print(f"Wrote {args.out}")


if __name__ == "__main__":
    main()
