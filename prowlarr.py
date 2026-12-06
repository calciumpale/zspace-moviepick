"""Search selected public Prowlarr indexers for compatible native magnet jobs."""

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import re
import time
from urllib.parse import parse_qs, urljoin, urlsplit

import requests

from magnet import _bilingual_match, _clean, _identity, _letter_script, _name, _release_prefix, _uri
from transfers import DownloadError


_MAX_INDEXERS = 8
_MAX_RESPONSE = 1024 * 1024
_RESULT_LIMIT = 24
_PROXY_LIMIT = 2
_CATEGORIES = {"movie": 2000, "tv": 5000}
_OTHER_ONLY = {"BT目录", "FileMood", "TorrentKitty"}
_PLACEHOLDER_SEEDERS = {"BT目录", "Magnet Cat", "TorrentKitty"}
_LATIN_QUERY = {"1337x", "Knaben", "YTS"}
_REDIRECTS = {301, 302, 303, 307, 308}
_COMPACT_SEASON = re.compile(r"(?P<base>.+?)第\s*[零〇一二两三四五六七八九十0-9]{1,4}\s*季"
                             r"(?:\s*(?:第\s*)?\d{1,3}\s*集?)?")
_CONFIG_ERROR = "Prowlarr 片源配置尚未准备好。"
_SEARCH_ERROR = "暂时无法读取 Prowlarr 磁力搜索。"


def _integer(value, upper):
    return value if type(value) is int and 0 <= value <= upper else None


def _imdb(value):
    match = re.fullmatch(r"(?:tt)?([0-9]{1,10})", str(value or ""))
    return int(match[1]) if match else 0


def _hash(value):
    if not isinstance(value, str) or not re.fullmatch(r"(?:[a-f0-9]{40}|[a-z2-7]{32})", value, re.I):
        return ""
    parsed = _uri("magnet:?xt=urn:btih:" + value)
    return parsed[0] if parsed else ""


def _release(row, indexer, names, expected_kind, expected_year, expected_imdb, reported_seeders):
    if not isinstance(row, dict) or _integer(row.get("indexerId"), 2**31 - 1) != indexer:
        return None
    protocol = row.get("protocol")
    if not ((isinstance(protocol, str) and protocol.lower() == "torrent") or _integer(protocol, 2) == 2):
        return None
    title = _clean(row.get("title"))
    name, year, episode = _identity(title)
    if not name:
        return None
    if name not in names and _name(title) not in names:
        prefix = _release_prefix(title)
        compact = _COMPACT_SEASON.fullmatch(prefix)
        if compact and _name(compact["base"]) in names and _letter_script(compact["base"], "CJK"):
            episode = True
        elif not _bilingual_match(prefix, names):
            return None
    identity = _imdb(row.get("imdbId"))
    if expected_imdb and identity and identity != expected_imdb:
        return None
    if expected_year and year != expected_year and (year or not identity or identity != expected_imdb):
        return None
    categories = row.get("categories")
    if not isinstance(categories, list):
        categories = []
    groups = {value // 1000 * 1000 for category in categories[:60]
              if (value := _integer(category.get("id") if isinstance(category, dict) else category, 99999)) is not None}
    if groups - {8000} and not groups.intersection(_CATEGORIES.values()):
        return None
    media = groups.intersection(_CATEGORIES.values())
    if episode and media == {2000}:
        return None
    found_kind = "tv" if episode or media == {5000} else "movie" if media == {2000} else ""
    if expected_kind and found_kind and found_kind != expected_kind:
        return None
    if expected_kind == "tv" and found_kind != "tv":
        return None
    links = (row.get("magnetUrl"), row.get("downloadUrl"))
    hashes = {parsed[0] for link in links if (parsed := _uri(link))}
    if explicit := _hash(row.get("infoHash")):
        hashes.add(explicit)
    if len(hashes) > 1:
        return None
    if not hashes and any(isinstance(link, str) and link.lower().startswith("magnet:") for link in links):
        return None
    seeders = _integer(row.get("seeders"), 10**7) if reported_seeders else None
    return ({"title": title, "kind": found_kind or expected_kind, "mode": "magnet",
             "year": int(year or expected_year) if year or expected_year else None,
             "size": _integer(row.get("size"), 10**16 - 1) or None, "seeders": seeders,
             "quality": f"{seeders} 个做种（索引）" if seeders is not None else "做种未知"},
            next(iter(hashes), ""), links)


def _rank(card):
    return card["seeders"] if card["seeders"] is not None else -1


def _latin_title(titles):
    for value in titles:
        title = _clean(value, 150)
        if len(_name(title)) >= 2 and _letter_script(title, "LATIN"):
            return title
    return ""


class ProwlarrSources:
    def __init__(self, base_url, provider_file):
        if not isinstance(base_url, str) or len(base_url) > 500 or re.search(r"[\s\\\x00-\x1f\x7f]", base_url):
            raise ValueError(_CONFIG_ERROR)
        try:
            base = urlsplit(base_url)
            if (base.scheme not in {"http", "https"} or not base.hostname or base.username is not None
                    or base.password is not None or base.query or base.fragment or base.port == 0
                    or not re.fullmatch(r"(?:/[A-Za-z0-9._~-]+)*/?", base.path)
                    or any(part in {".", ".."} for part in base.path.split("/"))):
                raise ValueError(_CONFIG_ERROR)
        except (ValueError, UnicodeError):
            raise ValueError(_CONFIG_ERROR) from None
        self.origin = (base.scheme, base.hostname, base.port or (443 if base.scheme == "https" else 80))
        self.authority = f"{base.scheme}://{base.netloc}"
        self.prefix = base.path.rstrip("/")
        self.search_url = self.authority + self.prefix + "/api/v1/search"
        self.provider_file = Path(provider_file)

    def _configuration(self):
        try:
            with self.provider_file.open("rb") as source:
                body = source.read(8193)
            config = json.loads(body) if len(body) <= 8192 else None
        except (OSError, ValueError):
            raise DownloadError(_CONFIG_ERROR) from None
        if not isinstance(config, dict) or set(config) != {"api_key", "indexers"}:
            raise DownloadError(_CONFIG_ERROR)
        key, indexers = config["api_key"], config["indexers"]
        if (not isinstance(key, str) or not re.fullmatch(r"[a-fA-F0-9]{32,128}", key)
                or not isinstance(indexers, dict) or len(indexers) > _MAX_INDEXERS
                or any(not _clean(label, 33) or len(_clean(label, 33)) > 32
                       or not _integer(indexer, 2**31 - 1) for label, indexer in indexers.items())
                or len(set(indexers.values())) != len(indexers)):
            raise DownloadError(_CONFIG_ERROR)
        return key, indexers

    def _proxy(self, value, indexer):
        if not isinstance(value, str) or len(value) > 8192 or re.search(r"[\s\\\x00-\x1f\x7f]", value):
            return None
        try:
            parts = urlsplit(urljoin(self.authority + self.prefix + "/", value))
            origin = (parts.scheme, parts.hostname, parts.port or (443 if parts.scheme == "https" else 80))
            if (origin != self.origin or parts.port == 0 or parts.username is not None or parts.password is not None
                    or parts.fragment or parts.path not in {f"{self.prefix}/{indexer}/download",
                                                            f"{self.prefix}/api/v1/indexer/{indexer}/download"}):
                return None
            params = parse_qs(parts.query, errors="strict", strict_parsing=True, max_num_fields=3)
            if set(params) - {"apikey", "link", "file"} or any(len(values) != 1 for values in params.values()):
                return None
            link = params.get("link", [""])[0]
            filename = params.get("file", [""])[0]
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,4096}", link) or not 1 <= len(filename) <= 600:
                return None
            if any(ord(char) < 32 or ord(char) == 127 for char in filename):
                return None
            return self.authority + parts.path, {"link": link, "file": filename}
        except (ValueError, UnicodeError):
            return None

    def _indexer(self, label, indexer, key, query, names, expected_kind, expected_year, expected_imdb):
        categories = [_CATEGORIES[expected_kind]] if expected_kind else []
        # Generic DHT indexers may publish all results in Other, including video releases.
        if categories and label in _OTHER_ONLY:
            categories.append(8000)
        params = {"query": query, "indexerIds": indexer, "categories": categories, "type": "search", "limit": 60}
        with requests.Session() as session:
            session.trust_env = False
            session.headers["X-Api-Key"] = key
            try:
                deadline = time.monotonic() + 12
                with session.get(self.search_url, params=params, allow_redirects=False, stream=True,
                                 timeout=(2, 7)) as response:
                    if response.status_code != 200:
                        return None
                    body = bytearray()
                    for chunk in response.iter_content(16384):
                        body.extend(chunk)
                        if len(body) > _MAX_RESPONSE or time.monotonic() > deadline:
                            return None
                payload = json.loads(body)
            except (requests.RequestException, OSError, ValueError):
                return None
            if not isinstance(payload, list):
                return None
            reported_seeders = label not in _PLACEHOLDER_SEEDERS
            matched = [item for row in payload[:150] if (item := _release(
                row, indexer, names, expected_kind, expected_year, expected_imdb, reported_seeders))]
            matched.sort(key=lambda item: _rank(item[0]), reverse=True)
            results, probes = [], 0
            for card, identity, links in matched:
                if not identity and probes < _PROXY_LIMIT:
                    proxy = next((target for link in links if (target := self._proxy(link, indexer))), None)
                    if proxy:
                        probes += 1
                        url, params = proxy
                        try:
                            with session.get(url, params=params, allow_redirects=False, stream=True,
                                             timeout=(2, 3)) as response:
                                if response.status_code in _REDIRECTS:
                                    location = _uri(response.headers.get("Location"))
                                    identity = location[0] if location else ""
                        except (requests.RequestException, OSError):
                            continue
                if identity:
                    results.append({**card, "id": "magnet:" + identity, "source": "Prowlarr · " + _clean(label, 32)})
            return results

    def search(self, query, kind=None, work=None):
        query = _clean(query, 150)
        if len(_name(query)) < 2 or kind not in {None, "", "movie", "tv"}:
            return []
        work = work or {}
        query_name, query_year, episode = _identity(query)
        expected_kind = work.get("kind") or kind or ("tv" if episode else "")
        expected_year = str(work.get("year") or query_year)
        expected_imdb = _imdb(work.get("imdb_id"))
        release_titles = (work.get("original_title"), *(work.get("aliases") or ()))
        names = {name for title in (work.get("title"), *release_titles)
                 if (name := _name(title))} or {query_name}
        if (expected_kind not in {"", "movie", "tv"} or not any(names)
                or expected_year and not re.fullmatch(r"(?:18|19|20)\d{2}", expected_year)):
            return []
        key, indexers = self._configuration()
        if not indexers:
            return []
        international_query = _latin_title(release_titles) or query
        knaben_query = international_query
        if expected_year and not _identity(international_query)[1]:
            knaben_query = f"{international_query[:145]} {expected_year}"
        queries = {label: international_query for label in _LATIN_QUERY}
        queries["Knaben"] = knaben_query
        with ThreadPoolExecutor(max_workers=min(4, len(indexers))) as pool:
            requests_by_indexer = [pool.submit(self._indexer, label, indexer, key, queries.get(label, query),
                                               names, expected_kind, expected_year, expected_imdb)
                                   for label, indexer in indexers.items()]
            batches = [future.result() for future in requests_by_indexer]
        if all(batch is None for batch in batches):
            raise DownloadError(_SEARCH_ERROR)
        ordered = sorted((card for batch in batches if batch for card in batch), key=_rank, reverse=True)
        unique = {}
        for card in ordered:
            unique.setdefault(card["id"], card)
        # Always make room for each source's best distinct match.
        best_by_source = {}
        for card in unique.values():
            best_by_source.setdefault(card["source"], card["id"])
        selected = set(best_by_source.values())
        for identity in unique:
            if len(selected) >= _RESULT_LIMIT:
                break
            selected.add(identity)
        return [card for identity, card in unique.items() if identity in selected]
