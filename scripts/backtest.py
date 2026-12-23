"""
Test the app's trading signal on real past prices.

    uv run python scripts/backtest.py XAGUSD XAUUSD            the app's price source, 1-hour bars
    uv run python scripts/backtest.py XAGUSD --bars 4h
    uv run python scripts/backtest.py --csv silver_1h.csv      your own bars

A CSV needs the columns Date (UTC), Open, High, Low, Close and a name like
XAGUSD_1h.csv. --spread sets the spread in percent of the price; the defaults for
other tickers than silver are estimates, so check them against your broker.
"""

import argparse
import math
import sys
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from web.backtest import BAR, backtest

# Percent of the price. Silver was read off the user's MT5 screen; the rest are estimates.
SPREADS = {"XAGUSD": 0.093, "XAUUSD": 0.010, "EURUSD": 0.014}
OTHER_SPREAD = 0.03
# How far back Yahoo serves each bar size (days)
HISTORY = {"15m": 58, "30m": 58, "1h": 725, "4h": 725, "1d": 9000}


def load(ticker: str, bars: str) -> pd.DataFrame:
    from providers import OHLCVInterval, get_market_provider
    now = datetime.utcnow()
    return get_market_provider().get_ohlcv(
        ticker, (now - timedelta(days=HISTORY[bars])).strftime("%Y-%m-%d"),
        (now + timedelta(days=1)).strftime("%Y-%m-%d"), OHLCVInterval(bars))


def run(job: tuple) -> tuple[dict | None, str]:
    ticker, bars, df, spread = job
    df = df.dropna(subset=["Open", "High", "Low", "Close"]).sort_values("Date").reset_index(drop=True)
    df = df[df["Date"] + pd.Timedelta(BAR[bars]) <= pd.Timestamp(datetime.utcnow())]   # closed bars only
    result = backtest(df, bars, spread / 100)
    return result, report(ticker, bars, spread, result)


def line(name: str, s: dict) -> str:
    if s["trades"] < 2:
        return f"  {name:<26}{s['trades']:>6}   too few to say"
    return (f"  {name:<26}{s['trades']:>6}  {s['win_rate']:>5.0%}  {s['loss_rate']:>5.0%}  "
            f"{s['avg']:>+6.2f} ± {s['error']:.2f}  {s['total']:>+7.1f}  {s['drawdown']:>6.1f}")


def report(ticker: str, bars: str, spread: float, x: dict) -> str:
    head = f"{ticker}, {bars} bars"
    if not x["bars"]:
        return f"{head}: not enough history"
    out = [f"{head}, {x['from']:%Y-%m-%d} to {x['to']:%Y-%m-%d}, spread {spread}%", "",
           f"  {'':<26}{'trades':>6}  {'won':>5}  {'lost':>5}  {'average R':>13}  {'total':>7}  {'worst':>6}",
           line("the app's rules", x["main"])]
    if not math.isnan(x["random_avg"]):
        out.append(f"  {'same trades, random times':<26}{'':>6}  {'':>5}  {'':>5}  {x['random_avg']:>+6.2f}"
                   f"        (as good or better in {x['p']:.0%} of 1000 tries)")
    out += ["", *(line(k, v) for k, v in x["variants"].items()),
            "", *(line(f"score {k}", v) for k, v in x["buckets"].items()), "",
            "  PASSED: better than zero and better than luck" if x["passed"] else
            "  NOT PASSED: not reliably better than zero and luck"]
    return "\n".join(out)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("tickers", nargs="*")
    p.add_argument("--bars", choices=list(BAR), default="1h")
    p.add_argument("--csv", nargs="+", default=[], metavar="FILE")
    p.add_argument("--spread", type=float, help="percent of the price")
    args = p.parse_args()
    if not args.tickers and not args.csv:
        p.error("give a ticker or --csv")

    sources = [(t.upper(), args.bars, load(t.upper(), args.bars)) for t in args.tickers]
    for f in args.csv:
        name, _, bars = Path(f).stem.partition("_")
        if bars not in BAR:
            p.error(f"{f}: the name must end in one of {', '.join('_' + b for b in BAR)}")
        sources.append((name.upper(), bars, pd.read_csv(f, parse_dates=["Date"])))

    jobs = [(t, bars, df, args.spread if args.spread is not None else SPREADS.get(t, OTHER_SPREAD))
            for t, bars, df in sources]
    print("R = the amount risked on a trade. Trades neither won nor lost ended at breakeven.\n"
          "± is the 95% margin of error. worst = deepest drop, in R.\n")
    with ProcessPoolExecutor() as pool:
        for _, text in pool.map(run, jobs):
            print(text + "\n")


if __name__ == "__main__":
    main()
