"""Build the catalog of Mainland, Hong Kong and Taiwan films and television."""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from urllib.parse import urlencode, urlsplit

import requests

from douban_refresh import HEADERS, today


BASE_URL = "https://m.douban.com/rexxar/api/v2"
SOURCE_URL = BASE_URL + "/movie/recommend"
REGIONS = ("中国大陆", "中国香港", "中国台湾")
PAGE_SIZE = 100
MAX_RESPONSE = 2 * 1024 * 1024
DIGITS = re.compile(r"[1-9][0-9]{0,17}")
YEAR = re.compile(r"^((?:18|19|20)\d{2})(?!\d)")
POSTER_HOST = re.compile(r"img[0-9]+\.doubanio\.com")
POSTER_PATH = re.compile(r"/view/photo/[sm]_ratio_poster/public/[pP][0-9]+\.(?:jpg|png|webp)")


def fetch(job):
    kind, region, year, offset = job
    tags = ",".join(filter(None, (region, year)))
    params = urlencode({"refresh": 0, "start": offset, "count": PAGE_SIZE,
                        "selected_categories": json.dumps({"类型": "", "地区": region}, ensure_ascii=False),
                        "uncollect": "false", "score_range": "0,10", "tags": tags, "sort": "S"})
    with requests.Session() as session:
        session.trust_env = False
        with session.get(f"{BASE_URL}/{kind}/recommend?{params}", headers=HEADERS, timeout=(5, 16),
                         stream=True, allow_redirects=False) as response:
            if response.status_code != 200:
                raise requests.HTTPError(f"HTTP {response.status_code}", response=response)
            content = bytearray()
            for chunk in response.iter_content(32768):
                content.extend(chunk)
                if len(content) > MAX_RESPONSE:
                    raise ValueError("recommend page exceeds size limit")
    payload = json.loads(content)
    if not isinstance(payload, dict) or payload.get("start") != offset or not isinstance(payload.get("items"), list):
        raise ValueError("invalid recommend page")
    items = payload["items"]
    if len(items) > PAGE_SIZE:
        raise ValueError("recommend page exceeds item limit")
    return items


def approved_poster(url):
    if not isinstance(url, str) or any(char.isspace() for char in url):
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return (parts.scheme == "https" and POSTER_HOST.fullmatch(parts.netloc) and
            POSTER_PATH.fullmatch(parts.path) and not parts.query and not parts.fragment)


def item(entry, kind, region, year):
    if not isinstance(entry, dict):
        return None
    row = entry.get("subject", entry)
    if not isinstance(row, dict) or row.get("type") != kind:
        return None
    identifier = row.get("id")
    title = row.get("title")
    if (not isinstance(identifier, str) or not DIGITS.fullmatch(identifier) or
            row.get("uri") != f"douban://douban.com/{kind}/{identifier}" or
            not isinstance(title, str) or not title.strip() or len(title) > 300 or
            any(ord(char) < 32 or ord(char) == 127 for char in title)):
        return None
    subtitle = row.get("card_subtitle")
    if not isinstance(subtitle, str):
        return None
    parts = [segment.strip() for segment in subtitle.split("/")]
    if len(parts) < 2 or region not in parts[1]:
        return None
    match = YEAR.match(parts[0])
    release_year = match[1] if match else ""
    if year and release_year != year:
        return None
    pictures = row.get("pic")
    if not isinstance(pictures, dict):
        pictures = {}
    poster = next((url for url in (pictures.get("normal"), pictures.get("large")) if approved_poster(url)), "")
    score = row.get("rating")
    rating = score.get("value") if isinstance(score, dict) else None
    return {"id": identifier, "type": kind, "title": title.strip(), "year": release_year,
            "poster": poster, "url": f"https://movie.douban.com/subject/{identifier}/",
            "rating": rating if type(rating) in {int, float} and 0 < rating <= 10 else None,
            "regions": [name for name in REGIONS if name in parts[1]]}


def collect(index, jobs):
    ok = failed = 0
    rate_limited = False
    with ThreadPoolExecutor(max_workers=4) as pool:
        pending = {pool.submit(fetch, job): job for job in jobs}
        for future in as_completed(pending):
            job = pending[future]
            kind, region, year, _ = job
            try:
                rows = future.result()
            except (requests.RequestException, ValueError) as error:
                failed += 1
                print("Skipped catalog page", *job, type(error).__name__, flush=True)
                if isinstance(error, requests.HTTPError) and error.response.status_code == 429:
                    rate_limited = True
                    for remainder in pending:
                        remainder.cancel()
                    break
                continue
            ok += 1
            for raw in rows:
                card = item(raw, kind, region, year)
                if card and card["id"] not in index:
                    index[card["id"]] = card
    print(f"Received {ok} pages, skipped {failed}, collected {len(index)} titles", flush=True)
    return rate_limited


def publish(index, output):
    rows = sorted(index.values(), key=lambda card: (-float(card["rating"] or 0), -int(card["year"] or 0),
                                                    int(card["id"])))
    movies = [row for row in rows if row["type"] == "movie"]
    series = [row for row in rows if row["type"] == "tv"]
    if min(len(movies), len(series)) < 300:
        raise ValueError("too few validated movies or television series to publish")
    catalog = {"source": "豆瓣电影与电视剧 · 中国大陆、香港、台湾", "source_url": SOURCE_URL,
               "as_of": today(), "movies": movies, "series": series}
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=output.parent, delete=False) as stream:
        scratch = Path(stream.name)
        try:
            json.dump(catalog, stream, ensure_ascii=False, separators=(",", ":"))
            stream.write("\n")
            stream.flush()
            scratch.replace(output)
        finally:
            scratch.unlink(missing_ok=True)
    print(f"Published {len(movies)} movies and {len(series)} television titles", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    index = {}
    for offsets in ((0, 100, 200), (300, 400)):
        rate_limited = collect(index, [(kind, region, "", offset) for offset in offsets for region in REGIONS
                                      for kind in ("movie", "tv")])
        if len(index) >= 900:
            publish(index, args.output)
        if rate_limited:
            if not args.output.exists():
                raise ValueError("upstream rate limit before a usable catalog could be written")
            return
    year = int(today()[:4])
    collect(index, [(kind, "中国大陆", str(year - age), offset) for age in range(5) for offset in (0, 100)
                    for kind in ("movie", "tv")])
    publish(index, args.output)


if __name__ == "__main__":
    main()
