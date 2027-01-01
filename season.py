"""A new country's whole season, once, because the hourly job only looks back ten days.

Reads every finished game since July 1 one time and sorts the players into their countries, in season/CODE.json. It does every country
that doesn't have that file yet. A player counts when he's on the page's own list (update/) or when ESPN gives his nationality.
Ages only, never a birth date, like the rest of this repository.
"""
import datetime as dt
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

import collect as c
import espn_tracker as api

START, OUT = dt.date(2026, 7, 1), c.HERE / "season"
TROUBLE = (ValueError, KeyError, TypeError, IndexError, AttributeError)


def missing():
    """{code: its name on ESPN} for every country without its season."""
    lines = [line.split() for line in (c.HERE / "countries.txt").read_text(encoding="utf8").splitlines()]
    found = {"br": "Brazil", **{line[0]: line[1].replace("_", " ") for line in lines if len(line) == 3}}
    return {code: name for code, name in found.items() if not (OUT / f"{code}.json").exists()}


def main():
    todo = missing()
    if not todo:
        return print("Every country has its season already.")
    lists = {"br": c.read(c.HERE / "update/players.json", {}), **c.read(c.HERE / "update/players-all.json", {})}
    home = {i: code for code in todo for i in lists.get(code, {}).get("players", {})}
    nation = {name: code for code, name in todo.items()}
    print(f"{len(todo)} countries: {' '.join(todo)}. {len(home)} players on the lists.", flush=True)
    api.COMPS.update(c.EXTRA)
    api.MINE.update(home)
    api.KID_AGE = 99  # keep everybody while reading, so one reading is enough for all countries
    asked, ask = set(), api.load_athlete

    def once(slug, aid):  # some players never get a nationality, and would be asked for again in every game
        if aid not in asked:
            asked.add(aid)
            ask(slug, aid)

    api.load_athlete = once
    end = c.NOW.date() - dt.timedelta(days=1)
    jobs = [(slug, START + dt.timedelta(days=n)) for n in range((end - START).days + 1) for slug in api.COMPS]

    def board(job):
        return job[0], api.get(f"{api.ESPN}/{job[0]}/scoreboard?dates={job[1]:%Y%m%d}")

    def read(eid):
        slug, event = games[eid]
        try:
            return eid, api.process_event(slug, event, event["date"][:10])
        except TROUBLE as error:
            print(f"  ! game {eid}: {error!r}", file=sys.stderr)
            return eid, None

    with ThreadPoolExecutor(api.WORKERS) as pool:
        boards = list(pool.map(board, jobs))
        lost, games = api.COUNTS["errors"], {}
        for slug, found in boards:
            for event in (found or {}).get("events", []):
                kind = event["status"]["type"]
                if kind.get("completed") and kind.get("name") not in api.SKIP_STATUS:
                    games[str(event["id"])] = (slug, event)
        print(f"{len(jobs)} days of games asked for, {lost} without an answer. {len(games)} finished games.", flush=True)
        done = {}
        for eid, rows in pool.map(read, games):
            done[eid] = rows
            if len(done) % 500 == 0:
                print(f"{len(done)} games read", flush=True)
        done.update(pool.map(read, [eid for eid, rows in done.items() if rows is None]))  # one more try
    players = {code: [] for code in todo}
    for rows in done.values():
        for p in rows or []:
            code = home.get(str(p["player_id"])) or nation.get(p.pop("nat", None))
            p.pop("nat", None)
            if code:
                players[code].append(c.tidy(p))
    failed = [eid for eid, rows in done.items() if rows is None]
    silent = api.COUNTS["errors"] - lost
    # Small cup games often have no lineup on ESPN, which is fine. ESPN not answering isn't: then it's better to try again another time.
    ok = bool(games) and lost <= len(jobs) * .005 and silent <= len(games) * .02
    c.write(OUT / "status.json", {"checked": c.NOW.isoformat(timespec="seconds"), "from": START.isoformat(), "through": end.isoformat(), "asked": len(jobs), "no_answer": lost,
                                  "games": len(games), "no_lineup": dict(Counter(api.COMPS[games[eid][0]] for eid in failed)), "silent": silent, "saved": ok, "rows": {code: len(rows) for code, rows in players.items()}})
    if not ok:
        return print("Too much is missing, so no season was saved. Run it again later.")
    for code, rows in players.items():
        c.write(OUT / f"{code}.json", {"through": end.isoformat(), "games": sorted(rows, key=lambda p: (p["date"], str(p["event_id"]), str(p["player_id"])))})
    print(f"{sum(map(len, players.values()))} player games saved, {len(failed)} games without a lineup")


if __name__ == "__main__":
    main()
