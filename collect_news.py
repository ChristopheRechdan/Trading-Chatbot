"""Collect Airbus press releases in the same SQLite database as AIR.PA prices."""

import argparse
import gzip
import sqlite3
import sys
import time
import zlib
from contextlib import closing
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.request import Request, urlopen
from xml.etree import ElementTree

from collect_prices import DATABASE, SYMBOL


FEED_URL = "https://www.airbus.com/en/rss-press-releases-feeds"
SOURCE = "Airbus press releases"
POLL_SECONDS = 60
MAX_FEED_BYTES = 2 * 1024 * 1024


def fetch_news(etag):
    headers = {"User-Agent": "AirbusNewsReader/1.0", "Accept-Encoding": "gzip"}
    if etag:
        headers["If-None-Match"] = etag
    try:
        response = urlopen(Request(FEED_URL, headers=headers), timeout=15)
    except HTTPError as error:
        error.close()
        if error.code == 304 and etag:
            return None, etag
        raise

    with response:
        if response.headers.get("Content-Encoding", "").lower() == "gzip":
            with gzip.GzipFile(fileobj=response) as stream:
                body = stream.read(MAX_FEED_BYTES + 1)
        else:
            body = response.read(MAX_FEED_BYTES + 1)
        if len(body) > MAX_FEED_BYTES:
            raise ValueError("Airbus RSS response exceeds 2 MiB")
        return body, response.headers.get("ETag")


def publication_time(value):
    # Airbus uses e.g. "Mon, 12/21/2026 - 11:02". Its page metadata uses UTC.
    value = value.strip()
    if " - " in value:
        stamp = datetime.strptime(value.split(", ", 1)[-1], "%m/%d/%Y - %H:%M")
        return stamp.replace(tzinfo=UTC)
    stamp = parsedate_to_datetime(value)
    if stamp.tzinfo is None:
        raise ValueError("Missing publication time zone")
    return stamp.astimezone(UTC)


def article_url(link):
    # Airbus uses the article URL as its RSS identifier.
    parts = urlsplit(link.strip())
    if parts.scheme not in ("http", "https") or parts.hostname not in ("airbus.com", "www.airbus.com"):
        raise ValueError("Expected an Airbus article link")
    path = parts.path.rstrip("/")
    if not path:
        raise ValueError("Missing article path")
    query = [
        (key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if not key.lower().startswith("utm_")
    ]
    return urlunsplit(("https", "www.airbus.com", path, urlencode(query), ""))


def parse_news(body, first_seen):
    try:
        feed = ElementTree.fromstring(body)
    except LookupError as error:
        raise ValueError("Unknown RSS character encoding") from error
    articles = []
    skipped = 0
    for item in feed.findall("./channel/item"):
        try:
            headline = " ".join(item.findtext("title", "").split())
            url = article_url(item.findtext("link", ""))
            published = publication_time(item.findtext("pubDate", ""))
        except (ValueError, OverflowError):
            skipped += 1
            continue
        if not headline or published > first_seen:
            skipped += 1
            continue
        articles.append((headline, url, published.isoformat()))
    if not articles:
        raise ValueError("Airbus RSS contained no usable releases")
    return articles, skipped


def prepare_database(connection):
    connection.execute("""
        CREATE TABLE IF NOT EXISTS news_articles (
            symbol TEXT NOT NULL,
            company TEXT NOT NULL,
            source TEXT NOT NULL,
            headline TEXT NOT NULL,
            url TEXT NOT NULL,
            published_at TEXT NOT NULL,
            first_seen_at TEXT NOT NULL,
            initial_import INTEGER NOT NULL,
            analysis_status TEXT NOT NULL DEFAULT 'pending',
            PRIMARY KEY (symbol, url)
        )
    """)
    connection.execute("""
        CREATE TABLE IF NOT EXISTS news_feed_state (
            feed_url TEXT PRIMARY KEY,
            last_success_at TEXT NOT NULL,
            etag TEXT
        )
    """)


def poll_news(connection):
    state = connection.execute(
        "SELECT etag FROM news_feed_state WHERE feed_url = ?", (FEED_URL,)
    ).fetchone()
    body, etag = fetch_news(state[0] if state else None)
    first_seen = datetime.now(UTC)
    articles, skipped = parse_news(body, first_seen) if body is not None else ([], 0)
    if skipped:
        # Revisit incomplete or future-dated releases on the next poll.
        etag = None

    with connection:
        # A concurrent collector may have finished the first import during the download.
        connection.execute("BEGIN IMMEDIATE")
        initial = connection.execute(
            "SELECT 1 FROM news_feed_state WHERE feed_url = ?", (FEED_URL,)
        ).fetchone() is None
        rows = [
            (SYMBOL, SOURCE, headline, url, published, first_seen.isoformat(), initial)
            for headline, url, published in articles
        ]
        inserted = connection.executemany("""
            INSERT INTO news_articles (
                symbol, company, source, headline, url, published_at, first_seen_at, initial_import
            ) VALUES (?, 'Airbus', ?, ?, ?, ?, ?, ?)
            ON CONFLICT(symbol, url) DO NOTHING
        """, rows).rowcount
        connection.execute("""
            INSERT INTO news_feed_state (feed_url, last_success_at, etag) VALUES (?, ?, ?)
            ON CONFLICT(feed_url) DO UPDATE SET
                last_success_at = excluded.last_success_at, etag = excluded.etag
            WHERE excluded.last_success_at > news_feed_state.last_success_at
        """, (FEED_URL, first_seen.isoformat(), etag))

    label = "historical releases imported" if initial else "new releases"
    print(
        f"{first_seen.isoformat(timespec='seconds')} | {SYMBOL} | {inserted} {label} | "
        f"{skipped} invalid or future-dated",
        flush=True,
    )


def collect(connection, once):
    ready = False
    retry_seconds = POLL_SECONDS
    while True:
        started = time.monotonic()
        try:
            if not ready:
                prepare_database(connection)
                ready = True
            poll_news(connection)
        except (OSError, EOFError, zlib.error, HTTPException, ElementTree.ParseError,
                ValueError, sqlite3.OperationalError) as error:
            if once:
                raise SystemExit(f"News collection failed: {error}") from error
            print(
                f"{datetime.now(UTC).isoformat()} | News collection failed: {error}. "
                f"Retrying in {retry_seconds}s.", file=sys.stderr, flush=True,
            )
            time.sleep(retry_seconds)
            retry_seconds = min(retry_seconds * 2, 300)
            continue
        if once:
            return
        retry_seconds = POLL_SECONDS
        time.sleep(max(0, POLL_SECONDS - (time.monotonic() - started)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default=DATABASE, help="SQLite file (default: prices.sqlite3)")
    parser.add_argument("--once", action="store_true", help="check the feed once and exit")
    args = parser.parse_args()
    print(f"Collecting {SOURCE} in {args.db}", flush=True)
    try:
        with closing(sqlite3.connect(args.db, timeout=10)) as connection:
            collect(connection, args.once)
    except KeyboardInterrupt:
        print("News collector stopped.")
    except sqlite3.Error as error:
        raise SystemExit(f"Database error: {error}") from error


if __name__ == "__main__":
    main()
