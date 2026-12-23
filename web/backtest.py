"""
Backtest of the app's Kalman signal on real bars.

At the close of every bar the scan is scored exactly as the app would score it at
that moment. A signal opens a trade at the next bar's open, with the execution
engine's own stop rule and the guardian's exits. Results are in R: 1 R is the
amount risked, so -1 is a full stop-out whatever the account size.

Simplifications, all of them inside one bar:
  · if a bar touches both the stop and the target, the stop is taken to be first
  · the guardian acts once per bar, not every minute
Left out: overnight swap and slippage (results are better than reality by that
much), and the LLM agents' veto, which cannot be tested fairly on past dates
because the models already know what happened.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np
import pandas as pd

from web.execution_engine import ExecutionConfig, ExecutionSignal, _stop_distance
from web.kalman import compute_both
from web.mt5_broker import Quote
from web.signal_score import HORIZONS, WINDOW, score_state, signal_side, true_range

LOOKBACK_DAYS = dict(HORIZONS.values())   # bar size → days the scan loads
BAR = {"15m": "15min", "30m": "30min", "1h": "1h", "4h": "4h", "1d": "1D"}
TUNE_LEN = 30                             # as in web/kalman.py
MIN_BARS = 30                             # fewer and the scan says "Insufficient data"


# ── Signals ───────────────────────────────────────────────────────────────────

def _snapshot(sig: dict, n: int) -> dict:
    """What extract_signals() would have returned with only the first n bars."""
    lo = max(0, n - WINDOW)

    def last(signals):
        for i in range(n - 1, -1, -1):
            if signals[i]:
                return ('buy' if signals[i] == 1 else 'sell'), n - 1 - i
        return None, None

    gain, slope = sig['gain'], sig['slope'][n - 1]
    threshold = np.percentile(gain[TUNE_LEN:n], 40) if n > TUNE_LEN else 0.1
    signal, age = last(sig['cross_signals'])
    out = {
        'kalman_line':     sig['kalman_line'][lo:n],
        'slope':           sig['slope'][lo:n],
        'bias':            'bullish' if slope > 0 else ('bearish' if slope < 0 else 'neutral'),
        'regime':          'trending' if gain[n - 1] > threshold else 'ranging',
        'z_now':           round(sig['z_score'][n - 1], 3),
        'signal':          signal,
        'signal_age_bars': age,
    }
    if sig['velocity'] is not None:
        out['velocity'] = sig['velocity'][lo:n]
        out['vel_signal'], out['vel_signal_age_bars'] = last(sig['vel_signals'])
    return out


def score_history(df: pd.DataFrame, timeframe: str) -> pd.DataFrame:
    """
    The scan result as it stood at the close of every bar, using only bars up to then.

    The scan loads history from a calendar date, so all bars of one day share a
    starting point. The filters only look backwards: one run per day is enough.
    """
    closes_at = df["Date"] + pd.Timedelta(BAR[timeframe])
    starts    = (closes_at - pd.Timedelta(days=LOOKBACK_DAYS[timeframe])).dt.normalize()
    first     = np.searchsorted(df["Date"].to_numpy(), starts.to_numpy())
    high, low, close = (df[c].to_numpy(dtype=float) for c in ("High", "Low", "Close"))
    rows: list[dict | None] = [None] * len(df)

    for start in np.unique(first):
        if start == 0:      # history does not reach back far enough yet
            continue
        members = np.flatnonzero(first == start)
        if members[-1] + 1 - start < MIN_BARS:
            continue
        both = compute_both(df.iloc[start:members[-1] + 1], timeframe=timeframe)
        tr   = true_range(high[start:members[-1] + 1], low[start:members[-1] + 1],
                          close[start:members[-1] + 1])
        for i in members:
            n = i + 1 - start
            if n >= MIN_BARS:
                rows[i] = {
                    **score_state(close[start:i + 1], _snapshot(both['rw'], n), _snapshot(both['cv'], n)),
                    "atr": float(np.mean(tr[max(0, n - 14):n])),
                }
    blank = {"signal": "neutral", "signal_strength": 0, "direction": "neutral",
             "models_agree": False, "atr": np.nan}
    return pd.DataFrame([r or blank for r in rows], index=df.index)


def trade_sides(scan: pd.DataFrame, min_score: int = ExecutionConfig.min_kalman_score,
                max_score: int = 100, need_agreement: bool = False) -> np.ndarray:
    """+1 buy, -1 sell, 0 none, per bar: the page's auto-execute rules."""
    side = {"bullish": "buy", "bearish": "sell"}
    out  = np.zeros(len(scan), dtype=int)
    for i, r in enumerate(scan.to_dict("records")):
        wanted = signal_side(r)
        if (wanted and side.get(r["direction"]) == wanted
                and min_score <= r["signal_strength"] <= max_score
                and (r["models_agree"] or not need_agreement)):
            out[i] = 1 if wanted == "buy" else -1
    return out


# ── Trades ────────────────────────────────────────────────────────────────────

@dataclass
class Outcomes:
    """Result of a trade opened after each bar: R (nan: none possible) and the bar it ends on."""
    r:    np.ndarray
    ends: np.ndarray


def trade_outcomes(df: pd.DataFrame, atr: np.ndarray, side: int, spread: float,
                   timeframe: str, cfg: ExecutionConfig, guardian: bool = True) -> Outcomes:
    """
    Follow a trade from every bar's close to its exit. spread is a fraction of the price;
    the bars are taken as mid prices. A sell is a buy on the mirrored chart.
    """
    o, h, l, c = (df[k].tolist() for k in ("Open", "High", "Low", "Close"))
    if side < 0:
        o, h, l, c = [-x for x in o], [-x for x in l], [-x for x in h], [-x for x in c]
    opened = df["Date"].map(pd.Timestamp.timestamp).tolist()
    bar_s  = pd.Timedelta(BAR[timeframe]).total_seconds()
    max_age, n = cfg.zombie_bars * 3600, len(df)
    r, ends = np.full(n, np.nan), np.full(n, n)

    for t in range(n - 1):
        i, half = t + 1, abs(o[t + 1]) * spread / 2
        entry = o[i] + half
        dist  = _distance(side, entry, half, atr[t])
        if dist is None:
            continue
        stop   = entry - dist
        target = entry + cfg.tp_rr_ratio * dist if cfg.tp_rr_ratio > 0 else math.inf
        lock   = entry + 0.5 * dist * cfg.breakeven_atr_mult if guardian else math.inf
        for j in range(i, n):
            if l[j] - half <= stop:
                price = min(stop, o[j] - half)          # a gap fills below the stop
            elif h[j] - half >= target:
                price = max(target, o[j] - half)
            elif guardian and opened[j] + bar_s - opened[i] >= max_age and c[j] - half <= entry:
                price = c[j] - half
            else:
                if h[j] - half >= lock:
                    stop = max(stop, entry)
                continue
            r[t], ends[t] = (price - entry) / dist, j
            break
    return Outcomes(r, ends)


def _distance(side: int, entry: float, half: float, atr: float) -> float | None:
    """The execution engine's stop distance for this price and ATR."""
    price  = abs(entry)
    signal = ExecutionSignal("", "buy" if side > 0 else "sell", 0, "", "", None, None, None, 0.0)
    quote  = Quote(price - 2 * half, price, 5, 0.0, 0.01, 100.0, 0.01)
    return _stop_distance(signal, price, quote, atr)


def run_trades(sides: np.ndarray, buy: Outcomes, sell: Outcomes) -> tuple[np.ndarray, np.ndarray]:
    """One position at a time. Returns the signal bars that were traded and their R."""
    bars, results = [], []
    signals, k = np.flatnonzero(sides), 0
    while k < len(signals):
        t = signals[k]
        out = buy if sides[t] > 0 else sell
        if not math.isnan(out.r[t]):
            bars.append(t)
            results.append(out.r[t])
            k = np.searchsorted(signals, out.ends[t])   # flat again when that bar closes
        else:
            k += 1
    return np.array(bars, dtype=int), np.array(results)


# ── Statistics ────────────────────────────────────────────────────────────────

def summarize(r: np.ndarray) -> dict:
    n = len(r)
    if n < 2:
        return {"trades": n, "avg": math.nan, "error": math.nan, "win_rate": math.nan,
                "loss_rate": math.nan, "total": float(r.sum()), "drawdown": 0.0}
    curve = np.concatenate([[0.0], np.cumsum(r)])
    return {
        "trades":   n,
        "avg":      float(r.mean()),
        "error":    float(1.96 * r.std(ddof=1) / math.sqrt(n)),   # 95% margin of error
        "win_rate": float((r > 0).mean()),
        "loss_rate": float((r < 0).mean()),   # the rest ended at breakeven
        "total":    float(r.sum()),
        "drawdown": float((np.maximum.accumulate(curve) - curve).max()),
    }


def luck_test(sides: np.ndarray, usable: np.ndarray, buy: Outcomes, sell: Outcomes,
              actual: float, runs: int = 1000, seed: int = 0) -> tuple[float, float]:
    """
    The same buys and sells, in the same order and clusters, shifted to a random time.
    Returns (their average R, share of runs at least as good as the real signal). A
    market that simply trended helps both alike, so it does not count as skill.
    """
    rng, where = np.random.default_rng(seed), np.flatnonzero(usable)
    averages = []
    for shift in rng.integers(1, len(where), runs):
        moved = np.zeros_like(sides)
        moved[where] = np.roll(sides[where], shift)
        r = run_trades(moved, buy, sell)[1]
        if len(r):
            averages.append(r.mean())
    averages = np.array(averages)
    return float(averages.mean()), float((np.sum(averages >= actual) + 1) / (len(averages) + 1))


BUCKETS = ((40, 54), (55, 64), (65, 74), (75, 100))


def backtest(df: pd.DataFrame, timeframe: str, spread: float,
             cfg: ExecutionConfig | None = None, runs: int = 1000) -> dict:
    """df: Date (UTC, bar open), Open, High, Low, Close, closed bars only."""
    cfg    = cfg or ExecutionConfig()
    scan   = score_history(df, timeframe)
    atr    = scan["atr"].to_numpy()
    usable = ~np.isnan(atr)

    def outcomes(**kw):
        args = {"spread": spread, "guardian": True, **kw}
        return [trade_outcomes(df, atr, s, timeframe=timeframe, cfg=cfg, **args) for s in (1, -1)]

    normal  = outcomes()
    sides   = trade_sides(scan, cfg.min_kalman_score)
    bars, r = run_trades(sides, *normal)
    main    = summarize(r)
    random_avg, p = luck_test(sides, usable, *normal, main["avg"], runs) if len(r) else (math.nan, 1.0)

    def variant(s, out=normal):
        return summarize(run_trades(s, *out)[1])

    middle = np.flatnonzero(usable)[usable.sum() // 2] if usable.any() else 0
    return {
        "from": df["Date"][usable].min(), "to": df["Date"].max(),
        "bars": int(usable.sum()),
        "main": main, "random_avg": random_avg, "p": p,
        "passed": bool(main["trades"] > 1 and main["avg"] - main["error"] > 0 and p < 0.05),
        "variants": {
            "no spread at all":         variant(sides, outcomes(spread=0.0)),
            "without the guardian":     variant(sides, outcomes(guardian=False)),
            "only when models agree":   variant(trade_sides(scan, cfg.min_kalman_score, need_agreement=True)),
            "first half of the period": summarize(r[bars < middle]),
            "second half":              summarize(r[bars >= middle]),
            "buys only":                summarize(r[sides[bars] > 0]),
            "sells only":               summarize(r[sides[bars] < 0]),
        },
        "buckets": {f"{lo}-{hi}": variant(trade_sides(scan, lo, hi)) for lo, hi in BUCKETS},
        "r": r,
    }
