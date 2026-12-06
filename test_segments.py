"""Real loopback HTTP concurrency, persistence and recovery tests for the direct downloader."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

import requests
import segments
from transfers import CHUNK, Queue, _file_plan

SIZE = 32 * 1024**2 + 351
BODY = hashlib.shake_256(b"local-author-range-fixture").digest(SIZE)
SHA = hashlib.sha256(BODY).hexdigest()
URL = "https://sample.example/original"
REDIRECTS = {"https://sample.example/media", "https://sample.example/mirror"}
PREFIX = 12177


class Provider:
    def allowed_url(self, url, identifier, kind):
        return url == URL or url in REDIRECTS

    def resolve(self, identifier, kind):
        return {"title": "sample", "files": [{"name": "sample.mp4", "size": SIZE, "url": URL, "sha256": SHA}]}


class Server(ThreadingHTTPServer):
    request_queue_size = 128
    daemon_threads = True


class Origin(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        fixture = self.server
        requested = self.headers.get("Range")
        pair = re.fullmatch(r"bytes=(\d+)-(\d*)", requested) if requested else None
        start, end = (int(pair[1]), int(pair[2] or SIZE - 1)) if pair else (0, SIZE - 1)
        with fixture.lock:
            fixture.requests.append((start, end, requested))
            mode = fixture.mode
            limit_once = mode in ("throttle", "retry-later") and end and pair and start not in fixture.refused
            if limit_once:
                fixture.refused.add(start)
        if mode in ("redirect-cut", "redirect-split") and self.path == "/original":
            self.send_response(302)
            use_mirror = mode == "redirect-split" and pair and end > 0 and (start == 0 or not pair[2])
            target = "mirror" if use_mirror else "media"
            self.send_header("Location", f"https://sample.example/{target}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if limit_once:
            self.send_response(429)
            self.send_header("Content-Length", "0")
            if mode == "retry-later":
                self.send_header("Retry-After", "60")
            self.end_headers()
            return
        if requested and mode in ("withdraw", "withdraw-corrupt", "withdraw-cut"):
            start, end = 0, SIZE-1
            partial = False
        else:
            partial = bool(requested)
        self.send_response(206 if partial else 200)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Content-Length", str(end - start + 1))
        if mode != "unversioned":
            self.send_header("ETag", '"changed"' if mode == "changed" else '"unit"')
        if partial:
            response_start = start + 1 if mode == "invalid" and end else start
            self.send_header("Content-Range", f"bytes {response_start}-{end}/{SIZE}")
        self.end_headers()
        if (start, end) == (0, 0):
            self.wfile.write(BODY[:1])
            return
        with fixture.lock:
            fixture.active += 1
            fixture.peak = max(fixture.peak, fixture.active)
        try:
            if mode in ("cut", "kill"):
                fixture.barrier.wait(12)
                time.sleep(0.15)
            if mode == "kill":
                self.wfile.write(BODY[start:start+CHUNK])
                self.wfile.flush()
                fixture.release.wait(15)
                start += CHUNK
            if mode == "cut" and start == PREFIX:
                self.wfile.write(BODY[start:start+CHUNK])
                self.wfile.flush()
                self.connection.shutdown(socket.SHUT_RDWR)
                return
            if mode in ("withdraw-cut", "redirect-cut"):
                early = BODY[:2 * CHUNK]
                self.wfile.write(early if mode == "redirect-cut" else early[:-1] + bytes([early[-1] ^ 1]))
                self.wfile.flush()
                self.connection.shutdown(socket.SHUT_RDWR)
                return
            for p in range(start, end+1, CHUNK):
                if mode == "ramp":
                    time.sleep(0.04)
                data = BODY[p:min(end+1, p+CHUNK)]
                if self.path == "/mirror" or (mode == "withdraw-corrupt" and p + len(data) > SIZE-1):
                    data = data[:-1] + bytes([data[-1] ^ 1])
                self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, threading.BrokenBarrierError):
            pass
        finally:
            with fixture.lock:
                fixture.active -= 1


def make_queue(root, port, max_connections=36):
    class Local(requests.Session):
        def get(self, url, **kwargs):
            assert url == URL or url in REDIRECTS
            return super().get(f"http://127.0.0.1:{port}{urlsplit(url).path}", **kwargs)
    return Queue(root / "db", root / "movies", root / "tv", Provider(), workers=1, session_factory=Local,
                 max_connections=max_connections)


class SegmentsTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        for sub in ("movies", "tv"):
            (self.root / sub).mkdir()
        self.srv = Server(("127.0.0.1", 0), Origin)
        self.srv.barrier = threading.Barrier(36)
        self.srv.lock, self.srv.release = threading.Lock(), threading.Event()
        self.srv.mode, self.srv.requests, self.srv.active, self.srv.peak = "normal", [], 0, 0
        self.srv.refused = set()
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.addCleanup(self.srv.release.set)
        self.q = make_queue(self.root, self.srv.server_port)
        self.q.record_hits([{"id": "sample:1", "title": "sample", "kind": "movie"}])
        self.jid = self.q.enqueue("sample:1", "movie")["job_id"]
        self.folder = self.root / "movies/sample"
        self.folder.mkdir()
        self.part = self.folder / (".direct-pick-" + self.jid + ".part")
        self.ranged = self.folder / (".direct-pick-" + self.jid + ".ranges.part")
        self.final = self.folder / "sample.mp4"

    def migration(self):
        self.part.write_bytes(BODY[:PREFIX])
        plan = _file_plan(Provider().resolve("sample:1", "movie"))
        with self.q.db() as db:
            db.execute("UPDATE jobs SET plan=?,validator=?,downloaded_bytes=?,total_bytes=? WHERE job_id=?",
                       (json.dumps(plan), '"unit"', PREFIX, SIZE, self.jid))

    def restart(self):
        self.q = make_queue(self.root, self.srv.server_port)
        self.q.retry(self.jid)
        self.q.run_one()
        return self.q.jobs()[0]

    def test_36_lanes_and_only_missing_bytes_after_disconnect(self):
        self.migration()
        inode = self.part.stat().st_ino
        self.srv.mode = "cut"
        self.q.run_one()
        job = self.q.jobs()[0]
        self.assertEqual((self.srv.peak, job["peak_connections"], job["connections"]), (36, 36, 0))
        self.assertEqual(job["status"], "failed", job)
        lagging_end = PREFIX + (SIZE - PREFIX) // 36
        self.assertEqual(job["downloaded_bytes"], SIZE - (lagging_end - PREFIX - CHUNK))
        self.assertFalse(self.part.exists())  # Older sequential downloaders cannot see a sparse prefix.
        self.assertEqual(self.ranged.stat().st_ino, inode)
        self.assertEqual(self.ranged.stat().st_size, SIZE)  # A later segment is on disk despite the hole.
        self.assertFalse(self.final.exists())
        self.srv.mode = "normal"
        self.srv.requests.clear()
        job = self.restart()
        self.assertEqual(job["status"], "completed", job)
        self.assertEqual(self.srv.requests, [(PREFIX+CHUNK, lagging_end-1, f"bytes={PREFIX+CHUNK}-{lagging_end-1}")])
        self.assertEqual(hashlib.sha256(self.final.read_bytes()).hexdigest(), SHA)
        self.assertEqual(job["peak_connections"], 36)
        self.assertEqual(self.final.stat().st_mode & 0o777, 0o644)

    def test_withdrawn_ranges_and_invalid_responses(self):
        self.migration()
        self.srv.mode = "cut"
        self.q.run_one()
        previous = self.q.jobs()[0]["downloaded_bytes"]
        for mode in ("invalid", "changed", "withdraw-corrupt"):
            self.srv.mode = mode
            job = self.restart()
            self.assertEqual(job["status"], "failed", job)
            self.assertEqual(job["downloaded_bytes"], previous)
            self.assertFalse(self.final.exists())
        self.srv.mode = "withdraw"
        job = self.restart()
        self.assertEqual((job["status"], job["connection_limit"]), ("completed", 1), job)
        self.assertEqual(hashlib.sha256(self.final.read_bytes()).hexdigest(), SHA)

    def test_equal_etags_at_different_redirect_targets_do_not_mix_files(self):
        self.srv.mode = "redirect-split"
        item = self.q.provider.resolve("sample:1", "movie")
        del item["files"][0]["sha256"]
        with patch.object(self.q.provider, "resolve", return_value=item):
            self.q.run_one()
        job = self.q.jobs()[0]
        self.assertEqual(job["status"], "completed", job)
        self.assertEqual(hashlib.sha256(self.final.read_bytes()).hexdigest(), SHA)
        self.assertEqual(job["connection_limit"], 1)

    def test_hashless_sequential_resume_rechecks_prefix_at_changed_redirect_target(self):
        self.srv.mode = "redirect-cut"
        item = Provider().resolve("sample:1", "movie")
        del item["files"][0]["sha256"]
        with patch.object(Provider, "resolve", return_value=item), \
                patch.object(segments, "MIN_BYTES", 2 * SIZE):
            self.q.run_one()
            job = self.q.jobs()[0]
            self.assertEqual((job["status"], job["downloaded_bytes"]), ("failed", 2 * CHUNK), job)
            self.srv.mode = "redirect-split"
            self.srv.requests.clear()
            job = self.restart()
        self.assertEqual(job["status"], "completed", job)
        self.assertEqual(hashlib.sha256(self.final.read_bytes()).hexdigest(), SHA)
        self.assertEqual([request for _, _, request in self.srv.requests], [f"bytes={2 * CHUNK}-"] * 2 + [None] * 2)

    def test_interrupted_full_fallback_cannot_commit_an_unverified_gap(self):
        self.migration()
        self.srv.mode = "cut"
        self.q.run_one()
        previous = self.q.jobs()[0]["downloaded_bytes"]
        lagging_end = PREFIX + (SIZE - PREFIX) // 36
        self.assertEqual(previous, SIZE - (lagging_end - PREFIX - CHUNK))
        self.assertLess(2 * CHUNK, lagging_end)
        self.srv.mode = "withdraw-cut"
        job = self.restart()
        self.assertEqual(job["status"], "failed", job)
        self.assertEqual(job["downloaded_bytes"], previous)
        self.assertFalse(self.final.exists())
        self.srv.mode = "withdraw"
        job = self.restart()
        self.assertEqual(job["status"], "completed", job)
        self.assertEqual(hashlib.sha256(self.final.read_bytes()).hexdigest(), SHA)

    def test_process_kill_reuses_individual_durable_positions(self):
        self.migration()
        self.srv.mode = "kill"
        def worker():
            return subprocess.Popen([sys.executable, "-B", __file__, "--worker", str(self.root),
                                     str(self.srv.server_port)], stdout=subprocess.DEVNULL)
        first = worker()
        try:
            deadline = time.monotonic() + 25
            while time.monotonic() < deadline:
                with self.q.db() as db:
                    spans = list(db.execute("SELECT start,stop,pos FROM range_parts ORDER BY start"))
                if len(spans) == 36 and all(s < p < e for s, e, p in spans):
                    break
                time.sleep(0.1)
            else:
                self.fail("36 partial spans never reached the durable checkpoint")
        finally:
            first.kill()
            first.wait(timeout=8)
            self.srv.release.set()
        self.srv.requests.clear()
        self.srv.mode = "normal"
        second = worker()
        try:
            deadline = time.monotonic() + 25
            while time.monotonic() < deadline:
                job = self.q.jobs()[0]
                if job["status"] in ("completed", "failed"):
                    break
                time.sleep(0.1)
            self.assertEqual(job["status"], "completed", job)
            self.assertEqual(sorted((a,b) for a,b,_ in self.srv.requests), sorted((p,e-1) for _,e,p in spans))
            self.assertEqual(hashlib.sha256(self.final.read_bytes()).hexdigest(), SHA)
        finally:
            second.kill()
            second.wait(timeout=8)

    def test_limited_origin_keeps_parallelism_and_retries_only_missing_ranges(self):
        self.srv.mode = "throttle"
        self.q.run_one()
        job = self.q.jobs()[0]
        self.assertEqual((job["status"], job["connection_limit"]), ("completed", 18), job)
        self.assertEqual(len(self.srv.refused), 36)
        self.assertTrue(all(requested is not None for _, _, requested in self.srv.requests))
        self.assertEqual(hashlib.sha256(self.final.read_bytes()).hexdigest(), SHA)

    def test_long_retry_after_preserves_checkpoint_without_retrying_early(self):
        self.srv.mode = "retry-later"
        self.q.run_one()
        job = self.q.jobs()[0]
        self.assertEqual(job["status"], "failed", job)
        self.assertEqual(len(self.srv.requests), 37)  # One probe, followed by the original 36 ranges.
        self.assertFalse(self.final.exists())

    def test_more_parts_than_connections_reuse_worker_sessions(self):
        with patch.object(segments, "TARGET_PART_BYTES", 512 * 1024), \
                patch.object(self.q, "session_factory", wraps=self.q.session_factory) as factory:
            self.q.run_one()
        job = self.q.jobs()[0]
        self.assertEqual(job["status"], "completed", job)
        self.assertEqual(job["connection_limit"], 36)
        self.assertLessEqual(job["peak_connections"], 36)
        self.assertEqual(len(self.srv.requests), 66)  # 65 parts and one range probe.
        self.assertLessEqual(factory.call_count, 37)
        self.assertEqual(hashlib.sha256(self.final.read_bytes()).hexdigest(), SHA)

    def test_healthy_source_can_ramp_up_above_initial_connections(self):
        self.q = make_queue(self.root, self.srv.server_port, max_connections=72)
        self.srv.mode = "ramp"
        with patch.object(segments, "TARGET_PART_BYTES", 256 * 1024):
            self.q.run_one()
        job = self.q.jobs()[0]
        self.assertEqual(job["status"], "completed", job)
        self.assertEqual(job["connection_limit"], 72)
        self.assertGreater(job["peak_connections"], 36)
        self.assertLessEqual(job["peak_connections"], 72)
        self.assertEqual(hashlib.sha256(self.final.read_bytes()).hexdigest(), SHA)

    def test_missing_both_validator_and_digest_uses_single_stream(self):
        self.srv.mode = "unversioned"
        item = self.q.provider.resolve("sample:1","movie")
        del item["files"][0]["sha256"]
        with patch.object(self.q.provider, "resolve", return_value=item):
            self.q.run_one()
        job = self.q.jobs()[0]
        self.assertEqual((job["status"], job["peak_connections"], job["connection_limit"]), ("completed", 1, 1), job)
        self.assertEqual([request for _,_,request in self.srv.requests], ["bytes=0-0", None])
        self.assertEqual(hashlib.sha256(self.final.read_bytes()).hexdigest(), SHA)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--worker":
        make_queue(Path(sys.argv[2]), int(sys.argv[3]))._lead()
    else:
        unittest.main()
