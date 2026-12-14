"""Read only the English WH40K wiki, through its documented MediaWiki API."""
from __future__ import annotations

import hashlib
import time
from collections import OrderedDict
from dataclasses import dataclass
from threading import Lock
from urllib.parse import quote

import requests

BASE_URL = "https://wh40k.lexicanum.com"
API_URL = BASE_URL + "/mediawiki/api.php"
AGENT = "LexicanumReader/1.0 (https://github.com/Meoweeed15g/lexicanum-api; read-only)"


class WikiError(Exception):
    def __init__(self, status=502):
        self.status = status


def article_url(title):
    if not isinstance(title, str) or title.strip() in ("", ".", ".."):
        raise WikiError()
    return BASE_URL + "/wiki/" + quote(title.replace(" ", "_"), safe="")


@dataclass(frozen=True)
class Page:
    title: str
    url: str
    content: str
    revision: int | None


def _json(params):
    # The caller can supply a title or search term, never a host, URL or HTML.
    response = requests.get(
        API_URL, params={"format": "json", "formatversion": 2, **params},
        headers={"User-Agent": AGENT, "Accept": "application/json"},
        timeout=(4, 14), allow_redirects=False,
    )
    if response.headers.get("cf-mitigated") == "challenge":
        raise WikiError(403)
    response.raise_for_status()
    if response.status_code != 200 or "application/json" not in response.headers.get("Content-Type", "").lower():
        raise WikiError()
    data = response.json()
    if not isinstance(data, dict):
        raise WikiError()
    if "error" in data:
        error = data["error"]
        code = str(error.get("code")) if isinstance(error, dict) else None
        raise WikiError({
            "missingtitle": 404, "nosuchpageid": 404, "invalidtitle": 400,
            "readapidenied": 403, "permissiondenied": 403, "ratelimited": 429,
            "maxlag": 503, "readonly": 503, "timeout": 504,
        }.get(code, 502))
    return data


def _search(query):
    data = _json({"action": "query", "list": "search", "srnamespace": 0,
                  "srsearch": query, "srlimit": 8, "srprop": ""})
    result = data.get("query")
    if not isinstance(result, dict) or not isinstance(result.get("search"), list):
        raise WikiError()
    matches = []
    for row in result["search"][:8]:
        if not isinstance(row, dict) or "title" not in row:
            raise WikiError()
        if row.get("ns") == 0:
            title = row["title"]
            matches.append({"title": title, "url": article_url(title)})
    return matches


def _article(title):
    data = _json({"action": "parse", "page": title, "redirects": 1, "prop": "text|revid"})
    page = data.get("parse")
    if not isinstance(page, dict):
        raise WikiError()
    canonical = page.get("title")
    url = article_url(canonical)
    html = page.get("text")
    if isinstance(html, dict):
        html = html.get("*")
    if not isinstance(html, str) or not html.strip():
        raise WikiError()
    return Page(canonical, url, html, page.get("revid"))


class WikiClient:
    """One worker: space requests and reuse only validated results briefly."""
    def __init__(self, interval=5, ttl=300):
        self.interval = interval
        self.ttl = ttl
        self.lock = Lock()
        self.cache = OrderedDict()
        self.next_request = 0

    def _load(self, loader, term):
        key = (loader, hashlib.sha256(term.encode()).digest())
        with self.lock:
            now = time.monotonic()
            entry = self.cache.get(key)
            if entry and entry[0] > now:
                self.cache.move_to_end(key)
                return entry[1]
            if now < self.next_request:
                time.sleep(self.next_request - now)
            self.next_request = time.monotonic() + self.interval
            result = loader(term)
            if self.ttl and (not isinstance(result, Page) or len(result.content) <= 500_000):
                self.cache[key] = (time.monotonic() + self.ttl, result)
                if len(self.cache) > 32:
                    self.cache.popitem(last=False)
            return result

    def search(self, query):
        return self._load(_search, query)

    def get(self, title):
        return self._load(_article, title.replace("_", " "))
