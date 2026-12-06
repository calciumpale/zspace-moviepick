import tempfile
import unittest
import json
import time
from pathlib import Path
from unittest.mock import patch
from contextlib import contextmanager

from matches import Matcher, probe, same_work
from transfers import Queue


MOVIE = {"id": "tmdb:movie:7", "title": "同名电影", "aliases": ["The Film"], "kind": "movie",
         "year": 2026, "tmdb_id": 7}
MATCH = {"id": "blender:fixture", "title": "The Film", "kind": "movie", "year": 2026}


class Provider:
    def search(self, query):
        return [] if not query else [dict(MATCH, year=1998), MATCH]

    def resolve(self, identifier, kind):
        return dict(title="The Film", files=[{"name": "full.mp4", "url": "https://example.test/full.mp4",
                                               "size": 2000}])


class MatchTests(unittest.TestCase):
    def test_same_year_releases_only_compare_plausible_works(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            queue = Queue(root / "data", root / "movie", root / "tv", Provider(), workers=1)
            matcher = Matcher(queue, Provider())
            unrelated = [dict(MATCH, id=f"video:{i}", title=f"别的影片{i}") for i in range(60)]
            verified = unrelated + [MATCH, dict(MATCH, id="exact", title="无同名", imdb_id="tt1", year=2020)]
            with queue.db() as db:
                db.executemany("INSERT INTO direct_checks VALUES (?,?,?)",
                               ((card["id"], json.dumps(card), time.time() + 300) for card in verified))
            works = [dict(MOVIE, id=f"catalog:{i}", title=f"档案{i}", aliases=[]) for i in range(100)]
            works += [MOVIE, dict(MOVIE, id="exact-id", title="另译", aliases=[], imdb_id="tt1"),
                      dict(MOVIE, id="wrong-id", title="无同名", aliases=[], imdb_id="tt2", year=2020)]
            with patch("matches.same_work", wraps=same_work) as compare:
                self.assertEqual(matcher.verified_metadata(works), {MOVIE["id"], "exact-id"})
            self.assertLessEqual(compare.call_count, 3, "unrelated titles from the same year were compared")

    def test_requires_release_and_kind_or_exact_tmdb_identity(self):
        self.assertTrue(same_work(MOVIE, MATCH))
        self.assertFalse(same_work(MOVIE, dict(MATCH, year=1998)))
        self.assertFalse(same_work(MOVIE, dict(MATCH, kind="tv")))
        self.assertFalse(same_work(MOVIE, dict(MATCH, year=None)))
        self.assertTrue(same_work(MOVIE, dict(MATCH, title="Another Title", year=None, tmdb_id=7)))
        self.assertFalse(same_work(MOVIE, dict(MATCH, tmdb_id=9)))
        netflix = dict(MOVIE, id="netflix:42", year=None, tmdb_id=None)
        self.assertTrue(same_work(netflix, dict(MATCH, netflix_id=42)))
        self.assertFalse(same_work(netflix, dict(MATCH, netflix_id=44)))
        imdb = dict(MOVIE, id="imdb:tt0111161", imdb_id="tt0111161", tmdb_id=None)
        self.assertTrue(same_work(imdb, dict(MATCH, imdb_id="tt0111161", title="Original release", year=None)))
        self.assertFalse(same_work(imdb, dict(MATCH, imdb_id="tt0903747")))

    def test_files_must_be_reachable_before_cache_or_download(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            provider = Provider()
            queue = Queue(root / "data", root / "movie", root / "tv", provider, workers=1)
            checked = []
            def verify(_, candidate):
                checked.append(candidate)
                return candidate

            matcher = Matcher(queue, provider, verify)
            self.assertEqual(matcher.match(MOVIE), ("found", [MATCH]))
            self.assertEqual(checked, [MATCH])
            self.assertEqual(matcher.statuses(), {MOVIE["id"]: "found"})
            self.assertEqual(queue.enqueue(MATCH["id"], "movie")["status"], "queued")
            with self.assertRaises(ValueError):
                queue.enqueue(MOVIE["id"], "movie")
            restored = Matcher(queue, provider, lambda *_: self.fail("cached match lost"))
            self.assertEqual(restored.match(MOVIE), ("found", [MATCH]))

    def test_probe_requires_actual_container_header_and_expected_size(self):
        class Response:
            status_code = 206
            headers = {"Content-Type": "video/mp4", "Content-Range": "bytes 0-255/2000"}

            def iter_content(self, count):
                return iter((self.data.ljust(count, b"\0"),))

        response = Response()

        @contextmanager
        def source(*args, **kwargs):
            yield response

        with patch("matches._response", side_effect=source):
            response.data = b"<html>not a movie</html>"
            self.assertIsNone(probe(Provider(), MATCH))
            response.data = b"\x00\x00\x00\x18ftypisom"
            self.assertEqual(probe(Provider(), MATCH)["size"], 2000)
            response.headers["Content-Range"] = "bytes 0-255/3000"
            self.assertIsNone(probe(Provider(), MATCH))
