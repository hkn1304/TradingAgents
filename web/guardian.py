"""
Position guardian: 60-second background loop that manages open MT5
positions after entry. It closes and moves stops only on positions this app
opened (Position.managed), never on trades opened by hand.

  · Breakeven lock — once price moves half the entry→SL distance in
    favour, the stop loss is moved to the entry price. A gap or the
    spread can still make the trade end in a small loss.
  · Zombie exit   — positions stalled in loss beyond zombie_bars hours
    are closed; the signal has decayed.
  · Signal-flip alert — every 15 min the current Kalman direction is
    recomputed for each open position; a contradiction writes an alert.
  · Daily loss limit — if equity falls drawdown_pct below its first value
    of the day, no new trade opens on that account until 00:00 UTC. Open
    positions are left alone (see ExecutionEngine.daily_loss_halt).
  · Morning briefing — once per day at 08:00 UTC a plain-text summary
    of positions and watchlist signals is stored for the PWA banner.
  · Equity snapshot — one balance/equity row per day for the equity curve.

All MT5 / scan calls are blocking, so each tick runs in a thread
executor off the event loop.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Callable, Optional

from web.trades_db import (
    init_trades_db,
    trade_journal_close,
    trade_journal_open_tickets,
    equity_snapshot_insert,
    guardian_alert_insert,
    briefing_insert,
)

logger = logging.getLogger(__name__)

BRIEFING_HOUR_UTC = 8
FLIP_CHECK_INTERVAL_S = 900  # 15 min per ticker

# ── Module state (single guardian instance per process) ──────────────────────
_breakeven_done:  set[int] = set()           # tickets with SL already moved
_alerted_today:   set[tuple[int, str]] = set()  # (ticket, date) flip alerts sent
_last_flip_check: dict[str, float] = {}      # ticker → unix ts of last Kalman check
_current_day:       Optional[str] = None
_last_briefing_date:   Optional[str] = None
_last_snapshot_date:   Optional[str] = None


async def guardian_loop(broker, engine, scan_fn: Callable | None = None,
                        interval_s: int = 60):
    """
    broker  : MT5Broker singleton
    engine  : ExecutionEngine singleton
    scan_fn : callable(tickers_csv, horizon) -> portfolio scan dict,
              used for the morning briefing (passed in from server.py
              to avoid a circular import).
    """
    init_trades_db()
    logger.info("Guardian loop started")
    loop = asyncio.get_event_loop()
    while True:
        await asyncio.sleep(interval_s)
        try:
            await loop.run_in_executor(None, _tick, broker, engine, scan_fn)
        except Exception as exc:
            logger.error(f"Guardian tick error: {exc}")


def _tick(broker, engine, scan_fn):
    _roll_day()
    if not broker.connected:
        return
    acct = broker.get_account_info()
    if acct is None:
        return
    engine.daily_loss_halt(acct)
    cfg = engine.get_config()
    if not cfg.get("guardian_enabled", True):
        return
    positions = broker.get_positions(strict=True)
    _sync_journal(broker, acct, positions)
    _check_positions(broker, positions, cfg)
    _maybe_morning_briefing(broker, engine, scan_fn)
    _maybe_equity_snapshot(broker)


def _roll_day():
    """Reset per-day state at UTC midnight."""
    global _current_day
    today = datetime.utcnow().strftime("%Y-%m-%d")
    if today != _current_day:
        _current_day = today
        _alerted_today.clear()


def _sync_journal(broker, acct, positions):
    """Record the outcome of this account's journaled trades that MT5 has closed."""
    open_tickets = {p.ticket for p in positions}
    for ticket in trade_journal_open_tickets(acct.key):
        if ticket in open_tickets:
            continue
        result = broker.get_closed_result(ticket)
        if result is None:   # not in MT5's history yet: try again next tick
            continue
        price, pnl = result
        trade_journal_close(ticket, price, pnl)
        logger.info(f"Journal closed for ticket {ticket} pnl={pnl}")


def _check_positions(broker, positions, cfg):
    now_ts = datetime.utcnow().timestamp()
    zombie_h = cfg.get("zombie_bars", 20)

    for p in positions:
        # ── Breakeven lock ────────────────────────────────────────────────
        # The original SL sits 2×ATR away; half that distance ≈ 1×ATR of
        # favourable movement earns a free trade.
        if p.managed and p.ticket not in _breakeven_done and p.sl:
            sl_dist = abs(p.entry_price - p.sl)
            be_mult = cfg.get("breakeven_atr_mult", 1.0)
            trigger = 0.5 * sl_dist * be_mult
            moved = (p.current_price - p.entry_price if p.direction == "buy"
                     else p.entry_price - p.current_price)
            already_locked = (p.sl >= p.entry_price if p.direction == "buy"
                              else p.sl <= p.entry_price)
            if already_locked:
                _breakeven_done.add(p.ticket)
            elif sl_dist > 0 and moved >= trigger:
                res = broker.modify_sl(p.ticket, p.entry_price)
                if res.success:
                    _breakeven_done.add(p.ticket)
                    logger.info(f"Breakeven lock: {p.symbol} ticket {p.ticket} "
                                f"SL → {p.entry_price}")

        # ── Zombie exit ───────────────────────────────────────────────────
        age_h = broker.position_age_hours(p) if p.managed else None
        if age_h is not None and age_h >= zombie_h and p.profit <= 0:
            res = broker.close_position(p.ticket)
            if res.success:
                logger.info(f"Zombie exit: {p.symbol} ticket {p.ticket} "
                            f"after {age_h:.0f}h, pnl={p.profit}")
            continue

        # ── Signal-flip alert (rate-limited per ticker) ───────────────────
        last = _last_flip_check.get(p.symbol, 0)
        if now_ts - last >= FLIP_CHECK_INTERVAL_S:
            _last_flip_check[p.symbol] = now_ts
            _check_signal_flip(p)


def _check_signal_flip(position):
    """Recompute Kalman for the position's symbol; alert on contradiction."""
    key = (position.ticket, _current_day or "")
    if key in _alerted_today:
        return
    try:
        from datetime import timedelta
        from providers import get_market_provider, OHLCVInterval
        from web.kalman import compute_both
        from web.mt5_broker import _canonical_ticker

        provider = get_market_provider()
        data_symbol = _canonical_ticker(position.symbol)  # SILVER → XAGUSD  # SILVER → XAGUSD
        end = (datetime.utcnow() + timedelta(days=1)).strftime("%Y-%m-%d")  # +1d: yfinance end is exclusive
        start = (datetime.utcnow() - timedelta(days=30)).strftime("%Y-%m-%d")
        df = provider.get_ohlcv(data_symbol, start, end, OHLCVInterval.HOUR_1)
        if df.empty or len(df) < 30:
            return
        both = compute_both(df, timeframe="1h")
        rw, cv = both["rw"], both["cv"]
        kalman_dir = rw.get("bias", "neutral")
        agree = rw.get("bias") == cv.get("bias")

        contradiction = (
            (position.direction == "buy" and kalman_dir == "bearish") or
            (position.direction == "sell" and kalman_dir == "bullish")
        )
        if contradiction and agree:
            guardian_alert_insert(
                ticker=position.symbol,
                ticket=position.ticket,
                position_dir=position.direction,
                kalman_dir=kalman_dir,
                score=0,
            )
            _alerted_today.add(key)
            logger.warning(f"Signal flip: {position.symbol} {position.direction} "
                           f"position vs Kalman {kalman_dir}")
    except Exception as exc:
        logger.debug(f"Flip check failed for {position.symbol}: {exc}")


def _maybe_morning_briefing(broker, engine, scan_fn):
    global _last_briefing_date
    now = datetime.utcnow()
    today = now.strftime("%Y-%m-%d")
    if _last_briefing_date == today or now.hour < BRIEFING_HOUR_UTC:
        return
    _last_briefing_date = today

    lines = [f"Morning brief — {today}"]

    acct = broker.get_account_info()
    if acct:
        lines.append(f"Account: balance {acct.balance:.2f} {acct.currency}, "
                     f"floating P/L {acct.profit:+.2f}")

    positions = broker.get_positions()
    if positions:
        for p in positions:
            lines.append(f"{p.symbol} {p.direction.upper()} {p.volume} — "
                         f"P/L {p.profit:+.2f}")
    else:
        lines.append("No open positions.")

    cfg = engine.get_config()
    watch = cfg.get("auto_tickers", [])
    if watch and scan_fn:
        try:
            scan = scan_fn(",".join(watch), "1d")
            for r in scan.get("results", []):
                if r.get("error"):
                    continue
                lines.append(f"{r['ticker']}: {r['signal']} "
                             f"(score {r['signal_strength']}, {r['direction']})")
        except Exception as exc:
            logger.debug(f"Briefing scan failed: {exc}")

    if not cfg.get("enabled", True):
        lines.append("⚠ Auto-execution is DISABLED.")
    if acct and engine.daily_loss_halt(acct):
        lines.append("⚠ Daily loss limit reached: no new trades until 00:00 UTC.")

    briefing_insert(today, "\n".join(lines))
    logger.info("Morning briefing stored")


def _maybe_equity_snapshot(broker):
    global _last_snapshot_date
    today = datetime.utcnow().strftime("%Y-%m-%d")
    if _last_snapshot_date == today:
        return
    acct = broker.get_account_info()
    if acct is None:
        return
    equity_snapshot_insert(today, acct.balance, acct.equity, acct.profit)
    _last_snapshot_date = today
