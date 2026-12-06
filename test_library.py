"""Verify official catalog identities, live snapshot selection, and filters before paging."""
from datetime import date
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import library
from test_catalog_fixtures import write_catalog


class LibraryTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.live = Path(temporary.name)
        bundled = self.live / "bundled"
        write_catalog(bundled)
        self.enterContext(patch.object(library, "BUNDLED", bundled))
        self.enterContext(patch.object(library, "LIVE", self.live))
        self.updated = self.live / "direct"
        self.updated.mkdir()
        self.enterContext(patch.object(library, "IMDB_UPDATED", self.updated))

    def test_real_aliases_stable_ids_and_verified_filter(self):
        boards = library.boards()
        self.assertEqual([b["id"] for b in boards],
                         ["netflix", "china", "imdb", "douban", "tvmaze", "apple-movies", "new-releases"])
        self.assertTrue(all(b["counts"]["movie"] for b in boards if b["id"] not in ("tvmaze", "new-releases")))
        self.assertTrue(all(b["counts"]["tv"] for b in boards
                            if b["id"] not in ("douban", "apple-movies", "new-releases")))
        all_rows = library.all_items()
        self.assertEqual(len({i["id"] for i in all_rows}), len(all_rows))
        for term, title in (("Nighttime Series Fixture", "夜间片名样片"), ("夜间片名样片", "夜间片名样片")):
            self.assertEqual(library.items("netflix", query=term, limit=1)["items"][0]["title"], title)
        self.assertIsNone(library.find("tmdb:tv:1396"))
        with self.assertRaises(ValueError):
            library.items("tmdb")
        self.assertEqual(library.find("netflix:980002")["page_url"], "https://www.netflix.com/hk/title/980002")
        selected = {row["id"] for row in all_rows if row["board"] == "china" and row["kind"] == "tv"}
        result = library.items("all", kind="tv", only_ids=selected, page=2, limit=3)
        self.assertGreater(result["total"], 100)
        self.assertTrue(all(i["id"] in selected for i in result["items"]))
        self.assertEqual(len(result["items"]), 3)
        self.assertEqual(library.items("all", only_ids=set())["total"], 0)
        self.assertEqual(library.items("all", query="...")["total"], 0)

    def test_newer_public_mount_updates_without_restart_and_failure_falls_back(self):
        path = self.updated / "imdb.json"
        data = json.loads((library.BUNDLED / "imdb.json").read_text())
        older = data["as_of"]
        data["as_of"] = "2027-01-15"
        data["movies"][0].update(title="Current sample", original_title="Original sample",
                                outbound="https://unapproved.invalid/download")
        path.write_text(json.dumps(data))
        current = library.items("imdb", "Original sample")["items"][0]
        self.assertEqual(current["title"], "Current sample")
        self.assertNotIn("outbound", current)
        self.assertEqual(library.boards()[2]["as_of"], "2027-01-15")
        data["source_url"] = "https://unapproved.invalid/"
        path.write_text(json.dumps(data))
        self.assertEqual(library.boards()[2]["as_of"], older)
        self.assertFalse(library.items("imdb", "Current sample")["items"])
        path.write_text("{")
        self.assertEqual(library.boards()[2]["as_of"], older)

    def test_nightly_netflix_and_iqiyi_snapshots_replace_older_shelves(self):
        for board, filename in (("netflix", "catalog.json"), ("china", "iqiyi.json")):
            with self.subTest(board=board):
                snapshot = json.loads((library.BUNDLED / filename).read_bytes())
                snapshot["as_of"] = "2099-01-01"
                snapshot["movies"][0]["title"] = "片单夜间更新样片"
                (self.updated / filename).write_text(json.dumps(snapshot, ensure_ascii=False))
                self.assertEqual(library.board_info(board)["as_of"], "2099-01-01")
                self.assertEqual(library.items(board, "片单夜间更新样片")["total"], 1)

    def test_malformed_work_does_not_hide_complete_newer_catalog(self):
        snapshot = json.loads((library.BUNDLED / "catalog.json").read_bytes())
        valid = snapshot["movies"][0]
        snapshot["as_of"] = "2099-01-01"
        valid["title"] = "新片单正常影片"
        snapshot["movies"].insert(0, {**valid, "id": "988800", "url": "http://invalid.example"})
        (self.updated / "catalog.json").write_text(json.dumps(snapshot))

        with (self.assertLogs("library", "WARNING") as messages,
              patch.object(library, "_load", wraps=library._load) as read):
            page = library.items("netflix", query="正常影片", include_info=True)
        read.assert_called_once_with("netflix")
        self.assertIn("board=netflix snapshot=catalog.json kind=movie invalid=1 total=2", messages.output[0])
        self.assertEqual([card["id"] for card in page["items"]], ["netflix:" + valid["id"]])
        self.assertEqual(page["info"]["as_of"], "2099-01-01")
        self.assertIsNone(library.find("netflix:988800"))

    def test_imdb_typed_rankings_identities_and_posters(self):
        imdb = [item for item in library.all_items() if item["board"] == "imdb"]
        self.assertTrue(imdb)
        self.assertTrue(any(item["poster"] for item in imdb))
        for kind in ("movie", "tv"):
            typed = [item for item in imdb if item["kind"] == kind]
            self.assertTrue(typed)
            ranked = [item["rank"] for item in typed if "rank" in item]
            self.assertEqual(ranked, sorted(ranked))
            card = typed[0]
            self.assertEqual(card["id"], "imdb:" + card["imdb_id"])
            self.assertEqual(card["page_url"], "https://www.imdb.com/title/" + card["imdb_id"] + "/")
            self.assertEqual(library.items("all", card["imdb_id"])["items"][0]["id"], card["id"])
            self.assertEqual(library.find(card["id"]), card)
        sample = {"id": "tt0111161", "type": "movie", "title": "Example",
                  "url": "https://www.imdb.com/title/tt0903747/"}
        self.assertIsNone(library._card("imdb", sample, "movie", {}))
        sample.update(url="https://www.imdb.com/title/tt0111161/",
                      poster="https://m.media-amazon.com.unapproved.invalid/images/M/example.jpg")
        self.assertEqual(library._card("imdb", sample, "movie", {})["poster"], "")
        sample["poster"] = "https://images.metahub.space/poster/small/tt0903747/img"
        self.assertEqual(library._card("imdb", sample, "movie", {})["poster"], "")
        sample["poster"] = "https://images.metahub.space/poster/small/tt0111161/img"
        self.assertEqual(library._card("imdb", sample, "movie", {})["poster"], sample["poster"])
        sample["poster"] = "https://static.tvmaze.com/uploads/images/medium_portrait/617/1544931.jpg"
        self.assertEqual(library._card("imdb", sample, "movie", {})["poster"], "")
        sample.update(id="tt38268282", type="tv", url="https://www.imdb.com/title/tt38268282/",
                      poster_source="TVmaze", poster_page="https://www.tvmaze.com/shows/90817/steel-ball-run-jojos-bizarre-adventure")
        self.assertEqual(library._card("imdb", sample, "tv", {})["poster_page"], sample["poster_page"])

    def test_previous_picker_charts_keep_work_identity_and_movies_only_ranking(self):
        china = library.items("china", kind="tv", limit=10)
        self.assertEqual(library.items("china-new", kind="tv", limit=10), china)
        self.assertTrue(all(row["board"] == "china" for row in china["items"]))
        self.assertEqual(library.find(china["items"][0]["id"])["title"], china["items"][0]["title"])
        first_page = library.items("douban", kind="movie", limit=24)
        second_page = library.items("douban", kind="movie", limit=24, page=2)
        self.assertEqual(library.items("douban", kind="tv")["total"], 0)
        self.assertGreater(first_page["total"], 48)
        self.assertFalse({row["id"] for row in first_page["items"]} & {row["id"] for row in second_page["items"]})
        work = first_page["items"][0]
        self.assertEqual(library.find(work["id"]), work)
        self.assertTrue(work["poster"].startswith("https://img"))
        self.assertEqual(work["rating_source"], "豆瓣")
        self.assertGreater(work["rating"], 0)

    def test_chinese_library_adds_older_movies_and_dramas_without_duplicating_recent_titles(self):
        recent = library.items("china-new", kind="movie", limit=1)["items"][0]

        def douban(title, year, identifier, kind):
            return {"id": identifier, "title": title, "year": year, "type": kind,
                    "url": f"https://movie.douban.com/subject/{identifier}/", "rating": 8.1}

        snapshot = {
            "source": "豆瓣", "source_url": "https://m.douban.com/rexxar/api/v2/movie/recommend",
            "as_of": "2026-12-05",
            "movies": [douban(recent["title"], recent["year"], "989001", "movie"),
                       douban("旧影样片", "1962", "989002", "movie")],
            "series": [douban("旧剧样片", "1984", "989003", "tv")],
        }
        (self.updated / "douban_chinese.json").write_text(json.dumps(snapshot, ensure_ascii=False))
        imdb = {
            "source": "IMDb", "source_url": "https://developer.imdb.com/non-commercial-datasets/",
            "as_of": "2026-12-05",
            "movies": [{"id": "tt98700123", "title": "舊影樣片", "aliases": ["旧影样片"],
                        "year": "1962", "type": "movie", "genres": ["Sci-Fi"], "rating": 8.5,
                        "url": "https://www.imdb.com/title/tt98700123/"}],
            "series": [{"id": "tt98700124", "title": "补充剧集", "year": "1984", "type": "tv",
                        "url": "https://www.imdb.com/title/tt98700124/"}],
        }
        (self.updated / "chinese_catalog.json").write_text(json.dumps(imdb, ensure_ascii=False))
        extended = library.items("china", "样片")
        self.assertEqual({x["title"] for x in extended["items"]}, {"旧影样片", "旧剧样片"})
        self.assertEqual(library.find("douban:989003")["kind"], "tv")
        self.assertEqual(library.find("imdb:tt98700124")["title"], "补充剧集")
        self.assertEqual(library.items("china-new", "样片"), extended)
        enriched = library.items("china", "样片", genre="科幻")["items"][0]
        self.assertEqual((enriched["id"], enriched["rating"], enriched["rating_source"]),
                         ("douban:989002", 8.1, "豆瓣"))
        self.assertFalse(library.items("douban", kind="tv")["items"])
        duplicate = [x for x in library.items("china", recent["title"])["items"]
                     if (x["title"], x["year"], x["kind"]) == (recent["title"], recent["year"], "movie")]
        self.assertEqual([x["id"] for x in duplicate], [recent["id"]])

    def test_genre_sort_and_verified_ids_are_applied_before_paging(self):
        def show(identifier, released, genres, rating=None):
            return {"id": identifier, "type": "tv", "title": f"Title {identifier}",
                    "url": f"https://www.tvmaze.com/shows/{identifier}/example", "release_date": released,
                    "genres": genres, "rating": rating}

        snapshot = {"source": "TVmaze", "as_of": "2099-01-01", "source_url": "https://www.tvmaze.com/api",
                    "movies": [], "series": [show("10001", "2022-07-12", ["Science-Fiction"]),
                                            show("10002", "2022-03-13", ["Science-Fiction", "Mystery"], 9.1),
                                            show("10003", "2023-01-01", ["Romance"], 9.9),
                                            show("10004", "2022-11-05", ["Science-Fiction"], 7.1)]}
        (self.updated / "tvmaze.json").write_text(json.dumps(snapshot))
        dates = library.items("tvmaze", genre="科幻", sort="date", page=2, limit=1)
        self.assertEqual((dates["items"][0]["id"], dates["total"], dates["pages"]), ("tvmaze:10001", 3, 3))
        self.assertEqual(dates["genres"], ["科幻", "悬疑", "爱情"])
        rated = library.items("tvmaze", genre="科幻", sort="rating")
        self.assertEqual([row["id"] for row in rated["items"]], ["tvmaze:10002", "tvmaze:10004", "tvmaze:10001"])
        direct = library.items("tvmaze", genre="科幻", sort="rating", only_ids={"tvmaze:10001", "tvmaze:10003"})
        self.assertEqual([row["id"] for row in direct["items"]], ["tvmaze:10001"])
        self.assertEqual(direct["genres"], ["科幻", "爱情"])

    def test_recent_releases_use_real_dates_and_roll_two_calendar_months(self):
        def work(identifier, kind, released, title):
            has_slug = kind == "tv"
            return {"id": identifier, "title": "期限样片 " + title, "type": kind, "year": "2026",
                    "url": (f"https://www.tvmaze.com/shows/{identifier}/sample" if has_slug
                            else f"https://itunes.apple.com/us/movie/sample/id{identifier}"),
                    "release_date": released, "genres": ["Science-Fiction"]}

        common = {"as_of": "2099-01-01"}
        apple = {**common, "source": "Apple", "source_url": library.APPLE_SOURCE, "series": [],
                 "movies": [work("101", "movie", "2026-10-06", "边界电影"),
                            work("102", "movie", "2026-10-05", "过期电影")]}
        tvmaze = {**common, "source": "TVmaze", "source_url": "https://www.tvmaze.com/api", "movies": [],
                  "series": [work("201", "tv", "2026-12-06", "已播剧"),
                             work("202", "tv", "2026-12-07", "待播剧"),
                             work("203", "tv", "", "未知日期"),
                             work("204", "tv", "2026-12-06", "已播剧")]}
        for filename, data in (("apple_movies.json", apple), ("tvmaze.json", tvmaze)):
            (self.updated / filename).write_text(json.dumps(data, ensure_ascii=False))
        with patch.object(library, "_today", return_value=date(2026, 12, 6)):
            meta = library.board_info("new-releases")
            self.assertEqual((meta["date_start"], meta["date_end"]), ("2026-10-06", "2026-12-06"))
            result = library.items("new-releases", "期限样片", genre="科幻")
            self.assertEqual([row["id"] for row in result["items"]], ["tvmaze:201", "apple-movies:101"])
            self.assertEqual(library.items("new-releases", "期限样片", kind="movie")["total"], 1)
        with patch.object(library, "_today", return_value=date(2026, 12, 7)):
            result = library.items("new-releases", "期限样片")
            self.assertEqual([row["id"] for row in result["items"]], ["tvmaze:202", "tvmaze:201"])


if __name__ == "__main__":
    unittest.main()
