"""The backtest must score like the app, never see the future, and price trades correctly."""

import numpy as np
import pandas as pd
import pytest

from web import backtest as bt
from web.execution_engine import ExecutionConfig
from web.signal_score import scan_signal

pytestmark = pytest.mark.unit


def walk(n, seed=0, drift=0.0, freq="1h"):
    rng = np.random.default_rng(seed)
    close = 70 * np.exp(np.cumsum(rng.normal(drift, 0.004, n)))
    open_ = np.concatenate([[70], close[:-1]])
    wick = np.abs(rng.normal(0, 0.002, (2, n))) * close
    return pd.DataFrame({
        "Date": pd.date_range("2025-01-01", periods=n, freq=freq), "Open": open_,
        "High": np.maximum(open_, close) + wick[0], "Low": np.minimum(open_, close) - wick[1],
        "Close": close})


@pytest.mark.parametrize("timeframe", ["1h", "4h", "1d"])
def test_every_bar_is_scored_like_the_app(timeframe):
    df = walk(1100 if timeframe == "1h" else 600, freq=bt.BAR[timeframe])
    scan = bt.score_history(df, timeframe)
    checked = 0
    scored = np.flatnonzero(scan["atr"].notna())
    assert len(scored) > len(df) / 4
    for i in np.random.default_rng(1).choice(scored, 40, replace=False):
        now   = df["Date"][i] + pd.Timedelta(bt.BAR[timeframe])
        start = (now - pd.Timedelta(days=bt.LOOKBACK_DAYS[timeframe])).normalize()
        app = scan_signal(df[(df["Date"] >= start) & (df.index <= i)].reset_index(drop=True), timeframe)
        got = scan.loc[i]
        for key in ("signal", "signal_strength", "direction", "models_agree", "regime", "z_now",
                    "rw_signal", "cv_signal", "buy_ratio", "sell_ratio"):
            assert got[key] == app[key], (i, key)
        assert got["atr"] == pytest.approx(app["atr"], abs=1e-5)
        checked += app["signal"] != "neutral"
    assert checked > 5


def test_the_future_never_changes_a_past_score():
    df = walk(1000)
    changed = df.copy()
    changed.loc[900:, ["Open", "High", "Low", "Close"]] *= 3
    pd.testing.assert_frame_equal(bt.score_history(df, "1h")[:900], bt.score_history(changed, "1h")[:900])


# ── Trades with a known answer ────────────────────────────────────────────────

def chart(*bars):
    """Signal on bar 0, entry at the open of bar 1. ATR is 1, so the stop is 2 away."""
    df = pd.DataFrame([(100, 100, 100, 100), *bars, (100, 100, 100, 100)],
                      columns=["Open", "High", "Low", "Close"], dtype=float)
    df.insert(0, "Date", pd.date_range("2025-01-01", periods=len(df), freq="1h"))
    return df


def mirror(df):
    out = df.copy()
    out["Open"], out["Close"] = 200 - df["Open"], 200 - df["Close"]
    out["High"], out["Low"] = 200 - df["Low"], 200 - df["High"]
    return out


FLAT = (100, 100.2, 99.8, 99.9)
CASES = {
    "target":          ([(100, 104, 99, 104)], 2.0),
    "stop":            ([(100, 100.5, 98, 98)], -1.0),
    "both: stop wins": ([(100, 104, 98, 100)], -1.0),
    "gap over stop":   ([FLAT, (96, 97, 95, 96)], -2.0),
    "gap over target": ([(100, 100.5, 99.8, 100.4), (106, 106, 105, 105)], 3.0),
    "breakeven":       ([(100, 101, 99, 100.8), (100.8, 101, 97, 98)], 0.0),
    "stale loser":     ([FLAT] * 25, -0.05),
}


@pytest.mark.parametrize("name", CASES)
@pytest.mark.parametrize("side", [1, -1])
def test_trade_result(name, side):
    bars, expected = CASES[name]
    df = chart(*bars) if side > 0 else mirror(chart(*bars))
    out = bt.trade_outcomes(df, np.ones(len(df)), side, 0.0, "1h", ExecutionConfig())
    assert out.r[0] == pytest.approx(expected)
    assert out.ends[0] == (20 if name == "stale loser" else len(bars))


def test_without_the_guardian_the_stop_stays():
    df = chart(*CASES["breakeven"][0])
    out = bt.trade_outcomes(df, np.ones(len(df)), 1, 0.0, "1h", ExecutionConfig(), guardian=False)
    assert out.r[0] == -1.0


@pytest.mark.parametrize("side", [1, -1])
def test_spread_is_paid_once_per_trade(side):
    """0.2 of spread against a stop 2 away costs 0.1 R when the price goes nowhere."""
    df = chart(*[(100, 100, 100, 100)] * 25)
    out = bt.trade_outcomes(df, np.ones(len(df)), side, 0.002, "1h", ExecutionConfig())
    assert out.r[0] == pytest.approx(-0.1)


def test_one_position_at_a_time():
    out = bt.Outcomes(np.arange(6.0), np.array([3, 3, 3, 5, 6, 6]))
    bars, r = bt.run_trades(np.ones(6, dtype=int), out, out)
    assert bars.tolist() == [0, 3, 5] and r.tolist() == [0, 3, 5]


# ── The verdict itself ────────────────────────────────────────────────────────

def test_luck_test_tells_skill_from_a_rising_market():
    rng = np.random.default_rng(0)
    n = 3000
    up = bt.Outcomes(rng.normal(0.3, 1, n), np.arange(1, n + 1))      # every buy tends to win
    down = bt.Outcomes(-up.r, up.ends)
    usable = np.ones(n, dtype=bool)

    blind = (rng.random(n) < 0.1).astype(int)
    actual = bt.run_trades(blind, up, down)[1].mean()
    assert actual > 0.1 and bt.luck_test(blind, usable, up, down, actual, runs=300)[1] > 0.05

    skilled = np.where((up.r > 0) & (rng.random(n) < 0.1), 1, 0)
    actual = bt.run_trades(skilled, up, down)[1].mean()
    assert bt.luck_test(skilled, usable, up, down, actual, runs=300)[1] < 0.01


def test_random_prices_do_not_pass():
    result = bt.backtest(walk(2500, seed=4), "1h", spread=0.001, runs=100)
    assert result["main"]["trades"] > 50 and not result["passed"]


def test_a_market_with_lasting_trends_does_pass():
    """Without this, a backtest that always says no would look just as convincing."""
    direction = np.repeat(np.random.default_rng(3).choice([-1, 1], 25), 100)   # a new trend every 100 bars
    result = bt.backtest(walk(2500, seed=4, drift=0.0015 * direction), "1h", spread=0.001, runs=100)
    assert result["passed"] and result["main"]["avg"] > 0.2
