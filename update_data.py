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
import os
import re
import sys
import unicodedata
from datetime import date, timedelta
from pathlib import Path

import requests

BASE = "https://sports.bzzoiro.com/api/v2"
LEAGUES = {"Premier League": 1, "La Liga": 3, "Serie A": 4, "Bundesliga": 5, "Ligue 1": 6}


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
        if self.debug:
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


def fetch_splits(api, name, lid, overall):
    """Try common query-string names for the home/away tables.
    Keeps the first one whose table differs from the overall table."""
    total = {r[0]: r[1] + r[2] + r[3] for r in overall}
    out = {}
    for side, key in (("home", "h"), ("away", "a")):
        for param in ("type", "venue", "side", "view", "table"):
            try:
                rows = [parse_standing(r) for r in
                        api.get_all(f"/leagues/{lid}/standings/", f"{name}_{side}", **{param: side})]
            except Exception:
                continue
            if rows and any(r[1] + r[2] + r[3] != total.get(r[0]) for r in rows):
                for r in rows:
                    out.setdefault(r[0], {})[key] = r[1:]  # [W, D, L, GF, GA]
                break
    return out if out and all(len(v) == 2 for v in out.values()) else {}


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
    return {"d": d, "h": h, "a": a, "hs": hs, "as": as_, "played": played, "live": live, "fc": forecast(e)}


def label(d):
    return f"{d.day} {d.strftime('%b')}"


def build_league(api, name, lid, today):
    standings = [parse_standing(r) for r in api.get_all(f"/leagues/{lid}/standings/", f"{name}_standings")]
    if not standings:
        raise ValueError("no standings rows returned")
    past = api.get_all("/events/", f"{name}_past", league_id=lid,
                       date_from=str(today - timedelta(days=12)), date_to=str(today))
    nxt = api.get_all("/events/", f"{name}_next", league_id=lid,
                      date_from=str(today), date_to=str(today + timedelta(days=21)))
    events = [parse_event(e) for e in past + nxt]
    seen, uniq = set(), []
    for e in events:  # drop duplicates from the two overlapping queries
        k = (e["d"], e["h"], e["a"])
        if k not in seen:
            seen.add(k)
            uniq.append(e)
    results = sorted((e for e in uniq if e["played"]), key=lambda e: e["d"], reverse=True)[:10]
    fixtures = sorted((e for e in uniq if not e["played"] and e["d"] >= today), key=lambda e: e["d"])[:10]
    return (
        standings,
        [[label(e["d"]) + (" (live)" if e["live"] else ""), e["h"], e["a"], int(e["hs"]), int(e["as"])] for e in results],
        [[label(e["d"]), e["h"], e["a"], *(e["fc"] or [None, None, None])] for e in fixtures],
        fetch_splits(api, name, lid, standings),
    )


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
STOP = {"fc", "cf", "sc", "sk", "fk", "ac", "as", "us", "afc", "club", "de", "the", "ssc", "rc", "cd", "ud", "sv", "fsv", "tsg"}


def _norm(n):
    n = unicodedata.normalize("NFKD", n)
    n = "".join(c for c in n if not unicodedata.combining(c)).lower().replace("&", " and ").replace("ø", "o")
    return re.sub(r"[^a-z0-9 ]", " ", n)


def known_names(template):
    html = Path(template).read_text(encoding="utf-8")
    m = re.search(r"const LOGO=(\{.*?\});\n", html, re.S)
    return list(json.loads(m.group(1)).keys()) if m else []


def make_canon(known):
    idx = {" ".join(t for t in _norm(k).split() if t not in STOP): k for k in known}
    seen, unmatched = {}, set()

    def canon(name):
        if name in seen:
            return seen[name]
        n = " ".join(_norm(name).split())
        key = " ".join(t for t in n.split() if t not in STOP)
        out = ALIASES.get(n) or idx.get(key)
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
    payload = {"D": {}, "MR": {}, "MF": {}, "HA": {}, "updated": today.strftime("%d %b %Y")}

    for name, lid in LEAGUES.items():
        try:
            t, r, f, ha = build_league(api, name, lid, today)
            t = [[canon(x[0])] + x[1:] for x in t]
            r = [[x[0], canon(x[1]), canon(x[2])] + x[3:] for x in r]
            f = [[x[0], canon(x[1]), canon(x[2])] + x[3:] for x in f]
            ha = {canon(k): v for k, v in ha.items()}
            payload["D"][name], payload["MR"][name], payload["MF"][name] = t, r, f
            if ha:
                payload["HA"][name] = ha
            print(f"OK    {name}: {len(t)} teams, {len(r)} results, {len(f)} fixtures, "
                  f"home/away records: {'yes' if ha else 'NOT FOUND'}")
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
