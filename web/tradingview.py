"""
TradingView integration — turns chart alerts into full-pipeline runs.

TradingView POSTs the alert message to /api/tradingview/webhook. It cannot send
custom headers, so the shared secret travels inside the JSON body. Every accepted
alert starts a paid LLM run, hence the per-ticker cooldown and the daily cap.

Expected body (only "secret" and "symbol" are required):
  {"secret": "...", "symbol": "OANDA:XAGUSD", "interval": "1D",
   "event": "reject_upper", "price": 76.6,
   "upper": 89.1, "lower": 55.2, "target": 55.2, "invalidation": 91.0}
"""

from __future__ import annotations

import hmac
import json
import logging
import math
import os
import re
import threading
import uuid
from datetime import datetime, timedelta, timezone

from tradingagents.dataflows.stockstats_utils import _YF_SYMBOL_MAP
from tradingagents.dataflows.utils import safe_ticker_component
from web.database import (
    session_create,
    tv_alert_add,
    tv_alert_count_queued,
)
from web.job_runner import ANALYST_ORDER, enqueue_full_pipeline

logger = logging.getLogger(__name__)

MIN_SECRET_LEN = 16
MAX_BODY_BYTES = 8 * 1024

_LEVEL_FIELDS = ("price", "upper", "lower", "target", "invalidation")


class AlertError(Exception):
    """A rejected alert. `status` is the HTTP code returned to TradingView."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


# ── Settings ──────────────────────────────────────────────────────────────────

def _env_int(name: str, default: int) -> int:
    try:
        return max(0, int(os.getenv(name) or default))
    except ValueError:
        logger.warning("%s is not a whole number, using %d", name, default)
        return default


def settings() -> dict:
    """Read on every call so tests and .env edits do not need module reloads."""
    secret = os.getenv("TRADINGVIEW_WEBHOOK_SECRET", "").strip()
    return {
        "secret":           secret,
        "enabled":          len(secret) >= MIN_SECRET_LEN,
        "llm_provider":     os.getenv("TRADINGVIEW_LLM_PROVIDER", "").strip() or "anthropic",
        "cooldown_minutes": _env_int("TRADINGVIEW_COOLDOWN_MINUTES", 60),
        "max_runs_per_day": _env_int("TRADINGVIEW_MAX_RUNS_PER_DAY", 5),
    }


def public_status() -> dict:
    """Settings for the UI. Never includes the secret."""
    cfg = settings()
    cfg.pop("secret")
    cfg["runs_last_24h"] = tv_alert_count_queued(_ago(hours=24))
    return cfg


# ── Symbol mapping ────────────────────────────────────────────────────────────
# A wrong guess here would analyse a different company, so anything that is not
# recognised is refused rather than passed through.

_US_EXCHANGES = {"NASDAQ", "NYSE", "AMEX", "ARCA", "CBOE", "BATS", "OTC"}
_YAHOO_SUFFIX = {
    "BIST": ".IS", "LSE": ".L", "XETR": ".DE", "MIL": ".MI", "SIX": ".SW",
    "TSX": ".TO", "NSE": ".NS", "BSE": ".BO", "TSE": ".T", "ASX": ".AX",
}
_CRYPTO_EXCHANGES = {
    "BINANCE", "BINANCEUS", "BYBIT", "COINBASE", "KRAKEN", "BITSTAMP", "OKX",
    "BITFINEX", "KUCOIN", "GEMINI", "CRYPTO",
}
_ALIASES = {
    "GOLD": "XAUUSD", "SILVER": "XAGUSD", "PLATINUM": "XPTUSD", "PALLADIUM": "XPDUSD",
    "GC1!": "XAUUSD", "SI1!": "XAGUSD", "PL1!": "XPTUSD", "PA1!": "XPDUSD",
    "CL1!": "USOIL", "BZ1!": "UKOIL", "BRN1!": "UKOIL",
}
_ALIAS_EXCHANGES = {"TVC", "COMEX", "NYMEX", "ICEEUR", "CAPITALCOM"}
_FIAT = {
    "USD", "EUR", "GBP", "JPY", "CHF", "AUD", "CAD", "NZD", "TRY", "SEK", "NOK",
    "DKK", "PLN", "MXN", "ZAR", "SGD", "HKD", "CNH",
}


def map_symbol(tv_symbol: str) -> str:
    """Translate a TradingView symbol (EXCHANGE:TICKER) to the pipeline's ticker."""
    raw = str(tv_symbol or "").strip().upper()
    exchange, _, ticker = raw.rpartition(":")
    # Delayed feeds report e.g. NASDAQ_DLY in {{exchange}}
    exchange = re.sub(r"_DLY?$", "", exchange)
    if not ticker or not re.fullmatch(r"[A-Z0-9._!-]{1,24}", ticker):
        raise AlertError(422, f"Unreadable symbol: {raw[:40]!r}")

    mapped = _map(exchange, ticker)
    if mapped is None:
        raise AlertError(
            422, f"Symbol {raw} is not supported. Add its exchange to web/tradingview.py."
        )
    return safe_ticker_component(mapped)


def _map(exchange: str, ticker: str) -> str | None:
    # Exchange-listed shares first: "NYSE:GOLD" is a company, "TVC:GOLD" the metal.
    if exchange in _US_EXCHANGES:
        return ticker.replace(".", "-")          # BRK.B → BRK-B
    if exchange in _YAHOO_SUFFIX:
        return ticker.replace(".", "-") + _YAHOO_SUFFIX[exchange]

    if exchange in _ALIAS_EXCHANGES and ticker in _ALIASES:
        return _ALIASES[ticker]
    if ticker in _YF_SYMBOL_MAP:                 # XAGUSD, USOIL, BTCUSD, EURUSD …
        return ticker
    if len(ticker) == 6 and ticker[:3] in _FIAT and ticker[3:] in _FIAT:
        return ticker + "=X"

    if exchange in _CRYPTO_EXCHANGES:
        m = re.fullmatch(r"([A-Z0-9]{2,12}?)(USDT|USDC|USD)", ticker.removesuffix(".P"))
        if not m:
            return None
        base = m.group(1)
        return f"{base}USD" if f"{base}USD" in _YF_SYMBOL_MAP else f"{base}-USD"

    if re.fullmatch(r"[A-Z0-9]{1,4}1!", ticker):  # continuous future: ES1! → ES=F
        return ticker[:-2] + "=F"
    if not exchange and re.fullmatch(r"[A-Z]{1,5}(\.[A-Z])?", ticker):
        return ticker.replace(".", "-")
    return None


def horizon_for_interval(interval: str) -> str:
    """Pick the analysis horizon that matches the chart the alert came from."""
    unit = interval[-1:] if interval else "D"
    if unit in ("W", "M"):
        return "month"
    if unit == "D":
        return "week"
    return "today"                               # minutes ("60"), hours, seconds


# ── Parsing ───────────────────────────────────────────────────────────────────

def _number(value) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        n = float(value)
    except (TypeError, ValueError):
        return None
    return n if math.isfinite(n) else None


def parse_alert(body: bytes, secret: str) -> dict:
    """Authenticate and normalise a webhook body. The result has no secret in it."""
    if len(body) > MAX_BODY_BYTES:
        raise AlertError(413, "Alert body too large")
    try:
        data = json.loads(body)
    except ValueError:
        raise AlertError(400, "Alert message must be JSON") from None
    if not isinstance(data, dict):
        raise AlertError(400, "Alert message must be a JSON object")

    supplied = str(data.get("secret") or "")
    if not hmac.compare_digest(supplied.encode(), secret.encode()):
        raise AlertError(403, "Wrong webhook secret")

    interval = str(data.get("interval") or "").strip().upper()
    if not re.fullmatch(r"\d{0,5}[SHDWM]?", interval):
        interval = ""

    # The event text reaches an LLM prompt, so keep it to a short plain label.
    event = re.sub(r"[^\w .,:/%+-]", "", str(data.get("event") or "alert"))[:80].strip()

    symbol = str(data.get("symbol") or "").strip().upper()
    return {
        "symbol":   symbol,
        "ticker":   map_symbol(symbol),
        "interval": interval,
        "event":    event or "alert",
        **{f: _number(data.get(f)) for f in _LEVEL_FIELDS},
    }


_EVENT_TEXT = {
    "reject_upper": "price touched the top of its trend channel and turned down",
    "reject_lower": "price touched the bottom of its trend channel and turned up",
    "break_up":     "price closed above the top of its trend channel",
    "break_down":   "price closed below the bottom of its trend channel",
}


def build_trigger_context(alert: dict) -> str:
    """Describe the alert for the Market Analyst."""
    levels = ", ".join(
        f"{label} {alert[key]:g}"
        for key, label in (
            ("price", "price at alert"), ("upper", "channel top"),
            ("lower", "channel bottom"), ("target", "projected target"),
            ("invalidation", "invalidated beyond"),
        )
        if alert.get(key) is not None
    )
    what = _EVENT_TEXT.get(alert["event"], f"alert '{alert['event']}' fired")
    chart = alert["symbol"] + (f" ({alert['interval']} chart)" if alert["interval"] else "")
    return (
        f"This analysis was triggered by a TradingView alert on {chart}: {what}. "
        + (f"Chart levels: {levels}. " if levels else "")
        + "These levels come from the chart's own price feed and can differ slightly from "
        "your tool data. Treat the setup as a hypothesis: say explicitly whether your own "
        "data confirms or contradicts it, and at which price it fails."
    )


# ── Handling ──────────────────────────────────────────────────────────────────

_submit_lock = threading.Lock()   # makes the limit check and the insert one step


def _ago(**delta) -> str:
    return (datetime.now(timezone.utc) - timedelta(**delta)).isoformat()


def _limit_reason(ticker: str, cfg: dict) -> str | None:
    if tv_alert_count_queued(_ago(hours=24)) >= cfg["max_runs_per_day"]:
        return f"daily limit of {cfg['max_runs_per_day']} runs reached"
    if cfg["cooldown_minutes"] and tv_alert_count_queued(
        _ago(minutes=cfg["cooldown_minutes"]), ticker
    ):
        return f"{ticker} already ran in the last {cfg['cooldown_minutes']} min"
    return None


def handle_webhook(body: bytes) -> dict:
    """Validate an alert and queue a run, or record why it was skipped."""
    cfg = settings()
    if not cfg["enabled"]:
        raise AlertError(
            503,
            f"Set TRADINGVIEW_WEBHOOK_SECRET ({MIN_SECRET_LEN}+ characters) in .env to enable alerts",
        )
    alert = parse_alert(body, cfg["secret"])

    with _submit_lock:
        reason = _limit_reason(alert["ticker"], cfg)
        if reason:
            tv_alert_add(alert, status="skipped", reason=reason)
            logger.info("TradingView alert skipped (%s): %s", alert["ticker"], reason)
            return {"status": "skipped", "reason": reason}

        session_id = str(uuid.uuid4())
        date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        config = {
            "research_depth":   1,
            "analysis_horizon": horizon_for_interval(alert["interval"]),
            "llm_provider":     cfg["llm_provider"],
            "source":           "tradingview",
            "trigger_context":  build_trigger_context(alert),
        }
        session_create(session_id, alert["ticker"], date, "full", config)
        tv_alert_add(alert, status="queued", session_id=session_id)

    position = enqueue_full_pipeline(
        session_id        = session_id,
        ticker            = alert["ticker"],
        analysis_date     = date,
        selected_analysts = list(ANALYST_ORDER),
        config            = config,
    )
    logger.info("TradingView alert queued %s as session %s", alert["ticker"], session_id)
    return {"status": "queued", "session_id": session_id, "queue_position": position}
