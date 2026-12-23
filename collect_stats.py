#!/usr/bin/env python3
"""
Collects per-match statistics for the FootEdge Analyzer.

For every finished match this season of each team in the top 5 leagues
(league matches, plus cups and European games once a day) it stores the
score, the half-time score, and shots on target, corners and cards for the
full match and for each half. Results go to stats.json, which the site
loads when someone opens the Analyzer.

Runs in the hourly GitHub workflow after update_data.py. Stats for a match
are fetched once and kept, so after the first catch-up each run only adds
the newest matches. A daily request cap keeps the API plan safe.

Usage: BSD_TOKEN=... python collect_stats.py [--max-requests 150]
"""
import argparse
import json
import os
import sys
from datetime import date, datetime, timezone
from pathlib import Path

import requests

import update_data as ud

STORE = Path("stats.json")
PROBE = Path("stats_probe.json")   # one raw sample of each reply, to check the format
DAILY_CAP = 2500                    # requests per UTC day for this script (plan: 7,500 in total)
STATS = {"sot": ("shots_on_target", "shotsOnTarget", "shots_on_goal"),
         "cor": ("corner_kicks", "corners", "cornerKicks"),
         "yc": ("yellow_cards", "yellowCards", "yellow"),
         "rc": ("red_cards", "redCards", "red")}
# full match only (keeps stats.json small): possession %, all shots, big chances, and xG (a decimal)
EXTRA = {"pos": ("ball_possession", "possession", "ballPossession"),
         "sh": ("total_shots", "totalShots", "shots"),
         "bc": ("big_chances", "bigChances")}
XG = ("xg", "expected_goals", "expectedGoals")
HALVES = {"f": (None, "full", "all", "match", "full_time", "total"),
          "h1": ("first_half", "1st_half", "firstHalf", "1st", "half_1", "ht"),
          "h2": ("second_half", "2nd_half", "secondHalf", "2nd", "half_2")}


class Budget(Exception):
    pass


class Api:
    def __init__(self, token, store):
        self.s = requests.Session()
        self.s.headers["Authorization"] = f"Token {token}"
        self.store = store
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if store.get("day") != day:
            store["day"], store["used"] = day, 0
        self.run_used = 0

    def get(self, path, **params):
        if self.store["used"] >= DAILY_CAP or self.run_used >= self.max_run:
            raise Budget()
        self.store["used"] += 1
        self.run_used += 1
        r = self.s.get(ud.BASE + path, params=params, timeout=30)
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return r.json()

    def get_all(self, path, **params):
        rows, data = [], self.get(path, **params)
        for _ in range(10):
            if data is None:
                break
            rows += ud.unwrap(data)
            nxt = data.get("next") if isinstance(data, dict) else None
            if not nxt:
                break
            if self.store["used"] >= DAILY_CAP or self.run_used >= self.max_run:
                raise Budget()
            self.store["used"] += 1
            self.run_used += 1
            r = self.s.get(nxt, timeout=30)
            r.raise_for_status()
            data = r.json()
        return rows


def num(v):
    if isinstance(v, dict):  # e.g. {"actual": 3} or {"value": 3}
        v = ud.first(v, "actual", "value", "total", "count")
    try:
        return None if v is None or v == "" else int(round(float(str(v).rstrip("%"))))
    except (TypeError, ValueError):
        return None


def numf(v):
    """xG: a decimal, sometimes wrapped as {"actual": 1.13}."""
    if isinstance(v, dict):
        v = ud.first(v, "actual", "value", "total")
    try:
        return None if v is None or v == "" else round(float(v), 2)
    except (TypeError, ValueError):
        return None


def side_block(block, side):
    """block['home'] / block['away'], tolerating a few other layouts."""
    if not isinstance(block, dict):
        return None
    v = block.get(side) or block.get(side + "_team") or block.get(side[0])
    return v if isinstance(v, dict) else None


def parse_stats(raw):
    """-> {'f': {'sot':[h,a],...}, 'h1': {...}, 'h2': {...}} with only the halves that have data."""
    if isinstance(raw, list) and raw and isinstance(raw[0], dict):
        raw = raw[0]
    if not isinstance(raw, dict):
        return {}
    raw = raw.get("stats") if isinstance(raw.get("stats"), dict) else raw
    out = {}
    for half, keys in HALVES.items():
        block = None
        for k in keys:
            block = raw if k is None else raw.get(k)
            if side_block(block, "home") and side_block(block, "away"):
                break
            block = None
        if block is None:
            continue
        h, a = side_block(block, "home"), side_block(block, "away")
        vals = {}
        for key, names in STATS.items():
            hv, av = num(ud.first(h, *names)), num(ud.first(a, *names))
            if hv is not None and av is not None:
                vals[key] = [hv, av]
        if half == "f":
            for key, names in EXTRA.items():
                hv, av = num(ud.first(h, *names)), num(ud.first(a, *names))
                if hv is not None and av is not None:
                    vals[key] = [hv, av]
            hv, av = numf(ud.first(h, *XG)), numf(ud.first(a, *XG))
            if hv is not None and av is not None:
                vals["xg"] = [hv, av]
        if vals:
            out[half] = vals
    return out


def ht_from_event(e):
    """Half-time score from the event object, if it carries one."""
    for hk, ak in (("home_score_ht", "away_score_ht"), ("ht_home_score", "ht_away_score"),
                   ("half_time_home_score", "half_time_away_score"), ("home_score_period1", "away_score_period1"),
                   ("home_ht_score", "away_ht_score"), ("home_halftime_score", "away_halftime_score")):
        h, a = num(e.get(hk)), num(e.get(ak))
        if h is not None and a is not None:
            return [h, a]
    for key in ("score", "scores", "half_time_score", "halftime_score", "ht_score", "periods"):
        v = e.get(key)
        if isinstance(v, dict):
            for sub in ("ht", "half_time", "halftime", "first_half", "period1", "1h", "p1"):
                s = v.get(sub)
                if isinstance(s, dict):
                    h, a = num(ud.first(s, "home", "home_score")), num(ud.first(s, "away", "away_score"))
                    if h is not None and a is not None:
                        return [h, a]
                if isinstance(s, (list, tuple)) and len(s) == 2 and None not in (num(s[0]), num(s[1])):
                    return [num(s[0]), num(s[1])]
            h, a = num(ud.first(v, "ht_home", "home_ht", "halftime_home")), num(ud.first(v, "ht_away", "away_ht", "halftime_away"))
            if h is not None and a is not None:
                return [h, a]
        if isinstance(v, str) and "-" in v and key in ("half_time_score", "halftime_score", "ht_score"):
            p = v.replace(" ", "").split("-")
            if len(p) == 2 and None not in (num(p[0]), num(p[1])):
                return [num(p[0]), num(p[1])]
    return None


def ht_from_incidents(raw, final):
    """Count goals scored up to half-time from the incident list; None if unclear."""
    rows = raw if isinstance(raw, list) else ud.unwrap(raw) if raw else []
    goals = [i for i in rows if isinstance(i, dict) and str(i.get("type", "")).lower() == "goal"]
    h = a = 0
    for g in goals:
        side = g.get("is_home")
        if side is None:
            t = str(ud.first(g, "team", "side", "team_side", default="")).lower()
            side = True if "home" in t else False if "away" in t else None
        if side is None:
            return None
        period = str(ud.first(g, "period", "half", default="")).lower()
        minute = num(ud.first(g, "minute", "time"))
        first_half = ("1" in period or "first" in period) if period else (minute is not None and minute <= 45 and not g.get("added_time_second_half"))
        if minute is None and not period:
            return None
        if first_half:
            if side:
                h += 1
            else:
                a += 1
    if final and (h > final[0] or a > final[1]):
        return None
    return [h, a]


def league_id(e):
    lg = e.get("league")
    return ud.first(e, "league_id") or (lg.get("id") if isinstance(lg, dict) else lg if isinstance(lg, int) else None)


def comp_name(e, lid_to_name, api=None, probe=None):
    """The competition's name. Events only carry a league number, so an unknown
    number is looked up once (GET /leagues/{id}/) and remembered in stats.json."""
    lg = e.get("league")
    lid = league_id(e)
    if lid in lid_to_name:
        return lid_to_name[lid]
    names = api.store.setdefault("lg", {}) if api else {}
    if lid is not None and str(lid) in names:
        return names[str(lid)] or "Other"
    if api and lid is not None:
        try:
            raw = api.get(f"/leagues/{lid}/")
        except requests.HTTPError:
            raw = None
        if probe is not None and raw and "league" not in probe:
            probe["league"] = raw
        n = ud.first(raw, "name", "short_name", "display_name") if isinstance(raw, dict) else None
        if n and isinstance(raw, dict) and raw.get("country") and n.lower() in ("cup", "super cup", "league cup"):
            c = raw["country"]
            n = f"{ud.first(c, 'name') if isinstance(c, dict) else c} {n}"
        names[str(lid)] = n
        if n:
            return n
    name = ud.first(e, "league_name", "competition_name", "tournament_name")
    if not name and isinstance(lg, dict):
        name = ud.first(lg, "name", "short_name")
    if not name:
        for k in ("competition", "tournament"):
            v = e.get(k)
            name = ud.first(v, "name") if isinstance(v, dict) else v if isinstance(v, str) else None
            if name:
                break
    return name or "Other"


def is_friendly(name):
    return "friendl" in str(name).lower()


def team_id(e, side):
    v = e.get(side + "_team")
    return ud.first(e, side + "_team_id") or (v.get("id") if isinstance(v, dict) else None)


def trim(v, depth=0):
    """Keep the probe small: the first few items of every list."""
    if isinstance(v, list):
        return [trim(x, depth + 1) for x in v[:4]]
    if isinstance(v, dict):
        return {k: trim(x, depth + 1) for k, x in v.items()}
    return v


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--max-requests", type=int, default=150, help="most API requests in one run")
    args = p.parse_args()
    token = os.environ.get("BSD_TOKEN")
    if not token:
        sys.exit("Set the BSD_TOKEN environment variable first.")

    store = json.loads(STORE.read_text(encoding="utf-8")) if STORE.exists() else {"m": {}, "teams": {}}
    api = Api(token, store)
    api.max_run = args.max_requests
    canon, _ = ud.make_canon(ud.known_names("football-predictor.html"))
    today = date.today()
    season_start = date(today.year if today.month >= 7 else today.year - 1, 7, 1)
    lid_to_name = {v: k for k, v in {**ud.LEAGUES, **ud.CUPS}.items()}
    probe = json.loads(PROBE.read_text(encoding="utf-8")) if PROBE.exists() else {}
    M, teams = store["m"], store["teams"]
    for m in M.values():  # keep stored names in step with the site's names (they can be improved later)
        m["h"], m["a"] = canon(m["h"]), canon(m["a"])
    for k in [k for k, m in M.items() if is_friendly(m.get("c"))]:
        del M[k]
    if store.get("v", 1) < 2:
        for k in [k for k, m in M.items() if m.get("c") == "Other"]:
            del M[k]
        store.pop("cups_day", None)
        store["v"] = 2
    found, added, refilled, errors = {}, 0, 0, []

    try:
        # 1. this season's finished league matches (every run: about 5-10 requests)
        for name, lid in {**ud.LEAGUES, **ud.CUPS}.items():  # every Champions/Europa League match too
            for e in api.get_all("/events/", league_id=lid, status="finished", limit=200,
                                 date_from=str(season_start), date_to=str(today)):
                if e.get("id") is not None:
                    found[str(e["id"])] = (e, name)
                if name in ud.CUPS:
                    continue  # other competitions are looked up only for top-5 league teams
                for side in ("home", "away"):
                    tid = team_id(e, side)
                    if tid:
                        teams[canon(ud.team_name(e.get(side + "_team")) or "")] = tid
        # 2. once a day: each team's other competitions (cups, Europe)
        if store.get("cups_day") != today.isoformat():
            for tname, tid in sorted(teams.items()):
                for e in api.get_all("/events/", team_id=tid, status="finished", limit=200,
                                     date_from=str(season_start), date_to=str(today)):
                    if e.get("id") is not None and str(e["id"]) not in found:
                        c = comp_name(e, lid_to_name, api, probe)
                        if not is_friendly(c):  # friendlies (rotated squads) would skew the stats
                            found[str(e["id"])] = (e, c)
            store["cups_day"] = today.isoformat()
        # 3. stats for matches not stored yet, newest first
        todo = sorted((k for k in found if k not in M), key=lambda k: str(ud.first(found[k][0], "event_date", "date", default="")), reverse=True)
        for k in todo:
            e, comp = found[k]
            try:
                ev = ud.parse_event(e)
            except Exception:
                continue
            if not ev["played"] or ev["live"]:
                continue
            raw = api.get(f"/events/{k}/stats/")
            if "stats" not in probe and raw:
                probe["stats"], probe["event"] = raw, e
            st = parse_stats(raw) if raw else {}
            ht = ht_from_event(e)
            if ht is None:
                inc = api.get(f"/events/{k}/incidents/")
                if "incidents" not in probe and inc:
                    probe["incidents"] = inc
                ht = ht_from_incidents(inc, [int(ev["hs"]), int(ev["as"])]) if inc else None
            M[k] = {"c": comp, "d": ev["d"].isoformat(), "h": canon(ev["h"]), "a": canon(ev["a"]),
                    "s": [int(ev["hs"]), int(ev["as"])], "ht": ht, **st}
            added += 1
        # 4. matches stored before possession, shots, big chances and xG were kept: fetch their stats
        #    again, newest first, with what this run has left (each match is tried once: "x2")
        refill = sorted((k for k, m in M.items() if "f" in m and "pos" not in m["f"] and not m.get("x2")),
                        key=lambda k: M[k].get("d", ""), reverse=True)
        for k in refill:
            if api.run_used >= api.max_run - 5:
                break
            raw = api.get(f"/events/{k}/stats/")
            st = parse_stats(raw) if raw else {}
            if st.get("f"):
                M[k]["f"] = {**M[k]["f"], **st["f"]}
            M[k]["x2"] = 1
            refilled += 1
    except Budget:
        errors.append("request cap reached, the rest comes next run")
    except requests.HTTPError as ex:
        errors.append(f"API error {ex.response.status_code if ex.response is not None else '?'}")
    except requests.RequestException as ex:
        errors.append(f"network error: {ex.__class__.__name__}")

    store["todo"] = len([k for k in found if k not in M]) if found else store.get("todo", 0)
    store["updated"] = datetime.now(timezone.utc).strftime("%d %b %Y, %H:%M UTC")
    store["since"] = season_start.isoformat()
    STORE.write_text(json.dumps(store, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    if probe:
        PROBE.write_text(json.dumps(trim(probe), indent=1, ensure_ascii=False), encoding="utf-8")
    left = len([k for k in found if k not in M])
    have = sum(1 for m in M.values() if "f" in m)
    old = sum(1 for m in M.values() if "f" in m and "pos" not in m["f"] and not m.get("x2"))
    print(f"Extra stats (possession, shots, big chances, xG): +{refilled} older matches filled in, {old} still to do.")
    print(f"Stats: +{added} matches ({len(M)} stored, {have} with shots/corners/cards, {left} still to fetch). "
          f"Requests today: {store['used']}/{DAILY_CAP}." + (" " + "; ".join(errors) if errors else ""))


if __name__ == "__main__":
    main()
