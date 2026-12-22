#!/usr/bin/env python3
"""
Collects team details for the FootEdge team pages.

For every team in the top 5 leagues it stores, once a day:
  - the coach (team profile)
  - the squad: shirt number, position, nationality, birth date, injuries
  - each player's season stats (all competitions): games, minutes,
    goals, assists, rating, xG, xA, shots, cards, saves
  - the formation and starting XI of the team's last match
and, for every league and European cup, the top scorers, assists,
yellow cards and red cards (about 4 requests per competition a day).

Results go to teams.json, which the site loads when someone opens a team.
Team ids and last matches come from stats.json (written by
collect_stats.py), so this runs after it in the hourly workflow. Teams are
refreshed once a day, oldest first, with a request cap per run and per day.

Usage: BSD_TOKEN=... python collect_teams.py [--max-requests 220]
"""
import argparse
import json
import os
import sys
from datetime import date, datetime, timezone
from pathlib import Path

import requests

import update_data as ud

STORE = Path("teams.json")
PROBE = Path("teams_probe.json")   # one raw sample of each reply, to check the format
STATS = Path("stats.json")
DATA = Path("football_data.json")
DAILY_CAP = 600                     # requests per UTC day for this script (plan: 7,500 in total)


class Budget(Exception):
    pass


class Api:
    def __init__(self, token, store, max_run):
        self.s = requests.Session()
        self.s.headers["Authorization"] = f"Token {token}"
        self.store, self.max_run, self.run_used = store, max_run, 0
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if store.get("day") != day:
            store["day"], store["used"] = day, 0

    def get(self, path, **params):
        if self.store["used"] >= DAILY_CAP or self.run_used >= self.max_run:
            raise Budget()
        self.store["used"] += 1
        self.run_used += 1
        r = self.s.get(ud.BASE + path, params=params, timeout=30)
        if r.status_code == 404:
            return None
        if r.status_code == 429:
            raise Budget()
        r.raise_for_status()
        return r.json()


def trim(v, depth=0):
    """Keep the probe small: the first few items of every list."""
    if isinstance(v, list):
        return [trim(x, depth + 1) for x in v[:3]]
    if isinstance(v, dict):
        return {k: trim(x, depth + 1) for k, x in v.items()}
    return v


def num(v, nd=None):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return 0
    return round(f, nd) if nd is not None else int(round(f))


def pname(p):
    """A player's name: the short name when there is one (fits small spaces)."""
    if not isinstance(p, dict):
        return str(p or "")
    return str(p.get("short_name") or p.get("name") or "")


def parse_squad(data):
    out = []
    for p in (data or {}).get("players") or []:
        if not isinstance(p, dict) or p.get("id") is None:
            continue
        out.append([p["id"], p.get("name") or p.get("short_name") or "", p.get("short_name") or "",
                    p.get("position") or "", p.get("jersey_number"), p.get("nationality") or "",
                    (p.get("date_of_birth") or "")[:10], p.get("availability") or "available",
                    p.get("injury_type") or "", (p.get("injury_expected_return") or "")[:10]])
    return out


# per player: id, name, games, minutes, goals, assists, rating, xG, xA, shots, on target,
# key passes, yellow, red, saves, goals conceded
def parse_player_stats(data):
    out = []
    for r in (data or {}).get("players") or []:
        p = r.get("player") if isinstance(r, dict) else None
        if not isinstance(p, dict) or p.get("id") is None:
            continue
        out.append([p["id"], p.get("name") or p.get("short_name") or "", num(r.get("matches")), num(r.get("minutes")),
                    num(r.get("goals")), num(r.get("goal_assist")), num(r.get("avg_rating"), 2),
                    num(r.get("expected_goals"), 2), num(r.get("expected_assists"), 2),
                    num(r.get("total_shots")), num(r.get("shots_on_target")), num(r.get("key_pass")),
                    num(r.get("yellow_card")), num(r.get("red_card")), num(r.get("saves")), num(r.get("goals_conceded"))])
    return out


def parse_lineup(data, tid, tname, canon):
    """The team's side of a match lineup: formation and starting XI as [id, name, position, number]."""
    sides = (data or {}).get("lineups")
    if not isinstance(sides, dict):
        return None
    for key in ("home", "away"):
        s = sides.get(key)
        if not isinstance(s, dict):
            continue
        if s.get("team_id") == tid or canon(ud.team_name(s.get("team_name")) or "") == tname:
            xi = [[p.get("id"), pname(p), p.get("position") or "", p.get("jersey_number")]
                  for p in s.get("players") or [] if isinstance(p, dict)]
            if not xi:
                return None
            return {"f": s.get("formation") or "", "xi": xi, "side": key,
                    "st": data.get("lineup_status") or ""}
    return None


TOPS = ("scorers", "assists", "yellowcards", "redcards")


def parse_leaders(data, canon):
    """Leaderboard rows as [player id, name, position, team, value, matches]."""
    rows = (data or {}).get("leaders") if isinstance(data, dict) else data
    out = []
    for r in rows or []:
        if not isinstance(r, dict) or not r.get("player_name"):
            continue
        v = r.get("value")
        try:
            v = float(v)
            v = int(v) if v.is_integer() else round(v, 2)
        except (TypeError, ValueError):
            v = 0
        out.append([r.get("player_id"), r["player_name"], r.get("position") or "",
                    canon(ud.team_name(r.get("team_name")) or ""), v, num(r.get("matches"))])
    return out


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--max-requests", type=int, default=220, help="most API requests in one run")
    args = p.parse_args()
    token = os.environ.get("BSD_TOKEN")
    if not token:
        sys.exit("Set the BSD_TOKEN environment variable first.")
    if not STATS.exists():
        sys.exit("stats.json not found: run collect_stats.py first (it finds the team ids).")

    store = json.loads(STORE.read_text(encoding="utf-8")) if STORE.exists() else {}
    store.setdefault("t", {})
    api = Api(token, store, args.max_requests)
    canon, _ = ud.make_canon(ud.known_names("football-predictor.html"))
    st = json.loads(STATS.read_text(encoding="utf-8"))
    ids = {canon(n): tid for n, tid in (st.get("teams") or {}).items() if n and tid}
    data = json.loads(DATA.read_text(encoding="utf-8")) if DATA.exists() else {}
    league_of = {}
    for lg, rows in (data.get("D") or {}).items():
        if lg in ud.LEAGUES:
            for r in rows:
                league_of[canon(r[0])] = lg
    # each team's last finished match (any competition), from the collected match list
    last = {}
    for k, m in (st.get("m") or {}).items():
        for side, opp, venue in (("h", "a", "H"), ("a", "h", "A")):
            t = m.get(side)
            if t in ids and (t not in last or m["d"] > last[t]["d"]):
                last[t] = {"id": k, "d": m["d"], "c": m.get("c", ""), "o": m.get(opp, ""), "v": venue,
                           "s": m.get("s")}
    probe = json.loads(PROBE.read_text(encoding="utf-8")) if PROBE.exists() else {}
    today = date.today().isoformat()
    T = store["t"]
    seasons, done, errors = {}, 0, []

    def season_of(lg):
        if lg not in seasons:
            r = api.get(f"/leagues/{ud.LEAGUES[lg]}/season/")
            s = (r or {}).get("season") or {}
            seasons[lg] = s.get("id")
            probe.setdefault("season", trim(r))
        return seasons[lg]

    # teams not refreshed today, the oldest first (a team whose last match changed counts as old)
    todo = [n for n in ids if n in league_of]
    todo.sort(key=lambda n: (T.get(n, {}).get("at") == today and T.get(n, {}).get("lm") == (last.get(n) or {}).get("id"),
                             T.get(n, {}).get("at", "")))
    try:
        # 1. league leaderboards, once a day (small, so they come first)
        top = store.setdefault("top", {})
        for lg, lid in {**ud.LEAGUES, **ud.CUPS}.items():
            if (top.get(lg) or {}).get("at") == today:
                continue
            rec = {"at": today, "s": {}}
            for k in TOPS:
                try:
                    r = api.get(f"/leagues/{lid}/top/{k}/", limit=20)
                    probe.setdefault("top_" + k, trim(r))
                    rec["s"][k] = parse_leaders(r, canon)
                except Budget:
                    raise
                except Exception as e:
                    errors.append(f"{lg} top {k}: {e}")
            if any(rec["s"].values()):
                top[lg] = rec
        # 2. team details
        for name in todo:
            old = T.get(name, {})
            lm = last.get(name)
            if old.get("at") == today and old.get("lm") == (lm or {}).get("id"):
                break  # everything after this is fresh too
            tid, rec = ids[name], {"id": ids[name], "lg": league_of[name], "at": today}
            try:
                prof = api.get(f"/teams/{tid}/")
                probe.setdefault("profile", trim(prof))
                coach = (prof or {}).get("coach")
                if isinstance(coach, dict) and coach.get("name"):
                    rec["coach"] = [coach.get("id"), coach["name"], (coach.get("since") or "")[:10]]
                sq = api.get(f"/teams/{tid}/squad/")
                probe.setdefault("squad", trim(sq))
                rec["sq"] = parse_squad(sq)
                sid = season_of(league_of[name])
                if sid:
                    ps = api.get(f"/teams/{tid}/player-stats/", season_id=sid)
                    probe.setdefault("player_stats", trim(ps))
                    rec["ps"] = parse_player_stats(ps)
                if lm:
                    lu = api.get(f"/events/{lm['id']}/lineups/")
                    probe.setdefault("lineups", trim(lu))
                    rec["lm"] = lm["id"]
                    side = parse_lineup(lu, tid, name, canon)
                    if side:
                        rec["lu"] = {**side, "d": lm["d"], "c": lm["c"], "o": lm["o"], "v": lm["v"], "s": lm["s"]}
            except Budget:
                raise
            except Exception as e:  # one team failing must not stop the others
                errors.append(f"{name}: {e}")
                continue
            # keep older parts when a reply came back empty this time
            for k in ("coach", "sq", "ps", "lu"):
                if not rec.get(k) and old.get(k):
                    rec[k] = old[k]
            T[name] = rec
            done += 1
    except Budget:
        print("Request cap reached; the remaining teams are done on the next runs.")

    store["updated"] = datetime.now(timezone.utc).strftime("%d %b %Y, %H:%M UTC")
    STORE.write_text(json.dumps(store, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    PROBE.write_text(json.dumps(probe, indent=1, ensure_ascii=False), encoding="utf-8")
    have = sum(1 for n in todo if T.get(n, {}).get("at") == today)
    print(f"Teams refreshed this run: {done} · up to date today: {have}/{len(todo)} · "
          f"requests: {api.run_used} this run, {store['used']} today")
    print("With squad:", sum(1 for t in T.values() if t.get("sq")), "· with player stats:",
          sum(1 for t in T.values() if t.get("ps")), "· with lineup:", sum(1 for t in T.values() if t.get("lu")))
    print("Leaderboards:", ", ".join(f"{lg} {sum(len(v) for v in t['s'].values())}" for lg, t in store.get("top", {}).items()) or "none")
    for e in errors[:10]:
        print("  error:", e)


if __name__ == "__main__":
    main()
