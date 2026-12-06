"""Persist selected public media and publish complete files in the two mounted libraries."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import ctypes
import errno
import fcntl
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
import threading
import time
from traceback import extract_tb
from urllib.parse import urljoin, urlsplit
from uuid import uuid4

import requests


LOG = logging.getLogger(__name__)


class DownloadError(ValueError):
    pass


class OriginStatus(DownloadError):
    def __init__(self, status, retry_after=""):
        self.status, self.retry_at = status, 0
        try:
            if re.fullmatch(r"[0-9]{1,9}", retry_after):
                self.retry_at = time.monotonic() + int(retry_after)
            elif retry_after:
                date = parsedate_to_datetime(retry_after)
                if date.tzinfo:
                    self.retry_at = time.monotonic() + max(0, date.timestamp() - time.time())
        except (ValueError, TypeError, OverflowError):
            pass
        super().__init__(f"来源暂时无法下载（HTTP {status}）。")


KINDS = ("movie", "tv")
CHUNK = 256 * 1024
BASE_HEADERS = {"Accept-Encoding": "identity", "User-Agent": "DirectPick/1.0 (personal media library)"}
DEFAULT_RANGE_CONNECTIONS = 72
MAX_RANGE_CONNECTIONS = 1000
DIR_FLAGS = os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW
VIDEO = {".mp4", ".m4v", ".mkv", ".avi", ".webm", ".ogv", ".mov", ".mpg", ".mpeg", ".wmv", ".ts", ".m2ts"}


def _component(value, max_bytes=200):
    text = re.sub(r'[\x00-\x1f\x7f/\\:*?"<>|]', "_", str(value or "")).strip().strip(".").strip()
    text = text.encode("utf-8")[:max_bytes].decode("utf-8", "ignore").rstrip(". ")
    if not text or text in (".", ".."):
        raise DownloadError("来源未提供有效的文件名。")
    return text


def valid_id(value):
    return (isinstance(value, str) and 0 < len(value) <= 1200 and "://" not in value
            and not re.search(r"[\x00-\x1f\x7f]", value))


def _number(value):
    if value is None or value == "":
        return None
    if isinstance(value, bool) or not re.fullmatch(r"[0-9]{1,18}", str(value)):
        raise DownloadError("来源提供的文件长度有误。")
    return int(value)


def _file_plan(result):
    files = result.get("files") if isinstance(result, dict) else None
    if not isinstance(files, list) or len(files) != 1 or not isinstance(files[0], dict):
        raise DownloadError("未找到可直接保存的视频文件。")
    item = files[0]
    raw_name = str(item.get("name") or "")
    ext = Path(raw_name).suffix.lower()
    if ext not in VIDEO:
        raise DownloadError("该来源未提供支持的视频格式。")
    title = _component(result.get("title"), 150)
    plan = {"title": title, "folder": _component(result.get("folder") or title, 150),
            "name": _component(raw_name[:-len(ext)], 160) + ext,
            "url": item.get("url"), "size": _number(item.get("size"))}
    for hashname, length in (("md5", 32), ("sha1", 40), ("sha256", 64)):
        digest = item.get(hashname)
        if digest:
            if not isinstance(digest, str) or not re.fullmatch(f"[A-Fa-f0-9]{{{length}}}", digest):
                raise DownloadError("来源提供的校验值格式有误。")
            plan[hashname] = digest.lower()
    return plan


def _sync_directory(fd):
    try:
        os.fsync(fd)
    except OSError as error:
        if error.errno not in (errno.EINVAL, errno.EOPNOTSUPP, errno.ENOTSUP):
            raise


@contextmanager
def _folder(root, name):
    parent = os.open(root, DIR_FLAGS)
    try:
        try:
            os.mkdir(name, 0o755, dir_fd=parent)
            _sync_directory(parent)
        except FileExistsError:
            pass
        child = os.open(name, DIR_FLAGS, dir_fd=parent)
        try:
            yield child
        finally:
            os.close(child)
    finally:
        os.close(parent)


def _stat(fd, name):
    try:
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise DownloadError("目标路径已被其他文件占用。")
    return info


def _rename_noreplace(fd, source, target):
    """Move within the already-open library directory, atomically rejecting an existing target."""
    if sys.platform != "linux":
        raise OSError(errno.ENOTSUP, "renameat2 unavailable")
    libc = ctypes.CDLL(None, use_errno=True)
    args = (fd, os.fsencode(source), fd, os.fsencode(target), 1)  # RENAME_NOREPLACE
    if hasattr(libc, "renameat2"):
        result = libc.renameat2(*args)
    elif os.uname().machine == "x86_64":
        # Older libc builds on this NAS can omit the wrapper for the Linux x86-64 syscall.
        result = libc.syscall(316, *args)
    else:
        raise OSError(errno.ENOSYS, "renameat2 unavailable")
    if result != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


def _range_staging(fd, contiguous, ranged):
    existing = _stat(fd, ranged)
    if existing is None:
        return contiguous
    previous = _stat(fd, contiguous)
    if previous and os.path.samestat(previous, existing):
        # Recover an interrupted link/unlink move. Both names still identify only this job's staging file.
        os.unlink(contiguous, dir_fd=fd)
        _sync_directory(fd)
    return ranged


def _move_staging(fd, source, dest):
    try:
        _rename_noreplace(fd, source, dest)
    except OSError as error:
        if error.errno not in (errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS, errno.EINVAL, errno.EPERM):
            raise
        os.link(source, dest, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
        os.unlink(source, dir_fd=fd)
    _sync_directory(fd)


def _digests(stream, plan):
    checks = {name: hashlib.new(name) for name in ("sha256", "sha1", "md5") if name == "sha256" or name in plan}
    stream.seek(0)
    for chunk in iter(lambda: stream.read(CHUNK), b""):
        for check in checks.values():
            check.update(chunk)
    return checks


def _validator(headers):
    tag = headers.get("ETag", "")
    if re.fullmatch(r'"[\x21\x23-\x7e]{1,250}"', tag):
        return tag
    modified = headers.get("Last-Modified", "")
    try:
        if modified and len(modified) < 90 and "\r" not in modified and "\n" not in modified:
            if parsedate_to_datetime(modified).tzinfo:
                return modified
    except (ValueError, TypeError, OverflowError):
        pass
    return ""


def _resource_key(response):
    # A strong ETag identifies content only within this final resource. Keep signed URLs out of state.
    return hashlib.sha256(response.url.encode("utf-8")).hexdigest()


def _public_url(url, provider, identifier, kind):
    if not isinstance(url, str) or len(url) > 4096 or re.search(r"[\s\\\x00-\x1f\x7f]", url):
        raise DownloadError("来源返回了不能使用的下载地址。")
    try:
        parts = urlsplit(url)
        allowed = (parts.scheme == "https" and parts.hostname and parts.username is None and
                   parts.password is None and parts.port in (None, 443) and not parts.fragment and
                   provider.allowed_url(url, identifier, kind))
    except (ValueError, TypeError):
        allowed = False
    if not allowed:
        raise DownloadError("下载地址不在该来源允许的范围内。")


@contextmanager
def _response(session, provider, job, url, headers, *, timeout=(7, 45)):
    for _ in range(6):
        _public_url(url, provider, job["id"], job["kind"])
        with session.get(url, stream=True, allow_redirects=False, headers=headers, timeout=timeout) as response:
            if response.status_code in (301, 302, 303, 307, 308):
                location = response.headers.get("Location")
                if not location:
                    raise DownloadError("来源重定向缺少地址。")
                url = urljoin(url, location)
                continue
            if response.status_code not in (200, 206):
                raise OriginStatus(response.status_code, response.headers.get("Retry-After", ""))
            media_type = response.headers.get("Content-Type", "").lower().split(";")[0].strip()
            if media_type.startswith(("text/", "image/", "audio/", "application/json", "application/xml", "application/pdf")):
                raise DownloadError("来源未返回视频文件。")
            if response.headers.get("Content-Encoding", "identity").lower() not in ("", "identity"):
                raise DownloadError("来源使用了不支持断点核对的编码。")
            yield response
            return
    raise DownloadError("来源重定向次数过多。")


def _response_size(response, offset, expected):
    length = _number(response.headers.get("Content-Length"))
    if response.status_code == 206:
        match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", response.headers.get("Content-Range", ""), re.I)
        if not match:
            raise DownloadError("来源返回的续传范围无效。")
        start, end, total = map(int, match.groups())
        if start != offset or end != total - 1 or end < start or (length is not None and length != total - start):
            raise DownloadError("来源返回的续传范围与本地片段不一致。")
    else:
        total = length
    if expected is not None and total is not None and expected != total:
        raise DownloadError("来源文件的长度已经变化。")
    return expected if expected is not None else total


class Queue:
    def __init__(self, data_dir, movies, television, provider, workers=2, session_factory=requests.Session,
                 max_connections=DEFAULT_RANGE_CONNECTIONS):
        import segments
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.dbpath = self.data_dir / "direct-pick.sqlite3"
        self.roots = {"movie": Path(movies), "tv": Path(television)}
        self.provider = provider
        self.session_factory = session_factory
        self.workers = min(4, max(1, int(workers)))
        try:
            connection_count = int(max_connections)
        except (ValueError, TypeError):
            connection_count = DEFAULT_RANGE_CONNECTIONS
        self.max_connections = min(MAX_RANGE_CONNECTIONS, max(1, connection_count))
        self.range_pool = ThreadPoolExecutor(max_workers=self.max_connections, thread_name_prefix="media-range")
        self.connection_lock = threading.Lock()
        self.live = {}
        self.wake = threading.Event()
        self.worker_threads = []
        with (self.data_dir / "schema.lock").open("a+b") as migration, self.db() as db:
            fcntl.flock(migration, fcntl.LOCK_EX)
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS hits (id TEXT PRIMARY KEY, kind TEXT, title TEXT, seen REAL)")
            db.execute("""CREATE TABLE IF NOT EXISTS jobs (
                job_id TEXT PRIMARY KEY,id TEXT NOT NULL, kind TEXT NOT NULL,title TEXT NOT NULL,status TEXT NOT NULL,
                downloaded_bytes INTEGER DEFAULT 0,total_bytes INTEGER,files_done INTEGER DEFAULT 0,
                message TEXT DEFAULT '',created_at REAL,updated_at REAL,plan TEXT,validator TEXT DEFAULT '',
                ready_sha TEXT DEFAULT '',origin_key TEXT NOT NULL DEFAULT '',connection_limit INTEGER NOT NULL DEFAULT 1,
                peak_connections INTEGER NOT NULL DEFAULT 0,active_connections INTEGER NOT NULL DEFAULT 0,UNIQUE(id,kind))""")
            existing = {row[1] for row in db.execute("PRAGMA table_info(jobs)")}
            if "origin_key" not in existing:
                db.execute("ALTER TABLE jobs ADD COLUMN origin_key TEXT NOT NULL DEFAULT ''")
            for name, default in (("connection_limit", 1), ("peak_connections", 0), ("active_connections", 0)):
                if name not in existing:
                    db.execute(f"ALTER TABLE jobs ADD COLUMN {name} INTEGER NOT NULL DEFAULT {default}")
            db.execute("CREATE INDEX IF NOT EXISTS jobs_queued ON jobs(created_at) WHERE status='queued'")
            db.execute("CREATE INDEX IF NOT EXISTS jobs_recent ON jobs(created_at)")
            db.execute("CREATE INDEX IF NOT EXISTS hits_expiry ON hits(seen)")
            segments.install(db)

    @contextmanager
    def db(self):
        with closing(sqlite3.connect(self.dbpath, timeout=15)) as db, db:
            db.row_factory = sqlite3.Row
            yield db

    def record_hits(self, hits):
        now = time.time()
        records = [(x["id"], x.get("kind") or "", x["title"], now) for x in hits
                   if isinstance(x, dict) and valid_id(x.get("id")) and isinstance(x.get("title"), str)]
        with self.db() as db:
            db.executemany("INSERT OR REPLACE INTO hits VALUES(?,?,?,?)", records)
            db.execute("DELETE FROM hits WHERE seen < ?", (now - 14 * 86400,))

    def public(self, row):
        item = {k: row[k] for k in ("job_id", "id", "kind", "title", "status", "downloaded_bytes",
                                    "total_bytes", "files_done", "message")}
        item["files_total"] = 1
        with self.connection_lock:
            current, peak = self.live.get(row["job_id"], (row["active_connections"], 0))
        item.update(connections=current if row["status"] == "downloading" else 0,
                    connection_limit=row["connection_limit"], peak_connections=max(peak, row["peak_connections"]))
        for key in ("created_at", "updated_at"):
            item[key] = datetime.fromtimestamp(row[key], timezone.utc).isoformat(timespec="seconds")
        return item

    @contextmanager
    def connection(self, job):
        key = job["job_id"]
        with self.connection_lock:
            current, peak = self.live.get(key, (0, 0))
            self.live[key] = (current + 1, max(peak, current + 1))
        try:
            yield
        finally:
            with self.connection_lock:
                current, peak = self.live[key]
                self.live[key] = (current - 1, peak)

    def jobs(self):
        with self.db() as db:
            return [self.public(row) for row in db.execute("SELECT * FROM jobs ORDER BY created_at DESC LIMIT 100")]

    def enqueue(self, identifier, kind):
        if not valid_id(identifier) or kind not in KINDS:
            raise DownloadError("请选择有效的片目和分类。")
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute("SELECT * FROM jobs WHERE id=? AND kind=?", (identifier, kind)).fetchone()
            if previous:
                return self.public(previous)
            hit = db.execute("SELECT kind,title FROM hits WHERE id=?", (identifier,)).fetchone()
            if not hit:
                raise DownloadError("请先在搜索结果中选择这个片目和对应分类。")
            job_id, now = uuid4().hex, time.time()
            db.execute("INSERT INTO jobs(job_id,id,kind,title,status,created_at,updated_at) VALUES(?,?,?,?,'queued',?,?)",
                       (job_id, identifier, kind, hit["title"], now, now))
            row = db.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        self.wake.set()
        return self.public(row)

    def retry(self, job_id):
        with self.db() as db:
            db.execute("UPDATE jobs SET status='queued',message='',updated_at=? WHERE job_id=? AND status='failed'",
                       (time.time(), job_id))
            row = db.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        if not row:
            raise KeyError(job_id)
        self.wake.set()
        return self.public(row)

    def _update(self, job, **values):
        values["updated_at"] = time.time()
        fields = ",".join(k + "=?" for k in values)
        with self.db() as db:
            db.execute("UPDATE jobs SET " + fields + " WHERE job_id=?", (*values.values(), job["job_id"]))

    def _claim(self):
        with self.db() as db:
            return db.execute("""UPDATE jobs SET status='resolving',updated_at=?
                              WHERE job_id=(SELECT job_id FROM jobs WHERE status='queued' ORDER BY created_at LIMIT 1)
                              RETURNING *""", (time.time(),)).fetchone()

    def start(self):
        threading.Thread(target=self._lead, name="direct-pick-queue", daemon=True).start()

    def _lead(self):
        delay = 0.25
        with ExitStack() as ownership:
            while True:
                try:
                    lock = ownership.enter_context((self.data_dir / "worker.lock").open("a+b"))
                    fcntl.flock(lock, fcntl.LOCK_EX)
                    with self.db() as db:
                        recovered = db.execute("""UPDATE jobs SET status='queued',active_connections=0,updated_at=?
                                               WHERE status IN ('resolving','downloading')""", (time.time(),)).rowcount
                except (OSError, sqlite3.Error) as error:
                    ownership.close()
                    LOG.error("download_queue_start_retry type=%s sqlite=%s errno=%s retry_in=%.2fs",
                              type(error).__name__, getattr(error, "sqlite_errorname", "-"),
                              getattr(error, "errno", "-"), delay)
                    time.sleep(delay)
                    delay = min(delay * 2, 30)
                else:
                    break
            if recovered:
                LOG.warning("download_queue_recovered jobs=%s", recovered)
            threads = [threading.Thread(target=self._worker, name=f"direct-pick-{i}", daemon=True)
                       for i in range(self.workers)]
            for thread in threads:
                thread.start()
            self.worker_threads = threads
            for thread in threads:
                thread.join()

    def _worker(self):
        while True:
            self.wake.clear()
            try:
                if self.run_one():
                    continue
            except (OSError, sqlite3.Error) as error:
                LOG.error("download_queue_unavailable type=%s sqlite=%s errno=%s", type(error).__name__,
                          getattr(error, "sqlite_errorname", "-"), getattr(error, "errno", "-"))
                time.sleep(2)
            self.wake.wait(2)

    def run_one(self):
        job = self._claim()
        if not job:
            return False
        outcome = {}
        try:
            self._run(job)
        except Exception as error:
            if isinstance(error, DownloadError):
                message = str(error)
            elif isinstance(error, requests.RequestException):
                message = "来源连接中断，已保存收到的片段，可稍后重试。"
            elif isinstance(error, sqlite3.Error):
                message = "写入下载任务状态失败，请检查 NAS 数据卷后重试。"
            elif isinstance(error, OSError):
                message = "写入失败，请检查极空间媒体目录和可用空间后重试。"
            else:
                message = "下载流程异常，可重试或用任务编号查阅日志。"
            outcome.update(status="failed", message=message)
            frame, = extract_tb(error.__traceback__, limit=-1)
            LOG.warning("download_failed job_id=%s kind=%s type=%s location=%s:%s:%s http=%s sqlite=%s errno=%s",
                        job["job_id"], job["kind"], type(error).__name__, Path(frame.filename).name,
                        frame.name, frame.lineno, error.status if isinstance(error, OriginStatus) else "-",
                        getattr(error, "sqlite_errorname", "-"), getattr(error, "errno", "-"))
        finally:
            with self.connection_lock:
                _, peak = self.live.pop(job["job_id"], (0, 0))
        # Release in-memory ownership before exposing "failed", so a retry starts with its own counters.
        outcome.update(active_connections=0, peak_connections=max(peak, job["peak_connections"]))
        delay = 0.25
        while True:
            try:
                self._update(job, **outcome)
            except sqlite3.OperationalError as error:
                LOG.error("download_state_write_retry job_id=%s status=%s sqlite=%s retry_in=%.2fs", job["job_id"],
                          outcome.get("status", "completed"), getattr(error, "sqlite_errorname", "-"), delay)
                time.sleep(delay)
                delay = min(delay * 2, 30)
            else:
                if delay > 0.25:
                    LOG.warning("download_state_write_recovered job_id=%s", job["job_id"])
                return True

    def _run(self, job):
        import segments
        old = json.loads(job["plan"]) if job["plan"] else None
        root = self.roots[job["kind"]]
        basename = ".direct-pick-" + job["job_id"]
        contiguous, ranged = basename + ".part", basename + ".ranges.part"
        if old and job["ready_sha"]:
            with _folder(root, old["folder"]) as fd:
                staging = _range_staging(fd, contiguous, ranged)
                self._publish(job, fd, old, staging, job["ready_sha"], verify=True)
            return
        plan = _file_plan(self.provider.resolve(job["id"], job["kind"]))
        _public_url(plan["url"], self.provider, job["id"], job["kind"])
        if old:
            if old["name"] != plan["name"] or any(old.get(k) and plan.get(k) and old[k] != plan[k]
                                                  for k in ("size", "md5", "sha1", "sha256")):
                raise DownloadError("来源已更换文件，原有片段已保留。")
            if old["url"] != plan["url"] and not any(old.get(k) and old[k] == plan.get(k)
                                                     for k in ("md5", "sha1", "sha256")):
                raise DownloadError("来源文件地址已经变化，原有片段已保留。")
            plan = {**old, **{k: v for k, v in plan.items() if v is not None}, "folder": old["folder"]}
        self._update(job, plan=json.dumps(plan, ensure_ascii=False), title=plan["title"], status="downloading")
        with _folder(root, plan["folder"]) as fd:
            staging = _range_staging(fd, contiguous, ranged)
            if _stat(fd, plan["name"]) is not None:
                raise DownloadError("目标目录已有同名文件，原文件已保留。")
            opened = os.open(staging, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=fd)
            with os.fdopen(opened, "r+b") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise DownloadError("临时下载文件的身份不正确。")
                _sync_directory(fd)
                def isolate():
                    nonlocal staging
                    if staging != ranged:
                        _move_staging(fd, staging, ranged)
                        staging = ranged

                try:
                    result = segments.receive(self, job, plan, stream, isolate)
                    if result is None:
                        self._update(job, connection_limit=1)
                        result = self._receive(job, plan, stream)
                    size, digest = result
                except Exception:
                    stream.flush()
                    if not segments.has_layout(self, job):
                        self._update(job, downloaded_bytes=os.fstat(stream.fileno()).st_size)
                    raise
                stream.flush()
                os.fsync(stream.fileno())
                self._update(job, ready_sha=digest, downloaded_bytes=size, total_bytes=size)
            self._publish(job, fd, plan, staging, digest, verify=False)

    def _receive(self, job, plan, stream):
        offset = os.fstat(stream.fileno()).st_size
        expected = plan["size"] if plan["size"] is not None else job["total_bytes"]
        if expected is not None and offset > expected:
            raise DownloadError("本地下载片段超过来源长度，已保留检查。")
        checks = _digests(stream, plan)
        has_hash = any(k in plan for k in checks)
        self._update(job, downloaded_bytes=offset, total_bytes=expected)
        count = offset
        headers = BASE_HEADERS.copy()
        known_origin = job["origin_key"] if job["validator"].startswith('"') else ""
        if offset and offset != expected and (known_origin or has_hash):
            headers["Range"] = f"bytes={offset}-"
            if job["validator"]:
                headers["If-Range"] = job["validator"]
        if not (offset and offset == expected and has_hash):
            with self.session_factory() as session, ExitStack() as responses:
                session.trust_env = False
                response = responses.enter_context(_response(session, self.provider, job, plan["url"], headers))
                if ("Range" in headers and not has_hash and response.status_code == 206 and
                        _resource_key(response) != known_origin):
                    LOG.warning("download_full_fallback job_id=%s reason=resource_changed", job["job_id"])
                    responses.close()
                    headers = BASE_HEADERS
                    response = responses.enter_context(_response(session, self.provider, job, plan["url"], headers))
                with self.connection(job):
                    requested_offset = offset if "Range" in headers else 0
                    total = _response_size(response, requested_offset, expected)
                    validator = _validator(response.headers)
                    if response.status_code == 206 and job["validator"]:
                        field = "ETag" if job["validator"].startswith('"') else "Last-Modified"
                        if response.headers.get(field) != job["validator"]:
                            raise DownloadError("来源文件版本已变化，已保留下载片段。")
                    if total is not None and offset > total:
                        raise DownloadError("来源文件短于已有片段。")
                    remaining_prefix = offset if response.status_code == 200 or not requested_offset else 0
                    if remaining_prefix:
                        stream.seek(0)
                    self._update(job, total_bytes=total)
                    last_update = time.monotonic()
                    validator_saved = False
                    for chunk in response.iter_content(CHUNK):
                        if not chunk:
                            continue
                        if remaining_prefix:
                            length = min(remaining_prefix, len(chunk))
                            if stream.read(length) != chunk[:length]:
                                raise DownloadError("来源内容与已有片段不同，已保留原片段。")
                            chunk = chunk[length:]
                            remaining_prefix -= length
                            if remaining_prefix or not chunk:
                                continue
                        if not validator_saved:
                            self._update(job, validator=validator, origin_key=_resource_key(response))
                            validator_saved = True
                        if total is not None and count + len(chunk) > total:
                            stream.truncate(offset)
                            raise DownloadError("来源返回的数据超出预期长度。")
                        stream.write(chunk)
                        for check in checks.values():
                            check.update(chunk)
                        count += len(chunk)
                        if time.monotonic() - last_update >= 1:
                            stream.flush()
                            self._update(job, downloaded_bytes=count, total_bytes=total)
                            last_update = time.monotonic()
                    if remaining_prefix or (total is not None and count != total):
                        raise DownloadError("下载提前结束，已保留可续传的片段。")
                    if total is None and not has_hash and "chunked" not in response.headers.get("Transfer-Encoding", "").lower():
                        raise DownloadError("来源未提供可确认完整性的文件长度。")
        if not count or any(k in plan and checks[k].hexdigest() != plan[k] for k in checks):
            stream.truncate(offset)
            raise DownloadError("来源文件校验失败，本次内容未入库。")
        return count, checks["sha256"].hexdigest()

    def _publish(self, job, fd, plan, staging, digest, verify):
        final = _stat(fd, plan["name"])
        partial = _stat(fd, staging)
        if final and partial and not os.path.samestat(final, partial):
            raise DownloadError("目标目录出现同名文件，已保留原件和下载片段。")
        if not (final or partial):
            raise DownloadError("未找到已下载的视频文件。")
        name = plan["name"] if final else staging
        opened = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        with os.fdopen(opened, "rb") as stream:
            info = os.fstat(opened)
            if (not stat.S_ISREG(info.st_mode) or not os.path.samestat(info, final or partial) or
                    (verify and _digests(stream, {})["sha256"].hexdigest() != digest)):
                raise DownloadError("已下载文件与校验记录不一致。")
            if not final:
                unsupported = (errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS, errno.EXDEV, errno.EMLINK)
                try:
                    try:
                        os.link(staging, plan["name"], src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
                    except OSError as error:
                        if error.errno not in unsupported:
                            raise
                        _rename_noreplace(fd, staging, plan["name"])
                        partial = None  # Atomic rename already consumed the staging name.
                except FileExistsError:
                    raise DownloadError("目标目录出现同名文件，已保留原件和下载片段。") from None
                except OSError as error:
                    if error.errno in (*unsupported, errno.EINVAL):
                        raise DownloadError("此存储未提供防覆盖的原子入库操作，已保留完整下载，可重试。") from None
                    raise
            if partial:
                os.unlink(staging, dir_fd=fd)
            if stat.S_IMODE(info.st_mode) != 0o644:
                try:
                    os.fchmod(opened, 0o644)
                except OSError:
                    # Some FUSE mounts supply a fixed readable mode/ACL for every file.
                    if os.fstat(opened).st_mode & 0o444 != 0o444:
                        raise DownloadError("影片已保存，仍需设置影视库读取权限后重试。") from None
                if os.fstat(opened).st_mode & 0o444 != 0o444:
                    raise DownloadError("影片已保存，影视库尚未提供读取权限。")
            os.fsync(opened)
        _sync_directory(fd)
        self._update(job, status="completed", files_done=1, message="")
