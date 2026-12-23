"""
The trading signal: one score, side and direction from the two Kalman filters.

The portfolio scan (web/server.py) and the backtest (web/backtest.py) both use
this module, so what is backtested is what the app trades.
"""
from __future__ import annotations

import numpy as np

from web.kalman import compute_both

WINDOW = 30   # bars the direction is judged on

# horizon → (bar size, days of history the scan loads)
HORIZONS = {
    "1h": ("15m", 5),
    "4h": ("30m", 14),
    "1d": ("1h",  30),
    "1w": ("4h",  60),
    "1m": ("1d",  180),
}


def signal_side(result: dict) -> str | None:
    """'buy' | 'sell' | None. The page's _signalSide() does the same."""
    signal = result["signal"]
    return None if signal == "neutral" else signal.removeprefix("strong_")


def score_state(closes: np.ndarray, rw: dict, cv: dict) -> dict:
    """
    Score the newest bar. rw and cv are compute_both() results; of the per-bar
    lists only the last WINDOW values are used.
    """
    window   = min(WINDOW, len(closes))
    closes   = np.asarray(closes, dtype=float)[-window:]
    k_line   = np.asarray(rw['kalman_line'])[-window:]
    slope    = np.asarray(rw['slope'])[-window:]
    velocity = np.asarray(cv['velocity'])[-window:]

    buy_r  = float(np.mean((closes > k_line) & (slope > 0) & (velocity > 0)))
    sell_r = float(np.mean((closes < k_line) & (slope < 0) & (velocity < 0)))

    if abs(buy_r - sell_r) < 0.10:
        direction = "neutral"
    elif buy_r > sell_r:
        direction = "bullish"
    else:
        direction = "bearish"

    # Effective model signals (cross > bias; CV prefers velocity if recent)
    def _eff(cross, bias):
        if cross:
            return cross
        return 'buy' if bias == 'bullish' else ('sell' if bias == 'bearish' else None)

    rw_eff  = _eff(rw['signal'], rw['bias'])
    vel_age = cv['vel_signal_age_bars']
    cv_eff  = (cv['vel_signal'] if cv['vel_signal'] and vel_age is not None and vel_age < 15
               else _eff(cv['signal'], cv['bias']))
    models_agree = bool(rw_eff and cv_eff and rw_eff == cv_eff)
    agreed_side  = rw_eff if models_agree else None

    # Composite score (0–100)
    score = max(buy_r, sell_r) * 50
    if models_agree and agreed_side == ('buy' if direction == 'bullish' else 'sell'):
        score += 15
    elif models_agree:
        score -= 5   # models agree, but against the direction of the bars
    if rw['regime'] == 'trending':
        score += 10
    cross_age = rw['signal_age_bars']
    if cross_age is not None and cross_age < 5:
        score += 10
    z = abs(rw['z_now'])
    if z < 1.5:
        score += 10
    if z > 2.5:
        score -= 15
    score = int(max(0, min(100, round(score))))

    # Agreeing models take priority over the direction of the bars
    if agreed_side and score >= 40:
        signal = f"strong_{agreed_side}" if score >= 65 else agreed_side
    elif direction == "neutral" or score < 40:
        signal = "neutral"
    else:
        signal = "buy" if direction == "bullish" else "sell"

    return {
        "signal":          signal,
        "signal_strength": score,
        "direction":       direction,
        "buy_ratio":       round(buy_r, 3),
        "sell_ratio":      round(sell_r, 3),
        "neutral_ratio":   round(1 - buy_r - sell_r, 3),
        "rw_signal":       rw_eff,
        "cv_signal":       cv_eff,
        "models_agree":    models_agree,
        "regime":          rw['regime'],
        "z_now":           rw['z_now'],
    }


def true_range(high: np.ndarray, low: np.ndarray, close: np.ndarray) -> np.ndarray:
    prev = np.concatenate([[close[0]], close[:-1]])
    return np.maximum(high - low, np.maximum(np.abs(high - prev), np.abs(low - prev)))


def scan_signal(df, timeframe: str) -> dict:
    """Everything the portfolio scan shows for one ticker, from its OHLCV bars."""
    both = compute_both(df, timeframe=timeframe)
    high, low, close = (df[c].to_numpy(dtype=float) for c in ("High", "Low", "Close"))

    tr      = true_range(high, low, close)
    atr     = float(np.mean(tr[-14:]))
    average = float(np.mean(tr[-50:]))
    ratio   = atr / average if average > 0 else 1.0
    return {
        "price": round(float(close[-1]), 4),
        **score_state(close, both['rw'], both['cv']),
        "atr":              round(atr, 5),
        "atr_ratio":        round(ratio, 2),
        "atr_high":         bool(ratio > 1.5),
        "sparkline_closes": close[-WINDOW:].tolist(),
        "sparkline_kalman": both['rw']['kalman_line'][-WINDOW:],
    }
