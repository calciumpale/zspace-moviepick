import unittest
from unittest.mock import patch

import public_direct as source
from test_catalog_fixtures import owned_entry


class PublicDirectTests(unittest.TestCase):
    def test_exact_alias_year_and_media_type_disambiguate(self):
        for title in ("SITA SINGS THE BLUES", "蓝调女神", "藍調女神"):
            rows = source.match(title, 2008, "movie")
            self.assertEqual([r["id"] for r in rows], ["public:sita-sings-the-blues"])
        self.assertEqual(source.match("Sita", 2008), [])
        self.assertEqual(source.match("蓝调女神", 2025), [])
        self.assertEqual(source.match("蓝调女神", 2008, "tv"), [])
        self.assertEqual(source.search("蓝调女神（2009）"), [])
        self.assertEqual(len(source.search("蓝调女神 (2008)")), 1)

    def test_nasa_series_has_seven_distinct_full_episodes_and_order(self):
        rows = source.search("NASA Explorers")
        self.assertEqual([r["id"] for r in rows], [f"public:nasa-explorers-s04e{n:02}" for n in range(1, 8)])
        self.assertEqual(len({r["thumb"] for r in rows}), 7)
        result = source.resolve(rows[4]["id"], "tv")
        self.assertEqual(result["filename"], "NASA Explorers S04E05.mp4")
        self.assertEqual(result["folder"], "NASA Explorers")
        self.assertEqual(result["size"], 97444442)
        self.assertNotIn("folder", source.resolve(rows[4]["id"], "movie"))
        self.assertEqual(source.match("NASA Explorers", 2020, "tv"), [])

    def test_content_url_is_exactly_bound_to_one_id(self):
        first, second = source.search("NASA Explorers")[:2]
        u = source.resolve(first["id"])["url"]
        self.assertTrue(source.allowed_url(u, first["id"]))
        self.assertFalse(source.allowed_url(u, second["id"]))
        for other in (u+"?download=1", u+"#frag", u.replace("https:", "http:"),
                      u.replace("https://", "https://user@"), u.replace(".gov/", ".gov.example/"),
                      u.replace("/video/", "/video/../video/"), None, False):
            self.assertFalse(source.allowed_url(other, first["id"]))
        self.assertFalse(source.allowed_url(u, "public:unknown"))
        with self.assertRaises(ValueError):
            source.resolve(u)

    def test_file_identity_and_nondestructive_catalog_reads(self):
        rows = source.catalog()
        self.assertGreaterEqual(len(rows), 8)
        for row in rows:
            resolved = source.resolve(row["id"])
            self.assertGreater(row["duration"], 200)
            self.assertEqual(resolved["size"], resolved["files"][0]["size"])
            self.assertTrue(source.allowed_url(resolved["url"], row["id"]))
            self.assertNotIn("url", row)
        sita = source.resolve("public:sita-sings-the-blues")
        self.assertEqual(sita["files"][0]["sha256"], "74b99f5cf3424e904c28f47f89874b2ed9c09644a41f6f933054d0fdd3ecfcb0")
        rows[0]["aliases"].append("bad")
        self.assertEqual(source.match("bad"), [])

    def test_hong_kong_short_uses_production_year_and_only_its_licensed_file(self):
        rows = source.match("Hong Kong Snapshots", 2022, "movie")
        self.assertEqual([item["title"] for item in rows], ["香港抓拍"])
        self.assertEqual(source.match("香港抓拍", 2023), [])
        card = rows[0]
        self.assertIn("粤语", card["description"])
        self.assertEqual(card["boards"], [])
        self.assertEqual(card["size"], 62118375)
        file = source.resolve(card["id"])["files"][0]
        self.assertTrue(source.allowed_url(file["url"], card["id"]))
        self.assertFalse(source.allowed_url(file["url"].partition("?")[0], card["id"]))
        self.assertFalse(source.allowed_url(file["url"].replace("mp4?v=", "mp4?next="), card["id"]))

    def test_netflix_is_only_the_official_open_release(self):
        netflix = [row for row in source.catalog() if "netflix" in row["boards"]]
        self.assertEqual([row["id"] for row in netflix], ["public:sol-levante"])
        row = netflix[0]
        self.assertEqual(source.match("旭日东升", 2020, "movie")[0]["id"], row["id"])
        self.assertEqual(row["netflix_id"], "81017017")
        self.assertIn("母版", row["quality"])
        self.assertEqual(row["size"], 37392798951)
        self.assertEqual(row["size"], source.resolve(row["id"])["files"][0]["size"])
        self.assertEqual(source.match("Meridian", 2016), [])

    def test_domestic_archive_redirect_keeps_exact_file_identity(self):
        entry = owned_entry("sample-archive", "馆藏样片")
        with patch.dict(source._ENTRIES, {entry[0]["id"]: entry}):
            card = source.match("馆藏样片", 2000, "movie")[0]
            original = source.resolve(card["id"])["url"]
            item = original.removeprefix("https://archive.org/download/")
            replica = "https://ia601909.us.archive.org/31/items/" + item
            self.assertTrue(source.allowed_url(replica, card["id"]))
            self.assertFalse(source.allowed_url(replica + "?download=1", card["id"]))
            self.assertFalse(source.allowed_url(replica.replace(".org/", ".org.example/"), card["id"]))
            self.assertFalse(source.allowed_url(replica.rsplit("/", 1)[0] + "/unrelated.mp4", card["id"]))

    def test_domestic_documentary_episodes_share_a_series_folder(self):
        entries = [owned_entry(f"series-{i:02d}", f"样片系列第 {i} 集", kind="tv",
                               filename=f"样片系列 S01E{i:02d}.mp4", folder="样片系列") for i in range(1, 8)]
        with patch.dict(source._ENTRIES, {entry[0]["id"]: entry for entry in entries}):
            episodes = source.search("样片系列")
            self.assertEqual(len(episodes), 7)
            for episode, card in enumerate(episodes, 1):
                plan = source.resolve(card["id"], "tv")
                self.assertEqual(plan["folder"], "样片系列")
                self.assertTrue(plan["filename"].startswith(f"样片系列 S01E{episode:02d}"))
                self.assertTrue(source.allowed_url(plan["url"], card["id"]))


if __name__ == "__main__":
    unittest.main()
