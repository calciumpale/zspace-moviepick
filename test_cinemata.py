"""Public MediaCMS API shape and publisher-bound download manifests."""
import unittest
from copy import deepcopy
from unittest.mock import patch

import cinemata

TOKEN = "tYXLZDHNm"
ID = "cinemata:" + TOKEN
URL = "https://cinemata.org/media/encoded/13/Relax/d1446bf8efc744f796e8852e363e38b4_RrDmS3Z.mp4?v=1621502043407"
DOC = {"uid": "d1446bf8-efc7-44f7-96e8-852e363e38b4", "allow_download": True, "is_reviewed": True,
       "is_encrypted": False, "state": "public", "media_type": "video", "user": "Relax",
       "duration": 312, "year_produced": None, "url": "https://cinemata.org/view?m=" + TOKEN,
       "title": "Taiwan: Bloggers' Further Action on Saving Losheng Sanatorium", "author_name": "Relax",
       "categories_info": [{"title": "Documentary"}],
       "license_info": {"url": "https://creativecommons.org/licenses/by-nc-nd/4.0"},
       "encodings_info": {"480": {"h264": {"status": "success", "url": URL, "size": "3.6MB"}}}}


class CinemataTests(unittest.TestCase):
    def setUp(self):
        for c in (cinemata._DETAILS,cinemata._SEARCHES,cinemata._FILES):
            c.clear()

    def test_search_deduplicates_then_rereads_selected_work(self):
        ids = [TOKEN, TOKEN, "X7lNugWXq", "bQcfO0cde", "http://other.invalid", "../escaped"]
        hits = [{"friendly_token": t, "media_type":"video", "title":"Film"} for t in ids]
        urls = []
        def metadata(path):
            urls.append(path)
            if path.startswith("search?"):
                return {"results": hits}
            return DOC if path == "media/" + TOKEN else {}
        with patch.object(cinemata, "_json", side_effect=metadata):
            self.assertEqual(cinemata.search(""), [])
            cards = cinemata.search("台湾")
            self.assertEqual([r["id"] for r in cards], [ID])
            cards[0]["title"] = "Change in caller"
            self.assertEqual(cinemata.search("Taiwan")[0]["title"], DOC["title"])
            resolved = cinemata.resolve(ID, "tv")
            self.assertEqual(resolved["license"], "CC BY-NC-ND 4.0")
            self.assertIsNone(resolved["year"])
            self.assertIsNone(resolved["files"][0]["size"])
            self.assertEqual(resolved["files"][0]["url"], URL)
            self.assertTrue(cinemata.allowed_url(URL, ID))
            self.assertFalse(cinemata.allowed_url(URL.replace("Relax", "AnotherPublisher"), ID))
            self.assertFalse(cinemata.allowed_url(URL.replace("cinemata.org", "elsewhere.invalid"), ID))
            self.assertFalse(cinemata.allowed_url(URL.replace("1621502043407","100"), ID))
        self.assertEqual(urls.count("media/"+TOKEN), 2)
        self.assertEqual(urls.count("search?q=Taiwan"), 1)
        self.assertNotIn("media/X7lNugWXq", urls)

    def test_unauthorized_or_incomplete_assets_never_resolve(self):
        for changes in ({"state":"private"},{"allow_download":False},{"is_reviewed":False},
                        {"is_encrypted":True},{"media_type":"audio"},{"url":"https://cinemata.org/view?m=other"},
                        {"license_info":{"url":"https://unapproved.invalid/licenses/by/4.0/"}},
                        {"license_info":{"url":"https://creativecommons.org/licenses/not-real/4.0/"}},
                        {"title":"Feature (Official Trailer)"},{"categories_info":[{"title":"Trailers"}]},
                        {"uid":"aaaa6bf8-efc7-44f7-96e8-852e363e38b4"}):
            with self.subTest(changes=changes), patch.object(cinemata,"_json",return_value=dict(DOC,**changes)):
                with self.assertRaises(cinemata.SourceError):
                    cinemata.resolve(ID)
        for target in ("https://elsewhere.invalid/file.mp4",URL.replace("Relax/", "Relax/%2e%2e/"),
                       URL.replace("/13/Relax/", "/13/Wrong/"), URL.replace("d1446bf8","eeeeeeee"),
                       URL+"&forward=https://elsewhere.invalid/", URL.replace("encoded","original")):
            d = deepcopy(DOC)
            d["encodings_info"]["480"]["h264"]["url"] = target
            self.assertIsNone(cinemata._record(TOKEN,d))
        with patch.object(cinemata, "_json", return_value=DOC):
            cinemata.resolve(ID)
        with patch.object(cinemata, "_json", return_value=dict(DOC, allow_download=False)):
            with self.assertRaises(cinemata.SourceError):
                cinemata.resolve(ID)
            self.assertFalse(cinemata.allowed_url(URL,ID))

    def test_report_unreachable_separately_and_title_of_an_episode(self):
        row = dict(friendly_token=TOKEN, title="Episode 3", media_type="video")
        with patch.object(cinemata,"_json",side_effect=[{"results":[row]},cinemata.SourceError("offline")]):
            with self.assertRaises(cinemata.SourceError):
                cinemata.search("Episode 3")
        with patch.object(cinemata,"_json",return_value={"results":[]}):
            self.assertEqual(cinemata.search("Episode 3"),[])
        card,_ = cinemata._record(TOKEN,dict(DOC,title="A Film – Episode 3"))
        self.assertEqual(card["kind"],"tv")

    def test_metadata_rejects_http_redirects(self):
        self.assertIsNone(cinemata._NoRedirect().redirect_request(None,None,302,"",{},"https://other.invalid"))

    def test_exact_title_skips_unrelated_description_hits(self):
        hit = {"friendly_token": TOKEN, "title": DOC["title"], "media_type":"video"}
        rows = [dict(hit, friendly_token="012345678", title="Unrelated"), hit, dict(hit, friendly_token=[])]
        with patch.object(cinemata, "_json", side_effect=[{"results":rows},DOC]) as remote:
            self.assertEqual([i["id"] for i in cinemata.search(DOC["title"])],[ID])
            self.assertEqual(remote.call_count,2)


if __name__ == "__main__":
    unittest.main()
