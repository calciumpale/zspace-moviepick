"""Refresh the Apple movie chart and TVmaze series snapshots from public metadata feeds."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


APPLE_FEED = "https://itunes.apple.com/us/rss/topmovies/limit=100/json"
TVMAZE_API = "https://api.tvmaze.com/"
TVMAZE_SOURCE = "https://www.tvmaze.com/api"
TVMAZE_LICENSE = "https://creativecommons.org/licenses/by-sa/4.0/"
CATALOG = Path(__file__).with_name("catalog")
MAX_RESPONSE = 24 * 1024 * 1024
REFRESH_PERIOD = 24 * 60 * 60
RETRY_PERIOD = 60 * 60
USER_AGENT = "DirectPick/1.0 (personal film and television catalog)"
APPLE_ITEM = re.compile(r"/us/movie/[a-z0-9%-]+/id([1-9][0-9]{0,17})", re.IGNORECASE)
APPLE_ART = re.compile(r"https://is[0-9]+-ssl\.mzstatic\.com/image/thumb/[^?#\s]+/[0-9]+x[0-9]+bb\.(?:png|jpg)")
TVMAZE_PAGE = re.compile(r"https://www\.tvmaze\.com/shows/([1-9][0-9]{0,9})/[a-z0-9-]+")
TVMAZE_ART = re.compile(r"https://static\.tvmaze\.com/uploads/images/medium_portrait/[0-9]+/[0-9]+\.jpg")
IMDB_ID = re.compile(r"tt[0-9]{7,12}")
TV_FORMATS = {"Scripted", "Animation", "Documentary"}


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def fetch_json(url):
    request = Request(url, headers={"Accept": "application/json", "User-Agent": USER_AGENT})
    for delay in (1, 3, None):
        try:
            with build_opener(NoRedirects).open(request, timeout=25) as response:
                content = response.read(MAX_RESPONSE + 1)
            if len(content) > MAX_RESPONSE:
                raise ValueError("片单来源返回数据超出大小限制")
            return json.loads(content)
        except HTTPError as error:
            if delay is None or error.code not in {429, 502, 503, 504}:
                raise
        except (TimeoutError, URLError):
            if delay is None:
                raise
        time.sleep(delay)


def text(value, length=300):
    return " ".join(value.split())[:length] if isinstance(value, str) else ""


def exact_date(value):
    if isinstance(value, str) and re.fullmatch(r"[12][0-9]{3}-[0-9]{2}-[0-9]{2}", value):
        try:
            return date.fromisoformat(value).isoformat()
        except ValueError:
            pass
    return ""


def apple_movie(entry, rank):
    entry_id = entry.get("id") or {}
    identifier = text((entry_id.get("attributes") or {}).get("im:id"), 18)
    page = urlsplit(text(entry_id.get("label"), 500))
    match = APPLE_ITEM.fullmatch(page.path)
    title = text((entry.get("im:name") or {}).get("label"))
    if not title or page.scheme != "https" or page.netloc != "itunes.apple.com" or not match or match[1] != identifier:
        return None
    if page.fragment or (entry.get("im:contentType", {}).get("attributes") or {}).get("term") != "Movie":
        return None
    release_date = exact_date(text((entry.get("im:releaseDate") or {}).get("label"), 40)[:10])
    genre = text((entry.get("category", {}).get("attributes") or {}).get("term"), 60)
    images = entry.get("im:image") or []
    artwork = (text(item.get("label"), 800) for item in reversed(images) if isinstance(item, dict))
    poster = next((candidate for candidate in artwork if APPLE_ART.fullmatch(candidate)), "")
    return dict(id=identifier, type="movie", title=title, rank=rank,
                url=urlunsplit((page.scheme, page.netloc, page.path, "", "")),
                release_date=release_date, year=release_date[:4], poster=poster,
                genres=[genre] if genre else [])


def apple_movies():
    feed = fetch_json(APPLE_FEED)["feed"]
    as_of = exact_date(text(feed["updated"]["label"], 40)[:10])
    if not as_of:
        raise ValueError("Apple 榜单缺少更新时间")
    rows, seen = [], set()
    for rank, raw in enumerate(feed["entry"], 1):
        row = apple_movie(raw, rank)
        if row and row["id"] not in seen:
            rows.append(row)
            seen.add(row["id"])
    if len(rows) < 40:
        raise ValueError("Apple 榜单条目不足，保留已有快照")
    return dict(source="Apple 美国商店热门电影", source_url=APPLE_FEED, as_of=as_of,
                movies=rows, series=[])


def tvmaze_show(show):
    if show.get("type") not in TV_FORMATS or type(show.get("id")) is not int:
        return None
    identifier = str(show["id"])
    title = text(show.get("name"))
    url = text(show.get("url"), 500)
    match = TVMAZE_PAGE.fullmatch(url)
    if not title or not match or match[1] != identifier:
        return None
    release_date = exact_date(show.get("premiered"))
    genres = [label for genre in (show.get("genres") or []) if (label := text(genre, 60))]
    format_genre = {"Animation": "Animation", "Documentary": "Documentary"}.get(show["type"])
    if format_genre and format_genre not in genres:
        genres.append(format_genre)
    poster = text((show.get("image") or {}).get("medium"), 500)
    rating = (show.get("rating") or {}).get("average")
    imdb_id = text((show.get("externals") or {}).get("imdb"), 20)
    result = dict(id=identifier, type="tv", title=title, url=url,
                  release_date=release_date, year=release_date[:4], genres=genres,
                  poster=poster if TVMAZE_ART.fullmatch(poster) else "")
    if type(rating) in (int, float) and 1 <= rating <= 10:
        result.update(rating=rating, rating_source="TVmaze")
    if IMDB_ID.fullmatch(imdb_id):
        result["imdb_id"] = imdb_id
    return result


def tvmaze_series(as_of=None):
    if as_of is None:
        as_of = datetime.now(timezone(timedelta(hours=8))).date()
    # The official schedules cover regional TV broadcasters and worldwide streaming services.
    dates = [as_of - timedelta(days=offset) for offset in range(7)]
    schedule_urls = [TVMAZE_API + "schedule/web?date=" + day.isoformat() for day in dates]
    index_urls = [TVMAZE_API + f"shows?page={page}" for page in range(3)]
    with ThreadPoolExecutor(max_workers=4) as worker:
        schedules = list(worker.map(fetch_json, [*schedule_urls, TVMAZE_API + "schedule/full"]))
        index = list(worker.map(fetch_json, index_urls))
    current = {}
    last_day = (as_of + timedelta(days=45)).isoformat()
    for episodes in schedules:
        for episode in episodes:
            airdate = exact_date(episode.get("airdate"))
            if not airdate or airdate > last_day:
                continue
            show = (episode.get("_embedded") or {}).get("show") or episode.get("show") or {}
            raw = tvmaze_show(show)
            if raw:
                current.setdefault(raw["id"], raw)
    today = as_of.isoformat()
    threshold = (as_of - timedelta(days=150)).isoformat()
    available = [row for row in current.values() if row["release_date"] <= today]
    upcoming = [row for row in current.values() if row["release_date"] > today]
    available.sort(key=lambda row: row["release_date"], reverse=True)
    upcoming.sort(key=lambda row: row["release_date"])
    recent = [row for row in available if row["release_date"] >= threshold]
    continuing = [row for row in available if row["release_date"] < threshold]
    historical = []
    for page in index:
        for show in page:
            row = tvmaze_show(show)
            if row and row.get("rating", 0) >= 7 and row["id"] not in current:
                historical.append(row)
    historical.sort(key=lambda row: (row["rating"], row["release_date"]), reverse=True)
    rows = recent + upcoming + continuing + historical
    if len(rows) < 120:
        raise ValueError("TVmaze 榜单条目不足，保留已有快照")
    return dict(source="TVmaze · 近期档期与往期剧集", source_url=TVMAZE_SOURCE, as_of=as_of.isoformat(),
                attribution="剧集资料来自 TVmaze，采用 CC BY-SA 4.0 许可。", license_url=TVMAZE_LICENSE,
                movies=[], series=rows)


def write(snapshot, output, *, mode=0o644, max_bytes=None):
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=output.parent, delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(snapshot, stream, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            stream.write("\n")
            stream.flush()
            if max_bytes is not None and stream.tell() > max_bytes:
                raise ValueError("片单快照超出大小限制")
            os.fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
        temporary.replace(output)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


SOURCES = {
    "apple": ("apple_movies.json", apple_movies),
    "tvmaze": ("tvmaze.json", tvmaze_series),
}


def refresh(source, output_dir):
    filename, fetch = SOURCES[source]
    snapshot = fetch()
    write(snapshot, output_dir / filename)
    return len(snapshot["movies"]), len(snapshot["series"])


def watch(output_dir):
    next_run = dict.fromkeys(SOURCES, 0)
    while True:
        for source, due in next_run.items():
            if time.monotonic() < due:
                continue
            delay = REFRESH_PERIOD
            try:
                refresh(source, output_dir)
            except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
                logging.getLogger(__name__).warning("%s 片单更新暂不可用 (%s)", source, type(error).__name__)
                delay = RETRY_PERIOD
            next_run[source] = time.monotonic() + delay
        time.sleep(max(1, min(next_run.values()) - time.monotonic()))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=CATALOG)
    parser.add_argument("--source", choices=(*SOURCES, "all"), default="all")
    args = parser.parse_args()
    failed = False
    for source in SOURCES if args.source == "all" else (args.source,):
        try:
            movies, series = refresh(source, args.output_dir)
            print(f"{SOURCES[source][0]}: {movies} 电影，{series} 剧集", flush=True)
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
            print(f"{SOURCES[source][0]}: {error}", flush=True)
            failed = True
    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
