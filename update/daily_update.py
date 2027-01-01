"""Find new games for the online page without ESPN.

Claude's cloud can't reach ESPN, but it can reach GitHub, where open-matchday
(https://github.com/oladeeayo/open-matchday) republishes ESPN's player stats once a day.
This keeps the players we track and rates them with the formula in espn_tracker.py.

    python daily_update.py                 write every new day to new/
    python daily_update.py saved.json      leave out what the page already has (saved.json is a db_list of "days")
    python daily_update.py --check         compare with the full ESPN ratings in data/
    python daily_update.py --players       rebuild players.json from data/
    python daily_update.py --next          write each club's next game to data/next.json

The source has no chances created, penalties won or missed, or UEFA passing stats, so these ratings are
marked early. A player who isn't in players.json is skipped, because the source doesn't list nationality.
"""
import csv
import unicodedata
import difflib
import functools
import hashlib
import datetime as dt
import io
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from espn_tracker import COMPS, category, rate, summarize

HERE = Path(__file__).resolve().parent
SOURCE = "https://raw.githubusercontent.com/oladeeayo/open-matchday/master/"
NO_TIME = "01:00"  # the source is on Lagos time, an hour ahead of UTC all year, so a game with no time yet shows as 01:00
LOOK_BACK = 3  # days re-read each time, because the source corrects late results
FOLDERS = {
    "Premier League": "ENG_1_premier-league", "La Liga": "ESP_1_la-liga", "Serie A": "ITA_1_serie-a",
    "Bundesliga": "GER_1_bundesliga", "Ligue 1": "FRA_1_ligue-1", "Champions League": "UEFA_1_champions-league",
    "Europa League": "UEFA_1_europa-league", "Conference League": "UEFA_1_conference-league",
    "Primeira Liga": "POR_1_primeira-liga", "Eredivisie": "NED_1_eredivisie", "Süper Lig": "TUR_1_super-lig",
    "Belgian Pro League": "BEL_1_pro-league", "Scottish Premiership": "SCO_1_premiership",
    "Greek Super League": "GRE_1_super-league", "Austrian Bundesliga": "AUT_1_bundesliga",
    "Russian Premier League": "RUS_1_premier-liga", "Danish Superliga": "DEN_1_superliga",
    "Allsvenskan": "SWE_1_allsvenskan", "Eliteserien": "NOR_1_eliteserien", "Championship": "ENG_2_championship",
    "La Liga 2": "ESP_2_segunda-division", "2. Bundesliga": "GER_2_2-bundesliga", "Serie B": "ITA_2_serie-b",
    "Ligue 2": "FRA_2_ligue-2", "Eerste Divisie": "NED_2_eerste-divisie", "Scottish Championship": "SCO_2_championship",
    "League One": "ENG_3_league-one", "League Two": "ENG_4_league-two", "National League": "ENG_5_national-league",
    "FA Cup": "ENG_CUP_fa-cup", "EFL Cup": "ENG_CUP_efl-cup", "EFL Trophy": "ENG_CUP_efl-trophy",
    "Copa del Rey": "ESP_CUP_copa-del-rey", "DFB-Pokal": "GER_CUP_dfb-pokal", "Coppa Italia": "ITA_CUP_coppa-italia",
    "Italian Super Cup": "ITA_CUP_supercoppa", "Coupe de France": "FRA_CUP_coupe-de-france",
    "KNVB Cup": "NED_CUP_knvb-beker", "Scottish Cup": "SCO_CUP_scottish-cup", "Scottish League Cup": "SCO_CUP_league-cup",
    "Taça de Portugal": "POR_CUP_taca-de-portugal",
}


@functools.lru_cache(maxsize=None)  # every country reads the same files
def download(path, base=None):
    """The file's text, or None if the source doesn't have that file."""
    try:
        with urllib.request.urlopen((base or SOURCE) + path, timeout=60) as reply:
            return reply.read().decode("utf8")
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None
        raise


@functools.lru_cache(maxsize=None)  # and reading them once is enough too. Nobody changes the rows
def table(text):
    return list(csv.DictReader(io.StringIO(text or "", newline="")))


def number(value):
    return int(value or 0)


def fix_minutes(team, full):
    """The source gives a starter who scored or was booked the minute of that, not the minute he left.

    Someone comes on for each player who leaves, so those minutes show when starters really went off.
    With more than one candidate this takes their average, so it can be some minutes out.
    """
    came_on = Counter(full - r["minutes"] for r in team if not r["starter"])
    unsure = []
    for r in (r for r in team if r["starter"] and r["minutes"] < full and not r["red"]):
        if came_on[r["minutes"]]:
            came_on[r["minutes"]] -= 1
        else:
            unsure.append(r)
    left_at = sorted(came_on.elements())
    left_at += [full] * (len(unsure) - len(left_at))
    for r in unsure:
        possible = [m for m in left_at if m >= r["minutes"]] or [full]
        r["minutes"] = round(sum(possible) / len(possible))


def appearances(competition, players_csv, results_csv, tracked, since):
    """Rated rows for tracked players in one competition from a date on."""
    scores = {(r["date"], r["home"], r["away"]): (number(r["ft_home"]), number(r["ft_away"])) for r in table(results_csv)}
    matches = defaultdict(list)
    for r in table(players_csv):
        if r["date"] >= since:
            matches[r["date"], r["home"], r["away"]].append(r)
    out = []
    for key, rows in matches.items():
        if key not in scores or not any(r["player_id"] in tracked for r in rows):
            continue
        for r in rows:
            r.update({k: number(r[k]) for k in r if k in STATS}, starter=r["starter"] == "1",
                     minutes=20 if r["minutes"] == "" else number(r["minutes"]))  # espn_tracker's guess for a missing sub time
        full = max(90, *(r["minutes"] for r in rows))
        names = {r["side"]: r["team"] for r in rows}
        for side in "HA":
            fix_minutes([r for r in rows if r["side"] == side], full)
        for r in rows:
            if r["player_id"] in tracked and len(names) == 2:
                out.append(appearance(competition, key, scores[key], names, r, tracked[r["player_id"]]))
    return out


STATS = {"goals", "assists", "shots", "sot", "fouls_committed", "fouls_suffered", "yellow", "red", "own_goals", "saves", "goals_conceded"}


def appearance(competition, key, score, names, r, person):
    name, born, role = person[:3]
    home = r["side"] == "H"
    ours, theirs = score if home else score[::-1]
    cat = category(r["position"], role)
    p = dict(event_id="om-" + re.sub(r"\W+", "-", "-".join(key).lower()), date=key[0], competition=competition,
             player_id=r["player_id"], player=name, cat=cat, position=r["position"] if r["position"] not in ("", "SUB") else cat,
             team=names[r["side"]], opponent=names["A" if home else "H"], home=home, score=f"{ours}-{theirs}",
             result="W" if ours > theirs else "L" if ours < theirs else "D", starter=r["starter"], minutes=r["minutes"],
             goals=r["goals"], assists=r["assists"], shots=r["shots"], shots_on=r["sot"], saves=r["saves"],
             conceded=r["goals_conceded"], conceded_team=theirs, clean_sheet=theirs == 0 and r["minutes"] >= 60,
             yellow=r["yellow"], red=r["red"], own_goals=r["own_goals"], fouls_won=r["fouls_suffered"], fouls_committed=r["fouls_committed"],
             key_passes=0, woodwork=0, pens_won=0, pens_conceded=0, pens_missed=0, injury=False, potm=False)
    p.update(rating=rate(p, ours, theirs), summary=summarize(p), early=True)
    if born and re.fullmatch(r"age:\d{1,3}", born):
        # Age as of the most recent build. Do not infer a birthday from it.
        p["dob"] = born
    elif born:  # legacy books contained a year and month
        year, month = map(int, born.split("-"))
        p["match_age"] = int(key[0][:4]) - year - (int(key[0][5:7]) < month)
        p["dob"] = f"age:{p['match_age']}"
    return p


KEEP = ("event_id date competition player_id player position cat dob match_age team opponent home score starter minutes "
        "goals assists shots shots_on saves clean_sheet yellow red rating summary early").split()


def slim(p):
    return {k: p[k] for k in KEEP if p.get(k) or k == "rating"}


def scoreboard(day, results, rows, names):
    """The last match day's scores for the strip at the top of the page."""
    here = defaultdict(list)
    for p in rows:
        if p["date"] == day:
            here[p["event_id"]].append(dict(id=p["player_id"], name=p["player"], side="home" if p["home"] else "away"))
    games = []
    for competition, text in results.items():
        for r in table(text):
            event = "om-" + re.sub(r"\W+", "-", "-".join((r["date"], r["home"], r["away"])).lower())
            if r["date"] == day and (here[event] or competition in COMPS.values()):  # the big five leagues and UEFA, or a Brazilian played
                games.append(dict(id="", competition=competition, start=day, state="post", status="FT", complete=True, home=names.get((competition, r["home"]), r["home"]),
                                  homeGoals=r["ft_home"], away=names.get((competition, r["away"]), r["away"]), awayGoals=r["ft_away"], players=here[event]))
    return dict(date=day, checked=dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), games=games)


def collect(since, tracked):
    def files(item):
        competition, folder = item
        return competition, *(download(f"data/{folder}/{kind}_2627.csv") for kind in ("players", "results", "fixtures"))
    with ThreadPoolExecutor(8) as pool:
        found = list(pool.map(files, FOLDERS.items()))
    rows = [p for competition, players, results, _ in found if players and results
            for p in appearances(competition, players, results, tracked, since)]
    clubs = {p[3] for p in tracked.values()}
    return rows, {competition: results for competition, _, results, _ in found if results}, next_games(found, clubs), season_games(found, clubs), club_names(found)


def bare(club):
    """A club's name without accents, punctuation or the FC part, so "Le Havre" finds "Le Havre AC"."""
    plain = unicodedata.normalize("NFD", club.lower()).encode("ascii", "ignore").decode()
    return "".join(w for w in re.findall(r"[a-z0-9]+", plain) if w not in ("fc", "ac", "afc", "cf", "sc", "cd", "fk", "club"))


_names = {}


def club_names(found):
    """{(competition, the source's spelling): the name ESPN uses}. The source sometimes spells one club two ways in the same league."""
    key = tuple(map(hash, found))
    if key in _names:
        return _names[key]
    names, spelled = {}, defaultdict(set)
    for competition, players, results, fixtures in found:
        for r in table(players):
            names[competition, r["home"] if r["side"] == "H" else r["away"]] = r["team"]
        for r in table(results) + table(fixtures):
            spelled[competition] |= {r["home"], r["away"]}
    everyone = {bare(team): team for team in names.values()}
    for competition, clubs in spelled.items():
        here = {bare(team): team for (c, _), team in names.items() if c == competition}
        for club in clubs:
            if (competition, club) not in names:
                close = difflib.get_close_matches(bare(club), here, 1, .84)
                longer = [name for name in here if len(bare(club)) > 4 and name.startswith(bare(club)) or len(bare(club)) > 6 and name.endswith(bare(club)) or len(bare(club)) > 6 and bare(club) in name]
                names[competition, club] = here[close[0]] if close else here[longer[0]] if len(longer) == 1 else everyone.get(bare(club), club)
    _names[key] = names
    return names


CUP = re.compile(r"Cup|Copa|Coppa|Coupe|Pokal|Taça|Trophy|Champions League|Europa League|Conference League")


def season_games(found, clubs):
    """Every game left for clubs with a Brazilian, packed small: when it starts in UTC, then places in the lists of competitions and clubs.

    `hard` is the clubs in the top quarter of their league on points per game this season.
    """
    names, today, games, hard = club_names(found), dt.date.today().isoformat(), {}, set()
    usual = {(competition, r["home"] if r["side"] == "H" else r["away"]) for competition, players, _, _ in found for r in table(players)}
    for competition, _, results, _ in found:
        if results and not CUP.search(competition):
            points = defaultdict(list)
            for r in table(results):
                gap = number(r["ft_home"]) - number(r["ft_away"])
                points[names[competition, r["home"]]].append(3 if gap > 0 else gap == 0)
                points[names[competition, r["away"]]].append(3 if gap < 0 else gap == 0)
            rank = sorted((c for c in points if len(points[c]) >= 8), key=lambda c: -sum(points[c]) / len(points[c]))
            hard |= set(rank[:round(len(rank) / 4)])
    for competition, _, _, fixtures in found:
        for r in table(fixtures):
            home, away = names[competition, r["home"]], names[competition, r["away"]]
            if r["date"] >= today and (home in clubs or away in clubs):
                start = r["date"][2:].replace("-", "")
                if r["time"] not in ("", NO_TIME):
                    start = (dt.datetime.fromisoformat(f"{r['date']}T{r['time']}") - dt.timedelta(hours=1)).strftime("%y%m%d%H%M")
                # When a club is spelled two ways, its games are listed twice, sometimes with an old date. The usual spelling has the right one.
                trust = ((competition, r["home"]) in usual) + ((competition, r["away"]) in usual), len(start), start
                pair = games.setdefault((competition, home, away), [])
                twin = next((g for g in pair if abs((dt.datetime.strptime(g[1][:6], "%y%m%d") - dt.datetime.strptime(start[:6], "%y%m%d")).days) < 45), None)
                if twin and trust > twin[0]:
                    pair[pair.index(twin)] = (trust, start)
                elif not twin:
                    pair.append((trust, start))
    games = {(start, *match) for match, dates in games.items() for _, start in dates}
    comps, teams = sorted({g[1] for g in games}), sorted({club for g in games for club in g[2:]})
    return dict(comps=comps, clubs=teams, hard=[teams.index(c) for c in sorted(hard) if c in teams],
                games=[[start, comps.index(c), teams.index(h), teams.index(a)] for start, c, h, a in sorted(games)])


def ahead(schedule):
    """What a schedule says from today on, so two of them can be compared."""
    if not schedule:
        return None
    today, comps, teams = dt.date.today().strftime("%y%m%d"), schedule["comps"], schedule["clubs"]
    return {(g[0], comps[g[1]], teams[g[2]], teams[g[3]]) for g in schedule["games"] if g[0][:6] >= today}, {teams[i] for i in schedule["hard"]}


def next_games(found, clubs):
    """Each club's next game, under the club name ESPN uses. The two sources spell some clubs differently."""
    names, out = club_names(found), {}
    today = dt.date.today().isoformat()
    for competition, _, _, fixtures in found:
        for r in table(fixtures):
            if r["date"] < today:
                continue
            for us, them in (("home", "away"), ("away", "home")):
                club = names[competition, r[us]]
                start = f"{r['date']}T{r['time']}:00+01:00" if r["time"] not in ("", NO_TIME) else r["date"]
                if club in clubs and (club not in out or start < out[club]["start"]):
                    out[club] = dict(start=start, competition=competition, opponent=names[competition, r[them]], home=us == "home")
    return out


def saved_days(path):
    """{date: (version, data)} from a db_list saved to a file, whichever way it is laid out."""
    text, docs = Path(path).read_text(encoding="utf8"), {}

    def walk(value):
        if isinstance(value, dict):
            if "id" in value and "version" in value:
                docs[value["id"]] = (value["version"], value.get("data") or {})
            else:
                for item in value.values():
                    walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)
    try:
        walk(json.loads(text))
    except ValueError:
        for line in text.splitlines():
            if line.startswith("{"):
                walk(json.loads(line))
    return docs


def feed(repo):
    """Where the collector's files are. SCOUT_FEED points somewhere else for tests."""
    return os.environ.get("SCOUT_FEED") or f"https://raw.githubusercontent.com/{repo}/main/"


def own_copy(repo, book, saved):
    """The same updates from Enzo's own collector on GitHub, which reads ESPN every hour. None if it isn't there or has stopped."""
    base = feed(repo) + book.get("folder", "") + "data/"
    get = lambda name: json.loads(download(name, base))
    try:
        info = get("summary.json")
        hours = (dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(info["updated"])).total_seconds() / 3600
        if hours > 30:
            print(f"WARNING: {repo} last collected {hours:.0f} hours ago, so it may have stopped. Using the other source.")
            return None
        recent = (dt.date.today() - dt.timedelta(days=LOOK_BACK + 1)).isoformat()
        days = [d for d in info["days"] if d > book["full_through"] and (d >= recent or d not in saved or any(p.get("early") for p in saved[d][1].get("perfs", [])))]
        with ThreadPoolExecutor(8) as pool:
            docs = {doc["date"]: {**doc, "perfs": [slim(p) for p in doc["perfs"]]} for doc in pool.map(lambda d: get(f"days/{d}.json"), days)}
        if any(re.match(r"\d{4}", str(p.get("dob", ""))) for doc in docs.values() for p in doc["perfs"]):
            print(f"WARNING: {repo} has a birth date in it. Using the other source.")
            return None
        board, clubs = get("scoreboard.json"), {p[3] for p in book["players"].values()}
        if board.get("games"):  # on a day without games, yesterday's scores stay up
            docs["scoreboard"] = {**board, "checked": info["updated"]}
        docs["next"] = {"next": {club: game for club, game in get("next.json").items() if club in clubs}}
        rows = sum(len(doc["perfs"]) for name, doc in docs.items() if name[:2] == "20")
        print(f"Read {repo}, collected {hours:.0f} hours ago. Newest games: {board['date']}. {rows} player games in the last few days.")
        return docs
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f"WARNING: couldn't read {repo} ({error!r}). Using the other source.")
        return None


def other_countries():
    """{code: its player list}: players-all.json next to this file on the page, or countries/ in the project."""
    shared = HERE / "players-all.json"
    if shared.exists():
        return json.loads(shared.read_text(encoding="utf8"))
    found = {}
    for path in HERE.glob("countries/*/players.json"):
        if path.parent.name != "br":
            book, no = json.loads(path.read_text(encoding="utf8")), json.loads((path.parent / "country.json").read_text(encoding="utf8")).get("not", {})
            found[path.parent.name] = {**book, "players": {i: p for i, p in book["players"].items() if i not in no}}
    return found


def new_games(every, country=""):
    """What changed for one country since the page's season data: {document name: document}, and what the page already has."""
    book = other_countries()[country] if country else json.loads((HERE / "players.json").read_text(encoding="utf8"))
    saved = {name[4:]: (version, doc["parts"][country]) for name, (version, doc) in every.items() if name.startswith("all-") and country in doc.get("parts", {})} if country else {name: doc for name, doc in every.items() if not name.startswith("all-")}
    docs = own_copy(book["repo"], book, saved) if book.get("repo") else None
    if docs is not None:
        rows, _, _, schedule, _ = collect((dt.date.today() - dt.timedelta(days=LOOK_BACK + 4)).isoformat(), book["players"])
        add_schedule(docs, schedule, saved)
        add_skipped(docs, rows, book["full_through"])
        return with_prices(docs, book), saved, book["full_through"]
    newest = max([d for d in saved if d[:2] == "20"] + [book["full_through"]])
    since = (dt.date.fromisoformat(newest) - dt.timedelta(days=LOOK_BACK)).isoformat()
    rows, results, coming, schedule, names = collect(since, book["players"])
    days = defaultdict(list)
    for p in sorted(rows, key=lambda p: (p["date"], p["competition"], p["team"], p["player"])):
        days[p["date"]].append(slim(p))
    docs = {day: dict(date=day, perfs=perfs) for day, perfs in days.items()}
    if days and max(days) >= newest:
        docs["scoreboard"] = scoreboard(max(days), results, rows, names)
    if coming:
        docs["next"] = dict(next=coming)
    add_schedule(docs, schedule, saved)
    built = json.loads(download("build_summary.json"))["generated_utc"]
    age = (dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(built.replace("Z", "+00:00"))).days
    print(f"Source last updated {built}." + (f" WARNING: that is {age} days ago, so it may have stopped." if age > 3 else ""))
    print(f"Newest games: {max(days) if days else newest}. {sum(len(d) for d in days.values())} player games since {since}.")
    return with_prices(docs, book), saved, book["full_through"]


def with_prices(docs, book):
    prices = new_prices(book) if book.get("repo") else {}
    xg = new_xg(book) if book.get("repo") else {}
    return {**docs, **({"prices": {"prices": prices}} if prices else {}), **({"xg": {"xg": xg}} if xg else {})}


def add_skipped(docs, rows, through):
    """ESPN doesn't know every player's nationality, so the collector misses some, like Kim Min-Su. The other source finds everyone on our list."""
    day = dt.date.fromisoformat
    have = {(str(p["player_id"]), (day(doc["date"]) + dt.timedelta(n)).isoformat()) for name, doc in docs.items() if name[:2] == "20" for p in doc["perfs"] for n in (-1, 0, 1)}
    for p in rows:
        if p["date"] > through and (str(p["player_id"]), p["date"]) not in have:
            docs.setdefault(p["date"], dict(date=p["date"], perfs=[]))["perfs"].append(slim(p))


def add_schedule(docs, schedule, saved):
    """Only when a game was added, moved or dropped. Games that have been played don't count as a change."""
    old = saved.get("schedule", (None, {}))[1].get("schedule")
    if schedule["games"] and ahead(schedule) != ahead(old):
        docs["schedule"] = dict(schedule=schedule)


def new_prices(book):
    """Prices newer than the page's own, from the collector's weekly prices.json. {} until it has run."""
    try:
        sold = json.loads(download("prices.json", feed(book["repo"])) or "{}").get("players", {})
    except (OSError, ValueError):
        return {}
    return {i: sold[p[4]][:2] for i, p in book["players"].items() if len(p) > 4 and p[4] in sold and sold[p[4]][1] > book["full_through"]}


CORE = "https://raw.githubusercontent.com/olbauday/FPL-Core-Insights/main/data/2026-2027/"
SHORT = {"Man City": "Manchester City", "Man Utd": "Manchester United", "Nott'm Forest": "Nottingham Forest", "Spurs": "Tottenham Hotspur", "Wolves": "Wolverhampton Wanderers"}


def core_rows(read):
    """Every Premier League player's season from FPL-Core-Insights (free to use with a link): chances, and where each shot was taken.
    read(path) gives a file's text. Rows look like the collector's xg.json, plus the shots [x, y, xG in hundredths, goal] and a short name."""
    table = lambda path: list(csv.DictReader(io.StringIO((read(path) or "").lstrip("\ufeff"))))
    number = lambda v: float(v or 0)
    names, teams = {}, {}
    total, shots, seen = defaultdict(lambda: [0, 0, 0, 0.0, 0, 0.0, 0]), defaultdict(list), set()
    for week in range(1, 39):
        place = f"By Tournament/Premier League/GW{week}/"
        played = [r for r in table(place + "playermatchstats.csv") if number(r["minutes_played"]) > 0]
        if not played:
            continue
        teams = {t["code"]: SHORT.get(t["name"], t["name"]) for t in table(place + "teams.csv")} or teams
        names.update({r["player_id"]: r for r in table(place + "players.csv")})
        for r in played:
            if (r["player_id"], r["match_id"]) in seen:
                continue
            seen.add((r["player_id"], r["match_id"]))
            t = total[r["player_id"]]
            for k, v in enumerate((1, number(r["minutes_played"]), number(r["goals"]), number(r["xg"]), number(r["assists"]), number(r["xa"]), number(r["total_shots"]))):
                t[k] += v
        for r in table(place + "shots.csv"):
            if r["player_id"] and r["outcome"] != "own-goal" and r["start_x"] and r["start_y"]:
                shots[str(int(float(r["player_id"])))].append([round(number(r["start_x"]), 1), round(number(r["start_y"]), 1), round(number(r["xg"]) * 100), int(r["outcome"] == "goal")])
    out = []
    for i, (games, minutes, goals, xg, assists, xa, count) in total.items():
        if n := names.get(i):
            full = f"{n['first_name']} {n['second_name']}".strip()
            where = shots.get(i, [])  # some shots have no name on them, so a map with many missing isn't shown at all
            out.append([full, teams.get(n["team_code"], ""), "Premier League", games, round(minutes), round(goals), round(xg, 2), round(assists), round(xa, 2), round(count), where if abs(len(where) - count) <= max(1, count * .12) else [], n["web_name"]])
    return out


def refresh_core(folder):
    """Once a day, on GitHub: site/core.json. If the source is away, yesterday's stays."""
    path, now = Path(folder) / "core.json", dt.datetime.now(dt.timezone.utc)
    try:
        old = json.loads(path.read_text(encoding="utf8"))["updated"]
        if now - dt.datetime.fromisoformat(old) < dt.timedelta(hours=20):
            return
    except (OSError, ValueError, KeyError):
        pass
    rows = core_rows(lambda name: download(urllib.parse.quote(name), CORE))
    if len(rows) > 300:
        path.write_text(json.dumps(dict(updated=now.isoformat(timespec="seconds"), players=rows), ensure_ascii=False, separators=(",", ":")), encoding="utf8")
    print(f"{len(rows)} Premier League players with chances")


def match_xg(rows, people):
    """{player: [goals, xG, assists, xA, shots, minutes, league, where the shots were]}. people: {player: (name, club)}.
    Other sites use longer or shorter names. The sure ones go first: same name and club, then the most words in common at the same
    club. Somebody who moved only counts if nobody shares his full name."""
    simple = lambda name: re.sub(r"[^a-z ]", "", unicodedata.normalize("NFD", name.replace("-", " ")).encode("ascii", "ignore").decode().lower()).strip()
    def at(club, titles):
        a = bare(club)
        return any(a == b or len(min(a, b, key=len)) > 3 and (a in b or b in a) for b in map(bare, titles.split(",")))
    known = [({simple(r[0]), simple(r[11])} if len(r) > 11 else {simple(r[0])}, r) for r in rows]
    people = {i: (simple(name), club) for i, (name, club) in people.items()}
    namesakes, out, used = Counter(name for name, _ in people.values()), {}, set()
    for step in ("same", "part", "moved"):
        for i, (name, club) in people.items():
            if i in out or not name:
                continue
            words = {w for w in name.split() if len(w) > 2} or {name}
            free = [(n, names, r) for n, (names, r) in enumerate(known) if n not in used]
            if step == "part":
                score = [(len(words & set(" ".join(names).split())), n, r) for n, names, r in free if at(club, r[1])]
                best = max((k for k, _, _ in score), default=0)
                found = [(n, r) for k, n, r in score if best and k == best]
            else:
                found = [(n, r) for n, names, r in free if name in names and (step == "moved" or at(club, r[1]))]
                if step == "moved" and (len(name.split()) < 2 or namesakes[name] > 1):
                    continue
            if len(found) == 1:
                n, r = found[0]
                used.add(n)
                out[i] = [r[5], r[6], r[7], r[8], r[9], r[4], r[2], *r[10:11]]
    return out


def new_xg(book):
    """Chances for one country's players: the Premier League from site/core.json, the other big leagues from xg.json while Understat is up."""
    rows = []
    for name in ("site/core.json", "xg.json"):
        try:
            rows += [r for r in json.loads(download(name, feed(book["repo"])) or "{}").get("players", []) if r[2] not in {x[2] for x in rows}]
        except (OSError, ValueError):
            continue
    return match_xg(rows, {i: (p[0], p[3]) for i, p in book["players"].items()})


def without_checked(doc):
    """The time it was checked isn't news."""
    return {k: without_checked(v) if isinstance(v, dict) else v for k, v in doc.items() if k != "checked"}


def write_new(saved_file=None):
    """Brazil has its own documents, with plain names. The other countries share one a day, all-2026-12-31, with a part for each."""
    every = saved_days(saved_file) if saved_file else {}
    docs, saved, _ = new_games(every)
    writes, together = write_changed(docs, saved), defaultdict(dict)
    for code in sorted(other_countries()):
        print(f"\n{code}:")
        docs, _, through = new_games(every, code)
        for name, doc in docs.items():
            # The page has the season's schedule and every day up to `through` already, and works out the next games itself.
            if name in ("scoreboard", "prices", "xg") or name[:2] == "20" and name > through:
                together[f"all-{name}"][code] = doc
    shared = {}
    for name, parts in together.items():
        before = [doc for n, (_, doc) in every.items() if re.fullmatch(re.escape(name) + r"(-\d)?", n)]
        parts = {**{code: part for doc in before for code, part in doc.get("parts", {}).items()}, **parts}
        pieces, size = [{}], 0  # the database takes 256 KB a document, and with over a hundred countries a Saturday needs a few
        for code in sorted(parts):
            weight = len(json.dumps(parts[code], ensure_ascii=False).encode())
            if pieces[-1] and size + weight > 200_000:
                pieces, size = [*pieces, {}], 0
            pieces[-1][code], size = parts[code], size + weight
        for n, piece in enumerate(pieces, 1):
            shared[name if n == 1 else f"{name}-{n}"] = dict(parts=piece)
    writes += write_changed(shared, every)
    print("files for db_write_files: " + json.dumps(writes) if writes else "Nothing new to save.")


def ready(folder):
    """For the collector on GitHub: everything since the page's season data, ready for the page to pick up. index.json has a mark for
    each document, and the small ones inside it, so the page only reads what has changed."""
    out = Path(folder)
    out.mkdir(exist_ok=True)
    refresh_core(out)
    write_new()
    index = dict(updated=dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), small={}, files={})
    for path in sorted((HERE / "new").glob("*.json")):
        doc = json.loads(path.read_text(encoding="utf8"))
        mark = hashlib.sha1(json.dumps(without_checked(doc), sort_keys=True).encode()).hexdigest()[:12]
        if path.stat().st_size < 14_000 and path.stem[:2] != "20":
            index["small"][path.stem] = [mark, doc]
        else:
            index["files"][path.stem] = mark
            (out / path.name).write_text(path.read_text(encoding="utf8"), encoding="utf8")
    for old in out.glob("*.json"):
        if old.stem not in ("index", "core") and old.stem not in index["files"]:
            old.unlink()
    marks = lambda i: (i["files"], {name: small[0] for name, small in i["small"].items()})
    page = out / "index.json"
    if not page.exists() or marks(json.loads(page.read_text(encoding="utf8"))) != marks(index):
        page.write_text(json.dumps(index, ensure_ascii=False, separators=(",", ":")), encoding="utf8")
    print(f"{len(index['files'])} files and {len(index['small'])} small ones ready")


def write_changed(docs, saved):
    """Saves the documents that are different from what the page already has."""
    out, writes = HERE / "new", []
    out.mkdir(exist_ok=True)
    for name, doc in docs.items():
        version, old = saved.get(name, (None, {}))
        if without_checked(old) == without_checked(doc):
            continue
        path = out / f"{name}.json"
        path.write_text(json.dumps(doc, ensure_ascii=False, separators=(",", ":")), encoding="utf8")
        writes.append({"op": "set", "path": f"days/{name}", "file_path": str(path), **({"ifVersion": version} if version else {})})
    return writes


def full_rows():
    rows = [p for path in sorted((HERE / "data/days").glob("*.json")) for p in json.loads(path.read_text(encoding="utf8"))["perfs"]]
    return rows + json.loads((HERE / "data/europe.json").read_text(encoding="utf8"))["rows"]


def write_players():
    """Build an age-only roster for the daily match collector."""
    from public_data import _age, _today
    on = _today()

    def age_token(row):
        dob = row.get("dob") or ""
        return dob if dob[:4] in ("", "age:") else f"age:{_age(dt.date.fromisoformat(dob[:10]), on)}"

    people = {}
    data = {name: json.loads((HERE / "data" / f"{name}.json").read_text(encoding="utf8")) for name in ("squads", "prospects")}
    for b in data["prospects"]["players"] + data["squads"]["brazilians"]:
        people[str(b["id"])] = [b["name"], age_token(b), b.get("pos") or "", b["team"]]
    rows = sorted(full_rows(), key=lambda p: p["date"])
    for p in rows:
        old = people.get(str(p["player_id"]), ["", "", "", ""])
        # A one-letter position means he came off the bench, so his role there is the one ESPN lists him under.
        people[str(p["player_id"])] = [p["player"], age_token(p) or old[1], p["cat"] if p["position"] in ("G", "D", "M", "F") else old[2] or p["cat"], old[3] or p["team"]]
    last = rows[-1]["date"]
    season = HERE / "countries/br/snapshot.json"
    if season.exists():  # the season data is newer than data/, and has everyone's Transfermarkt number for the weekly prices
        snap, no = json.loads(season.read_text(encoding="utf8")), json.loads((HERE / "countries/br/country.json").read_text(encoding="utf8")).get("not", {})
        last = max(d["date"] for d in snap["days"])
        for b in snap["squads"]["brazilians"]:
            if str(b["id"]).isdigit():
                people[str(b["id"])] = [b["name"], age_token(b), b.get("pos") or "", b["team"]]
        for p in [p for d in snap["days"] for p in d["perfs"]]:
            people.setdefault(str(p["player_id"]), [p["player"], age_token(p), p["cat"], p["team"]])
        number = lambda i: snap["links"].get(i, "").rsplit("/", 1)[-1]
        people = {i: [*p, number(i)] if number(i) else p for i, p in people.items() if i not in no}
    old_book = HERE / "players.json"
    repo = json.loads(old_book.read_text(encoding="utf8")).get("repo") if old_book.exists() else None
    book = dict(full_through=last, players=people, **({"repo": repo} if repo else {}))
    (HERE / "players.json").write_text(json.dumps(book, ensure_ascii=False, separators=(",", ":")), encoding="utf8")
    print(f"{len(people)} players, full ratings through {book['full_through']}")


def check():
    mine = {(p["date"], str(p["player_id"])): p for p in full_rows()}
    theirs = {(p["date"], p["player_id"]): p for p in collect("2026-08-01", json.loads((HERE / "players.json").read_text(encoding="utf8"))["players"])[0]}
    both = [(mine[k], theirs[k]) for k in mine if k in theirs]
    print(f"{len(both)} of {len(mine)} saved games are in the source")
    for field in ("goals", "assists", "shots_on", "saves", "starter", "score", "team", "opponent", "competition", "cat"):
        wrong = [(a["date"], a["player"], a[field], b[field]) for a, b in both if a[field] != b[field]]
        print(f"  {field}: {len(wrong)} different", wrong[:3])
    off = [abs(a["minutes"] - b["minutes"]) for a, b in both]
    print(f"  minutes: {sum(x <= 1 for x in off) / len(off):.1%} within 1, {sum(x <= 10 for x in off) / len(off):.1%} within 10")
    gap = [abs(a["rating"] - b["rating"]) for a, b in both if a["rating"] and b["rating"]]
    print(f"  rating: {sum(x < .05 for x in gap) / len(gap):.0%} the same, {sum(x < .25 for x in gap) / len(gap):.0%} within 0.2, "
          f"{sum(x < .55 for x in gap) / len(gap):.0%} within 0.5")
    print(f"  games in the source that data/ lacks: {len(set(theirs) - set(mine))}")


if __name__ == "__main__":
    if "--players" in sys.argv:
        write_players()
    elif "--next" in sys.argv:
        _, _, coming, schedule, _ = collect("9999", json.loads((HERE / "players.json").read_text(encoding="utf8"))["players"])
        for name, value in (("next", coming), ("schedule", schedule)):
            (HERE / f"data/{name}.json").write_text(json.dumps(value, ensure_ascii=False, separators=(",", ":")), encoding="utf8")
        print(f"{len(coming)} clubs, {len(schedule['games'])} games left this season")
    elif "--ready" in sys.argv:
        ready(sys.argv[sys.argv.index("--ready") + 1])
    elif "--check" in sys.argv:
        check()
    else:
        write_new(*sys.argv[1:2])
