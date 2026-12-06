"""Exercise the direct download API and durable writer with synthetic media over local HTTP."""
from contextlib import ExitStack
import ctypes
import errno
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import stat
import sys
import tempfile
import threading
import unittest
from urllib.parse import urlsplit
from unittest.mock import patch

import requests
import library
import public_direct
from app import create_app
from test_catalog_fixtures import owned_entry, write_catalog
from transfers import CHUNK


BODY = hashlib.shake_256(b"direct pick owned sample").digest(3 * CHUNK + 711)


class Provider:
    def search(self, _query):
        return [{"id": "example:1", "kind": "movie", "title": "测试片"}]

    def resolve(self, _id, _kind):
        return {"title": "测试片", "files": [{"name": "自制.mp4", "size": len(BODY),
                "url": "https://provider.example/item", "md5": hashlib.md5(BODY).hexdigest()}]}

    def allowed_url(self, url, _id, _kind):
        return url in ("https://provider.example/item", "https://cdn.example/clip.mp4")


class Origin(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        if self.path == "/item":
            self.send_response(302)
            self.send_header("Location", "https://outside.example/clip.mp4" if self.server.mode == "unsafe"
                             else "https://cdn.example/clip.mp4")
            self.end_headers()
            return
        requested = self.headers.get("Range")
        self.server.seen.append(requested)
        partial = bool(requested) and self.server.mode != "ignore"
        start = int(requested[6:-1]) if partial else 0
        self.send_response(206 if partial else 200)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Content-Length", str(len(BODY) - start))
        self.send_header("ETag", '"sample-v1"')
        if partial:
            self.send_header("Content-Range", f"bytes {start}-{len(BODY)-1}/{len(BODY)}")
        self.end_headers()
        contents = BODY[start:]
        if self.server.mode == "cut":
            contents = contents[:CHUNK]
        if self.server.mode == "corrupt":
            contents = bytes([contents[0] ^ 1]) + contents[1:]
        self.wfile.write(contents)


class BackendTest(unittest.TestCase):
    def test_api_rejects_ambiguous_inputs_before_reading_catalog_or_retrying(self):
        with patch("app.library.items") as read, patch.object(self.queue, "retry", return_value={}) as retry:
            for path, field in (
                ("page=" + "9" * 4500, "page"),
                ("page=1&page=2", "page"),
                ("direct=false", "direct"),
                ("sort=unknown", "sort"),
            ):
                with self.subTest(path=path[:50]):
                    response = self.client.get("/api/catalog?board=all&" + path)
                    self.assertEqual(response.status_code, 400)
                    self.assertEqual(response.json.get("field"), field)
                    self.assertEqual(response.json["request_id"], response.headers["X-Request-ID"])
            response = self.client.get("/api/catalog?board=all&paeg=2")
            self.assertEqual(response.status_code, 400)
            self.assertIn("page", response.json["error"])
            response = self.client.post("/api/jobs/unknown/retry", data="{", content_type="application/json")
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.json.get("code"), "invalid_json")
            read.assert_not_called()
            retry.assert_not_called()

    def test_global_title_search_is_independent_of_download_sources(self):
        with patch("app.Matcher.public_cards", side_effect=AssertionError("title search waited for a provider")):
            result = self.client.get("/api/catalog", query_string={"board": "all", "q": "星空长路",
                                                                    "catalog_only": "1"})
        self.assertEqual(result.status_code, 200)
        self.assertIn("星空长路测试片", {item["title"] for item in result.json["items"]})

    def test_verified_public_search_can_poll_a_single_lookup(self):
        release = threading.Event()
        original = Provider.search

        def lookup(provider, query):
            release.wait(3)
            return original(provider, query)

        with patch.object(Provider, "search", autospec=True, side_effect=lookup) as find:
            with patch("app.Matcher.confirm", side_effect=lambda rows, limit: rows):
                first = self.client.get("/api/search?q=sample&verified=1&async=1")
                release.set()
                second = self.client.get("/api/search?q=sample&verified=1&async=1")
        self.assertEqual(first.status_code, 202)
        self.assertTrue(first.json["pending"])
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.json["results"][0]["id"], "example:1")
        self.assertEqual(find.call_count, 1)

    def test_catalog_accepts_pages_beyond_the_old_4800_item_ceiling(self):
        response = self.client.get("/api/catalog?board=china&page=201")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["page"], 201)

    def test_chinese_catalog_browsing_does_not_wait_for_download_hosts(self):
        with patch("app.Matcher.public_cards", side_effect=AssertionError("browse checked download sources")):
            response = self.client.get("/api/catalog?board=china&kind=movie&page=2&catalog_only=1")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["picks"], [])
        self.assertEqual(len(response.json["items"]), 24)

    def test_catalog_genre_and_sort_reach_real_source_without_a_download_lookup(self):
        with patch("app.Matcher.public_cards", side_effect=AssertionError("browse checked download sources")):
            response = self.client.get("/api/catalog", query_string={"board": "tvmaze", "kind": "tv",
                                                                     "genre": "科幻", "sort": "date"})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json["items"])
        self.assertIn("悬疑", response.json["genres"])
        dates = [card["release_date"] for card in response.json["items"]]
        self.assertEqual(dates, sorted(dates, reverse=True))
        self.assertTrue(all("科幻" in card["genres"] for card in response.json["items"]))
        for invalid in ({"sort": "ranked"}, {"genre": "unknown"}):
            self.assertEqual(self.client.get("/api/catalog", query_string={"board": "china", **invalid}).status_code, 400)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        snapshots = self.root / "catalog"
        write_catalog(snapshots)
        self.enterContext(patch.object(library, "BUNDLED", snapshots))
        self.enterContext(patch.object(library, "LIVE", self.root / "live"))
        self.enterContext(patch.object(library, "IMDB_UPDATED", self.root / "writable"))
        for directory in ("movies", "tv"):
            (self.root / directory).mkdir()
        self.config = {"TESTING": True, "START_WORKERS": False, "DATA_DIR": self.root / "db",
                       "MOVIES_DIR": self.root / "movies", "TV_DIR": self.root / "tv"}
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Origin)
        self.server.seen = []
        self.server.mode = "ok"
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        server = self.server

        class Local(requests.Session):
            def get(session, url, **kwargs):
                if not Provider().allowed_url(url, "", ""):
                    raise AssertionError("writer attempted an unvalidated HTTP request")
                return super().get(f"http://127.0.0.1:{server.server_port}" + urlsplit(url).path, **kwargs)
        self.session_factory = Local
        self.connect()

    def connect(self):
        self.app = create_app(self.config, provider=Provider())
        self.client = self.app.test_client()
        self.queue = self.app.extensions["direct_queue"]
        self.queue.session_factory = self.session_factory

    def submit(self, kind):
        self.assertEqual(self.client.get("/api/search?q=").json["results"][0]["id"], "example:1")
        r = self.client.post("/api/jobs", json={"id": "example:1", "kind": kind})
        self.assertEqual(r.status_code, 202)
        return r.json["job"]["job_id"]

    def retry(self, id):
        self.assertEqual(self.client.post("/api/jobs/" + id + "/retry", json={}).status_code, 202)
        self.assertTrue(self.queue.run_one())
        return self.queue.jobs()[0]

    def test_resume_and_verify(self):
        job = self.submit("tv")
        server = self.server
        server.mode = "cut"
        self.queue.run_one()
        failed = self.client.get("/api/jobs").json["jobs"][0]
        self.assertEqual((failed["status"], failed["downloaded_bytes"]), ("failed", CHUNK))
        self.connect()
        server.mode = "corrupt"
        self.assertEqual(self.retry(job)["status"], "failed")
        self.assertEqual(next((self.root / "tv").rglob("*.part")).read_bytes(), BODY[:CHUNK])
        server.mode = "ok"
        done = self.retry(job)
        self.assertEqual((done["status"], done["downloaded_bytes"], done["files_done"]), ("completed", len(BODY), 1))
        self.assertEqual(server.seen, [None, f"bytes={CHUNK}-", f"bytes={CHUNK}-"])
        self.assertEqual((self.root / "tv/测试片/自制.mp4").read_bytes(), BODY)
        self.assertFalse(list((self.root / "movies").iterdir()))
        self.assertEqual(self.submit("tv"), job)

    def test_ignored_range_and_explicit_retry(self):
        job = self.submit("movie")
        self.server.mode = "cut"
        self.queue.run_one()
        self.server.mode = "ignore"
        self.assertEqual(self.retry(job)["status"], "completed")
        self.assertEqual((self.root / "movies/测试片/自制.mp4").read_bytes(), BODY)

    def test_douban_public_card_uses_only_verified_poster_path(self):
        response = self.client.get("/api/catalog?board=douban")
        self.assertEqual(response.status_code, 200)
        work = response.json["items"][0]
        path = f"/api/catalog/douban-poster/{work['id'].split(':', 1)[1]}"
        self.assertEqual(work["poster"], path)
        with patch("douban_refresh.poster", return_value=(b"\xff\xd8\xff test image", "image/jpeg")) as fetch:
            unknown = self.client.get("/api/catalog/douban-poster/0?url=https://elsewhere.example/")
            self.assertEqual(unknown.status_code, 404)
            fetch.assert_not_called()
            image = self.client.get(path + "?url=https://elsewhere.example/")
            self.assertEqual((image.status_code, image.content_type), (200, "image/jpeg"))
            self.assertIn("public", image.headers["Cache-Control"])
            self.assertRegex(fetch.call_args.args[0], r"^https://img\d+\.doubanio\.com/")

    def test_unsanctioned_redirect_and_target_safety(self):
        job = self.submit("movie")
        self.server.mode = "unsafe"
        self.queue.run_one()
        self.assertEqual(self.queue.jobs()[0]["status"], "failed")
        self.assertFalse(self.server.seen)
        self.server.mode = "ok"
        target = self.root / "movies/测试片/自制.mp4"
        target.write_bytes(b"keep my file")
        self.assertEqual(self.retry(job)["status"], "failed")
        self.assertEqual(target.read_bytes(), b"keep my file")
        target.unlink()
        (self.root / "movies/测试片").rename(self.root / "elsewhere")
        os.symlink(self.root / "elsewhere", self.root / "movies/测试片")
        self.assertEqual(self.retry(job)["status"], "failed")
        self.assertFalse(self.server.seen)

    def test_untrusted_host_origin_and_unknown_selections(self):
        self.assertEqual(self.client.get("/healthz", headers={"Host": "external.example"}).status_code, 400)
        payload = {"id": "example:1", "kind": "movie"}
        for headers in ({"Origin": "https://external.example"}, {"Origin": "https://localhost"},
                        {"Origin": "http://localhost:19191"}, {"Sec-Fetch-Site": "cross-site"}):
            self.assertEqual(self.client.post("/api/jobs", headers=headers, json=payload).status_code, 403)
        self.assertEqual(self.client.post("/api/jobs", data="id=example:1").status_code, 415)
        self.assertEqual(self.client.post("/api/jobs", json={"id": "https://elsewhere.example", "kind":"movie"}).status_code, 400)
        self.assertEqual(self.client.post("/api/jobs", json=payload).status_code, 400)
        self.assertTrue(self.submit("movie"))

    def test_empty_catalog_is_available_for_each_board_on_first_boot(self):
        blank = self.root / "empty"
        blank.mkdir()
        with patch.object(library, "BUNDLED", blank):
            for board in [*library.BOARDS, "all"]:
                with self.subTest(board=board):
                    response = self.client.get("/api/catalog", query_string={"board": board, "catalog_only": "1"})
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.json["items"], [])
                    if board != "all":
                        self.assertTrue(response.json["info"]["awaiting_snapshot"])

    def test_home_includes_its_styles_when_relay_loads_only_the_document(self):
        response = self.client.get("/")
        page = response.get_data(as_text=True)
        css = (Path(self.app.static_folder) / "styles.css").read_text(encoding="utf-8")
        self.assertEqual(response.status_code, 200)
        self.assertIn(f"<style>\n{css}\n</style>", page)
        self.assertNotIn('rel="stylesheet"', page)
        self.assertEqual(response.headers["Cache-Control"], "no-store")

    def test_domestic_direct_results_are_verified_and_can_page(self):
        import sources

        app = create_app(self.config, provider=sources)
        client = app.test_client()

        def verify_page(_matcher, cards, limit=6):
            return [card for card in list(cards)[:limit] if card["title"] != "广阔的天地"]

        films = [owned_entry(f"sample-film-{i}", title) for i, title in enumerate(
            ["广阔的天地", "女飞行员", "木兰从军", *[f"家乡样片{i}" for i in range(12)]])]
        episodes = [owned_entry(f"sample-show-{i}", f"样剧 {i}", kind="tv") for i in range(7)]
        owned = {entry[0]["id"]: entry for entry in [*films, *episodes]}
        with patch.dict(public_direct._ENTRIES, owned, clear=True), \
                patch("app.Matcher.confirm", autospec=True, side_effect=verify_page):
            first = client.get("/api/catalog?board=china&direct=1&kind=movie").json
            second = client.get("/api/catalog?board=china&direct=1&kind=movie&page=2").json
            movie_titles = {card["title"] for card in first["picks"]}
            self.assertNotIn("广阔的天地", movie_titles)
            self.assertIn("女飞行员", movie_titles)
            self.assertTrue(all(card["source"] == "Synthetic Publisher" for card in first["picks"]))
            self.assertTrue(second["picks"])
            self.assertFalse(movie_titles.intersection(card["title"] for card in second["picks"]))
            self.assertGreater(first["pages"], 1)
            unfiltered = client.get("/api/catalog?board=china&kind=movie&page=2").json
            self.assertEqual(unfiltered["picks"], second["picks"])
            self.assertTrue(unfiltered["items"])
            search = client.get("/api/catalog", query_string={"board": "china", "direct": "1", "q": "木兰从军"}).json
            self.assertEqual([card["title"] for card in search["picks"]], ["木兰从军"])
            television = client.get("/api/catalog?board=china&direct=1&kind=tv").json
            self.assertEqual(len(television["picks"]), 7)
            self.assertTrue(all(card["kind"] == "tv" for card in television["picks"]))

    def test_crash_between_publication_and_completion_never_redownloads(self):
        job = self.submit("movie")
        original = self.queue._update
        def interrupted(record, **fields):
            if fields.get("status") == "completed":
                raise RuntimeError("synthetic process interruption")
            return original(record, **fields)
        with patch.object(self.queue, "_update", interrupted):
            self.queue.run_one()
        self.assertEqual(self.queue.jobs()[0]["status"], "failed")
        self.connect()
        self.assertEqual(self.retry(job)["status"], "completed")
        self.assertEqual(self.server.seen, [None])

    def test_fuse_fallback_grouped_tv_and_file_modes(self):
        job = self.submit("tv")
        provider_result = Provider().resolve("example:1", "tv")
        provider_result.update(title="测试片 第二集", folder="同一个系列")
        folder = self.root / "tv/同一个系列"
        with ExitStack() as stack:
            stack.enter_context(patch.object(self.queue.provider, "resolve", return_value=provider_result))
            stack.enter_context(patch("transfers.os.link", side_effect=OSError(errno.EOPNOTSUPP, "no hard links")))
            if sys.platform == "darwin":
                # Exercise the same kernel-enforced exclusive rename contract on the macOS test host.
                def rename_exclusive(fd, source, target):
                    rename = ctypes.CDLL(None, use_errno=True).renameatx_np
                    if rename(fd, os.fsencode(source), fd, os.fsencode(target), 4):
                        code = ctypes.get_errno()
                        raise OSError(code, os.strerror(code))
                stack.enter_context(patch("transfers._rename_noreplace", rename_exclusive))
            real_fsync = os.fsync
            def sync(fd):
                if stat.S_ISDIR(os.fstat(fd).st_mode):
                    raise OSError(errno.EINVAL, "directory sync unavailable")
                real_fsync(fd)
            stack.enter_context(patch("transfers.os.fsync", sync))
            self.server.mode = "cut"
            self.queue.run_one()
            part, = folder.glob("*.part")
            self.assertEqual(stat.S_IMODE(part.stat().st_mode), 0o600)
            self.server.mode = "ok"
            done = self.retry(job)
        self.assertEqual((done["status"], done["title"]), ("completed", "测试片 第二集"))
        video = folder / "自制.mp4"
        self.assertEqual(video.read_bytes(), BODY)
        self.assertEqual(stat.S_IMODE(video.stat().st_mode), 0o644)
        self.assertFalse(part.exists())

    def test_no_replacement_even_if_both_publish_methods_unavailable(self):
        job = self.submit("movie")
        folder = self.root / "movies/测试片"
        final = folder / "自制.mp4"
        with patch("transfers.os.link", side_effect=OSError(errno.EOPNOTSUPP, "no hard links")):
            with patch("transfers._rename_noreplace", side_effect=OSError(errno.ENOSYS, "no renameat2")):
                self.queue.run_one()
            part, = folder.glob("*.part")
            self.assertFalse(final.exists())
            self.assertEqual(part.read_bytes(), BODY)
            self.assertEqual(stat.S_IMODE(part.stat().st_mode), 0o600)
            def racing_name(fd, source, target):
                final.write_bytes(b"racing existing file")
                raise FileExistsError(errno.EEXIST, "exclusive target exists")
            with patch("transfers._rename_noreplace", racing_name):
                self.assertEqual(self.retry(job)["status"], "failed")
            self.assertEqual(final.read_bytes(), b"racing existing file")
            self.assertEqual(part.read_bytes(), BODY)
        final.unlink()
        self.assertEqual(self.retry(job)["status"], "completed")
        self.assertEqual(final.read_bytes(), BODY)
        self.assertEqual(self.server.seen, [None])


if __name__ == "__main__":
    unittest.main()
