"""Enrich local discovery shelves from the personal-use IMDb exports."""

import argparse
from collections import Counter, defaultdict
import gzip
import json
from pathlib import Path
import re
from unicodedata import normalize

from imdb_refresh import TCONST, read_rows


ROOT = Path(__file__).resolve().parent / "catalog"
IMDB = ("imdb", "chinese_catalog", "imdb_search")
CATALOGS = {
    "netflix": ("catalog",),
    "iqiyi": ("iqiyi", "iqiyi_library"),
    "douban": ("douban", "douban_chinese"),
    "apple-movies": ("apple_movies",),
}
KINDS = {
    b"movie": "movie", b"tvMovie": "movie", b"video": "movie",
    b"tvSeries": "tv", b"tvMiniSeries": "tv",
}
YEAR = re.compile(r"[12][0-9]{3}")
NAME_CHARACTERS = re.compile(r"[\W_]+")


def names(row):
    for value in (row.get("title"), row.get("original_title"), *row.get("aliases", [])):
        if isinstance(value, str) and (key := name_key(value)):
            yield key


def name_key(value):
    key = NAME_CHARACTERS.sub("", normalize("NFKC", value).casefold())
    return key if len(key) >= (4 if key.isascii() else 2) else ""


def rows(root, source):
    path = root / (source + ".json")
    if path.is_file():
        data = json.loads(path.read_bytes())
        yield from data.get("movies", [])
        yield from data.get("series", [])


def matched_id(row, lookup, records):
    year = str(row.get("year") or row.get("release_date", "")[:4])
    groups = []
    for name in set(names(row)):
        matches = lookup.get((row["type"], name), set())
        if YEAR.fullmatch(year):
            matches = {identifier for identifier in matches if records[identifier][0] == year}
        if matches:
            groups.append(matches)
    if not groups:
        return None
    matches = set.intersection(*groups)
    return next(iter(matches)) if len(matches) == 1 else None


def build(root, cache):
    local = {
        f"{prefix}:{row['id']}": row
        for prefix, sources in CATALOGS.items()
        for source in sources
        for row in rows(root, source)
    }
    wanted = {(row["type"], name) for row in local.values() for name in names(row)}
    known_imdb = defaultdict(set)
    for source in IMDB:
        for row in rows(root, source):
            if TCONST.fullmatch(row["id"]):
                known_imdb[row["id"].encode("ascii")].update(
                    name for name in names(row) if (row["type"], name) in wanted
                )
    records = {}
    lookup = defaultdict(set)
    with gzip.open(cache / "title.basics.tsv.gz", "rb") as stream:
        expected = b"tconst\ttitleType\tprimaryTitle\toriginalTitle\tisAdult\tstartYear\tendYear\truntimeMinutes\tgenres"
        if next(stream).rstrip() != expected:
            raise ValueError("IMDb title.basics columns have changed")
        for line in stream:
            identifier, title_type, tail = line.split(b"\t", 2)
            if not (kind := KINDS.get(title_type)):
                continue
            primary, original, adult, year, _, _, genres = tail.rstrip(b"\r\n").split(b"\t")
            if adult != b"0" or not YEAR.fullmatch(year := year.decode("ascii")):
                continue
            known = known_imdb.get(identifier)
            keys = {name_key(value.decode("utf-8")) for value in (primary, original)}
            matching = {(kind, key) for key in keys if key and (kind, key) in wanted}
            if known:
                matching.update((kind, key) for key in known if (kind, key) in wanted)
            if known is not None or matching:
                records[identifier] = (year, [] if genres == b"\\N" else genres.decode("ascii").split(","))
                for key in matching:
                    lookup[key].add(identifier)

    resolved = {key: imdb_id for key, row in local.items() if (imdb_id := matched_id(row, lookup, records))}
    scores = {
        key: (float(row["averageRating"]), int(row["numVotes"]))
        for key, row in read_rows(cache / "title.ratings.tsv.gz", set(resolved.values()))
        if 1 <= float(row["averageRating"]) <= 10 and int(row["numVotes"]) > 0
    }
    output = {
        "imdb:" + key.decode("ascii"): {"genres": records[key][1]}
        for key in known_imdb.keys() & records.keys()
        if records[key][1]
    }
    for key, imdb_id in resolved.items():
        year, genres = records[imdb_id]
        card = {"year": year, "genres": genres}
        if imdb_id in scores:
            card.update(zip(("rating", "votes"), scores[imdb_id]))
            card["rating_source"] = "IMDb"
        output[key] = card
    return output


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache-dir", required=True, type=Path)
    parser.add_argument("--output", default=ROOT / "metadata.json", type=Path)
    args = parser.parse_args()
    data = build(ROOT, args.cache_dir)
    temporary = args.output.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n",
                         encoding="utf-8")
    temporary.replace(args.output)
    print(dict(Counter(key.split(":", 1)[0] for key in data)))
