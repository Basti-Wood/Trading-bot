"""Scalper: one simple Alpaca day-trading bot for many short trades a day.

For each stock of SCALP_SYMBOLS one small model (logistic regression on nine one-minute features)
estimates the probability that, from the last closed one-minute bar, the price reaches the
take-profit before the stop within SCALP_HOLD_MINUTES. Take-profit = the larger of
SCALP_MIN_PROFIT_USD per share and SCALP_ATR_MULTIPLE one-minute ATRs; stop = take-profit ×
SCALP_STOP_RATIO. A buy goes out as a bracket order (take-profit and stop held by Alpaca); the bot
closes anything still open after the hold time and every position 10 minutes before the close.

Every morning each stock is trained on about 15 recent sessions and judged on the last 5, which
the model did not see, by simulating exactly these trades with SCALP_COST_USD per share for spread
and slippage. Only stocks whose simulated trades made money after costs may buy that day.
Long only: a predicted fall means "no trade", never a short sale.
"""
import threading
import time

import numpy as np
import pandas as pd
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

from . import streak
from .bar_cache import BarCache
from .broker import Alpaca
from .execution import Executor
from .store import utcnow

NY = "America/New_York"
OPEN_MINUTE = 9 * 60 + 30

def regular(frame):
    """Regular-session bars only (09:30 to 16:00 New York time)."""
    if frame is None or frame.empty:
        return frame
    local = frame.index.tz_convert(NY)
    minutes = local.hour * 60 + local.minute
    return frame[(minutes >= OPEN_MINUTE) & (minutes < 16 * 60)]


FEATURES = ["r1", "r3", "r5", "r15", "vwap_gap", "ema_gap", "range_pos", "vol_ratio", "minute"]
ENTRY_START, ENTRY_END = 15, 360      # minutes after the open: 09:45 to 15:30 New York time
FLAT_MINUTES = 10                     # every position is closed this long before the close
TRAIN_DAYS = 30                       # calendar days of one-minute bars (about 20 sessions)
MIN_SESSIONS, VALIDATION_SESSIONS = 10, 5
MIN_VALIDATION_TRADES = 20


def features(bars):
    """FEATURES plus close and one-minute ATR for every regular-session bar; each session starts fresh."""
    bars = regular(bars)
    parts = []
    for _, day in bars.groupby(bars.index.tz_convert(NY).date):
        close = day.close
        typical = (day.high + day.low + day.close) / 3
        volume = day.volume.cumsum().replace(0, np.nan)
        vwap = ((typical * day.volume).cumsum() / volume).fillna(typical)
        high15, low15 = day.high.rolling(15, min_periods=1).max(), day.low.rolling(15, min_periods=1).min()
        previous = close.shift().fillna(day.open)
        true_range = pd.concat([day.high - day.low, (day.high - previous).abs(), (day.low - previous).abs()], axis=1).max(axis=1)
        local = day.index.tz_convert(NY)
        parts.append(pd.DataFrame({
            "r1": close.pct_change(1), "r3": close.pct_change(3), "r5": close.pct_change(5), "r15": close.pct_change(15),
            "vwap_gap": close / vwap - 1,
            "ema_gap": close.ewm(span=9, adjust=False).mean() / close.ewm(span=21, adjust=False).mean() - 1,
            "range_pos": ((close - low15) / (high15 - low15).replace(0, np.nan)).fillna(.5),
            "vol_ratio": day.volume / day.volume.rolling(30, min_periods=5).mean(),
            "minute": (local.hour * 60 + local.minute + 1 - OPEN_MINUTE) / 390,
            "close": close, "high": day.high, "low": day.low,
            "atr": true_range.rolling(14, min_periods=5).mean(),
            "session": str(local[0].date())}, index=day.index))
    if not parts:
        return pd.DataFrame(columns=[*FEATURES, "close", "high", "low", "atr", "session"])
    return pd.concat(parts).replace([np.inf, -np.inf], np.nan)


def levels(config, close, atr):
    """(take-profit distance, stop distance) in dollars per share."""
    target = max(config.scalp_min_profit, config.scalp_atr_mult * (atr if atr == atr else 0.))
    return target, target * config.scalp_stop_ratio


def outcomes(config, frame):
    """Per bar: did the take-profit come first (label), and the trade's result per share after costs.

    Bars are walked in order; a bar touching both levels counts as a loss (the conservative choice).
    Without either level the trade closes at the last bar of the hold time or of the session.
    """
    won = np.zeros(len(frame), dtype=bool)
    result = np.full(len(frame), np.nan)
    for _, day in frame.groupby("session", sort=False):
        start = frame.index.get_indexer(day.index)
        close, high, low, atr = day.close.to_numpy(), day.high.to_numpy(), day.low.to_numpy(), day.atr.to_numpy()
        for i in range(len(day) - 1):
            target, stop = levels(config, close[i], atr[i])
            end = min(len(day) - 1, i + config.scalp_horizon)
            value = close[end] - close[i]
            for j in range(i + 1, end + 1):
                if low[j] <= close[i] - stop:
                    value = -stop
                    break
                if high[j] >= close[i] + target:
                    value, won[start[i]] = target, True
                    break
            result[start[i]] = value - config.scalp_cost
    return won, result


def simulate(config, frame, probability):
    """Trades the live rules would take: inside the entry window, one at a time per stock."""
    minutes = (frame.minute * 390).round().astype(int).to_numpy()
    results, busy_until = [], -1
    for i, (p, value) in enumerate(zip(probability, frame.result.to_numpy())):
        if i <= busy_until or not ENTRY_START <= minutes[i] <= ENTRY_END or p < config.scalp_min_probability or value != value:
            continue
        results.append(value)
        busy_until = i + config.scalp_horizon
    trades = len(results)
    return {"trades": trades, "win_rate": round(float(np.mean([r > 0 for r in results])), 3) if trades else None,
            "avg_cents": round(float(np.mean(results)) * 100, 2) if trades else None,
            "total_cents": round(float(np.sum(results)) * 100, 1)}


def fit(rows):
    model = make_pipeline(StandardScaler(), LogisticRegression(max_iter=500, C=.5))
    model.fit(rows[FEATURES], rows.won)
    return model


def train(config, bars):
    """Model for one stock plus its validation on the last sessions; refit on everything if tradable."""
    frame = features(bars)
    sessions = list(dict.fromkeys(frame.session))
    if len(sessions) < MIN_SESSIONS:
        raise ValueError(f"only {len(sessions)} sessions of one-minute bars; at least {MIN_SESSIONS} needed")
    frame["won"], frame["result"] = outcomes(config, frame)
    rows = frame.dropna(subset=[*FEATURES, "result"])
    split = sessions[-VALIDATION_SESSIONS]
    learn, check = rows[rows.session < split], rows[rows.session >= split]
    if learn.won.nunique() < 2:
        raise ValueError("the take-profit was never (or always) reached first in the training sessions")
    validation = simulate(config, check, fit(learn).predict_proba(check[FEATURES])[:, 1])
    tradable = validation["trades"] >= MIN_VALIDATION_TRADES and validation["avg_cents"] > 0
    reason = (f"{validation['trades']} Test-Trades, Ø {validation['avg_cents']:+.2f} Cent pro Aktie nach Kosten"
              if validation["trades"] else "keine Test-Trades über der Mindest-Wahrscheinlichkeit")
    if not tradable:
        reason += (f" – mindestens {MIN_VALIDATION_TRADES} Trades nötig" if validation["trades"] < MIN_VALIDATION_TRADES
                   else " – kein Gewinn nach Kosten")
    return {"model": fit(rows), "tradable": tradable, "validation": validation,
            "reason": reason, "sessions": len(sessions), "trained_through": sessions[-1]}


class ScalpEngine:
    """Same interface as Engine for PortfolioEngine: cycle(snapshot, phase, allow_action) -> acted."""

    def __init__(self, config, store, broker=None):
        self.config, self.store = config, store
        self.broker = broker or Alpaca(config)
        self.executor = Executor(config, store, self.broker)
        self.stop = threading.Event()
        self.trainer = None            # PortfolioEngine's training slot is for model processes; none here
        self.models, self.model_day = {}, None
        self.latest = {}               # symbol -> probability and levels from the last closed bar
        self.cache = BarCache()
        self.train_thread = self.data_thread = None
        self.last_data = self.last_training = 0.
        self.store.set("entries_enabled", False)

    def training_tick(self, allow_start=True):
        return None

    def shutdown(self):
        self.stop.set()

    # Background work -------------------------------------------------------------------------

    def train_tick(self, day):
        if self.model_day == day or self.train_thread and self.train_thread.is_alive():
            return
        if time.time() - self.last_training < 600:
            return  # In memory on purpose: after a restart the models are gone and must be trained at once.
        self.last_training = time.time()

        def work():
            now = pd.Timestamp.now(tz="UTC")
            opening = pd.Timestamp(f"{day} 09:30", tz=NY).tz_convert("UTC")
            models, summary, loaded = {}, {}, 0
            self.store.set("training", {"status": "running", "message": "Scalper lernt aus den letzten Sitzungen", "at": utcnow()})
            for symbol in self.config.scalp_symbols:
                if self.stop.is_set():
                    return
                try:
                    # One symbol per request: 30 days of one-minute bars incl. extended hours are ~20,000 bars.
                    bars = self.broker.multi_bars([symbol], "1Min", now - pd.Timedelta(days=TRAIN_DAYS), end=min(now, opening)).get(symbol)
                    if bars is None:
                        raise ValueError("no one-minute bars")
                    loaded += 1
                    result = train(self.config, bars[bars.index < opening])
                    # Unvalidated models trade only on a paper account with SCALP_PAPER_TRADE_UNVALIDATED=true.
                    research = self.config.scalp_trade_unvalidated and self.config.paper
                    models[symbol] = result["model"] if result["tradable"] or research else None
                    summary[symbol] = {k: result[k] for k in ("tradable", "validation", "reason", "sessions", "trained_through")}
                except Exception as exc:
                    summary[symbol] = {"tradable": False, "reason": str(exc)[:200]}
            self.store.set("scalp_models", {"day": day, "symbols": summary, "at": utcnow()})
            if not loaded:
                # No data at all (e.g. Alpaca unreachable): try again in 10 minutes instead of idling all day.
                self.store.set("training", {"status": "failed", "at": utcnow(), "message": "Keine Minutenkerzen erhalten; "
                               "neuer Versuch in 10 Minuten. " + next(iter(summary.values()), {}).get("reason", "")})
                return
            self.models, self.model_day = models, day
            tradable = sum(bool(s.get("tradable")) for s in summary.values())
            self.store.set("training", {"status": "complete", "at": utcnow(),
                                        "message": f"{tradable} von {len(summary)} Aktien im Test profitabel nach Kosten"})
        self.train_thread = threading.Thread(target=work, name="scalper-training", daemon=True)
        self.train_thread.start()

    def data_tick(self, now, day):
        """Probability for every tradable stock from today's last closed one-minute bar (every 30 s)."""
        if self.data_thread and self.data_thread.is_alive() or time.time() - self.last_data < 30:
            return
        symbols = [s for s, m in self.models.items() if m is not None]
        if not symbols:
            return
        self.last_data = time.time()
        opening = pd.Timestamp(f"{day} 09:30", tz=NY).tz_convert("UTC")

        def work():
            try:
                frames = self.cache.get(self.broker.multi_bars, symbols, "1Min", opening, now, day)
            except Exception as exc:
                self.store.event("error", {"message": "Scalper-Kursdaten: " + str(exc)[:200]})
                return
            latest = {}
            for symbol in symbols:
                bars = frames.get(symbol)
                if bars is None:
                    continue
                bars = bars[bars.index + pd.Timedelta(minutes=1) <= now]  # closed bars only
                rows = features(bars).dropna(subset=FEATURES)
                if rows.empty:
                    continue
                row = rows.iloc[-1:]
                target, stop = levels(self.config, float(row.close.iloc[0]), float(row.atr.iloc[0]))
                latest[symbol] = {"probability": float(self.models[symbol].predict_proba(row[FEATURES])[0, 1]),
                                  "bar_at": row.index[-1].isoformat(), "close": float(row.close.iloc[0]),
                                  "target": target, "stop": stop}
            self.latest = latest
        self.data_thread = threading.Thread(target=work, name="scalper-data", daemon=True)
        self.data_thread.start()

    # One cycle on the shared account snapshot ------------------------------------------------

    def cycle(self, snapshot=None, phase="all", allow_action=True):
        if snapshot is None:
            account, clock = self.broker.account(), self.broker.clock()
            positions, orders = self.broker.positions(), self.broker.open_orders()
            reconciled = self.executor.reconcile()
        else:
            account, clock, positions, orders, reconciled = snapshot
        now = pd.Timestamp(clock["timestamp"])
        local = now.tz_convert(NY)
        day = local.date().isoformat()
        acted = not allow_action
        equity = float(account["equity"])
        prior = float(account.get("last_equity") or equity)
        loss_breach = prior > 0 and equity <= prior * (1 - self.config.daily_loss)
        if loss_breach:
            # Same account-wide halt as the other bots: no new buys today; switching back on is manual.
            self.store.set("loss_halt_day", day)
            self.store.set("entries_enabled", False)
        loss_breach = loss_breach or self.store.get("loss_halt_day") == day
        close = pd.Timestamp(clock["next_close"]) if clock.get("next_close") else None
        remaining = (close - now).total_seconds() / 60 if clock["is_open"] and close is not None else 0
        minutes = local.hour * 60 + local.minute - OPEN_MINUTE
        if phase in ("all", "risk"):
            acted = self.risk(account, positions, orders, day, now, clock["is_open"], remaining, loss_breach, acted)
        if phase in ("all", "decisions"):
            self.train_tick(day)
            if clock["is_open"]:
                self.data_tick(now, day)
            acted = self.decide(account, positions, orders, day, now, clock["is_open"], remaining, minutes,
                                reconciled, loss_breach, acted)
        return acted

    def risk(self, account, positions, orders, day, now, is_open, remaining, loss_breach, acted):
        for order in orders:
            # A scalp entry that has not filled within a minute is stale; brackets' exit legs stay.
            if acted or order.get("side") != "buy" or order.get("status") == "pending_cancel" or not self.store.owns_order(order):
                continue
            submitted = order.get("submitted_at") or order.get("created_at")
            if (not self.store.get("entries_enabled", False) or loss_breach or not submitted
                    or (now - pd.Timestamp(submitted)).total_seconds() > 60):
                self.broker.cancel(order["id"])
                acted = True
        held = {p["symbol"]: p for p in positions if float(p["qty"]) > 0}
        pending = {o["symbol"] for o in [*orders, *self.store.unresolved_orders()]}
        for symbol in self.store.owned_symbols():
            position = held.get(symbol)
            if position is None:
                if symbol in pending:
                    continue
                observed = self.store.get(f"flat_observed:{symbol}")
                if observed is None:
                    self.store.set(f"flat_observed:{symbol}", time.time())
                elif time.time() - observed >= 15:
                    streak.closed(self.store, symbol)
                    for key in ("owned", "flat_observed", "scalp_position", "unbracketed"):
                        self.store.set(f"{key}:{symbol}", False if key == "owned" else None)
                    self.store.set(f"flat_since:{symbol}", time.time())
                continue
            self.store.set(f"flat_observed:{symbol}", None)
            streak.remember(self.store, position)
            record = self.store.get(f"scalp_position:{symbol}") or {}
            pnl = float(position.get("unrealized_plpc") or 0)
            guard = self.store.get(f"unbracketed:{symbol}")
            started = record.get("started_at")
            held_minutes = (now - pd.Timestamp(started)).total_seconds() / 60 if started else None
            reason = ("Tagesverlust-Grenze des Kontos erreicht" if loss_breach else
                      f"Vor Börsenschluss glattstellen ({FLAT_MINUTES} Minuten)" if remaining <= FLAT_MINUTES else
                      "Haltedauer unbekannt; Position wird geschlossen" if held_minutes is None else
                      f"Haltezeit von {self.config.scalp_horizon} Minuten abgelaufen" if held_minutes >= self.config.scalp_horizon + 1 else
                      "Stop erreicht (Bruchstücke, vom Bot überwacht)" if guard and pnl <= -guard["stop"] else
                      "Gewinnziel erreicht (Bruchstücke, vom Bot überwacht)" if guard and pnl >= guard["target"] else None)
            if reason and is_open and not acted:
                status = self.executor.execute(symbol, "SELL", day, account, positions, orders, force_exit=True)
                self.store.event("decision", {"symbol": symbol, "action": "SELL", "reason": f"{reason}; {status}", "risk_exit": True})
                acted = bool(self.executor.changed)
        return acted

    def decide(self, account, positions, orders, day, now, is_open, remaining, minutes, reconciled, loss_breach, acted):
        held = {p["symbol"] for p in positions if float(p["qty"]) > 0}
        own = [s for s in self.store.owned_symbols() if s in held]
        rows = []
        candidates = sorted(self.latest.items(), key=lambda item: -item[1]["probability"])
        summary = (self.store.get("scalp_models") or {}).get("symbols", {})
        for symbol in self.config.scalp_symbols:
            info = self.latest.get(symbol)
            rows.append({"symbol": symbol, "probability": info and round(info["probability"], 3),
                         "target": info and round(info["target"], 2), "stop": info and round(info["stop"], 2),
                         "close": info and info["close"], "bar_at": info and info["bar_at"],
                         "model": summary.get(symbol), "held": symbol in own,
                         "entries_today": len(self.store.session_entries(symbol, day))})
        decisions = {}
        for symbol, info in candidates:
            if info["probability"] < self.config.scalp_min_probability:
                decisions[symbol] = ("WAIT", f"Wahrscheinlichkeit {info['probability']:.0%} unter {self.config.scalp_min_probability:.0%}")
                continue
            age = (now - pd.Timestamp(info["bar_at"])).total_seconds()
            reason = ("Einstiege sind pausiert" if not self.store.get("entries_enabled", False) else
                      "Börse geschlossen" if not is_open else
                      "Tagesverlust-Grenze erreicht" if loss_breach else
                      "Offene Order-Ergebnisse werden noch abgeglichen" if not reconciled else
                      "Nur von 09:45 bis 15:30 New Yorker Zeit" if not (ENTRY_START <= minutes <= ENTRY_END and remaining > FLAT_MINUTES + 5) else
                      "Kerze zu alt" if not 60 <= age <= 120 else
                      "Position läuft schon" if symbol in held else
                      f"Höchstens {self.config.scalp_max_positions} Positionen gleichzeitig" if len(own) >= self.config.scalp_max_positions else
                      f"Höchstens {self.config.scalp_max_entries} Käufe pro Aktie und Tag" if len(self.store.session_entries(symbol, day)) >= self.config.scalp_max_entries else
                      "Kurze Pause nach dem letzten Trade" if time.time() - (self.store.get(f"flat_since:{symbol}") or 0) < 120 else
                      "Ein anderer Kauf wurde gerade gesendet" if acted else None)
            if reason:
                decisions[symbol] = ("WAIT", reason)
                continue
            try:
                bid, ask = self.broker.quote(symbol)
            except Exception as exc:
                decisions[symbol] = ("WAIT", f"Kein aktueller Kurs: {str(exc)[:80]}")
                continue
            if not (0 < bid <= ask) or ask - bid > info["target"] / 2:
                decisions[symbol] = ("WAIT", f"Spanne Geld/Brief {ask - bid:.2f} $ zu groß für {info['target']:.2f} $ Ziel")
                continue
            # The take-profit is measured from the price actually paid (the ask), never from the last trade.
            status = self.executor.execute(symbol, "BUY", day, account, positions, orders,
                                           stop_fraction=info["stop"] / ask, target_fraction=info["target"] / ask)
            if self.executor.changed:
                self.store.set(f"scalp_position:{symbol}", {"started_at": now.isoformat(), "probability": info["probability"],
                                                            "target": info["target"], "stop": info["stop"]})
                acted = True
                own.append(symbol)
            decisions[symbol] = ("BUY" if self.executor.changed else "WAIT",
                                 f"{info['probability']:.0%} für +{info['target']:.2f} $ vor −{info['stop']:.2f} $; {status}")
            self.store.event("decision", {"symbol": symbol, "action": decisions[symbol][0], "reason": decisions[symbol][1]})
        for row in rows:
            action, reason = decisions.get(row["symbol"], ("WAIT", (row["model"] or {}).get("reason") or "Wartet auf das Morgen-Training"))
            row.update(action="HOLD" if row["held"] else action, reason=reason)
        self.store.set("scalp_rows", rows)
        self.store.set("monitor_symbols", list(self.config.scalp_symbols))
        self.store.set("engine", {"status": "running", "message": f"Scalper: {len(own)} offene Positionen, "
                                  f"{sum(1 for m in self.models.values() if m is not None)} Aktien handelbar", "at": utcnow()})
        return acted
