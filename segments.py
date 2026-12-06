"""Closed HTTP ranges and durable byte positions for a single direct-pick video."""
from concurrent.futures import FIRST_COMPLETED, wait
from contextlib import ExitStack, contextmanager, nullcontext
from itertools import islice
import logging
import os
import re
import threading
import time

import requests
from transfers import (BASE_HEADERS, CHUNK, DownloadError, OriginStatus, _digests, _number,
                       _resource_key, _response, _response_size, _validator)

MIN_BYTES = 4 * 1024**2
INITIAL_CONNECTIONS = 36
MIN_LANE_BYTES = 768 * 1024
TARGET_PART_BYTES = 8 * 1024**2
MAX_PARTS = 288
CHECKPOINT_INTERVAL = 0.75
NO_RANGES = {400, 403, 405, 416, 501}
BUSY = {408, 425, 429, 500, 502, 503, 504}
MAX_INLINE_BACKOFF = 15
logger = logging.getLogger(__name__)


class SingleStream(Exception):
    """The range cannot safely be combined with the other staged bytes."""


def install(db):
    db.execute("""CREATE TABLE IF NOT EXISTS range_files
                  (job_id TEXT PRIMARY KEY,total INTEGER NOT NULL,prefix INTEGER NOT NULL,
                   validator TEXT NOT NULL,needs_full INTEGER NOT NULL DEFAULT 0,
                   origin_key TEXT NOT NULL DEFAULT '')""")
    columns = {row[1] for row in db.execute("PRAGMA table_info(range_files)")}
    if "needs_full" not in columns:
        db.execute("ALTER TABLE range_files ADD COLUMN needs_full INTEGER NOT NULL DEFAULT 0")
    if "origin_key" not in columns:
        db.execute("ALTER TABLE range_files ADD COLUMN origin_key TEXT NOT NULL DEFAULT ''")
    db.execute("""CREATE TABLE IF NOT EXISTS range_parts
                  (job_id TEXT NOT NULL,start INTEGER NOT NULL,stop INTEGER NOT NULL,pos INTEGER NOT NULL,
                   PRIMARY KEY(job_id,start))""")


def has_layout(queue, job):
    with queue.db() as db:
        return db.execute("SELECT 1 FROM range_files WHERE job_id=?", (job["job_id"],)).fetchone() is not None


@contextmanager
def _get(queue, job, plan, headers, *, session=None):
    with (queue.session_factory() if session is None else nullcontext(session)) as client:
        client.trust_env = False
        with _response(client, queue.provider, job, plan["url"], {**BASE_HEADERS, **headers}) as response:
            with queue.connection(job):
                yield response


def _range(response, start, stop, expected):
    if response.status_code == 200:
        raise SingleStream("range_ignored")
    match = re.fullmatch(r"bytes ([0-9]{1,18})-([0-9]{1,18})/([0-9]{1,18})",
                         response.headers.get("Content-Range", ""), re.I)
    length = _number(response.headers.get("Content-Length"))
    if not match:
        raise DownloadError("来源未返回有效的分段范围。")
    first, last, total = map(int, match.groups())
    if (first != start or last + 1 != stop or stop > total or
            (length is not None and length != stop - start) or (expected is not None and total != expected)):
        raise DownloadError("来源返回的分段位置或长度不一致，已保留已有进度。")
    return total


def _version(headers, stored):
    if not stored:
        return True
    field = "ETag" if stored.startswith('"') else "Last-Modified"
    return headers.get(field) == stored


def _has_digest(plan):
    return any(plan.get(key) for key in ("sha256", "sha1", "md5"))


def _write(fd, data, offset):
    view = memoryview(data)
    while view:
        written = os.pwrite(fd, view, offset)
        if written <= 0:
            raise OSError("pwrite did not advance")
        offset += written
        view = view[written:]


class Parts:
    def __init__(self, queue, job, plan, stream, total, prefix, validator, origin_key, rows):
        self.queue, self.job, self.plan = queue, job, plan
        self.stream, self.fd = stream, stream.fileno()
        self.total, self.prefix, self.validator = total, prefix, validator
        self.origin_key = origin_key
        self.rows = [list(row) for row in rows]  # [start, stop-exclusive, next byte to request]
        self.positions = [r[2] for r in self.rows]
        self.lock = threading.Lock()
        self.last_sync = time.monotonic()
        bound = prefix
        length = os.fstat(self.fd).st_size
        for start, stop, pos in self.rows:
            if start != bound or not start <= pos <= stop or start >= stop or (pos > start and pos > length):
                raise DownloadError("分段进度与本地文件不一致，已保留现有文件。")
            bound = stop
        if prefix < 0 or prefix > length or bound != total or length > total:
            raise DownloadError("下载记录与本地长度不一致，已保留现有文件。")

    def save(self, force=False):
        now = time.monotonic()
        if not force and now - self.last_sync < CHECKPOINT_INTERVAL:
            return
        with self.lock:
            snapshot = [r[2] for r in self.rows]
        changed = [(pos, self.job["job_id"], row[0])
                   for row, pos, old in zip(self.rows, snapshot, self.positions) if old != pos]
        if changed:
            # Snapshot first. Only advertise positions whose pwrite has returned and whose data we synced.
            os.fsync(self.fd)
            covered = self.prefix + sum(pos - row[0] for row, pos in zip(self.rows, snapshot))
            with self.queue.connection_lock:
                current, peak = self.queue.live.get(self.job["job_id"], (0, 0))
            with self.queue.db() as db:
                db.executemany("UPDATE range_parts SET pos=? WHERE job_id=? AND start=?", changed)
                db.execute("""UPDATE jobs SET downloaded_bytes=?,updated_at=?,active_connections=?,
                              peak_connections=MAX(peak_connections,?) WHERE job_id=?""",
                           (covered, time.time(), current, peak, self.job["job_id"]))
            self.positions = snapshot
        self.last_sync = now

    def put(self, row, data):
        _write(self.fd, data, row[2])
        with self.lock:
            row[2] += len(data)

    def one(self, row, cancel, session):
        start, stop = row[2], row[1]
        headers = {"Range": f"bytes={start}-{stop - 1}"}
        if self.validator:
            headers["If-Range"] = self.validator
        with _get(self.queue, self.job, self.plan, headers, session=session) as response:
            _range(response, start, stop, self.total)
            if self.origin_key and _resource_key(response) != self.origin_key:
                raise SingleStream("resource_changed")
            if not _version(response.headers, self.validator):
                raise DownloadError("来源文件版本已变化，已保留原有分段。")
            last = b""
            for chunk in response.iter_content(CHUNK):
                if cancel.is_set():
                    return
                if not chunk:
                    continue
                if last or row[2] + len(chunk) > stop:
                    with self.lock:
                        row[2] = start
                    raise DownloadError("来源返回了超出分段范围的数据。")
                if row[2] + len(chunk) == stop:
                    last = chunk  # Only mark the segment complete after a clean end of the HTTP body.
                else:
                    self.put(row, chunk)
            if not last:
                raise DownloadError("分段下载提前结束，可重试继续。")
            self.put(row, last)

    def full(self, reason):
        # A single consistent GET can verify everything previously committed and fill the gaps.
        logger.warning("download_full_fallback job_id=%s reason=%s", self.job["job_id"], reason)
        self.queue._update(self.job, connection_limit=1)
        with self.queue.db() as db:
            db.execute("UPDATE range_files SET needs_full=1 WHERE job_id=?", (self.job["job_id"],))
        before = [row[2] for row in self.rows]
        try:
            self.compare_full()
        except BaseException:
            # A later durable span might still conflict. Keep only pre-existing receipts until
            # the entire response has been compared. The origin is no longer serving ranges.
            for row, pos in zip(self.rows, before):
                row[2] = pos
            raise
        self.save(force=True)
        with self.queue.db() as db:
            db.execute("UPDATE range_files SET needs_full=0 WHERE job_id=?", (self.job["job_id"],))

    def compare_full(self):
        with _get(self.queue, self.job, self.plan, {}) as response:
            _response_size(response, 0, self.total)
            if not _version(response.headers, self.validator):
                raise DownloadError("来源文件版本已变化，已保留原有分段。")
            i, offset = 0, 0
            for chunk in response.iter_content(CHUNK):
                if offset + len(chunk) > self.total:
                    raise DownloadError("来源返回的数据超过预期长度。")
                view = memoryview(chunk)
                while view:
                    row = None if offset < self.prefix else self.rows[i]
                    durable = self.prefix if row is None else row[2]
                    if offset < durable:
                        size = min(len(view), durable - offset)
                        if os.pread(self.fd, size, offset) != view[:size]:
                            raise DownloadError("来源与本地已下载的内容不一致，原有分段已保留。")
                    else:
                        size = min(len(view), row[1] - offset)
                        self.put(row, view[:size])
                    offset += size
                    view = view[size:]
                    if row is not None and offset == row[1]:
                        i += 1
            if offset != self.total:
                raise DownloadError("来源提前结束，可重试继续下载。")

    def _parallel_round(self, missing, ceiling, ramp):
        lanes = min(INITIAL_CONNECTIONS, ceiling) if ramp else ceiling
        self.queue._update(self.job, connection_limit=lanes)
        cancel = threading.Event()
        fallback, busy, failure, retry_at = "", False, None, 0
        remaining = iter(missing)
        workers = threading.local()
        start_lock = threading.Lock()
        pending = set()
        completed, since_increase = 0, 0
        with ExitStack() as sessions:
            def fetch(row):
                with start_lock:
                    if cancel.is_set():
                        return
                if not hasattr(workers, "session"):
                    client = self.queue.session_factory()
                    with self.lock:
                        workers.session = sessions.enter_context(client)
                workers.session.cookies.clear()
                self.one(row, cancel, workers.session)

            def refill():
                for row in islice(remaining, lanes - len(pending)):
                    with start_lock:
                        try:
                            pending.add(self.queue.range_pool.submit(fetch, row))
                        except RuntimeError as error:
                            # The executor may have queued a work item before failing to start a thread.
                            cancel.set()
                            raise DownloadError("目前可用的下载连接不足，已保留进度，请稍后继续。") from error

            try:
                refill()
                while pending:
                    ended, pending = wait(pending, timeout=CHECKPOINT_INTERVAL, return_when=FIRST_COMPLETED)
                    for result in ended:
                        try:
                            result.result()
                            completed += 1
                            since_increase += 1
                        except SingleStream as exc:
                            fallback = fallback or str(exc)
                            cancel.set()
                        except OriginStatus as exc:
                            if exc.status in NO_RANGES:
                                fallback = fallback or f"http_{exc.status}"
                                cancel.set()
                            elif exc.status in BUSY:
                                busy = True
                                retry_at = max(retry_at, exc.retry_at)
                            else:
                                failure = exc
                        except requests.ConnectionError:
                            busy = True
                        except Exception as exc:
                            failure = exc
                    self.save()
                    if not (fallback or busy or failure):
                        outstanding = len(missing) - completed
                        if lanes < min(ceiling, outstanding) and since_increase >= max(4, lanes // 4):
                            lanes = min(lanes * 2, ceiling, outstanding)
                            self.queue._update(self.job, connection_limit=lanes)
                            since_increase = 0
                        refill()
            finally:
                cancel.set()
                for future in pending:
                    future.cancel()
                wait(pending)
        if failure:
            raise failure
        return fallback, busy, retry_at, lanes

    def parallel(self):
        limit, delay, serial_retries = self.queue.max_connections, 0.25, 0
        while missing := [row for row in self.rows if row[2] < row[1]]:
            fallback, busy, retry_at, lanes = self._parallel_round(missing, min(limit, len(missing)), delay == 0.25)
            if busy:
                backoff = max(delay, retry_at - time.monotonic())
                if backoff > MAX_INLINE_BACKOFF or (lanes == 1 and serial_retries >= 3):
                    raise DownloadError("来源暂时限制下载频率，已保留收到的分段，稍后可以继续。")
                self.save(force=True)
                time.sleep(backoff)
                delay = min(2, delay * 2)
                if lanes == 1:
                    serial_retries += 1
                with self.queue.connection_lock:
                    _, accepted = self.queue.live.get(self.job["job_id"], (0, 0))
                # Start from a proven active connection count if the origin accepted fewer lanes.
                limit = max(1, min(lanes // 2, accepted if accepted > 1 else lanes))
            if fallback:
                self.full(fallback)
                return


def receive(queue, job, plan, stream, isolate):
    """Return verified (size, SHA-256), or None for the existing contiguous stream implementation."""
    key = job["job_id"]
    hashed = _has_digest(plan)
    expected = plan["size"] if plan["size"] is not None else job["total_bytes"]
    length = os.fstat(stream.fileno()).st_size
    with queue.db() as db:
        layout = db.execute("SELECT total,prefix,validator,needs_full,origin_key FROM range_files WHERE job_id=?", (key,)).fetchone()
        rows = db.execute("SELECT start,stop,pos FROM range_parts WHERE job_id=? ORDER BY start", (key,)).fetchall()
    if layout:
        total, prefix, validator, needs_full, origin_key = layout
        if expected is not None and expected != total:
            raise DownloadError("来源文件长度已变化，已保留原有分段。")
        isolate()
    else:
        if expected is not None and (expected - length < MIN_BYTES or length > expected):
            return None
        if length and not (job["validator"] or hashed):
            return None
        try:
            with _get(queue, job, plan, {"Range": "bytes=0-0"}) as response:
                total = _range(response, 0, 1, expected)
                validator = _validator(response.headers)
                if (job["validator"] and not _version(response.headers, job["validator"])) or (
                        not hashed and not validator.startswith('"')) or total - length < MIN_BYTES:
                    return None
                origin_key = _resource_key(response)
                if length and job["origin_key"] != origin_key:
                    origin_key = ""
                body = response.iter_content(2)
                if len(next(body, b"")) != 1 or next(body, b""):
                    raise DownloadError("来源未按声明返回探测字节。")
        except OriginStatus as exc:
            if exc.status in BUSY:
                raise DownloadError("来源暂时限制下载频率，稍后可以重试。") from exc
            return None
        except (SingleStream, requests.RequestException):
            return None
        prefix, needs_full = length, False
        remaining = total - prefix
        lanes = min(queue.max_connections, (remaining + MIN_LANE_BYTES - 1) // MIN_LANE_BYTES)
        part_limit = max(MAX_PARTS, 2 * queue.max_connections)
        parts = min(part_limit, (remaining + TARGET_PART_BYTES - 1) // TARGET_PART_BYTES)
        count = max(lanes, parts)
        boundaries = [prefix + remaining * i // count for i in range(count + 1)]
        rows = [(a, b, a) for a, b in zip(boundaries, boundaries[1:])]
        # Hide the staging file from older downloaders before the first noncontiguous write. Then
        # record the byte layout. A crash at either boundary leaves the legacy prefix recoverable.
        isolate()
        os.fsync(stream.fileno())
        with queue.db() as db:
            db.execute("INSERT INTO range_files(job_id,total,prefix,validator,origin_key) VALUES(?,?,?,?,?)",
                       (key, total, prefix, validator, origin_key))
            db.executemany("INSERT INTO range_parts VALUES(?,?,?,?)", ((key, *row) for row in rows))
            db.execute("UPDATE jobs SET total_bytes=?,downloaded_bytes=?,validator=? WHERE job_id=?",
                       (total, prefix, validator, key))
    parts = Parts(queue, job, plan, stream, total, prefix, validator, "" if hashed else origin_key, rows)
    try:
        if needs_full or (not hashed and (not origin_key or not validator.startswith('"'))):
            parts.full("resume_full" if needs_full else "unverified_legacy_receipts")
        else:
            parts.parallel()
    finally:
        parts.save(force=True)
    if any(pos != stop for _, stop, pos in parts.rows) or os.fstat(parts.fd).st_size != total:
        raise DownloadError("还有分段尚未下载完成，可重试继续。")
    checks = _digests(stream, plan)
    if any(name in plan and checks[name].hexdigest() != plan[name] for name in checks):
        # Even the provider cannot identify the bad block from a whole-file hash. Leave bytes in place,
        # invalidate only the range receipts; the next attempt overwrites every untrusted byte.
        with queue.db() as db:
            db.execute("UPDATE range_parts SET pos=start WHERE job_id=?", (key,))
            if prefix:
                db.execute("UPDATE range_parts SET start=0,pos=0 WHERE job_id=? AND start=?", (key, prefix))
                db.execute("UPDATE range_files SET prefix=0 WHERE job_id=?", (key,))
            db.execute("UPDATE jobs SET downloaded_bytes=0 WHERE job_id=?", (key,))
        raise DownloadError("来源文件完整性校验失败，重试将重新获取内容。")
    return total, checks["sha256"].hexdigest()
