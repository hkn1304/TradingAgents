"""The rules that keep the app from losing money by accident, run against a fake MT5."""

import time

import pytest
from fastapi.testclient import TestClient

import web.guardian as guardian
import web.mt5_broker as mt5_broker
import web.server as server
import web.trades_db as trades_db
from tests.fake_mt5 import CONTRACT, FakeMT5
from web.execution_engine import ExecutionEngine, _parse_trade_levels

pytestmark = pytest.mark.unit
APP, MANUAL = mt5_broker.APP_MAGIC, 0


class Rig:
    def __init__(self, monkeypatch):
        self.monkeypatch = monkeypatch
        self.use(FakeMT5())
        self.broker = mt5_broker.MT5Broker()
        self.engine = ExecutionEngine(self.broker)
        self.broker.connect(111, "pw", "Demo")
        self.engine.update_config(require_agent=False)

    def use(self, fake):
        self.mt5 = fake
        self.monkeypatch.setattr(mt5_broker, "mt5", fake)

    def trade(self, direction="buy", atr=0.5, ticker="XAGUSD", agent=None, **scan):
        if agent:
            self.engine.update_config(require_agent=True)
            self.engine._find_recent_agent_signal = lambda *_: {
                "session_id": "s1", "rating": "Buy", "age_hours": 1.0, **agent}
        scan = {"direction": direction, "signal_strength": 80, "models_agree": True, **scan}
        signal, reason = self.engine.check_concurrence(ticker, scan)
        if signal is None:
            return {"success": False, "comment": reason}
        return self.engine.execute_signal(signal, atr=atr)

    def tick(self):
        guardian._tick(self.broker, self.engine, None)

    def loss_at_stop(self):
        o = self.mt5.sent[-1]
        return abs(o["price"] - o["sl"]) * o["volume"] * CONTRACT[o["symbol"]]


@pytest.fixture
def rig(monkeypatch, tmp_path):
    monkeypatch.setattr(trades_db, "_DB_PATH", str(tmp_path / "trades.db"))
    monkeypatch.setattr(mt5_broker, "_MT5_AVAILABLE", True)
    monkeypatch.setattr(guardian, "_check_signal_flip", lambda p: None)
    monkeypatch.setattr(guardian, "_maybe_morning_briefing", lambda *a: None)
    guardian._breakeven_done.clear()
    mt5_broker._symbol_cache.clear()
    trades_db.init_trades_db()
    return Rig(monkeypatch)


# ── Direction ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("word, side", [("buy", 0), ("bullish", 0), ("sell", 1), ("bearish", 1)])
def test_direction_is_not_inverted(rig, word, side):
    assert rig.trade(word)["success"]
    order = rig.mt5.sent[-1]
    assert order["type"] == side
    assert (order["sl"] < order["price"] < order["tp"]) == (side == 0)
    assert (order["sl"] > order["price"] > order["tp"]) == (side == 1)


@pytest.mark.parametrize("word", ["neutral", "", "BUY!", None])
def test_unknown_direction_never_trades(rig, word):
    assert not rig.trade(word)["success"] and not rig.mt5.sent


@pytest.mark.parametrize("word, rating, ok", [
    ("buy", "Buy", True), ("buy", "Sell", False), ("sell", "Buy", False), ("sell", "Sell", True)])
def test_agent_can_veto(rig, word, rating, ok):
    assert rig.trade(word, agent={"rating": rating})["success"] is ok
    assert bool(rig.mt5.sent) is ok


# ── Size and stop ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("ticker, atr", [("XAGUSD", 0.5), ("XAUUSD", 20.0), ("AAPL", 2.0)])
@pytest.mark.parametrize("direction", ["buy", "sell"])
def test_stop_loses_at_most_the_chosen_risk(rig, ticker, atr, direction):
    rig.engine.update_config(risk_pct=0.02)
    assert rig.trade(direction, atr=atr, ticker=ticker)["success"]
    assert 100 <= rig.loss_at_stop() <= 200.0001   # 2% of 10,000, rounded down to a lot step


def test_the_250000_dollar_order(rig):
    """Silver with a $1 stop and $100 risk once asked for 50 lots."""
    assert rig.trade(agent={"entry_price": 74.0, "stop_loss": 73.07})["success"]
    assert rig.mt5.sent[-1]["volume"] == 0.02 and rig.loss_at_stop() == pytest.approx(100)


def test_risk_uses_equity_when_it_is_lower(rig):
    trades_db.day_start_equity("111@Demo", 5000.0)
    rig.mt5.account.equity = 5000.0
    assert not rig.trade(atr=0.51)["success"]   # 0.01 lot risks $51, limit is $50


def test_refuses_when_smallest_lot_risks_too_much(rig):
    rig.mt5.account.balance = rig.mt5.account.equity = 1000.0
    result = rig.trade()
    assert not result["success"] and "Smallest lot" in result["comment"] and not rig.mt5.sent


@pytest.mark.parametrize("atr", [None, 0, -1.0, float("nan"), float("inf"), 50.0])
def test_no_stop_no_trade(rig, atr):
    result = rig.trade(atr=atr)
    assert not result["success"] and "stop loss" in result["comment"] and not rig.mt5.sent


@pytest.mark.parametrize("bad_stop", [75.0, 74.06, 2.0, 1.0])   # wrong side, too close, misread
def test_bad_agent_stop_falls_back_to_atr(rig, bad_stop):
    assert rig.trade(agent={"stop_loss": bad_stop})["success"]
    assert rig.mt5.sent[-1]["sl"] == pytest.approx(73.07)
    rig.mt5.positions.clear()
    assert not rig.trade(atr=None, agent={"stop_loss": bad_stop})["success"]


def test_broker_itself_refuses_an_order_without_a_valid_stop(rig):
    for side, sl in (("buy", None), ("buy", 75.0), ("sell", 73.0), ("hold", 73.0)):
        assert not rig.broker.place_market_order("XAGUSD", side, 0.01, sl=sl).success
    assert not rig.mt5.sent


def test_never_trades_blind_or_twice(rig):
    rig.mt5.broken = True
    assert not rig.trade()["success"]
    rig.mt5.broken = False
    assert rig.trade()["success"]
    assert "already open" in rig.trade()["comment"]
    rig.engine.update_config(max_positions=1)
    assert "Max positions" in rig.trade(ticker="AAPL")["comment"]
    assert len(rig.mt5.sent) == 1


@pytest.mark.parametrize("text, expected", [
    ("**Entry Price**: 74.5\n\n**Stop Loss**: 73.2", (74.5, 73.2)),
    ("1. Entry: $4,010.50.\n2. Stop loss: 2.5% below, at 3,990", (4010.5, 3990.0)),
    ("Entry: 74\nMomentum is slightly weaker than 12\nStop: 3%", (74.0, None)),
])
def test_reading_levels_from_the_plan(text, expected):
    assert _parse_trade_levels(text)[:2] == expected


# ── Guardian ──────────────────────────────────────────────────────────────────

def test_guardian_leaves_manual_trades_alone(rig):
    rig.mt5.add_position(MANUAL, age_h=500, profit=-50.0)
    rig.mt5.add_position(MANUAL, age_h=1, profit=50.0, current=80.0)   # past breakeven
    rig.tick()
    assert not rig.mt5.sent and len(rig.mt5.positions) == 2


@pytest.mark.parametrize("age_h, closed", [(19.9, False), (20.1, True)])
@pytest.mark.parametrize("zone", ["UTC", "Europe/Istanbul", "America/New_York"])
def test_guardian_closes_its_own_stale_trade_on_time(rig, monkeypatch, age_h, closed, zone):
    monkeypatch.setenv("TZ", zone)
    time.tzset()
    try:
        rig.mt5.add_position(APP, age_h=age_h, profit=-5.0)
        rig.tick()
        assert (not rig.mt5.positions) is closed
    finally:
        monkeypatch.undo()
        time.tzset()


def test_guardian_moves_its_own_stop_to_breakeven(rig):
    rig.mt5.add_position(APP, profit=5.0, current=74.6)
    rig.tick()
    assert rig.mt5.positions[0].sl == 74.0


# ── Daily loss limit ──────────────────────────────────────────────────────────

def test_daily_loss_limit_holds_until_tomorrow(rig, monkeypatch):
    rig.tick()                                   # records 10,000
    rig.mt5.account.equity = 9790.0
    assert "Daily loss limit" in rig.trade()["comment"]

    rig.mt5.account.equity = 10_000.0            # recovering, saving settings or restarting
    rig.engine.update_config(enabled=True)       # does not lift it
    rig.engine = ExecutionEngine(rig.broker)
    rig.engine.update_config(require_agent=False)
    assert "Daily loss limit" in rig.trade()["comment"] and not rig.mt5.sent

    rig.mt5.account.login = 222                  # another account is unaffected
    assert rig.trade()["success"]
    rig.mt5.positions.clear()
    rig.mt5.account.login = 111
    monkeypatch.setattr(trades_db, "_today", lambda: "2099-01-01")
    assert rig.trade()["success"]


# ── Journal ───────────────────────────────────────────────────────────────────

def test_trade_is_journaled_with_the_real_result(rig):
    ticket = rig.trade(regime="trending", rw_signal="buy")["ticket"]
    assert trades_db.trade_journal_open_tickets("111@Demo") == [ticket]
    rig.mt5.close(ticket, price=75.0, profit=46.5, commission=-1.0, swap=-0.5)
    rig.tick()
    stats = trades_db.trade_journal_stats()
    assert stats["total_closed"] == 1
    assert stats["score_buckets"]["70-85"] == {"trades": 1, "win_rate": 1.0, "avg_pnl": 43.5}
    assert stats["regimes"]["trending"]["trades"] == 1


def test_switching_accounts_does_not_close_the_other_accounts_trades(rig):
    ticket = rig.trade()["ticket"]
    rig.use(FakeMT5(login=222))
    rig.tick()
    assert trades_db.trade_journal_open_tickets("111@Demo") == [ticket]


def test_journal_from_before_accounts_were_stored_still_opens(rig, tmp_path, monkeypatch):
    path = str(tmp_path / "old.db")
    monkeypatch.setattr(trades_db, "_DB_PATH", path)
    trades_db.init_trades_db()
    with trades_db._conn() as c:
        c.execute("ALTER TABLE trade_journal DROP COLUMN account")
    trades_db.init_trades_db()
    assert rig.trade()["success"] and len(trades_db.trade_journal_open_tickets("111@Demo")) == 1


# ── Web API ───────────────────────────────────────────────────────────────────

@pytest.fixture
def web(rig, monkeypatch):
    monkeypatch.setenv("APP_PASSWORD", "")
    for prefix, login in (("MT5", "111"), ("MT5_REAL", "999")):
        monkeypatch.setenv(f"{prefix}_LOGIN", login)
        monkeypatch.setenv(f"{prefix}_PASSWORD", f"secret-{login}")
        monkeypatch.setenv(f"{prefix}_SERVER", f"Server-{login}")
    monkeypatch.setattr(server, "_mt5_broker", rig.broker)
    monkeypatch.setattr(server, "_exec_engine", rig.engine)
    return TestClient(server.app, base_url="http://localhost", client=("127.0.0.1", 50000))


def test_config_never_contains_a_password(web):
    r = web.get("/api/config")
    assert r.json()["mt5_accounts"]["real"] == {
        "login": "999", "server": "Server-999", "password_saved": True}
    assert "secret-" not in r.text


def test_saved_password_only_goes_to_its_own_server(web, rig):
    body = {"login": 999, "server": "evil.example"}
    assert web.post("/api/mt5/connect", json=body).status_code == 200
    assert rig.mt5.login_args["server"] == "Server-999"
    assert rig.mt5.login_args["password"] == "secret-999"
    assert web.post("/api/mt5/connect", json={"login": 5}).status_code == 400


def test_settings_reject_reckless_values(web, rig):
    for bad in ({"risk_pct": 1}, {"risk_pct": 0}, {"drawdown_pct": 0}, {"max_positions": 0}):
        assert web.post("/api/mt5/config", json=bad).status_code == 422
    assert rig.engine.get_config()["risk_pct"] == 0.01


def test_execute_endpoint_buys_on_buy(web, rig):
    r = web.post("/api/mt5/execute", json={
        "ticker": "XAGUSD", "direction": "buy", "signal_strength": 80, "models_agree": True, "atr": 0.5})
    assert r.json()["executed"] and rig.mt5.sent[-1]["type"] == FakeMT5.ORDER_TYPE_BUY
    assert web.get("/api/mt5/status").json()["positions"][0]["managed"] is True
