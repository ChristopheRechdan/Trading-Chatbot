"""Collect completed Airbus five-minute bars from Yahoo Finance into SQLite."""

import argparse
import json
import sqlite3
import sys
import time
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from http.client import HTTPException
from pathlib import Path
from urllib.request import Request, urlopen

from replay import BAR_LENGTH, Bar, euros


SYMBOL = "AIR.PA"
URL = (
    f"https://query1.finance.yahoo.com/v8/finance/chart/{SYMBOL}"
    "?interval=5m&range=5d&includePrePost=false"
)
DATABASE = Path(__file__).with_name("prices.sqlite3")
FEED_DELAY = timedelta(minutes=15)
POLL_GRACE = timedelta(seconds=30)
BAR_SECONDS = int(BAR_LENGTH.total_seconds())


@dataclass(frozen=True)
class PriceBar(Bar):
    low: int
    volume: int | None


def fetch_prices():
    request = Request(URL, headers={"User-Agent": "Mozilla/5.0"})
    with urlopen(request, timeout=15) as response:
        chart = json.load(response)["chart"]
    if not isinstance(chart, dict):
        raise ValueError("Missing Yahoo Finance chart")
    if chart.get("error"):
        raise ValueError(f"Yahoo Finance reported {chart['error']}")
    return chart["result"][0]


def cents(price):
    # Remove float noise at the feed's three-decimal precision before rounding.
    amount = Decimal(f"{price:.3f}")
    return int((amount * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def parse_bar(opened_at, values):
    if values is None or None in values[:4]:
        return None
    try:
        opening, high, low, close = map(cents, values[:4])
    except (ValueError, TypeError, InvalidOperation, OverflowError):
        return None
    if not 0 < low <= min(opening, close) <= max(opening, close) <= high:
        return None
    volume = values[4]
    if volume is not None and (not isinstance(volume, int) or volume < 0):
        return None
    return PriceBar(opened_at, opening, high, close, low=low, volume=volume)


def completed_bars(result, received_at):
    meta = result["meta"]
    if (meta["symbol"], meta["currency"], meta["dataGranularity"]) != (SYMBOL, "EUR", "5m"):
        raise ValueError("Expected five-minute AIR.PA prices in EUR")

    # The response may end with a partial candle or a single off-grid quote.
    confirmed_until = min((received_at - FEED_DELAY).timestamp(), meta["regularMarketTime"])
    quotes = result["indicators"]["quote"][0]
    samples = zip(
        result["timestamp"], quotes["open"], quotes["high"], quotes["low"],
        quotes["close"], quotes["volume"], strict=True,
    )
    by_open = {stamp: values for stamp, *values in samples}
    bars = []
    missing = 0
    for day in meta["tradingPeriods"]:
        for session in day:
            # Each session supplies its own Paris offset, including across clock changes.
            zone = timezone(timedelta(seconds=session["gmtoffset"]))
            end = min(session["end"], int(confirmed_until))
            for stamp in range(session["start"], end - BAR_SECONDS + 1, BAR_SECONDS):
                bar = parse_bar(datetime.fromtimestamp(stamp, zone), by_open.get(stamp))
                if bar is None:
                    missing += 1
                else:
                    bars.append(bar)
    if not bars:
        raise ValueError("The feed supplied no usable completed bars")
    return bars, missing


def save_bars(connection, bars, received_at):
    # Overlap the last five sessions on every request to recover from missed polls.
    observed = received_at.isoformat()
    rows = [
        (SYMBOL, bar.opened_at.isoformat(), bar.open, bar.high, bar.low, bar.close,
         bar.volume, observed, observed)
        for bar in bars
    ]
    with connection:
        cursor = connection.executemany("""
            INSERT INTO price_bars (
                symbol, opened_at, open_cents, high_cents, low_cents, close_cents,
                volume, first_seen_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(symbol, opened_at) DO UPDATE SET
                open_cents = excluded.open_cents, high_cents = excluded.high_cents,
                low_cents = excluded.low_cents, close_cents = excluded.close_cents,
                volume = excluded.volume, updated_at = excluded.updated_at
            WHERE excluded.updated_at >= price_bars.updated_at
              AND (open_cents, high_cents, low_cents, close_cents, volume) IS NOT
                  (excluded.open_cents, excluded.high_cents, excluded.low_cents,
                   excluded.close_cents, excluded.volume)
        """, rows)
    return cursor.rowcount


def next_poll(now, meta):
    """Schedule on five-minute boundaries, allowing the last delayed bars to arrive."""
    regular = meta["currentTradingPeriod"]["regular"]
    # The feed can announce tomorrow before today's delayed close is available.
    latest = meta["tradingPeriods"][-1][-1]
    if datetime.fromtimestamp(latest["start"], UTC).date() == now.date():
        regular = latest
    opening = datetime.fromtimestamp(regular["start"], UTC)
    closing = datetime.fromtimestamp(regular["end"], UTC)
    boundary = datetime.fromtimestamp(now.timestamp() // BAR_SECONDS * BAR_SECONDS, UTC)
    poll = boundary + POLL_GRACE
    if poll <= now:
        poll += BAR_LENGTH
    if poll <= closing + FEED_DELAY + 2 * BAR_LENGTH + POLL_GRACE:
        return max(poll, opening + BAR_LENGTH + FEED_DELAY + POLL_GRACE)

    # Refresh the provider's schedule at 07:00 UTC, the earliest Paris weekday open.
    # If it still lists an earlier session, keep checking during possible market hours.
    day = max(now.date(), closing.date() + timedelta(days=1))
    if day == now.date() and now.hour >= 17:
        day += timedelta(days=1)
    while day.weekday() >= 5:
        day += timedelta(days=1)
    return max(poll, datetime(day.year, day.month, day.day, 7, tzinfo=UTC))


def collect(connection, once):
    connection.execute("""
        CREATE TABLE IF NOT EXISTS price_bars (
            symbol TEXT NOT NULL,
            opened_at TEXT NOT NULL,
            open_cents INTEGER NOT NULL,
            high_cents INTEGER NOT NULL,
            low_cents INTEGER NOT NULL,
            close_cents INTEGER NOT NULL,
            volume INTEGER,
            first_seen_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (symbol, opened_at)
        )
    """)
    retry_seconds = 30
    while True:
        try:
            result = fetch_prices()
            now = datetime.now(UTC)
            bars, missing = completed_bars(result, now)
            if not once:
                due = next_poll(now, result["meta"])
            changed = save_bars(connection, bars, now)
        except (OSError, HTTPException, ValueError, KeyError, TypeError, IndexError,
                OverflowError, sqlite3.OperationalError) as error:
            if once:
                raise SystemExit(f"Price collection failed: {error}") from error
            print(f"Collection failed: {error}. Retrying in {retry_seconds}s.", file=sys.stderr, flush=True)
            time.sleep(retry_seconds)
            retry_seconds = min(retry_seconds * 2, BAR_SECONDS)
            continue

        retry_seconds = 30
        latest = bars[-1]
        print(
            f"{SYMBOL} | {changed} new or corrected bars | {missing} missing or invalid | "
            f"latest open {latest.opened_at.isoformat()} | close {euros(latest.close)}",
            flush=True,
        )
        if once:
            return
        print(f"Next check at {due.astimezone().isoformat(timespec='seconds')}", flush=True)
        # Recheck the wall clock after a laptop has been asleep.
        while (remaining := due.timestamp() - time.time()) > 0:
            time.sleep(min(60, remaining))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DATABASE, help="SQLite file (default: prices.sqlite3)")
    parser.add_argument("--once", action="store_true", help="fetch once and exit")
    args = parser.parse_args()
    print(f"Collecting delayed {SYMBOL} prices in {args.db}", flush=True)
    try:
        with closing(sqlite3.connect(args.db, timeout=10)) as connection:
            collect(connection, args.once)
    except KeyboardInterrupt:
        print("Collector stopped.")
    except sqlite3.Error as error:
        raise SystemExit(f"Database error: {error}") from error


if __name__ == "__main__":
    main()
