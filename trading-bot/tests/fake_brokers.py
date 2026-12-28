"""Small in-memory paper accounts: they keep cash, positions and orders, so whole sequences can run through the bots."""
import itertools
import math

import pandas as pd

from app.broker import BrokerError
from app.trading212 import YahooData

OPEN = {"new", "partially_filled", "pending_cancel"}


def candles(close, last_day, zone="America/New_York", target=None):
    """Daily candles ending on last_day; target: the session their signal is for."""
    index = pd.bdate_range(end=last_day, periods=len(close), tz=zone).tz_convert("UTC")
    frame = pd.DataFrame({k: list(map(float, close)) for k in ("open", "high", "low", "close")}, index=index)
    frame["volume"] = 1e6
    frame.attrs.update(market_timezone=zone, target_session=target, input_complete_at=None)
    return frame


class Account:
    def __init__(self, prices, cash=10000.):
        self.prices, self.cash = dict(prices), float(cash)
        self.held, self.orders = {}, []  # {symbol: [qty, average price]}, every order ever sent
        self.fills = True                # False: purchases stay open
        self.ids = itertools.count(1)

    def equity(self):
        return self.cash + sum(qty * self.prices[s] for s, (qty, _) in self.held.items())

    def open(self, symbol=None):
        return [o for o in self.orders if o["status"] in OPEN and symbol in (None, o["symbol"])]

    def add(self, symbol, side, qty, kind, price, **extra):
        order = {"id": str(next(self.ids)), "symbol": symbol, "side": side, "qty": float(qty), "filled_qty": 0.,
                 "type": kind, "status": "new", "limit_price": price if kind == "limit" else None,
                 "stop_price": price if kind == "stop" else None, **extra}
        self.orders.append(order)
        return order

    def match(self):
        for o in self.open():
            price = self.prices[o["symbol"]]
            if (o["type"] == "market" or o["type"] == "stop" and price <= float(o["stop_price"])
                    or o["type"] == "limit" and self.fills and price <= float(o["limit_price"])):
                self.fill(o, price)

    def fill(self, order, price, part=None):
        """The whole rest of an order, or only a part of it."""
        shares = part or self.rest(order)
        qty, average = self.held.get(order["symbol"], [0., 0.])
        if order["side"] == "buy":
            self.cash -= shares * price
            self.held[order["symbol"]] = [qty + shares, (qty * average + shares * price) / (qty + shares)]
        else:
            self.cash += shares * price
            self.held[order["symbol"]] = [qty - shares, average]
            if self.held[order["symbol"]][0] < 1e-9:
                del self.held[order["symbol"]]
        order["filled_qty"] += shares
        order.update(status="partially_filled" if self.rest(order) else "filled", filled_avg_price=str(price))

    @staticmethod
    def rest(order):
        return order["qty"] - order["filled_qty"]

    def move(self, symbol, price):
        self.prices[symbol] = price
        self.match()

    def cancel(self, order_id):
        order = next(o for o in self.orders if o["id"] == order_id)
        assert order["status"] in OPEN, "canceled an order that was already closed"
        order["status"] = "canceled"


class FakeAlpaca(Account):
    base = "paper"

    def __init__(self, prices, cash=10000.):
        super().__init__(prices, cash)
        self.untradable, self.is_open, self.last_equity = set(), True, None
        self.at("2026-10-15T14:00:00Z")

    def at(self, moment):
        """New time; a new day starts with today's account value as yesterday's close."""
        moment = pd.Timestamp(moment)
        if not hasattr(self, "now") or moment.date() != self.now.date():
            self.last_equity = self.equity()
        self.now = moment

    def account(self):
        return {"status": "ACTIVE", "equity": str(self.equity()), "last_equity": str(self.last_equity),
                "cash": str(self.cash), "buying_power": str(self.cash)}

    def clock(self):
        day = self.now.tz_convert("America/New_York").normalize()
        close = day + pd.Timedelta(hours=16)
        return {"timestamp": self.now.isoformat(), "is_open": self.is_open, "next_close": close.isoformat(),
                "next_open": (day + pd.Timedelta(days=1, hours=9.5)).isoformat()}

    def positions(self):
        return [{"symbol": s, "qty": str(qty), "avg_entry_price": str(average), "market_value": str(qty * self.prices[s]),
                 "unrealized_pl": str(qty * (self.prices[s] - average)), "unrealized_plpc": str(self.prices[s] / average - 1)}
                for s, (qty, average) in self.held.items()]

    def open_orders(self):
        return [{**o, "qty": str(o["qty"]), "filled_qty": str(o["filled_qty"])} for o in self.open()]

    def asset(self, symbol):
        return {"tradable": symbol not in self.untradable, "status": "active", "class": "us_equity", "fractionable": True}

    def latest_price(self, symbol, max_age=120):
        return self.prices[symbol]

    def submit(self, payload):
        symbol, side, qty = payload["symbol"], payload["side"], float(payload["qty"])
        if any(o["side"] != side for o in self.open(symbol)):
            raise BrokerError("opposite side order exists", 403)
        if side == "sell" and qty > self.held.get(symbol, [0])[0] - sum(map(self.rest, self.open(symbol))) + 1e-9:
            raise BrokerError("insufficient qty available", 403)
        price = payload.get("stop_price") if payload["type"] == "stop" else payload.get("limit_price")
        order = self.add(symbol, side, qty, payload["type"], price, client_order_id=payload["client_order_id"],
                         time_in_force=payload["time_in_force"], order_class=payload.get("order_class"),
                         submitted_at=self.now.isoformat())
        reply = dict(order)
        self.match()
        return reply

    def order(self, client_id):
        found = next((o for o in self.orders if o["client_order_id"] == client_id), None)
        if not found:
            raise BrokerError("not found", 404)
        return dict(found)


class FakeTrading212(Account):
    base = "https://demo.trading212.com/api/v0"
    unknown_exchanges = ()

    def __init__(self, listings, prices, cash=10000.):
        super().__init__(prices, cash)
        self.listings = {ticker: {"ticker": ticker, "name": spec["symbol"], "type": "ETF", "currencyCode": spec["currency"],
                                  "isin": spec["isin"], "maxOpenQuantity": 100000,
                                  "schedule": {"mic": spec["mic"], "exchange": "Xetra"}} for ticker, spec in listings.items()}
        self.now = pd.Timestamp("2026-10-15T08:00Z")  # 10:00 in Germany

    def account(self):
        return {"id": "212", "equity": self.equity(), "cash": self.cash, "currency": "EUR", "mode": "paper"}

    def positions(self):
        return [{"symbol": s, "qty": qty, "available_qty": qty - sum(self.rest(o) for o in self.open(s) if o["side"] == "sell"),
                 "avg_entry_price": average, "current_price": self.prices[s], "market_value": qty * self.prices[s],
                 "unrealized_pl": qty * (self.prices[s] - average), "currency": "EUR"} for s, (qty, average) in self.held.items()]

    def open_orders(self):
        return [dict(o) for o in self.open()]

    def metadata(self):
        return self.listings

    def instrument(self, ticker):
        return self.listings[ticker]

    def session_for(self, ticker, now):
        day = now.tz_convert("Europe/Berlin").normalize()
        opening, close = day + pd.Timedelta(hours=9), day + pd.Timedelta(hours=17.5)
        return {"open": opening <= now < close, "opening": opening, "close": close,
                "prior_close": close - pd.offsets.BDay(1), "next_open": opening + pd.offsets.BDay(1)}

    def submit(self, symbol, side, qty, *, kind, price=None):
        if side == "buy":
            assert qty * (price or self.prices[symbol]) <= self.cash * .95 + 1e-6, "Trading 212 takes at most 95 % of the free money"
            assert qty == math.floor(qty), "whole shares only"
        elif qty > self.held.get(symbol, [0])[0] - sum(map(self.rest, self.open(symbol))) + 1e-9:
            raise BrokerError("selling more than is available", 400)
        order = self.add(symbol, side, qty, kind, price, created_at=self.now.isoformat())
        reply = dict(order)
        self.match()
        return reply

    def order(self, order_id, symbol):
        return dict(next(o for o in self.orders if o["id"] == order_id))


class FakeCandles:
    """Market data for the Trading 212 side: live prices from the fake account, candles from a dict."""
    verify = staticmethod(YahooData.verify)

    def __init__(self, broker, frames=None):
        self.broker, self.frames = broker, frames or {}

    def bars(self, instrument, spec, now):
        return self.frames[instrument["ticker"]]

    def quote(self, instrument, spec, now):
        return self.broker.prices[instrument["ticker"]]

    def execution_fx(self, source, target, now):
        return 1.
