"""Search PanSou for BitTorrent film releases and use the official ZSpace queue."""
from base64 import b32decode
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path, PurePosixPath
import re
import sqlite3
import subprocess
import threading
import time
import unicodedata
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import requests

from transfers import DownloadError, _component, _folder


_INFOHASH = re.compile(r"[a-f0-9]{40}", re.I)
_BASE32 = re.compile(r"[A-Z2-7]{32}", re.I)
_YEAR = r"(?:18|19|20)\d{2}"
_SEASON = r"s\d{1,2}(?:e\d{1,3})?|ep?\d{1,3}|(?:第\s*[一二三四五六七八九十\d]+\s*[季集])"
_RELEASE = (rf"{_YEAR}|{_SEASON}|\d{{3,4}}[pi]|[248]k|(?:web|bd|hd|dvd)[ ._-]?(?:dl|rip)?|blu[ ._-]?ray|"
            r"uhd|hdr(?:10)?|x26[45]|hevc|h26[45]|全集|全\d+集|国语|粤语|中字|中英双字")
_SEPARATOR = r"[\s.\-_/\[(【（：:]+"
_FIRST_METADATA = re.compile(rf"{_SEPARATOR}(?P<tag>{_RELEASE})(?=$|[\s.\-_/\[\]()【】（）])", re.I)
_TITLE_YEAR = re.compile(rf"{_SEPARATOR}(?P<year>{_YEAR})(?=$|[\s.\-_/\[\]()【】（）])", re.I)
_TV = re.compile(rf"{_SEPARATOR}(?:{_SEASON}|全集|全\d+集)(?=$|[\s.\-_/\[\]()【】（）])", re.I)
_REJECT = re.compile(r"预告|預告|花絮|片段|合集|字幕包|教程|解说|解說|合集打包|trailer|teaser|sample|behind.the.scenes", re.I)
_VIDEO_SUFFIX = re.compile(r"\.(?:mkv|mp4|m4v|avi|mov|ts|webm)$", re.I)
_BILINGUAL_BOUNDARY = re.compile(r"[\s.:：/｜|—–_+·()\[\]【】（）-]+")
OPEN_TRACKER_URL = "udp://tracker.opentrackr.org:1337/announce"


def _clean(value, limit=240):
    if not isinstance(value, str):
        return ""
    return " ".join(unicodedata.normalize("NFKC", value).split())[:limit]


def _name(value):
    return "".join(c for c in _clean(value).casefold() if c.isalnum())


def _release_prefix(title):
    metadata = _FIRST_METADATA.search(title)
    return title[:metadata.start()] if metadata else _VIDEO_SUFFIX.sub("", title)


def _identity(value):
    title = _clean(value)
    if _REJECT.search(title):
        return "", "", False
    year = _TITLE_YEAR.search(title)
    return _name(_release_prefix(title)), year["year"] if year else "", bool(_TV.search(title))


def _letter_script(value, script):
    letters = [char for char in value if char.isalpha()]
    return bool(letters and all(script in unicodedata.name(char, "") for char in letters))


def _bilingual_match(prefix, names):
    latin_names = {name for name in names if _letter_script(name, "LATIN")}
    for separator in _BILINGUAL_BOUNDARY.finditer(prefix):
        halves = (prefix[:separator.start()], prefix[separator.end():])
        for chinese, latin in (halves, halves[::-1]):
            if (_name(chinese) in names and _letter_script(chinese, "CJK") and _letter_script(latin, "LATIN")
                    and (not latin_names or _name(latin) in latin_names)):
                return True
    return False


def _uri(value):
    if not isinstance(value, str) or len(value) > 4096 or any(ord(c) < 32 for c in value):
        return None
    try:
        parts = urlsplit(value)
        if parts.scheme != "magnet" or parts.netloc or parts.path or parts.fragment:
            return None
        params = parse_qs(parts.query, max_num_fields=40, errors="strict")
        tags = params.get("xt", [])
        if len(tags) != 1 or not tags[0].lower().startswith("urn:btih:"):
            return None
        identity = tags[0][9:]
        if _BASE32.fullmatch(identity):
            identity = b32decode(identity, casefold=True).hex()
        if not _INFOHASH.fullmatch(identity):
            return None
        # Submit only the stable hash. Search sources cannot supply trackers or web seeds.
        return identity.lower(), _clean(params.get("dn", [""])[0])
    except (ValueError, UnicodeError):
        return None


class MagnetSources:
    def __init__(self, base_url):
        self.url = ""
        if base_url:
            parts = urlsplit(base_url)
            if (parts.scheme not in {"http", "https"} or not parts.hostname or parts.username or parts.password or
                    parts.path not in {"", "/"} or parts.query or parts.fragment):
                raise ValueError("PanSou 需要配置固定服务地址。")
            self.url = base_url.rstrip("/") + "/api/search"

    def search(self, query, kind=None, work=None):
        query = _clean(query, 150)
        if not self.url or len(_name(query)) < 2 or kind not in {None, "", "movie", "tv"}:
            return []
        work = work or {}
        expected_kind = work.get("kind") or kind
        expected_year = str(work.get("year") or "")
        titles = {name for item in (work.get("title"), work.get("original_title"), *(work.get("aliases") or ()))
                  if (name := _name(item))}
        if not titles:
            name, year, tv = _identity(query)
            titles = {name} if name else set()
            expected_year = expected_year or year
            expected_kind = expected_kind or ("tv" if tv else None)

        queries = [query]
        original = _clean(work.get("original_title"), 150)
        if len(_name(original)) >= 2 and _name(original) != _name(query):
            queries.append(original)
        results = None
        for term in queries:
            try:
                results = self._search(term, titles, expected_year, expected_kind)
            except DownloadError:
                if term == queries[-1] and results is None:
                    raise
            if results:
                return results
        return []

    def _search(self, query, titles, expected_year, expected_kind):
        try:
            with requests.Session() as session:
                session.trust_env = False
                deadline = time.monotonic() + 10
                with session.get(self.url, params={"kw": query, "cloud_types": "magnet", "res": "merge"},
                                 allow_redirects=False, stream=True, timeout=(2, 8)) as response:
                    if response.status_code != 200:
                        raise DownloadError("暂时无法读取 PanSou 磁力搜索。")
                    body = bytearray()
                    for chunk in response.iter_content(65536):
                        body.extend(chunk)
                        if len(body) > 2 * 1024 * 1024:
                            raise DownloadError("PanSou 返回的磁力结果过多。")
                        if time.monotonic() > deadline:
                            raise DownloadError("PanSou 磁力搜索超时。")
            payload = json.loads(body)
        except (requests.RequestException, OSError, json.JSONDecodeError) as error:
            raise DownloadError("暂时无法读取 PanSou 磁力搜索。") from error
        if not isinstance(payload, dict):
            raise DownloadError("PanSou 的磁力结果格式无效。")
        data = payload.get("data", payload)
        merged = data.get("merged_by_type") if isinstance(data, dict) else None
        records = merged.get("magnet", []) if isinstance(merged, dict) else []
        if not isinstance(records, list):
            raise DownloadError("PanSou 的磁力结果格式无效。")

        matches = {}
        for record in records[:200]:
            if not isinstance(record, dict) or not (parsed := _uri(record.get("url"))):
                continue
            info_hash, display = parsed
            note = _clean(record.get("work_title") or record.get("note"))
            title = display or note
            key, year, tv = _identity(title)
            if not key or not (key in titles or _name(title) in titles or _bilingual_match(_release_prefix(title), titles)):
                continue
            if expected_year and year != expected_year:
                continue
            if expected_kind == "movie" and tv:
                continue
            media_kind = expected_kind or ("tv" if tv else "")
            card = {"id": "magnet:" + info_hash, "title": title, "year": int(year) if year else None,
                    "kind": media_kind, "source": "PanSou", "mode": "magnet", "quality": "极空间原生磁力下载"}
            matches.setdefault(info_hash, card)
            if len(matches) == 12:
                break
        return list(matches.values())


def _number(value):
    if type(value) is int:
        return max(0, value)
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,19}", value):
        return int(value)
    return 0


def _field(row, keys):
    for key in keys:
        if row.get(key) is not None:
            return row[key]
    return None


def _metric(row, keys):
    value = _field(row, keys)
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,18}", value):
        return int(value)
    return None


def _transfer_metrics(row, job, status, done, total):
    if status not in {"resolving", "downloading"}:
        return dict(bytes_per_second=None, eta_seconds=None, peer_count=None)
    rate = _metric(row, ("rateDownload", "dlspeed"))
    elapsed = time.time() - job["updated_at"]
    if rate is None and job["status"] == "downloading" and 1 <= elapsed <= 45 and done >= job["downloaded_bytes"]:
        rate = round((done - job["downloaded_bytes"]) / elapsed)
    eta = _metric(row, ("eta", "eta_seconds"))
    if eta is not None and (not eta or eta >= 8640000):
        eta = None
    if eta is None and total > done and rate:
        eta = (total - done + rate - 1) // rate
    peers = _metric(row, ("peersConnected", "connectedPeers"))
    return dict(bytes_per_second=rate, eta_seconds=eta, peer_count=peers)


def _transfer_id(row):
    return _number(_field(row, ("id", "task_id", "taskId", "torrentId", "torrent_id")))


def _transfer_hash(row, *, allow_name=True):
    value = _field(row, ("hash", "info_hash", "hash_string", "hashString", "infoHash", "task_hash", "torrentHash"))
    if isinstance(value, str) and _INFOHASH.fullmatch(value):
        return value.lower()
    # ZSpace v0.3.11 reports the original URI and temporarily uses the hash as the name.
    parsed = _uri(row.get("uri"))
    if parsed:
        return parsed[0]
    name = row.get("name")
    return name.lower() if allow_name and isinstance(name, str) and _INFOHASH.fullmatch(name) else ""


def _transfer_dir(row):
    value = _field(row, ("dir", "download_dir", "downloadDir", "save_path", "savePath", "download_path", "path"))
    return value.rstrip("/") if isinstance(value, str) else ""


def _progress(row):
    total = _number(_field(row, ("sizeWhenDone", "total_size", "totalSize", "total_bytes", "size")))
    completed = _field(row, ("completeSize", "downloaded", "downloaded_size", "downloadedSize", "downloaded_bytes"))
    done = _number(completed if completed is not None else row.get("downloadedEver"))
    left = _field(row, ("leftUntilDone", "left_until_done"))
    if total and left is not None:
        done = max(done, total - _number(left))
    mapped = str(_field(row, ("status", "state")) or "").lower().replace("_", "-")
    if row.get("isFinished") is True or mapped in {"complete", "completed", "finished", "seeding"}:
        return "completed", total or done, total or done, "已下载到影视库"
    if total and ((left is not None and str(left) == "0") or (completed is not None and _number(completed) >= total)):
        return "completed", total, total, "已下载到影视库"
    if (mapped in {"error", "failed", "fail", "paused", "stopped"} or row.get("hasStop") is True or
            _number(row.get("error"))):
        return "failed", done, total, "极空间任务已暂停或失败，可以重试。"
    if total or done:
        return "downloading", min(done, total) if total else done, total, "由极空间原生下载器处理"
    return "resolving", done, total, "等待磁力的文件信息或可连接节点"


class NativeDownloads:
    """Keeps app-owned job identities separate from the NAS-wide native download list."""

    def __init__(self, data_dir, movie_root, tv_root, *, executable="", profile="direct-pick",
                 cli_home=None, native_movies="", native_tv="", owner_id="", runner=None):
        self.remote_roots = {
            "movie": self._native_root(native_movies),
            "tv": self._native_root(native_tv),
        }
        if self.remote_roots["movie"] == self.remote_roots["tv"]:
            raise ValueError("极空间原生下载的电影和电视剧目录必须不同。")
        if owner_id and not re.fullmatch(r"[1-9][0-9]{0,19}", owner_id):
            raise ValueError("极空间原生下载的存储用户 ID 无效。")
        self.owner_id = owner_id
        root = Path(data_dir)
        root.mkdir(parents=True, exist_ok=True)
        self.path = root / "native-downloads.sqlite3"
        self.lockfile = root / "native-downloads.lock"
        self.tracker_lockfile = root / "native-trackers.lock"
        self.roots = {"movie": Path(movie_root), "tv": Path(tv_root)}
        self.executable = str(executable)
        self.profile = profile
        self.cli_home = str(cli_home) if cli_home else ""
        self.runner = runner
        self.wake = threading.Event()
        self.thread = None
        with self.db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("""CREATE TABLE IF NOT EXISTS native_jobs (
                job_id TEXT PRIMARY KEY, request_id TEXT NOT NULL UNIQUE, info_hash TEXT NOT NULL UNIQUE,
                kind TEXT NOT NULL, title TEXT NOT NULL, folder TEXT NOT NULL, status TEXT NOT NULL,
                native_id INTEGER, downloaded_bytes INTEGER NOT NULL DEFAULT 0, total_bytes INTEGER,
                message TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL, updated_at REAL NOT NULL,
                submitted_at REAL, resume_requested INTEGER NOT NULL DEFAULT 0)""")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(native_jobs)")}
            for name in ("bytes_per_second", "eta_seconds", "peer_count", "tracker_enabled"):
                if name not in columns:
                    db.execute(f"ALTER TABLE native_jobs ADD COLUMN {name} INTEGER")
            if "native_root" not in columns:
                db.execute("ALTER TABLE native_jobs ADD COLUMN native_root TEXT")

    @staticmethod
    def _native_root(value):
        if (not isinstance(value, str) or len(value) > 1024
                or re.search(r"[\\%?#\x00-\x1f\x7f]", value)):
            raise ValueError("请选择有效的极空间原生下载目录。")
        path = value.removesuffix("/")
        parts = path.split("/")
        if (len(parts) < 5 or parts[0] or not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", parts[1])
                or parts[2:4] != ["my", "data"] or any(not p.strip() or p in {".", ".."} for p in parts[4:])):
            raise ValueError("请使用 /<存储池>/my/data/子目录 格式填写极空间原生下载目录。")
        return path

    @property
    def enabled(self):
        return bool(self.runner or self.executable and self.cli_home and os.access(self.executable, os.X_OK))

    @contextmanager
    def db(self):
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.row_factory = sqlite3.Row
            yield db

    def _call(self, domain, operation="", params=None, write=False, nas_fetch=True):
        if self.runner:
            return self.runner(domain, operation, params, write=write)
        if not self.enabled:
            raise DownloadError("极空间原生下载还未连接。")
        args = [self.executable, "--profile", self.profile, "--mode", "cloud", "--credential-store", "file",
                "--timeout", "18", domain]
        if operation:
            args.extend([operation, "--params", json.dumps(params, ensure_ascii=False)])
        if write:
            if nas_fetch:
                args.append("--allow-nas-fetch")
            args.append("--yes")
        try:
            result = subprocess.run(args, capture_output=True, text=True, timeout=25,
                                    env={**os.environ, "ZSPACE_CLI_HOME": self.cli_home})
            payload = json.loads(result.stdout or result.stderr)
            if not isinstance(payload, dict) or payload.get("ok") is not True:
                raise DownloadError("极空间原生下载器暂时无法受理请求。")
            return payload.get("data")
        except (OSError, ValueError, subprocess.TimeoutExpired) as error:
            raise DownloadError("极空间原生下载器暂时无法受理请求。") from error

    def authorized(self):
        if not self.enabled:
            return False
        try:
            info = self._call("status")
            return isinstance(info, dict) and info.get("logged_in") is True
        except DownloadError:
            return False

    def _public(self, row):
        keys = ("job_id", "kind", "title", "status", "downloaded_bytes", "total_bytes", "message")
        result = {name: row[name] for name in keys}
        result.update(id="magnet:" + row["info_hash"], mode="magnet", source="极空间原生下载",
                      files_done=int(row["status"] == "completed"), files_total=1)
        if (supported := bool(self.enabled and row["native_root"] and row["native_id"])):
            enabled = row["tracker_enabled"]
            result["tracker_enabled"] = None if enabled is None else bool(enabled)
        result["tracker_supported"] = supported
        if row["status"] in {"resolving", "downloading"} and time.time() - row["updated_at"] <= 45:
            for key in ("bytes_per_second", "eta_seconds", "peer_count"):
                if row[key] is not None:
                    result[key] = row[key]
        for key in ("created_at", "updated_at"):
            result[key] = datetime.fromtimestamp(row[key], timezone.utc).isoformat(timespec="seconds")
        return result

    def jobs(self):
        with self.db() as db:
            return [self._public(row) for row in db.execute("SELECT * FROM native_jobs ORDER BY created_at DESC LIMIT 100")]

    def _tracker_ids(self, native_id):
        size = 50
        matches = set()
        addresses = {}
        for start in range(0, 1000, size):
            data = self._call("download", "torrent", {"action": "trackers", "id": native_id,
                                                       "start": start, "size": size})
            rows = _field(data, ("list", "trackers")) if isinstance(data, dict) else data
            if not isinstance(rows, list):
                raise DownloadError("极空间没有返回有效的 Tracker 列表。")
            for row in rows:
                address = _field(row, ("uri", "announce", "url", "trackerUrl", "tracker_url", "tracker")) if isinstance(row, dict) else None
                if not isinstance(address, str) or not address:
                    raise DownloadError("极空间返回的 Tracker 地址无法核对。")
                tracker_id = _metric(row, ("id", "trackerId", "tracker_id"))
                if tracker_id is not None and addresses.setdefault(tracker_id, address) != address:
                    raise DownloadError("极空间返回了冲突的 Tracker 编号。")
                if address == OPEN_TRACKER_URL:
                    if tracker_id is None:
                        raise DownloadError("极空间没有返回这个 Tracker 的编号。")
                    matches.add(tracker_id)
            total = _metric(data, ("total",)) if isinstance(data, dict) else None
            if (total is None and len(rows) < size) or (total is not None and start + len(rows) >= total):
                return sorted(matches)
            if not rows:
                break
        raise DownloadError("极空间的 Tracker 列表无法完整核对。")

    def _save_tracker(self, job_id, enabled):
        with self.db() as db:
            db.execute("UPDATE native_jobs SET tracker_enabled=? WHERE job_id=?", (enabled, job_id))
            return self._public(db.execute("SELECT * FROM native_jobs WHERE job_id=?", (job_id,)).fetchone())

    def tracker(self, job_id, enabled=None):
        with self.tracker_lockfile.open("ab") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            with self.db() as db:
                job = db.execute("SELECT * FROM native_jobs WHERE job_id=?", (job_id,)).fetchone()
            if job is None:
                raise KeyError(job_id)
            if job["native_root"] != self.remote_roots[job["kind"]]:
                raise DownloadError("这条任务登记的保存目录已变更，请在极空间下载器里管理。")
            native_id = job["native_id"]
            if not native_id:
                raise DownloadError("极空间还在登记这个磁力任务，稍后可查看 Tracker。")
            rows = [row for row in self._find([job]) if _transfer_id(row) == native_id]
            if (len(rows) != 1 or _transfer_hash(rows[0], allow_name=False) != job["info_hash"]
                    or not self._same_dir(_transfer_dir(rows[0]), job)):
                self._save_tracker(job_id, None)
                raise DownloadError("无法核对极空间的磁力任务和保存位置。")
            ids = self._tracker_ids(native_id)
            if enabled is None or enabled == bool(ids):
                return self._save_tracker(job_id, bool(ids))
            self._save_tracker(job_id, None)
            if enabled:
                self._call("download", "torrent", {"action": "tracker_add", "id": native_id,
                                                    "trackers": [OPEN_TRACKER_URL]}, write=True)
            else:
                self._call("download", "torrent", {"action": "tracker_delete", "id": native_id,
                                                    "tracker_ids": ids}, write=True, nas_fetch=False)
            if bool(self._tracker_ids(native_id)) != enabled:
                raise DownloadError("极空间尚未确认 Tracker 的变更，请稍后查看。")
            return self._save_tracker(job_id, enabled)

    def enqueue(self, card, kind, request_id):
        identifier = card.get("id", "") if isinstance(card, dict) else ""
        match = re.fullmatch(r"magnet:([a-f0-9]{40})", identifier) if isinstance(identifier, str) else None
        if (not match or kind not in self.remote_roots or not isinstance(request_id, str) or
                not re.fullmatch(r"[A-Za-z0-9_:-]{8,128}", request_id)):
            raise DownloadError("请选择有效的磁力片源和保存分类。")
        title = _clean(card.get("title"))
        folder = _component(title, 130) + " [" + match[1][:8] + "]"
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute("SELECT * FROM native_jobs WHERE request_id=? OR info_hash=?",
                                 (request_id, match[1])).fetchone()
            if current:
                if (current["kind"] != kind or current["info_hash"] != match[1] or
                        current["native_root"] != self.remote_roots[kind]):
                    raise DownloadError("该磁力任务已登记到另一个保存位置。")
                return self._public(current)
            if not self.authorized():
                raise DownloadError("请先由管理员连接极空间原生下载器。")
            queued = db.execute("SELECT COUNT(*) FROM native_jobs WHERE status='queued'").fetchone()[0]
            if queued >= 50:
                raise DownloadError("极空间磁力任务正在排队，请稍后再试。")
            now, job_id = time.time(), "native-" + uuid4().hex
            db.execute("""INSERT INTO native_jobs
                (job_id,request_id,info_hash,kind,title,folder,status,created_at,updated_at,native_root)
                VALUES (?,?,?,?,?,?,'queued',?,?,?)""",
                       (job_id, request_id, match[1], kind, title, folder, now, now, self.remote_roots[kind]))
            row = db.execute("SELECT * FROM native_jobs WHERE job_id=?", (job_id,)).fetchone()
        self.wake.set()
        return self._public(row)

    def retry(self, job_id):
        with self.db() as db:
            row = db.execute("SELECT * FROM native_jobs WHERE job_id=?", (job_id,)).fetchone()
            if not row:
                raise KeyError(job_id)
            if row["native_root"] != self.remote_roots[row["kind"]]:
                raise DownloadError("这条任务登记的保存目录已变更，请在极空间下载器里管理。")
            if row["status"] != "failed":
                return self._public(row)
            if not self.authorized():
                raise DownloadError("请先由管理员连接极空间原生下载器。")
            db.execute("""UPDATE native_jobs SET status='queued', message='', updated_at=?,
                submitted_at=NULL, resume_requested=? WHERE job_id=? AND status='failed'""",
                       (time.time(), int(bool(row["native_id"])), job_id))
            row = db.execute("SELECT * FROM native_jobs WHERE job_id=?", (job_id,)).fetchone()
        self.wake.set()
        return self._public(row)

    def _update(self, job_id, **fields):
        with self.db() as db:
            fields["updated_at"] = time.time()
            columns = ",".join(key + "=?" for key in fields)
            db.execute(f"UPDATE native_jobs SET {columns} WHERE job_id=?", (*fields.values(), job_id))

    @staticmethod
    def _remote_dir(job):
        return f"{job['native_root']}/{job['folder']}"

    def _same_dir(self, path, job):
        expected = self._remote_dir(job)
        if path == expected:
            return True
        if not self.owner_id:
            return False
        # Some firmwares return the internal storage path instead of the logical path.
        _, pool, _, *tail = PurePosixPath(expected).parts
        return path == str(PurePosixPath("/tmp/zfsv3", pool, self.owner_id, *tail))

    def _verify_mount(self, job, destination):
        with _folder(self.roots[job["kind"]], job["folder"]) as fd:
            marker = "direct-pick-check-" + uuid4().hex + ".tmp"
            handle = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
            os.close(handle)
            try:
                data = self._call("file", "info", {"path": destination + "/" + marker})
                if not isinstance(data, (list, dict)) or not data:
                    raise DownloadError("容器下载目录与极空间原生保存目录不一致。")
            finally:
                os.unlink(marker, dir_fd=fd)

    def _find(self, active):
        known_ids = {job["native_id"] for job in active if job["native_id"]}
        known_hashes = {job["info_hash"] for job in active}
        found = []
        for start in range(0, 1000, 100):
            data = self._call("download", "tasks", {"start": start, "num": 100})
            row_list = data.get("list") if isinstance(data, dict) else None
            if not isinstance(row_list, list):
                raise DownloadError("极空间没有返回下载任务列表。")
            found.extend(row for row in row_list if isinstance(row, dict) and
                         (_transfer_id(row) in known_ids or _transfer_hash(row) in known_hashes))
            if start + len(row_list) >= _number(data.get("total")) or not row_list:
                return found
        raise DownloadError("极空间下载任务较多，暂时无法校验已有磁力记录。")

    def _step(self, job, records):
        if not job["native_root"] or job["native_root"] != self.remote_roots[job["kind"]]:
            self._update(job["job_id"], status="failed", tracker_enabled=None,
                         message="这条任务登记的保存目录已变更，请在极空间下载器里管理。")
            return
        native_id, destination = job["native_id"], self._remote_dir(job)
        same_id = next((row for row in records if native_id and _transfer_id(row) == native_id), None)
        by_hash = next((row for row in records if _transfer_hash(row) == job["info_hash"]), None)
        row = same_id or by_hash
        if row:
            row_hash, row_dir = _transfer_hash(row), _transfer_dir(row)
            if (row_hash and row_hash != job["info_hash"]) or (row_dir and not self._same_dir(row_dir, job)):
                self._update(job["job_id"], status="failed", tracker_enabled=None,
                             message="相同或冲突的磁力任务已在极空间登记，请先在下载器查看。")
                return
            if (not same_id and not row_dir) or not (row_hash or row_dir):
                self._update(job["job_id"], status="failed", message="无法核对已有磁力任务的保存位置。")
                return
            native_id = _transfer_id(row) or native_id
            if job["resume_requested"] and native_id:
                if (_transfer_hash(row, allow_name=False) != job["info_hash"]
                        or not row_dir or not self._same_dir(row_dir, job)):
                    self._update(job["job_id"], status="failed", message="无法核对已有磁力任务的保存位置。")
                    return
                self._call("download", "manage", {"action": "start", "ids": [native_id]}, write=True)
                self._update(job["job_id"], status="resolving", native_id=native_id, resume_requested=0,
                             message="已请求极空间继续下载。", bytes_per_second=None, eta_seconds=None, peer_count=None)
                return
            status, done, total, message = _progress(row)
            metrics = _transfer_metrics(row, job, status, done, total)
            if native_id != job["native_id"]:
                metrics["tracker_enabled"] = None
            self._update(job["job_id"], status=status, native_id=native_id, downloaded_bytes=done,
                         total_bytes=total or None, message=message, **metrics)
            return
        if job["submitted_at"]:
            if time.time() - job["submitted_at"] > 120:
                self._update(job["job_id"], status="failed", message="未能确认原生下载登记，可点重试重新核对。")
            return
        if job["status"] != "queued":
            return

        self._verify_mount(job, destination)
        self._update(job["job_id"], status="resolving", submitted_at=time.time(), resume_requested=0,
                     message="正在向极空间登记磁力任务。")
        data = self._call("download", "manage", {"action": "add", "uri": "magnet:?xt=urn:btih:" + job["info_hash"],
                                                   "dir": destination}, write=True)
        submitted_id = _transfer_id(data) if isinstance(data, dict) else 0
        if submitted_id:
            self._update(job["job_id"], native_id=submitted_id, tracker_enabled=None,
                         message="已向极空间提交，正在等待文件信息。")

    def run_once(self):
        with self.db() as db:
            active = list(db.execute("""SELECT * FROM native_jobs WHERE status IN ('queued','resolving','downloading')
                                     ORDER BY created_at LIMIT 100"""))
        if active:
            records = self._find(active)
            for job in active:
                try:
                    self._step(job, records)
                except (DownloadError, OSError):
                    if job["status"] == "queued" and not job["submitted_at"]:
                        # An add timeout may occur after acceptance. Leave it reconcilable by hash.
                        with self.db() as db:
                            db.execute("""UPDATE native_jobs SET status='failed', updated_at=?, message=?
                                    WHERE job_id=? AND submitted_at IS NULL""", (time.time(),
                                       "没有成功向极空间登记任务，请核对授权或保存位置。", job["job_id"]))

    def _loop(self):
        with self.lockfile.open("ab") as lock:
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            while True:
                try:
                    self.run_once()
                except (DownloadError, OSError, sqlite3.Error):
                    pass
                self.wake.wait(5)
                self.wake.clear()

    def start(self):
        if self.enabled and self.thread is None:
            self.thread = threading.Thread(target=self._loop, name="native-magnet", daemon=True)
            self.thread.start()
