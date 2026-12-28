"""Trend-Bot: hold the S&P 500 and the Nasdaq 100 while they are above their 200-day average, otherwise cash.

One rule for both brokers, each on the daily candles of a fund it can buy itself:
- In: a close more than 2 % above the 200-day average. Out: more than 2 % below. In between nothing changes.
- Each index gets half of the bot's budget; orders follow in the session after the close that decided.
- Every purchase has its own wide safety stop, resting at the broker. After a stop-out the index pauses.
- Positions are never re-sized. If a slot could not be filled (cash tied up in other bots, a raised weight),
  the rest is bought later in the next fund on the same index: each purchase keeps its own price and stop, and
  Alpaca rejects a buy anyway while a stop order for the same fund is open.
- The dashboard can switch the trend rule off: then both funds are always held (more return, full crashes).

signal() and plan() are pure; the engines of both brokers and the backtest in docs/trend-bot.md use them
unchanged. TrendEngine is the Alpaca side; the Trading 212 side is a book of trading212_engine.py.
"""
import math
import threading
import time

import numpy as np
import pandas as pd

from .allocation import allocation, bot_capital, bot_share, free_money
from .broker import Alpaca
from .execution import Executor
from .store import utcnow

NY = "America/New_York"
SMA = 200           # sessions in the average
BAND = .02          # distance from the average that switches the state
INVEST = .98        # of the bot's budget; the rest covers rounding and price moves until the fill
MIN_LOT = .25       # a purchase fills at least this share of its slot
PAUSE_DAYS = 28     # calendar days (20 sessions) without new purchases of an index after its stop was hit
CHART_BARS = 260
OPEN_MINUTES = 5    # no orders in the first minutes after the open ...
CLOSE_MINUTES = 15  # ... and no purchases in the last ones
BUY_MINUTES = 15    # an unfilled purchase is canceled after this time and tried again
MAX_ATTEMPTS = 4    # purchases per fund and day
DOWN = "Abwärtstrend: unter dem 200-Tage-Schnitt"
HALTED = "Drawdown-Stopp erreicht"

# Funds per index in order of preference. A fund that is unavailable, too expensive for the slot or already
# held is skipped, so the later ones serve as substitutes and for topping up.
ALPACA = {"S&P 500": ("VOO", "SPYM", "IVV"), "Nasdaq 100": ("QQQM", "QQQ")}
# Trading 212: euro listings on Xetra (no currency fee). ISINs from Xetra's official instrument list. The signal
# comes from the first one the account offers, so those with 1,000 candles at the free data source stand in front.
XETRA = {index: {ticker: {"symbol": symbol, "mic": "XETR", "currency": "EUR", "isin": isin}
                 for ticker, symbol, isin in funds}
         for index, funds in {
             "S&P 500": (("SXR8d_EQ", "SXR8", "IE00B5BMR087"), ("VUSAd_EQ", "VUSA", "IE00B3XXRP09"),
                         ("VUAAd_EQ", "VUAA", "IE00BFMXXD54"), ("SPYLd_EQ", "SPYL", "IE000XZSV718")),
             "Nasdaq 100": (("XNASd_EQ", "XNAS", "IE00BMFKG444"), ("SXRVd_EQ", "SXRV", "IE00B53SZB19"),
                            ("EQQQd_EQ", "EQQQ", "IE0032077012"))}.items()}


def states(close):
    """True on every day whose close leaves the bot invested (needs 200 closes; before that False)."""
    average = close.rolling(SMA).mean()
    side = np.where(close > average * (1 + BAND), 1., np.where(close < average * (1 - BAND), 0., np.nan))
    return pd.Series(side, index=close.index).ffill().fillna(0.).astype(bool), average


def signal(frame):
    """Current state of one index from completed daily candles; None with too little history."""
    close = frame["close"].astype(float)
    if len(close) < SMA:
        return None
    up, average = states(close)
    zone = frame.attrs.get("market_timezone", NY)

    def date(at):
        return str(at.tz_convert(zone).date())
    last, mean = float(close.iloc[-1]), float(average.iloc[-1])
    return {"up": bool(up.iloc[-1]), "since": date(up.index[up != up.shift()][-1]), "close": last, "average": mean,
            "distance": last / mean - 1, "buy_above": mean * (1 + BAND), "sell_below": mean * (1 - BAND),
            "bar_day": date(frame.index[-1]), "target_session": frame.attrs.get("target_session"),
            "chart": {"bars": [{"at": date(at), **{k: round(float(row[k]), 4) for k in ("open", "high", "low", "close")}}
                               for at, row in frame.tail(CHART_BARS).iterrows()],
                      "average": [None if pd.isna(v) else round(float(v), 4) for v in average.tail(CHART_BARS)]}}


def load(fund, bars):
    """signal() for one fund, or why there is none. Always the same fund: two funds near a threshold may differ."""
    try:
        state = signal(bars(fund))
    except Exception as exc:
        return {"fund": fund, "up": None, "error": f"{fund}: {str(exc)[:180]}", "at": utcnow()}
    return {"fund": fund, "at": utcnow(), **(state or {"up": None, "error": f"{fund}: weniger als {SMA} Tageskerzen"})}


def fresh(signals, day):
    """Only signals from the latest completed session may trade: made for today or, after the close, the next one."""
    return {index: state if state.get("up") is None or (state.get("target_session") or "") >= day else
            {**state, "up": None, "error": "Wartet auf die Tageskerze des letzten Handelstags"}
            for index, state in signals.items()}


def plan(indices, signals, lots, capital, cash, blocked=None, always=False):
    """What to do now, one row per index: funds to sell, or funds to buy (first usable one) for an amount.

    lots: {fund: market value} of the bot's own positions. blocked: {fund or index: reason} not to be bought now.
    always: hold both indices whatever the trend says.
    """
    blocked, rows = blocked or {}, []
    slot = max(0., capital) * INVEST / len(indices)
    for index, funds in indices.items():
        state = signals.get(index) or {}
        up = True if always else state.get("up")
        held = [f for f in funds if f in lots]
        value = sum(lots[f] for f in held)
        row = {"index": index, "slot": slot, "value": value, "held": held, "sell": [], "buy": [], "amount": 0.}
        gap = f"Kurs {state.get('distance') or 0:+.1%} zum 200-Tage-Schnitt".replace(".", ",").replace("%", " %")
        view = "Immer investiert (Trendregel aus)" if always else f"Aufwärtstrend: {gap}"
        missing = min(slot - value, cash)
        usable = [f for f in funds if f not in lots and f not in blocked]
        if up is None:
            reason = state.get("error") or "Wartet auf die ersten Tageskerzen"
        elif not up:
            row["sell"] = held
            reason = f"Abwärtstrend: {gap}; " + ("wird verkauft" if held else f"wartet in bar auf mehr als +{BAND * 100:.0f} %")
        elif slot <= 0:
            reason = "Kein Budget: Gewichtung 0 %"
        elif slot - value < slot * MIN_LOT:
            reason = f"{view}; investiert"
        elif index in blocked:
            reason = blocked[index]
        elif missing < slot * MIN_LOT:
            reason = "Zu wenig freies Geld; kauft, sobald andere Positionen verkauft sind"
        elif not usable:
            reason = next((blocked[f] for f in funds if f in blocked), "Kein weiterer Fonds auf diesen Index verfügbar")
        else:
            row.update(buy=usable, amount=missing)
            cash -= missing
            reason = view
        rows.append({**row, "reason": reason})
    return rows


def table(rows, signals, actions):
    """Dashboard rows: the signal, the position and what the bot does about it. actions: {index: (action, reason)}."""
    keep = ("fund", "up", "since", "close", "average", "distance", "buy_above", "sell_below", "bar_day")
    out = []
    for row in rows:
        action, reason = actions.get(row["index"]) or ("HOLD" if row["held"] else "WAIT", row["reason"])
        state = signals.get(row["index"]) or {}
        out.append({**{k: state.get(k) for k in keep}, **{k: row[k] for k in ("index", "slot", "value", "held")},
                    "action": action, "reason": reason})
    return out


def pause(store, index, now, fund, why=None):
    """After a stop-out (or a sale by hand) the index stays in cash for a while."""
    until = str((now + pd.Timedelta(days=PAUSE_DAYS)).date())
    store.set(f"pause:{index}", until)
    store.event("decision", {"symbol": fund, "action": "SELL", "risk_exit": True,
        "reason": f"{why or 'Stop-Loss beim Broker ausgelöst oder von Hand verkauft'}; {index} pausiert bis {until}"})


def on_step(price, rounding):
    """Price on a step that every fund on Xetra accepts (its real step is a divisor of this one)."""
    step = .01 if price < 100 else .1 if price < 1000 else 1
    return round(rounding(price / step - 1e-9) * step, 2)


def leaving(store, exit_key, funds, orders):
    """{index: (action, reason)} while one of its funds is on its way out: nothing else on that index is bought then.

    A stop order that filled only partly would otherwise look like a slot with free room.
    """
    selling = {o["symbol"] for o in orders if o["side"] == "sell" and float(o.get("filled_qty") or 0) > 0}
    out = {}
    for index, names in funds.items():
        for fund in (f for f in names if store.get(f"owned:{f}")):
            why = (HALTED if store.get("halt") else
                   store.get(f"{exit_key}:{fund}") or ("Stop-Loss wird ausgeführt" if fund in selling else None))
            if why:
                out[index] = ("SELL", f"{why}; {fund} wird verkauft")
            elif store.get(f"flat_observed:{fund}"):
                out[index] = ("WAIT", f"{fund}: Bestand wird noch abgeglichen")
    return out


def paused(store, indices, day):
    return {index: f"Pause nach einem Stop-Loss bis {until}" for index in indices
            if (until := store.get(f"pause:{index}")) and day < until}


class TrendEngine:
    """Alpaca side. Same interface as Engine for PortfolioEngine: cycle(snapshot, phase, allow_action) -> acted."""

    def __init__(self, config, store, broker=None):
        self.config, self.store = config, store
        self.broker = broker or Alpaca(config)
        self.executor = Executor(config, store, self.broker)
        self.stop = threading.Event()
        self.thread, self.next_load = None, 0.
        self.unfit = {}                # fund -> (retry at, why it cannot be bought)
        self.store.set("entries_enabled", False)

    def shutdown(self):
        self.stop.set()

    def data_tick(self):
        """Signals from completed daily candles, refreshed every 15 minutes (every minute after an error)."""
        if self.thread and self.thread.is_alive() or time.monotonic() < self.next_load:
            return

        def work():
            signals = {index: load(funds[0], self.broker.bars) for index, funds in ALPACA.items()}
            self.store.set("signals", signals)
            self.next_load = time.monotonic() + (60 if any(s.get("error") for s in signals.values()) else 900)
        self.thread = threading.Thread(target=work, name="trend-data", daemon=True)
        self.thread.start()

    def cycle(self, snapshot, phase="all", allow_action=True):
        account, clock, positions, orders, reconciled = snapshot
        now = pd.Timestamp(clock["timestamp"])
        local = now.tz_convert(NY)
        day = local.date().isoformat()
        equity, prior = float(account["equity"]), float(account.get("last_equity") or account["equity"])
        held = {p["symbol"]: p for p in positions if float(p["qty"]) > 0}
        own = {s: held[s] for s in self.store.owned_symbols() if s in held}
        halt = self.drawdown(equity)
        # A bad day only stops new purchases: selling an index fund after a 2 % day cost return in every test.
        loss = equity <= prior * (1 - self.config.daily_loss) or self.store.get("loss_halt_day") == day
        remaining = ((pd.Timestamp(clock["next_close"]) - now).total_seconds() / 60
                     if clock["is_open"] and clock.get("next_close") else 0)
        trading = clock["is_open"] and local.hour * 60 + local.minute >= 9 * 60 + 30 + OPEN_MINUTES
        closed = ("Einstiege sind pausiert" if halt or not self.store.get("entries_enabled", False) else
                  "Tagesverlust-Grenze des Kontos erreicht; heute keine Käufe" if loss else
                  "Kauft zur Börsenzeit (09:35 bis 15:45 New York)" if not trading or remaining <= CLOSE_MINUTES else None)
        args = (account, positions, orders, day)
        acted = not allow_action
        if phase in ("all", "risk"):
            acted = self.risk(args, own, now, clock["is_open"], halt, closed, acted)
        if phase in ("all", "decisions"):
            self.data_tick()
            acted = self.decide(args, own, trading, closed, reconciled, acted)
        return acted

    def drawdown(self, equity):
        """The emergency brake: too far below the account's peak, the bot sells and waits for a manual reset."""
        halt, peak = self.store.get("halt"), self.store.get("equity_peak")
        if halt or peak is None and not self.store.get("entries_enabled", False):
            return halt  # The peak counts from the first time the bot is switched on.
        peak = max(peak or 0., equity)
        self.store.set("equity_peak", peak)
        if equity > peak * (1 - self.config.trend_max_drawdown):
            return None
        halt = {"at": utcnow(), "drawdown": round((1 - equity / peak) * 100, 2),
                "limit": self.config.trend_max_drawdown * 100, "peak": peak}
        self.store.set("halt", halt)
        self.store.set("entries_enabled", False)
        return halt

    def risk(self, args, own, now, is_open, halt, closed, acted):
        account, positions, orders, day = args
        for order in orders:
            if acted or order.get("side") != "buy" or order.get("status") == "pending_cancel" or not self.store.owns_order(order):
                continue
            submitted = order.get("submitted_at") or order.get("created_at")
            if closed or not submitted or now - pd.Timestamp(submitted) > pd.Timedelta(minutes=BUY_MINUTES):
                self.broker.cancel(order["id"])
                acted = True
        for symbol in self.store.owned_symbols():
            if symbol not in own:
                acted = self.release(symbol, orders, now, acted)
                continue
            self.store.set(f"flat_observed:{symbol}", None)
            position = own[symbol]
            resting = any(o["symbol"] == symbol and o.get("type") == "stop" for o in orders)
            reason = self.store.get(f"exit:{symbol}")  # A started sale is finished: its stop is already canceled.
            if halt:
                reason = HALTED
            elif not reason and not resting and float(position.get("unrealized_plpc") or 0) <= -self.config.trend_stop_loss:
                reason = "Stop-Loss erreicht"
            if reason and is_open and not acted:
                acted = self.sell(args, symbol, reason)
            elif not reason and not acted:
                acted = self.protect(position, orders, day)
        return acted

    def release(self, symbol, orders, now, acted):
        """Give a fund up once two looks at least 15 seconds apart show neither a position nor a purchase."""
        if any(o["side"] == "buy" for o in [*(x for x in orders if x["symbol"] == symbol),
                                            *(x for x in self.store.unresolved_orders() if x["symbol"] == symbol)]):
            return acted
        seen = self.store.get(f"flat_observed:{symbol}")
        if seen is None:
            self.store.set(f"flat_observed:{symbol}", time.time())
            return acted
        if time.time() - seen < 15 or acted:
            return acted
        leftover = next((o for o in orders if o["symbol"] == symbol and o.get("status") != "pending_cancel"), None)
        if leftover:
            self.broker.cancel(leftover["id"])  # A stop without shares could otherwise open a short position.
            return True
        index = next((i for i, funds in ALPACA.items() if symbol in funds), None)
        bought = next((float(o.get("filled_qty") or 0) for o in self.store.orders(1000, symbol) if o["side"] == "buy"), 0)
        if index and bought and self.store.get(f"exit:{symbol}") not in (DOWN, HALTED):
            pause(self.store, index, now, symbol, self.store.get(f"exit:{symbol}"))
        for key, value in (("exit", None), ("flat_observed", None), ("owned", False)):
            self.store.set(f"{key}:{symbol}", value)
        return acted

    def sell(self, args, symbol, reason):
        account, positions, orders, day = args
        self.store.set(f"exit:{symbol}", reason)
        status = self.executor.execute(symbol, "SELL", day, account, positions, orders, force_exit=True)
        self.store.event("decision", {"symbol": symbol, "action": "SELL", "reason": f"{reason}; {status}", "risk_exit": reason != DOWN})
        return self.executor.changed

    def protect(self, position, orders, day):
        """Keep one good-till-canceled stop for the whole position at Alpaca, which drops such orders after 90 days."""
        symbol, qty = position["symbol"], math.floor(float(position["qty"]))
        price = round(float(position["avg_entry_price"]) * (1 - self.config.trend_stop_loss), 2)
        mine = [o for o in orders if o["symbol"] == symbol]
        if qty < 1 or any(o["side"] == "buy" or o.get("status") == "pending_cancel" for o in mine):
            return False  # Alpaca rejects a stop while a purchase of the same fund is still open.
        if not mine:
            return self.executor.protect(symbol, qty, price, day)
        order = mine[0]
        if (len(mine) > 1 or order.get("type") != "stop" or abs(float(order.get("stop_price") or 0) - price) > .015
                or float(order["qty"]) - float(order.get("filled_qty") or 0) != qty):
            self.broker.cancel(order["id"])
            return True
        return False

    def obstacles(self, positions, own, pending, day):
        """Indices in a pause and funds that cannot be bought now, each with its reason."""
        blocked = paused(self.store, ALPACA, day)
        for fund in (f for funds in ALPACA.values() for f in funds if f not in own):
            retry, why = self.unfit.get(fund, (0, None))
            if fund in pending:
                blocked[fund] = "Kauf läuft"
            elif any(p["symbol"] == fund for p in positions) or self.store.owner(fund) not in (None, self.config.trading_mode):
                blocked[fund] = f"{fund} liegt schon auf dem Konto, aber nicht vom Trend-Bot"
            elif len(self.store.session_entries(fund, day)) >= MAX_ATTEMPTS:
                blocked[fund] = f"{fund}: heute schon {MAX_ATTEMPTS} Kaufversuche"
            elif retry > time.monotonic():
                blocked[fund] = why
        return blocked

    def decide(self, args, own, trading, closed, reconciled, acted):
        account, positions, orders, day = args
        signals = self.store.get("signals") or {}
        pending = {o["symbol"] for o in [*orders, *self.store.unresolved_orders()] if o["side"] == "buy"}
        capital = bot_capital(self.config, self.store, float(account["equity"]))
        actions = leaving(self.store, "exit", ALPACA, orders)
        blocked = {**self.obstacles(positions, own, pending, day), **{index: why for index, (_, why) in actions.items()}}
        rows = plan(ALPACA, fresh(signals, day), {s: float(p["market_value"]) for s, p in own.items()},
                    capital * bot_share(self.config, self.store),
                    free_money(self.store, capital, min(float(account["cash"]), float(account["buying_power"])), positions),
                    blocked, always=not allocation(self.config, self.store)["trend_filter"])
        closed = closed or ("Offene Order-Ergebnisse werden noch abgeglichen" if not reconciled else "Ein Kauf läuft noch" if pending else None)
        resting = {o["symbol"] for o in orders if o.get("type") == "stop"}
        for row in rows:
            if not row["sell"] and (bare := [f for f in row["held"] if f not in resting]):
                row["reason"] += f" · {', '.join(bare)} ohne Stop bei Alpaca, der Bot überwacht den Kurs selbst"
            for fund in row["sell"]:
                actions[row["index"]] = ("SELL", row["reason"])
                if trading and not acted:
                    acted = self.sell(args, fund, DOWN)
            if row["buy"] and (closed or acted):
                actions[row["index"]] = ("WAIT", f"{row['reason']} · {closed or 'kauft gleich'}")
            elif row["buy"]:
                fund = row["buy"][0]
                status = self.executor.execute(fund, "BUY", day, account, positions, orders, amount=row["amount"])
                acted = self.executor.changed
                if self.executor.unfit:
                    self.unfit[fund] = (time.monotonic() + 600, f"{fund}: {status}")  # The next fund gets its turn.
                actions[row["index"]] = ("BUY" if acted else "WAIT", f"{row['reason']} · {fund}: {status}")
                if acted:
                    self.store.event("decision", {"symbol": fund, "action": "BUY", "reason": actions[row["index"]][1]})
        self.store.set("trend_rows", table(rows, signals, actions))
        self.store.set("monitor_symbols", [f for funds in ALPACA.values() for f in funds if f in own or f == funds[0]])
        self.store.set("engine", {"status": "running", "message": f"{len(own)} Fonds im Depot", "at": utcnow()})
        return acted
