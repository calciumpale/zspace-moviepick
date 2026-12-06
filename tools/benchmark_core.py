"""Measure queue and direct-link matching with synthetic rows on the local machine."""

import argparse
import json
from pathlib import Path
from statistics import median, quantiles
import sys
from tempfile import TemporaryDirectory
from time import perf_counter, time


def measure(label, samples, run, check):
    durations = []
    for sample in range(samples):
        start = perf_counter()
        result = run()
        durations.append((perf_counter() - start) * 1000)
        check(sample, result)
    p95 = quantiles(durations, n=20, method="inclusive")[18]
    print(f"{label}: p50={median(durations):.3f} ms p95={p95:.3f} ms")


def benchmark_queue(queue):
    with queue.db() as db:
        db.executemany("""INSERT INTO jobs (job_id,id,kind,title,status,created_at,updated_at)
                          VALUES (?,?,?,'sample',?,?,100)""",
                       ((str(i), str(i), "movie", "completed" if i < 199_800 else "queued", i)
                        for i in range(200_000)))
        db.executemany("INSERT INTO hits VALUES(?,?,?,?)",
                       ((f"old:{i}", "movie", "sample", i + 10**12) for i in range(200_000)))

    def check_claim(index, job):
        assert job["id"] == str(199_800 + index)

    def check_list(_, jobs):
        assert len(jobs) == 100 and jobs[0]["id"] == "199999"

    measure("queue claim", 100, queue._claim, check_claim)
    measure("latest queue jobs", 100, queue.jobs, check_list)
    measure("purge expired hits", 100, lambda: queue.record_hits([]), lambda *_: None)


def benchmark_matcher(matcher, *, clustered):
    def year(index):
        return 2026 if clustered else 1970 + index % 57

    cards = [{"id": f"source:{i}", "kind": "movie", "year": year(i), "title": f"合成相同片名 {i:05}"}
             for i in range(400)]
    works = [{"id": f"catalog:{i}", "kind": "movie", "year": year(i),
              "title": f"合成{'相同' if i % 50 == 0 else '不同'}片名 {i:05}"} for i in range(5_000)]
    expiry = time() + 3600
    with matcher.queue.db() as db:
        db.executemany("INSERT OR REPLACE INTO direct_checks VALUES (?,?,?)",
                       ((card["id"], json.dumps(card), expiry) for card in cards))

    def check(_, matched):
        assert matched == {f"catalog:{i}" for i in range(0, 400, 50)}

    label = "direct-link match, same year" if clustered else "direct-link match, spread over 57 years"
    measure(label, 7, lambda: matcher.verified_metadata(works), check)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path(__file__).resolve().parents[1],
                        help="Checked-out baseline or candidate source tree, with dependencies installed")
    parser.add_argument("--only", choices=("matcher", "queue"))
    options = parser.parse_args()
    sys.path.insert(0, str(options.source.resolve()))
    from matches import Matcher
    from transfers import Queue

    with TemporaryDirectory() as temporary:
        root = Path(temporary)
        queue = Queue(root / "db", root / "movies", root / "tv", object(), max_connections=1)
        if options.only != "matcher":
            benchmark_queue(queue)
        if options.only != "queue":
            matcher = Matcher(queue, object())
            benchmark_matcher(matcher, clustered=False)
            benchmark_matcher(matcher, clustered=True)
