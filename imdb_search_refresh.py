"""Build a local, search-only index from the IMDb non-commercial datasets."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import gzip
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile

from imdb_refresh import DATASETS, IMDB_DOC, TCONST, download, localize, read_rows


LIMITS = {"movie": 11000, "tv": 6000}
KINDS = {"movie": "movie", "tvMovie": "movie", "tvSeries": "tv", "tvMiniSeries": "tv"}
MAX_SNAPSHOT_BYTES = 12 * 1024**2
# IMDb's exports omit these mainland release names. Douban subject titles were
# verified against the English titles and release years for the same editions.
MAINLAND_TITLES = {
    "tt0145487": "蜘蛛侠",          # Douban 1306612
    "tt0316654": "蜘蛛侠2",         # Douban 1308570
    "tt0413300": "蜘蛛侠3",         # Douban 1418189
    "tt0948470": "超凡蜘蛛侠",      # Douban 2129132
    "tt1872181": "超凡蜘蛛侠2",     # Douban 6082518
    "tt9362722": "蜘蛛侠：纵横宇宙",  # Douban 30391186
}


def popular_titles(cache):
    scores = {}
    with gzip.open(cache / "title.ratings.tsv.gz", "rb") as stream:
        next(stream)
        for line in stream:
            key, rating, count = line.split(b"\t")
            votes = int(count)
            if votes >= 100:
                scores[key] = float(rating), votes

    groups = {kind: [] for kind in LIMITS}
    for key, raw in read_rows(cache / "title.basics.tsv.gz", scores):
        kind = KINDS.get(raw["titleType"])
        year = raw["startYear"]
        if not kind or raw["isAdult"] != "0" or not re.fullmatch(r"[12]\d{3}", year):
            continue
        title = raw["primaryTitle"].strip()
        if not title or title == "\\N":
            continue
        identifier = key.decode("ascii")
        if not TCONST.fullmatch(identifier):
            continue
        original = raw["originalTitle"].strip()
        if not original or original == "\\N":
            original = title
        rating, votes = scores[key]
        groups[kind].append({"id": identifier, "type": kind, "title": title, "year": year,
                             "original_title": original, "aliases": [title, original],
                             "url": f"https://www.imdb.com/title/{identifier}/", "rating": rating, "votes": votes,
                             "poster": f"https://images.metahub.space/poster/small/{identifier}/img"})

    for kind, rows in groups.items():
        rows.sort(key=lambda row: (-row["votes"], row["id"]))
        del rows[LIMITS[kind]:]
        if len(rows) != LIMITS[kind]:
            raise ValueError(f"Incomplete IMDb {kind} search dataset")
    localize(cache, groups["movie"] + groups["tv"])
    add_mainland_names(groups)
    return groups


def add_mainland_names(groups):
    for row in groups["movie"]:
        display_name = MAINLAND_TITLES.get(row["id"])
        if display_name and display_name != row["title"]:
            names = dict.fromkeys([row["title"], *row["aliases"]])
            row["aliases"] = [title for title in names if title != display_name][:16]
            row["title"] = display_name


def write_snapshot(cache, output, as_of):
    groups = popular_titles(cache)
    return save(groups, output, as_of)


def save(groups, output, as_of):
    payload = {"source": "IMDb 片名索引", "source_url": IMDB_DOC, "as_of": as_of.isoformat(),
               "methodology": "按 IMDb 票数选择电影及剧集，保留中文地区名和原名供搜索。",
               "movies": groups["movie"], "series": groups["tv"]}
    content = (json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")
    if len(content) > MAX_SNAPSHOT_BYTES:
        raise ValueError("IMDb search snapshot exceeds the catalog size limit")
    output.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=output.parent, delete=False) as stream:
        path = Path(stream.name)
        try:
            stream.write(content)
            stream.flush()
            path.chmod(0o644)
            os.replace(path, output)
        finally:
            path.unlink(missing_ok=True)
    return {kind: len(rows) for kind, rows in groups.items()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, default=Path(__file__).with_name("catalog") / "imdb_search.json")
    parser.add_argument("--offline", action="store_true")
    args = parser.parse_args()
    args.cache_dir.mkdir(parents=True, exist_ok=True)
    if args.offline:
        paths = [args.cache_dir / (name + ".tsv.gz") for name in DATASETS]
    else:
        with ThreadPoolExecutor(max_workers=3) as pool:
            paths = list(pool.map(lambda name: download(args.cache_dir, name), DATASETS))
    as_of = datetime.fromtimestamp(paths[0].stat().st_mtime, timezone.utc).date()
    print(write_snapshot(args.cache_dir, args.output, as_of))


if __name__ == "__main__":
    main()
