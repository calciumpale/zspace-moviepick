"""Reproduce failures at the HTTP download queue's worker and storage boundaries."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

from transfers import DownloadError, Queue


class QueueIntegrityTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.queue = Queue(root / "state", root / "movies", root / "tv", object(), max_connections=1)
        self.addCleanup(self.queue.range_pool.shutdown)
        self.queue.record_hits([{"id": "sample:1", "title": "Sample", "kind": "movie"}])
        self.job_id = self.queue.enqueue("sample:1", "movie")["job_id"]

    def test_immediate_retry_cannot_lose_the_next_workers_connection(self):
        failed_visible, resumed_connection = threading.Event(), threading.Event()
        first_return, resumed_return = threading.Event(), threading.Event()
        original_update = self.queue._update

        def stop_after_failure_is_visible(job, **fields):
            original_update(job, **fields)
            if fields.get("status") == "failed":
                failed_visible.set()
                if not first_return.wait(5):
                    raise AssertionError("timed out holding the first worker")

        def download(job):
            if not failed_visible.is_set():
                raise DownloadError("synthetic origin failure")
            with self.queue.connection(job):
                resumed_connection.set()
                if not resumed_return.wait(5):
                    raise AssertionError("timed out holding the resumed connection")
            self.queue._update(job, status="completed", files_done=1)

        with (patch.object(self.queue, "_update", stop_after_failure_is_visible),
              patch.object(self.queue, "_run", download),
              ThreadPoolExecutor(max_workers=2) as workers):
            first = workers.submit(self.queue.run_one)
            try:
                self.assertTrue(failed_visible.wait(5))
                self.assertEqual(self.queue.retry(self.job_id)["status"], "queued")
                second = workers.submit(self.queue.run_one)
                self.assertTrue(resumed_connection.wait(5))
                first_return.set()
                self.assertTrue(first.result(5))
            finally:
                first_return.set()
                resumed_return.set()
            self.assertTrue(second.result(5))
        self.assertEqual(self.queue.jobs()[0]["status"], "completed")
        self.assertEqual(self.queue.jobs()[0]["peak_connections"], 1)

    def test_terminal_write_lock_does_not_strand_the_claimed_job(self):
        original_update = self.queue._update
        failures = []
        private_url = "https://fixture.test/file?secret=synthetic-private-value"

        def briefly_locked(job, **fields):
            if fields.get("status") == "failed" and not failures:
                failures.append(job["job_id"])
                # Exercise a genuine SQLite lock error without waiting for the production DB timeout.
                with self.queue.db() as held, closing(sqlite3.connect(self.queue.dbpath, timeout=0)) as blocked:
                    held.execute("BEGIN IMMEDIATE")
                    blocked.execute("UPDATE jobs SET status='failed' WHERE job_id=?", (self.job_id,))
            original_update(job, **fields)

        with (patch.object(self.queue, "_update", briefly_locked),
              patch.object(self.queue, "_run", side_effect=RuntimeError(private_url)),
              self.assertLogs("transfers", level="WARNING") as logs):
            self.assertTrue(self.queue.run_one())
        self.assertEqual(failures, [self.job_id])
        self.assertEqual(self.queue.jobs()[0]["status"], "failed")
        self.assertEqual(self.queue.retry(self.job_id)["status"], "queued")
        self.assertIn(self.job_id, "\n".join(logs.output))
        self.assertIn("SQLITE_BUSY", "\n".join(logs.output))
        self.assertNotIn(private_url, "\n".join(logs.output))

    def test_startup_retries_a_busy_database_before_starting_workers(self):
        self.queue._claim()  # Simulate a prior process dying with a claimed job.
        original_db = self.queue.db
        lock_attempts, recovered = [], []

        @contextmanager
        def busy_first():
            if lock_attempts:
                with original_db() as db:
                    yield db
                return
            with original_db() as held, closing(sqlite3.connect(self.queue.dbpath, timeout=0)) as blocked:
                held.execute("BEGIN IMMEDIATE")
                lock_attempts.append(True)
                yield blocked

        def record_status():
            recovered.append(self.queue.jobs()[0]["status"])

        self.queue.workers = 1
        with (patch.object(self.queue, "db", busy_first),
              patch.object(self.queue, "_worker", record_status),
              patch("transfers.time.sleep") as backoff,
              self.assertLogs("transfers", level="WARNING") as logs):
            try:
                self.queue._lead()
            except sqlite3.OperationalError as error:
                self.fail(f"Queue supervisor exited during startup recovery: {error.sqlite_errorname}")
        self.assertEqual(recovered, ["queued"])
        self.assertEqual(backoff.call_count, 1)
        self.assertTrue(any("download_queue_start_retry" in row and "SQLITE_BUSY" in row for row in logs.output))

    def test_parallel_start_preserves_old_jobs_and_range_receipts_during_migration(self):
        path = self.queue.data_dir
        roots = self.queue.roots
        with self.queue.db() as db:
            db.execute("INSERT INTO range_files (job_id,total,prefix,validator) VALUES (?,100,20,?)",
                       (self.job_id, '"legacy"'))
            db.execute("INSERT INTO range_parts VALUES (?,20,100,50)", (self.job_id,))

        def reopen(gate):
            gate.wait(5)
            queue = Queue(path, roots["movie"], roots["tv"], object(), max_connections=1)
            try:
                with queue.db() as db:
                    return tuple(db.execute("SELECT prefix,validator,origin_key FROM range_files").fetchone())
            finally:
                queue.range_pool.shutdown()

        with ThreadPoolExecutor(max_workers=6) as pool:
            for _ in range(12):
                with self.queue.db() as db:
                    db.execute("ALTER TABLE jobs DROP COLUMN origin_key")
                    db.execute("ALTER TABLE range_files DROP COLUMN origin_key")
                gate = threading.Barrier(6)
                futures = [pool.submit(reopen, gate) for _ in range(6)]
                for future in futures:
                    try:
                        self.assertEqual(future.result(10), (20, '"legacy"', ""))
                    except sqlite3.Error as error:
                        self.fail(f"Concurrent migration failed: {error}")
        self.assertEqual(self.queue.jobs()[0]["status"], "queued")
        with self.queue.db() as db:
            self.assertEqual(tuple(db.execute("SELECT start,stop,pos FROM range_parts").fetchone()), (20, 100, 50))


if __name__ == "__main__":
    unittest.main()
