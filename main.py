import os
import re
from copy import copy
from urllib.parse import quote, unquote, urljoin, urlsplit

import cloudscraper
import requests
from bs4 import BeautifulSoup, NavigableString
from cloudscraper.exceptions import CaptchaException, CloudflareException
from flask import Flask, abort, jsonify, make_response, request
from werkzeug.exceptions import HTTPException

app = Flask(__name__)

scraper = cloudscraper.create_scraper(
    browser={
        'browser': 'chrome',
        'platform': 'windows',
        'mobile': False
    }
)

BASE_URL = "https://wh40k.lexicanum.com"


def article_url(title):
    # Requests normalizes bare dot segments even after URL quoting.
    if title in ("", ".", ".."):
        abort(make_response(jsonify({"error": "Invalid article title"}), 400))
    slug = quote(title.replace(" ", "_"), safe="")
    return f"{BASE_URL}/wiki/{slug}"


def fetch_page(url, *, params=None):
    response = scraper.get(url, params=params, timeout=20, allow_redirects=True)
    response.raise_for_status()
    # A redirect without a destination or a no-content response isn't a wiki page.
    if response.status_code in (204, 205) or 300 <= response.status_code < 400:
        raise requests.HTTPError("No usable page returned", response=response)
    return response


@app.errorhandler(requests.RequestException)
@app.errorhandler(CloudflareException)
@app.errorhandler(CaptchaException)
def upstream_error(error):
    # Requests treats error responses as false, even when a status is available.
    status = None
    if isinstance(error, requests.HTTPError) and error.response is not None:
        status = error.response.status_code
    if status == 403:
        return jsonify({"error": "Lexicanum denied access"}), 403
    if status == 404:
        return jsonify({"error": "Lexicanum page not found"}), 404
    if status == 429:
        return jsonify({"error": "Lexicanum rate limit exceeded"}), 429
    if status == 503:
        return jsonify({"error": "Lexicanum is temporarily unavailable"}), 503
    # ConnectTimeout is also a ConnectionError.
    if isinstance(error, requests.Timeout) or status in (408, 504):
        return jsonify({"error": "Lexicanum request timed out"}), 504
    if isinstance(error, (requests.ConnectionError, CloudflareException, CaptchaException)):
        return jsonify({"error": "Could not reach Lexicanum"}), 503
    return jsonify({"error": "Unexpected response from Lexicanum"}), 502


@app.errorhandler(Exception)
def internal_error(error):
    if isinstance(error, HTTPException):
        return error
    app.logger.exception("Unhandled error in %s", request.endpoint)
    return jsonify({"error": "Internal server error"}), 500


def clean_text(text):
    text = re.sub(r'\n{3,}', '\n\n', text)
    text = re.sub(r'[ \t]{2,}', ' ', text)
    return text.strip()


@app.route("/")
def index():
    return jsonify({
        "status": "ok",
        "name": "Lexicanum API",
        "description": "Warhammer 40K lore search via Lexicanum wiki",
        "endpoints": {
            "/search?q=QUERY": "Search for articles by keyword",
            "/article?title=TITLE": "Get article content and references by exact title"
        }
    })


@app.route("/search")
def search():
    query = request.args.get("q", "").strip()
    if not query:
        return jsonify({"error": "Missing ?q= parameter"}), 400

    response = fetch_page(
        f"{BASE_URL}/wiki/Special:Search", params={"search": query, "ns0": "1"}
    )

    final_url = response.url
    path = urlsplit(final_url).path
    slug = unquote(path[len("/wiki/"):]) if path.startswith("/wiki/") else ""
    if slug and slug.partition("/")[0] != "Special:Search":
        title = slug.replace("_", " ")
        return jsonify({
            "query": query,
            "redirected_to": title,
            "results": [{"title": title, "url": final_url}]
        })

    soup = BeautifulSoup(response.content, "html.parser")
    results = []

    for item in soup.select(".mw-search-result-heading")[:8]:
        link = item.find("a", href=True)
        if link:
            results.append({
                "title": link.get_text(strip=True),
                "url": urljoin(BASE_URL, link["href"])
            })

    return jsonify({
        "query": query,
        "count": len(results),
        "results": results
    })


HEADINGS = ("h1", "h2", "h3", "h4", "h5", "h6")
SOURCE_HEADINGS = {
    "sources", "source", "references", "reference", "bibliography",
    "notes and references", "references and notes", "sources and notes",
    "notes and sources", "sources and references", "references and sources",
}
SOURCE_NUMBER = re.compile(
    r"^(?:\[(\d+[a-z]*)\]\s*[:.]?|([0-9]+[a-z]*)\s*[:.])\s*", re.I
)


def heading_name(tag):
    label = tag.select_one(".mw-headline") or tag
    text = label.get_text(" ", strip=True) or label.get("id", "")
    text = re.sub(r"\s*\[\s*edit\s*\]\s*$", "", text, flags=re.I)
    text = re.sub(r"\s*(?:&|/)\s*", " and ", text.replace("_", " "))
    return " ".join(text.rstrip(" :").casefold().split())


def source_links(item, page_url):
    """Resolve publication and archive links without fetching them."""
    links = []
    for anchor in item.select("a[href]"):
        href = anchor["href"].strip()
        if not href or href.startswith("#"):
            continue
        try:
            url = urljoin(page_url, href)
            parts = urlsplit(url)
        except ValueError:
            continue
        if parts.scheme not in ("http", "https") or not parts.hostname:
            continue
        if parts.fragment and url.split("#", 1)[0] == page_url.split("#", 1)[0]:
            continue
        if url not in links:
            links.append(url)
    return links


def extract_sources(content, page_url):
    """Read Lexicanum's numbered lists and MediaWiki footnotes in document order."""
    records = []
    parent_ids = {}
    counters = {}
    source_level = None
    for node in content.find_all(HEADINGS + ("li", "dt", "dd", "p")):
        if node.name in HEADINGS:
            level = int(node.name[1])
            if source_level is not None and level <= source_level:
                source_level = None
            if source_level is None and heading_name(node) in SOURCE_HEADINGS:
                source_level = level
            continue

        if source_level is None and not node.find_parent(class_="references"):
            continue
        if node.name == "p" and node.find_parent(["li", "dd", "dt", "table"]):
            continue

        # A parent book and each of its indented chapters are separate entries.
        # Work on a copy so removing a nested list cannot skip its children.
        item = copy(node)
        for extra in item.select('ul, ol, dl, .mw-cite-backlink, a[href^="#cite_ref"]'):
            extra.decompose()
        for br in item.find_all("br"):
            br.replace_with(" ")
        text = " ".join(item.get_text().split())
        if not text:
            continue

        number = None
        if node.name == "li" and node.parent.name == "ol":
            listing = node.parent
            start = counters.get(id(listing), listing.get("start", 1))
            try:
                index = int(node.get("value", start))
            except (TypeError, ValueError):
                index = 1
            counters[id(listing)] = index + 1
            number = str(index)

        match = SOURCE_NUMBER.match(text)
        if match:
            number = match.group(1) or match.group(2)
            text = text[match.end():].strip()
        if not text:
            continue
        parent = node.find_parent("li")
        parent_id = parent_ids.get(id(parent)) if parent is not None else None
        parent_ids[id(node)] = number
        records.append({
            "id": number,
            "parent_id": parent_id,
            "text": text,
            "links": source_links(item, page_url),
        })
    return records


def article_body(content):
    """Keep the original section format and body limit, independent of the sources."""
    sections = []
    chunks = []
    current = "Overview"
    lines = []
    stop = None

    def flush():
        if lines:
            sections.append(current)
            chunks.append(f"\n## {current}\n" + "\n".join(lines) + "\n")
            lines.clear()

    for node in content.find_all(HEADINGS + ("p", "ul", "ol", "dl", "blockquote")):
        if node.name in HEADINGS:
            name = heading_name(node)
            if name in SOURCE_HEADINGS or name in ("see also", "development history", "trivia"):
                stop = node
                break
            if node.name in ("h2", "h3"):
                flush()
                current = node.get_text(strip=True)
        elif not node.find_parent(["ul", "ol", "dl", "blockquote"]):
            text = node.get_text(separator=" ", strip=True)
            if text:
                lines.append(text)
    flush()

    if not chunks:
        # Plain-text pages sometimes omit <p>. Never pull a bibliography back in.
        for node in content.descendants:
            if node is stop:
                break
            if type(node) is NavigableString and node.strip():
                chunks.append(node.strip() + "\n")
        sections = ["Overview"]

    text = clean_text("".join(chunks))
    limit = 12000
    return sections, text[:limit], len(text) > limit


@app.route("/article")
def get_article():
    title = request.args.get("title", "").strip()
    if not title:
        return jsonify({"error": "Missing ?title= parameter"}), 400

    try:
        response = fetch_page(article_url(title))
    except requests.HTTPError as error:
        if error.response is not None and error.response.status_code == 404:
            return jsonify({"error": f"Article '{title}' not found"}), 404
        raise

    soup = BeautifulSoup(response.content, "html.parser")
    if soup.select_one(".disambig"):
        options = []
        for link in soup.select("#mw-content-text ul li a")[:12]:
            options.append({
                "text": link.get_text(strip=True),
                "title": link.get("title", link.get_text(strip=True))
            })
        return jsonify({
            "disambiguation": True,
            "message": f"'{title}' is ambiguous. Use one of the options below.",
            "options": options
        })

    content = soup.select_one(".mw-parser-output") or soup.select_one("#mw-content-text")
    if not content:
        return jsonify({"error": f"Article '{title}' not found"}), 404
    h1 = soup.select_one("h1#firstHeading, h1.firstHeading")
    article_title = h1.get_text(strip=True) if h1 else title

    for tag in content.select(
        ".toc, .navbox, .editsection, .mw-editsection, .ambox, .catlinks, script, style"
    ):
        tag.decompose()

    # Extract before removing footnotes or stopping at Trivia / See also.
    sources = extract_sources(content, response.url)
    references = [
        f"{entry['id']}: {entry['text']}" if entry["id"] else entry["text"]
        for entry in sources
    ]
    for tag in content.select(".references, .mw-references-wrap, sup"):
        tag.decompose()
    sections, text, truncated = article_body(content)
    return jsonify({
        "title": article_title,
        "url": response.url,
        "sections": sections,
        "content": text,
        "truncated": truncated,
        "source": "wh40k.lexicanum.com",
        "references": references,
        "sources": sources,
    })


@app.route("/debug")
def debug():
    title = request.args.get("title", "Horus_Heresy").strip()
    response = fetch_page(article_url(title))

    soup = BeautifulSoup(response.content, "html.parser")
    content_div = soup.select_one(".mw-parser-output")
    fallback = False
    if not content_div:
        content_div = soup.select_one("#mw-content-text")
        fallback = True

    if not content_div:
        return jsonify({"error": "No content div found"})

    children = []
    for el in list(content_div.children)[:20]:
        tag = getattr(el, 'name', None)
        if tag:
            children.append({
                "tag": tag,
                "class": el.get("class", []),
                "text_len": len(el.get_text(strip=True)),
                "text_snippet": el.get_text(strip=True)[:100]
            })

    return jsonify({
        "used_fallback": fallback,
        "total_children": sum(1 for el in content_div.children if getattr(el, 'name', None)),
        "first_20_tags": children,
        "h1": soup.select_one("h1#firstHeading, h1.firstHeading").get_text(strip=True) if soup.select_one("h1#firstHeading, h1.firstHeading") else None
    })


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    app.run(host="0.0.0.0", port=port, debug=False)
