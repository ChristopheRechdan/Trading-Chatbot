"""Replay a one-asset breakout from CSV files using the Python standard library."""

import argparse
import csv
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
SAMPLE_DIR = Path(__file__).resolve().parent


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


def csv_rows(path, columns):
    with path.open(encoding="utf-8-sig", newline="") as source:
        reader = csv.DictReader(source, strict=True)
        header = reader.fieldnames or []
        if len(set(header)) != len(header):
            raise ValueError(f"{path}: duplicate CSV column names in header")
        if any(column not in header for column in columns):
            raise ValueError(f"{path}: expected CSV columns {', '.join(columns)}")
        for row in reader:
            location = f"{path}, line {reader.line_num}"
            if None in row or any(value is None for value in row.values()):
                raise ValueError(f"{location}: row has a different number of values than the header")
            yield location, row


def parse_timestamp(value):
    timestamp = datetime.fromisoformat(value)
    if timestamp.utcoffset() is None:
        raise ValueError("timestamps need a UTC offset such as +01:00")
    return timestamp


def load_bars(path):
    bars = []
    columns = ("opened_at", "open_cents", "high_cents", "close_cents")
    for location, row in csv_rows(path, columns):
        try:
            bar = Bar(
                opened_at=parse_timestamp(row["opened_at"]),
                open=int(row["open_cents"]),
                high=int(row["high_cents"]),
                close=int(row["close_cents"]),
            )
        except ValueError as error:
            raise ValueError(f"{location}: {error}") from error
        if min(bar.open, bar.close) <= 0 or bar.high < max(bar.open, bar.close):
            raise ValueError(f"{location}: prices must be positive and high must cover open and close")
        if bars and bar.opened_at < bars[-1].closed_at:
            raise ValueError(f"{location}: price bars must be in time order and cannot overlap")
        bars.append(bar)
    if not bars:
        raise ValueError(f"{path}: expected at least one price bar")
    return bars


def load_headlines(path):
    headlines = []
    for location, row in csv_rows(path, ("available_at", "text")):
        try:
            available_at = parse_timestamp(row["available_at"])
        except ValueError as error:
            raise ValueError(f"{location}: {error}") from error
        text = row["text"].strip()
        if not text:
            raise ValueError(f"{location}: headline text is empty")
        headlines.append(Headline(available_at, text))
    return headlines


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
            total_cost = price + FEE
            if total_cost > portfolio.cash:
                record(
                    bar.opened_at, "unfilled",
                    f"{name} has {euros(portfolio.cash)} cash and needs {euros(total_cost)} to buy.",
                    portfolio=name, reason="insufficient_cash",
                    cash_cents=portfolio.cash, required_cents=total_cost,
                )
                continue
            portfolio.cash -= total_cost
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
                reason = "The scripted decision skips this breakout after seeing a headline."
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
    parser.add_argument(
        "--prices", type=Path, default=SAMPLE_DIR / "prices.csv",
        help="price CSV with time-ordered five-minute bars in market-local time and integer cents",
    )
    parser.add_argument(
        "--headlines", type=Path, default=SAMPLE_DIR / "headlines.csv",
        help="headline CSV with availability timestamps",
    )
    parser.add_argument("--db", default="replay.sqlite3", help="SQLite file to retain replay runs")
    parser.add_argument("--scripted-buy", action="store_true", help="Let both portfolios buy")
    args = parser.parse_args()
    try:
        bars = load_bars(args.prices)
        headlines = load_headlines(args.headlines)
    except (OSError, ValueError, csv.Error) as error:
        parser.error(str(error))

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

        replay(bars, headlines, record, scripted_buy=args.scripted_buy)

    print(f"Replay {run_id} | Each portfolio starts with {euros(STARTING_CASH)}")
    for at, kind, message in connection.execute(
        "SELECT event_time, kind, message FROM events WHERE run_id = ? ORDER BY julianday(event_time), id",
        (run_id,),
    ):
        print(f"{at}  {kind:>12}  {message}")
    connection.close()


if __name__ == "__main__":
    main()
