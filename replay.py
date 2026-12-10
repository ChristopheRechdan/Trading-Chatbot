"""Replay a fictional breakout for one asset using only the Python standard library."""

import argparse
import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path


STARTING_CASH = 100_000  # €1,000 in cents
HALF_SPREAD = 2
SLIPPAGE = 3
FEE = 10
BAR_LENGTH = timedelta(minutes=5)


def euros(cents):
    return f"€{Decimal(cents) / 100:.2f}"


def share_count(shares):
    return f"{shares} {'share' if shares == 1 else 'shares'}"


@dataclass(frozen=True)
class Bar:
    opened_at: datetime
    open: int
    high: int
    close: int

    @property
    def closed_at(self):
        return self.opened_at + BAR_LENGTH


@dataclass(frozen=True)
class Headline:
    available_at: datetime
    text: str


@dataclass
class Portfolio:
    cash: int = STARTING_CASH
    shares: int = 0


# Prices are integer cents. The sample timestamps use Paris winter time.
SAMPLE_BARS = [
    Bar(datetime.fromisoformat(timestamp), opening, high, close)
    for timestamp, opening, high, close in [
        ("2026-01-05T09:00:00+01:00", 9950, 10000, 9970),
        ("2026-01-05T09:05:00+01:00", 9970, 9990, 9980),
        ("2026-01-06T09:00:00+01:00", 9980, 10040, 10030),
        ("2026-01-06T09:05:00+01:00", 10045, 10075, 10060),
        ("2026-01-06T09:10:00+01:00", 10060, 10110, 10100),
    ]
]
SAMPLE_HEADLINES = [
    Headline(
        datetime.fromisoformat("2026-01-06T09:03:00+01:00"),
        "Fictional Example Co. delays its earnings release.",
    )
]


def replay(bars, headlines, record, *, scripted_buy=False):
    portfolios = {"baseline": Portfolio(), "scripted": Portfolio()}
    pending_buys = []
    session = None
    session_high = None
    previous_high = None
    alerted = False
    latest_headline = None
    remaining_headlines = iter(sorted(headlines, key=lambda item: item.available_at))
    next_headline = next(remaining_headlines, None)

    for bar in bars:
        if bar.opened_at.date() != session:
            session = bar.opened_at.date()
            previous_high, session_high = session_high, None
            alerted = False

        # A buy recorded at the previous close first becomes eligible here.
        for name in pending_buys:
            portfolio = portfolios[name]
            price = bar.open + HALF_SPREAD + SLIPPAGE
            portfolio.cash -= price + FEE
            portfolio.shares += 1
            record(
                bar.opened_at, "fill",
                f"{name} bought 1 share at {euros(price)} with a {euros(FEE)} fee.",
                portfolio=name, shares=1, open_cents=bar.open, price_cents=price,
                half_spread_cents=HALF_SPREAD, slippage_cents=SLIPPAGE,
                fee_cents=FEE, cash_cents=portfolio.cash,
            )
        pending_buys.clear()

        while next_headline and next_headline.available_at <= bar.closed_at:
            latest_headline = next_headline
            record(latest_headline.available_at, "headline", latest_headline.text)
            next_headline = next(remaining_headlines, None)

        session_high = bar.high if session_high is None else max(session_high, bar.high)
        if alerted or previous_high is None or bar.close <= previous_high:
            continue

        alerted = True
        record(
            bar.closed_at, "alert",
            f"Close {euros(bar.close)} broke the previous session high of {euros(previous_high)}.",
            close_cents=bar.close, previous_high_cents=previous_high,
        )
        for name, portfolio in portfolios.items():
            target = 1
            reason = "The breakout rule calls for one share."
            if name == "scripted" and latest_headline and not scripted_buy:
                target = portfolio.shares
                reason = "The scripted decision skips this breakout after seeing the sample headline."
            elif name == "scripted" and scripted_buy:
                reason = "The scripted decision allows this breakout."
            buy = target > portfolio.shares
            record(
                bar.closed_at, "decision",
                f"{name} targets {share_count(target)}. {reason}",
                portfolio=name, target_shares=target, reason=reason,
                headline_available_at=(
                    latest_headline.available_at.isoformat()
                    if name == "scripted" and latest_headline else None
                ),
            )
            if buy:
                pending_buys.append(name)

    last_bar = bars[-1]
    for name in pending_buys:
        record(last_bar.closed_at, "unfilled", f"{name} has no next bar to fill at.", portfolio=name)
    for name, portfolio in portfolios.items():
        value = portfolio.cash + portfolio.shares * last_bar.close
        record(
            last_bar.closed_at, "ending_value",
            f"{name} ends at {euros(value)} with {share_count(portfolio.shares)}.",
            portfolio=name, cash_cents=portfolio.cash, shares=portfolio.shares,
            mark_cents=last_bar.close, value_cents=value,
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="replay.sqlite3", help="SQLite file to retain replay runs")
    parser.add_argument("--scripted-buy", action="store_true", help="Let both portfolios buy")
    args = parser.parse_args()
    database = args.db if args.db == ":memory:" else Path(args.db).expanduser()
    with sqlite3.connect(database) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("""
            CREATE TABLE IF NOT EXISTS runs (
                id INTEGER PRIMARY KEY,
                scripted_buy INTEGER NOT NULL
            )
        """)
        connection.execute("""
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY,
                run_id INTEGER NOT NULL REFERENCES runs(id),
                event_time TEXT NOT NULL,
                kind TEXT NOT NULL,
                message TEXT NOT NULL,
                details TEXT NOT NULL
            )
        """)
        run_id = connection.execute(
            "INSERT INTO runs (scripted_buy) VALUES (?)", (args.scripted_buy,)
        ).lastrowid

        def record(at, kind, message, **details):
            connection.execute(
                "INSERT INTO events (run_id, event_time, kind, message, details) VALUES (?, ?, ?, ?, ?)",
                (run_id, at.isoformat(), kind, message, json.dumps(details)),
            )

        replay(SAMPLE_BARS, SAMPLE_HEADLINES, record, scripted_buy=args.scripted_buy)

    print(f"Replay {run_id} | Each portfolio starts with {euros(STARTING_CASH)}")
    for at, kind, message in connection.execute(
        "SELECT event_time, kind, message FROM events WHERE run_id = ? ORDER BY event_time, id",
        (run_id,),
    ):
        print(f"{at}  {kind:>12}  {message}")
    connection.close()


if __name__ == "__main__":
    main()
