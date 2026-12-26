"""Read and cache the most recent historical Airbus press releases."""

import argparse
import gzip
import re
import sqlite3
import sys
import zlib
from contextlib import closing
from datetime import UTC, datetime
from html.parser import HTMLParser
from http.client import HTTPException
from pathlib import Path
from urllib.request import HTTPRedirectHandler, Request, build_opener

from collect_news import DATABASE, SOURCE, SYMBOL


MAX_PAGE_BYTES = 2 * 1024 * 1024
RELEASE_URL = re.compile(
    r"https://www\.airbus\.com/(?:en|fr|es)/newsroom/press-releases/[A-Za-z0-9_-]+"
)


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # A redirect could silently associate a different page with this headline.
        return None


def fetch_page(url):
    if not RELEASE_URL.fullmatch(url):
        raise ValueError("Expected a direct Airbus press release URL")
    request = Request(url, headers={"User-Agent": "AirbusNewsReader/1.0", "Accept-Encoding": "gzip"})
    with build_opener(NoRedirects()).open(request, timeout=15) as response:
        if response.status != 200 or response.headers.get_content_type() != "text/html":
            raise ValueError("Expected a complete HTML page")
        encoding = response.headers.get("Content-Encoding", "identity").lower()
        if encoding == "gzip":
            with gzip.GzipFile(fileobj=response) as stream:
                data = stream.read(MAX_PAGE_BYTES + 1)
        elif encoding == "identity":
            data = response.read(MAX_PAGE_BYTES + 1)
        else:
            raise ValueError(f"Unexpected content encoding {encoding}")
        if len(data) > MAX_PAGE_BYTES:
            raise ValueError("Article exceeds 2 MiB")
        return data.decode("utf-8")


class ReleaseParser(HTMLParser):
    """Keep the text inside Airbus's release body, including nested tables."""

    BLOCKS = {"div", "p", "br", "li", "h2", "h3", "h4", "blockquote", "figcaption"}

    def __init__(self):
        super().__init__()
        self.canonical = None
        self.depth = 0  # Number of open divs inside the release, including its wrapper.
        self.ignored = []
        self.columns = None  # Outside a table row.
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "noscript", "template", "svg", "nav", "aside"}:
            self.ignored.append(tag)
        if self.ignored:
            return
        if not self.depth:
            attributes = dict(attrs)
            if tag == "link" and attributes.get("rel") == "canonical":
                self.canonical = attributes.get("href")
            classes = set((attributes.get("class") or "").split())
            if tag == "div" and {"text-content", "rte"} <= classes:
                self.depth = 1
            return

        if tag == "div":
            self.depth += 1
        if tag == "tr":
            self.parts.append("\n")
            self.columns = 0
        elif tag in {"td", "th"} and self.columns is not None:
            if self.columns:
                self.parts.append(" | ")
            self.columns += 1
        elif tag in self.BLOCKS:
            self.parts.append("\n" if self.columns is None else " ")

    def handle_data(self, data):
        if self.depth and not self.ignored:
            self.parts.append(data.replace("\n", " "))

    def handle_endtag(self, tag):
        if self.ignored:
            if tag == self.ignored[-1]:
                self.ignored.pop()
            return
        if not self.depth:
            return
        if tag == "div":
            self.depth -= 1
        if tag == "tr":
            self.columns = None
            self.parts.append("\n")
        elif tag in self.BLOCKS:
            self.parts.append("\n" if self.columns is None else " ")


def extract_text(html, url):
    parser = ReleaseParser()
    parser.feed(html)
    parser.close()
    if parser.canonical != url:
        raise ValueError("Page does not identify itself as the requested release")
    lines = "".join(parser.parts).split("\n")
    text = "\n".join(" ".join(line.split()) for line in lines if line.strip())
    if parser.depth or not text:
        raise ValueError("Missing or incomplete Airbus release text")
    return text


def read_articles(connection, limit, full=False):
    # Select before checking the cache so a repeat run uses the same articles.
    articles = connection.execute("""
        SELECT headline, url FROM news_articles
        WHERE symbol = ? AND source = ? AND initial_import = 1
        ORDER BY published_at DESC, url
        LIMIT ?
    """, (SYMBOL, SOURCE, limit)).fetchall()
    if not articles:
        raise ValueError("No historical Airbus releases found. Run collect_news.py --once first.")

    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("""
        CREATE TABLE IF NOT EXISTS article_texts (
            symbol TEXT NOT NULL,
            url TEXT NOT NULL,
            body TEXT NOT NULL,
            fetched_at TEXT NOT NULL,
            PRIMARY KEY (symbol, url),
            FOREIGN KEY (symbol, url) REFERENCES news_articles(symbol, url)
        )
    """)
    failures = 0
    for headline, url in articles:
        cached = connection.execute(
            "SELECT body FROM article_texts WHERE symbol = ? AND url = ?", (SYMBOL, url)
        ).fetchone()
        if cached:
            body = cached[0]
            status = "cached"
        else:
            try:
                body = extract_text(fetch_page(url), url)
            except (OSError, EOFError, HTTPException, zlib.error, ValueError) as error:
                print(f"Failed | {url} | {error}", file=sys.stderr)
                failures += 1
                continue
            # Only hold a write lock while saving. The collectors share this file.
            with connection:
                connection.execute("""
                    INSERT INTO article_texts (symbol, url, body, fetched_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(symbol, url) DO NOTHING
                """, (SYMBOL, url, body, datetime.now(UTC).isoformat()))
            status = "downloaded"
        print(f"{status} | {len(body)} characters | {headline}")
        if full:
            print(f"{url}\n{body}\n")
    return failures


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DATABASE, help="existing collector database")
    parser.add_argument("--limit", type=int, default=5, help="number of releases to read (default 5)")
    parser.add_argument("--full", action="store_true", help="print the URL and full text of each release")
    args = parser.parse_args()
    if args.limit < 1:
        parser.error("--limit must be positive")
    if not args.db.is_file():
        parser.error("Database not found. Run collect_news.py --once first.")
    try:
        with closing(sqlite3.connect(args.db, timeout=10)) as connection:
            failures = read_articles(connection, args.limit, args.full)
    except (sqlite3.Error, ValueError) as error:
        raise SystemExit(f"Cannot read articles: {error}") from error
    if failures:
        raise SystemExit(f"{failures} failed. Run the same command to retry.")


if __name__ == "__main__":
    # Windows can default to a legacy encoding for pipes and redirected files.
    if not sys.stdout.isatty():
        sys.stdout.reconfigure(encoding="utf-8")
    main()
