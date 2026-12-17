"""Replay a one-asset breakout from CSV files using the Python standard library."""

import argparse
import csv
import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from decimal import Decimal
from itertools import groupby
from pathlib import Path


STARTING_CASH = 100_000  # €1,000 in cents
HALF_SPREAD = 2
SLIPPAGE = 3
FEE = 10
BAR_LENGTH = timedelta(minutes=5)
EXIT_TIME = time(17, 25)  # The fictional session ends at 17:30 market-local time.
HEADLINE_WINDOW = timedelta(minutes=30)
SAMPLE_DIR = Path(__file__).resolve().parent


def euros(cents):
    sign = "-" if cents < 0 else ""
    return f"{sign}€{Decimal(abs(cents)) / 100:.2f}"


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
    entry_cost: int = 0  # Includes the buy fee.
    completed_trades: int = 0
    peak_value: int = STARTING_CASH
    max_drawdown: int = 0

    def value_at(self, price):
        return self.cash + self.shares * price

    def mark_close(self, price):
        value = self.value_at(price)
        self.peak_value = max(self.peak_value, value)
        self.max_drawdown = max(self.max_drawdown, self.peak_value - value)

    def summary(self, last_close):
        # Each completed trade has two fills. An open share has only its buy.
        fills = 2 * self.completed_trades + self.shares
        fees = fills * FEE
        spread = fills * HALF_SPREAD
        slippage = fills * SLIPPAGE
        value = self.value_at(last_close)
        change = value - STARTING_CASH
        return {
            "completed_trades": self.completed_trades,
            "value_cents": value,
            "net_change_cents": change,
            "net_return": change / STARTING_CASH,
            "fees_cents": fees,
            "spread_cents": spread,
            "slippage_cents": slippage,
            "total_costs_cents": fees + spread + slippage,
            "max_drawdown_cents": self.max_drawdown,
        }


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


def fill_buy(name, portfolio, bar, record):
    price = bar.open + HALF_SPREAD + SLIPPAGE
    total_cost = price + FEE
    if total_cost > portfolio.cash:
        record(
            bar.opened_at, "unfilled",
            f"{name} has {euros(portfolio.cash)} cash and needs {euros(total_cost)} to buy.",
            portfolio=name, side="buy", reason="insufficient_cash",
            cash_cents=portfolio.cash, required_cents=total_cost,
        )
        return
    portfolio.cash -= total_cost
    portfolio.shares = 1
    portfolio.entry_cost = total_cost
    record(
        bar.opened_at, "fill",
        f"{name} bought 1 share at {euros(price)} with a {euros(FEE)} fee.",
        portfolio=name, side="buy", shares=1, open_cents=bar.open, price_cents=price,
        half_spread_cents=HALF_SPREAD, slippage_cents=SLIPPAGE,
        fee_cents=FEE, cash_cents=portfolio.cash,
    )


def sell_at_exit(name, portfolio, bar, record):
    price = bar.open - HALF_SPREAD - SLIPPAGE
    proceeds = price - FEE
    if price <= 0 or portfolio.cash + proceeds < 0:
        record(
            bar.opened_at, "unfilled",
            f"{name} cannot cover the exit costs at this price. The share remains open.",
            portfolio=name, side="sell", reason="exit_costs", open_cents=bar.open,
        )
        return
    profit = proceeds - portfolio.entry_cost
    portfolio.cash += proceeds
    portfolio.shares = 0
    portfolio.entry_cost = 0
    portfolio.completed_trades += 1
    result = "gained" if profit >= 0 else "lost"
    record(
        bar.opened_at, "fill",
        f"{name} sold 1 share at {euros(price)}, received {euros(proceeds)} after the "
        f"{euros(FEE)} fee and {result} {euros(abs(profit))} on the trade.",
        portfolio=name, side="sell", shares=1, open_cents=bar.open, price_cents=price,
        half_spread_cents=HALF_SPREAD, slippage_cents=SLIPPAGE, fee_cents=FEE,
        proceeds_cents=proceeds, profit_cents=profit, cash_cents=portfolio.cash,
    )
    return profit


def replay(bars, headlines, record, *, scripted_buy=False, exit_time=EXIT_TIME):
    portfolios = {"baseline": Portfolio(), "scripted": Portfolio()}
    skipped_trades = []
    open_skipped_trade = None
    previous_high = None
    latest_headline = None
    remaining_headlines = iter(sorted(headlines, key=lambda item: item.available_at))
    next_headline = next(remaining_headlines, None)

    # Each date starts with a fresh alert and buy queue. Holdings carry over.
    for session, session_bars in groupby(bars, key=lambda bar: bar.opened_at.date()):
        session_high = 0
        alerted = False
        pending_buys = []
        skip_headline = None
        saw_exit_bar = False

        for bar in session_bars:
            # A gap can take a queued buy past the entry cutoff.
            for name in pending_buys:
                if bar.opened_at.time() >= exit_time:
                    record(
                        bar.opened_at, "unfilled",
                        f"{name} skipped the buy because the exit time has arrived.",
                        portfolio=name, side="buy", reason="entry_cutoff",
                    )
                else:
                    portfolio = portfolios[name]
                    fill_buy(name, portfolio, bar, record)
                    if name == "baseline" and portfolio.shares and skip_headline:
                        open_skipped_trade = {
                            "entry_at": bar.opened_at.isoformat(),
                            "headline": skip_headline.text,
                            "headline_available_at": skip_headline.available_at.isoformat(),
                            "profit_cents": None,
                        }
                        skipped_trades.append(open_skipped_trade)
            pending_buys.clear()

            if bar.opened_at.time() == exit_time:
                saw_exit_bar = True
                for name, portfolio in portfolios.items():
                    if portfolio.shares:
                        profit = sell_at_exit(name, portfolio, bar, record)
                        if name == "baseline" and open_skipped_trade and profit is not None:
                            open_skipped_trade["profit_cents"] = profit
                            open_skipped_trade["exit_at"] = bar.opened_at.isoformat()
                            open_skipped_trade = None

            while next_headline and next_headline.available_at <= bar.closed_at:
                latest_headline = next_headline
                record(latest_headline.available_at, "headline", latest_headline.text)
                next_headline = next(remaining_headlines, None)

            # Include every supplied close, even after the day's first alert.
            for portfolio in portfolios.values():
                portfolio.mark_close(bar.close)
            session_high = max(session_high, bar.high)
            if alerted or previous_high is None or bar.close <= previous_high:
                continue

            alerted = True
            record(
                bar.closed_at, "alert",
                f"Close {euros(bar.close)} broke the previous session high of {euros(previous_high)}.",
                close_cents=bar.close, previous_high_cents=previous_high,
                exit_time=exit_time.isoformat(), headline_window_seconds=int(HEADLINE_WINDOW.total_seconds()),
            )
            if latest_headline and bar.closed_at - latest_headline.available_at > HEADLINE_WINDOW:
                latest_headline = None

            for name, portfolio in portfolios.items():
                target = 1
                reason = "The breakout rule calls for one share."
                if bar.closed_at.date() != session or bar.closed_at.time() >= exit_time:
                    target = portfolio.shares
                    reason = "It is too late to enter before the scheduled exit."
                elif portfolio.shares:
                    reason = "The portfolio already holds one share."
                elif name == "scripted" and latest_headline and not scripted_buy:
                    skip_headline = latest_headline
                    target = portfolio.shares
                    reason = "The scripted decision skips this breakout after a recent headline."
                elif name == "scripted" and scripted_buy:
                    reason = "The scripted decision allows this breakout."
                record(
                    bar.closed_at, "decision",
                    f"{name} targets {share_count(target)}. {reason}",
                    portfolio=name, target_shares=target, reason=reason,
                    headline_available_at=(
                        latest_headline.available_at.isoformat()
                        if name == "scripted" and latest_headline else None
                    ),
                )
                if target > portfolio.shares:
                    pending_buys.append(name)

        # A missing bar must never move a sale to a different opening price.
        previous_high = session_high
        for name in pending_buys:
            record(
                bar.closed_at, "unfilled", f"{name} has no next bar this session to fill at.",
                portfolio=name, side="buy", reason="session_ended",
            )
        if not saw_exit_bar:
            for name, portfolio in portfolios.items():
                if portfolio.shares:
                    record(
                        bar.closed_at, "unfilled",
                        f"{name} still holds 1 share. The {exit_time:%H:%M} exit bar is missing.",
                        portfolio=name, side="sell", reason="missing_exit_bar",
                        scheduled_time=exit_time.isoformat(), shares=portfolio.shares,
                    )

    last_bar = bars[-1]
    summaries = {}
    for name, portfolio in portfolios.items():
        summary = portfolio.summary(last_bar.close)
        summaries[name] = summary
        if name == "scripted":
            summary["skipped_trades"] = skipped_trades
        record(
            last_bar.closed_at, "ending_value",
            f"{name} ends at {euros(summary['value_cents'])} with {share_count(portfolio.shares)}.",
            portfolio=name, cash_cents=portfolio.cash, shares=portfolio.shares,
            mark_cents=last_bar.close, **summary,
        )
    return summaries


def print_summary(summaries):
    baseline = summaries["baseline"]
    scripted = summaries["scripted"]
    print(f"\n{'Replay summary':<24}{'Baseline':>14}{'Scripted':>14}")
    print(f"{'Completed trades':<24}{baseline['completed_trades']:>14}{scripted['completed_trades']:>14}")
    for label, key in [
        ("Ending value", "value_cents"),
        ("Net change", "net_change_cents"),
        ("Fees", "fees_cents"),
        ("Spread", "spread_cents"),
        ("Slippage", "slippage_cents"),
        ("Total trading costs", "total_costs_cents"),
        ("Maximum drawdown", "max_drawdown_cents"),
    ]:
        print(f"{label:<24}{euros(baseline[key]):>14}{euros(scripted[key]):>14}")
    print(f"{'Net return':<24}{baseline['net_return']:>14.3%}{scripted['net_return']:>14.3%}")

    skipped = scripted["skipped_trades"]
    print(f"\nTrades the scripted portfolio skipped because of news ({len(skipped)})")
    for trade in skipped:
        profit = trade["profit_cents"]
        outcome = "still open" if profit is None else f"{euros(profit)} net"
        print(f"  {trade['entry_at']}  Baseline {outcome}  {trade['headline']}")


def parse_exit_time(value):
    try:
        return datetime.strptime(value, "%H:%M").time()
    except ValueError as error:
        raise argparse.ArgumentTypeError("use market-local HH:MM, for example 17:25") from error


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
    parser.add_argument(
        "--exit-time", type=parse_exit_time, default=EXIT_TIME,
        help=f"scheduled sell at this market-local bar open (HH:MM, default {EXIT_TIME:%H:%M})",
    )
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

        summaries = replay(bars, headlines, record, scripted_buy=args.scripted_buy, exit_time=args.exit_time)

    print(f"Replay {run_id} | Each portfolio starts with {euros(STARTING_CASH)}")
    for at, kind, message in connection.execute(
        "SELECT event_time, kind, message FROM events WHERE run_id = ? ORDER BY julianday(event_time), id",
        (run_id,),
    ):
        print(f"{at}  {kind:>12}  {message}")
    connection.close()
    print_summary(summaries)


if __name__ == "__main__":
    main()
