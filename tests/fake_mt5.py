"""An in-memory stand-in for the MetaTrader5 package (it only exists on Windows)."""

from types import SimpleNamespace as NS

HOUR = 3600
BROKER_NOW = 1_800_000_000   # broker clock: its own time zone, unrelated to this machine

CONTRACT = {"SILVER": 5000, "XAGUSD": 5000, "GOLD": 100, "AAPL": 1}


class FakeMT5:
    TRADE_ACTION_DEAL, TRADE_ACTION_SLTP = 1, 6
    ORDER_TYPE_BUY = POSITION_TYPE_BUY = DEAL_TYPE_BUY = 0
    ORDER_TYPE_SELL = POSITION_TYPE_SELL = DEAL_TYPE_SELL = 1
    DEAL_ENTRY_IN, DEAL_ENTRY_OUT = 0, 1
    ORDER_TIME_GTC = 0
    ORDER_FILLING_FOK, ORDER_FILLING_IOC, ORDER_FILLING_RETURN = 0, 1, 2
    TRADE_RETCODE_DONE = 10009

    def __init__(self, balance=10_000.0, login=111, symbols=("SILVER", "GOLD", "AAPL")):
        self.account = NS(login=login, server="Demo", balance=balance, equity=balance, margin=0.0,
                          margin_free=balance, leverage=500, currency="USD", profit=0.0)
        self.prices = {"SILVER": (74.00, 74.07), "XAGUSD": (74.00, 74.07),
                       "GOLD": (4000.0, 4000.5), "AAPL": (200.0, 200.1)}
        self.symbols = symbols
        self.positions, self.deals, self.sent = [], [], []
        self.broken = False   # True: reading positions fails

    def initialize(self, **kwargs):
        self.login_args = kwargs
        return True

    def shutdown(self): pass
    def last_error(self): return (-1, "fake error")
    def terminal_info(self): return NS()
    def account_info(self): return self.account
    def symbol_select(self, *_): return True

    def symbol_info(self, name):
        if name not in self.symbols:
            return None
        return NS(visible=True, digits=3, point=0.001, trade_stops_level=20, filling_mode=2,
                  volume_min=0.01, volume_max=50.0, volume_step=0.01)

    def symbol_info_tick(self, name):
        if name not in self.symbols:
            return None
        bid, ask = self.prices[name]
        return NS(bid=bid, ask=ask, time=BROKER_NOW)

    def order_calc_profit(self, order_type, symbol, lots, open_, close):
        sign = 1 if order_type == self.ORDER_TYPE_BUY else -1
        return sign * (close - open_) * lots * CONTRACT[symbol]

    def positions_get(self, ticket=None):
        if self.broken:
            return None
        return tuple(p for p in self.positions if ticket in (None, p.ticket))

    def history_deals_get(self, *_, position=None):
        return tuple(d for d in self.deals if position in (None, d.position_id))

    def add_position(self, magic, age_h=0.0, profit=0.0, symbol="SILVER", type_=0,
                     entry=74.0, sl=73.0, current=74.0):
        ticket = 1000 + len(self.positions) + len(self.deals)
        self.positions.append(NS(
            ticket=ticket, symbol=symbol, type=type_, volume=0.01, price_open=entry,
            price_current=current, sl=sl, tp=0.0, profit=profit, comment="", magic=magic,
            time=BROKER_NOW - age_h * HOUR))
        return ticket

    def close(self, ticket, price, profit, commission=0.0, swap=0.0):
        self.positions = [p for p in self.positions if p.ticket != ticket]
        common = dict(position_id=ticket, ticket=ticket, fee=0.0, swap=swap)
        self.deals += [NS(entry=0, price=74.0, profit=0.0, commission=commission, **common),
                       NS(entry=1, price=price, profit=profit, commission=commission, **common)]

    def order_send(self, request):
        self.sent.append(request)
        done = NS(retcode=self.TRADE_RETCODE_DONE, order=0, comment="done", price=0.0)
        if request["action"] == self.TRADE_ACTION_SLTP:
            next(p for p in self.positions if p.ticket == request["position"]).sl = request["sl"]
        elif "position" in request:
            pos = next(p for p in self.positions if p.ticket == request["position"])
            self.close(pos.ticket, request["price"], pos.profit)
        else:
            done.price = request["price"]
            done.order = self.add_position(request["magic"], symbol=request["symbol"],
                                           type_=request["type"], entry=request["price"],
                                           sl=request["sl"], current=request["price"])
        return done
