"""Read-only film and TV discovery metadata. Catalog IDs never resolve to download URLs here."""
from bisect import bisect_right
from calendar import monthrange
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from functools import cached_property, lru_cache
from itertools import chain, zip_longest
import hashlib
import json
import logging
import os
from operator import itemgetter
from pathlib import Path
import re
import stat
import unicodedata
from urllib.parse import parse_qs, urlencode, urlsplit

BUNDLED = Path(__file__).resolve().parent / "catalog"
LIVE = Path(os.environ.get("DIRECT_PICK_CATALOG_DIR", "/catalog-live"))
IMDB_UPDATED = Path(os.environ.get("DIRECT_PICK_CATALOG_OUTPUT_DIR") or os.environ.get("DIRECT_PICK_IMDB_DIR")
                    or Path(os.environ.get("DIRECT_PICK_DATA", "/data")) / "catalog")
LOG = logging.getLogger(__name__)
# Only read these fixed filenames. The optional live directory is the original picker's public metadata volume.
BOARDS = {"netflix": ("Netflix", "catalog.json"), "china": ("国产影视", "iqiyi.json"),
          "imdb": ("IMDb 评分榜", "imdb.json"), "douban": ("豆瓣高分", "douban.json"),
          "tvmaze": ("TVmaze 剧集", "tvmaze.json"), "apple-movies": ("Apple 电影榜", "apple_movies.json"),
          "new-releases": ("新片速递", None)}
BOARD_ALIASES = {"china-new": "china"}
EXTRA_BOARDS = {"tvmaze", "apple-movies"}
WORK_BOARDS = tuple(board for board, (_label, filename) in BOARDS.items() if filename)
NETFLIX_CDNS = (".nflxso.net", ".nflximg.net", ".nflxext.com", ".nflximg.com")
IMDB_DATASETS = {"https://developer.imdb.com/non-commercial-datasets/",
                 "https://data.imdb.com/non-commercial-datasets/"}
IMDB_ID = re.compile(r"tt[0-9]{7,12}")
TVMAZE_CREDIT = re.compile(r"https://www\.tvmaze\.com/(?:shows|seasons)/[1-9][0-9]{0,9}/[a-z0-9-]+/?")
TVMAZE_ART = re.compile(r"/uploads/images/(?:medium|original)_portrait/[0-9]+/[0-9]+\.jpg")
APPLE_SOURCE = "https://itunes.apple.com/us/rss/topmovies/limit=100/json"
APPLE_ART_HOST = re.compile(r"is[0-9]+-ssl\.mzstatic\.com")
DOUBAN_API = "https://m.douban.com/rexxar/api/v2/subject/recent_hot/movie"
DOUBAN_SOURCE = DOUBAN_API + "?" + urlencode({"category": "豆瓣高分"})
DOUBAN_CHINESE_SOURCE = "https://m.douban.com/rexxar/api/v2/movie/recommend"
DOUBAN_BOARDS = {"douban", "china-douban"}
CHINA_ADDITIONS = (("china", "iqiyi_library.json", "爱奇艺"),
                   ("china-douban", "douban_chinese.json", "豆瓣"),
                   ("china-douban", "douban_recent.json", "豆瓣"),
                   ("imdb", "chinese_catalog.json", "IMDb"))
MAX_FILE = 12 * 1024**2
_NON_NAME = re.compile(r"[\W_]+")
_LATIN = re.compile(r"[a-zA-Z]")
SORT_ORDERS = ("default", "date", "rating")
_GENRE_NAMES = {
    "科幻": ("Sci-Fi", "Science Fiction", "科幻片"),
    "悬疑": ("Mystery", "懸疑", "推理"),
    "爱情": ("Romance", "愛情", "爱情片"),
    "动作": ("Action", "動作", "动作片"),
    "喜剧": ("Comedy", "喜劇", "喜剧片"),
    "剧情": ("Drama", "劇情", "剧情片"),
    "犯罪": ("Crime", "犯罪片"),
    "惊悚": ("Thriller", "驚悚", "惊悚片"),
    "恐怖": ("Horror", "恐怖片"),
    "奇幻": ("Fantasy", "奇幻片"),
    "冒险": ("Adventure", "冒險"),
    "动画": ("Animation", "Anime", "動漫", "動畫", "动漫"),
    "纪录片": ("Documentary", "紀錄片", "记录片", "紀實", "纪实"),
    "历史": ("History", "歷史"),
    "战争": ("War", "戰爭"),
    "家庭": ("Family", "Children", "Kids", "儿童", "兒童"),
    "传记": ("Biography", "傳記"),
    "音乐": ("Music", "音樂"),
    "歌舞": ("Musical",),
    "运动": ("Sport", "Sports", "運動", "体育"),
    "西部": ("Western",),
    "短片": ("Short",),
    "真人秀": ("Reality-TV", "Reality"),
    "脱口秀": ("Talk-Show", "脫口秀"),
    "综艺": ("Game-Show", "綜藝"),
    "新闻": ("News", "新聞"),
    "武侠": ("Martial Arts", "武俠"),
    "古装": ("Costume", "古裝"),
    "青春": ("Coming-of-age",),
    "职场": ("Workplace", "職場"),
    "超自然": ("Supernatural",),
    "医疗": ("Medical", "醫療"),
    "法律": ("Legal",),
    "美食": ("Food",),
    "旅游": ("Travel", "旅遊"),
}


def _normal(value):
    return _NON_NAME.sub("", unicodedata.normalize("NFKC", value).casefold())


GENRES = tuple(_GENRE_NAMES)
_GENRE_LABELS = {_normal(label): key for key, options in _GENRE_NAMES.items()
                 for label in (key, *options)}


def _genres(value):
    if isinstance(value, str):
        value = re.split(r"[,，、|/]", value, maxsplit=23)
    if not isinstance(value, list):
        return []
    options = chain.from_iterable(_text(entry, 80).split("&") for entry in value[:24])
    labels = (_GENRE_LABELS.get(_normal(option)) for option in options)
    return list(dict.fromkeys(label for label in labels if label))


def _release_date(value):
    if not isinstance(value, str) or not re.fullmatch(r"[12]\d{3}-\d{2}-\d{2}", value):
        return ""
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        return ""


def _add_metadata(card, metadata):
    if not isinstance(metadata, dict):
        return
    if genres := _genres(metadata.get("genres")):
        card["genres"] = list(dict.fromkeys([*card.get("genres", ()), *genres]))
    if not card.get("release_date") and (released := _release_date(metadata.get("release_date"))):
        card["release_date"] = released
    if not card.get("year"):
        year = card.get("release_date", "")[:4] or _text(metadata.get("year"), 4)
        if re.fullmatch(r"[12]\d{3}", year):
            card["year"] = year
    if "rating" not in card:
        rating, source = metadata.get("rating"), metadata.get("rating_source")
        if type(rating) in (float, int) and 1 <= rating <= 10 and source in ("IMDb", "豆瓣", "TVmaze"):
            card.update(rating=rating, rating_source=source)
            votes = metadata.get("votes")
            if type(votes) is int and votes > 0:
                card["votes"] = votes


def public_board(board):
    return BOARD_ALIASES.get(board, board)


class _Shelf:
    """Indexes derived from one immutable snapshot, replaced with that snapshot."""

    def __init__(self, cards):
        self.cards = cards
        self.by_id = {card["id"]: card for card in cards}
        self.by_kind = {"movie": [], "tv": [], "": cards}
        self.by_genre = defaultdict(list)
        for card in cards:
            kind = card["kind"]
            self.by_kind[kind].append(card)
            for genre in card.get("genres", ()):
                self.by_genre[kind, genre].append(card)
                self.by_genre["", genre].append(card)

    @cached_property
    def titles(self):
        entries, offsets, text, size = [], [], [], 0
        for card in self.cards:
            variants = [card["title"], *card["aliases"]]
            if card.get("imdb_id"):
                variants.extend([card.get("original_title", ""), card["imdb_id"], card["id"]])
            names = tuple(dict.fromkeys(_normal(value) for value in variants if value))
            haystack = "\0".join(names).encode()
            entries.append(names)
            offsets.append(size)
            text.append(haystack)
            size += len(haystack) + 1
        offsets.append(size)
        return b"\0".join(text), offsets, entries

    def matches(self, term, kind, ids):
        text, offsets, entries = self.titles
        needle = term.encode()
        start = 0
        # Search the contiguous names once. Separators cannot appear in a normalized query.
        while (hit := text.find(needle, start)) >= 0:
            position = bisect_right(offsets, hit) - 1
            start = offsets[position + 1]
            card = self.cards[position]
            if kind and card["kind"] != kind or ids is not None and card["id"] not in ids:
                continue
            names = entries[position]
            rank = 0 if term in names else 1 if any(name.startswith(term) for name in names) else 2
            yield rank, position, card

    @cached_property
    def exact_imdb_names(self):
        entries = {}
        for card in self.cards:
            original = card.get("original_title", "")
            if _LATIN.search(original):
                for value in (card["title"], original, *card["aliases"]):
                    name = _normal(value)
                    if name:
                        entries.setdefault((name, ""), card)
                        entries.setdefault((name, card["kind"]), card)
        return entries


_EMPTY_SHELF = _Shelf([])


def _text(value, length):
    return value.strip()[:length] if isinstance(value, str) and not re.search(r"[\x00-\x1f\x7f]", value) else ""


def _official(url):
    if not isinstance(url, str) or len(url) > 2500 or re.search(r"[\s\\\x00-\x1f]", url):
        raise ValueError("无效的片单来源地址")
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.hostname != parts.netloc or parts.fragment:
        raise ValueError("无效的片单来源地址")
    return parts


def _source(board, url):
    parts = _official(url)
    if board == "netflix":
        return (parts.hostname == "www.netflix.com" and not parts.query and
                re.fullmatch(r"/(?:sg-zh|hk|tw)/browse/genre/[0-9]+", parts.path))
    if board == "china":
        params = parse_qs(parts.query)
        return parts.hostname == "www.iq.com" and parts.path == "/wiki/zh_cn/ranking" and (
            params == {"channel": ["2"], "sort": ["4"], "area": ["6511681539546833"]})
    if board == "douban":
        return url == DOUBAN_SOURCE
    if board == "china-douban":
        return url == DOUBAN_CHINESE_SOURCE
    if board == "tvmaze":
        return url == "https://www.tvmaze.com/api"
    if board == "apple-movies":
        return url == APPLE_SOURCE
    return board == "imdb" and url in IMDB_DATASETS


def _art(board, item, identifier):
    url = item.get("poster")
    if not url:
        return ""
    try:
        parts = _official(url)
    except ValueError:
        return ""
    if board == "netflix" and parts.hostname.endswith(NETFLIX_CDNS):
        # Netflix's public CDN uses a short artwork revision. No other query parameters are needed.
        if not parts.query or re.fullmatch(r"r=[a-fA-F0-9]{1,12}", parts.query):
            return url
    if board == "china" and re.fullmatch(r"pic\d+\.iqiyipic\.com", parts.hostname) and not parts.query:
        return url
    if (board in DOUBAN_BOARDS and not parts.query and re.fullmatch(r"img[0-9]+\.doubanio\.com", parts.hostname)
            and re.fullmatch(r"/view/photo/[sm]_ratio_poster/public/[pP][0-9]+\.(?:jpg|png|webp)", parts.path)):
        return url
    if (board == "imdb" and parts.hostname == "images.metahub.space" and not parts.query and
            parts.path == f"/poster/small/{identifier}/img"):
        return url
    credit = item.get("poster_page")
    if (board == "tvmaze" and parts.hostname == "static.tvmaze.com" and not parts.query
            and TVMAZE_ART.fullmatch(parts.path)):
        return url
    if (board == "apple-movies" and APPLE_ART_HOST.fullmatch(parts.hostname) and not parts.query
            and re.fullmatch(r"/image/thumb/[a-zA-Z0-9_./%~-]+/115x170bb\.png", parts.path)):
        return url
    if (board == "imdb" and item.get("type") == "tv" and parts.hostname == "static.tvmaze.com" and not parts.query and
            re.fullmatch(r"/uploads/images/medium_portrait/[0-9]+/[0-9]+\.jpg", parts.path) and
            item.get("poster_source") == "TVmaze" and isinstance(credit, str) and len(credit) <= 400 and
            TVMAZE_CREDIT.fullmatch(credit)):
        return url
    return ""


def _card(board, item, kind, groups):
    if not isinstance(item, dict) or item.get("type") != kind:
        return None
    title = _text(item.get("title"), 300)
    local_id = item.get("id")
    if not title or not isinstance(local_id, str):
        return None
    if board == "imdb" and not IMDB_ID.fullmatch(local_id):
        return None
    if board != "imdb" and not re.fullmatch(r"[1-9][0-9]{0,17}", local_id):
        return None
    url = item.get("url")
    try:
        parts = _official(url)
    except ValueError:
        return None
    if parts.query:
        return None
    if board == "netflix":
        match = re.fullmatch(r"/(?:(?:[a-z]{2}(?:-[a-z]{2})?)/)?title/([0-9]+)/?", parts.path)
        if parts.hostname != "www.netflix.com" or not match or match[1] != local_id:
            return None
        key = "netflix:" + local_id
    elif board == "china":
        match = re.fullmatch(r"/wiki/zh_cn/album/([a-z0-9]+)", parts.path)
        if parts.hostname != "www.iq.com" or not match:
            return None
        album_id = str(int(hashlib.sha256(match[1].encode("ascii")).hexdigest()[:13], 16))
        if album_id != local_id:
            return None
        key = "iqiyi:" + album_id
    elif board in DOUBAN_BOARDS:
        if (board == "douban" and kind != "movie" or parts.hostname != "movie.douban.com"
                or parts.path.rstrip("/") != "/subject/" + local_id):
            return None
        key = "douban:" + local_id
        url = f"https://movie.douban.com/subject/{local_id}/"
    elif board == "tvmaze":
        if kind != "tv" or parts.hostname != "www.tvmaze.com" or not re.fullmatch(
                rf"/shows/{local_id}/[a-z0-9-]+/?", parts.path):
            return None
        key = "tvmaze:" + local_id
    elif board == "apple-movies":
        if kind != "movie" or parts.hostname != "itunes.apple.com" or not re.fullmatch(
                rf"/us/movie/[a-zA-Z0-9%_-]+/id{local_id}/?", parts.path):
            return None
        key = "apple-movies:" + local_id
    else:
        if parts.hostname != "www.imdb.com" or parts.path.rstrip("/") != "/title/" + local_id:
            return None
        key = "imdb:" + local_id
        url = "https://www.imdb.com/title/" + local_id + "/"
    year = _text(item.get("year"), 4)
    aliases = item.get("aliases") if isinstance(item.get("aliases"), list) else []
    result = {"id": key, "board": board, "kind": kind, "title": title, "page_url": url,
              "poster": _art(board, item, local_id), "year": year if re.fullmatch(r"[12]\d{3}", year) else "",
              "aliases": list(dict.fromkeys(a for a in (_text(a, 300) for a in aliases[:16]) if a and a != title))}
    if board in DOUBAN_BOARDS:
        rank, rating = item.get("rank"), item.get("rating")
        if type(rank) is int and 1 <= rank <= 12000:
            result["rank"] = rank
        if type(rating) in (int, float) and 1 <= rating <= 10:
            result.update(rating=rating, rating_source="豆瓣")
    if board == "imdb":
        result["imdb_id"] = local_id
        original = _text(item.get("original_title"), 300)
        if original:
            result["original_title"] = original
        rank, rating, votes = item.get("rank"), item.get("rating"), item.get("votes")
        if type(rank) is int and 1 <= rank <= 12000:
            result["rank"] = rank
        if type(rating) in (float, int) and 1 <= rating <= 10:
            result.update(rating=rating, rating_source="IMDb")
        if type(votes) is int and votes > 0:
            result["votes"] = votes
        if result["poster"].startswith("https://static.tvmaze.com/"):
            result.update(poster_source="TVmaze", poster_page=item["poster_page"])
    if board == "tvmaze":
        imdb_id = item.get("imdb_id")
        if isinstance(imdb_id, str) and IMDB_ID.fullmatch(imdb_id):
            result["imdb_id"] = imdb_id
        if result["poster"]:
            result.update(poster_source="TVmaze", poster_page=url)
    if board == "apple-movies":
        rank = item.get("rank")
        if type(rank) is int and 1 <= rank <= 100:
            result["rank"] = rank
    if board == "netflix":
        result["archived"] = item.get("archived") is True
        result["recent"] = item.get("recent") is True
        memberships = item.get("collections", [])
        if isinstance(memberships, list):
            result["collections"] = [groups[g] for g in memberships[:12] if isinstance(g, str) and g in groups]
        if result["archived"]:
            result["last_listed"] = _text(item.get("last_listed"), 10)
    _add_metadata(result, {**item, "rating_source": "TVmaze"} if board == "tvmaze" else item)
    if board == "netflix" and "动漫" in result.get("collections", ()):
        _add_metadata(result, {"genres": ["动画"]})
    return result


def _interleave(series):
    for group in zip_longest(*series):
        yield from (item for item in group if item is not None)


@lru_cache(maxsize=4)
def _metadata(path, stamp):
    del stamp
    try:
        with path.open("rb") as stream:
            content = stream.read(MAX_FILE + 1)
        if len(content) <= MAX_FILE:
            result = json.loads(content)
            if isinstance(result, dict):
                return result
    except (OSError, ValueError):
        pass
    return {}


def _metadata_key(roots):
    for root in reversed(roots):
        path = root / "metadata.json"
        try:
            info = path.lstat()
            if stat.S_ISREG(info.st_mode) and info.st_size <= MAX_FILE:
                return path, (info.st_ino, info.st_mtime_ns, info.st_size)
        except OSError:
            continue
    return None


@lru_cache(maxsize=32)
def _snapshot(board, path, stamp, metadata_key):
    del stamp  # Used as the cache key. The upstream writer atomically replaces a complete snapshot.
    if path.stat().st_size > MAX_FILE:
        raise ValueError("片单超出大小限制")
    with path.open("rb") as stream:
        content = stream.read(MAX_FILE + 1)
    if len(content) > MAX_FILE:
        raise ValueError("片单超出大小限制")
    data = json.loads(content)
    if not isinstance(data, dict) or not _source(board, data.get("source_url")):
        raise ValueError("片单来源与预期不一致")
    as_of = data.get("as_of")
    if not isinstance(as_of, str) or date.fromisoformat(as_of).isoformat() != as_of:
        raise ValueError("片单日期有误")
    groups = {str(g["id"]): _text(g["label"], 60) for g in data.get("collections", [])
              if isinstance(g, dict) and "id" in g and "label" in g}
    entries, seen, counts = [], set(), {"movie": 0, "tv": 0}
    metadata = _metadata(*metadata_key) if metadata_key else {}
    for group, kind in (("movies", "movie"), ("series", "tv")):
        rows = data.get(group)
        if (board, kind) in (("douban", "tv"), ("tvmaze", "movie"), ("apple-movies", "tv")) and rows == []:
            continue
        if not isinstance(rows, list) or not 1 <= len(rows) <= 12000:
            raise ValueError("片单缺少电影或剧集")
        cards = []
        invalid = 0
        for item in rows:
            card = _card(board, item, kind, groups)
            if card is None:
                invalid += 1
            elif card["id"] not in seen:
                seen.add(card["id"])
                _add_metadata(card, metadata.get(card["id"]))
                cards.append(card)
        if invalid:
            LOG.warning("catalog_rows_skipped board=%s snapshot=%s kind=%s invalid=%d total=%d",
                        board, path.name, kind, invalid, len(rows))
        if not cards:
            raise ValueError("片单缺少有效作品")
        if board == "imdb" and all("rank" in card for card in cards):
            cards.sort(key=lambda card: card["rank"])
        entries.append(cards)
        counts[kind] = len(cards)
    ordered = sorted(_interleave(entries), key=lambda row: bool(row.get("archived")))
    public_board = "china" if board == "china-douban" else board
    meta = {"id": public_board, "title": BOARDS[public_board][0], "source": _text(data.get("source"), 100),
            "source_url": data["source_url"], "as_of": as_of, "counts": counts, "total": len(ordered)}
    if board == "imdb":
        meta["attribution"] = "Information courtesy of IMDb (https://www.imdb.com). Used with permission."
        meta["poster_source"] = "Cinemeta、TVmaze" if any(r.get("poster_source") == "TVmaze" for r in ordered) else "Cinemeta"
        meta["methodology"] = _text(data.get("methodology"), 300)
    if board == "tvmaze":
        meta.update(attribution="剧集资料与海报由 TVmaze 提供（CC BY-SA 4.0）。",
                    license_url="https://creativecommons.org/licenses/by-sa/4.0/")
    if board == "apple-movies":
        meta["attribution"] = "Apple iTunes Store 美国区电影榜。"
    return meta, _Shelf(ordered)


def _snapshot_key(board, filename, roots, metadata_key=...):
    choices = []
    if metadata_key is ...:
        metadata_key = _metadata_key(roots)
    for priority, root in enumerate(roots):
        path = root / filename
        try:
            info = path.lstat()
            if stat.S_ISREG(info.st_mode):
                key = (board, path, (info.st_ino, info.st_mtime_ns, info.st_size), metadata_key)
                value = _snapshot(*key)
                choices.append((value[0]["as_of"], priority, key))
        except (OSError, ValueError, TypeError, KeyError, OverflowError):
            continue
    return max(choices, key=lambda x: x[:2])[2] if choices else None


def _named_work(card):
    name = _normal(card["title"])
    return (card["kind"], name, card["year"]) if name and card["year"] else None


def _empty_meta(board):
    return dict(id=board, title=BOARDS[board][0], source="", source_url="", as_of="",
                total=0, counts={"movie": 0, "tv": 0}, awaiting_snapshot=True)


@lru_cache(maxsize=4)
def _chinese_library(recent_key, extra_keys):
    meta, recent_shelf = _snapshot(*recent_key) if recent_key else (_empty_meta("china"), _EMPTY_SHELF)
    if not extra_keys:
        return meta, recent_shelf
    recent = [dict(card) for card in recent_shelf.cards]
    ids = {card["id"]: card for card in recent}
    named = {work: card for card in recent if (work := _named_work(card))}
    shelves, sources = [recent], ["爱奇艺"] if recent_key else []
    as_of = meta["as_of"]
    credit = ""
    for label, key in extra_keys:
        source, shelf = _snapshot(*key)
        previous_names = named.copy() if label == "IMDb" else {}
        unique = []
        for card in shelf.cards:
            work = _named_work(card)
            duplicate = ids.get(card["id"]) or named.get(work)
            if duplicate is None:
                aliases = {related["id"]: related for alias in card["aliases"]
                           if (related := previous_names.get((card["kind"], _normal(alias), card["year"])))}
                if len(aliases) == 1:
                    duplicate = next(iter(aliases.values()))
                elif aliases:
                    continue
            if duplicate is not None:
                _add_metadata(duplicate, card)
                continue
            preferred = {**card, "board": "china"}
            ids[card["id"]] = preferred
            if work:
                named[work] = preferred
            unique.append(preferred)
        if shelf.cards:
            if label not in sources:
                sources.append(label)
            as_of = max(as_of, source["as_of"])
            shelves.append(unique)
            credit = source.get("attribution") or credit
    entries = list(_interleave(shelves))
    movies = sum(card["kind"] == "movie" for card in entries)
    return {**meta, "source": "华语片库 · " + "、".join(sources), "as_of": as_of,
            "total": len(entries), "counts": {"movie": movies, "tv": len(entries) - movies},
            "attribution": credit, "awaiting_snapshot": False}, _Shelf(entries)


def _today():
    return datetime.now(timezone(timedelta(hours=8))).date()


@lru_cache(maxsize=6)
def _recent_releases(shelves, today):
    year, month = divmod(today.year * 12 + today.month - 3, 12)
    month += 1
    oldest = date(year, month, min(today.day, monthrange(year, month)[1])).isoformat()
    newest = today.isoformat()
    candidates = (card for shelf in shelves for card in shelf.cards
                  if oldest <= card.get("release_date", "") <= newest)
    ordered = sorted(candidates, key=lambda card: card["release_date"], reverse=True)
    cards = list(_unique_works(ordered))
    movies = sum(card["kind"] == "movie" for card in cards)
    return ({"id": "new-releases", "title": BOARDS["new-releases"][0],
             "source": "最近两个月上映／首播", "source_url": "", "as_of": newest, "total": len(cards),
             "awaiting_snapshot": not any(shelf.cards for shelf in shelves),
             "date_start": oldest, "date_end": newest, "counts": {"movie": movies, "tv": len(cards) - movies}},
            _Shelf(cards))


def _catalog_files():
    roots = []
    for root in (BUNDLED, LIVE, IMDB_UPDATED):
        try:
            if root.is_dir():
                roots.append(root)
        except OSError:
            continue
    return roots, _metadata_key(roots)


def _load(board, files=None):
    board = public_board(board)
    if board not in BOARDS:
        raise ValueError("未找到此片单。")
    if board == "new-releases":
        return _recent_releases(tuple(shelf for _, shelf in _work_shelves(files)), _today())
    roots, metadata_key = files or _catalog_files()
    key = _snapshot_key(board, BOARDS[board][1], roots, metadata_key)
    if board != "china":
        return _snapshot(*key) if key else (_empty_meta(board), _EMPTY_SHELF)
    extra_keys = tuple((label, extra) for schema, filename, label in CHINA_ADDITIONS
                       if (extra := _snapshot_key(schema, filename, roots, metadata_key)))
    return _chinese_library(key, extra_keys)


def _copy(card):
    return {k: list(v) if isinstance(v, list) else v for k, v in card.items()}


def _copy_meta(meta):
    return dict(meta, counts=dict(meta["counts"]))


def board_info(board):
    meta, _ = _load(board)
    return _copy_meta(meta)


def boards():
    charts = list(_work_shelves())
    charts.append(_recent_releases(tuple(shelf for _, shelf in charts), _today()))
    return [_copy_meta(meta) for meta, _ in charts]


def _work_shelves(files=None):
    files = files or _catalog_files()
    for board in WORK_BOARDS:
        yield _load(board, files)


def _search_catalog(files=None):
    key = _snapshot_key("imdb", "imdb_search.json", *(files or _catalog_files()))
    return _snapshot(*key)[1] if key else _EMPTY_SHELF


def search_identity(query, kind=""):
    term = _normal(query)
    if term:
        card = _search_catalog().exact_imdb_names.get((term, kind or ""))
        if card is not None:
            return _copy(card)
    return None


def iter_items():
    """Read unique catalog identities without materializing or copying the catalog."""
    seen = set()
    for row in _interleave([shelf.cards for _, shelf in _work_shelves()]):
        if row["id"] not in seen:
            seen.add(row["id"])
            yield row


def all_items():
    return [_copy(row) for row in iter_items()]


def find(identifier):
    if not isinstance(identifier, str):
        return None
    prefix = identifier.partition(":")[0]
    board = {"netflix": "netflix", "iqiyi": "china", "imdb": "imdb", "douban": "douban",
             "tvmaze": "tvmaze", "apple-movies": "apple-movies"}.get(prefix)
    boards = (board, "china") if board in {"imdb", "douban"} else (board,) if board else ()
    for source in boards:
        card = _load(source)[1].by_id.get(identifier)
        if card is not None:
            return _copy(card)
    if prefix == "imdb" and IMDB_ID.fullmatch(identifier.partition(":")[2]):
        card = _search_catalog().by_id.get(identifier)
        if card is not None:
            return _copy(card)
    return None


def _unique_works(entries):
    seen = set()
    for card in entries:
        identifier, title_year = card["id"], _named_work(card)
        imdb_id = card.get("imdb_id")
        if identifier in seen or title_year in seen or imdb_id in seen:
            continue
        seen.add(identifier)
        if title_year:
            seen.add(title_year)
        if imdb_id:
            seen.add(imdb_id)
        yield card


def _matching_works(shelves, search_shelf, term, kind, ids):
    ranked = [[], [], []]
    for index, shelf in enumerate((*shelves, search_shelf)):
        if shelf is _EMPTY_SHELF:
            continue
        for rank, position, card in shelf.matches(term, kind, ids):
            # Keep interleaved chart order within each rank before trailing search-only results.
            order = (index == len(shelves), position, index)
            ranked[rank].append((order, card))
    return (card for bucket in ranked for _, card in sorted(bucket, key=itemgetter(0)))


@lru_cache(maxsize=32)
def _combined_works(shelves, kind):
    return tuple(_unique_works(card for card in _interleave([shelf.cards for shelf in shelves])
                               if not kind or card["kind"] == kind))


def items(board, query="", page=1, kind="", limit=30, only_ids=None, genre="", sort="default",
          *, include_info=False):
    """Apply catalog filters and ordering across the complete pool before pagination."""
    board = public_board(board)
    if board != "all" and board not in BOARDS:
        raise ValueError("未找到此片单。")
    if kind not in ("", None, "movie", "tv"):
        raise ValueError("请选择电影或电视剧。")
    if (genre and genre not in GENRES) or sort not in SORT_ORDERS:
        raise ValueError("片单排序或题材无效。")
    try:
        page, limit = max(1, int(page)), min(100, max(1, int(limit)))
    except (ValueError, TypeError, OverflowError):
        raise ValueError("页码或每页数量有误。") from None
    if not isinstance(query, str) or len(query) > 300:
        raise ValueError("搜索片名过长。")
    term = _normal(query)
    ids = None if only_ids is None else set(only_ids)
    meta, shelf = _load(board) if include_info and board != "all" else (None, None)
    available = None
    if (query.strip() and not term) or (ids is not None and not ids):
        selected = ()
    elif board != "all":
        if shelf is None:
            _, shelf = _load(board)
        if term:
            selected = list(_matching_works((shelf,), _EMPTY_SHELF, term, kind, ids))
        elif ids is None:
            kind = kind or ""
            available = {label for label in GENRES if (kind, label) in shelf.by_genre}
            selected = shelf.by_genre.get((kind, genre), ()) if genre else shelf.by_kind[kind]
        else:
            selected = [row for row in shelf.by_kind[kind or ""] if row["id"] in ids]
    else:
        files = _catalog_files()
        shelves = tuple(shelf for _, shelf in _work_shelves(files))
        if term:
            matches = _matching_works(shelves, _search_catalog(files), term, kind, ids)
            selected = list(_unique_works(matches))
        elif ids is None:
            selected = _combined_works(shelves, kind)
        else:
            rows = _interleave([shelf.cards for shelf in shelves])
            selected = list(_unique_works(row for row in rows if row["id"] in ids and
                                          (not kind or row["kind"] == kind)))
    if available is None:
        available = {label for row in selected for label in row.get("genres", ())}
        if genre:
            selected = [row for row in selected if genre in row.get("genres", ())]
    if sort == "date":
        selected = sorted(selected, key=lambda row: row.get("release_date") or row["year"], reverse=True)
    elif sort == "rating":
        selected = sorted(selected, key=lambda row: row.get("rating", 0), reverse=True)
    start = (page - 1) * limit
    result = {"board": board, "items": [_copy(r) for r in selected[start:start + limit]], "page": page,
              "limit": limit, "total": len(selected), "pages": (len(selected) + limit - 1) // limit,
              "genres": [label for label in GENRES if label in available]}
    if include_info:
        result["info"] = _copy_meta(meta) if meta is not None else None
    return result
