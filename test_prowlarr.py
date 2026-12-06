from base64 import b32encode
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest import TestCase
from urllib.parse import parse_qs, urlsplit

from prowlarr import ProwlarrSources
from transfers import DownloadError


KEY = "e" * 32
HASH = "a" * 40
OTHER = "b" * 40
TITLE = "Test.Film.2022.1080p"
MOVIE = {"title": "测试电影", "original_title": "Test Film", "year": 2022,
         "kind": "movie", "imdb_id": "tt1234567"}


def release(indexer, title=TITLE, **other):
    return {"indexerId": indexer, "indexer": "Other provider name", "title": title, "protocol": "torrent",
            "categories": [{"id": 2040, "name": "Movies/HD", "subCategories": []}],
            "size": 123456, "seeders": 4, **other}


class ProwlarrTest(TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.config = Path(temporary.name) / "indexers.json"
        self.write_config({"公共片库": 11, "地区影片": 22})
        self.rows, self.downloads, self.calls = {}, {}, []
        fixture = self

        class Server(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_GET(self):
                target = urlsplit(self.path)
                query = parse_qs(target.query)
                fixture.calls.append((target.path, query, self.headers.get("X-Api-Key")))
                if self.headers.get("X-Api-Key") != KEY or "apikey" in query:
                    self.send_error(401)
                    return
                if target.path == "/prowlarr/api/v1/search":
                    indexer = int(query["indexerIds"][0])
                    rows = fixture.rows.get(indexer, [])
                    if type(rows) is int:
                        self.send_error(rows)
                        return
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(json.dumps(rows).encode())
                    return
                status, location = fixture.downloads.get(target.path, (404, None))
                self.send_response(status)
                if location:
                    self.send_header("Location", location)
                self.end_headers()

        server = ThreadingHTTPServer(("127.0.0.1", 0), Server)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        Thread(target=server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{server.server_port}/prowlarr"
        self.source = ProwlarrSources(self.base, self.config)

    def write_config(self, indexers):
        self.config.write_text(json.dumps({"api_key": KEY, "indexers": indexers}), encoding="utf-8")

    def test_matches_alias_year_and_kind_and_deduplicates_by_canonical_hash(self):
        base32 = b32encode(bytes.fromhex(HASH)).decode("ascii")
        self.rows = {
            11: [release(11, infoHash=HASH.upper()),
                 release(11, title="Test.Film.2023.1080p", infoHash="1" * 40),
                 release(11, title="Test.Film.2.2022.1080p", infoHash="2" * 40),
                 release(11, title="Test.Film.2022.Trailer", infoHash="3" * 40),
                 release(11, title="Test.Film.2022.S02E01", infoHash="4" * 40),
                 release(11, infoHash="5" * 40, imdbId=7654321),
                 release(22, infoHash="6" * 40),
                 release(11, infoHash="7" * 40, protocol="usenet")],
            22: [release(22, magnetUrl=f"magnet:?xt=urn:btih:{base32}&tr=https://invalid.test/", seeders=12)]}
        result = self.source.search("测试电影", "movie", MOVIE)
        self.assertEqual([r["id"] for r in result], ["magnet:" + HASH])
        self.assertEqual((result[0]["source"], result[0]["seeders"], result[0]["size"], result[0]["kind"]),
                         ("Prowlarr · 地区影片", 12, 123456, "movie"))
        self.assertNotIn("url", result[0])
        self.assertNotIn("downloadUrl", result[0])
        self.assertTrue(all(key == KEY and "apikey" not in query and query["categories"] == ["2000"]
                            for _, query, key in self.calls))
        self.assertEqual({query["indexerIds"][0] for _, query, _ in self.calls}, {"11", "22"})

    def test_accepts_an_unstated_tv_year_only_with_matching_imdb_identity(self):
        tv = {**MOVIE, "kind": "tv"}
        self.rows[11] = [release(11, "Test.Film.S01E02", categories=[{"id": 5040}], infoHash=HASH, imdbId=1234567),
                         release(11, "Test.Film.S01E02", categories=[{"id": 5040}], infoHash="1" * 40),
                         release(11, "Test.Film.2022", infoHash="2" * 40),
                         release(11, "Test.Film.2022.S01E02", infoHash="3" * 40),
                         release(11, "Test.Film.2021.S01E02", categories=[{"id": 5040}], infoHash="4" * 40,
                                 imdbId=1234567)]
        result = self.source.search("测试电影", "tv", tv)
        self.assertEqual([(r["id"], r["kind"]) for r in result], [("magnet:" + HASH, "tv")])

    def test_other_only_indexer_requires_episode_evidence_for_tv(self):
        self.write_config({"BT目录": 11})
        self.rows[11] = [release(11, "Test.Film.2022.S01", categories=[{"id": 8000}], infoHash=HASH),
                         release(11, "Test.Film.2022", categories=[{"id": 8000}], infoHash=OTHER)]
        result = self.source.search("测试电影", "tv", {**MOVIE, "kind": "tv"})
        self.assertEqual([r["id"] for r in result], ["magnet:" + HASH])
        self.assertTrue(all(query["categories"] == ["5000", "8000"] for _, query, _ in self.calls))

    def test_generic_result_without_media_evidence_requires_a_destination(self):
        self.write_config({"BT目录": 11})
        self.rows[11] = [release(11, "Test.Film.2022", categories=[{"id": 8000}], infoHash=HASH)]
        result = self.source.search("Test Film")
        self.assertEqual([(row["id"], row["kind"]) for row in result], [("magnet:" + HASH, "")])

    def test_indexers_use_their_categories_and_knaben_disambiguates_by_year(self):
        self.write_config({"Knaben": 11, "FileMood": 22})
        self.rows[11] = [release(11, "Dark.2017.S01E02", categories=[{"id": 5040}], infoHash=HASH)]
        self.rows[22] = [release(22, "暗黑.2017.EP01-10", categories=[{"id": 8000}], infoHash=OTHER)]
        work = {"title": "暗黑", "original_title": "Dark", "year": 2017, "kind": "tv"}
        results = self.source.search("暗黑", "tv", work)
        self.assertEqual({r["id"] for r in results}, {"magnet:" + HASH, "magnet:" + OTHER})
        requests = {q["indexerIds"][0]: (q["query"], q["categories"]) for _, q, _ in self.calls}
        self.assertEqual(requests, {"11": (["Dark 2017"], ["5000"]), "22": (["暗黑"], ["5000", "8000"])})

    def test_distinct_source_is_visible_even_with_many_popular_alternates(self):
        self.write_config({"Knaben": 11, "TorrentKitty": 22})
        self.rows[11] = [release(11, infoHash=f"{i:040x}", seeders=100) for i in range(1, 35)]
        self.rows[22] = [release(22, categories=[{"id": 8000}], infoHash=OTHER, seeders=1)]
        results = self.source.search("测试电影", "movie", MOVIE)
        self.assertEqual(len(results), 24)
        other = next(r for r in results if r["source"] == "Prowlarr · TorrentKitty")
        self.assertEqual((other["id"], other["seeders"]), ("magnet:" + OTHER, None))

    def test_only_resolves_matching_same_origin_pinned_proxy_and_does_not_follow_redirect(self):
        query = "?apikey=response-supplied-key&link=synthetic_Token1&file=Test.Film"
        self.rows[11] = [release(11, downloadUrl=self.base + "/11/download" + query),
                         release(11, "Test.Film.2.2022", downloadUrl=self.base + "/11/download" + query),
                         release(11, downloadUrl=self.base + "/22/download" + query),
                         release(11, downloadUrl="https://invalid.test/prowlarr/11/download" + query),
                         release(11, downloadUrl=self.base + "/11/download/" + query),
                         release(11, downloadUrl=self.base + "/11/download" + query + "&link=second"),
                         release(11, infoHash=OTHER, magnetUrl="magnet:?xt=urn:btih:" + HASH)]
        self.downloads["/prowlarr/11/download"] = (301, "magnet:?xt=urn:btih:" + HASH + "&ws=http://127.0.0.1/")
        result = self.source.search("测试电影", "movie", MOVIE)
        self.assertEqual([r["id"] for r in result], ["magnet:" + HASH])
        calls = [(path, query, key) for path, query, key in self.calls if path.endswith("/download")]
        self.assertEqual(calls, [("/prowlarr/11/download", {"link": ["synthetic_Token1"], "file": ["Test.Film"]}, KEY)])
        self.downloads["/prowlarr/11/download"] = (302, self.base + "/unexpected-destination")
        self.calls.clear()
        self.assertEqual(self.source.search("测试电影", "movie", MOVIE), [])
        self.assertNotIn("/prowlarr/unexpected-destination", [path for path, *_ in self.calls])

    def test_ignores_torrent_only_payloads_and_keeps_working_indexer_when_one_fails(self):
        self.rows = {11: 503, 22: [release(22, infoHash=HASH),
                                  release(22, downloadUrl="/prowlarr/22/download?link=token&file=film")]}
        self.downloads["/prowlarr/22/download"] = (200, None)
        self.assertEqual([r["id"] for r in self.source.search("测试电影", "movie", MOVIE)], ["magnet:" + HASH])
        self.rows[22] = 401
        with self.assertRaises(DownloadError) as raised:
            self.source.search("测试电影", "movie", MOVIE)
        for secret in (KEY, self.base, str(self.config)):
            self.assertNotIn(secret, str(raised.exception))

    def test_reload_atomically_replaced_configuration_and_reject_non_numeric_ids(self):
        self.write_config({"本地": "11"})
        with self.assertRaises(DownloadError):
            self.source.search("测试电影", "movie", MOVIE)
        self.assertFalse(self.calls)
        self.write_config({})
        self.assertEqual(self.source.search("测试电影", "movie", MOVIE), [])
        self.assertFalse(self.calls)
        self.write_config({"地区影片": 22})
        self.rows[22] = [release(22, infoHash=HASH)]
        self.assertEqual([r["id"] for r in self.source.search("测试电影", "movie", MOVIE)], ["magnet:" + HASH])
        self.assertTrue(all(query["indexerIds"] == ["22"] for _, query, _ in self.calls))

    def test_selects_a_latin_release_title_only_for_1337x(self):
        self.write_config({"52BT": 11, "1337x": 22, "BT目录": 33})
        self.rows[22] = [release(22, infoHash=HASH)]
        localized = {**MOVIE, "original_title": "測試電影", "aliases": ["Тестовый фильм", "Test Film"]}
        result = self.source.search("测试电影", "movie", localized)
        self.assertEqual([r["id"] for r in result], ["magnet:" + HASH])
        searched = {query["indexerIds"][0]: query["query"][0] for _, query, _ in self.calls}
        self.assertEqual(searched, {"11": "测试电影", "22": "Test Film", "33": "测试电影"})

    def test_free_text_variants_accept_only_known_full_titles(self):
        self.write_config({"Knaben": 11, "52BT": 22})
        self.rows[11] = [release(11, "Test.Film.2022.1080p", infoHash=HASH),
                         release(11, "Test.Film.Reboot.2022.1080p", infoHash="1" * 40)]
        self.rows[22] = [release(22, "測試電影 (2022) 1080p", infoHash=OTHER),
                         release(22, "新測試電影 (2022) 1080p", infoHash="2" * 40)]
        work = {"title": "测试电影", "original_title": "Test Film", "aliases": ["測試電影"], "free_text": True}
        results = self.source.search("测试电影", work=work)
        self.assertEqual({row["id"] for row in results}, {"magnet:" + HASH, "magnet:" + OTHER})
        queries = {query["indexerIds"][0]: query["query"][0] for _, query, _ in self.calls}
        self.assertEqual(queries, {"11": "Test Film", "22": "测试电影"})

    def test_bilingual_release_requires_the_whole_cjk_title_and_known_latin_alias(self):
        movie = {"title": "小城之春", "aliases": ["Spring in a Small Town"], "year": 1948, "kind": "movie"}
        self.write_config({"BT目录": 11, "52BT": 22})
        self.rows[11] = [release(11, "小城之春 Spring In A Small Town (1948)", categories=[{"id": 8000}],
                                 infoHash=HASH, seeders=1, leechers=1),
                         release(11, "甲小城之春 Spring In A Small Town (1948)", infoHash="1" * 40),
                         release(11, "小城之春 Spring In A Small Town (2002)", infoHash="2" * 40),
                         release(11, "小城之春 Different Film (1948)", infoHash="3" * 40),
                         release(11, "小城之春Spring In A Small Town (1948)", infoHash="4" * 40)]
        self.rows[22] = [release(22, "Spring In A Small Town - 小城之春 (1948)", infoHash=OTHER, seeders=0)]
        result = self.source.search("小城之春", "movie", movie)
        self.assertEqual([(r["id"], r["seeders"]) for r in result], [("magnet:" + OTHER, 0), ("magnet:" + HASH, None)])
        self.assertEqual(result[1]["quality"], "做种未知")

    def test_compact_cjk_season_anchors_whole_work_and_keeps_known_year_constraint(self):
        show = {"title": "怪奇物语", "aliases": ["Stranger Things"], "kind": "tv"}
        self.write_config({"BT目录": 11})
        self.rows[11] = [release(11, "怪奇物语第五季06.mp4", categories=[{"id": 8000}], infoHash=HASH),
                         release(11, "另一部怪奇物语第五季06.mp4", categories=[{"id": 8000}], infoHash="1" * 40),
                         release(11, "怪奇物语第五季06预告.mp4", categories=[{"id": 8000}], infoHash="2" * 40),
                         release(11, "怪奇物语第五季06.2021.mp4", categories=[{"id": 8000}], infoHash=OTHER)]
        result = self.source.search("怪奇物语", "tv", show)
        self.assertEqual([(r["id"], r["year"]) for r in result], [("magnet:" + HASH, None), ("magnet:" + OTHER, 2021)])
        self.assertEqual(self.source.search("怪奇物语", "tv", {**show, "year": 2022}), [])
