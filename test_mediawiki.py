"""Offline contract tests for the Action API client and the GPT-facing routes."""
import json
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import requests

import main
from lexicanum import API_URL, BASE_URL, WikiClient


class MediaWikiTests(unittest.TestCase):
    def setUp(self):
        self.client = main.app.test_client()
        wiki = patch.object(main, "scraper", WikiClient(interval=0))
        wiki.start()
        self.addCleanup(wiki.stop)
        sender = patch.object(requests.adapters.HTTPAdapter, "send")
        self.send = sender.start()
        self.addCleanup(sender.stop)
        self.send.side_effect = self.reply
        self.payload = {"parse": {"title": "Example", "revid": 123, "text": "<p>Body</p>"}}
        self.headers = {"Content-Type": "application/json; charset=utf-8"}
        self.status = 200

    def reply(self, request, **kwargs):
        self.assertEqual(request.method, "GET")
        self.assertEqual(request.url.split("?")[0], API_URL)
        self.assertTrue(kwargs["verify"])
        self.params = parse_qs(urlsplit(request.url).query, keep_blank_values=True)
        res = requests.Response()
        res.url = request.url
        res.request = request
        res.status_code = self.status
        res.headers.update(self.headers)
        res._content = json.dumps(self.payload).encode()
        res._content_consumed = True
        return res

    def test_search_term_is_data(self):
        self.payload = {"query": {"search": []}}
        for term in ("Chaos & mutation", "C++ #1? 100% / T'au", "星&action=edit", "%2B=%26"):
            result = self.client.get("/search", query_string={"q": term})
            self.assertEqual(result.json, {"query": term, "count": 0, "results": []})
            self.assertEqual(self.params["srsearch"], [term])
            self.assertEqual(self.params["action"], ["query"])
            self.assertEqual(self.params["srnamespace"], ["0"])

    def test_exact_match_is_canonical(self):
        self.payload = {"query": {"search": [{"ns": 0, "title": "Horus Heresy"}]}}
        result = self.client.get("/search?q=Horus_Heresy").json
        self.assertEqual(result["redirected_to"], "Horus Heresy")
        self.assertEqual(result["results"][0]["url"], BASE_URL + "/wiki/Horus_Heresy")

    def test_search_filters_namespaces_and_does_not_trust_urls(self):
        self.payload = {"query": {"search": [
            {"ns": 1, "title": "Talk:X"}, {"ns": 0, "title": "T'au", "url": "https://example.org"}
        ]}}
        result = self.client.get("/search?q=Tau").json
        self.assertEqual(result["results"], [{"title": "T'au", "url": BASE_URL + "/wiki/T%27au"}])

    def test_special_chars_and_wiki_redirect(self):
        name = "T'au + A/B?#1&%2B 星"
        self.payload["parse"]["title"] = "A/B %26"
        result = self.client.get("/article", query_string={"title": name})
        self.assertEqual(self.params["action"], ["parse"])
        self.assertEqual(self.params["page"], [name])
        self.assertEqual(self.params["redirects"], ["1"])
        self.assertEqual(result.json["url"], BASE_URL + "/wiki/A%2FB_%2526")
        self.assertEqual(result.json["revision"], 123)

    def test_reference_extraction_and_long_body(self):
        html = "<p>" + "x" * 13000 + "</p><h2>See also</h2><h2>Sources</h2>"
        html += '<ul><li>1: <a href="/wiki/Book">Book</a><ul><li>1a: pg. 42</li></ul></li></ul>'
        self.payload["parse"]["text"] = html
        result = self.client.get("/article?title=Example").json
        self.assertTrue(result["truncated"])
        self.assertEqual(len(result["content"]), 12000)
        self.assertEqual(result["references"], ["1: Book", "1a: pg. 42"])
        self.assertEqual(result["sources"][1]["parent_id"], "1")
        self.assertEqual(result["sources"][0]["links"], [BASE_URL + "/wiki/Book"])
        self.assertEqual(result["source"], "wh40k.lexicanum.com")

    def test_disambiguation(self):
        self.payload["parse"]["text"] = {"*": '<div class="disambig"></div><ul><li><a title="X">Y</a></li></ul>'}
        result = self.client.get("/article?title=Example").json
        self.assertEqual(result["options"], [{"title": "X", "text": "Y"}])
        self.assertNotIn("sources", result)

    def test_cache_shared_with_debug(self):
        self.client.get("/article?title=Horus+Heresy")
        self.assertEqual(self.client.get("/debug").json["h1"], "Example")
        self.assertEqual(self.send.call_count, 1)

    def test_block_redirect(self):
        self.status = 302
        self.headers["Location"] = "https://example.org/"
        self.assertEqual(self.client.get("/search?q=Test").status_code, 502)
        self.assertEqual(self.send.call_count, 1)

    def test_challenge_never_cached(self):
        self.headers["cf-mitigated"] = "challenge"
        self.assertEqual(self.client.get("/article?title=X").status_code, 403)
        self.headers.pop("cf-mitigated")
        self.assertEqual(self.client.get("/article?title=X").status_code, 200)

    def test_non_json_and_incomplete_json(self):
        self.headers["Content-Type"] = "text/html"
        self.assertEqual(self.client.get("/article?title=X").status_code, 502)
        self.headers["Content-Type"] = "application/json"
        self.payload = {}
        self.assertEqual(self.client.get("/search?q=X").status_code, 502)
        self.assertEqual(self.client.get("/article?title=X").status_code, 502)

    def test_api_errors(self):
        for code, expected in [("missingtitle", 404), ("readapidenied", 403), ("maxlag", 503),
                               ("ratelimited", 429), ("invalidtitle", 400), ("other", 502)]:
            self.payload = {"error": {"code": code, "info": "private diagnostic"}}
            result = self.client.get("/article?title=X")
            self.assertEqual(result.status_code, expected)
            self.assertNotIn("private diagnostic", result.text)

    def test_transport(self):
        for status, expected in [(403, 403), (429, 429), (404, 404), (503, 503), (504, 504), (500, 502)]:
            self.status = status
            self.assertEqual(self.client.get("/article?title=Test").status_code, expected)
        for error, expected in [(requests.ConnectTimeout, 504), (requests.ConnectionError, 503)]:
            self.send.side_effect = error("private diagnostic")
            self.assertEqual(self.client.get("/search?q=Test").status_code, expected)

    def test_input_and_routing(self):
        for path in ("/search", "/article", "/article?title=..", "/debug?title=."):
            self.assertEqual(self.client.get(path).status_code, 400)
        self.assertEqual(self.client.post("/search").status_code, 405)
        self.assertEqual(self.client.get("/unknown").status_code, 404)
        self.send.assert_not_called()
