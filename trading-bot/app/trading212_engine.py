"""Trading 212: Trend-Bot, daily predictions and strategy-file loop on non-US listings, sharing one account snapshot."""
from dataclasses import replace
import hashlib
import json
import math
import threading
import time

import pandas as pd

from . import forecast as forecasting, loop, regime, sizing, streak, trend
from .allocation import TRADING212_BOTS, allocation, bot_share, free_money
from .broker import BrokerError
from .decisions import not_ours
from .execution import FAILED, TERMINAL
from .store import Store, StrategyStore, utcnow
from .trading212 import Trading212, currency, market_data, mappings, number, resolve_mappings


# Entries run during the whole regular session: from ENTRY_DELAY after the open until CLOSE_BUFFER
# before the close. A buy that has not filled after BUY_TIMEOUT is canceled and may be tried again.
ENTRY_DELAY = pd.Timedelta(minutes=5)
CLOSE_BUFFER = pd.Timedelta(minutes=30)
BUY_TIMEOUT = pd.Timedelta(minutes=15)
HALTED = "Account drawdown limit reached"
MAX_ORDER = .95  # of the free money for one order: Trading 212 refuses more (its staff, community thread 6794)


def entry_window(session, now):
    opening, close = session["opening"], session["close"]
    return bool(session["open"] and opening is not None and close is not None
                and now - opening >= ENTRY_DELAY and close - now >= CLOSE_BUFFER)


def context(config, strategy="loop"):
    directory = config.data_dir / "trading212" / ("paper" if config.trading212_paper else "live")
    cfg = replace(config, data_dir=directory, trading_mode=strategy, coordinated=True, history_days=loop.HISTORY_DAYS,
                  broker_name="trading212", feed="trading212-" + config.trading212_data_source)
    return cfg, StrategyStore(Store(directory), strategy)


def source_signature(config, spec):
    return hashlib.sha256(json.dumps({"source": config.trading212_data_source, "listing": spec}, sort_keys=True).encode()).hexdigest()


class Trading212Engine:
    def __init__(self, config, root, broker=None, data=None):
        self.config, self.root = config, root
        self.cfg, self.store = context(config)
        self.daily_cfg, self.daily = context(config, "daily")
        self.trend = context(config, "trend")[1]
        self.books = {"trend": self.trend, "loop": self.store, "daily": self.daily}
        self.source = StrategyStore(root, "loop")
        self.broker, self.data = broker or Trading212(config), data or market_data(config)
        self.stop = threading.Event()
        self.thread = self.signals_thread = self.loop_thread = self.trend_thread = None
        self.next_trend = 0.
        self.last_loop_inputs = None
        self.last_signals = 0
        self.last_metadata = 0
        self.turn = 0
        self.unfit = {}  # Trend-Bot fund -> (retry at, why it cannot be bought)
        for book in self.books.values():
            book.set("entries_enabled", False)

    def start(self):
        self.thread = threading.Thread(target=self.run, name="trading212-loop", daemon=True)
        self.thread.start()

    def shutdown(self):
        self.stop.set()
        if self.thread:
            self.thread.join(timeout=3)

    def scope(self, account):
        scope = hashlib.sha256((self.broker.base + account["id"]).encode()).hexdigest()
        previous = self.store.get("account_scope")
        if previous and previous != scope:
            raise BrokerError("Trading 212 account changed; use a separate DATA_DIR")
        self.store.set("account_scope", scope)

    def send(self, symbol, side, qty, kind, intent, *, price=None, version=None, strategy="loop"):
        book = self.books[strategy]
        generation = book.get(f"position_generation:{symbol}", "legacy") if side == "sell" else "entry"
        suffix = "" if strategy == "loop" else f":{strategy}"
        cid = "t212-" + hashlib.sha256(f"{symbol}:{side}:{kind}:{intent}:{generation}{suffix}".encode()).hexdigest()[:32]
        record = {"broker": "trading212", "symbol": symbol, "side": side, "qty": qty,
                  "strategy": strategy,
                  "type": kind, "status": "pending_submission", "filled_qty": 0, "created_at": utcnow(),
                  "position_generation": cid if side == "buy" else generation,
                  "mode": "paper" if self.config.trading212_paper else "live", "version": version,
                  "limit_price": price if kind == "limit" else None, "stop_price": price if kind == "stop" else None}
        record["currency"] = self.broker.instrument(symbol)["currencyCode"]
        if not book.reserve_order(cid, record):
            return False
        if side == "buy":
            book.set(f"owned:{symbol}", True)
            book.set(f"loop_owner:{symbol}", version)
            book.set(f"position_generation:{symbol}", cid)
            book.set(f"exit_reason:{symbol}", None)
        try:
            remote = self.broker.submit(symbol, side, qty, kind=kind, price=price)
            record.update(status=remote["status"], broker_id=remote["id"], filled_qty=remote["filled_qty"])
        except (BrokerError, KeyError, TypeError, ValueError) as exc:
            record["status"] = "rejected" if isinstance(exc, BrokerError) and exc.status in {400, 401, 403, 404, 422, 429} else "unknown"
            record["error"] = str(exc)[:240]
            if record["status"] == "rejected" and side == "buy":
                book.set(f"owned:{symbol}", False)
            book.event("error", {"symbol": symbol, "message": f"Trading 212 {kind} order {record['status']}; inspect broker before retrying"})
        self.store.update_order(cid, record)
        return True

    def reconcile(self, orders):
        by_id = {o["id"]: o for o in orders}
        complete, fetched = True, False
        for local in self.store.unresolved_orders():
            oid = local.get("broker_id")
            if not oid:
                complete = False  # No client order IDs: matching by quantity/time would be unsafe.
                continue
            try:
                remote = by_id.get(oid)
                if remote is None:
                    if fetched:
                        complete = False
                        continue
                    remote, fetched = self.broker.order(oid, local["symbol"]), True
                if remote["symbol"] != local["symbol"] or remote["side"] != local["side"]:
                    raise BrokerError("Trading 212 order reconciliation mismatch")
                self.store.update_order(local["client_id"], {**local, "status": remote["status"],
                                        "filled_qty": remote["filled_qty"]})
            except BrokerError:
                complete = False
        return complete

    def owned_quantity(self, symbol, strategy="loop"):
        # Count confirmed fills, not the entire account holding. Manual additions stay external.
        with self.store.db() as db:
            rows = db.execute("SELECT body FROM orders WHERE json_extract(body,'$.symbol')=?", (symbol,)).fetchall()
        generation = self.books[strategy].get(f"position_generation:{symbol}", "legacy")
        records = [json.loads(row[0]) for row in rows]
        total = sum(number(r.get("filled_qty", 0)) * (1 if r["side"] == "buy" else -1)
                    for r in records if r.get("strategy", "loop") == strategy
                    and r.get("position_generation", "legacy") == generation)
        return max(0., total)

    def close(self, position, orders, reason, now, strategy="loop"):
        book = self.books[strategy]
        symbol = position["symbol"]
        owned = self.owned_quantity(symbol, strategy)
        # Persist before cancellation so a forecast change cannot abandon an exit
        # after removing the broker-held stop.
        book.set(f"exit_reason:{symbol}", reason)
        own_orders = {r.get("broker_id") for r in self.store.unresolved_orders()
                      if r["symbol"] == symbol and r.get("strategy", "loop") == strategy}
        outstanding = [o for o in orders if o["symbol"] == symbol]
        if outstanding:
            for order in outstanding:
                if order["id"] in own_orders and order["type"] != "market" and order["status"] != "pending_cancel":
                    self.broker.cancel(order["id"])
                    return True
            return False  # Wait for the running sale or the confirmed cancellation; never cancel a user's order.
        qty = min(position["qty"], position["available_qty"], owned)
        if qty <= 0:
            return False
        book.set(f"exit_reason:{symbol}", reason)
        # One intent per currently observed owned quantity. Unknown outcomes never resubmit. A sale that was refused or
        # canceled is tried again: three times at once, then every quarter of an hour.
        failed = sum(1 for o in self.store.orders(1000, symbol) if o.get("type") == "market" and o["status"] in FAILED
                     and o.get("strategy", "loop") == strategy
                     and o.get("position_generation", "legacy") == book.get(f"position_generation:{symbol}", "legacy"))
        again = f":{failed if failed < 3 else now.floor('15min').isoformat()}" if failed else ""
        return self.send(symbol, "sell", qty, "market", f"exit:{book.get(f'loop_owner:{symbol}')}:{owned}{again}", strategy=strategy)

    def protect(self, position, orders, stop_fraction, strategy="loop"):
        book = self.books[strategy]
        symbol = position["symbol"]
        qty = min(position["qty"], self.owned_quantity(symbol, strategy))
        if qty <= 0 or position["avg_entry_price"] <= 0:
            return False, False
        price = position["avg_entry_price"] * (1 - stop_fraction)
        price = trend.on_step(price, math.ceil) if strategy == "trend" else math.ceil(price * 100) / 100
        own_ids = {r.get("broker_id") for r in self.store.unresolved_orders()
                   if r["symbol"] == symbol and r.get("strategy", "loop") == strategy}
        own_stops = [o for o in orders if o["id"] in own_ids and o["symbol"] == symbol and o["type"] == "stop"]
        if any(o["status"] != "pending_cancel" and abs(o["qty"] - o["filled_qty"] - qty) < 1e-8
               and number(o.get("stop_price")) >= price for o in own_stops):
            return True, False
        if own_stops:
            stop = next((o for o in own_stops if o["status"] != "pending_cancel"), None)
            if stop:
                self.broker.cancel(stop["id"])
                return False, True
            return False, False
        if position["available_qty"] + 1e-8 < qty:
            return False, False
        # A failed/ambiguous protection attempt cannot repeat the same POST.
        # A confirmed canceled/filled predecessor permits a *new* protection intent. Unknown
        # outcomes stay unresolved and never get this retry path.
        previous = sum(1 for o in self.store.orders(1000, symbol) if o.get("type") == "stop"
                       and o.get("strategy", "loop") == strategy and o["status"] in TERMINAL
                       and o.get("position_generation", "legacy") == book.get(f"position_generation:{symbol}", "legacy"))
        attempted = self.send(symbol, "sell", qty, "stop", f"protect:{book.get(f'loop_owner:{symbol}')}:{qty}:{price}:{previous}",
                              price=price, strategy=strategy)
        return False, attempted

    def candles(self, ticker, spec, now):
        """Completed daily candles of one listing, stamped with the exchange session they are for; plus that check."""
        frame = self.data.bars(self.broker.instrument(ticker), spec, now).copy(deep=True)
        session = self.broker.session_for(ticker, now)
        zone = frame.attrs["market_timezone"]
        prior, opening = session["prior_close"], session["opening"]
        if prior is not None and (opening is None or opening <= prior):
            opening = session.get("next_open")
        valid = (prior is not None and prior.tz_convert(zone).date() == frame.index[-1].tz_convert(zone).date()
                 and opening is not None and opening > prior and (now - frame.index[-1]).total_seconds() < 8 * 86400)
        frame.attrs["target_session"] = str(opening.tz_convert(zone).date()) if valid else None
        frame.attrs["source_signature"] = source_signature(self.config, spec)
        frame.attrs["input_complete_at"] = prior.isoformat() if prior is not None else None
        return frame, session

    def trend_funds(self, instruments):
        """The Trend-Bot's funds as this account lists them: ({index: [tickers]}, {ticker: spec}, {index: problem})."""
        funds, specs, missing = {}, {}, {}
        for index, wanted in trend.XETRA.items():
            found = resolve_mappings(wanted, instruments)
            listed = [found["aliases"].get(ticker, ticker) for ticker in wanted]
            funds[index] = [ticker for ticker in listed if ticker in found["specs"]]
            specs.update(found["specs"])
            if not funds[index]:
                missing[index] = f"Keiner der Fonds {', '.join(s['symbol'] for s in wanted.values())} ist auf diesem Konto handelbar"
        return funds, specs, missing

    def trend_tick(self, now, funds, specs, missing):
        """Signal per index from the first available fund's candles, every 15 minutes (every minute after an error)."""
        if self.trend_thread and self.trend_thread.is_alive() or time.monotonic() < self.next_trend:
            return

        def work():
            signals = {index: trend.load(names[0], lambda t: self.candles(t, specs[t], now)[0]) if names
                       else {"up": None, "error": missing[index]} for index, names in funds.items()}
            self.trend.set("signals", signals)
            self.next_trend = time.monotonic() + (60 if any(s.get("error") for s in signals.values()) else 900)
        self.trend_thread = threading.Thread(target=work, name="trading212-trend", daemon=True)
        self.trend_thread.start()

    def signals_tick(self, now, specs):
        forced = self.store.get("retest_requested", False)
        retry_seconds = 60 if self.store.get("data_errors") else 1800
        if (self.signals_thread and self.signals_thread.is_alive()
                or not forced and self.last_signals and time.monotonic() - self.last_signals < retry_seconds):
            return
        self.store.set("retest_requested", False)
        self.last_signals = time.monotonic()
        records = loop.active_versions(self.store)
        mapping_errors = self.store.get("mapping_resolution", {}).get("errors", {})
        total = len(specs) + len(mapping_errors)
        self.store.set("data_status", {"status": "loading", "loaded": 0, "total": total, "at": utcnow()})

        def work():
            frames, sessions = {}, {}
            errors = {s: e for s, e in self.store.get("data_errors", {}).items() if s in specs}
            errors.update(mapping_errors)
            for ticker, spec in specs.items():
                if self.stop.is_set():
                    return
                try:
                    self.store.set("data_status", {"status": "loading", "symbol": ticker,
                        "loaded": len(frames), "total": total, "at": utcnow()})
                    frame, session = self.candles(ticker, spec, now)
                    sessions[ticker] = {"open": session["open"],
                        "bar_day": str(frame.index[-1].tz_convert(frame.attrs["market_timezone"]).date()),
                        "prior_close": frame.attrs["input_complete_at"], "target_session": frame.attrs["target_session"]}
                    errors.pop(ticker, None)
                    if not frame.attrs["target_session"]:
                        errors[ticker] = "Waiting for the latest completed exchange session's daily candle or dated schedule"
                    frames[ticker] = frame
                except Exception as exc:
                    errors[ticker] = str(exc)[:200]
                    self.daily.set(f"prediction_error:{ticker}", {"message": errors[ticker], "at": utcnow()})
                self.store.set("data_errors", errors)
                self.daily.set("data_errors", errors)
            name = self.config.trading212_benchmark  # Trading 212 may have renamed it since.
            benchmark = frames.get(self.store.get("mapping_resolution", {}).get("aliases", {}).get(name, name))
            for ticker, frame in frames.items():
                try:
                    if benchmark is None:
                        raise ValueError(f"Keine Kerzen des Vergleichsindex {name}")
                    forecasting.refresh(self.daily_cfg, self.daily, ticker, frame, benchmark)
                except Exception as exc:
                    self.daily.set(f"prediction_error:{ticker}", {"message": str(exc)[:200], "at": utcnow()})
            if frames:
                regime.save(self.store, "trading212", regime.posture(self.config, benchmark, frames, name))
            self.store.set("data_status", {"status": "partial" if frames and errors else "error" if errors else "ready",
                "loaded": len(frames), "total": total, "sessions": sessions, "at": utcnow()})
            self.store.set("data_errors", errors)
            self.daily.set("data_errors", errors)
            # A version can backtest many stocks for minutes. It must not occupy the worker
            # that refreshes the forecasts or retries failed market-data requests.
            self.loop_tick(frames, records, forced)
        self.signals_thread = threading.Thread(target=work, name="trading212-daily-data", daemon=True)
        self.signals_thread.start()

    def loop_tick(self, frames, records, forced=False):
        if self.loop_thread and self.loop_thread.is_alive():
            return
        if records and not frames:
            self.store.set("loop_evaluation", {"status": "waiting for daily data", "at": utcnow()})
            return
        inputs = {"versions": {v: r["sha256"] for v, r in records.items()},
                  "frames": {s: [f.index[-1].isoformat(), f.attrs.get("target_session"), f.attrs.get("source_signature")]
                             for s, f in frames.items()}}
        if not forced and inputs == self.last_loop_inputs:
            return
        self.last_loop_inputs = inputs
        self.store.set("loop_evaluation", {"status": "running" if records else "idle", "at": utcnow()})
        if not records:
            return

        def work():
            failures = {}
            for version, record in records.items():
                if self.stop.is_set():
                    return
                self.store.set("loop_evaluation", {"status": "running", "version": version, "at": utcnow()})
                symbols = list(frames) if record["symbol"] == loop.LIST else [record["symbol"]]
                usable = {s: frames[s] for s in symbols if s in frames}
                try:
                    if usable:
                        if record.get("timeframe", loop.DAILY) != loop.DAILY:
                            raise BrokerError("Trading 212 daily data cannot evaluate an intraday strategy")
                        result = loop.evaluate(self.cfg, record, usable)
                        for symbol, item in result["symbols"].items():
                            item["source_signature"] = frames[symbol].attrs["source_signature"]
                        self.store.set(f"loop_results:{version}", result)
                        self.store.set(f"loop_error:{version}", None)
                except Exception as exc:
                    failures[version] = str(exc)[:200]
                    self.store.set(f"loop_error:{version}", {"message": failures[version], "at": utcnow()})
            self.store.set("loop_evaluation", {"status": "partial" if failures else "complete", "errors": failures, "at": utcnow()})
            if failures:
                self.last_loop_inputs = None  # A later poll may retry a failed evaluation.
        self.loop_thread = threading.Thread(target=work, name="trading212-stock-tests", daemon=True)
        self.loop_thread.start()

    def capital(self, account):
        """What all books together may use of this account."""
        capital = account["equity"] * self.config.trading212_capital_fraction
        return min(capital, self.config.trading212_capital_cap) if self.config.trading212_capital_cap else capital

    def free_money(self, account, positions):
        """For one purchase. Shares that the user added to a bot's position by hand are not the bots'."""
        own = [{**p, "market_value": p["market_value"] * min(1., self.owned_quantity(p["symbol"], owner) / p["qty"])}
               for p in positions if p["qty"] > 0 and (owner := self.store.owner(p["symbol"])) in self.books]
        return free_money(self.store, self.capital(account), account["cash"] * MAX_ORDER, own)

    def share(self, strategy):
        """One book's part of it, from the same dashboard weights as on Alpaca (without the scalper)."""
        return bot_share(self.config, self.root, strategy, among=TRADING212_BOTS)

    def stop_fraction(self, mode, rules):
        if mode == "loop":
            return (rules.get("stop_loss") or self.config.stop_loss * 100) / 100
        return self.config.trend_stop_loss if mode == "trend" else self.config.prediction_stop_loss

    def prediction(self, symbol, now):
        """The Prediction-Bot's choice for one listing. No news source covers these."""
        forecast = self.daily.get(f"prediction:{symbol}")
        if not forecast:
            error = self.daily.get(f"prediction_error:{symbol}") or {}
            return {"signal": "HOLD", "reason": error.get("message") or "Wartet auf die erste Prognose"}
        signal, reason = forecasting.decide(self.config, forecast, now)
        return {**forecast, "signal": signal, "reason": reason}

    def _risk(self, account, positions, orders, reconciled, now, rules):
        """Check every owned position before either book can spend a snapshot."""
        acted, protected = False, True
        # A halt in one strategy does not silently enable or disable the other.
        for mode, book in self.books.items():
            peak = max(account["equity"], book.get("equity_peak") or 0)
            book.set("equity_peak", peak)
            limit = (rules.get("max_drawdown") if mode == "loop" else
                     self.config.trend_max_drawdown * 100 if mode == "trend" else self.config.max_drawdown * 100)
            drawdown = (peak - account["equity"]) / peak * 100 if peak else 0
            if limit and drawdown >= limit:
                book.set("halt", {"at": utcnow(), "drawdown": drawdown, "limit": limit, "peak": peak})
                book.set("entries_enabled", False)
        day = str(now.date())
        reference = self.store.root.get("broker_daily_reference") or {}
        if reference.get("day") != day:
            reference = {"day": day, "equity": account["equity"]}
            self.store.root.set("broker_daily_reference", reference)
        loss = reference["equity"] > 0 and account["equity"] <= reference["equity"] * (1 - self.config.daily_loss)
        if loss:
            self.store.root.set("broker_daily_loss_day", day)
            for mode, book in self.books.items():
                if mode != "trend":  # A bad day only stops the Trend-Bot's purchases; it keeps its funds.
                    book.set("entries_enabled", False)
        loss = loss or self.store.root.get("broker_daily_loss_day") == day
        self.store.root.set("broker_loss_halt", bool(loss))
        pending = {o.get("broker_id"): o for o in self.store.unresolved_orders()}
        for order in orders:
            record = pending.get(order["id"])
            if not record or order["side"] != "buy" or order["status"] == "pending_cancel":
                continue
            mode = record.get("strategy", "loop")
            book = self.books.get(mode)
            if book is None:
                continue
            session = self.broker.session_for(order["symbol"], now)
            created = pd.Timestamp(order["created_at"]) if order.get("created_at") else None
            expired = (not entry_window(session, now) or created is None or created.tzinfo is None
                       or now - created >= BUY_TIMEOUT)
            if not book.get("entries_enabled", False) or book.get("halt") or loss or expired:
                self.broker.cancel(order["id"])
                acted = True
                break
        for position in positions:
            symbol = position["symbol"]
            mode = self.store.owner(symbol)
            book = self.books.get(mode)
            if book is None:
                continue
            if not self.owned_quantity(symbol, mode):
                protected = False
                continue
            streak.remember(book, position)
            session = self.broker.session_for(symbol, now)
            stop = self.stop_fraction(mode, rules)
            stopped = position["current_price"] <= position["avg_entry_price"] * (1 - stop)
            failed = any(o.get("type") == "stop" and o["status"] == "rejected" and o.get("strategy", "loop") == mode
                         and o.get("position_generation", "legacy") == book.get(f"position_generation:{symbol}", "legacy")
                         for o in self.store.orders(1000, symbol))
            reason = book.get(f"exit_reason:{symbol}")
            if failed:
                reason = "Trading 212 nimmt den Stop nicht an; die ungeschützten Aktien werden verkauft"
            elif loss and mode != "trend":
                reason = "Tagesverlustgrenze des Kontos erreicht"
            elif book.get("halt"):
                reason = HALTED
            elif stopped:
                reason = "Stop-Loss erreicht"
            elif mode == "loop" and not loop.owner_version(book, symbol):
                reason = "Trading-Loop-Strategie abgeschaltet; Position wird geschlossen"
            if reason:
                book.set(f"exit_reason:{symbol}", reason)
                if session["open"] and not acted and reconciled:
                    acted = self.close(position, orders, reason, now, mode)
                protected = False
            elif not acted and reconciled:
                safe, changed = self.protect(position, orders, stop, mode)
                acted = acted or changed
                protected = protected and safe
        held = {p["symbol"] for p in positions if p["qty"] > 0}
        pending_symbols = {o["symbol"] for o in self.store.unresolved_orders()}
        for mode, book in self.books.items():
            for symbol in book.owned_symbols():
                if symbol in pending_symbols:
                    continue
                if symbol not in held or self.owned_quantity(symbol, mode) == 0:
                    if symbol not in held and self.owned_quantity(symbol, mode) > 0:
                        observed = book.get(f"flat_observed:{symbol}")
                        if observed is None:
                            book.set(f"flat_observed:{symbol}", time.time())
                            protected = False
                            continue
                        if time.time() - observed < 30:
                            protected = False
                            continue
                    if symbol not in held:
                        closed = streak.closed(book, symbol)
                        why = book.get(f"exit_reason:{symbol}")
                        if mode == "trend" and closed and why not in (trend.DOWN, HALTED):
                            trend.pause(book, book.get("funds", {}).get(symbol), now, symbol, why)
                    book.set(f"owned:{symbol}", False)
                    book.set(f"exit_reason:{symbol}", None)
                    book.set(f"flat_observed:{symbol}", None)
                else:
                    book.set(f"flat_observed:{symbol}", None)
        return acted, protected

    def _trend(self, account, positions, orders, now, funds, specs, *, ready, acted):
        """The Trend-Bot's book: the same plan as on Alpaca, in euro funds on Xetra."""
        book, day = self.trend, now.tz_convert("Europe/Berlin").date().isoformat()
        tickers = [t for names in funds.values() for t in names]
        book.set("funds", {**book.get("funds", {}), **{t: index for index, names in funds.items() for t in names}})
        held = {p["symbol"]: p for p in positions if p["qty"] > 0}
        own = {t: held[t] for t in book.owned_symbols() if t in held and self.owned_quantity(t, "trend")}
        unresolved = [o for o in self.store.unresolved_orders() if o["side"] == "buy"]
        actions = trend.leaving(book, "exit_reason", funds, orders)
        blocked = {**trend.paused(book, funds, day), **{index: why for index, (_, why) in actions.items()}}
        for ticker in (t for t in tickers if t not in own):
            retry, why = self.unfit.get(ticker, (0, None))
            if any(o["symbol"] == ticker for o in unresolved):
                blocked[ticker] = "Kauf läuft"
            elif ticker in held or self.store.owner(ticker) not in (None, "trend"):
                blocked[ticker] = f"{ticker} liegt schon auf dem Konto, aber nicht vom Trend-Bot"
            elif retry > time.monotonic():
                blocked[ticker] = why
        signals = book.get("signals") or {}
        rows = trend.plan(funds, trend.fresh(signals, day), {t: p["market_value"] for t, p in own.items()},
                          self.capital(account) * self.share("trend"), self.free_money(account, positions), blocked,
                          always=not allocation(self.config, self.root)["trend_filter"])
        closed = ("Einstiege sind pausiert" if book.get("halt") or not book.get("entries_enabled", False) else
                  "Tagesverlust-Grenze des Kontos erreicht; heute keine Käufe" if self.store.root.get("broker_loss_halt") else
                  "Offene Order-Ergebnisse und Stop-Loss-Orders werden noch abgeglichen" if not ready else
                  "Ein Kauf läuft noch" if unresolved else None)
        for row in rows:
            try:
                for ticker in row["sell"]:
                    actions[row["index"]] = ("SELL", row["reason"])
                    session = self.broker.session_for(ticker, now)
                    if session["open"] and now - session["opening"] >= ENTRY_DELAY and not acted:
                        # Usually cancels the resting stop first; _risk() then finishes the sale in the next cycles.
                        acted = self.close(own[ticker], orders, trend.DOWN, now, "trend")
                        if acted:
                            book.event("decision", {"symbol": ticker, "action": "SELL", "reason": row["reason"]})
                if row["buy"]:
                    ticker, action, wait = row["buy"][0], "WAIT", closed or ("kauft gleich" if acted else None)
                    if not wait and not entry_window(self.broker.session_for(ticker, now), now):
                        wait = "kauft zur Börsenzeit (Xetra 09:05 bis 17:00)"
                    if not wait:
                        acted, wait = self.buy_fund(ticker, specs[ticker], row["amount"], account, now, day)
                        action = "BUY" if acted else "WAIT"
                        if acted:
                            book.event("decision", {"symbol": ticker, "action": "BUY", "reason": f"{row['reason']} · {wait}"})
                    actions[row["index"]] = (action, f"{row['reason']} · {wait}")
            except (BrokerError, KeyError, TypeError, ValueError) as exc:
                # A failed cancellation may still have reached the broker: no other order in this cycle.
                acted = acted or bool(row["sell"])
                actions[row["index"]] = ("SELL" if row["sell"] else "WAIT", f"{row['reason']} · {str(exc)[:200]}")
        book.set("trend_rows", trend.table(rows, signals, actions))
        book.set("monitor_symbols", [t for t in tickers if t in own or t in {names[0] for names in funds.values() if names}])
        return acted

    def buy_fund(self, ticker, spec, amount, account, now, day):
        """Whole shares for the planned amount; a fund too expensive for it leaves its place to the next one."""
        instrument = self.broker.instrument(ticker)
        self.data.verify({"symbol": spec["symbol"], "mic_code": spec["mic"], "currency": spec["currency"]}, spec, instrument)
        clock = pd.Timestamp.now(tz="UTC")
        price = self.data.quote(instrument, spec, clock)
        rate = price * self.data.execution_fx(instrument["currencyCode"], account["currency"], clock)
        qty = math.floor(amount / (rate * 1.005))
        if instrument.get("maxOpenQuantity") is not None:
            qty = min(qty, math.floor(number(instrument["maxOpenQuantity"], nonnegative=True)))
        if qty < 1:
            why = f"{ticker}: ein Anteil ({rate:.2f} {account['currency']}) kostet mehr als der freie Platz ({amount:.2f})"
            self.unfit[ticker] = (time.monotonic() + 600, why)
            return False, why
        # The free price can lag a few minutes: a little room above it, else the order would often stay unfilled.
        sent = self.send(ticker, "buy", qty, "limit", f"entry:{day}:{now.floor('15min').isoformat()}",
                         price=trend.on_step(price * 1.003, math.ceil), strategy="trend")
        if sent and (record := self.store.orders(1)[0])["status"] == "rejected":
            why = f"{ticker}: von Trading 212 abgelehnt ({record['error']})"
            self.unfit[ticker] = (time.monotonic() + 3600, why)  # Perhaps not offered on this account: the next fund's turn.
            return False, why
        return sent, f"{ticker}: Kauf von {qty} Anteilen gesendet" if sent else f"{ticker}: Kauf in dieser Viertelstunde schon versucht"

    def _decision(self, mode, symbol, choice, specs, account, positions, orders, now, *, ready, acted, rules):
        book = self.books[mode]
        position = next((p for p in positions if p["symbol"] == symbol and p["qty"] > 0), None)
        owned = book.get(f"owned:{symbol}", False)
        action, reason = "WAIT", choice.get("reason", "Wartet auf ein Signal")
        try:
            if position and not owned:
                reason = not_ours(self.store.owner(symbol))
            elif book.get(f"exit_reason:{symbol}") and position and owned:
                action, reason = "SELL", book.get(f"exit_reason:{symbol}")
            elif symbol not in specs:
                reason = book.get("data_errors", {}).get(symbol) or "Für diesen Wert fehlt die Zuordnung in der JSON-Datei"
            else:
                spec = specs[symbol]
                instrument = self.broker.instrument(symbol)
                self.data.verify({"symbol": spec["symbol"], "mic_code": spec["mic"], "currency": spec["currency"]}, spec, instrument)
                session = self.broker.session_for(symbol, now)
                opening = session["opening"]
                target = choice.get("target_session")
                zone = choice.get("market_timezone", "UTC")
                valid_day = target is not None and opening is not None and str(opening.tz_convert(zone).date()) == target
                signature = choice.get("source_signature")
                source_ok = signature is None or signature == source_signature(self.config, spec)
                signal = choice.get("signal", "HOLD")
                if position and owned:
                    action = "HOLD"
                    if signal == "SELL" and valid_day and source_ok:
                        action = "SELL"
                        if not acted and ready and session["open"]:
                            acted = self.close(position, orders, reason, now, mode)
                elif book.get("data_errors", {}).get(symbol):
                    reason = book.get("data_errors")[symbol]
                elif signal == "BUY":
                    if self.share(mode) <= 0:
                        reason += "; kein Budget: Dieser Bot hat 0 % Gewicht"
                    elif not book.get("entries_enabled", False):
                        reason += "; Einstiege sind pausiert"
                    elif book.get("halt") or self.store.root.get("broker_loss_halt") or mode == "loop" and not rules["ok"]:
                        reason += "; die Risikoregeln sperren neue Käufe"
                    elif not source_ok or book.get("data_errors", {}).get(symbol):
                        reason = book.get("data_errors", {}).get(symbol) or "Zuordnung geändert; wartet auf die nächste Auswertung"
                    elif not ready:
                        reason += "; wartet auf den Kontoabgleich und den Stop-Schutz"
                    elif any(o["side"] == "buy" for o in self.store.unresolved_orders()):
                        # Only the bot's own buys: a manual order in the Trading 212 app must not block the bot.
                        reason += "; wartet, bis ein anderer Kauf erledigt ist"
                    elif self.store.owner(symbol) not in {None, mode}:
                        reason += "; ein anderer Bot handelt diesen Wert gerade"
                    elif not session["open"]:
                        reason += "; Börse geschlossen"
                    elif not valid_day:
                        reason = "Wartet auf die Kerze des letzten Handelstags"
                    elif not entry_window(session, now):
                        reason += "; kurz nach Börsenstart und kurz vor Schluss wird nicht gekauft"
                    elif (cooldown := streak.status(self.config, book))["active"]:
                        reason = cooldown["reason"]
                    elif not acted:
                        price = self.data.quote(instrument, spec, pd.Timestamp.now(tz="UTC"))
                        fx = self.data.execution_fx(instrument["currencyCode"], account["currency"], pd.Timestamp.now(tz="UTC"))
                        gross = sum(abs(p["market_value"]) for p in positions if self.store.owner(p["symbol"]) != "trend")
                        own = [p for p in positions if self.store.owner(p["symbol"]) == mode]
                        own_gross = sum(abs(p["market_value"]) for p in own)
                        stop = self.stop_fraction(mode, rules)
                        plan = sizing.budget(capital=self.capital(account), share=self.share(mode), stop=stop,
                            gross_all=gross, gross_bot=own_gross, open_risk_bot=sizing.open_risk(own, stop),
                            cash=self.free_money(account, positions), settings=sizing.settings(self.config, self.root),
                            test=choice.get("test"), size=choice.get("size", 1.),
                            ceiling=regime.ceiling(self.store, "trading212"))
                        book.set(f"sizing:{symbol}", {**plan, "at": utcnow()})
                        budget = plan["amount"]
                        qty = math.floor(max(0, budget) / (price * fx * 1.01))
                        if instrument.get("maxOpenQuantity") is not None:
                            qty = min(qty, math.floor(number(instrument["maxOpenQuantity"], nonnegative=True)))
                        if qty > 0:
                            slot = now.floor("15min").isoformat()
                            changed = self.send(symbol, "buy", qty, "limit", f"entry:{target}:{choice.get('bar_at')}:{slot}",
                                price=round(price, 2), version=choice.get("version") or choice.get("model_version"), strategy=mode)
                            if changed:
                                action, acted = "BUY", True
                                reason += "; Kauforder gesendet"
                            else:
                                reason += "; in dieser Viertelstunde schon versucht"
                        else:
                            reason = (f"Kein Budget für eine ganze Aktie: Grenze '{plan['binding']}' "
                                      f"({plan['limits'][plan['binding']]:.0f} {account['currency']})")
                elif position and owned:
                    action = "HOLD"
        except (BrokerError, KeyError, TypeError, ValueError) as exc:
            reason = str(exc)[:240]
        forecast = {**choice, "action": action, "reason": reason, "decision_at": utcnow()}
        book.set(f"forecast:{symbol}", forecast)
        row = {"broker": "trading212", "strategy": mode, "symbol": symbol, "signal": choice.get("signal"),
               "action": action, "reason": reason}
        if mode == "daily":
            row.update(forecast=forecast, currency=currency(specs[symbol]["currency"]) if symbol in specs else None)
        else:
            row.update(version=choice.get("version"), test=choice.get("test"), views=choice.get("views", {}),
                       joined=bool(choice.get("joined")), owner=loop.owner_version(book, symbol) if owned else None)
        return row, acted

    def cycle(self, now=None):
        now = now or pd.Timestamp.now(tz="UTC")
        if not self.config.trading212_configured:
            self.store.set("engine", {"status": "setup", "message": "Add Trading 212 API key and secret", "at": utcnow()})
            return
        account = self.broker.account()
        self.scope(account)
        positions, orders = self.broker.positions(), self.broker.open_orders()
        self.store.set("account", {**{k: v for k, v in account.items() if k != "id"}, "positions": positions,
                                  "broker": "trading212", "at": utcnow()})
        self.store.set("loop_strategies", loop.active_versions(self.source))
        if not self.last_metadata or time.monotonic() - self.last_metadata >= 600:
            instruments = self.broker.metadata()
            self.store.set("instruments", [{"ticker": i["ticker"], "name": i.get("name", i["ticker"]),
                "currency": i["currencyCode"], "isin": i.get("isin"), "mic": i["schedule"]["mic"],
                "exchange": i["schedule"]["exchange"]} for i in instruments.values()
                if i.get("type") in {"STOCK", "ETF"} and (i.get("schedule") or {}).get("mic")])
            self.store.set("unknown_exchanges", list(getattr(self.broker, "unknown_exchanges", []))[:40])
            self.last_metadata = time.monotonic()
        reconciled = self.reconcile(orders)
        rules = loop.risk_rules(self.config)
        if rules["ok"]:
            self.store.set("risk_rules", rules)
        safe_rules = rules if rules["ok"] else self.store.get("risk_rules") or {}
        acted, protected = self._risk(account, positions, orders, reconciled, now, safe_rules)
        instruments = self.broker.metadata()
        # The Trend-Bot's funds are built in. It comes first: an error in the mapping file ends the cycle for the others.
        funds, fund_specs, missing = self.trend_funds(instruments)
        self.trend_tick(now, funds, fund_specs, missing)
        acted = self._trend(account, positions, orders, now, funds, fund_specs, ready=reconciled and protected, acted=acted)
        configured = mappings(self.config)
        blocked = {s for book in self.books.values() for s in book.owned_symbols()}
        blocked.update(o["symbol"] for o in self.store.unresolved_orders())
        # A corporate rename must not turn old confirmed fills into an apparently new,
        # unowned symbol merely because the old ticker disappeared from positions.
        blocked.update(s for s in configured if s not in instruments
                       and any(self.owned_quantity(s, mode) > 0 for mode in self.books))
        resolution = resolve_mappings(configured, instruments, blocked)
        previous = self.store.get("mapping_resolution", {})
        if previous.get("specs") != resolution["specs"]:
            self.store.set("retest_requested", True)
        self.store.set("mapping_resolution", resolution)
        specs = resolution["specs"]
        for book in self.books.values():
            errors = {s: e for s, e in book.get("data_errors", {}).items() if s in specs}
            book.set("data_errors", {**errors, **resolution["errors"]})
        symbols = sorted(set(specs) | set(resolution["errors"])
                         | {p["symbol"] for p in positions if self.store.owner(p["symbol"]) != "trend"})
        modes = ["loop", "daily"] if self.turn % 2 == 0 else ["daily", "loop"]
        self.turn += 1
        plans = []
        for mode in modes:
            self.books[mode].set("monitor_symbols", symbols)
            choices = [(mode, symbol, loop.combine(self.store, symbol, self.cfg) if mode == "loop" else
                        self.prediction(symbol, now)) for symbol in symbols]
            # The Prediction-Bot's strongest forecasts come first.
            plans += sorted(choices, key=lambda p: -(p[2].get("edge") or 0))
        # Discretionary sales also get priority over either strategy's new entries.
        plans.sort(key=lambda p: p[2].get("signal") != "SELL")
        rows = {mode: [] for mode in modes}
        for mode, symbol, choice in plans:
            row, acted = self._decision(mode, symbol, choice, specs, account, positions, orders, now,
                                       ready=reconciled and protected, acted=acted, rules=rules)
            rows[mode].append(row)
        for mode in modes:
            self.books[mode].set("stocks", rows[mode])
        # Background work remains independent of order changes and risk polling.
        self.signals_tick(now, specs)
        self.store.set("engine", {"status": "running" if reconciled else "blocked",
            "message": "All bots running on non-US listings; each trades only with its weight" if reconciled else
                       "Unresolved order outcome; no automatic retry", "at": utcnow()})

    def run(self):
        while not self.stop.is_set():
            try:
                self.cycle()
            except Exception as exc:
                self.store.set("engine", {"status": "error", "message": str(exc)[:240], "at": utcnow()})
            self.stop.wait(15)
