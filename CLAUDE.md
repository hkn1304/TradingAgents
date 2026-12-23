# TradingAgents — Project Notes

## Critical gotchas

### yfinance `end` date is EXCLUSIVE
`yf.download(start=..., end=...)` and `provider.get_ohlcv(...)` drop every bar
after the `end` date boundary. Passing `end = utcnow().strftime("%Y-%m-%d")`
(today at midnight) silently excludes ALL of today's intraday bars, making
prices/signals stale for up to 24h with no error.

**Rule: always pass `end = utcnow() + timedelta(days=1)` when fetching OHLCV
up to "now".** Fixed in commit a4a5fb6 at five call sites (server.py chart/
pivots/kalman/portfolio_kalman, guardian.py signal-flip). Any new endpoint
that fetches OHLCV must follow the same rule.

### MT5 Python API quirks
- `history_deals_get()` silently returns nothing for timezone-aware datetimes —
  use naive UTC (`datetime.utcnow()`) or Unix int timestamps, and add a +1h
  buffer on `date_to`.
- Symbol names differ per broker: XM Global uses SILVER/GOLD, MetaQuotes demo
  uses XAGUSD/XAUUSD. `_xm_symbol()` in web/mt5_broker.py probes MT5 live and
  caches whichever name exists — never hardcode a symbol map lookup.

### Trading safety rules
- Automatic code may only close or modify positions with `Position.managed`
  (opened by this app, magic `APP_MAGIC`). Manual trades are the user's.
- No order without a stop loss. Size with `MT5Broker.loss_per_lot()`, which asks
  MT5: one lot is 5000 oz of silver, 100 oz of gold, 1 share. Never `risk / distance`.
- Compare position times with the broker's tick time (`position_age_hours`), not
  the PC clock or UTC.
- Demo and real share `web/trades.db`; key per-account data by `AccountInfo.key`.
- Never return MT5 passwords from an endpoint. `tests/test_trading_safety.py`
  covers these rules; keep it passing.

### The signal has no proven edge
- `web/signal_score.py` is the only place the score is computed; the scan and
  `web/backtest.py` share it. Change the score there, then rerun
  `uv run python scripts/backtest.py XAGUSD XAUUSD`.
- Backtest of 2026-12-23 (score >= 65, default settings, spread included, no swap):
  not passed on silver 15m/1h/4h/1d, gold 1h, EURUSD 1h, AAPL 1h. Gold 1h came
  closest (+0.10 R +- 0.10). Higher scores did not do better than lower ones.
- A change counts as an improvement only if it passes on data it was not tuned on.
  Trying many variants and keeping the best one finds luck, not an edge.

## Conventions
- `APP_PASSWORD` in `.env` (12+ characters) protects the whole app. Without it the
  app answers only to a browser on the same PC, so `trade.hmkh.uk` shows a notice.
- MT5 credentials live in `.env` (gitignored): `MT5_LOGIN/PASSWORD/SERVER`
  (demo) and `MT5_REAL_LOGIN/PASSWORD/SERVER` (XM Global real).
- Server start: `uv run python api_server.py` (port 8000). Restarts sometimes
  need a retry with longer sleep (12-15s) before the port is listening.
- PWA service worker: never cache index.html; bump `CACHE` version in
  pwa/sw.js when changing cached static assets.
- yfinance downloads are wrapped in `_yf_download_lock` (threading lock) —
  stagger background fetches ~2s apart to avoid contention.
