import re
import tempfile
from threading import Event
import unittest
from pathlib import Path
from unittest.mock import patch

from app import create_app
from extra_sources import ExtraReads, ExtraSources
from transfers import DownloadError


class PublicMedia:
    def search(self, _):
        return []


class Magnet:
    def __init__(self):
        self.submitted = []

    def search(self, query, kind, work):
        return [{"id": "magnet:ab123", "title": query, "kind": kind, "url": "magnet:?test=private"}]

    def enqueue(self, card, kind, key):
        self.submitted.append((card["id"], kind, key))
        return {"job_id": "magnet:ab123", "status": "queued", "created_at": "2026-12-05T00:00:00Z"}

    def jobs(self):
        return [{"job_id": "magnet:ab123", "status": "downloading", "created_at": "2026-12-05T00:00:00Z"}]

    def retry(self, job_id):
        return {"job_id": job_id, "status": "queued"}


class Quark:
    def __init__(self):
        self.submitted = []

    def search(self, query):
        return [{"id": "quark:internal", "title": query + " 1080p", "url": "https://pan.quark.cn/s/private"}]

    def register(self, url, title):
        assert url == "https://pan.quark.cn/s/fixture?pwd=testCode"
        return {"id": "quark:internal", "title": title, "url": url}

    def files(self, identifier):
        assert identifier == "quark:internal"
        return [{"id": "file1", "name": "EP01.mp4", "size": 1024}, {"id": "file2", "name": "EP02.mp4"}]

    def enqueue(self, identifier, files, kind, key):
        self.submitted.append((identifier, files, kind, key))
        return [{"job_id": "quark:" + name, "status": "queued", "phase": "queued",
                 "created_at": "2026-12-05T01:00:00Z"} for name in files]

    def jobs(self):
        return [{"job_id": "quark:file1", "status": "resolving", "created_at": "2026-12-05T01:00:00Z"}]


class Prowlarr:
    def __init__(self, *, unavailable=False):
        self.unavailable = unavailable

    def search(self, query, kind, work):
        if self.unavailable:
            raise DownloadError("Prowlarr 暂时无法查询。")
        return [{"id": "magnet:ab123", "title": query, "kind": kind, "source": "52BT"},
                {"id": "magnet:ef456", "title": query + " 完结", "kind": kind, "source": "BT目录",
                 "url": "http://private-prowlarr/internal-token"}]


class ExtraSourceTest(unittest.TestCase):
    def test_failing_queue_provider_marks_previous_progress_stale_until_recovery(self):
        with patch("extra_sources._JOB_FRESHNESS", 0), patch("extra_sources._JOB_WAIT", 2):
            initial = self.client.get("/api/jobs")
            self.assertIn("quark:file1", {job["job_id"] for job in initial.json["jobs"]})
            with patch.object(self.quark, "jobs", side_effect=TimeoutError("private fixture URL")):
                stale = self.client.get("/api/jobs")
            self.assertEqual(stale.status_code, 200)
            self.assertEqual(stale.json.get("jobs_stale"), ["quark"])
            self.assertIn("quark:file1", {job["job_id"] for job in stale.json["jobs"]})
            self.assertNotIn("private fixture URL", stale.get_data(as_text=True))
            recovered = self.client.get("/api/jobs")
            self.assertEqual(recovered.json["jobs_stale"], [])

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name)
        self.magnet, self.quark = Magnet(), Quark()
        self.client = self.make_client()

    def make_client(self, **providers):
        path = self.path
        extra = ExtraSources(magnet_search=self.magnet, magnet_download=self.magnet, quark=self.quark,
                             **providers)
        app = create_app({"START_WORKERS": False, "DATA_DIR": path / "data", "MOVIES_DIR": path / "movie",
                          "TV_DIR": path / "tv", "EXTRA_HOSTS": "nas-relay.test"}, provider=PublicMedia(), extra=extra)
        return app.test_client()

    def sources(self):
        r = self.client.get("/api/extra-sources", query_string={"q": "测试剧", "kind": "tv"})
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("private", r.get_data(as_text=True))
        return {row["mode"]: row for row in r.json["results"]}

    def test_native_download_uses_selected_result_and_only_allowed_target(self):
        token = self.sources()["magnet"]["id"]
        for form in ({"id": "magnet:ab123", "kind": "tv"}, {"id": token, "kind": "../tv"},
                     {"id": token, "kind": "tv", "files": ["arbitrary"]}):
            self.assertIn(self.client.post("/api/extra-jobs", json=form).status_code, (400, 404))
        self.assertFalse(self.magnet.submitted)
        form = {"id": token, "kind": "tv"}
        self.assertEqual(self.client.post("/api/extra-jobs", json=form).json["job"]["mode"], "magnet")
        self.client.post("/api/extra-jobs", json=form)
        self.assertEqual(self.magnet.submitted[0], self.magnet.submitted[1])

    def test_tracker_endpoint_accepts_only_a_boolean_for_app_owned_job(self):
        job_id = "native-" + "e" * 32
        endpoint = "/api/jobs/" + job_id + "/tracker"
        with patch.object(self.magnet, "tracker", create=True, return_value={
                "job_id": job_id, "tracker_supported": True, "tracker_enabled": True}) as tracker:
            self.assertEqual(self.client.post(endpoint, json={"enabled": 1}).status_code, 400)
            self.assertEqual(self.client.post(endpoint, json={"enabled": True, "url": "http://example.invalid"}).status_code, 400)
            self.assertEqual(self.client.post(endpoint, json={"enabled": True},
                                             headers={"Origin": "https://other.invalid"}).status_code, 403)
            self.assertEqual(self.client.post("/api/jobs/quark:file1/tracker", json={"enabled": True}).status_code, 404)
            tracker.assert_not_called()
            response = self.client.post(endpoint, json={"enabled": True})
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.json["job"]["tracker_enabled"])
            tracker.assert_called_once_with(job_id, True)

    def test_tracker_keeps_one_pending_mutation_and_rejects_opposing_request(self):
        job_id = "native-" + "e" * 32
        endpoint = "/api/jobs/" + job_id + "/tracker"
        release = Event()

        def complete(identifier, enabled):
            release.wait(3)
            return {"job_id": identifier, "tracker_enabled": enabled}

        with patch.object(self.magnet, "tracker", create=True, side_effect=complete) as tracker:
            try:
                self.assertEqual(self.client.post(endpoint, json={"enabled": True}).status_code, 202)
                self.assertEqual(self.client.post(endpoint, json={"enabled": False}).status_code, 409)
                self.assertEqual(self.client.get(endpoint).status_code, 202)
            finally:
                release.set()
            response = self.client.post(endpoint, json={"enabled": True})
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.json["job"]["tracker_enabled"])
            tracker.assert_called_once_with(job_id, True)

    def test_prowlarr_results_deduplicate_and_use_the_existing_native_queue(self):
        client = self.make_client(prowlarr=Prowlarr())
        search = client.get("/api/extra-sources", query_string={"q": "测试剧", "kind": "tv"})
        self.assertEqual(search.status_code, 200)
        self.assertNotIn("private-prowlarr", search.get_data(as_text=True))
        magnets = [row for row in search.json["results"] if row["mode"] == "magnet"]
        self.assertEqual(len(magnets), 2)
        candidate = next(row for row in magnets if row["source"] == "BT目录")
        response = client.post("/api/extra-jobs", json={"id": candidate["id"], "kind": "tv"})
        self.assertEqual(response.status_code, 202)
        self.assertEqual(self.magnet.submitted[0][:2], ("magnet:ef456", "tv"))

    def test_prowlarr_failure_keeps_the_existing_sources(self):
        self.client = self.make_client(prowlarr=Prowlarr(unavailable=True))
        self.assertEqual(set(self.sources()), {"magnet", "quark"})
        r = self.client.get("/api/extra-sources", query_string={"q": "测试剧", "kind": "tv"})
        self.assertIn("Prowlarr", " ".join(r.json["warnings"]))

    def test_slow_provider_does_not_hide_other_candidates(self):
        entered, release = Event(), Event()

        class SlowProwlarr:
            def search(self, query, kind, work):
                entered.set()
                release.wait(2)
                return []

        extra = ExtraSources(magnet_search=self.magnet, quark=self.quark, prowlarr=SlowProwlarr())
        try:
            with patch("extra_sources._SOURCE_READ_TIMEOUT", 0.25):
                result = extra.search("测试剧", "tv", None)
            self.assertTrue(entered.is_set())
            self.assertEqual({row["mode"] for row in result["results"]}, {"magnet", "quark"})
            self.assertTrue(any("Prowlarr" in warning and "超时" in warning for warning in result["warnings"]))
        finally:
            release.set()

    def test_quark_read_only_preview_then_submits_selected_files(self):
        token = self.sources()["quark"]["id"]
        form = {"id": token, "kind": "tv", "files": ["file2", "file1"]}
        self.assertEqual(self.client.post("/api/extra-jobs", json=form).status_code, 400)
        self.assertEqual(len(self.client.get("/api/extra-sources/" + token).json["files"]), 2)
        self.assertFalse(self.quark.submitted)
        cross = dict(form, files=["file1", "not-in-selection"])
        self.assertEqual(self.client.post("/api/extra-jobs", json=cross).status_code, 400)
        status = self.client.post("/api/extra-jobs", json=form)
        self.assertEqual(status.status_code, 202)
        self.assertEqual(len(status.json["jobs"]), 2)
        self.assertEqual(self.quark.submitted[0][:3], ("quark:internal", ["file1", "file2"], "tv"))
        self.assertEqual([job["mode"] for job in self.client.get("/api/jobs").json["jobs"]], ["quark", "magnet"])
        self.assertEqual(self.client.post("/api/jobs/magnet:ab123/retry", json={}).json["job"]["mode"], "magnet")

    def test_quark_page_can_submit_when_the_device_relay_rewrites_origin(self):
        candidate = self.sources()["quark"]["id"]
        self.assertEqual(self.client.get("/api/extra-sources/" + candidate).status_code, 200)
        payload = {"id": candidate, "kind": "movie", "files": ["file1"]}
        relay = {"Host": "nas-relay.test:18080", "Origin": "http://127.0.0.1:10002", "Sec-Fetch-Site": "cross-site"}
        endpoint = "/api/extra-jobs"
        self.assertEqual(self.client.post(endpoint, headers=relay, json=payload).status_code, 403)
        self.assertEqual(self.client.post(endpoint, headers={**relay, "X-Direct-Pick-Page": "invalid"},
                                          json=payload).status_code, 403)
        self.assertFalse(self.quark.submitted)

        home = self.client.get("/", headers={"Host": relay["Host"]})
        token = re.search(r'<meta name="direct-pick-page" content="([A-Za-z0-9_-]{43})">', home.get_data(as_text=True))
        self.assertIsNotNone(token)
        self.assertIn("no-store", home.headers["Cache-Control"])
        proof = {**relay, "X-Direct-Pick-Page": token[1]}
        self.assertEqual(self.client.post(endpoint, headers={**proof, "Host": "untrusted.example"},
                                          json=payload).status_code, 400)
        self.assertEqual(self.client.post(endpoint, headers=proof, data="not json").status_code, 415)
        self.assertEqual(self.client.post("/api/operator/native-authorization", headers=proof,
                                          json={}).status_code, 403)
        self.assertNotIn("Access-Control-Allow-Origin", self.client.options(endpoint, headers=relay).headers)
        self.assertEqual(self.client.post(endpoint, headers=proof, json=payload).status_code, 202)
        self.assertEqual(self.quark.submitted[0][:3], ("quark:internal", ["file1"], "movie"))

    def test_pasted_share_is_registered_without_exposing_credentials_or_starting_job(self):
        r = self.client.post("/api/extra-links", json={"url": "https://pan.quark.cn/s/fixture?pwd=testCode", "title": "测试剧"})
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("testCode", r.get_data(as_text=True))
        self.assertEqual(r.json["result"]["mode"], "quark")
        self.assertFalse(self.quark.submitted)

    def test_slow_read_poll_shares_one_future(self):
        ready, release = Event(), Event()
        calls = []
        reads = ExtraReads(wait=0.01)

        def read():
            calls.append("started")
            ready.set()
            release.wait(2)
            return ["file"]

        try:
            self.assertIsNone(reads.poll(("files", "token"), read))
            self.assertTrue(ready.wait(1))
            self.assertIsNone(reads.poll(("files", "token"), read))
            self.assertEqual(calls, ["started"])
            release.set()
            self.assertEqual(reads._requests[("files", "token")][1].result(timeout=1), ["file"])
            self.assertEqual(reads.poll(("files", "token"), read), ["file"])
        finally:
            release.set()
