"""Match catalogue identities to complete files that the NAS can actually read."""
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
import json
import re
import time
import unicodedata

import requests

from transfers import DownloadError, _file_plan, _response


def normalized(value):
    if not isinstance(value, str):
        return ""
    return "".join(char for char in unicodedata.normalize("NFKC", value).casefold() if char.isalnum())


def names(card):
    return {normalized(value) for value in (card.get("title"), card.get("original_title"), *(card.get("aliases") or []))
            if normalized(value)}


def same_work(work, candidate):
    if work.get("kind") != candidate.get("kind") or work.get("kind") not in ("movie", "tv"):
        return False
    imdb = work.get("imdb_id")
    if imdb and candidate.get("imdb_id"):
        return imdb == candidate["imdb_id"]
    tmdb = work.get("tmdb_id")
    if tmdb and candidate.get("tmdb_id"):
        return str(tmdb) == str(candidate["tmdb_id"])
    netflix = re.fullmatch(r"netflix:([0-9]+)", work.get("id") or "")
    if netflix and candidate.get("netflix_id"):
        return netflix[1] == str(candidate["netflix_id"])
    return bool(work.get("year") and str(work["year"]) == str(candidate.get("year")) and names(work) & names(candidate))


def video_header(data):
    return (data.startswith((b"\x1a\x45\xdf\xa3", b"OggS", b"\x00\x00\x01\xba", b"\x30\x26\xb2\x75")) or
            data[:4] == b"RIFF" and data[8:12] == b"AVI " or
            data[4:8] in (b"ftyp", b"moov", b"mdat", b"wide", b"free", b"skip") or
            len(data) >= 193 and (data[0] == data[188] == 0x47 or data[4] == data[192] == 0x47))


def probe(provider, candidate):
    """Check a publisher's fixed URL through the same redirect guard used by the downloader."""
    kind = candidate.get("kind") or "movie"
    identifier = candidate["id"]
    plan = _file_plan(provider.resolve(identifier, kind))
    headers = {"Range": "bytes=0-255", "Accept-Encoding": "identity", "User-Agent": "DirectPick/1.0"}
    with requests.Session() as session:
        session.trust_env = False
        with _response(session, provider, {"id": identifier, "kind": kind}, plan["url"], headers,
                       timeout=(3, 4)) as response:
            media_type = response.headers.get("Content-Type", "").partition(";")[0].strip().lower()
            if not (media_type.startswith("video/") or media_type in ("application/octet-stream", "binary/octet-stream")):
                return None
            if response.status_code == 206:
                size_match = re.fullmatch(r"bytes 0-255/([1-9][0-9]*)", response.headers.get("Content-Range", ""), re.I)
                length = response.headers.get("Content-Length")
                if not size_match or length not in (None, "256"):
                    return None
                size = int(size_match[1])
            else:
                length = response.headers.get("Content-Length", "")
                if not length.isdecimal():
                    return None
                size = int(length)
            if size < 256 or plan["size"] is not None and size != plan["size"]:
                return None
            header = bytearray()
            for chunk in response.iter_content(256):
                header.extend(chunk[:256 - len(header)])
                if len(header) == 256:
                    break
            if len(header) != 256 or not video_header(header):
                return None
    return {**candidate, "size": size}


class Matcher:
    def __init__(self, queue, provider, verify=probe):
        self.queue = queue
        self.provider = provider
        self.verify = verify
        with queue.db() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS title_matches
                       (id TEXT PRIMARY KEY, status TEXT NOT NULL, cards TEXT NOT NULL, expires REAL NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS direct_checks
                       (id TEXT PRIMARY KEY, card TEXT NOT NULL, expires REAL NOT NULL)""")

    def public_cards(self, query=""):
        return self.provider.search(query)

    def statuses(self):
        with self.queue.db() as db:
            return {row["id"]: row["status"] for row in
                    db.execute("SELECT id,status FROM title_matches WHERE expires>?", (time.time(),))}

    def cached(self, identifier):
        with self.queue.db() as db:
            row = db.execute("SELECT status,cards FROM title_matches WHERE id=? AND expires>?",
                             (identifier, time.time())).fetchone()
        return (row["status"], json.loads(row["cards"])) if row else None

    def cached_direct(self, candidates, limit=6):
        identifiers = list(dict.fromkeys(card["id"] for card in candidates if card.get("id")))[:limit]
        if not identifiers:
            return []
        markers = ",".join("?" for _ in identifiers)
        with self.queue.db() as db:
            found = {row["id"]: json.loads(row["card"]) for row in db.execute(
                f"SELECT id,card FROM direct_checks WHERE id IN ({markers}) AND expires>? AND card!='null'",
                (*identifiers, time.time()))}
        confirmed = [found[identifier] for identifier in identifiers if identifier in found]
        self.queue.record_hits(confirmed)
        return confirmed

    def confirm(self, candidates, limit=6):
        chosen = list({card["id"]: card for card in candidates if card.get("id")}.values())[:limit]
        if not chosen:
            return []

        def check(card):
            with self.queue.db() as db:
                old = db.execute("SELECT card FROM direct_checks WHERE id=? AND expires>?",
                                 (card["id"], time.time())).fetchone()
            if old:
                return json.loads(old["card"])
            try:
                verified = self.verify(self.provider, card)
            except (DownloadError, ValueError, OSError, requests.RequestException):
                verified = None
            with self.queue.db() as db:
                expires = time.time() + (12 * 3600 if verified else 5 * 60)
                db.execute("INSERT OR REPLACE INTO direct_checks VALUES(?,?,?)",
                           (card["id"], json.dumps(verified, ensure_ascii=False), expires))
                db.execute("DELETE FROM direct_checks WHERE expires<=?", (time.time(),))
            return verified

        with ThreadPoolExecutor(max_workers=min(4, len(chosen))) as pool:
            confirmed = [item for item in pool.map(check, chosen) if item]
        self.queue.record_hits(confirmed)
        return confirmed

    def verified_metadata(self, works):
        with self.queue.db() as db:
            rows = db.execute("SELECT card FROM direct_checks WHERE expires>? AND card!='null'", (time.time(),))
            verified = [json.loads(row["card"]) for row in rows]
        if not verified:
            return set()
        identity, years = defaultdict(list), defaultdict(list)
        fields = ("imdb_id", "tmdb_id", "netflix_id")
        for card in verified:
            kind, year = card.get("kind"), card.get("year")
            for field in fields:
                if card.get(field):
                    identity[kind, field, str(card[field])].append(card)
            if year:
                years[kind, str(year)].append(card)
        matched = set()
        for work in works:
            kind, year = work.get("kind"), work.get("year")
            candidates = list(years.get((kind, str(year)), ()))
            for field in fields[:2]:
                if work.get(field):
                    candidates.extend(identity.get((kind, field, str(work[field])), ()))
            prefix, _, netflix_id = work["id"].partition(":")
            if prefix == "netflix":
                candidates.extend(identity.get((kind, "netflix_id", netflix_id), ()))
            if any(same_work(work, candidate) for candidate in candidates):
                matched.add(work["id"])
        return matched

    def match(self, work):
        identifier = work["id"]
        previous = self.cached(identifier)
        if previous is not None:
            self.queue.record_hits(previous[1])
            return previous
        local = [card for card in self.public_cards() if same_work(work, card)]
        cards = self.confirm(local)
        status = "found" if cards else "unreachable" if local else "missing"
        if not cards:
            title = work.get("original_title") or work["title"]
            tried = {card["id"] for card in local}
            try:
                candidates = [card for card in self.public_cards(title)
                              if card["id"] not in tried and same_work(work, card)]
            except (OSError, ValueError):
                candidates = []
                status = "unreachable"
            if candidates:
                cards = self.confirm(candidates)
                status = "found" if cards else "unreachable"
        expiry = time.time() + (12 * 3600 if cards else 10 * 60)
        with self.queue.db() as db:
            db.execute("INSERT OR REPLACE INTO title_matches VALUES(?,?,?,?)",
                       (identifier, status, json.dumps(cards, ensure_ascii=False), expiry))
            db.execute("DELETE FROM title_matches WHERE expires<=?", (time.time(),))
        return status, cards
