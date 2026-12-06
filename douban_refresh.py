"""Keep a metadata-only copy of the same high-score shelf used by the old picker."""
import argparse
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from http.client import HTTPException
import json
import logging
from pathlib import Path
import re
from time import sleep
from urllib.parse import urlencode
from urllib.request import ProxyHandler, Request, build_opener

import requests

import library
from discovery_refresh import NoRedirects, write


SHELF_SIZE = 500
PAGE_SIZE = 50
MAX_PAGE = 1024 * 1024
MAX_POSTER = 512 * 1024
PERIOD = 24 * 60 * 60
ASIA_TIME = timezone(timedelta(hours=8))
HEADERS = {"Accept": "application/json", "Referer": "https://m.douban.com/",
           "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                         "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Safari/605.1.15"}


def today():
    return datetime.now(ASIA_TIME).date().isoformat()


def page(session, start):
    query = urlencode({"start": start, "limit": PAGE_SIZE})
    with session.get(library.DOUBAN_SOURCE + "&" + query, timeout=(4, 12), stream=True,
                     allow_redirects=False) as response:
        if response.status_code != 200:
            raise ValueError(f"豆瓣返回 HTTP {response.status_code}")
        content = bytearray()
        for chunk in response.iter_content(32768):
            content.extend(chunk)
            if len(content) > MAX_PAGE:
                raise ValueError("豆瓣片单响应超出限制")
    payload = json.loads(content)
    rows = payload.get("items", []) if isinstance(payload, dict) else []
    if not isinstance(rows, list) or len(rows) > PAGE_SIZE or not rows:
        raise ValueError("豆瓣返回无效片单")
    return rows


def item(raw, rank):
    if not isinstance(raw, dict) or raw.get("type") != "movie":
        return None
    identifier = str(raw.get("id", ""))
    title = raw.get("title")
    if (not re.fullmatch(r"[1-9][0-9]{0,17}", identifier) or not isinstance(title, str) or not title.strip()
            or raw.get("uri") != f"douban://douban.com/movie/{identifier}"):
        return None
    description = raw.get("card_subtitle")
    year = re.match(r"\s*((?:18|19|20)\d{2})(?:\s*/|\s*$)", description) if isinstance(description, str) else None
    pic = raw.get("pic")
    poster = (pic.get("normal") or pic.get("large")) if isinstance(pic, dict) else ""
    rating = raw.get("rating")
    rating = rating.get("value") if isinstance(rating, dict) else None
    row = {"id": identifier, "type": "movie", "title": title, "year": year[1] if year else "",
           "url": f"https://movie.douban.com/subject/{identifier}/", "rank": rank,
           "poster": poster, "rating": rating}
    card = library._card("douban", row, "movie", {})
    if not card or "rating" not in card:
        return None
    return {**row, "title": card["title"], "poster": card["poster"]}


@lru_cache(maxsize=64)
def poster(url):
    """Read an approved origin poster without following CDN redirects."""
    types = {"image/jpeg": b"\xff\xd8\xff", "image/png": b"\x89PNG\r\n\x1a\n", "image/webp": b"RIFF"}
    request = Request(url, headers={"Accept": ",".join(types), "Referer": "https://m.douban.com/"})
    try:
        with build_opener(ProxyHandler({}), NoRedirects()).open(request, timeout=6) as response:
            content_type = response.headers.get_content_type()
            signature = types.get(content_type)
            if response.status != 200 or not signature:
                raise ValueError("豆瓣海报响应无效")
            length = response.headers.get("Content-Length")
            content = response.read(MAX_POSTER + 1)
    except HTTPException as error:
        raise OSError("豆瓣海报连接提前结束") from error
    if len(content) > MAX_POSTER:
        raise ValueError("豆瓣海报尺寸超出限制")
    if length is not None and (not re.fullmatch(r"[0-9]{1,18}", length.strip()) or int(length) != len(content)):
        raise ValueError("豆瓣海报连接提前结束")
    if not content.startswith(signature) or (content_type == "image/webp" and content[8:12] != b"WEBP"):
        raise ValueError("豆瓣海报格式不匹配")
    return content, content_type


def refresh(output):
    movies = {}
    with requests.Session() as session:
        session.trust_env = False
        session.headers.update(HEADERS)
        for offset in range(0, SHELF_SIZE, PAGE_SIZE):
            for rank, raw in enumerate(page(session, offset), offset + 1):
                row = item(raw, rank)
                if row:
                    movies.setdefault(row["id"], row)
    if len(movies) < SHELF_SIZE * 0.9:
        raise ValueError("豆瓣片单不完整，继续使用上次快照")
    data = {"source": "豆瓣电影 · 豆瓣高分", "source_url": library.DOUBAN_SOURCE,
            "as_of": today(), "movies": list(movies.values()), "series": []}
    write(data, output, mode=0o600)
    return len(movies)


def watch(output):
    while True:
        try:
            if library._load("douban")[0]["as_of"] != today():
                refresh(output)
        except (OSError, ValueError, requests.RequestException) as error:
            logging.getLogger(__name__).warning("豆瓣高分更新暂不可用 (%s)", type(error).__name__)
        sleep(PERIOD)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    print(f"豆瓣高分片单已更新，共 {refresh(args.output)} 部。")


if __name__ == "__main__":
    main()
