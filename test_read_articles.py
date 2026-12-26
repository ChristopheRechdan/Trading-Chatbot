"""Offline tests for the Airbus reader using fictional pages and isolated databases."""

import gzip
import os
import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import datetime, timedelta
from email.message import Message
from io import BytesIO, StringIO
from pathlib import Path
from tempfile import NamedTemporaryFile
from unittest.mock import patch

import collect_news
import read_articles as reader


BASE = "https://www.airbus.com/en/newsroom/press-releases/"
URL = BASE + "sample"


def page(url, content):
    return (
        f'<link rel="canonical" href="{url}">'
        '<nav>Menu</nav><div class="text-content awx-belly--narrow rte">'
        f'{content}</div><section>Contacts</section><footer>Related news</footer>'
    )


class PageTests(unittest.TestCase):
    def test_extract_body_with_links_nested_blocks_and_empty_cells(self):
        html = page(URL, """
            <p><strong>Example&nbsp;Co.</strong> builds <a href="/">A&amp;B</a>.</p>
            <nav><nav>Submenu</nav><div>More links</div></nav>
            <script>ignore()</script><style>body {}</style>
            <div><table>
                <tr><th>Month</th><th>Orders</th><th>Note</th></tr>
                <tr><td><p>April</p></td><td>12</td><td></td></tr>
            </table></div>
            <p>First line<br>Second line</p>
        """)
        self.assertEqual(
            reader.extract_text(html, URL),
            "Example Co. builds A&B.\nMonth | Orders | Note\nApril | 12 |\nFirst line\nSecond line",
        )

    def test_reject_wrong_empty_or_unfinished_pages(self):
        for html in (
            page(BASE + "different", "Other release"),
            page(URL, "<p>&nbsp;</p>"),
            page(URL, "Truncated").split("</div>")[0],
            page(URL, "Layout changed").replace("text-content", "other"),
        ):
            with self.subTest(html=html), self.assertRaises(ValueError):
                reader.extract_text(html, URL)

    def test_unrelated_urls_never_make_a_request(self):
        with patch.object(reader, "build_opener") as opener:
            for url in ("http://www.airbus.com", "https://example.org/", BASE + "../sample",
                        URL + "?other=1", URL.replace("airbus.com", "airbus.com.example.org")):
                with self.subTest(url=url), self.assertRaises(ValueError):
                    reader.fetch_page(url)
            opener.assert_not_called()

    def test_compressed_html_and_size_limit(self):
        html = page(URL, "Fictional press release")
        with patch.object(reader, "build_opener") as opener:
            for limit in (len(html), len(html) - 1):
                stream = BytesIO(gzip.compress(html.encode()))
                stream.status = 200
                stream.headers = Message()
                stream.headers["Content-Type"] = "text/html; charset=utf-8"
                stream.headers["Content-Encoding"] = "gzip"
                opener.return_value.open.return_value = stream
                with patch.object(reader, "MAX_PAGE_BYTES", limit):
                    if limit == len(html):
                        self.assertEqual(reader.fetch_page(URL), html)
                    else:
                        with self.assertRaises(ValueError):
                            reader.fetch_page(URL)


class CacheTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.output = self.enterContext(redirect_stdout(StringIO()))
        self.enterContext(redirect_stderr(StringIO()))
        self.fetch = self.enterContext(patch.object(reader, "fetch_page"))
        self.fetch.side_effect = lambda url: page(url, "<p>Example release</p>")
        collect_news.prepare_database(self.db)
        with self.db:
            for day in range(1, 8):
                self.db.execute("""
                    INSERT INTO news_articles (
                        symbol, company, source, headline, url, published_at,
                        first_seen_at, initial_import, analysis_status
                    ) VALUES (?, 'Airbus', ?, 'Example', ?, ?, ?, ?, 'pending')
                """, (reader.SYMBOL, reader.SOURCE, BASE + str(day), f"2020-01-0{day}T08:00:00+00:00",
                      "2020-01-07T10:00:00+00:00", day != 7))

    def test_repeat_reads_same_five_without_network_or_timestamp_changes(self):
        before = self.db.execute("SELECT * FROM news_articles ORDER BY url").fetchall()
        self.assertEqual(reader.read_articles(self.db, 5), 0)
        self.assertEqual([call.args[0] for call in self.fetch.call_args_list],
                         [BASE + str(n) for n in (6, 5, 4, 3, 2)])
        rows = self.db.execute("SELECT * FROM article_texts ORDER BY url").fetchall()
        self.assertEqual(len(rows), 5)
        for _, _, body, fetched_at in rows:
            self.assertEqual(body, "Example release")
            self.assertEqual(datetime.fromisoformat(fetched_at).utcoffset(), timedelta(0))
        self.fetch.reset_mock()
        self.assertEqual(reader.read_articles(self.db, 5, full=True), 0)
        self.fetch.assert_not_called()
        self.assertEqual(self.output.getvalue().count("Example release"), 5)
        self.assertEqual(rows, self.db.execute("SELECT * FROM article_texts ORDER BY url").fetchall())
        self.assertEqual(before, self.db.execute("SELECT * FROM news_articles ORDER BY url").fetchall())

    def test_failure_does_not_stop_batch_or_block_retry(self):
        self.fetch.side_effect = [TimeoutError(), page(BASE + "5", "Complete")]
        self.assertEqual(reader.read_articles(self.db, 2), 1)
        self.assertEqual(self.db.execute("SELECT url FROM article_texts").fetchall(), [(BASE + "5",)])
        self.fetch.reset_mock()
        self.fetch.side_effect = [page(BASE + "6", "Recovered")]
        self.assertEqual(reader.read_articles(self.db, 2), 0)
        self.fetch.assert_called_once_with(BASE + "6")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM article_texts").fetchone(), (2,))

    def test_redirected_full_text_preserves_unicode(self):
        self.fetch.side_effect = lambda url: page(url, "<p>Example CO₂ data</p>")
        self.assertEqual(reader.read_articles(self.db, 1), 0)
        with NamedTemporaryFile(dir=Path(__file__).parent, suffix=".sqlite3", delete=False) as tmp:
            path = Path(tmp.name)
            self.addCleanup(path.unlink, missing_ok=True)
        with closing(sqlite3.connect(path)) as copy:
            self.db.backup(copy)
        result = subprocess.run(
            [sys.executable, "-B", reader.__file__, "--db", str(path), "--limit", "1", "--full"],
            env={**os.environ, "PYTHONIOENCODING": "cp1252"},
            capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Example CO₂ data", result.stdout.decode("utf-8"))

    def test_wrong_database_is_not_modified(self):
        self.db.execute("DROP TABLE news_articles")
        with self.assertRaises(sqlite3.OperationalError):
            reader.read_articles(self.db, 5)
        self.assertIsNone(self.db.execute("SELECT 1 FROM sqlite_master WHERE name='article_texts'").fetchone())
        self.fetch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
