import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import urlencode

from magnet import MagnetSources, NativeDownloads, OPEN_TRACKER_URL
from native_setup import NativeEnrollment, NativeSetupError
from transfers import DownloadError


NATIVE_MOVIES = "/sata1/my/data/Library/Movies"
NATIVE_TV = "/nvme2/my/data/Example Library/Series"
OWNER_EXAMPLE = "12345"


HASH = "e" * 40
CARD = {"id": "magnet:" + HASH, "title": "测试电影 (2022)", "mode": "magnet"}


class SearchTest(TestCase):
    def test_exact_identity_and_canonical_hash(self):
        prefix = "magnet:?xt=urn:btih:"
        rows = [
            {"url": prefix + HASH + "&dn=Test.Film.2022.1080p&tr=http://127.0.0.1/", "note": "Test Film"},
            {"url": prefix + "1" * 40 + "&dn=Test.Film.2021.1080p"},
            {"url": prefix + "2" * 40 + "&dn=Test.Film.2.2022.1080p"},
            {"url": prefix + "3" * 40 + "&dn=Test.Film.2022.1080p.Trailer"},
            {"url": prefix + "4" * 40 + "&xt=urn:btih:" + "5" * 40 + "&dn=Test.Film.2022"},
            {"url": "https://pan.quark.cn/s/example"},
        ]
        with patch("magnet.requests.Session") as factory:
            session = factory.return_value.__enter__.return_value
            response = session.get.return_value.__enter__.return_value
            response.status_code = 200
            response.iter_content.return_value = [json.dumps({"data": {"merged_by_type": {"magnet": rows}}}).encode()]
            records = MagnetSources("http://pansou:80").search("测试电影", "movie", work={
                "title": "测试电影", "original_title": "Test Film", "year": 2022, "kind": "movie"})
        self.assertEqual([record["id"] for record in records], ["magnet:" + HASH])
        self.assertNotIn("url", records[0])
        self.assertEqual(session.get.call_args.kwargs["params"]["cloud_types"], "magnet")
        self.assertFalse(session.get.call_args.kwargs["allow_redirects"])

    def test_validated_alternate_title_recovers_empty_search_without_loose_matching(self):
        def magnet(identity, label):
            return {"url": "magnet:?" + urlencode({"xt": "urn:btih:" + identity, "dn": label})}

        work = {"title": "测试电影", "original_title": "Test Film", "year": 2022, "kind": "movie"}
        rows = [magnet(HASH, "测试电影 - Test Film (2022) 1080p"),
                magnet("1" * 40, "测试电影 - Other Film (2022) 1080p"),
                magnet("2" * 40, "Test Film (2021) 1080p"),
                magnet("3" * 40, "Test Film Returns (2022) 1080p")]
        def payload(records):
            return [json.dumps({"data": {"merged_by_type": {"magnet": records}}}).encode()]

        with patch("magnet.requests.Session") as factory:
            session = factory.return_value.__enter__.return_value
            response = session.get.return_value.__enter__.return_value
            response.status_code = 200
            response.iter_content.side_effect = [payload([]), payload(rows)]
            results = MagnetSources("http://pansou:80").search("测试电影", "movie", work=work)
        self.assertEqual([row["id"] for row in results], ["magnet:" + HASH])
        self.assertEqual([call.kwargs["params"]["kw"] for call in session.get.call_args_list],
                         ["测试电影", "Test Film"])


class NativeTest(TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.movies = self.root / "movie"
        self.tv = self.root / "tv"
        self.movies.mkdir()
        self.tv.mkdir()
        self.records = [{"id": 40, "hashString": "a" * 40, "name": "未由本应用提交"}]
        self.tracker_rows = [{"trackerId": 5, "url": "udp://other.invalid:1337/announce"}]
        self.mutations = []
        self.lose_ack = False
        self.logged_in = True
        self.mount_matches = True
        self.native = self.open()

    def open(self):
        return NativeDownloads(self.root, self.movies, self.tv, runner=self.call, native_movies=NATIVE_MOVIES,
                               native_tv=NATIVE_TV, owner_id=OWNER_EXAMPLE)

    def call(self, domain, operation, params, *, write):
        if domain == "status":
            return {"logged_in": self.logged_in}
        if domain == "file" and operation == "info":
            self.assertFalse(write)
            root, local = (NATIVE_MOVIES, self.movies) if params["path"].startswith(NATIVE_MOVIES + "/") else (
                NATIVE_TV, self.tv)
            marker = local / params["path"].removeprefix(root + "/")
            self.assertTrue(marker.is_file())
            if self.mount_matches:
                return {"name": marker.name}
            raise DownloadError("synthetic mount mismatch")
        if operation == "tasks":
            return {"list": self.records, "total": len(self.records)}
        if operation == "torrent":
            self.assertEqual(params["id"], 42)
            action = params["action"]
            if action == "trackers":
                self.assertFalse(write)
                return {"list": self.tracker_rows, "total": len(self.tracker_rows)}
            self.assertTrue(write)
            self.mutations.append(params)
            if action == "tracker_add":
                self.assertEqual(params["trackers"], [OPEN_TRACKER_URL])
                self.tracker_rows.append({"id": 0, "uri": OPEN_TRACKER_URL})
            elif action == "tracker_delete":
                self.tracker_rows = [row for row in self.tracker_rows
                                     if row.get("id", row.get("trackerId")) not in params["tracker_ids"]]
            else:
                self.fail(f"Unexpected Tracker action: {action}")
            return {}
        self.assertTrue(write)
        self.mutations.append(params)
        if params["action"] == "start":
            self.records[-1].update(status="downloading")
            return {}
        self.records.append({"id": "42", "uri": params["uri"], "downloadDir": params["dir"],
                             "totalSize": 20, "completeSize": 10, "status": 7})
        if self.lose_ack:
            raise DownloadError("synthetic timeout")
        return {"code": "200", "msg": "success", "ts": 0}

    def test_reconcile_without_duplicating_after_restart(self):
        self.lose_ack = True
        job = self.native.enqueue(CARD, "tv", "test-request-1")
        self.assertEqual(self.native.enqueue(CARD, "tv", "test-request-2"), job)
        with self.assertRaises(DownloadError):
            self.native.enqueue(CARD, "movie", "test-request-3")
        self.native.run_once()
        replacement = self.open()
        replacement.run_once()
        self.assertEqual(replacement.jobs()[0]["downloaded_bytes"], 10)
        self.assertEqual(self.mutations, [{"action": "add", "uri": "magnet:?xt=urn:btih:" + HASH,
                                          "dir": NATIVE_TV + "/测试电影 (2022) [eeeeeeee]"}])
        self.assertEqual(len(replacement.jobs()), 1)
        self.assertFalse(list(self.tv.rglob("direct-pick-check-*")))
        self.records[-1].update(completeSize=20, isFinished=True)
        replacement.run_once()
        self.assertEqual(replacement.jobs()[0]["status"], "completed")

    def test_mount_mismatch_blocks_native_add(self):
        self.mount_matches = False
        self.native.enqueue(CARD, "movie", "test-request-1")
        self.native.run_once()
        self.assertEqual(self.native.jobs()[0]["status"], "failed")
        self.assertEqual(self.mutations, [])
        self.assertFalse(list(self.movies.rglob("direct-pick-check-*")))

    def test_reconciles_internal_path_only_for_the_configured_owner(self):
        self.native.enqueue(CARD, "tv", "test-request-1")
        self.native.run_once()
        destination = self.mutations[0]["dir"]
        self.records[-1]["downloadDir"] = destination.replace(
            "/nvme2/my/", f"/tmp/zfsv3/nvme2/{OWNER_EXAMPLE}/", 1)
        self.native.run_once()
        self.assertEqual(self.native.jobs()[0]["status"], "downloading")
        self.records[-1]["downloadDir"] = self.records[-1]["downloadDir"].replace(OWNER_EXAMPLE, "12346", 1)
        self.native.run_once()
        self.assertEqual(self.native.jobs()[0]["status"], "failed")

    def test_blocks_invalid_native_paths(self):
        for path in ("", "relative", "/sata1/my/data", "/sata1/my/data/../other",
                     "/sata1/my/data/film%2F..%2Fother", "/sata1/my/data//movies"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                NativeDownloads(self.root, self.movies, self.tv, runner=self.call,
                                native_movies=path, native_tv=NATIVE_TV)

    def test_does_not_claim_or_restart_an_existing_task_in_another_directory(self):
        self.records.append({"id": 43, "hashString": HASH, "downloadDir": "/elsewhere"})
        row = self.native.enqueue(CARD, "movie", "test-request-1")
        self.native.run_once()
        self.assertEqual(self.native.jobs()[0]["status"], "failed")
        self.native.retry(row["job_id"])
        self.native.run_once()
        self.assertEqual(self.mutations, [])

    def test_accepts_tasks_only_after_nas_authorization(self):
        self.logged_in = False
        with self.assertRaises(DownloadError):
            self.native.enqueue(CARD, "tv", "test-request-1")
        self.assertEqual(self.native.jobs(), [])

    def test_reports_native_download_telemetry_when_available(self):
        self.native.enqueue(CARD, "tv", "test-request-1")
        self.native.run_once()
        self.records[-1].update(rateDownload=2, eta=5, peersConnected=8)
        self.native.run_once()
        running = self.native.jobs()[0]
        self.assertEqual((running["bytes_per_second"], running["eta_seconds"], running["peer_count"]), (2, 5, 8))
        self.records[-1].update(completeSize=20, isFinished=True)
        self.native.run_once()
        self.assertNotIn("bytes_per_second", self.native.jobs()[0])

    def test_tracker_changes_only_the_fixed_tracker_on_verified_task(self):
        job = self.native.enqueue(CARD, "tv", "test-request-1")
        self.assertFalse(job["tracker_supported"])
        self.native.run_once()
        self.native.run_once()
        job_id = job["job_id"]
        self.assertIsNone(self.native.jobs()[0]["tracker_enabled"])
        self.assertFalse(self.native.tracker(job_id)["tracker_enabled"])
        self.assertTrue(self.native.tracker(job_id, True)["tracker_enabled"])
        self.assertTrue(self.native.tracker(job_id, True)["tracker_enabled"])
        self.assertTrue(self.open().jobs()[0]["tracker_enabled"])
        self.assertFalse(self.native.tracker(job_id, False)["tracker_enabled"])
        self.assertFalse(self.native.tracker(job_id, False)["tracker_enabled"])
        self.assertEqual(self.tracker_rows, [{"trackerId": 5, "url": "udp://other.invalid:1337/announce"}])
        self.assertEqual(self.mutations[1:], [
            {"action": "tracker_add", "id": 42, "trackers": [OPEN_TRACKER_URL]},
            {"action": "tracker_delete", "id": 42, "tracker_ids": [0]},
        ])
        self.assertEqual(self.native.jobs()[0]["downloaded_bytes"], 10)

    def test_tracker_rejects_reused_native_id_and_name_only_proof(self):
        job = self.native.enqueue(CARD, "tv", "test-request-1")
        self.native.run_once()
        self.native.run_once()
        original = self.records[-1].copy()
        for changed in (dict(original, uri="", name=HASH), dict(original, downloadDir="/elsewhere")):
            self.records[-1] = changed
            with self.assertRaises(DownloadError):
                self.native.tracker(job["job_id"], True)
        self.assertEqual(len(self.mutations), 1)

    def test_tracker_rejects_ambiguous_native_tracker_id(self):
        job = self.native.enqueue(CARD, "movie", "test-request-1")
        self.native.run_once()
        self.native.run_once()
        self.tracker_rows.append({"trackerId": 5, "url": OPEN_TRACKER_URL})
        with self.assertRaises(DownloadError):
            self.native.tracker(job["job_id"], False)
        self.assertEqual(len(self.mutations), 1)


class EnrollmentTest(TestCase):
    def test_challenge_wraps_one_live_stdin_process(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            secret = "task-test-secret-" + "x" * 36
            enrollment = NativeEnrollment(root, hashlib.sha256(secret.encode()).hexdigest(), int(time.time()) + 40)
            enrollment.executable.write_text(
                "#!/usr/bin/env python3\n"
                "import json, os, pathlib, sys\n"
                "marker = pathlib.Path(os.environ['ZSPACE_CLI_HOME']) / 'synthetic'\n"
                "if 'status' in sys.argv:\n"
                "    print(json.dumps({'ok': True, 'data': {'logged_in': marker.is_file()}}))\n"
                "else:\n"
                "    print(json.dumps({'event': 'oauth_authorization', 'expires_in': 180,\n"
                "          'url': 'https://oauth.zconnect.cn/wbui/authorize?fixture=yes'}), flush=True)\n"
                "    if sys.stdin.readline().strip() != 'TEST-CODE-0009':\n"
                "        sys.exit(1)\n"
                "    marker.write_text('synthetic transaction completed')\n"
            )
            enrollment.executable.chmod(0o700)
            with patch("native_setup.ensure_cli", return_value=enrollment.executable):
                with self.assertRaises(NativeSetupError):
                    enrollment.start("wrong-" + "z" * 42)
                event = enrollment.start(secret)
                self.assertTrue(enrollment.status(secret)["pending"])
                self.assertEqual(enrollment.start(secret)["url"], event["url"])
                self.assertEqual(enrollment.submit(secret, "TEST-CODE-0009"), {"authorized": True})
                self.assertTrue(enrollment.status(secret)["authorized"])
                with self.assertRaises(NativeSetupError):
                    enrollment.start(secret)
                with self.assertRaises(NativeSetupError):
                    enrollment.submit(secret, "TEST-CODE-0009")
