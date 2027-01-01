#!/usr/bin/env python3
"""
Brazilians in Europe tracker  -  ESPN + UEFA data, no API key needed
====================================================================

Finds every Brazilian who played in the Premier League, La Liga, Serie A,
Bundesliga, Ligue 1, Champions League, Europa League and Conference League
on a given day and gives each one a tracker rating out of 10. Also rates every
wonderkid (21 or under on the day, any nationality) in the same games, and
with --squads counts every player and every Brazilian in the five leagues' squads.

Sources combined for every game:
  * ESPN match data      - lineups, minutes, goals, assists, shots, saves, cards, fouls
  * ESPN live commentary - chances created, woodwork, penalties won/conceded/missed, injuries
                           (written from Opta's event feed)
  * ESPN player profiles - nationality, date of birth, position
  * UEFA match centre    - for European cup games: passes, pass accuracy, key passes,
                           tackles won, balls recovered, dribbles, distance covered,
                           UEFA Player of the Match

Usage
-----
  python espn_tracker.py                    # yesterday + today
  python espn_tracker.py --days-back 2      # today and the 2 days before
  python espn_tracker.py --date 2026-12-13
  python espn_tracker.py --from 2026-08-01 --to 2026-12-14

Writes one file per match day to out/days/<date>.json as
{"date", "source", "perfs": [Brazilians], "kids": [other wonderkids]} plus
out/status.json (and out/squads.json with --squads). Python 3.8+, standard library only.
"""

import argparse
import difflib
import json
import os
import re
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone

ESPN = "https://site.api.espn.com/apis/site/v2/sports/soccer"
ESPN_ATHLETE = "https://site.api.espn.com/apis/common/v3/sports/soccer/{slug}/athletes/{id}"
UEFA_MATCHES = ("https://match.uefa.com/v5/matches?competitionId={cid}&fromDate={a}&toDate={b}"
                "&offset=0&limit=100&order=ASC")
UEFA_LINEUPS = "https://match.uefa.com/v5/matches/{mid}/lineups"
UEFA_STATS = "https://matchstats.uefa.com/v1/player-statistics/{mid}"

COMPS = {
    "eng.1": "Premier League", "esp.1": "La Liga", "ita.1": "Serie A",
    "ger.1": "Bundesliga", "fra.1": "Ligue 1",
    "uefa.champions": "Champions League", "uefa.europa": "Europa League",
    "uefa.europa.conf": "Conference League",
}
UEFA_IDS = {"uefa.champions": 1, "uefa.europa": 14, "uefa.europa.conf": 2019}
LEAGUES = ["eng.1", "esp.1", "ita.1", "ger.1", "fra.1"]
KID_AGE = 21          # wonderkids: 21 or under on the day of the game, any nationality
KID_FIELDS = ("date", "competition", "player_id", "player", "position", "cat", "dob", "nat", "team", "opponent",
              "home", "score", "result", "starter", "minutes", "goals", "assists", "key_passes", "potm",
              "rating", "summary")
UEFA_NATIONS = {"BRA": "Brazil", "ENG": "England", "FRA": "France", "ESP": "Spain", "GER": "Germany",
                "ITA": "Italy", "POR": "Portugal", "NED": "Netherlands", "BEL": "Belgium", "ARG": "Argentina",
                "URU": "Uruguay", "COL": "Colombia", "CRO": "Croatia", "SRB": "Serbia", "SUI": "Switzerland",
                "AUT": "Austria", "DEN": "Denmark", "NOR": "Norway", "SWE": "Sweden", "POL": "Poland",
                "CZE": "Czechia", "TUR": "Türkiye", "GRE": "Greece", "SCO": "Scotland", "WAL": "Wales",
                "IRL": "Republic of Ireland", "NIR": "Northern Ireland", "UKR": "Ukraine", "USA": "United States",
                "MAR": "Morocco", "SEN": "Senegal", "CIV": "Ivory Coast", "NGA": "Nigeria", "GHA": "Ghana",
                "CMR": "Cameroon", "ALG": "Algeria", "JPN": "Japan", "KOR": "South Korea", "ECU": "Ecuador",
                "MEX": "Mexico", "CAN": "Canada", "HUN": "Hungary", "SVK": "Slovakia", "SVN": "Slovenia",
                "ROU": "Romania", "BUL": "Bulgaria", "ISR": "Israel", "GEO": "Georgia", "ALB": "Albania",
                "KOS": "Kosovo", "BIH": "Bosnia and Herzegovina", "MNE": "Montenegro", "MKD": "North Macedonia",
                "FIN": "Finland", "ISL": "Iceland", "CYP": "Cyprus", "AZE": "Azerbaijan", "KAZ": "Kazakhstan",
                "ARM": "Armenia", "PAR": "Paraguay", "VEN": "Venezuela", "CHI": "Chile", "PER": "Peru"}
SKIP_STATUS = {"STATUS_POSTPONED", "STATUS_CANCELED", "STATUS_ABANDONED", "STATUS_SUSPENDED"}
WORKERS = 6
COUNTS = Counter()

# ------------------------------------------------------------------ HTTP --


def get(url, tries=3):
    host = url.split("/")[2]
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (brazil-tracker)",
                                                       "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=30) as r:
                COUNTS[host] += 1
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code in (400, 404):
                return None
        except Exception:
            pass
        time.sleep(1 + 2 * i)
    COUNTS["errors"] += 1
    print(f"  ! request failed: {url}", file=sys.stderr)
    return None


def norm(s):
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9 ]+", " ", s).split()

# ------------------------------------------------------------- people --

PEOPLE = {}          # ESPN athlete id -> {"cit", "pos", "dob"}
MINE = set()         # athlete ids that are ours even when ESPN has no nationality for them, or a different one
_rosters_done = set()
_lock = threading.Lock()


def _person(a):
    dob = (a.get("dateOfBirth") or "")[:10] or None
    pos = ((a.get("position") or {}).get("abbreviation") or "")[:1].upper()
    return {"cit": a.get("citizenship") or "", "pos": pos, "dob": dob}


def load_roster(slug, team_id):
    with _lock:
        if (slug, team_id) in _rosters_done:
            return
        _rosters_done.add((slug, team_id))
    for a in (get(f"{ESPN}/{slug}/teams/{team_id}/roster") or {}).get("athletes", []):
        if isinstance(a, dict) and a.get("id"):
            PEOPLE[a["id"]] = _person(a)


def load_athlete(slug, aid):
    a = (get(ESPN_ATHLETE.format(slug=slug, id=aid)) or {}).get("athlete") or {}
    PEOPLE[aid] = _person(a) if a else {"cit": "", "pos": "", "dob": None}


def age_on(dob, day):
    """Age in whole years on `day` (YYYY-MM-DD), or None without a date of birth."""
    if not dob:
        return None
    b, d = date.fromisoformat(dob[:10]), date.fromisoformat(day[:10])
    return d.year - b.year - ((d.month, d.day) < (b.month, b.day))

# --------------------------------------------------------------- squads --


def squads():
    """Every player in the five leagues' first-team squads (ESPN squad lists).

    Returns per-league totals (players, Brazilians, under-21s) and the list of Brazilians."""
    teams = []
    for slug in LEAGUES:
        d = get(f"{ESPN}/{slug}/teams") or {}
        for t in (((d.get("sports") or [{}])[0].get("leagues") or [{}])[0]).get("teams", []):
            tm = t.get("team") or {}
            if tm.get("id"):
                teams.append((slug, tm["id"], tm.get("displayName") or ""))

    def roster(t):
        url = f"{ESPN}/{t[0]}/teams/{t[1]}/roster"
        athletes = (get(url) or {}).get("athletes", [])
        # In December, ESPN sometimes switches calendar-year clubs to empty next-season lists.
        if not athletes and date.today().month == 12 and t[0] in ("bra.1", "uru.1", "par.1"):
            athletes = (get(f"{url}?season={date.today().year}") or {}).get("athletes", [])
        return t, athletes

    with ThreadPoolExecutor(WORKERS) as pool:
        rosters = list(pool.map(roster, teams))
    today = date.today().isoformat()
    leagues, brazilians, seen = {}, [], set()
    for (slug, tid, tname), athletes in rosters:
        lg = leagues.setdefault(slug, {"league": COMPS[slug], "teams": 0, "players": 0, "brazilians": 0, "u21": 0})
        lg["teams"] += 1
        for a in athletes:
            if not isinstance(a, dict) or not a.get("id") or (slug, a["id"]) in seen:
                continue
            seen.add((slug, a["id"]))
            p = _person(a)
            PEOPLE.setdefault(a["id"], p)
            lg["players"] += 1
            age = age_on(p["dob"], today)
            if age is not None and age <= KID_AGE:
                lg["u21"] += 1
            if p["cit"] == "Brazil":
                lg["brazilians"] += 1
                brazilians.append({"id": a["id"], "name": a.get("displayName") or "", "team": tname,
                                   "league": COMPS[slug], "pos": p["pos"], "dob": p["dob"]})
    brazilians.sort(key=lambda b: (LEAGUES.index(next(s for s in LEAGUES if COMPS[s] == b["league"])), b["team"], b["name"]))
    return {"updated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "source": "ESPN squad lists",
            "leagues": [leagues[s] for s in LEAGUES if s in leagues], "brazilians": brazilians,
            "complete": len(rosters) == len(teams) and all(a for _, a in rosters)}

# ----------------------------------------------------------- commentary --

ASSIST_RE = re.compile(r"Assisted by (.+?)(?: with | following |\.\s*$|\.$)")


def parse_commentary(items, lookup):
    """Opta-style commentary lines -> per-athlete extra counts."""
    out = defaultdict(Counter)

    def who(name):
        return lookup.get(" ".join(norm(name)))

    for c in items or []:
        t = (c.get("text") or "").strip()
        if t.startswith(("Attempt missed", "Attempt saved", "Attempt blocked")) or " hits the " in t:
            m = ASSIST_RE.search(t)
            if m and who(m.group(1)):
                out[who(m.group(1))]["key_passes"] += 1
            if " hits the " in t and who(t.split(" (")[0]):
                out[who(t.split(" (")[0])]["woodwork"] += 1
        elif t.startswith("Penalty ") and "draws a foul" in t:
            m = re.search(r"\.\s*(.+?) draws a foul", t)
            if m and who(m.group(1)):
                out[who(m.group(1))]["pens_won"] += 1
        elif t.startswith("Penalty conceded by "):
            m = re.match(r"Penalty conceded by (.+?) \(", t)
            if m and who(m.group(1)):
                out[who(m.group(1))]["pens_conceded"] += 1
        elif t.startswith(("Penalty missed!", "Penalty saved!")):
            m = re.match(r"Penalty (?:missed|saved)!\s*(.+?) \(", t)
            if m and who(m.group(1)):
                out[who(m.group(1))]["pens_missed"] += 1
        elif t.startswith("Delay in match because of an injury"):
            m = re.search(r"injury (.+?) \(", t)
            if m and who(m.group(1)):
                out[who(m.group(1))]["injury"] += 1
    return out

# ----------------------------------------------------------------- UEFA --

_uefa_cache = {}


def uefa_candidates(slug, day):
    """Finished UEFA matches within a day either side of `day` for this competition."""
    key = (slug, day)
    if key not in _uefa_cache:
        d = date.fromisoformat(day)
        ms = get(UEFA_MATCHES.format(cid=UEFA_IDS[slug], a=(d - timedelta(1)).isoformat(),
                                     b=(d + timedelta(1)).isoformat())) or []
        _uefa_cache[key] = [m for m in ms if isinstance(m, dict) and m.get("status") == "FINISHED"]
    return _uefa_cache[key]


def _sim(a, b):
    return difflib.SequenceMatcher(None, " ".join(norm(a)), " ".join(norm(b))).ratio()


def uefa_match_for(slug, day, home_name, away_name, hs, as_):
    best, best_score = None, 0.0
    for m in uefa_candidates(slug, day):
        tot = (m.get("score") or {}).get("total") or {}
        if tot.get("home") != hs or tot.get("away") != as_:
            continue
        h = (m.get("homeTeam") or {}).get("internationalName", "")
        a = (m.get("awayTeam") or {}).get("internationalName", "")
        s = max(_sim(home_name, h), _sim(home_name.split()[0], h)) + max(_sim(away_name, a), _sim(away_name.split()[0], a))
        if s > best_score:
            best, best_score = m, s
    return best if best_score >= 0.6 else None


def uefa_details(m):
    """jersey/name lookups and per-player stats for one UEFA match."""
    mid = m["id"]
    lu = get(UEFA_LINEUPS.format(mid=mid)) or {}
    stats = get(UEFA_STATS.format(mid=mid)) or []
    by_id = {}
    for s in stats if isinstance(stats, list) else []:
        by_id[str(s.get("playerId"))] = {x.get("name"): x.get("value") for x in s.get("statistics") or []}
    sides = {}
    for side in ("homeTeam", "awayTeam"):
        players = []
        for x in (lu.get(side) or {}).get("field", []) + (lu.get(side) or {}).get("bench", []):
            p = x.get("player") or {}
            players.append({"id": str(p.get("id")), "jersey": str(x.get("jerseyNumber") or p.get("clubJerseyNumber") or ""),
                            "name": p.get("internationalName") or "", "short": p.get("clubShirtName") or "",
                            "country": p.get("countryCode"), "dob": p.get("birthDate")})
        sides["home" if side == "homeTeam" else "away"] = players
    potm = str((((m.get("playerOfTheMatch") or {}).get("player")) or {}).get("id") or "")
    return sides, by_id, potm


def num(v, cast=float):
    try:
        return cast(float(v))
    except (TypeError, ValueError):
        return None


def find_uefa_player(players, jersey, name):
    cand = [p for p in players if jersey and p["jersey"] == str(jersey)]
    for p in cand:
        if max(_sim(name, p["name"]), _sim(name, p["short"])) >= 0.45 or set(norm(name)) & set(norm(p["name"]) + norm(p["short"])):
            return p
    # Brazilian nicknames (ESPN "Alemão" = UEFA "João Victor Tornich"): same side, same shirt, Brazilian
    if len(cand) == 1 and cand[0]["country"] == "BRA":
        return cand[0]
    scored = sorted(players, key=lambda p: -max(_sim(name, p["name"]), _sim(name, p["short"])))
    if scored and max(_sim(name, scored[0]["name"]), _sim(name, scored[0]["short"])) >= 0.8:
        return scored[0]
    return None

# --------------------------------------------------------------- rating --

GOAL_VALUE = {"F": 1.0, "M": 1.15, "D": 1.3, "G": 1.3}
BASE_PASSES = {"G": 25, "D": 45, "M": 40, "F": 18}
BASE_ACC = {"G": 70, "D": 85, "M": 84, "F": 75}
BASE_TACKLES = {"G": 0, "D": 1.5, "M": 1.5, "F": 0.6}
BASE_RECOVERIES = {"G": 4, "D": 6, "M": 6, "F": 3}


def category(match_pos, roster_pos):
    p = (match_pos or "").upper()
    if p == "G":
        return "G"
    if p and p != "SUB":
        if p.startswith(("CD", "CB", "LB", "RB", "SW", "LWB", "RWB", "D")):
            return "D"
        if p.startswith(("DM", "CM", "AM", "LM", "RM", "M")):
            return "M"
        if p.startswith(("F", "CF", "LF", "RF", "LW", "RW", "ST", "S")):
            return "F"
    return roster_pos if roster_pos in ("G", "D", "M", "F") else "M"


def rate(p, gf, ga):
    """Tracker rating out of 10. None under 10 minutes."""
    mins, cat = p["minutes"], p["cat"]
    if mins < 10:
        return None
    f = min(mins, 90) / 90
    g, a, sot, sh = p["goals"], p["assists"], p["shots_on"], p["shots"]
    r = 6.4 + 0.3 * f * (1 if gf > ga else -1 if gf < ga else 0)
    r += g * GOAL_VALUE[cat] + a * 0.75
    r += max(0, sot - g) * 0.2 + max(0, sh - sot) * 0.05
    r += 0.15 * p["key_passes"] + 0.1 * p["woodwork"]
    r += 0.3 * p["pens_won"] - 0.5 * p["pens_conceded"] - 0.5 * p["pens_missed"]
    r += 0.08 * p["fouls_won"] - 0.08 * p["fouls_committed"]
    r -= 0.35 * p["yellow"] + 1.5 * p["red"] + 1.0 * p["own_goals"]
    clean = ga == 0 and mins >= 60
    if cat == "G":
        r += (0.8 if clean else 0) - 0.3 * p["conceded"] + 0.25 * p["saves"]
    elif cat == "D":
        r += 0.6 if clean else -0.2 * ga * f
    elif cat == "M" and clean:
        r += 0.2
    if p.get("passes") is not None:          # UEFA detail available
        u = 0.0
        if (p.get("passes_att") or 0) >= 15 and p.get("pass_acc") is not None:
            u += (p["pass_acc"] - BASE_ACC[cat]) * 0.01
        u += 0.006 * (p["passes"] - BASE_PASSES[cat] * f)
        u += 0.12 * ((p.get("tackles") or 0) - BASE_TACKLES[cat] * f)
        u += 0.04 * ((p.get("recoveries") or 0) - BASE_RECOVERIES[cat] * f)
        u += 0.10 * (p.get("dribbles") or 0)
        u += 0.05 * (p.get("clearances") or 0) if cat in ("D", "G") else 0
        u += 0.10 * (p.get("blocks") or 0)
        r += max(-0.6, min(1.0, u))
        if p.get("potm"):
            r += 0.2
    return round(max(3.0, min(10.0, r)), 1)

# -------------------------------------------------------------- summary --

WORDS = {1: "", 2: "twice", 3: "a hat-trick", 4: "four times"}


def summarize(p):
    bits, neg = [], []
    g, a = p["goals"], p["assists"]
    if g:
        bits.append("scored a hat-trick" if g == 3 else f"scored {WORDS.get(g, f'{g} times')}".strip())
        if not p["starter"]:
            bits[-1] += " off the bench"
    if a:
        bits.append("set up a goal" if a == 1 else f"set up {a} goals")
    if p["potm"]:
        bits.insert(0, "was UEFA Player of the Match")
    if p["key_passes"] >= 2:
        bits.append(f"created {p['key_passes']} chances")
    if p["cat"] == "G":
        if p["saves"] >= 3:
            bits.append(f"made {p['saves']} saves")
        if p["clean_sheet"]:
            bits.append("kept a clean sheet")
    elif p["cat"] == "D" and p["clean_sheet"]:
        bits.append("helped keep a clean sheet")
    if p["shots_on"] - g >= 2:
        bits.append(f"had {p['shots_on']} shots on target")
    if (p.get("tackles") or 0) >= 3:
        bits.append(f"won {p['tackles']} tackles")
    if (p.get("dribbles") or 0) >= 3:
        bits.append(f"completed {p['dribbles']} dribbles")
    if (p.get("passes") or 0) >= 40 and (p.get("pass_acc") or 0) >= 88:
        bits.append(f"completed {p['passes']} passes ({p['pass_acc']}%)")
    if p["woodwork"]:
        bits.append("hit the woodwork")
    if p["pens_won"]:
        bits.append("won a penalty")
    if p["red"]:
        neg.append("was sent off")
    elif p["yellow"]:
        neg.append("was booked")
    if p["pens_conceded"]:
        neg.append("gave away a penalty")
    if p["pens_missed"]:
        neg.append("missed a penalty")
    if p["own_goals"]:
        neg.append("scored an own goal")
    if p["injury"] and p["minutes"] < 80:
        neg.append("went off injured")
    if p["cat"] in ("G", "D") and p["conceded_team"] >= 3:
        neg.append(f"conceded {p['conceded_team']}")
    res = p["result"]
    gf, ga = p["score"].split("-")
    tail = {"W": f"in a {gf}-{ga} win", "D": f"in a {gf}-{ga} draw", "L": f"in a {gf}-{ga} defeat"}[res]
    if not bits and not neg:
        if p["minutes"] < 25:
            return f"Came on for {p['minutes']} minutes {tail}."
        return f"Quiet {p['minutes']}-minute game {tail}."
    parts = bits[:3] + neg[:2]
    text = parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]
    return text[0].upper() + text[1:] + f" {tail}."

# -------------------------------------------------------------- matches --


def minute(clock, full):
    m = re.match(r"\s*(\d+)", (clock or {}).get("displayValue") or "")
    if m:
        return min(int(m.group(1)), full)
    v = (clock or {}).get("value")
    return min(int(round(v / 60)), full) if v else None


def process_event(slug, ev, day):
    st_type = (ev.get("status") or {}).get("type") or {}
    if not st_type.get("completed") or st_type.get("name") in SKIP_STATUS:
        return []
    s = get(f"{ESPN}/{slug}/summary?event={ev['id']}")
    if not s or not s.get("rosters"):
        # A delayed lineup must not mark the game collected or erase its previous rows.
        raise ValueError("ESPN lineup unavailable")
    comp = s["header"]["competitions"][0]
    status = comp.get("status", {}).get("type", {})
    detail = (status.get("name", "") + " " + status.get("detail", "")).upper()
    full = 120 if any(x in detail for x in ("AET", "PEN", "EXTRA")) else 90
    competitors = comp.get("competitors", [])

    sub_in, sub_out = {}, {}
    for k in s.get("keyEvents", []):
        t = ((k.get("type") or {}).get("type") or "").lower()
        parts = [((p.get("athlete") or {}).get("id")) for p in k.get("participants", [])]
        m = minute(k.get("clock"), full)
        if m is None:
            continue
        if t == "substitution" and len(parts) >= 2:
            sub_in[parts[0]] = m
            sub_out[parts[1]] = m
        elif "red" in t and parts:
            sub_out.setdefault(parts[0], m)

    lookup = {}
    for side in s["rosters"]:
        for p in side.get("roster", []):
            lookup[" ".join(norm(p["athlete"].get("displayName")))] = p["athlete"]["id"]
    extra = parse_commentary(s.get("commentary"), lookup)

    uefa, uefa_br, uefa_jersey = None, set(), {}
    if slug in UEFA_IDS:
        home = next((c for c in competitors if c.get("homeAway") == "home"), None)
        away = next((c for c in competitors if c.get("homeAway") == "away"), None)
        if home and away:
            m = uefa_match_for(slug, day, home["team"].get("displayName", ""), away["team"].get("displayName", ""),
                               int(home.get("score") or 0), int(away.get("score") or 0))
            if m:
                uefa = uefa_details(m)
                uefa_br = {(side, p["jersey"]) for side, ps in uefa[0].items() for p in ps if p["country"] == "BRA"}
                uefa_jersey = {(side, p["jersey"]): p for side, ps in uefa[0].items() for p in ps if p["jersey"]}
    out = []
    for side in s["rosters"]:
        tid = (side.get("team") or {}).get("id")
        me = next((c for c in competitors if c["team"]["id"] == tid), None)
        opp = next((c for c in competitors if c["team"]["id"] != tid), None)
        if not me or not opp:
            continue
        gf, ga = int(me.get("score") or 0), int(opp.get("score") or 0)
        played = [p for p in side.get("roster", []) if p.get("starter") or p.get("subbedIn")]
        if any(p["athlete"]["id"] not in PEOPLE for p in played):
            load_roster(slug, tid)
        for p in played:
            aid = p["athlete"]["id"]
            if aid not in PEOPLE or not PEOPLE[aid]["cit"]:
                load_athlete(slug, aid)
            person = PEOPLE.get(aid, {"cit": "", "pos": "", "dob": None})
            key = (me.get("homeAway"), str(p.get("jersey")))
            up0 = uefa_jersey.get(key) or {}
            is_br = person["cit"] == "Brazil" or key in uefa_br or aid in MINE
            dob = person["dob"] or up0.get("dob")
            years = age_on(dob, day)
            if not is_br and (years is None or years > KID_AGE):
                continue                      # neither Brazilian nor a wonderkid
            nat = "Brazil" if is_br else person["cit"] or UEFA_NATIONS.get(up0.get("country"), up0.get("country") or "")
            st = {x["name"]: x.get("value") or 0 for x in p.get("stats", []) if x.get("name")}
            start = 0 if p.get("starter") else sub_in.get(aid, 70)
            mins = max(0, sub_out.get(aid, full) - start)
            match_pos = (p.get("position") or {}).get("abbreviation") or ""
            cat = category(match_pos, person["pos"])
            ex = extra.get(aid, Counter())
            perf = {
                "event_id": ev["id"], "date": day, "competition": COMPS[slug],
                "player_id": aid, "player": p["athlete"].get("displayName"),
                "position": match_pos if match_pos not in ("", "SUB") else cat, "cat": cat,
                "dob": dob, "nat": nat, "team": me["team"].get("displayName"),
                "opponent": opp["team"].get("displayName"), "home": me.get("homeAway") == "home",
                "score": f"{gf}-{ga}", "result": "W" if gf > ga else "L" if gf < ga else "D",
                "starter": bool(p.get("starter")), "minutes": mins,
                "goals": int(st.get("totalGoals", 0)), "assists": int(st.get("goalAssists", 0)),
                "shots": int(st.get("totalShots", 0)), "shots_on": int(st.get("shotsOnTarget", 0)),
                "key_passes": ex["key_passes"], "saves": int(st.get("saves", 0)),
                "conceded": int(st.get("goalsConceded", 0)), "conceded_team": ga,
                "clean_sheet": ga == 0 and mins >= 60,
                "yellow": int(st.get("yellowCards", 0)), "red": int(st.get("redCards", 0)),
                "own_goals": int(st.get("ownGoals", 0)),
                "fouls_won": int(st.get("foulsSuffered", 0)), "fouls_committed": int(st.get("foulsCommitted", 0)),
                "woodwork": ex["woodwork"], "pens_won": ex["pens_won"], "pens_conceded": ex["pens_conceded"],
                "pens_missed": ex["pens_missed"], "injury": ex["injury"] > 0,
                "potm": False, "sources": ["ESPN"],
                "_jersey": p.get("jersey"), "_side": me.get("homeAway"),
            }
            out.append(perf)

    if uefa:
        sides, stats, potm = uefa
        for perf in out:
            up = find_uefa_player(sides.get(perf["_side"], []), perf["_jersey"], perf["player"])
            if not up:
                continue
            us = stats.get(up["id"]) or {}
            perf["dob"] = perf["dob"] or up["dob"]
            if us.get("passes_completed") is not None:
                perf.update({
                    "passes": num(us.get("passes_completed"), int) or 0,
                    "passes_att": num(us.get("passes_attempted"), int) or 0,
                    "pass_acc": num(us.get("passes_accuracy"), int),
                    "tackles": num(us.get("tackles_won"), int) or 0,
                    "recoveries": num(us.get("recovered_ball"), int) or 0,
                    "dribbles": num(us.get("dribbling_successful"), int) or 0,
                    "clearances": num(us.get("clearance_completed"), int) or 0,
                    "blocks": num(us.get("blocked"), int) or 0,
                    "distance": num(us.get("distance_covered")),
                    "top_speed": num(us.get("top_speed")),
                })
                kp = num(us.get("key_passes"), int)
                if kp is not None:
                    perf["key_passes"] = kp
                mo = num(us.get("minutes_played_official"), int)
                if mo:
                    perf["minutes"] = mo
            perf["potm"] = bool(potm) and up["id"] == potm
            perf["sources"] = ["ESPN", "UEFA"]

    for perf in out:
        gf, ga = (int(x) for x in perf["score"].split("-"))
        perf["clean_sheet"] = ga == 0 and perf["minutes"] >= 60
        perf["rating"] = rate(perf, gf, ga)
        perf["summary"] = summarize(perf)
        for k in ("_jersey", "_side", "fouls_committed", "own_goals", "conceded", "conceded_team", "injury", "passes_att", "clearances", "blocks"):
            perf.pop(k, None)
    return out


def scrape_day(day):
    """-> (matches, Brazilian performances, wonderkid performances by non-Brazilians), best first."""
    ymd = day.replace("-", "")
    jobs = []
    with ThreadPoolExecutor(WORKERS) as pool:
        boards = list(pool.map(lambda sl: (sl, get(f"{ESPN}/{sl}/scoreboard?dates={ymd}")), COMPS))
        for slug, sb in boards:
            for ev in (sb or {}).get("events", []):
                jobs.append((slug, ev))
        results = list(pool.map(lambda j: process_event(j[0], j[1], day), jobs))
    best = lambda p: (p["rating"] is None, -(p["rating"] or 0))
    perfs, kids = [], []
    for p in (p for r in results for p in r):
        if p["nat"] == "Brazil":
            p.pop("nat")                      # every entry in perfs is Brazilian
            perfs.append(p)
        else:
            kids.append({k: p[k] for k in KID_FIELDS if k in p})
    return len(jobs), sorted(perfs, key=best), sorted(kids, key=best)

# ----------------------------------------------------------- db helpers --


def read_saved_docs(path):
    """Read a db_get/db_list as_file dump: one JSON object per line with id, version."""
    docs = {}
    if path and os.path.exists(path):
        for line in open(path, encoding="utf-8"):
            i = line.find("{")
            if i < 0:
                continue
            try:
                obj = json.loads(line[i:])
            except ValueError:
                continue
            if obj.get("id") and obj.get("version"):
                docs[obj["id"]] = obj["version"]
    return docs


def plan_writes(out, days_list, meta_dumps):
    """Print the db_write_files entries for this run's output, with ifVersion where needed.

    days_list: db_list("days") as_file dump. meta_dumps: db_list("meta") or db_get("meta/...") dumps."""
    days_v, meta_v = read_saved_docs(days_list), {}
    for path in meta_dumps:
        meta_v.update(read_saved_docs(path))
    status_file = os.path.join(out, "status.json")
    status = json.load(open(status_file))
    ops = []
    for d in status.get("days_written", []):
        op = {"op": "set", "path": f"days/{d}", "file_path": os.path.abspath(os.path.join(out, "days", d + ".json"))}
        if d in days_v:
            op["ifVersion"] = days_v[d]
        ops.append(op)
    for name in status.get("meta_written", []) + ["status"]:
        op = {"op": "set", "path": f"meta/{name}", "file_path": os.path.abspath(os.path.join(out, name + ".json"))}
        if name in meta_v:
            op["ifVersion"] = meta_v[name]
        ops.append(op)
    print(json.dumps(ops, indent=1))

# ----------------------------------------------------------------- main --


def main():
    ap = argparse.ArgumentParser(description="Track Brazilians in Europe (ESPN + UEFA)")
    ap.add_argument("--date")
    ap.add_argument("--from", dest="start")
    ap.add_argument("--to", dest="end")
    ap.add_argument("--days-back", type=int, help="scrape today and the N days before it")
    ap.add_argument("--out", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "out"))
    ap.add_argument("--squads", action="store_true",
                    help="also count every player and every Brazilian in the five leagues' squads (squads.json)")
    ap.add_argument("--no-days", action="store_true", help="skip the match days (with --squads)")
    ap.add_argument("--plan", action="store_true", help="print db_write_files entries for the last run")
    ap.add_argument("--days-list", help="db_list(days) as_file dump, for --plan")
    ap.add_argument("--meta-list", help="db_list(meta) as_file dump, for --plan")
    ap.add_argument("--status-get", help="db_get(meta/status) as_file dump, for --plan (older routine)")
    a = ap.parse_args()

    if a.plan:
        plan_writes(a.out, a.days_list, [p for p in (a.meta_list, a.status_get) if p])
        return

    today = date.today()
    if a.date:
        days = [a.date]
    elif a.days_back is not None:
        days = [(today - timedelta(n)).isoformat() for n in range(a.days_back, -1, -1)]
    elif a.start:
        s, e = date.fromisoformat(a.start), date.fromisoformat(a.end) if a.end else today
        days = [(s + timedelta(n)).isoformat() for n in range((e - s).days + 1)]
    else:
        days = [(today - timedelta(1)).isoformat(), today.isoformat()]

    if a.no_days:
        days = []
    os.makedirs(os.path.join(a.out, "days"), exist_ok=True)
    written, meta = [], []
    for d in days:
        n, perfs, kids = scrape_day(d)
        if perfs or kids:
            with open(os.path.join(a.out, "days", d + ".json"), "w", encoding="utf-8") as f:
                json.dump({"date": d, "source": "ESPN + UEFA", "perfs": perfs, "kids": kids}, f,
                          ensure_ascii=False, separators=(",", ":"))
            written.append(d)
            t = next((p for p in perfs if p["rating"] is not None), None)
            top = f" Top: {t['player']} ({t['team']}) {t['rating']} - {t['summary']}" if t else ""
            print(f"{d}: {n} matches, {len(perfs)} Brazilians, {len(kids)} other wonderkids.{top}", flush=True)
        else:
            print(f"{d}: {n} matches, no Brazilians or wonderkids", flush=True)
    if a.squads:
        s = squads()
        if s["complete"]:
            with open(os.path.join(a.out, "squads.json"), "w", encoding="utf-8") as f:
                json.dump(s, f, ensure_ascii=False, separators=(",", ":"))
            meta.append("squads")
            print(f"squads: {sum(x['players'] for x in s['leagues'])} players, {len(s['brazilians'])} Brazilians", flush=True)
        else:
            print("squads: some squad lists didn't load, so they weren't saved", file=sys.stderr)
    status = {"updated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
              "sources": ["ESPN match data", "ESPN/Opta commentary", "ESPN player profiles", "UEFA match centre"],
              "days_written": written, "meta_written": meta, "failed_requests": COUNTS["errors"]}
    with open(os.path.join(a.out, "status.json"), "w") as f:
        json.dump(status, f)
    print("requests:", dict(COUNTS), file=sys.stderr)
    if COUNTS["errors"]:
        print(f"WARNING: {COUNTS['errors']} requests failed; some games may be missing.", file=sys.stderr)


if __name__ == "__main__":
    main()
