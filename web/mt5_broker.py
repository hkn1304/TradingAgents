"""
MetaTrader 5 broker adapter.

Wraps the official MetaTrader5 Python package with a clean interface.
Handles connect/disconnect, order execution, position management,
and account info queries.

Requirements (Windows):
    pip install MetaTrader5

The MT5 terminal must be running with "Algo Trading" enabled in
Tools → Options → Expert Advisors before calling connect().
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Optional

logger = logging.getLogger(__name__)

# Stamped on every order this app places. Automatic closing and stop moves only
# touch positions that carry it, never trades opened by hand.
APP_MAGIC = 20250101

try:
    import MetaTrader5 as mt5
    _MT5_AVAILABLE = True
except ImportError:
    mt5 = None  # type: ignore
    _MT5_AVAILABLE = False
    logger.warning("MetaTrader5 package not installed — MT5 features disabled. "
                   "Run: pip install MetaTrader5")


# ── Data classes ──────────────────────────────────────────────────────────────

@dataclass
class AccountInfo:
    login:       int
    server:      str
    balance:     float
    equity:      float
    margin:      float
    margin_free: float
    leverage:    int
    currency:    str
    profit:      float

    @property
    def key(self) -> str:
        """Tells accounts apart in stored data (demo and real share one database)."""
        return f"{self.login}@{self.server}"


@dataclass
class Position:
    ticket:           int
    symbol:           str
    canonical_ticker: str   # app-side ticker (e.g. XAUUSD even when MT5 uses GOLD)
    direction:        str   # 'buy' | 'sell'
    volume:           float
    entry_price:      float
    current_price:    float
    sl:               float
    tp:               float
    profit:           float
    comment:          str
    open_time:        str
    magic:            int = 0

    @property
    def managed(self) -> bool:
        """True when this app opened the position."""
        return self.magic == APP_MAGIC


@dataclass
class OrderResult:
    success: bool
    ticket:  Optional[int]
    retcode: int
    comment: str
    price:   Optional[float] = None


@dataclass
class Quote:
    bid:           float
    ask:           float
    digits:        int
    min_stop_dist: float   # closest stop the broker accepts, as a price distance
    volume_min:    float
    volume_max:    float
    volume_step:   float


def _best_filling_mode(symbol_info):
    """Return the best supported filling mode for a symbol.

    MT5 symbol_info.filling_mode is a bitmask:
      1 = FOK (Fill or Kill)
      2 = IOC (Immediate or Cancel)
    RETURN (2 in Python API enum) works for ECN/STP where partial fills are ok.
    """
    if mt5 is None:
        return 2  # fallback
    fm = getattr(symbol_info, 'filling_mode', 0)
    if fm & 2:   # IOC supported
        return mt5.ORDER_FILLING_IOC
    if fm & 1:   # FOK supported
        return mt5.ORDER_FILLING_FOK
    return mt5.ORDER_FILLING_RETURN  # ECN/STP brokers


# ── XM Global symbol name map ─────────────────────────────────────────────────
# Only instruments where XM uses a completely different name (not just a suffix).
# Stocks are handled automatically by _resolve_xm_symbol() which probes MT5.
_XM_SYMBOL_MAP: dict[str, str] = {
    "XAUUSD": "GOLD",
    "XAGUSD": "SILVER",
    "XPTUSD": "PLATINUM",
    "XPDUSD": "PALLADIUM",
    "USOIL":  "OIL",
    "UKOIL":  "BRENT",
}

# Cache resolved symbols so MT5 is only probed once per ticker per session
_symbol_cache: dict[str, str] = {}

# Reverse map: MT5 symbol → canonical ticker
_XM_REVERSE_MAP: dict[str, str] = {v: k for k, v in _XM_SYMBOL_MAP.items()}

def _canonical_ticker(mt5_symbol: str) -> str:
    """Translate an XM MT5 symbol back to the app's canonical ticker name."""
    s = mt5_symbol.upper()
    if s in _XM_REVERSE_MAP:
        return _XM_REVERSE_MAP[s]
    # Check session cache (reverse lookup for auto-detected stock suffixes)
    for canonical, resolved in _symbol_cache.items():
        if resolved.upper() == s:
            return canonical
    # Strip common XM stock suffixes (.N, .NAS, etc.)
    for suffix in ('.NAS', '.NYSE', '.N', '.US'):
        if s.endswith(suffix):
            return s[:-len(suffix)]
    return s

def _xm_symbol(ticker: str) -> str:
    """
    Translate a canonical ticker to the broker's actual MT5 symbol name.
    1. Check session cache (already resolved + validated for this account).
    2. Check explicit map (metals, energy) — but validate against live broker
       first, because MetaQuotes demo uses XAGUSD while XM uses SILVER.
    3. Probe MT5 for ticker, ticker.N, ticker.NAS … in that order.
    4. Fall back to the raw ticker (MT5 will return a descriptive error).
    """
    t = ticker.upper()
    if t in _symbol_cache:
        return _symbol_cache[t]

    live = _MT5_AVAILABLE and mt5.terminal_info() is not None

    if t in _XM_SYMBOL_MAP:
        mapped = _XM_SYMBOL_MAP[t]
        # Validate against the live broker — MetaQuotes demo uses XAGUSD,
        # XM real uses SILVER; never assume the hardcoded name is correct.
        if live:
            if mt5.symbol_info(mapped) is not None:
                _symbol_cache[t] = mapped
                logger.info(f"Symbol mapped (explicit): {t} → {mapped}")
                return mapped
            # Hardcoded name absent on this broker — fall through to probe
        else:
            return mapped  # not yet connected, best-effort guess

    if live:
        for candidate in [t, t + '.N', t + '.NAS', t + '.NYSE', t + '.US']:
            if mt5.symbol_info(candidate) is not None:
                _symbol_cache[t] = candidate
                logger.info(f"Symbol resolved (probe): {t} → {candidate}")
                return candidate

    return t  # fallback — MT5 will return a descriptive error


# ── Broker ────────────────────────────────────────────────────────────────────

class MT5Broker:
    """
    Thread-safe wrapper around the MetaTrader5 Python package.
    Intended as an application-level singleton (created once in server.py).
    """

    def __init__(self):
        self._connected = False
        self._login:  Optional[int] = None
        self._server: Optional[str] = None

    # ── Lifecycle ─────────────────────────────────────────────────────────────

    # Known terminal paths — tried in order when no running terminal is found
    _TERMINAL_PATHS = [
        r"C:\Program Files\MetaTrader 5\terminal64.exe",          # MetaQuotes default
        r"C:\Program Files\XM Global MT5\terminal64.exe",
        r"C:\Program Files\ALB Yatirim MetaTrader 5 Terminal\terminal64.exe",
        r"C:\Program Files\GCM MT5 Terminal\terminal64.exe",
        r"C:\Program Files (x86)\GCM MetaTrader\terminal64.exe",
    ]

    def connect(self, login: int, password: str, server: str) -> tuple[bool, str]:
        if not _MT5_AVAILABLE:
            return False, "MetaTrader5 package not installed (pip install MetaTrader5)"

        import os

        # First try: attach to any already-running terminal (no path)
        ok = mt5.initialize(login=login, password=password, server=server, timeout=10000)
        if ok:
            self._connected = True
            self._login  = login
            self._server = server
            _symbol_cache.clear()   # symbol names differ per broker/account
            logger.info(f"MT5 connected (running terminal): login={login} server={server}")
            return True, "Connected"

        # Second try: launch each known terminal in API mode
        for path in self._TERMINAL_PATHS:
            if not os.path.exists(path):
                continue
            logger.info(f"Trying terminal: {path}")
            ok = mt5.initialize(path=path, login=login, password=password,
                                server=server, timeout=30000)
            if ok:
                self._connected = True
                self._login  = login
                self._server = server
                _symbol_cache.clear()   # symbol names differ per broker/account
                logger.info(f"MT5 connected via {path}: login={login} server={server}")
                return True, "Connected"
            logger.warning(f"Terminal {path} failed: {mt5.last_error()}")

        last_err = mt5.last_error()
        return False, (
            f"MT5 connect failed: {last_err}. "
            "Make sure MetaTrader 5 is installed and 'Algo Trading' is enabled "
            "in Tools → Options → Expert Advisors."
        )

    def disconnect(self):
        if _MT5_AVAILABLE and self._connected:
            mt5.shutdown()
        self._connected = False
        _symbol_cache.clear()   # don't leak resolved names to the next account
        logger.info("MT5 disconnected")

    @property
    def connected(self) -> bool:
        return self._connected and _MT5_AVAILABLE

    # ── Account ───────────────────────────────────────────────────────────────

    def get_account_info(self) -> Optional[AccountInfo]:
        if not self.connected:
            return None
        info = mt5.account_info()
        if info is None:
            return None
        return AccountInfo(
            login       = info.login,
            server      = info.server,
            balance     = round(info.balance,     2),
            equity      = round(info.equity,      2),
            margin      = round(info.margin,      2),
            margin_free = round(info.margin_free, 2),
            leverage    = info.leverage,
            currency    = info.currency,
            profit      = round(info.profit,      2),
        )

    # ── Positions ─────────────────────────────────────────────────────────────

    def get_positions(self, strict: bool = False) -> list[Position]:
        """strict: raise when MT5 fails, instead of reporting 'no positions'."""
        raw = mt5.positions_get() if self.connected else None
        if raw is None and strict:
            raise RuntimeError("Cannot read open positions from MT5")
        if not raw:
            return []
        return [
            Position(
                ticket           = p.ticket,
                symbol           = p.symbol,
                canonical_ticker = _canonical_ticker(p.symbol),
                direction        = 'buy' if p.type == mt5.POSITION_TYPE_BUY else 'sell',
                volume           = p.volume,
                entry_price      = p.price_open,
                current_price = p.price_current,
                sl            = p.sl,
                tp            = p.tp,
                profit        = round(p.profit, 2),
                comment       = p.comment,
                open_time     = str(p.time),
                magic         = p.magic,
            )
            for p in raw
        ]

    def position_age_hours(self, position: Position) -> Optional[float]:
        """
        Hours since the position opened, or None if unknown. Both times come from
        the broker, whose clock runs in its own time zone, not UTC or PC time.
        """
        tick = mt5.symbol_info_tick(position.symbol) if self.connected else None
        if tick is None:
            return None
        return (tick.time - float(position.open_time)) / 3600

    # ── Orders ────────────────────────────────────────────────────────────────

    def place_market_order(
        self,
        symbol:    str,
        direction: str,              # 'buy' | 'sell'
        volume:    float,
        sl:        Optional[float] = None,
        tp:        Optional[float] = None,
        comment:   str  = "TradingAgents",
        magic:     int  = APP_MAGIC,
    ) -> OrderResult:
        if not self.connected:
            return OrderResult(False, None, -1, "Not connected")
        if direction not in ('buy', 'sell'):
            return OrderResult(False, None, -1, f"Unknown direction {direction!r}")

        symbol = _xm_symbol(symbol)  # translate XAUUSD→GOLD etc.

        info = mt5.symbol_info(symbol)
        if info is None:
            return OrderResult(False, None, -1, f"Symbol '{symbol}' not found in MT5")
        if not info.visible:
            mt5.symbol_select(symbol, True)

        tick = mt5.symbol_info_tick(symbol)
        if tick is None:
            return OrderResult(False, None, -1, "Cannot get live tick for symbol")

        order_type = mt5.ORDER_TYPE_BUY  if direction == 'buy'  else mt5.ORDER_TYPE_SELL
        price      = tick.ask            if direction == 'buy'  else tick.bid

        if sl is None or (sl >= price if direction == 'buy' else sl <= price):
            return OrderResult(False, None, -1,
                               f"Refused: no valid stop loss for {direction} at {price} (SL {sl})")

        # Pick filling mode supported by this symbol
        filling_mode = _best_filling_mode(info)

        request: dict = {
            "action":       mt5.TRADE_ACTION_DEAL,
            "symbol":       symbol,
            "volume":       float(volume),
            "type":         order_type,
            "price":        price,
            "deviation":    20,
            "magic":        magic,
            "comment":      comment,
            "type_time":    mt5.ORDER_TIME_GTC,
            "type_filling": filling_mode,
        }
        request["sl"] = round(sl, info.digits)
        if tp is not None: request["tp"] = round(tp, info.digits)

        result = mt5.order_send(request)
        if result is None:
            return OrderResult(False, None, -1, f"order_send returned None: {mt5.last_error()}")

        if result.retcode == mt5.TRADE_RETCODE_DONE:
            logger.info(f"Order placed: {direction} {volume} {symbol} ticket={result.order}")
            return OrderResult(True, result.order, result.retcode, result.comment,
                               price=getattr(result, 'price', 0) or price)

        logger.warning(f"Order failed: retcode={result.retcode} — {result.comment}")
        return OrderResult(False, None, result.retcode, result.comment)

    def close_position(self, ticket: int) -> OrderResult:
        if not self.connected:
            return OrderResult(False, None, -1, "Not connected")

        positions = mt5.positions_get(ticket=ticket)
        if not positions:
            return OrderResult(False, None, -1, f"Position {ticket} not found")

        pos  = positions[0]
        tick = mt5.symbol_info_tick(pos.symbol)
        if tick is None:
            return OrderResult(False, None, -1, "Cannot get tick price for close")

        close_type = mt5.ORDER_TYPE_SELL if pos.type == mt5.POSITION_TYPE_BUY else mt5.ORDER_TYPE_BUY
        price      = tick.bid            if pos.type == mt5.POSITION_TYPE_BUY else tick.ask
        close_info = mt5.symbol_info(pos.symbol)
        filling    = _best_filling_mode(close_info) if close_info else mt5.ORDER_FILLING_RETURN

        request = {
            "action":       mt5.TRADE_ACTION_DEAL,
            "symbol":       pos.symbol,
            "volume":       pos.volume,
            "type":         close_type,
            "position":     ticket,
            "price":        price,
            "deviation":    20,
            "magic":        pos.magic,
            "comment":      "close",
            "type_time":    mt5.ORDER_TIME_GTC,
            "type_filling": filling,
        }
        result = mt5.order_send(request)
        if result is None:
            return OrderResult(False, None, -1, str(mt5.last_error()))

        success = result.retcode == mt5.TRADE_RETCODE_DONE
        return OrderResult(success, result.order if success else None, result.retcode, result.comment)

    # ── Symbol helpers ────────────────────────────────────────────────────────

    def modify_sl(self, ticket: int, sl: float,
                  tp: Optional[float] = None) -> OrderResult:
        """Move stop-loss (and optionally take-profit) for an open position."""
        if not self.connected:
            return OrderResult(False, None, -1, "Not connected")
        positions = mt5.positions_get(ticket=ticket)
        if not positions:
            return OrderResult(False, None, -1, f"Position {ticket} not found")
        pos = positions[0]
        request = {
            "action":   mt5.TRADE_ACTION_SLTP,
            "symbol":   pos.symbol,
            "position": ticket,
            "sl":       float(sl),
            "tp":       float(tp) if tp is not None else pos.tp,
        }
        result = mt5.order_send(request)
        if result is None:
            return OrderResult(False, None, -1, str(mt5.last_error()))
        success = result.retcode == mt5.TRADE_RETCODE_DONE
        if success:
            logger.info(f"SL modified: ticket {ticket} → {sl}")
        return OrderResult(success, ticket if success else None,
                           result.retcode, result.comment)

    def get_quote(self, symbol: str) -> Optional[Quote]:
        if not self.connected:
            return None
        name = _xm_symbol(symbol)
        info = mt5.symbol_info(name)
        if info is None:
            return None
        if not info.visible:
            mt5.symbol_select(name, True)
        tick = mt5.symbol_info_tick(name)
        if tick is None or tick.bid <= 0 or tick.ask <= 0:
            return None
        return Quote(
            bid           = tick.bid,
            ask           = tick.ask,
            digits        = info.digits,
            min_stop_dist = info.trade_stops_level * info.point,
            volume_min    = info.volume_min,
            volume_max    = info.volume_max,
            volume_step   = info.volume_step,
        )

    def loss_per_lot(self, symbol: str, direction: str,
                     entry: float, sl: float) -> Optional[float]:
        """
        Money lost, in the account currency, if one lot is stopped out. MT5 works it
        out, because contract sizes differ (silver 5000 oz, gold 100 oz, stocks 1).
        """
        if not self.connected:
            return None
        order_type = mt5.ORDER_TYPE_BUY if direction == 'buy' else mt5.ORDER_TYPE_SELL
        profit = mt5.order_calc_profit(order_type, _xm_symbol(symbol), 1.0, entry, sl)
        return -profit if profit is not None and profit < 0 else None

    def get_closed_result(self, ticket: int) -> Optional[tuple[float, float]]:
        """(exit price, net P&L incl. costs) of a closed position, or None if MT5 has no close yet."""
        deals = mt5.history_deals_get(position=ticket) if self.connected else None
        exits = [d for d in deals or [] if d.entry == mt5.DEAL_ENTRY_OUT]
        if not exits:
            return None
        net = sum(d.profit + d.commission + d.swap + getattr(d, "fee", 0.0) for d in deals)
        return exits[-1].price, round(net, 2)

    # ── Deal history ──────────────────────────────────────────────────────────

    def get_deal_history(self, days: int = 30) -> list[dict]:
        """
        Return closed deals from MT5 history (entry=OUT only).
        Each dict contains: ticket, symbol, canonical_ticker, direction,
        volume, price, profit, commission, swap, net, time_close (ISO str).
        """
        if not self.connected or not _MT5_AVAILABLE:
            return []
        from datetime import datetime, timedelta, timezone
        date_from = datetime.now(timezone.utc) - timedelta(days=days)
        date_to   = datetime.now(timezone.utc)
        raw = mt5.history_deals_get(date_from, date_to)
        if not raw:
            return []
        out = []
        for d in raw:
            # entry=1 → OUT (position closed), entry=0 → IN (position opened)
            # Skip balance/credit operations (type >= 2)
            if d.type >= 2:
                continue
            if d.entry != mt5.DEAL_ENTRY_OUT:
                continue
            commission = round(getattr(d, 'commission', 0.0) or 0.0, 2)
            swap       = round(getattr(d, 'swap',       0.0) or 0.0, 2)
            profit     = round(d.profit, 2)
            net        = round(profit + commission + swap, 2)
            ts         = datetime.fromtimestamp(d.time, tz=timezone.utc).isoformat()
            out.append({
                "ticket":           d.ticket,
                "symbol":           d.symbol,
                "canonical_ticker": _canonical_ticker(d.symbol),
                "direction":        "buy" if d.type == mt5.DEAL_TYPE_BUY else "sell",
                "volume":           d.volume,
                "price":            round(d.price, 5),
                "profit":           profit,
                "commission":       commission,
                "swap":             swap,
                "net":              net,
                "time_close":       ts,
            })
        # Newest first
        out.sort(key=lambda x: x["time_close"], reverse=True)
        return out
