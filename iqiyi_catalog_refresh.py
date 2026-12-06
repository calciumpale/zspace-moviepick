"""Refresh the mainland iQIYI discovery shelf from its public rankings."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from html.parser import HTMLParser
import json
import re
from urllib.parse import urlencode
from urllib.request import Request, build_opener

from discovery_refresh import NoRedirects, exact_date, text, write


RANKING_URL = "https://www.iq.com/wiki/zh_cn/ranking"
CHANNELS = {"movie": ("1", "5485711420338533", "Movie", "电影"),
            "tv": ("2", "6511681539546833", "TVSeries", "电视剧")}
ALBUM = re.compile(r"https://www\.iq\.com/wiki/zh_cn/album/([a-z0-9]+)")
ART = re.compile(r"https://pic[0-9]+\.iqiyipic\.com/[^\s?#]+\.(?:jpg|jpeg|png|webp)")
MAX_HTML = 16 * 1024 * 1024


class CatalogMarkup(HTMLParser):
    def __init__(self):
        super().__init__()
        self.blocks = []
        self.current = None

    def handle_starttag(self, tag, attrs):
        if tag == "script" and dict(attrs).get("type") == "application/ld+json":
            self.current = []

    def handle_data(self, data):
        if self.current is not None:
            self.current.append(data)

    def handle_endtag(self, tag):
        if tag == "script" and self.current is not None:
            self.blocks.append("".join(self.current))
            self.current = None


def ranking_url(kind, page):
    channel, area, _, _ = CHANNELS[kind]
    parameters = {"channel": channel, "sort": "4", "area": area}
    if page > 1:
        parameters["page"] = str(page)
    return RANKING_URL + "?" + urlencode(parameters)


def read_page(job):
    kind, page = job
    request = Request(ranking_url(kind, page), headers={
        "Accept": "text/html", "Accept-Language": "zh-CN",
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
    })
    with build_opener(NoRedirects).open(request, timeout=18) as response:
        payload = response.read(MAX_HTML + 1)
    if len(payload) > MAX_HTML:
        raise ValueError("iQIYI ranking HTML exceeded the size limit")
    parser = CatalogMarkup()
    parser.feed(payload.decode("utf-8"))
    parser.close()
    _, _, schema, label = CHANNELS[kind]
    heading = f"最新 · 中国大陆 · {label} 排行"
    for block in parser.blocks:
        try:
            data = json.loads(block)
        except ValueError:
            continue
        if (isinstance(data, dict) and data.get("@type") == "CollectionPage"
                and str(data.get("name", "")).endswith(heading)):
            entries = data.get("mainEntity", {}).get("itemListElement", [])
            return [row for entry in entries if isinstance(entry, dict)
                    and (row := card(entry.get("item"), kind, schema))]
    raise ValueError("iQIYI mainland ranking was unavailable")


def card(item, kind, schema):
    if not isinstance(item, dict) or item.get("@type") != schema or item.get("countryOfOrigin") not in {
        "内地", "中国大陆", "中国内地"
    }:
        return None
    url, title = item.get("url", ""), text(item.get("name"))
    match = ALBUM.fullmatch(url) if isinstance(url, str) else None
    if not title or not match:
        return None
    identifier = str(int(sha256(match[1].encode("ascii")).hexdigest()[:13], 16))
    poster = text(item.get("image"), 1800)
    published = str(item.get("datePublished", "")).strip()[:10]
    row = {"id": identifier, "type": kind, "title": title, "url": url,
           "poster": poster if ART.fullmatch(poster) else "",
           "year": published[:4] if re.fullmatch(r"[12][0-9]{3}", published[:4]) else ""}
    if released := exact_date(published):
        row["release_date"] = released
    if isinstance(item.get("genre"), list):
        row["genres"] = item["genre"]
    return row


def refresh(output, previous=None):
    today = datetime.now(timezone(timedelta(hours=8))).date().isoformat()
    groups = {kind: {} for kind in CHANNELS}
    jobs = [(kind, page) for kind in CHANNELS for page in range(1, 5)]
    with ThreadPoolExecutor(max_workers=3) as pool:
        for (kind, _), rows in zip(jobs, pool.map(read_page, jobs)):
            groups[kind].update((row["id"], row) for row in rows)
    if min(map(len, groups.values())) < 30:
        raise ValueError("iQIYI ranking was incomplete")
    for path in (output, previous):
        if path is None:
            continue
        try:
            cached = json.loads(path.read_bytes())
        except (OSError, ValueError):
            continue
        if not isinstance(cached, dict) or cached.get("source_url") != ranking_url("tv", 1):
            continue
        for kind, field in (("movie", "movies"), ("tv", "series")):
            for row in cached.get(field, [])[:1000]:
                if isinstance(row, dict) and isinstance(row.get("id"), str):
                    groups[kind].setdefault(row["id"], row)
        break
    write({"source": "爱奇艺中国大陆最新榜", "source_url": ranking_url("tv", 1), "as_of": today,
           "movies": list(groups["movie"].values()), "series": list(groups["tv"].values())}, output)
    return tuple(map(len, groups.values()))
