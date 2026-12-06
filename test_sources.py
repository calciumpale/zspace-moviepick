from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
import sources


class SourceTests(unittest.TestCase):
    def setUp(self):
        stub = patch.object(sources.cinemata, "search", return_value=[])
        stub.start()
        self.addCleanup(stub.stop)

    def test_catalog_search_and_publisher_media_ids(self):
        with (patch.object(sources, "_archive_search", return_value=[]),
              patch.object(sources, "_commons_search", return_value=[])):
            catalog = sources.search("")
            self.assertEqual(len(catalog), len({row["id"] for row in catalog}))
            self.assertEqual(catalog[0]["id"], "blender:singularity")
            years = [r["year"] or 0 for r in catalog]
            self.assertEqual(years, sorted(years, reverse=True))
            for row in catalog:
                if row["source"] == "Zenodo":
                    self.assertEqual(row["poster"], "")  # These deposits have no publisher-provided cover.
                else:
                    self.assertTrue(row["poster"].startswith("https://"))
                self.assertGreater(row["duration"], 0)
                self.assertTrue(row["genres"])
                self.assertEqual(row["size"], sources.resolve(row["id"])["size"])
            for query, wanted in (("精靈驚魂", "sprite-fright"), ("科幻", "singularity"), ("大兔子", "big-buck-bunny"),
                                  ("Caminandes S01E03", "caminandes-3"), ("wing it!", "wing-it")):
                with self.subTest(query=query):
                    self.assertIn("blender:" + wanted, [row["id"] for row in sources.search(query)])
            film = sources.resolve("blender:singularity")
            for value in (film["page_url"], film["poster"], film["url"].replace("f91fd74e-a81f-48ec-b92b-c9504ac46e31",
                                                                               "1ba07bbb-1456-4293-99a6-833fa450eda0")):
                self.assertFalse(sources.allowed_url(value, film["id"]))
            self.assertEqual(film["license"], "CC BY-SA")

    def test_offline_featured_series_and_movie(self):
        with patch.object(sources, "_json", side_effect=AssertionError("unexpected network request")):
            picks = sources.search("")
            self.assertGreaterEqual(len(picks), 6)
            self.assertEqual({c["kind"] for c in picks}, {"movie", "tv"})
            for pick in picks:
                plan = sources.resolve(pick["id"], pick["kind"])
                self.assertTrue(sources.allowed_url(plan["url"], pick["id"]))
                self.assertGreater(plan["size"], 0)
            episode = sources.resolve("blender:caminandes-2", "tv")
            self.assertEqual((episode["folder"], episode["files"][0]["name"]), ("Caminandes", "Caminandes S01E02.mp4"))
            self.assertEqual(sources.resolve("blender:daily-dweebs", "movie")["files"][0]["name"], "The Daily Dweebs.mp4")

    def test_known_origins_and_redirect_boundaries(self):
        key = "ia:classic-film"
        self.assertTrue(sources.allowed_url("https://dn600301.us.archive.org/5/items/classic-film/film.mp4", key))
        for url in ["http://archive.org/download/classic-film/film.mp4",
                    "https://ia800000.us.archive.org.example.com/0/items/classic-film/film.mp4",
                    "https://archive.org:443/download/classic-film/film.mp4",
                    "https://archive.org/download/another-film/film.mp4",
                    "https://archive.org/download/classic-film/%2e%2e%2fmovie.mp4",
                    "https://archive.org/download/classic-film/video.txt"]:
            self.assertFalse(sources.allowed_url(url, key), url)
        candidate = sources.resolve("blender:daily-dweebs")
        self.assertFalse(sources.allowed_url(candidate["url"], "blender:caminandes-2"))
        self.assertFalse(sources.allowed_url(candidate["url"], "https://example.com/video.mp4"))

    def test_archive_rechecks_license_and_derivative(self):
        info = dict(identifier="classic-film", title="Classic Film", mediatype="movies", collection=["classic_tv"],
                    licenseurl="http://creativecommons.org/licenses/publicdomain/")
        files = [dict(name="episode.mp4", format="h.264", original="episode.mpg", size="3000", length="1500",
                      sha1="1" * 40), dict(name="episode.ogv", size="4000", original="episode.mpg", length="1500")]
        payload = dict(metadata=info, files=files)
        with patch.object(sources, "_json", return_value=payload):
            selected = sources.resolve("ia:classic-film")
            self.assertEqual(selected["kind"], "tv")
            self.assertEqual(selected["files"][0]["name"], "episode.mp4")
            self.assertEqual(selected["files"][0]["sha1"], "1" * 40)
            files.append(dict(name="next.mp4", size="3000", length="1495", original="next.mpg"))
            with self.assertRaises(sources.SourceError):
                sources.resolve("ia:classic-film")
            info["licenseurl"] = "https://example.com"
            with self.assertRaises(sources.SourceError):
                sources.resolve("ia:classic-film")

    def test_commons_query_and_reresolution(self):
        sample = dict(pageid=42, ns=6, index=1, title="File:Example Film.webm", imageinfo=[dict(
            duration=630, size=573472, sha1="a" * 40,
            url="https://upload.wikimedia.org/wikipedia/commons/a/ab/Example_Film.webm?utm_source=commons.wikimedia.org",
            thumburl="https://thumb.wikimedia.org/wikipedia/commons/thumb/a/ab/example.jpg?utm_source=test",
            extmetadata={"LicenseShortName": {"value": "Public domain"}, "Categories": {"value": "Films of 1950"}})])
        with patch.object(sources, "_commons_query", return_value=[sample]):
            selected = sources.resolve("commons:42", "tv")
            self.assertEqual(selected["kind"], "movie")
            self.assertEqual(selected["files"][0]["sha1"], "a" * 40)
            self.assertNotIn("?", selected["url"])
            self.assertTrue(sources.allowed_url(selected["url"], "commons:42"))
            sample["imageinfo"][0]["duration"] = 10
            with self.assertRaises(sources.SourceError):
                sources.resolve("commons:42")

    def test_partial_failure_and_failure_of_both_sources(self):
        with (patch.object(sources, "_archive_search", side_effect=sources.SourceError("offline")),
              patch.object(sources, "_commons_search", return_value=[])):
            self.assertEqual(sources.search("No such title"), [])
        with (patch.object(sources, "_json", side_effect=sources.SourceError("offline")),
              patch.object(sources.cinemata, "search", side_effect=sources.cinemata.SourceError("offline"))):
            self.assertTrue(sources.search("钢铁之泪"))
            with self.assertRaises(sources.SourceError):
                sources.search("No such title")
            with self.assertRaises(sources.SourceError):
                sources.search("露西秀")


if __name__ == "__main__":
    unittest.main()
