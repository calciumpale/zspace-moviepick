"""Build a private Chinese-origin film and series shelf from IMDb and Wikidata.

Extract production-region evidence from Wikidata and use IMDb's official bulk
exports for video type, names, year, aliases and optional voting data.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
import csv
from datetime import datetime, timezone
import io
import json
import math
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from imdb_refresh import DATASETS, IMDB_DOC, TCONST, download, read_rows


REGIONS = {
    "CN": ("Q148", "Q13426199"),
    "HK": ("Q8646",),
    "TW": ("Q865", "Q22502"),
    "MO": ("Q14773",),
}
WIKIDATA_ENDPOINT = "https://qlever.dev/api/wikidata"
WIKIDATA_QUERY = """PREFIX wd: <http://www.wikidata.org/entity/>
PREFIX wdt: <http://www.wikidata.org/prop/direct/>
PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
SELECT DISTINCT ?item ?imdb ?label ?region WHERE {{
  VALUES (?region ?place) {{ {regions} }}
  ?item wdt:P495 ?place; wdt:P345 ?imdb .
  OPTIONAL {{
    ?item rdfs:label ?label .
    FILTER (LANG(?label) IN ("zh-cn", "zh-hans", "zh", "zh-hant", "zh-hk", "zh-tw", "yue"))
  }}
}}"""
KINDS = {"movie": "movie", "tvMovie": "movie", "tvSeries": "tv", "tvMiniSeries": "tv"}
HAN = re.compile(r"[\u3400-\u9fff\U00020000-\U000323af]")
KANA_HANGUL = re.compile(r"[\u3040-\u30ff\u1100-\u11ff\u3130-\u318f\uac00-\ud7af]")
ENTITY = re.compile(r"https?://www\.wikidata\.org/entity/(Q\d+)")
MAX_ORIGIN_RESPONSE = 5 * 1024 * 1024


def chinese_title(text):
    return bool(HAN.search(text)) and not KANA_HANGUL.search(text)


def fetch_origins():
    regions = " ".join(f'("{code}" wd:{entity})' for code, entities in REGIONS.items() for entity in entities)
    query = WIKIDATA_QUERY.format(regions=regions)
    request = Request(f"{WIKIDATA_ENDPOINT}?{urlencode({'query': query})}",
                      headers={"User-Agent": "DirectPick/1.0 (personal media catalog)",
                               "Accept": "text/csv"})
    with urlopen(request, timeout=45) as response:
        payload = response.read(MAX_ORIGIN_RESPONSE + 1)
    if len(payload) > MAX_ORIGIN_RESPONSE:
        raise ValueError("Wikidata response exceeds the size limit")
    result = list(csv.DictReader(io.StringIO(payload.decode("utf-8-sig"))))
    if not result or not {"item", "imdb", "label", "region"}.issubset(result[0]):
        raise ValueError("Wikidata response has no origin evidence")
    return result


def origin_index(rows):
    found = {}
    for row in rows:
        imdb_id, region = row["imdb"], row["region"]
        entity = ENTITY.fullmatch(row["item"])
        if not TCONST.fullmatch(imdb_id) or region not in REGIONS or not entity:
            continue
        details = found.setdefault(imdb_id.encode("ascii"), {"regions": set(), "labels": set(), "entities": set()})
        details["regions"].add(region)
        details["entities"].add(entity[1])
        if label := (row["label"] or "").strip():
            if chinese_title(label):
                details["labels"].add(label)
    return found


def get_titles(cache, origins, data_day):
    rows = {}
    for key, values in read_rows(cache / "title.basics.tsv.gz", origins):
        kind, year = KINDS.get(values["titleType"]), values["startYear"]
        if (not kind or values["isAdult"] != "0" or not re.fullmatch(r"(?:18|19|20)\d{2}", year)
                or year > data_day[:4]):
            continue
        primary = values["primaryTitle"].strip()
        original = values["originalTitle"].strip()
        if not primary or primary == "\\N":
            continue
        if not original or original == "\\N":
            original = primary
        identifier = key.decode("ascii")
        rows[key] = {
            "id": identifier,
            "type": kind,
            "year": year,
            "original_title": original,
            "aliases": [primary, original],
            "regions": sorted(origins[key]["regions"]),
            "wikidata_id": sorted(origins[key]["entities"])[0],
            "url": f"https://www.imdb.com/title/{identifier}/",
            "poster": f"https://images.metahub.space/poster/small/{identifier}/img",
        }
    return rows


def get_scores(cache, titles):
    for key, values in read_rows(cache / "title.ratings.tsv.gz", titles):
        rating, votes = float(values["averageRating"]), int(values["numVotes"])
        if math.isfinite(rating) and 1 <= rating <= 10 and votes > 0:
            titles[key].update(rating=rating, votes=votes)


def localized_names(cache, titles, origins, use_imdb_aliases=True):
    localized = {key: [] for key in titles}
    locale_order = {"CN": 0, "TW": 1, "HK": 2, "MO": 3}
    aliases_path = cache / "title.akas.tsv.gz"
    for key, row in read_rows(aliases_path, titles) if use_imdb_aliases else ():
        title, region = row["title"].strip(), row["region"]
        if not chinese_title(title):
            if region in {"US", "GB", "XWW"} and title and len(titles[key]["aliases"]) < 12:
                titles[key]["aliases"].append(title)
            continue
        if region not in locale_order and row["language"] not in {"zh", "yue", "cmn", "zh-Hans", "zh-Hant"}:
            continue
        order = (locale_order.get(region, 4), "imdbDisplay" not in row["types"].split(","), int(row["ordering"]))
        localized[key].append((order, title))
    groups = {"movie": [], "tv": []}
    for key, item in titles.items():
        displayed = [name for _, name in sorted(localized[key])]
        if chinese_title(item["original_title"]):
            displayed.append(item["original_title"])
        if chinese_title(item["aliases"][0]):
            displayed.append(item["aliases"][0])
        displayed.extend(sorted(origins[key]["labels"]))
        if not displayed:
            continue
        item["title"] = displayed[0]
        item["aliases"] = [name for name in dict.fromkeys([*item["aliases"], *displayed])
                           if name != item["title"] and len(name) <= 300][:16]
        groups[item["type"]].append(item)
    return groups


def save(groups, output, data_day):
    for rows in groups.values():
        rows.sort(key=lambda row: (-int(row["year"]), -row.get("votes", 0), row["title"], row["id"]))
    if not groups["movie"] or not groups["tv"]:
        raise ValueError("国产影视数据缺少电影或剧集")
    payload = {
        "source": "Wikidata 产地 × IMDb",
        "source_url": IMDB_DOC,
        "origin_source_url": "https://www.wikidata.org/wiki/Wikidata:Data_access",
        "as_of": data_day,
        "methodology": "Wikidata 标注中国大陆、香港、台湾或澳门为产地之一，再用 IMDb 编号核对片种和上映年份。依年份、票数排序。",
        "attribution": "Information courtesy of IMDb (https://www.imdb.com). Used with permission.",
        "poster_source": "Cinemeta",
        "movies": groups["movie"],
        "series": groups["tv"],
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=output.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(payload, stream, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.chmod(temporary, 0o644)
            os.replace(temporary, output)
        finally:
            temporary.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache-dir", required=True, type=Path)
    parser.add_argument("--output", type=Path,
                        default=Path(__file__).with_name("catalog") / "chinese_catalog.json")
    parser.add_argument("--offline", action="store_true")
    args = parser.parse_args()
    args.cache_dir.mkdir(parents=True, exist_ok=True)
    evidence_file = args.cache_dir / "wikidata-origins.json"
    if args.offline:
        paths = [args.cache_dir / (name + ".tsv.gz") for name in DATASETS]
        evidence = json.loads(evidence_file.read_text(encoding="utf-8"))
    else:
        with ThreadPoolExecutor(max_workers=4) as executor:
            origins_request = executor.submit(fetch_origins)
            paths = list(executor.map(lambda name: download(args.cache_dir, name), DATASETS))
            evidence = origins_request.result()
        evidence_file.write_text(json.dumps(evidence, ensure_ascii=False), encoding="utf-8")
    origins = origin_index(evidence)
    day = datetime.fromtimestamp(paths[0].stat().st_mtime, timezone.utc).date().isoformat()
    titles = get_titles(args.cache_dir, origins, day)
    get_scores(args.cache_dir, titles)
    groups = localized_names(args.cache_dir, titles, origins)
    save(groups, args.output, day)
    print(f"国产电影 {len(groups['movie'])} 部，国产剧集 {len(groups['tv'])} 部")


if __name__ == "__main__":
    main()
