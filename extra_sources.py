"""Expose narrowly scoped NAS download providers without exposing their credentials or URLs."""

from collections import OrderedDict
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, TimeoutError, wait
import hashlib
import logging
import re
from secrets import token_urlsafe
from threading import Event, Lock
import time

from transfers import DownloadError

LOGGER = logging.getLogger(__name__)


class ExtraError(ValueError):
    def __init__(self, message, status=400, *, field=None):
        super().__init__(message)
        self.status = status
        self.field = field


_LABELS = {"magnet": "磁力", "quark": "夸克"}
_ID = re.compile(r"[A-Za-z0-9:_-]{1,160}")
_KINDS = {"movie", "tv"}
_CANDIDATE_COUNT = 600
_CANDIDATE_TTL = 20 * 60
_FILE_LIMIT = 24
_SOURCE_READ_TIMEOUT = 20
_PROVIDER_READS = ThreadPoolExecutor(max_workers=12, thread_name_prefix="provider-search")
_JOB_READS = ThreadPoolExecutor(max_workers=4, thread_name_prefix="job-read")
_TRACKER_WORK = ThreadPoolExecutor(max_workers=2, thread_name_prefix="tracker")
_JOB_WAIT = 0.08
_JOB_FRESHNESS = 1.2


def _text(value, limit):
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())[:limit]


def _identifier(value):
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def _size(value):
    return value if type(value) is int and 0 < value < 10**16 else None


def _failure(error, fallback):
    if isinstance(error, ExtraError):
        return error
    if isinstance(error, DownloadError):
        return ExtraError(_text(str(error), 180) or fallback, 503)
    code = getattr(error, "status_code", None)
    if code in {400, 401, 403, 404, 409, 429, 502, 503}:
        return ExtraError(_text(str(error), 180) or fallback, code)
    return ExtraError(fallback, 503)


class ExtraReads:
    """Coalesce slow provider reads so a tunnel can poll without restarting them."""

    def __init__(self, wait=0.8):
        self.wait = wait
        self._lock = Lock()
        self._pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="source-read")
        self._requests = {}

    def poll(self, key, read, *, progressive=False):
        now = time.monotonic()
        with self._lock:
            self._requests = {item: entry for item, entry in self._requests.items()
                              if not entry[1].done() or now - entry[0] < 95}
            if key not in self._requests:
                if sum(not worker.done() for _, worker, _ in self._requests.values()) >= 8:
                    raise ExtraError("片源查询正忙，请稍后重试。", 429)
                if len(self._requests) >= 160:
                    expired = min((item for item, entry in self._requests.items() if entry[1].done()),
                                  key=lambda item: self._requests[item][0])
                    del self._requests[expired]
                snapshot = {"ready": Event()} if progressive else {}

                def publish(result):
                    with self._lock:
                        snapshot["latest"] = dict(result, pending=True)
                        snapshot["ready"].set()

                worker = self._pool.submit(read, publish) if progressive else self._pool.submit(read)
                if progressive:
                    worker.add_done_callback(lambda _: snapshot["ready"].set())
                self._requests[key] = (now, worker, snapshot)
            _, worker, snapshot = self._requests[key]
        if progressive and not worker.done():
            snapshot["ready"].wait(self.wait)
            if not worker.done():
                with self._lock:
                    return snapshot.get("latest")
        try:
            return worker.result(timeout=self.wait)
        except TimeoutError:
            if not worker.done():
                with self._lock:
                    return snapshot.get("latest")
            self._forget(key, worker)
            raise ExtraError("片源服务超时，请重试。", 503) from None
        except (OSError, ValueError, RuntimeError):
            self._forget(key, worker)
            raise

    def _forget(self, key, worker):
        with self._lock:
            if key in self._requests and self._requests[key][1] is worker:
                del self._requests[key]


class ExtraSources:
    def __init__(self, *, magnet_search=None, magnet_download=None, quark=None, prowlarr=None):
        self.searchers = [(mode, label, provider) for mode, label, provider in (
            ("magnet", "PanSou", magnet_search), ("magnet", "Prowlarr", prowlarr), ("quark", "夸克", quark),
        ) if provider is not None]
        self.downloaders = {"magnet": magnet_download, "quark": quark}
        self._lock = Lock()
        self._candidates = OrderedDict()
        self._last_jobs = {mode: [] for mode in _LABELS}
        self._job_reads = {}
        self._job_updated = {}
        self._job_failures = {}
        self._tracker_actions = {}

    @classmethod
    def configured(cls, config):
        magnet_search = magnet_download = quark = prowlarr = None
        if config["PANSOU_URL"] or config["NATIVE_DOWNLOAD_BIN"]:
            from magnet import MagnetSources, NativeDownloads
            if config["PANSOU_URL"]:
                magnet_search = MagnetSources(config["PANSOU_URL"])
            if config["NATIVE_DOWNLOAD_BIN"]:
                magnet_download = NativeDownloads(config["DATA_DIR"], config["MOVIES_DIR"], config["TV_DIR"],
                                                  executable=config["NATIVE_DOWNLOAD_BIN"],
                                                  profile=config["NATIVE_DOWNLOAD_PROFILE"],
                                                  cli_home=config["NATIVE_DOWNLOAD_HOME"] or None,
                                                  native_movies=config["NATIVE_MOVIES"],
                                                  native_tv=config["NATIVE_TV"], owner_id=config["NATIVE_OWNER_ID"])
        if config["PROWLARR_URL"] and config["PROWLARR_PROVIDER_FILE"]:
            from prowlarr import ProwlarrSources
            prowlarr = ProwlarrSources(config["PROWLARR_URL"], config["PROWLARR_PROVIDER_FILE"])
        if config["QUARK_BRIDGE_SOCKET"]:
            from quark_bridge import QuarkBridge
            quark = QuarkBridge(config["QUARK_BRIDGE_SOCKET"])
        return cls(magnet_search=magnet_search, magnet_download=magnet_download, quark=quark, prowlarr=prowlarr)

    def start(self):
        if self.downloaders["magnet"]:
            self.downloaders["magnet"].start()

    def _register(self, mode, card):
        if not isinstance(card, dict) or not _identifier(card.get("id")):
            return None
        title = _text(card.get("title"), 220)
        if not title:
            return None
        token = token_urlsafe(21)
        public = dict(id=token, title=title, mode=mode, source=_text(card.get("source"), 45) or _LABELS[mode],
                      kind=card.get("kind") if card.get("kind") in ("movie", "tv") else "",
                      quality=_text(card.get("quality"), 70), size=_size(card.get("size")))
        entry = {"mode": mode, "card": card, "files": set(), "expires": time.monotonic() + _CANDIDATE_TTL}
        with self._lock:
            self._candidates[token] = entry
            while len(self._candidates) > _CANDIDATE_COUNT:
                self._candidates.popitem(last=False)
        return public

    def _candidate(self, token):
        with self._lock:
            entry = self._candidates.get(token) if _identifier(token) else None
            if entry and entry["expires"] > time.monotonic():
                return entry
        raise ExtraError("这个结果已过期，请重新查找片源。", 404)

    def search(self, query, kind, work, *, publish=None):
        year = work.get("year") if work else None
        available = {mode: False for mode in _LABELS}
        seen = {mode: set() for mode in _LABELS}
        warnings, results = [], []
        pending = {}
        for mode, label, searcher in self.searchers:
            available[mode] = True
            options = {"kind": kind, "work": work} if mode == "magnet" else {}
            pending[_PROVIDER_READS.submit(searcher.search, query, **options)] = (mode, label)

        def collect(future, mode, label):
            try:
                candidates = future.result()
                if not isinstance(candidates, list):
                    raise ExtraError("片源服务响应异常，请稍后再试。", 502)
            except (OSError, ValueError, RuntimeError) as error:
                warnings.append(str(_failure(error, f"{label}片源暂时不可用。")))
                return
            for card in candidates[:30]:
                if not isinstance(card, dict) or not _identifier(card.get("id")) or card["id"] in seen[mode]:
                    continue
                if kind and card.get("kind") in ("movie", "tv") and card["kind"] != kind:
                    continue
                if year and card.get("year") and str(card["year"]) != str(year):
                    continue
                stored = self._register(mode, card)
                if stored:
                    seen[mode].add(card["id"])
                    results.append(stored)

        deadline = time.monotonic() + _SOURCE_READ_TIMEOUT
        if publish is None:
            done, _ = wait(pending, timeout=_SOURCE_READ_TIMEOUT)
            for future in [future for future in pending if future in done]:
                collect(future, *pending.pop(future))
        while pending and publish is not None:
            done, _ = wait(pending, timeout=max(0, deadline - time.monotonic()), return_when=FIRST_COMPLETED)
            if not done:
                break
            for future in [future for future in pending if future in done]:
                collect(future, *pending.pop(future))
            if pending:
                publish(dict(results=results.copy(), warnings=warnings.copy(), available=available))
        for future, (_, label) in pending.items():
            future.cancel()
            warnings.append(f"{label} 响应超时，可稍后重试。")
        return dict(results=results, warnings=warnings, available=available)

    def files(self, token):
        entry = self._candidate(token)
        if entry["mode"] != "quark" or not self.downloaders["quark"]:
            raise ExtraError("只有夸克分享可以查看文件列表。")
        try:
            files = self.downloaders["quark"].files(entry["card"]["id"])
        except (OSError, ValueError, RuntimeError) as error:
            raise _failure(error, "暂时无法读取这个夸克分享。") from None
        if not isinstance(files, list):
            raise ExtraError("夸克没有返回有效的文件列表。", 502)
        output = []
        for row in files[:500]:
            if isinstance(row, dict) and _identifier(row.get("id")) and _text(row.get("name"), 240):
                output.append(dict(id=row["id"], name=_text(row["name"], 240), size=_size(row.get("size")),
                                   path=_text(row.get("path"), 300)))
        with self._lock:
            entry["files"] = {row["id"] for row in output}
        return output

    def register(self, url, title):
        adapter = self.downloaders["quark"]
        if not adapter:
            raise ExtraError("夸克解析尚未连接。", 503)
        try:
            card = adapter.register(url, title)
        except (OSError, ValueError, RuntimeError) as error:
            raise _failure(error, "暂时无法读取这个夸克分享。") from None
        result = self._register("quark", card)
        if not result:
            raise ExtraError("夸克没有返回有效的分享。", 502)
        return result

    def enqueue(self, token, kind, files):
        if kind not in _KINDS or not isinstance(files, list) or len(files) > _FILE_LIMIT:
            raise ExtraError("请选择保存目录，一次最多加入 24 个文件。")
        entry = self._candidate(token)
        mode, card = entry["mode"], entry["card"]
        adapter = self.downloaders[mode]
        if adapter is None:
            raise ExtraError(f"{_LABELS[mode]}下载暂未连接。", 503)
        if mode == "quark":
            if not files or not all(_identifier(value) and value in entry["files"] for value in files):
                raise ExtraError("请从已解析的分享中选择要下载的文件。")
            selection = sorted(set(files))
        elif files:
            raise ExtraError("磁力任务的文件清单由极空间下载器读取。")
        else:
            selection = []
        key = hashlib.sha256("\0".join([mode, card["id"], kind, *selection]).encode()).hexdigest()
        try:
            if mode == "quark":
                jobs = adapter.enqueue(card["id"], selection, kind, key)
            else:
                jobs = [adapter.enqueue(card, kind, key)]
        except (OSError, ValueError, RuntimeError) as error:
            raise _failure(error, f"{_LABELS[mode]}下载提交失败，请稍后重试。") from None
        if not isinstance(jobs, list) or not jobs or any(not isinstance(job, dict) for job in jobs):
            raise ExtraError("下载服务未确认接收任务，请查看下载队列。", 502)
        return [{**job, "mode": mode} for job in jobs]

    def _load_jobs(self, mode, adapter):
        failure = None
        try:
            fetched = adapter.jobs()
            if not isinstance(fetched, list) or any(
                    not isinstance(job, dict) or not _identifier(job.get("job_id")) for job in fetched):
                raise ValueError("Invalid job list")
            entries = [{**job, "mode": mode} for job in fetched]
        except Exception as error:
            failure = type(error).__name__
        with self._lock:
            previous = self._job_failures.get(mode)
            if failure:
                self._job_failures[mode] = failure
            else:
                self._job_failures.pop(mode, None)
                self._last_jobs[mode] = entries
            self._job_updated[mode] = time.monotonic()
        if failure and failure != previous:
            LOGGER.warning("event=provider_jobs_stale provider=%s cause=%s", mode, failure)
        elif previous and not failure:
            LOGGER.warning("event=provider_jobs_recovered provider=%s", mode)

    def jobs(self):
        reads = []
        with self._lock:
            now = time.monotonic()
            for mode, adapter in self.downloaders.items():
                if adapter is None or now - self._job_updated.get(mode, -float("inf")) < _JOB_FRESHNESS:
                    continue
                worker = self._job_reads.get(mode)
                if worker is None or worker.done():
                    worker = self._job_reads[mode] = _JOB_READS.submit(self._load_jobs, mode, adapter)
                reads.append(worker)
        _, pending = wait(reads, timeout=_JOB_WAIT)
        with self._lock:
            return [job for entries in self._last_jobs.values() for job in entries], bool(pending), sorted(self._job_failures)

    def retry(self, job_id):
        mode, _, _ = job_id.partition(":")
        if job_id.startswith("native-"):
            mode = "magnet"
        if not _identifier(job_id) or mode not in self.downloaders or self.downloaders[mode] is None:
            raise ExtraError("找不到这个任务。", 404)
        try:
            job = self.downloaders[mode].retry(job_id)
        except KeyError:
            raise ExtraError("找不到这个任务。", 404) from None
        except (OSError, ValueError, RuntimeError) as error:
            raise _failure(error, "暂时无法重试这个任务。") from None
        return {**job, "mode": mode}

    def _tracker_result(self, adapter, job_id, enabled):
        try:
            return adapter.tracker(job_id, enabled)
        finally:
            with self._lock:
                self._job_updated.pop("magnet", None)

    def tracker(self, job_id, enabled=None):
        adapter = self.downloaders["magnet"]
        if not re.fullmatch(r"native-[a-f0-9]{32}", job_id) or adapter is None:
            raise ExtraError("找不到这个磁力任务。", 404)
        now = time.monotonic()
        with self._lock:
            self._tracker_actions = {key: action for key, action in self._tracker_actions.items()
                                     if not action[1].done() or now - action[2] < 90}
            operation = self._tracker_actions.get(job_id)
            if operation and operation[0] != enabled:
                if operation[1].done():
                    operation = None
                elif enabled is not None:
                    raise ExtraError("这条磁力任务的 Tracker 正在同步，请稍后再试。", 409)
            if operation is None:
                if sum(not action[1].done() for action in self._tracker_actions.values()) >= 8:
                    raise ExtraError("Tracker 查询正忙，请稍后再试。", 429)
                worker = _TRACKER_WORK.submit(self._tracker_result, adapter, job_id, enabled)
                operation = self._tracker_actions[job_id] = (enabled, worker, now)
            worker = operation[1]
        try:
            return worker.result(timeout=0.8)
        except TimeoutError as error:
            if not worker.done():
                return None
            raise _failure(error, "极空间暂时无法同步 Tracker。") from None
        except KeyError:
            raise ExtraError("找不到这个磁力任务。", 404) from None
        except (OSError, ValueError, RuntimeError) as error:
            raise _failure(error, "极空间暂时无法同步 Tracker。") from None
        finally:
            if worker.done() and operation[0] == enabled:
                with self._lock:
                    if self._tracker_actions.get(job_id) is operation:
                        del self._tracker_actions[job_id]
