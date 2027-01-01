"""Free photos of players who don't have a picture on the page yet, from Wikimedia Commons, with who took them and the licence.

faces/wanted.json is {ESPN number: [name, Wikidata number]}. Each player's main photo on Wikidata is saved as faces/NUMBER.webp, and
faces/faces.json keeps the credits and who has no photo. Nobody is asked about twice. The page cuts out the face later.
"""
import io
import json
import sys
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

import collect as c

HOME = c.HERE / "faces"
TROUBLE = (OSError, ValueError, KeyError, IndexError, TypeError)


def main_photos(numbers):
    """{Wikidata number: file name on Commons}, and the ones we got an answer for."""
    found, asked = {}, set()
    for n in range(0, len(numbers), 200):
        part = numbers[n:n + 200]
        try:
            query = "SELECT ?who ?image WHERE { VALUES ?who { " + " ".join(f"wd:{q}" for q in part) + " } ?who wdt:P18 ?image }"
            for row in json.loads(c.ask("https://query.wikidata.org/sparql", {"query": query, "format": "json"}))["results"]["bindings"]:
                found.setdefault(row["who"]["value"].rsplit("/", 1)[-1], urllib.parse.unquote(row["image"]["value"].rsplit("/", 1)[-1]))
            asked |= set(part)
        except TROUBLE as error:  # the big question failed, so ask about them one by one
            print(f"  ! Wikidata: {error!r}", file=sys.stderr)
            for q in part:
                try:
                    claims = json.loads(c.ask("https://www.wikidata.org/w/api.php", {"action": "wbgetclaims", "entity": q, "property": "P18", "format": "json"})).get("claims") or {}
                    if claims.get("P18"):
                        found[q] = claims["P18"][0]["mainsnak"]["datavalue"]["value"]
                    asked.add(q)
                except TROUBLE:
                    continue
        time.sleep(1)
    return found, asked


def save(job):
    """Downloads one photo, at most 720 pixels. Returns (player, credits or None)."""
    from PIL import Image
    player, image = job
    try:
        if image["mime"] not in ("image/jpeg", "image/png", "image/webp", "image/tiff") or min(image["width"], image["height"]) < 300:
            return player, None
        photo = Image.open(io.BytesIO(c.ask(image.get("thumburl") or image["url"], None))).convert("RGB")
        photo.thumbnail((720, 720))
        photo.save(HOME / f"{player}.webp", "WEBP", quality=82, method=6)
        extra = image.get("extmetadata", {})
        time.sleep(.2)
        return player, {"by": c.plain(extra.get("Artist", {}).get("value"))[:120] or "Unknown", "license": c.plain(extra.get("LicenseShortName", {}).get("value"))[:60], "page": image["descriptionurl"]}
    except TROUBLE as error:
        print(f"  ! photo of {player}: {error!r}", file=sys.stderr)
        return player, False  # try again next time


def main():
    wanted, book = c.read(HOME / "wanted.json", {}), c.read(HOME / "faces.json", {"photos": {}, "none": []})
    todo = {i: q for i, (_, q) in wanted.items() if i not in book["photos"] and i not in set(book["none"])}
    if not todo:
        return print("Nobody new to look for.")
    files, asked = main_photos(sorted(set(todo.values())))
    print(f"{len(todo)} players to look for, {sum(q in files for q in todo.values())} have a photo on Wikidata", flush=True)
    none, jobs = [i for i, q in todo.items() if q in asked and q not in files], []
    names = {i: "File:" + files[q].replace("_", " ") for i, q in todo.items() if q in files}
    players = {}
    for i, title in names.items():
        players.setdefault(title, []).append(i)
    titles = list(players)
    for n in range(0, len(titles), 40):
        try:
            pages = c.commons(titles="|".join(titles[n:n + 40]), prop="imageinfo", iiprop="url|size|mime|extmetadata", iiextmetadatafilter="Artist|LicenseShortName", iiurlwidth=960).get("query", {}).get("pages", [])
        except TROUBLE as error:
            print(f"  ! Commons: {error!r}", file=sys.stderr)
            continue
        jobs += [(i, page["imageinfo"][0]) for page in pages if page.get("imageinfo") for i in players.get(page["title"], [])]
        time.sleep(.5)
    with ThreadPoolExecutor(3) as pool:
        for n, (player, credit) in enumerate(pool.map(save, jobs), 1):
            if credit:
                book["photos"][player] = credit
            elif credit is None:
                none.append(player)
            if n % 100 == 0:
                print(f"{n} of {len(jobs)}", flush=True)
                c.write(HOME / "faces.json", book)
    book["none"] = sorted(set(book["none"]) | set(none))
    book["checked"] = c.NOW.isoformat(timespec="seconds")
    c.write(HOME / "faces.json", book)
    print(f"{len(book['photos'])} photos, {len(book['none'])} players without one")


if __name__ == "__main__":
    main()
