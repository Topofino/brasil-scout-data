"""Runs on GitHub every hour. Collects public match stats for Brazilian players in Europe, and free photos of them.

It never saves a birth date, only an age, because this repository is public and some players are teenagers.
"""
import datetime as dt
import hashlib
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import espn_tracker as api
from europe import EXTRA

HERE = Path(__file__).resolve().parent
DATA, PHOTOS = HERE / "data", HERE / "photos"
LOOK_BACK, AHEAD = 3, 10        # days of results to look through, and days of coming games
RECHECK = (6, 36)               # look at a finished game again after 6 hours, until it is 36 hours old: stats get corrected
PHOTO_HOURS, PHOTO_LIMIT = 20, 40
NOW = dt.datetime.now(dt.timezone.utc)


def read(path, empty):
    return json.loads(path.read_text(encoding="utf8")) if path.exists() else empty


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    if re.search(r'"(?:dob|date_?of_?birth|birth\w*)":"?\d{4}', text, re.I):
        raise SystemExit(f"{path.name} has a birth date in it, so nothing was saved.")
    if path.exists() and path.read_text(encoding="utf8") == text:
        return False
    path.write_text(text, encoding="utf8")
    return True


def hours(stamp):
    return (NOW - dt.datetime.fromisoformat(stamp)).total_seconds() / 3600 if stamp else 9999


def known():
    """Everyone on the page's own list for this country, because ESPN doesn't know every nationality. Brazil runs in the main folder."""
    mine = read(HERE / "update/players.json", {}) or read(HERE.parent / "update/players-all.json", {}).get(HERE.name, {})
    return set(mine.get("players", {}))


# ---------------------------------------------------------------- games --

def boards():
    """ESPN soccer accepts single dates even when an entire date range returns HTTP 400."""
    api.COMPS.update(EXTRA)
    today = NOW.date()
    # Keep the live days hourly. Recheck the next ten days every six hours and on date rollover.
    previous = read(DATA / "future.json", {})
    stamp = previous.get("checked")
    ahead = AHEAD if hours(stamp) >= 6 or stamp[:10] != today.isoformat() else 0
    days = [today + dt.timedelta(days=n) for n in range(-LOOK_BACK, ahead + 1)]

    def fetch(job):
        slug, day = job
        return slug, api.get(f"{api.ESPN}/{slug}/scoreboard?dates={day:%Y%m%d}")

    with ThreadPoolExecutor(api.WORKERS) as pool:
        found = list(pool.map(fetch, [(slug, day) for day in days for slug in api.COMPS]))
    if not any(board for _, board in found):
        raise SystemExit("ESPN didn't answer for any competition. Keeping what is already saved.")
    games = {}
    for slug, board in found:
        for event in (board or {}).get("events", []):
            if event["status"]["type"].get("name") not in api.SKIP_STATUS:
                games[str(event["id"])] = (slug, event)
    if api.COUNTS["errors"]:
        raise SystemExit("Incomplete ESPN scoreboards. Retry the job and keep the last complete schedule.")
    if ahead:
        future = {eid: (slug, e) for eid, (slug, e) in games.items() if e["date"][:10] > str(today)}
        write(DATA / "future.json", {"checked": NOW.isoformat(timespec="seconds"), "next": next_games(future)})
    return games


def tidy(p):
    """One player's game, without his birth date or anything that is zero."""
    dob, day = p.pop("dob", None), p["date"]
    row = {k: v for k, v in p.items() if v or k == "rating"}
    age = api.age_on(dob, day)
    return {**row, "dob": f"age:{age}", "match_age": age} if age is not None else row


def results(games):
    seen, today = read(DATA / "seen.json", {}), NOW.date()
    due = []
    for eid, (slug, event) in games.items():
        kickoff, old = dt.datetime.fromisoformat(event["date"].replace("Z", "+00:00")), seen.get(eid)
        if event["status"]["type"].get("completed") and (not old or (hours(old) >= RECHECK[0] and hours(kickoff.isoformat()) <= RECHECK[1])):
            due.append((eid, slug, event, event["date"][:10]))

    def one(job):
        eid, slug, event, day = job
        try:
            return eid, day, [tidy(p) for p in api.process_event(slug, event, day) if p.pop("nat", None) == "Brazil"]
        except (ValueError, KeyError, TypeError, IndexError) as error:
            print(f"  ! game {eid}: {error!r}", file=sys.stderr)
            return eid, day, None

    with ThreadPoolExecutor(api.WORKERS) as pool:
        done = list(pool.map(one, due))
    fresh = {}
    for eid, day, rows in done:
        if rows is not None:
            fresh.setdefault(day, {})[eid] = rows
    for day, by_game in fresh.items():
        path = DATA / "days" / f"{day}.json"
        old_rows = read(path, {}).get("perfs", [])
        for eid, updates in list(by_game.items()):
            previous = {r["player_id"] for r in old_rows if str(r["event_id"]) == eid}
            if not previous.issubset({r["player_id"] for r in updates}):
                print(f"  ! game {eid}: incomplete recheck, keeping previous stats", file=sys.stderr)
                del by_game[eid]
                continue
            seen[eid] = NOW.isoformat(timespec="seconds")
        kept = [r for r in old_rows if str(r["event_id"]) not in by_game]
        rows = kept + [r for rows in by_game.values() for r in rows]
        if rows:
            rows.sort(key=lambda r: (r["rating"] is None, -(r["rating"] or 0), r["player_id"]))
            write(path, {"date": day, "perfs": rows})
    floor = (today - dt.timedelta(days=LOOK_BACK + 4)).isoformat()
    write(DATA / "seen.json", {k: v for k, v in seen.items() if v[:10] >= floor})
    print(f"{len(due)} finished games read, {sum(len(r or []) for _, _, r in done)} Brazilian appearances, {sum(r is None for _, _, r in done)} failed")


def side(event, which):
    team = next(c for c in event["competitions"][0]["competitors"] if c["homeAway"] == which)
    return team["team"]["displayName"], team.get("score")


def scoreboard_and_next(games):
    big = {name for slug, name in api.COMPS.items() if slug not in EXTRA}
    played = [e for _, e in games.values() if e["status"]["type"].get("state") in ("in", "post")]
    if played:
        day = max(e["date"][:10] for e in played)
        who = {}
        for r in read(DATA / "days" / f"{day}.json", {}).get("perfs", []):
            who.setdefault(r["event_id"], []).append({"id": r["player_id"], "name": r["player"], "side": "home" if r.get("home") else "away"})
        strip = []
        for eid, (slug, e) in games.items():
            kind, name = e["status"]["type"], api.COMPS[slug]
            if e["date"][:10] == day and (name in big or who.get(eid)):
                (home, hs), (away, as_), started = side(e, "home"), side(e, "away"), kind.get("state") in ("in", "post")
                strip.append({"id": eid, "competition": name, "start": e["date"], "state": kind.get("state"), "status": kind.get("shortDetail", ""),
                              "complete": bool(kind.get("completed")), "home": home, "homeGoals": hs if started else None,
                              "away": away, "awayGoals": as_ if started else None, "players": who.get(eid, [])})
        write(DATA / "scoreboard.json", {"date": day, "games": sorted(strip, key=lambda g: (g["start"], g["id"]))})
    coming = read(DATA / "future.json", {}).get("next", {})
    coming.update(next_games(games))
    write(DATA / "next.json", coming)


def next_games(games):
    coming = {}
    for slug, e in sorted(games.values(), key=lambda g: g[1]["date"]):
        if e["status"]["type"].get("state") == "pre":
            home, away = side(e, "home")[0], side(e, "away")[0]
            for club, other in ((home, away), (away, home)):
                coming.setdefault(club, {"start": e["date"], "competition": api.COMPS[slug], "opponent": other, "home": club == home})
    return coming


# --------------------------------------------------------------- photos --

def ask(url, params):
    """Wikimedia asks every program to say who it is."""
    me = f"BrasilScoutData/1.0 (https://github.com/{os.environ.get('GITHUB_REPOSITORY', 'unknown')})"
    request = urllib.request.Request(url + ("?" + urllib.parse.urlencode(params) if params else ""), headers={"User-Agent": me})
    with urllib.request.urlopen(request, timeout=40) as answer:
        return answer.read()


def commons(**params):
    return json.loads(ask("https://commons.wikimedia.org/w/api.php", {"action": "query", "format": "json", "formatversion": 2, **params}))


def plain(html):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html or "")).strip()


def photos():
    """New free photos of players who don't have a headshot yet. Each one keeps its author and licence."""
    wanted, book = read(HERE / "wanted.json", {"players": {}, "looked_at": []}), read(DATA / "photos.json", {"checked": None, "photos": {}})
    if hours(book["checked"]) < PHOTO_HOURS:
        return
    known, new = set(wanted["looked_at"]) | {p["title"] for p in book["photos"].values()}, 0
    for pid, (name, qid) in wanted["players"].items():
        if new >= PHOTO_LIMIT:
            break
        try:
            found = commons(generator="search", gsrsearch=f"haswbstatement:P180={qid} filetype:bitmap", gsrnamespace=6, gsrlimit=12, gsrsort="create_timestamp_desc",
                            prop="imageinfo", iiprop="url|size|mime|extmetadata", iiurlwidth=1400).get("query", {}).get("pages", [])
            for page in [p for p in found if p["title"] not in known][:2]:
                image = page["imageinfo"][0]
                if image["mime"] not in ("image/jpeg", "image/png", "image/webp") or min(image["width"], image["height"]) < 400:
                    continue
                extra = image.get("extmetadata", {})
                file = PHOTOS / f"{pid}-{hashlib.sha1(page['title'].encode()).hexdigest()[:8]}{Path(image['url']).suffix.lower()[:5]}"
                PHOTOS.mkdir(exist_ok=True)
                file.write_bytes(ask(image.get("thumburl") or image["url"], None))
                book["photos"][file.name] = {"player_id": pid, "player": name, "title": page["title"], "page": image["descriptionurl"],
                                             "by": plain(extra.get("Artist", {}).get("value"))[:120] or "Unknown", "license": plain(extra.get("LicenseShortName", {}).get("value"))}
                known.add(page["title"])
                new += 1
        except (OSError, ValueError, KeyError, IndexError) as error:
            print(f"  ! photos of {name}: {error!r}", file=sys.stderr)
    book["checked"] = NOW.isoformat(timespec="seconds")
    write(DATA / "photos.json", book)
    print(f"{new} new photos")


def main():
    api.MINE.update(known())
    games = boards()
    print(f"{len(games)} games on the calendar")
    results(games)
    scoreboard_and_next(games)
    photos()
    days = {p.stem: hashlib.sha1(p.read_bytes()).hexdigest()[:12] for p in sorted((DATA / "days").glob("*.json"))}
    before = read(DATA / "summary.json", {})
    prints = {n: hashlib.sha1((DATA / n).read_bytes()).hexdigest()[:12] for n in ("scoreboard.json", "next.json", "photos.json") if (DATA / n).exists()}
    if before.get("days") != days or before.get("files") != prints or hours(before.get("updated")) >= 6:
        write(DATA / "summary.json", {"updated": NOW.isoformat(timespec="seconds"), "days": days, "files": prints, "failed_requests": api.COUNTS["errors"]})
    print(f"{len(days)} days saved, {api.COUNTS['errors']} requests failed")


if __name__ == "__main__":
    main()
