import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path

import collect as c

DAY = (c.NOW - dt.timedelta(days=1)).date().isoformat()


def event(eid, when, state, done=False, home="Aston Villa", away="Chelsea"):
    team = lambda name, where, goals: {"homeAway": where, "score": goals, "team": {"displayName": name}}
    return {"id": eid, "date": when, "status": {"type": {"name": "X", "state": state, "completed": done, "shortDetail": "FT" if done else ""}},
            "competitions": [{"competitors": [team(home, "home", "2"), team(away, "away", "0")]}]}


def row(eid, **more):
    return {"event_id": eid, "date": DAY, "competition": "Premier League", "player_id": "test-1", "player": "Test Player", "position": "AM-R", "cat": "M", "dob": dt.date(2000, 1, 1).isoformat(),
            "nat": "Brazil", "team": "Aston Villa", "opponent": "Chelsea", "home": True, "score": "2-0", "minutes": 73, "goals": 2, "assists": 0, "rating": 8.7, "summary": "Scored twice.", **more}


class Collect(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        c.DATA, c.PHOTOS = Path(self.folder.name) / "data", Path(self.folder.name) / "photos"
        soon = (c.NOW + dt.timedelta(days=2)).strftime("%Y-%m-%dT%H:%MZ")
        self.events = [event("1", f"{DAY}T17:00Z", "post", True), event("2", f"{DAY}T19:00Z", "post", True, "Lyon", "Lille"), event("3", soon, "pre", home="Chelsea", away="Lyon")]
        self.calls, self.real = [], (c.api.get, c.api.process_event, c.photos, c.ask)
        c.api.get = lambda url, tries=3: {"events": self.events} if "/eng.1/scoreboard" in url else {"events": []}
        c.api.process_event = lambda slug, e, day: self.calls.append(e["id"]) or [row(e["id"]), row(e["id"], player_id="9", nat="England")]
        c.photos = lambda: None

    def tearDown(self):
        c.api.get, c.api.process_event, c.photos, c.ask = self.real
        self.folder.cleanup()

    def load(self, name):
        return json.loads((c.DATA / name).read_text(encoding="utf8"))

    def test_saves_brazilians_with_ages_and_no_birth_dates(self):
        c.main()
        perfs = self.load(f"days/{DAY}.json")["perfs"]
        self.assertEqual([p["player_id"] for p in perfs], ["test-1"] * 2)
        self.assertEqual(perfs[0]["dob"], f"age:{perfs[0]['match_age']}")
        self.assertNotIn("assists", perfs[0])
        self.assertNotIn(dt.date(2000, 1, 1).isoformat(), "".join(p.read_text(encoding="utf8") for p in c.DATA.rglob("*.json")))

    def test_scores_and_next_games(self):
        c.main()
        self.assertEqual({g["home"] for g in self.load("scoreboard.json")["games"]}, {"Aston Villa", "Lyon"})
        self.assertEqual(self.load("next.json")["Lyon"]["opponent"], "Chelsea")
        self.assertIn(DAY, self.load("summary.json")["days"])

    def test_single_date_api_fetches_and_keeps_future_fixtures(self):
        soon = self.events[-1]
        date = soon["date"][:10].replace("-", "")
        requested = []
        def day_only(url):
            requested.append(url)
            if "-" in url.split("dates=")[-1]:
                return None
            return {"events": [soon] if f"/eng.1/scoreboard?dates={date}" in url else []}
        c.api.get = day_only
        c.main()
        self.assertEqual(self.load("next.json")["Lyon"]["opponent"], "Chelsea")
        requested.clear()
        c.main()
        self.assertFalse(any(date in u for u in requested))
        self.assertEqual(self.load("next.json")["Lyon"]["opponent"], "Chelsea")

    def test_second_run_does_nothing(self):
        c.main()
        before = {p: p.read_text(encoding="utf8") for p in c.DATA.rglob("*.json")}
        c.main()
        self.assertEqual(self.calls, ["1", "2"])
        self.assertEqual(before, {p: p.read_text(encoding="utf8") for p in c.DATA.rglob("*.json")})

    def test_one_broken_game_does_not_stop_the_rest_and_is_tried_again(self):
        good = c.api.process_event
        c.api.process_event = lambda slug, e, day: (_ for _ in ()).throw(KeyError("rosters")) if e["id"] == "1" else good(slug, e, day)
        c.main()
        self.assertEqual({p["event_id"] for p in self.load(f"days/{DAY}.json")["perfs"]}, {"2"})
        c.api.process_event = good
        c.main()
        self.assertEqual({p["event_id"] for p in self.load(f"days/{DAY}.json")["perfs"]}, {"1", "2"})

    def test_a_partial_recheck_never_erases_an_appearance(self):
        c.main()
        path = c.DATA / "seen.json"
        path.write_text("{}", encoding="utf8")
        c.api.process_event = lambda slug, e, day: [] if e["id"] == "1" else [row(e["id"])]
        c.main()
        self.assertEqual({p["event_id"] for p in self.load(f"days/{DAY}.json")["perfs"]}, {"1", "2"})
        self.assertNotIn("1", self.load("seen.json"))

    def test_missing_lineup_is_retried(self):
        c.api.process_event = self.real[1]
        c.main()
        self.assertEqual(self.load("seen.json"), {})

    def test_other_birth_fields_cannot_be_published(self):
        for key in ("date_of_birth", "birth_date", "DateOfBirth", "DOB"):
            with self.assertRaises(SystemExit):
                c.write(c.DATA / "unsafe.json", {key: dt.date(2000, 1, 1).isoformat()})

    def test_a_birth_date_stops_everything(self):
        c.api.process_event = lambda slug, e, day: [row(e["id"], birthDate=dt.date(2000, 1, 1).isoformat())]
        with self.assertRaises(SystemExit):
            c.main()
        self.assertFalse((c.DATA / f"days/{DAY}.json").exists())

    def test_when_espn_is_down_nothing_changes(self):
        c.main()
        before = self.load("summary.json")
        c.api.get = lambda url, tries=3: None
        with self.assertRaises(SystemExit):
            c.main()
        self.assertEqual(before, self.load("summary.json"))

    def test_new_photos_keep_their_author_and_known_ones_are_skipped(self):
        c.photos = self.real[2]
        known = c.read(c.HERE / "wanted.json", {})["looked_at"][0]
        image = {"mime": "image/jpeg", "width": 2000, "height": 1500, "url": "https://upload.wikimedia.org/a.jpg", "thumburl": "https://upload.wikimedia.org/t.jpg", "descriptionurl": "https://commons.wikimedia.org/wiki/File:New.jpg",
                 "extmetadata": {"Artist": {"value": "<a href='x'>Ana</a>"}, "LicenseShortName": {"value": "CC BY-SA 4.0"}}}
        c.ask = lambda url, params: json.dumps({"query": {"pages": [{"title": known, "imageinfo": [image]}, {"title": "File:New.jpg", "imageinfo": [image]}]}}).encode() if params else b"picture"
        self.addCleanup(setattr, c, "PHOTO_LIMIT", c.PHOTO_LIMIT)
        c.PHOTO_LIMIT = 1
        c.photos()
        saved = list(self.load("photos.json")["photos"].values())
        self.assertEqual([(s["title"], s["by"], s["license"]) for s in saved], [("File:New.jpg", "Ana", "CC BY-SA 4.0")])
        self.assertEqual(len(list(c.PHOTOS.iterdir())), 1)


if __name__ == "__main__":
    unittest.main()
