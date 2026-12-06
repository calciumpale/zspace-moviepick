"""Search Cinemata's public MediaCMS API for complete, explicitly downloadable releases."""
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from html import unescape
from http.client import HTTPException
import json
import re
import threading
import time
import unicodedata
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, unquote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

ORIGIN = "https://cinemata.org"
TOKEN = re.compile(r"[A-Za-z0-9_-]{6,20}")
BUILT_IN = {"X7lNugWXq"}  # The homepage already includes this title under its original public: ID.
UA = "DirectPick/1.0 (personal NAS public film library)"
_QUERY = {"香港": "Hong Kong", "台湾": "Taiwan", "台灣": "Taiwan", "中国": "China", "中國": "China",
          "菲律宾": "Philippines", "菲律賓": "Philippines", "印度": "India", "动画": "animation",
          "動畫": "animation", "纪录片": "documentary", "紀錄片": "documentary", "短片": "short film"}
_OMIT = re.compile(r"\b(?:trailers?|teasers?|excerpts?|samples?|clips?|snipp?ets?|promos?|showreels?|sneak peek|behind the scenes)\b|预告|預告|片花|片段|花絮", re.I)
_EPISODE = re.compile(r"\b(?:episode\s+\d+|ep\.?\s*\d+|S\d+E\d+)\b|第\s*[\d一二三四五六七八九十]+\s*集", re.I)
_FILM_CATEGORIES = {"Animation", "Documentary", "Experimental", "Fiction", "Hybrid"}
_LOCK = threading.Lock()
_SEARCHES, _DETAILS, _FILES = OrderedDict(), OrderedDict(), OrderedDict()
_CAP = 256


class SourceError(ValueError):
    pass


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _json(path):
    req = Request(ORIGIN + "/api/v1/" + path, headers={"User-Agent": UA, "Accept": "application/json"})
    try:
        with build_opener(_NoRedirect()).open(req, timeout=3.5) as response:
            if response.status != 200 or response.headers.get_content_type() != "application/json":
                raise SourceError("Cinemata 目前未提供可读取的片目。")
            data = response.read(1_200_001)
            if len(data) > 1_200_000:
                raise SourceError("Cinemata 片目响应过大。")
            value = json.loads(data)
            if not isinstance(value, dict):
                raise SourceError("Cinemata 片目资料暂时不可用。")
            return value
    except HTTPError as exc:
        exc.close()
        if exc.code in (404, 410) and path.startswith("media/"):
            return {}
        raise SourceError("Cinemata 片库暂时无法连接。") from None
    except (OSError, URLError, HTTPException, UnicodeError, json.JSONDecodeError):
        raise SourceError("Cinemata 片库暂时无法连接。") from None


def _cached(cache, key):
    with _LOCK:
        entry = cache.get(key)
        if entry and entry[0] > time.monotonic():
            cache.move_to_end(key)
            return entry[1]
        cache.pop(key, None)
        return None


def _store(cache, key, value, ttl):
    with _LOCK:
        cache[key] = time.monotonic() + ttl, value
        cache.move_to_end(key)
        while len(cache) > _CAP:
            cache.popitem(last=False)


def _plain(text, cap):
    if not isinstance(text, str):
        return ""
    return " ".join(unescape(re.sub(r"<[^>]*>", " ", text[:12000])).split())[:cap]


def _license(value):
    if not isinstance(value, dict):
        return None
    url = value.get("url")
    if not isinstance(url, str):
        return None
    match = re.fullmatch(r"https?://creativecommons\.org/(licenses/(by(?:-sa|-nd|-nc(?:-sa|-nd)?)?)/(1\.0|2\.0|2\.5|3\.0|4\.0)|publicdomain/(zero|mark)/1\.0)/?", url)
    if not match:
        return None
    label = "CC " + match[2].upper() + " " + match[3] if match[2] else (
        "CC0 1.0" if match[4] == "zero" else "Public Domain Mark 1.0")
    return label, "https://creativecommons.org/" + match[1] + "/"


def _asset(raw):
    if not isinstance(raw, str) or len(raw) > 2500 or re.search(r"[\x00-\x20\x7f\\#]", raw):
        return None
    if raw.startswith("/") and not raw.startswith("//"):
        raw = ORIGIN + raw
    try:
        parts = urlsplit(raw)
    except ValueError:
        return None
    if parts.scheme != "https" or parts.netloc != "cinemata.org" or (
            parts.query and not re.fullmatch(r"v=[0-9]{1,19}", parts.query)):
        return None
    if re.search(r"%(?:2f|5c|25)|%(?![0-9a-f]{2})", parts.path, re.I):
        return None
    path = unquote(parts.path)
    if any(s in ("", ".", "..") for s in path.split("/")[1:]) or re.search(r"[\\\x00-\x1f\x7f]", path):
        return None
    return raw, path


def _picture(detail):
    for key in ("thumbnail_url", "poster_url"):
        asset = _asset(detail.get(key))
        if asset and re.fullmatch(r"/media/original/(?:thumbnails|posters)/.+\.(?:jpg|jpeg|png|webp)", asset[1], re.I):
            return asset[0]
    return ""


def _encoding(detail):
    # MediaCMS's successful encoded paths contain the job-specific encoding directory, owner and
    # media UID prefix. Older imported encodings shorten the filename to fit a storage limit.
    owner, uid = detail.get("user"), detail.get("uid")
    if not isinstance(owner, str) or not isinstance(uid, str) or not re.fullmatch(
            r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", uid, re.I):
        return None
    encodings = detail.get("encodings_info")
    if not isinstance(encodings, dict):
        return None
    sizes = sorted((int(h) for h in encodings if isinstance(h, str) and re.fullmatch(r"[1-9][0-9]{1,3}", h)),
                   reverse=True)
    for height in sizes:
        by_codec = encodings[str(height)]
        item = by_codec.get("h264") if isinstance(by_codec, dict) else None
        if not isinstance(item, dict) or item.get("status") != "success":
            continue
        asset = _asset(item.get("url"))
        if not asset:
            continue
        match = re.fullmatch(r"/media/encoded/[0-9]+/([^/]+)/([^/]+\.mp4)", asset[1], re.I)
        if match and match[1] == owner and match[2].lower().startswith(uid.replace("-", "").lower()[:12]):
            return asset[0], height
    return None


def _record(token, detail):
    url = ORIGIN + "/view?m=" + token
    if (detail.get("url") != url or detail.get("state") != "public" or detail.get("media_type") != "video" or
            detail.get("is_reviewed") is not True or detail.get("allow_download") is not True or
            detail.get("is_encrypted") is not False):
        return None
    title = _plain(detail.get("title"), 280)
    duration, license_info = detail.get("duration"), _license(detail.get("license_info"))
    if not title or _OMIT.search(title) or type(duration) not in (float, int) or not 0 < duration < 24*3600 or not license_info:
        return None
    description = _plain(detail.get("summary") or detail.get("description"), 400)
    if re.match(r"^(?:(?:this is|watch) (?:an? |the )?)?(?:official )?(?:trailer|teaser|excerpt|clip)\b", description, re.I):
        return None
    encoded = _encoding(detail)
    if not encoded:
        return None
    year = detail.get("year_produced")
    year = int(year) if re.fullmatch(r"(?:18|19|20)\d{2}", str(year)) else None
    categories = detail.get("categories_info")
    genres = [_plain(c.get("title"), 45) for c in categories if isinstance(c, dict)] if isinstance(categories, list) else []
    if "Trailers" in genres:
        return None
    kind = ""
    if _FILM_CATEGORIES.intersection(genres):
        kind = "tv" if _EPISODE.search(title) else "movie"
    card = {"id": "cinemata:" + token, "title": title, "kind": kind, "year": year, "duration": round(duration),
            "source": "Cinemata", "page_url": url, "thumb": _picture(detail), "description": description,
            "genres": list(dict.fromkeys(filter(None, genres)))[:6], "creator": _plain(detail.get("author_name"), 160),
            "license": license_info[0], "license_url": license_info[1], "quality": str(encoded[1]) + "p"}
    return card, {"url": encoded[0], "name": title + (f" ({year})" if year else "") + ".mp4", "size": None}


def _detail(token, fresh=False):
    if not fresh:
        hit = _cached(_DETAILS, token)
        if hit is not None:
            return hit or None
    record = _record(token, _json("media/" + token))
    _store(_DETAILS, token, record or (), 300)
    return record


def search(query=""):
    if not isinstance(query, str) or len(query) > 180 or re.search(r"[\x00-\x1f\x7f]", query):
        raise SourceError("请输入有效的片名。")
    term = unicodedata.normalize("NFKC", query).strip()
    if not term or not any(ch.isalnum() for ch in term):
        return []
    term = _QUERY.get(term, term)
    cachekey = term.casefold()
    cached = _cached(_SEARCHES, cachekey)
    if cached is not None:
        return deepcopy(cached)
    hits = _json("search?" + urlencode({"q": term})).get("results")
    if not isinstance(hits, list):
        raise SourceError("Cinemata 暂时没有返回公开搜索结果。")
    videos = [hit for hit in hits if isinstance(hit, dict) and hit.get("media_type") == "video" and
              isinstance(hit.get("friendly_token"), str) and TOKEN.fullmatch(hit["friendly_token"]) and
              not _OMIT.search(_plain(hit.get("title"), 280)) and hit.get("friendly_token") not in BUILT_IN]
    exact = [hit for hit in videos if _plain(hit.get("title"), 280).casefold() == cachekey]
    # The public search also matches individual words in descriptions. A full title takes precedence;
    # region/genre queries still show multiple works even if a film's title happens to be that region.
    if exact and cachekey not in {word.casefold() for word in _QUERY.values()}:
        videos = exact
    tokens = []
    for hit in videos:
        token = hit.get("friendly_token")
        if token not in tokens:
            tokens.append(token)
        if len(tokens) == 10:
            break
    cards, failures = [], 0
    if tokens:
        with ThreadPoolExecutor(max_workers=4, thread_name_prefix="cinemata") as pool:
            submitted = [pool.submit(_detail, token) for token in tokens]
            for future in submitted:
                try:
                    record = future.result()
                except SourceError:
                    failures += 1
                    continue
                if record:
                    cards.append(record[0])
        if failures == len(tokens):
            raise SourceError("Cinemata 暂时无法核对影片的公开下载许可。")
    if not failures:
        _store(_SEARCHES, cachekey, cards, 300)
    return deepcopy(cards)


def _token(identifier):
    if isinstance(identifier, str) and identifier.startswith("cinemata:"):
        value = identifier.partition(":")[2]
        if TOKEN.fullmatch(value) and value not in BUILT_IN:
            return value
    return None


def resolve(id, kind=None):
    token = _token(id)
    if not token:
        raise SourceError("无效的 Cinemata 作品编号。")
    record = _detail(token, fresh=True)
    if not record:
        with _LOCK:
            _FILES.pop(token, None)
        raise SourceError("这部影片目前没有可确认的公开下载授权和完整文件。")
    card, file = record
    _store(_FILES, token, file["url"], 3600)
    return {**deepcopy(card), **file, "filename": file["name"], "files": [file.copy()]}


def allowed_url(url, id, kind=None):
    token, asset = _token(id), _asset(url)
    if not token or not asset or not asset[1].startswith("/media/encoded/"):
        return False
    selected = _cached(_FILES, token)
    if selected is None:
        # A long-running queue may outlive the manifest cache. Recheck the same work at its fixed API.
        try:
            selected = resolve(id, kind)["url"]
        except SourceError:
            return False
    return url == selected
