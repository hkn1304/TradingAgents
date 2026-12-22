"""
Execution engine: dual-confirmation gate between Kalman filter signals
and the agent pipeline's final trade decision.

A trade is submitted only when BOTH agree and clear minimum thresholds:

  Kalman : score >= min_kalman_score  AND  models_agree  AND
           direction in {bullish, bearish}

  Agent  : most recent completed session for the ticker (within
           agent_max_age_h) has final_trade_decision rating in
           {Buy, Overweight}  (for bullish)  or
           {Sell, Underweight} (for bearish)

Every order has a stop loss: the agent plan's when it is usable, otherwise
2 × ATR. The volume is chosen so that being stopped out loses risk_pct of the
account. An order without a usable stop, or whose smallest lot would risk more
than that, is refused.
"""
from __future__ import annotations

import logging
import math
import re
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Optional

from web.mt5_broker import AccountInfo, Quote, _xm_symbol
from web.trades_db import (
    day_start_equity,
    halt_trading_today,
    trade_journal_insert,
    trading_halted,
)

logger = logging.getLogger(__name__)

# Lazy imports to avoid circular dependency at module load time
_parse_rating  = None
_session_list  = None
_report_get_all = None


def _load_deps():
    global _parse_rating, _session_list, _report_get_all
    if _parse_rating is None:
        from tradingagents.agents.utils.rating import parse_rating
        from web.database import session_list, report_get_all
        _parse_rating   = parse_rating
        _session_list   = session_list
        _report_get_all = report_get_all


BULLISH_RATINGS = {"Buy", "Overweight"}
BEARISH_RATINGS = {"Sell", "Underweight"}

# The portfolio scan says bullish/bearish, the page says buy/sell. Anything else is refused.
TRADE_SIDES = {"bullish": "buy", "buy": "buy", "bearish": "sell", "sell": "sell"}

# A stop further than this from the price is a misread number or a wrong symbol
MAX_STOP_FRACTION = 0.25


# ── Config + signal dataclasses ───────────────────────────────────────────────

@dataclass
class ExecutionConfig:
    risk_pct:           float = 0.01   # fraction of account balance to risk per trade
    max_positions:      int   = 3      # hard cap on concurrent open positions
    min_kalman_score:   int   = 65     # minimum Kalman score required
    min_close_score:    int   = 70     # minimum score to trigger auto-close on reversal
    min_hold_score:     int   = 35     # close position early if score drops below this
    tp_rr_ratio:        float = 2.0   # take-profit = SL-distance × this ratio (0 = disabled)
    agent_max_age_h:    float = 24.0   # max age (hours) of accepted agent session
    auto_tickers:       set   = field(default_factory=set)  # tickers with auto=ON
    enabled:            bool  = True   # global kill-switch
    require_agent:      bool  = True   # when False, execute on Kalman signal alone
    auto_close:         bool  = False  # auto-close open position when signal reverses
    # Guardian settings
    breakeven_atr_mult: float = 1.0   # SL→entry after this multiple of SL-dist in favour
    zombie_bars:        int   = 20    # close losing position stalled this many hours
    drawdown_pct:       float = 0.02  # daily drawdown kill-switch threshold
    guardian_enabled:   bool  = True  # master switch for the guardian loop


@dataclass
class ExecutionSignal:
    ticker:       str
    direction:    str           # 'buy' | 'sell'
    kalman_score: int
    agent_rating: str
    session_id:   str
    entry_price:  Optional[float]
    stop_loss:    Optional[float]
    position_pct: Optional[float]
    age_hours:    float
    kalman:       dict = field(default_factory=dict)   # scan result, kept for the journal


# ── Engine ────────────────────────────────────────────────────────────────────

class ExecutionEngine:
    """
    Application-level singleton.  Thread-safe via _lock.
    Created once in server.py alongside the MT5Broker.
    """

    def __init__(self, broker):
        from web.mt5_broker import MT5Broker  # avoid circular at import time
        self._broker: MT5Broker = broker
        self._cfg   = ExecutionConfig()
        self._lock  = threading.Lock()
        self._log:  list[dict] = []   # last 100 execution attempts

    # ── Config ────────────────────────────────────────────────────────────────

    def update_config(self, **kwargs):
        with self._lock:
            for k, v in kwargs.items():
                if k == 'auto_tickers':
                    self._cfg.auto_tickers = set(str(t).upper() for t in v)
                elif hasattr(self._cfg, k):
                    setattr(self._cfg, k, v)

    def get_config(self) -> dict:
        with self._lock:
            c = self._cfg
            return {
                "risk_pct":         c.risk_pct,
                "max_positions":    c.max_positions,
                "min_kalman_score": c.min_kalman_score,
                "min_close_score":  c.min_close_score,
                "min_hold_score":   c.min_hold_score,
                "tp_rr_ratio":      c.tp_rr_ratio,
                "agent_max_age_h":  c.agent_max_age_h,
                "auto_tickers":     sorted(c.auto_tickers),
                "enabled":            c.enabled,
                "require_agent":      c.require_agent,
                "auto_close":         c.auto_close,
                "breakeven_atr_mult": c.breakeven_atr_mult,
                "zombie_bars":        c.zombie_bars,
                "drawdown_pct":       c.drawdown_pct,
                "guardian_enabled":   c.guardian_enabled,
            }

    # ── Concurrence check ─────────────────────────────────────────────────────

    def check_concurrence(
        self,
        ticker: str,
        kalman_result: dict,
    ) -> "tuple[Optional[ExecutionSignal], str]":
        """
        Return an ExecutionSignal if both Kalman and a recent agent session
        agree on direction, else None.
        """
        cfg          = self._cfg
        direction    = kalman_result.get('direction', 'neutral')
        score        = kalman_result.get('signal_strength', 0)
        models_agree = kalman_result.get('models_agree', False)

        logger.info(
            f"check_concurrence {ticker}: dir={direction} score={score} "
            f"agree={models_agree} min_score={cfg.min_kalman_score} "
            f"require_agent={cfg.require_agent} enabled={cfg.enabled}"
        )
        if not cfg.enabled:
            return None, "Engine disabled (kill-switch is OFF)"
        trade_dir = TRADE_SIDES.get(direction)
        if trade_dir is None:
            return None, f"Direction is {direction} — no clear signal for {ticker}"
        if score < cfg.min_kalman_score:
            return None, f"Score {score} below minimum {cfg.min_kalman_score} — lower Min Kalman Score in Config"
        if cfg.require_agent and not models_agree:
            return None, "RW and CV models disagree — uncheck 'Require agent analysis' or wait for alignment"

        if cfg.require_agent:
            agent = self._find_recent_agent_signal(ticker, cfg.agent_max_age_h)
            if agent is None:
                return None, f"No completed agent analysis for {ticker} within {cfg.agent_max_age_h}h — run Tab 2/3 first"
            rating = agent['rating']
            if trade_dir == 'buy' and rating not in BULLISH_RATINGS:
                return None, f"Agent rated {rating} but Kalman is bullish — signals conflict"
            if trade_dir == 'sell' and rating not in BEARISH_RATINGS:
                return None, f"Agent rated {rating} but Kalman is bearish — signals conflict"
            return ExecutionSignal(
                ticker       = ticker,
                direction    = trade_dir,
                kalman_score = score,
                agent_rating = rating,
                session_id   = agent['session_id'],
                entry_price  = agent.get('entry_price'),
                stop_loss    = agent.get('stop_loss'),
                position_pct = agent.get('position_pct'),
                age_hours    = agent['age_hours'],
                kalman       = kalman_result,
            ), "OK"

        # Kalman-only mode — no agent analysis required
        return ExecutionSignal(
            ticker       = ticker,
            direction    = trade_dir,
            kalman_score = score,
            agent_rating = 'Kalman-only',
            session_id   = '',
            entry_price  = None,
            stop_loss    = None,
            position_pct = None,
            age_hours    = 0.0,
            kalman       = kalman_result,
        ), "OK"

    def _find_recent_agent_signal(
        self, ticker: str, max_age_h: float
    ) -> Optional[dict]:
        """
        Scan completed sessions for ticker (most recent first).
        Return metadata for the first one within max_age_h, or None.
        """
        _load_deps()
        cutoff = datetime.utcnow() - timedelta(hours=max_age_h)

        try:
            sessions = _session_list(limit=100)
        except Exception as exc:
            logger.error(f"session_list error: {exc}")
            return None

        for sess in sessions:
            if sess.get('ticker', '').upper() != ticker.upper():
                continue
            if sess.get('status') != 'completed':
                continue

            ts_str = sess.get('completed_at') or sess.get('created_at', '')
            try:
                completed_at = datetime.fromisoformat(ts_str.replace('Z', ''))
                if completed_at < cutoff:
                    continue
                age_h = (datetime.utcnow() - completed_at).total_seconds() / 3600
            except Exception:
                continue

            try:
                reports = _report_get_all(sess['id'])
            except Exception:
                continue

            text = reports.get('final_trade_decision', '') \
                or reports.get('trader_investment_plan', '')
            if not text:
                continue

            rating = _parse_rating(text)
            # If the most recent completed session says Hold, stop looking
            if rating == 'Hold':
                return None

            entry, sl, pos_pct = _parse_trade_levels(
                reports.get('trader_investment_plan', '')
            )
            return {
                'session_id':  sess['id'],
                'rating':      rating,
                'entry_price': entry,
                'stop_loss':   sl,
                'position_pct': pos_pct,
                'age_hours':   round(age_h, 1),
            }

        return None

    # ── Daily loss limit ──────────────────────────────────────────────────────

    def daily_loss_halt(self, acct: AccountInfo) -> bool:
        """
        True when no new trade may open on this account today (UTC). Trips once equity
        falls drawdown_pct below its first value of the day and stays on until midnight.
        """
        if trading_halted(acct.key):
            return True
        limit = self._cfg.drawdown_pct
        start = day_start_equity(acct.key, acct.equity)
        if acct.equity >= start * (1 - limit):
            return False
        halt_trading_today(acct.key)
        logger.warning(f"Daily loss limit reached: equity {acct.equity} is more than "
                       f"{limit:.1%} below {start}. No new trades until 00:00 UTC.")
        return True

    # ── Execution ─────────────────────────────────────────────────────────────

    def execute_signal(
        self,
        signal: ExecutionSignal,
        atr:    Optional[float] = None,
    ) -> dict:
        """
        Submit a market order for a confirmed signal.
        Returns a log-entry dict (success or failure).
        """
        with self._lock:
            if not self._broker.connected:
                return self._record(signal, False, "MT5 not connected")

            cfg = self._cfg
            try:
                positions = self._broker.get_positions(strict=True)
            except RuntimeError as exc:
                return self._record(signal, False, str(exc))

            symbol   = _xm_symbol(signal.ticker)
            existing = next((p for p in positions if p.symbol == symbol), None)
            if existing:
                return self._record(signal, False,
                    f"Position already open — ticket {existing.ticket}")
            if len(positions) >= cfg.max_positions:
                return self._record(signal, False,
                    f"Max positions reached ({cfg.max_positions})")

            acct = self._broker.get_account_info()
            if acct is None:
                return self._record(signal, False, "Cannot read account info")
            if self.daily_loss_halt(acct):
                return self._record(signal, False,
                    "Daily loss limit reached — no new trades until 00:00 UTC")

            quote = self._broker.get_quote(signal.ticker)
            if quote is None:
                return self._record(signal, False, f"No live price for {signal.ticker} in MT5")

            # Everything is measured from the live price the order fills at, not from
            # the price in the agent's plan, which can be a day old.
            buy   = signal.direction == 'buy'
            entry = quote.ask if buy else quote.bid
            dist  = _stop_distance(signal, entry, quote, atr)
            if dist is None:
                return self._record(signal, False,
                    "No usable stop loss (agent plan or ATR) — order refused")
            away = -1 if buy else 1
            sl   = round(entry + away * dist, quote.digits)
            tp   = (round(entry - away * cfg.tp_rr_ratio * dist, quote.digits)
                    if cfg.tp_rr_ratio > 0 else None)

            lot_loss = self._broker.loss_per_lot(signal.ticker, signal.direction, entry, sl)
            if lot_loss is None:
                return self._record(signal, False, "MT5 cannot calculate the risk — order refused")
            risk_cash = min(acct.balance, acct.equity) * cfg.risk_pct
            volume    = _volume_for_risk(risk_cash, lot_loss, quote)
            if volume is None:
                return self._record(signal, False,
                    f"Smallest lot ({quote.volume_min}) would risk "
                    f"{lot_loss * quote.volume_min:.2f} {acct.currency}, "
                    f"limit is {risk_cash:.2f} — order refused")

            result = self._broker.place_market_order(
                symbol    = signal.ticker,
                direction = signal.direction,
                volume    = volume,
                sl        = sl,
                tp        = tp,
                comment   = f"TA-K{signal.kalman_score}",
            )
            if result.success:
                self._journal(signal, acct, result.ticket, volume, result.price or entry, sl)
            return self._record(signal, result.success, result.comment,
                                ticket=result.ticket, volume=volume, sl=sl, tp=tp)

    def _journal(self, signal, acct, ticket, volume, entry, sl):
        k = signal.kalman
        try:
            trade_journal_insert(
                ticker       = signal.ticker,
                direction    = signal.direction,
                volume       = volume,
                entry_price  = entry,
                sl           = sl,
                mt5_ticket   = ticket,
                kalman_score = signal.kalman_score,
                models_agree = bool(k.get('models_agree')),
                regime       = k.get('regime') or "",
                z_now        = k.get('z_now') or 0.0,
                rw_signal    = k.get('rw_signal') or "",
                cv_signal    = k.get('cv_signal') or "",
                agent_rating = signal.agent_rating,
                session_id   = signal.session_id,
                account      = acct.key,
            )
        except Exception:   # the order is already live: report it even if this fails
            logger.exception(f"Trade {ticket} was placed but not journaled")

    def _record(
        self,
        signal:  ExecutionSignal,
        success: bool,
        comment: str,
        ticket:  Optional[int] = None,
        volume:  float = 0.0,
        sl:      Optional[float] = None,
        tp:      Optional[float] = None,
    ) -> dict:
        entry = {
            "ts":           datetime.utcnow().isoformat(),
            "ticker":       signal.ticker,
            "direction":    signal.direction,
            "kalman_score": signal.kalman_score,
            "agent_rating": signal.agent_rating,
            "session_id":   signal.session_id,
            "age_hours":    signal.age_hours,
            "success":      success,
            "ticket":       ticket,
            "volume":       volume,
            "sl":           sl,
            "tp":           tp,
            "comment":      comment,
        }
        self._log.insert(0, entry)
        if len(self._log) > 100:
            self._log.pop()
        if success:
            logger.info(f"Executed {signal.ticker} {signal.direction} "
                        f"vol={volume} ticket={ticket}")
        else:
            logger.warning(f"Execution skipped {signal.ticker}: {comment}")
        return entry

    def get_log(self, limit: int = 50) -> list[dict]:
        return self._log[:limit]


# ── Helpers ───────────────────────────────────────────────────────────────────

def _stop_distance(
    signal: ExecutionSignal, entry: float, quote: Quote, atr: Optional[float],
) -> Optional[float]:
    """Distance from entry to the stop: the agent's level if usable, else 2 × ATR, else None."""
    atr     = atr if atr is not None and atr > 0 else 0.0
    spread  = quote.ask - quote.bid
    closest = max(quote.min_stop_dist + spread, 3 * spread, 0.5 * atr)
    limit   = MAX_STOP_FRACTION * entry

    if signal.stop_loss is not None:
        dist = entry - signal.stop_loss if signal.direction == 'buy' else signal.stop_loss - entry
        if closest <= dist <= limit and dist > 0:
            return dist
        logger.warning(f"{signal.ticker}: agent stop {signal.stop_loss} is not usable for a "
                       f"{signal.direction} at {entry}, using 2 × ATR")
    if atr:
        dist = max(2 * atr, closest)
        if dist <= limit:
            return dist
    return None


def _volume_for_risk(risk_cash: float, lot_loss: float, quote: Quote) -> Optional[float]:
    """Largest tradable volume that loses at most risk_cash, or None if even the smallest loses more."""
    steps  = math.floor(risk_cash / lot_loss / quote.volume_step + 1e-9)
    volume = round(min(steps * quote.volume_step, quote.volume_max), 8)
    return volume if volume >= quote.volume_min else None


# A price: not a percentage, and not cut short in the middle of a longer number
_PRICE_RE = re.compile(r'(\d[\d,]*(?:\.\d+)?)(?!\s*%|\d|\.\d|,\d)')


def _parse_trade_levels(
    text: str,
) -> tuple[Optional[float], Optional[float], Optional[float]]:
    """
    Extract entry price, stop loss, and position sizing from
    a trader_investment_plan markdown string.
    Returns (entry_price, stop_loss, position_pct) — any may be None.
    """
    entry = stop = pos_pct = None
    for line in text.splitlines():
        ll = line.lower()
        line = re.sub(r'^\s*\d+[.)]\s', '', line)   # list number
        price = _PRICE_RE.search(line)
        if 'entry' in ll and entry is None:
            entry = _number(price)
        elif re.search(r'\bstop|\bsl\b', ll) and stop is None:
            stop = _number(price)
        elif ('position' in ll or 'sizing' in ll or 'size' in ll) and pos_pct is None:
            val = _number(re.search(r'(\d[\d,]*(?:\.\d+)?)', line))
            if val is not None and val <= 100:
                pos_pct = val
    return entry, stop, pos_pct


def _number(match: Optional[re.Match]) -> Optional[float]:
    return float(match.group(1).replace(',', '')) if match else None
