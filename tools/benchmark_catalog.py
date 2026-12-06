"""Measure distinct title queries with synthetic provider snapshots.

Run from the repository root: python tools/benchmark_catalog.py --baseline 6b21ab0
"""

import argparse
import hashlib
import json
import math
import multiprocessing
from pathlib import Path
import random
import resource
import statistics
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter

ROOT = Path(__file__).resolve().parents[1]
IMDB = "https://developer.imdb.com/non-commercial-datasets/"
SYLLABLES = "山 水 岛 城 南 北 春 秋 星 光 雨 雾 夏 冬 江 海 旧 花 梦 歌 剑 边 冷 暖 密 巷 红 蓝 风 云".split()
WORDS = "eastern northern horizon running ground rivers seasons ceremony forever mountain valley bridge spirit lovely waiting silence ocean desert center future velvet passage flowers family winter".split()


def records(rng, count, offset, kind):
    for index in range(count):
        identifier = f"tt{offset + index:08}"
        title = "".join(rng.sample(SYLLABLES, 4))
        original = " ".join(rng.sample(WORDS, 3))
        yield {"id": identifier, "title": f"{title} {index}", "type": kind,
               "aliases": [f"{original} {index}"], "original_title": original,
               "release_date": "2026-11-15" if index % 20 == 0 else "2024-06-06",
               "year": str(1980 + index % 45), "genres": ["Sci-Fi", "Mystery"] if index % 3 else ["History"],
               "rating": 6 + index % 40 / 10, "url": f"https://www.imdb.com/title/{identifier}/"}


def generate(target):
    rng = random.Random(17)
    movies = list(records(rng, 11_000, 96_000_000, "movie"))
    series = list(records(rng, 6000, 97_000_000, "tv"))
    archive = list(records(rng, 4700, 98_000_000, "movie"))
    charts = {"imdb_search.json": (movies, series), "imdb.json": (movies[::150], series[::150]),
              "chinese_catalog.json": (archive, series[::2])}
    for file_name, (movie_rows, tv_rows) in charts.items():
        (target / file_name).write_text(json.dumps(
            {"source": "IMDb", "source_url": IMDB, "as_of": "2026-12-06",
             "movies": movie_rows, "series": tv_rows}, ensure_ascii=False), encoding="utf-8")
    examples = rng.sample(movies, 120)
    return {
        "specific title": [("all", row["title"]) for row in examples],
        "partial title": [("all", row["title"][:4]) for row in examples],
        "IMDb ID": [("all", row["id"]) for row in examples],
        "short or common title": [("all", f"{left}{right}") for left in SYLLABLES[:10] for right in SYLLABLES[11:23]],
        "Chinese catalog page": [("china", "")] * 120,
    }


def measure(result, source, target, cases):
    import types

    library = types.ModuleType("benchmark_library")
    library.__file__ = str(ROOT / "library.py")
    exec(compile(source, library.__file__, "exec"), vars(library))
    library.BUNDLED = target / "unused"
    library.LIVE = target / "unused"
    library.IMDB_UPDATED = target
    check = hashlib.sha256()

    started = perf_counter()
    library.items("new-releases")
    print(f"  first homepage {1000 * (perf_counter() - started):.2f} ms")
    started = perf_counter()
    library.items("all", "独一无二")
    print(f"  first title query {1000 * (perf_counter() - started):.2f} ms")
    for label, queries in cases.items():
        times = []
        for index, (board, query) in enumerate(queries):
            started = perf_counter()
            output = library.items(board, query, page=1 + index % 4 if not query else 1, limit=24)
            times.append(1000 * (perf_counter() - started))
            check.update(json.dumps(output, sort_keys=True).encode())
        p95 = sorted(times)[math.ceil(len(times) * 0.95) - 1]
        print(f"  {label:26} p50 {statistics.median(times):7.3f} ms  p95 {p95:7.3f} ms")
    scale = 1024**2 if sys.platform == "darwin" else 1024
    print(f"  peak process RSS {resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / scale:.1f} MiB")
    result.send(check.digest())


def isolated_measure(source, target, cases):
    context = multiprocessing.get_context("spawn")
    receiver, sender = context.Pipe(duplex=False)
    try:
        worker = context.Process(target=measure, args=(sender, source, target, cases))
        worker.start()
        worker.join()
        if worker.exitcode:
            raise SystemExit("Catalog benchmark worker failed.")
        return receiver.recv()
    finally:
        receiver.close()
        sender.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--baseline", help="Git ref for an optional baseline comparison")
    args = parser.parse_args()
    current = (ROOT / "library.py").read_bytes()
    with TemporaryDirectory() as temporary:
        target = Path(temporary)
        cases = generate(target)
        if args.baseline:
            old = subprocess.check_output(["git", "show", f"{args.baseline}:library.py"], cwd=ROOT)
            print(f"{args.baseline}:", flush=True)
            baseline = isolated_measure(old, target, cases)
        print("working tree:", flush=True)
        actual = isolated_measure(current, target, cases)
        if args.baseline and actual != baseline:
            raise SystemExit("Catalog responses differ from the baseline fixture.")


if __name__ == "__main__":
    main()
