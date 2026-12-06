"""Refresh the official Hong Kong Netflix discovery shelf without changing failed snapshots."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
import json
import logging
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from time import monotonic
from urllib.parse import urljoin, urlsplit

import requests


BASE = "https://www.netflix.com"
HOST = "www.netflix.com"
MAIN_GENRE = "839338"
GENRES = {
    MAIN_GENRE: ("独家作品", ("Netflix 獨家", "Netflix 独家", "Only on Netflix")),
    "34399": ("电影目录", ("電影", "电影", "Movies")),
    "83": ("剧集与节目", ("節目", "電視節目", "节目", "TV Shows")),
    "67879": ("韩国剧集与节目", ("韓國節目", "韩国节目", "Korean TV Shows")),
    "7424": ("动漫", ("動漫", "動畫", "动漫", "Anime")),
    "5685": ("韩国电影", ("韓國電影", "韩国电影", "Korean Movies")),
}
HK_TIME = timezone(timedelta(hours=8))
MAX_PAGE = 12 * 1024 * 1024
MAX_SNAPSHOT = 12 * 1024 * 1024
REGION = frozenset({"hk", "hk-zh", "hk-en"})
TITLE_PATH = re.compile(r"/(?:[a-z]{2}(?:-[a-z]{2})?/)?title/([1-9][0-9]{0,17})/?")
POSTER_STYLE = re.compile(r"""background-image:\s*url\(\s*['"]?(https://[^)'"\s]+)""", re.I)
NETFLIX_CDNS = (".nflxso.net", ".nflximg.net", ".nflxext.com", ".nflximg.com")
KINDS = {"Movie": "movie", "TVSeries": "tv"}
USER_AGENT = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
              "Chrome/132.0.0.0 Safari/537.36")


def genre_url(genre, region="hk"):
    return f"{BASE}/{region}/browse/genre/{genre}"


def official_parts(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 3500 or re.search(r"[\s\\\x00-\x1f]", value):
        return None
    try:
        parts = urlsplit(value)
        if (parts.scheme == "https" and parts.hostname and parts.port in (None, 443)
                and parts.username is None and parts.password is None and not parts.fragment):
            return parts
    except ValueError:
        pass
    return None


def allowed_genre_url(url, genre):
    parts = official_parts(url)
    if not parts or parts.hostname != HOST or parts.query:
        return False
    path = parts.path.rstrip("/").split("/")
    return len(path) == 5 and path[1] in REGION and path[2:] == ["browse", "genre", genre]


def title_id(url):
    parts = official_parts(url)
    match = TITLE_PATH.fullmatch(parts.path) if parts and parts.hostname == HOST else None
    return match[1] if match else None


def text(value):
    return " ".join(value.split())[:300] if isinstance(value, str) else ""


class NetflixPage(HTMLParser):
    def __init__(self):
        super().__init__()
        self.lists = []
        self.posters = {}
        self.recent = set()
        self.heading = None
        self.section = ""
        self.item = None
        self.schema = None

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == "h2":
            self.heading = []
        elif tag == "script" and values.get("type") == "application/ld+json":
            self.schema = []
        elif tag == "a":
            self.item = title_id(values.get("href"))
            if self.item and self.section in {"Netflix 最新作品", "New on Netflix"}:
                self.recent.add(self.item)
        if self.item and self.item not in self.posters:
            poster = None
            if tag == "span" and (match := POSTER_STYLE.search(values.get("style") or "")):
                poster = match[1]
            elif tag == "img":
                poster = values.get("data-src") or values.get("src")
            if (parts := official_parts(poster)) and parts.hostname.endswith(NETFLIX_CDNS):
                self.posters[self.item] = poster

    def handle_data(self, data):
        if self.schema is not None:
            self.schema.append(data)
        if self.heading is not None:
            self.heading.append(data)

    def handle_endtag(self, tag):
        if tag == "a":
            self.item = None
        elif tag == "h2" and self.heading is not None:
            self.section = text("".join(self.heading))
            self.heading = None
        elif tag == "script" and self.schema is not None:
            try:
                value = json.loads("".join(self.schema))
                if (isinstance(value, dict) and value.get("@type") == "ItemList"
                        and isinstance(value.get("itemListElement"), list)):
                    self.lists.append(value)
            except (ValueError, RecursionError):
                pass
            finally:
                self.schema = None


def parse(page, genre, require_media=True):
    parser = NetflixPage()
    parser.feed(page)
    parser.close()
    groups = [group for group in parser.lists if group.get("name") in GENRES[genre][1]]
    if not groups and len(parser.lists) == 1:
        groups = parser.lists
    rows = {}
    for group in groups:
        for entry in group["itemListElement"]:
            item = entry.get("item") if isinstance(entry, dict) else None
            if not isinstance(item, dict) or not isinstance(item.get("@type"), str):
                continue
            identifier = title_id(item.get("url"))
            kind = KINDS.get(item["@type"])
            name = text(item.get("name"))
            if identifier and kind and name and identifier not in rows:
                rows[identifier] = {
                    "id": identifier, "type": kind, "title": name, "url": BASE + "/hk/title/" + identifier,
                    "poster": parser.posters.get(identifier, ""), "recent": identifier in parser.recent,
                }
    if require_media:
        movies = sum(row["type"] == "movie" for row in rows.values())
        if (len(rows) < 30 or sum(bool(row["poster"]) for row in rows.values()) * 2 < len(rows)
                or genre == MAIN_GENRE and min(movies, len(rows) - movies) < 20):
            raise ValueError("Netflix 香港片单缺少足够的影片或海报")
    return rows


def fetch(genre, region="hk"):
    url = genre_url(genre, region)
    language = "en-HK,en;q=0.9" if region == "hk-en" else "zh-HK,zh-TW;q=0.9,zh;q=0.8"
    deadline = monotonic() + 20
    with requests.Session() as session:
        session.trust_env = False
        session.headers.update({"User-Agent": USER_AGENT, "Accept-Language": language, "Accept": "text/html"})
        for _ in range(3):
            if not allowed_genre_url(url, genre):
                raise ValueError("Netflix 片单跳转超出香港官方目录")
            with session.get(url, timeout=(4, 7), stream=True, allow_redirects=False) as response:
                if response.status_code in (301, 302, 303, 307, 308) and response.headers.get("Location"):
                    if monotonic() > deadline:
                        raise TimeoutError("Netflix 片单读取超时")
                    url = urljoin(url, response.headers["Location"])
                    continue
                if response.status_code != 200:
                    raise ValueError(f"Netflix 香港片单返回 HTTP {response.status_code}")
                if response.headers.get("Content-Type", "").split(";", 1)[0].lower() != "text/html":
                    raise ValueError("Netflix 片单未返回 HTML")
                body = bytearray()
                for chunk in response.iter_content(64 * 1024):
                    body.extend(chunk)
                    if len(body) > MAX_PAGE or monotonic() > deadline:
                        raise ValueError("Netflix 片单读取超出限制")
                return body.decode("utf-8")
    raise ValueError("Netflix 片单跳转次数超出限制")


def prior_snapshot(path):
    if path is None:
        return {}
    try:
        with path.open("rb") as stream:
            body = stream.read(MAX_SNAPSHOT + 1)
        if len(body) > MAX_SNAPSHOT:
            return {}
        payload = json.loads(body)
        if (isinstance(payload, dict) and allowed_genre_url(payload.get("source_url"), MAIN_GENRE)
                and isinstance(payload.get("collections"), list)
                and all(isinstance(payload.get(key), list) and payload[key] for key in ("movies", "series"))):
            return payload
    except (OSError, ValueError, RecursionError):
        pass
    return {}


def prior_titles(snapshot):
    for key, kind in (("movies", "movie"), ("series", "tv")):
        for row in snapshot.get(key, []):
            if not isinstance(row, dict):
                continue
            identifier = title_id(row.get("url"))
            if identifier and identifier == row.get("id") and row.get("type") == kind and text(row.get("title")):
                yield identifier, row


def read_group(genre):
    rows = parse(fetch(genre), genre)
    try:
        aliases = parse(fetch(genre, "hk-en"), genre, require_media=False)
        for identifier, row in rows.items():
            alias = aliases.get(identifier, {})
            if alias.get("type") == row["type"] and alias["title"] != row["title"]:
                row["aliases"] = [alias["title"]]
    except (OSError, ValueError) as error:
        logging.info("Netflix 香港英文片名 %s 暂不可用（%s）", genre, type(error).__name__)
    return rows


def valid_day(value):
    if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        try:
            return datetime.strptime(value, "%Y-%m-%d").date().isoformat()
        except ValueError:
            pass
    return ""


def combine(groups, previous, day):
    cutoff = (datetime.fromisoformat(day).date() - timedelta(days=30)).isoformat()
    before = dict(prior_titles(previous))
    old_days = {
        item["id"]: valid_day(item.get("as_of"))
        for item in previous.get("collections", [])
        if isinstance(item, dict) and isinstance(item.get("id"), str)
    }
    previous_day = valid_day(previous.get("as_of"))
    entries, collections = {}, []
    for genre, fresh in groups:
        stamp = day if fresh is not None else old_days.get(genre) or previous_day
        if not stamp or stamp > day:
            continue
        rows = fresh if fresh is not None else {
            identifier: item for identifier, item in before.items()
            if isinstance(item.get("collections"), list) and genre in item["collections"] and not item.get("archived")
        }
        if not rows:
            continue
        collections.append({"id": genre, "label": GENRES[genre][0], "url": genre_url(genre), "as_of": stamp})
        for identifier, row in rows.items():
            old = before.get(identifier, {})
            if identifier not in entries:
                entries[identifier] = {**row, "collections": [], "last_listed": stamp, "archived": False,
                                       "recent": False, "aliases": []}
                if old.get("title_locale") == "zh-Hans" and old.get("type") == row["type"]:
                    entries[identifier].update(title=old["title"], title_locale="zh-Hans")
            current = entries[identifier]
            if current["type"] != row["type"]:
                continue
            current["collections"].append(genre)
            current["recent"] |= bool(fresh and row.get("recent"))
            current["last_listed"] = max(current["last_listed"], stamp)
            aliases = [current["title"], row["title"], old.get("title")]
            for item in (current, row, old):
                if isinstance(item.get("aliases"), list):
                    aliases.extend(item["aliases"][:8])
            unique = {name.casefold(): name for value in aliases if (name := text(value))}
            current["aliases"] = [value for key, value in unique.items() if key != current["title"].casefold()][:8]
            if not current.get("poster"):
                current["poster"] = row.get("poster") or old.get("poster") or ""
    archive_dates = []
    for identifier, row in before.items():
        last_seen = valid_day(row.get("last_listed")) or previous_day
        if identifier not in entries and cutoff <= last_seen <= day:
            entries[identifier] = {**row, "collections": ["0"], "recent": False,
                                   "archived": True, "last_listed": last_seen}
            archive_dates.append(last_seen)
    if archive_dates:
        collections.append({"id": "0", "label": "近期收录（近 30 天）", "url": genre_url(MAIN_GENRE),
                            "as_of": max(archive_dates)})
    return {
        "source": "Netflix 公开片单 · 中国香港", "source_url": genre_url(MAIN_GENRE), "as_of": day,
        "collections": collections,
        "movies": sorted((row for row in entries.values() if row["type"] == "movie"), key=lambda row: not row["recent"]),
        "series": sorted((row for row in entries.values() if row["type"] == "tv"), key=lambda row: not row["recent"]),
    }


def refresh(output, previous=None):
    output = Path(output)
    prior = prior_snapshot(output) or prior_snapshot(Path(previous) if previous is not None else None)
    # Fail unchanged on an unavailable main board. Optional categories keep only prior official rows.
    groups = [(MAIN_GENRE, read_group(MAIN_GENRE))]

    def supplemental(genre):
        try:
            return genre, read_group(genre)
        except (OSError, ValueError) as error:
            logging.warning("Netflix 香港片单 %s 未更新（%s）", genre, error)
            return genre, None

    with ThreadPoolExecutor(max_workers=3) as executor:
        groups.extend(executor.map(supplemental, (genre for genre in GENRES if genre != MAIN_GENRE)))
    day = datetime.now(HK_TIME).date().isoformat()
    payload = combine(groups, prior, day)
    encoded = (json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")
    if len(encoded) > MAX_SNAPSHOT:
        raise ValueError("Netflix 片单输出超出限制")
    output.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=output.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
            os.chmod(temporary, 0o644)
            os.replace(temporary, output)
        finally:
            temporary.unlink(missing_ok=True)
    return len(payload["movies"]), len(payload["series"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--previous", type=Path)
    args = parser.parse_args()
    try:
        movies, series = refresh(args.output, args.previous)
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")
    print(f"Netflix 香港片单已刷新，电影 {movies} 部，剧集 {series} 部")


if __name__ == "__main__":
    main()
