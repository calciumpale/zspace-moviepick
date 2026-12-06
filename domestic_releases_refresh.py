"""Refresh verified Chinese premieres from Douban's public subject metadata."""

import argparse
from calendar import monthrange
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from itertools import zip_longest
import json
from pathlib import Path
import re
from urllib.parse import urlencode

import requests

from discovery_refresh import exact_date, text, write
from douban_chinese_refresh import BASE_URL, DIGITS, HEADERS, REGIONS, SOURCE_URL, approved_poster


MAX_RESPONSE = 2 * 1024 * 1024
PREMIERE = re.compile(r"([12][0-9]{3}-[0-9]{2}-[0-9]{2})(?:\s*[(（][^)）]+[)）])?")
LOCAL_TIME = timezone(timedelta(hours=8))
VERSION = "https://movie.douban.com/subject/{}/"
MAX_DETAILS = 56


class SubjectRateLimited(ValueError):
    pass


def load(endpoint):
    with requests.Session() as session:
        session.trust_env = False
        with session.get(BASE_URL + endpoint, headers=HEADERS, timeout=(5, 12),
                         stream=True, allow_redirects=False) as response:
            if response.status_code == 429:
                raise SubjectRateLimited("豆瓣限制请求频率")
            if response.status_code == 400:
                failure = response.raw.read(2048, decode_content=True)
                if b"subject_ip_rate_limit" in failure:
                    raise SubjectRateLimited("豆瓣限制详情请求频率")
            response.raise_for_status()
            if response.status_code != 200:
                raise ValueError("豆瓣片目返回非预期响应")
            content = bytearray()
            for chunk in response.iter_content(32768):
                content.extend(chunk)
                if len(content) > MAX_RESPONSE:
                    raise ValueError("豆瓣片目响应超出大小限制")
    result = json.loads(content)
    if not isinstance(result, dict):
        raise ValueError("豆瓣片目响应格式有误")
    return result


def suggestions(kind, region, year, order, count):
    query = urlencode({"start": 0, "count": count, "refresh": 0, "uncollect": "false", "score_range": "0,10",
                       "selected_categories": json.dumps({"类型": "", "地区": region}, ensure_ascii=False),
                       "tags": f"{region},{year}", "sort": order})
    return load(f"/{kind}/recommend?{query}")["items"]


def in_theaters():
    return load("/subject_collection/movie_showing/items?start=0&count=80")["subject_collection_items"]


def subject_ids(rows, kind):
    if not isinstance(rows, list):
        raise ValueError("豆瓣候选片单格式有误")
    identifiers = []
    for row in rows:
        subject = row.get("subject", row) if isinstance(row, dict) else {}
        if not isinstance(subject, dict) or subject.get("type") != kind:
            continue
        identifier = subject.get("id", "")
        subtitle = subject.get("card_subtitle")
        parts = subtitle.split(" /") if isinstance(subtitle, str) else []
        if (isinstance(identifier, str) and DIGITS.fullmatch(identifier) and len(parts) >= 2
                and any(region in parts[1] for region in REGIONS)):
            identifiers.append(identifier)
    return identifiers


def month_floor(day):
    year, month = day.year, day.month - 2
    if month <= 0:
        year, month = year - 1, month + 12
    return date(year, month, min(day.day, monthrange(year, month)[1]))


def theatrical_release(item, earliest, today):
    if not isinstance(item, dict) or item.get("type") != "movie":
        return None
    identifier = item.get("id")
    title = text(item.get("title"))
    if (not isinstance(identifier, str) or not DIGITS.fullmatch(identifier) or not title
            or item.get("uri") != f"douban://douban.com/movie/{identifier}"):
        return None
    year, month_day = item.get("year"), item.get("release_date")
    if not isinstance(year, str) or not isinstance(month_day, str) or not re.fullmatch(r"\d{2}\.\d{2}", month_day):
        return None
    # The dated cinema lineup provides a month/day. Requiring the title's original
    # release year to match the current window excludes older theatrical reissues.
    release = exact_date(year + "-" + month_day.replace(".", "-"))
    subtitle = text(item.get("card_subtitle"), 500).split(" / ")
    if not earliest <= release <= today or len(subtitle) < 3:
        return None
    regions = [region for region in REGIONS if region in subtitle[1]]
    if not regions:
        return None
    poster = (item.get("cover") or {}).get("url", "")
    rating = (item.get("rating") or {}).get("value")
    return dict(id=identifier, type="movie", title=title, url=VERSION.format(identifier), year=year,
                release_date=release, release_kind="中国大陆院线上映", regions=regions,
                genres=subtitle[2].split(), poster=poster if approved_poster(poster) else "",
                rating=rating if type(rating) in (int, float) and 1 <= rating <= 10 else None)


def subject_release(kind, identifier, earliest, today):
    subject = load(f"/{kind}/{identifier}")
    if (subject.get("id") != identifier or subject.get("type") != kind or subject.get("is_show") is True
            or subject.get("uri") != f"douban://douban.com/{kind}/{identifier}"):
        return None
    regions = [region for region in subject.get("countries", []) if region in REGIONS]
    title = text(subject.get("title"))
    if not regions or not title:
        return None
    confirmed = []
    for value in subject.get("pubdate") or []:
        match = PREMIERE.fullmatch(value) if isinstance(value, str) else None
        if match and (day := exact_date(match[1])):
            confirmed.append(day)
    release = min(confirmed, default="")
    if not earliest <= release <= today or subject.get("is_released") is False:
        return None
    picture = subject.get("pic") or {}
    cover = subject.get("cover_url", "")
    poster = next((url for url in (picture.get("normal"), picture.get("large"), cover)
                   if approved_poster(url)), "")
    rating = (subject.get("rating") or {}).get("value")
    aliases = [label for value in subject.get("aka") or [] if (label := text(value)) and label != title]
    genres = [label for value in subject.get("genres") or [] if (label := text(value, 60))]
    return dict(id=identifier, type=kind, title=title, url=VERSION.format(identifier), year=release[:4],
                release_date=release, regions=regions, genres=genres, aliases=aliases[:16], poster=poster,
                rating=rating if type(rating) in (int, float) and 1 <= rating <= 10 else None)


def candidates(today, earliest):
    lists = []
    for region in REGIONS:
        limit = 40 if region == REGIONS[0] else 14
        for year in dict.fromkeys((today.year, earliest.year)):
            lists.append(subject_ids(suggestions("tv", region, year, "U", limit), "tv"))
            if region == REGIONS[0]:
                lists.append(subject_ids(suggestions("tv", region, year, "R", 14), "tv"))
    return list(dict.fromkeys(identifier for column in zip_longest(*lists) for identifier in column if identifier))[:MAX_DETAILS]


def refresh(output):
    today = datetime.now(LOCAL_TIME).date()
    earliest = month_floor(today)
    first, last = earliest.isoformat(), today.isoformat()
    movies = {row["id"]: row for entry in in_theaters() if (row := theatrical_release(entry, first, last))}
    queries = candidates(today, earliest)
    series = []
    with ThreadPoolExecutor(max_workers=3) as pool:
        work = [pool.submit(subject_release, "tv", identifier, first, last) for identifier in queries]
        for task in work:
            try:
                row = task.result()
            except SubjectRateLimited:
                for request in work:
                    request.cancel()
                break
            except requests.HTTPError as error:
                if error.response is None or error.response.status_code not in {400, 404, 410}:
                    for request in work:
                        request.cancel()
                    raise
                continue
            except (requests.ConnectionError, requests.Timeout):
                continue
            if row:
                series.append(row)
    if len(movies) < 4 or len(series) < 4:
        raise ValueError("豆瓣近两月片目不足，继续使用上次快照")
    movie_rows = list(movies.values())
    for rows in (movie_rows, series):
        rows.sort(key=lambda row: (row["release_date"], row["id"]), reverse=True)
    write(dict(source="豆瓣 · 大陆院线上映与华语剧首播", source_url=SOURCE_URL,
               as_of=today.isoformat(), movies=movie_rows, series=series), output)
    return len(movie_rows), len(series)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", nargs="?", type=Path,
                        default=Path(__file__).with_name("catalog") / "douban_recent.json")
    options = parser.parse_args()
    movie_count, tv_count = refresh(options.output)
    print(f"已核对 {movie_count} 部电影、{tv_count} 部电视剧的首映或首播日期。")
