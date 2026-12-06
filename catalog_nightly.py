"""Initialize empty discovery shelves and refresh providers each Shanghai evening."""

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, time, timedelta, timezone
import fcntl
import json
import logging
from pathlib import Path
from time import sleep

import discovery_refresh
import douban_refresh
import imdb_refresh
import iqiyi_catalog_refresh
import library


SHANGHAI = timezone(timedelta(hours=8))
UPDATE_AT = time(22)
STATUS_FILE = ".nightly-catalog.json"
BOOTSTRAP_RETRY = timedelta(hours=1)
SOURCE_SNAPSHOTS = {
    "netflix": ("netflix", "catalog.json"),
    "iqiyi": ("china", "iqiyi.json"),
    "douban": ("douban", "douban.json"),
    "douban-recent": ("china-douban", "douban_recent.json"),
    "imdb": ("imdb", "imdb.json"),
    "apple-movies": ("apple-movies", "apple_movies.json"),
    "tvmaze": ("tvmaze", "tvmaze.json"),
}
LOGGER = logging.getLogger(__name__)


def snapshot_rows(path):
    try:
        data = json.loads(path.read_bytes())
        return {row["id"]: row for group in ("movies", "series") for row in data[group]}
    except (OSError, ValueError, TypeError, KeyError):
        return {}


def refresh_imdb(output, bundled):
    cache = output.parent / ".imdb-refresh"
    cache.mkdir(exist_ok=True, parents=True)
    with ThreadPoolExecutor(max_workers=2) as worker:
        ratings_path, _ = worker.map(lambda name: imdb_refresh.download(cache, name), ("title.ratings", "title.basics"))
    day = datetime.fromtimestamp(ratings_path.stat().st_mtime, timezone.utc).date()
    groups = imdb_refresh.ranking(cache)
    previous = snapshot_rows(bundled / "imdb.json") | snapshot_rows(output)
    translated = snapshot_rows(bundled / "imdb_search.json")
    carry = ("title", "aliases", "poster", "poster_source", "poster_page")
    for row in groups["movie"] + groups["tv"]:
        if old := (previous.get(row["id"]) or translated.get(row["id"])):
            row.update({key: old[key] for key in carry if key in old})
        if not row.get("poster"):
            row["poster"] = f"https://images.metahub.space/poster/small/{row['id']}/img"
    imdb_refresh.save(groups, output, day)


def providers(output, bundled, live):
    from domestic_releases_refresh import refresh as refresh_domestic_releases
    from netflix_catalog_refresh import refresh as refresh_netflix

    netflix_previous = live / "catalog.json"
    if not netflix_previous.is_file():
        netflix_previous = bundled / "catalog.json"
    return {
        "apple-movies": lambda: discovery_refresh.refresh("apple", output),
        "tvmaze": lambda: discovery_refresh.refresh("tvmaze", output),
        "netflix": lambda: refresh_netflix(output / "catalog.json", previous=netflix_previous),
        "iqiyi": lambda: iqiyi_catalog_refresh.refresh(output / "iqiyi.json", previous=bundled / "iqiyi.json"),
        "douban": lambda: douban_refresh.refresh(output / "douban.json"),
        "douban-recent": lambda: refresh_domestic_releases(output / "douban_recent.json"),
        "imdb": lambda: refresh_imdb(output / "imdb.json", bundled),
    }


def read_status(path, day):
    try:
        value = json.loads(path.read_bytes())
        if isinstance(value.get("sources"), dict) and isinstance(value.get("start_day"), str):
            return value
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    return {"start_day": day, "scheduled_time": "22:00 Asia/Shanghai", "sources": {}}


def _bootstrap_due(name, entry, now, roots):
    if name not in SOURCE_SNAPSHOTS:
        return False
    try:
        attempt = datetime.fromisoformat(entry.get("bootstrap_at", ""))
        if attempt.tzinfo and now - attempt < BOOTSTRAP_RETRY:
            return False
    except (ValueError, TypeError):
        pass
    board, filename = SOURCE_SNAPSHOTS[name]
    return library._snapshot_key(board, filename, roots) is None


def run_due(output, now, tasks, snapshot_roots=None):
    local = now.astimezone(SHANGHAI)
    today = local.date().isoformat()
    evening = local.date() if local.time() >= UPDATE_AT else local.date() - timedelta(days=1)
    cycle = evening.isoformat()
    status_path = output / STATUS_FILE
    state = read_status(status_path, today)
    if not status_path.is_file():
        discovery_refresh.write(state, status_path)
    entries = state["sources"]
    roots = snapshot_roots if snapshot_roots is not None else (output,)
    pending = {}
    for name, refresh in tasks.items():
        entry = entries.get(name, {})
        nightly = cycle >= state["start_day"] and entry.get("cycle") != cycle
        bootstrap = _bootstrap_due(name, entry, local, roots)
        if nightly or bootstrap:
            pending[name] = (refresh, nightly, bootstrap)
    if not pending:
        return
    with ThreadPoolExecutor(max_workers=3) as pool:
        jobs = {pool.submit(refresh): name for name, (refresh, _, _) in pending.items()}
        for future in as_completed(jobs):
            name = jobs[future]
            _, nightly, bootstrap = pending[name]
            stamp = datetime.now(SHANGHAI).isoformat(timespec="seconds")
            entry = {**entries.get(name, {}), "checked_at": stamp}
            if nightly:
                entry["cycle"] = cycle
            if bootstrap:
                entry["bootstrap_at"] = local.isoformat(timespec="seconds")
            try:
                future.result()
            except Exception as error:
                entry.update(status="failed", error=type(error).__name__)
                LOGGER.warning("event=catalog_refresh_failed provider=%s cycle=%s cause=%s http=%s",
                               name, cycle, entry["error"],
                               getattr(error, "code", getattr(getattr(error, "response", None), "status_code", "-")))
            else:
                entry.update(status="ok", last_success=stamp)
                entry.pop("error", None)
            entries[name] = entry
            discovery_refresh.write(state, status_path)


def watch(output, bundled, live):
    output, bundled, live = map(Path, (output, bundled, live))
    output.mkdir(parents=True, exist_ok=True)
    with (output / ".nightly-catalog.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        tasks = providers(output, bundled, live)
        while True:
            try:
                run_due(output, datetime.now(SHANGHAI), tasks, (bundled, live, output))
            except OSError as error:
                LOGGER.warning("event=catalog_schedule_unavailable cause=%s errno=%s",
                               type(error).__name__, error.errno)
            sleep(30)
