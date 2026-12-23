"""Offline tests. No network calls or changes to prices.sqlite3."""

import gzip
import sqlite3
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime
from io import BytesIO, StringIO
from unittest.mock import patch
from urllib.error import HTTPError, URLError

import collect_news as news


def release(path, title="Airbus update", date="Mon, 12/21/2020 - 11:02"):
    return (
        f"<item><title>{title}</title><link>https://www.airbus.com/{path}</link>"
        f"<pubDate>{date}</pubDate></item>"
    )


def feed(*items):
    return ("<rss><channel>" + "".join(items) + "</channel></rss>").encode()


def response(data, encoding=""):
    stream = BytesIO(data)
    stream.headers = {"ETag": '"abc"', "Content-Encoding": encoding}
    return stream


class NewsTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.enterContext(redirect_stdout(StringIO()))
        self.get = self.enterContext(patch.object(news, "urlopen"))

    def poll(self, *items):
        self.get.return_value = response(feed(*items))
        news.collect(self.db, once=True)

    def test_initial_import_and_later_arrival(self):
        self.poll(release("first"), release("first/?utm_source=rss#overview"))
        row = self.db.execute(
            "SELECT initial_import, published_at, first_seen_at FROM news_articles"
        ).fetchone()
        self.assertEqual(row[:2], (1, "2020-12-21T11:02:00+00:00"))
        self.assertGreater(datetime.fromisoformat(row[2]), datetime.fromisoformat(row[1]))
        with self.db:
            self.db.execute("UPDATE news_articles SET analysis_status = 'done'")

        self.poll(release("first", title="Revised title"), release("second"))
        rows = self.db.execute(
            "SELECT initial_import, analysis_status, first_seen_at FROM news_articles ORDER BY url"
        ).fetchall()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0], (1, "done", row[2]))
        self.assertEqual(rows[1][:2], (0, "pending"))

    def test_gzip_and_unchanged_response(self):
        self.get.return_value = response(gzip.compress(feed(release("a"))), "gzip")
        news.collect(self.db, once=True)
        self.get.side_effect = HTTPError(news.FEED_URL, 304, "Not modified", {}, None)
        news.collect(self.db, once=True)
        request = self.get.call_args.args[0]
        self.assertEqual(request.get_header("If-none-match"), '"abc"')
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM news_articles").fetchone(), (1,))

    def test_skip_invalid_and_future_releases(self):
        now = datetime(2020, 12, 21, 11, 2, tzinfo=UTC)
        body = feed(
            release("a", date="Mon, 21 Dec 2020 12:02:00 +0100"),
            release("b", date="Mon, 12/21/2020 - 11:03"),
            release("c", date="bad date"),
            release("d", title="  "),
            release("e").replace("www.airbus.com", "example.org"),
        )
        rows, skipped = news.parse_news(body, now)
        self.assertEqual(rows, [("Airbus update", "https://www.airbus.com/a", now.isoformat())])
        self.assertEqual(skipped, 4)
        self.poll(release("a"), release("c", date="bad date"))
        self.assertIsNone(self.db.execute("SELECT etag FROM news_feed_state").fetchone()[0])

    def test_failed_first_download_does_not_finish_import(self):
        with self.assertRaises(SystemExit):
            self.poll()
        self.assertIsNone(self.db.execute("SELECT * FROM news_feed_state").fetchone())
        self.poll(release("first"))
        self.assertEqual(self.db.execute("SELECT initial_import FROM news_articles").fetchone(), (1,))

    def test_failed_write_rolls_back_whole_batch(self):
        self.poll(release("first"))
        old_state = self.db.execute("SELECT * FROM news_feed_state").fetchall()
        self.db.execute("""
            CREATE TRIGGER reject_article BEFORE INSERT ON news_articles
            WHEN NEW.headline = 'Rejected' BEGIN SELECT RAISE(ABORT, 'write failed'); END
        """)
        with self.assertRaises(sqlite3.IntegrityError):
            self.poll(release("second"), release("third", title="Rejected"))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM news_articles").fetchone(), (1,))
        self.assertEqual(self.db.execute("SELECT * FROM news_feed_state").fetchall(), old_state)

    def test_continuous_mode_recovers_after_bad_downloads(self):
        corrupt_gzip = bytes.fromhex("1f8b08000000000000ff07") + b"bad data"
        self.get.side_effect = [
            URLError("offline"),
            response(b"<rss>"),
            response(b'<?xml version="1.0" encoding="unknown-encoding"?><rss/>'),
            response(corrupt_gzip, "gzip"),
            response(feed(release("valid"))),
        ]
        with patch.object(news.time, "sleep", side_effect=[None] * 4 + [KeyboardInterrupt]) as wait:
            with redirect_stderr(StringIO()), self.assertRaises(KeyboardInterrupt):
                news.collect(self.db, once=False)
        self.assertEqual([call.args[0] for call in wait.call_args_list[:4]], [60, 120, 240, 300])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM news_articles").fetchone(), (1,))


if __name__ == "__main__":
    unittest.main()
