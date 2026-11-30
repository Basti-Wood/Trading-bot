from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import multiprocessing as mp
import threading
import time
from zoneinfo import ZoneInfo
from contextlib import nullcontext
import psutil
import pandas as pd

from .broker import Alpaca
from .execution import Executor
from .decisions import position_context, position_decision
from .models import train_worker, predict, strategy_signature
from .prediction_quality import forecast_quality
from .feedback import capture_forecast, resolve_outcomes
from . import loop, regime, streak
from .research import Research, ballots, combine
from .store import utcnow
from .universe import active_symbols, monitored_symbols, scan, entries_ready


class Engine:
    def __init__(self, config, store):
        self.config, self.store = config, store
        self.broker = Alpaca(config)
        self.executor = Executor(config, store, self.broker)
        self.stop = threading.Event()
        self.trainer = None
        self.training_started = 0
        self.research_thread = None
        self.research_lock = None
        self.thread = None
        self.monitor = None
        self.cached = {}
        self.forecast_attempts = {}
        self.regime_thread = None
        self.scan_thread = None
        self.forecast_thread = None
        self.retest_thread = None
        self.last_scan = 0
        self.sessions = set()
        self.rules = None
        previous_mode = store.get("trading_mode", "daily")
        if not config.coordinated and store.get("parallel_enabled", False):
            raise ValueError("This journal contains parallel strategies; keep TRADING_MODE=both to monitor both")
        if not config.coordinated and previous_mode != config.trading_mode and (store.get("account_scope") or store.orders(1)):
            raise ValueError("Strategy changed: use a separate DATA_DIR for each trading mode")
        store.set("trading_mode", config.trading_mode)
        scope = hashlib.sha256((self.broker.base + config.api_key).encode()).hexdigest()
        previous_scope = store.get("account_scope")
        if previous_scope and previous_scope != scope:
            raise ValueError("Alpaca account/mode changed: use a separate DATA_DIR to preserve reconciliation history")
        if config.configured:
            store.set("account_scope", scope)
        # A restart always requires deliberate re-enabling of new entries.
        store.set("entries_enabled", False)
        retest = store.get("loop_retest") or {}
        if retest.get("status") == "running":
            store.set("loop_retest", {**retest, "status": "abgebrochen", "at": utcnow()})

    def start(self):
        self.monitor = threading.Thread(target=self.monitor_training, name="training-watchdog", daemon=True)
        self.monitor.start()
        self.thread = threading.Thread(target=self.run, name="trading-engine", daemon=True)
        self.thread.start()

    def shutdown(self):
        self.stop.set()
        if self.monitor:
            self.monitor.join(timeout=3)
        if self.trainer and self.trainer.is_alive():
            self.trainer.terminate()
            self.trainer.join(timeout=5)
        if self.thread:
            self.thread.join(timeout=3)

    def monitor_training(self):
        while not self.stop.is_set():
            try:
                self.training_tick()
            except Exception as exc:
                self.store.set("training", {"status": "failed", "message": str(exc)[:240], "at": utcnow()})
            self.stop.wait(2)

    def training_tick(self, allow_start=True):
        if self.config.loop:
            return  # Trading-loop strategies are tested in the trading-loop folder, not trained here.
        if self.trainer:
            if self.trainer.is_alive():
                try:
                    rss = psutil.Process(self.trainer.pid).memory_info().rss / 1024**2
                except psutil.NoSuchProcess:
                    return
                if rss > self.config.training_memory_mb or time.monotonic() - self.training_started > self.config.training_timeout:
                    self.trainer.terminate()
                    self.trainer.join(timeout=5)
                    self.store.set("training", {"status": "resource limit reached", "at": utcnow()})
                return
            self.trainer.join(timeout=1)
            if self.trainer.exitcode and self.store.get("training", {}).get("status") == "running":
                self.store.set("training", {"status": "worker failed", "at": utcnow()})
            self.trainer = None
        if not allow_start:
            return
        last = self.store.get("last_training_attempt", 0)
        requested = self.store.get("train_requested", False)
        # Daily scheduled retraining happens outside regular market hours.
        local = datetime.now(ZoneInfo("America/New_York"))
        off_hours = local.weekday() >= 5 or not (9 <= local.hour < 17)
        due = time.time() - self.store.get("last_full_training", 0) > self.config.retrain_hours * 3600
        symbols = self.store.get("monitor_symbols", active_symbols(self.config, self.store))
        missing = [s for s in symbols if (not self.store.get(f"model:{s}") or self.store.get(f"model:{s}").get("strategy_signature") != strategy_signature(self.config))
                   and time.time() - self.store.get(f"training_attempt:{s}", 0) > 3600]
        if self.config.configured and symbols and (requested or missing or due and off_hours) and time.time() - last > 60:
            self.store.set("train_requested", False)
            self.store.set("last_training_attempt", time.time())
            self.store.set("training", {"status": "starting", "at": utcnow()})
            targets = symbols if requested or due and off_hours else missing
            if requested or due and off_hours:
                self.store.set("last_full_training", time.time())
            self.trainer = mp.get_context("spawn").Process(target=train_worker, args=(self.config, targets), daemon=True)
            self.trainer.start()
            self.training_started = time.monotonic()

    def research_attempt(self, symbol):
        """Today's news-request record for a stock. Journals from the first bot version stored a bare
        timestamp under this key; such a value counts as no attempt and is replaced on the next write."""
        attempt = self.store.get(f"research_attempt:{symbol}")
        return attempt if isinstance(attempt, dict) else {}

    def research_tick(self, forecasts):
        if self.config.loop:
            status = "not used by the trading-loop; tested strategy rules decide"
            if self.store.get("research_status", {}).get("status") != status:
                self.store.set("research_status", {"status": status})
            return
        if self.research_thread and self.research_thread.is_alive():
            return
        if not self.config.llm_key:
            self.store.set("research_status", {"status": "news disabled; prediction models decide"})
            return
        if not forecasts:
            return
        from .research import news_day
        day = news_day()
        due = []
        for forecast in forecasts:
            symbol = forecast["symbol"]
            attempt = self.research_attempt(symbol)
            key = f"{day}:{forecast['bar_at']}"
            if attempt.get("key") != key:
                attempt = {"key": key, "tries": 0, "at": 0, "done": False}
            if attempt.get("done") or attempt["tries"] >= 3 or time.time() - attempt["at"] < 3600:
                continue
            self.store.set(f"research_attempt:{symbol}", {**attempt, "tries": attempt["tries"] + 1, "at": time.time()})
            due.append(forecast)
        if not due:
            return
        def work():
            try:
                with self.research_lock if self.research_lock is not None else nullcontext():
                    if self.stop.is_set():
                        return
                    results = Research(self.config, self.store).analyze_all(due)
                for symbol, result in results.items():
                    attempt = self.research_attempt(symbol)
                    self.store.set(f"research_attempt:{symbol}", {**attempt, "done": result.get("status") == "ready"})
            except Exception:
                self.store.event("research", {"status": "unavailable", "message": "News/FreeLLM connection failed"})
            finally:
                self.store.set("research_status", {"status": "idle", "at": utcnow()})
        self.research_thread = threading.Thread(target=work, name="news-research", daemon=True)
        self.research_thread.start()

    def scan_tick(self):
        if self.config.coordinated and self.config.trading_mode != "daily" or self.config.loop:
            return
        if self.config.universe_mode != "market" or self.scan_thread and self.scan_thread.is_alive():
            return
        if time.time() - self.last_scan < self.config.scan_interval_minutes * 60:
            return
        self.last_scan = time.time()
        def work():
            try:
                scan(self.config, self.store, Alpaca(self.config), self.stop)
            except Exception:
                self.store.set("scan_status", {"status": "unavailable", "message": "Market scan failed; will retry", "at": utcnow()})
        self.scan_thread = threading.Thread(target=work, name="market-scanner", daemon=True)
        self.scan_thread.start()


    def forecast_tick(self, symbols, day):
        if self.config.loop:
            self.retest_tick()
        if self.forecast_thread and self.forecast_thread.is_alive():
            return
        if self.config.loop:
            return self.loop_tick()
        # Refresh daily inputs after session close as well as before the open.
        slot = int(time.time() // 1800)
        # Bound the in-memory cache even as discovery rotates through new stocks.
        self.cached = {s: v for s, v in self.cached.items() if s in symbols}
        self.forecast_attempts = {s: v for s, v in self.forecast_attempts.items() if s in symbols}
        def work():
            broker = Alpaca(self.config)
            for symbol in symbols:
                if self.stop.is_set():
                    return
                meta = self.store.get(f"model:{symbol}")
                if not meta or meta.get("strategy_signature") != strategy_signature(self.config):
                    continue
                key = (slot, meta["version"])
                if self.cached.get(symbol) == key:
                    continue
                if time.time() - self.forecast_attempts.get(symbol, 0) < 60:
                    continue
                self.forecast_attempts[symbol] = time.time()
                try:
                    bars = broker.bars(symbol)
                    resolve_outcomes(self.config, self.store, symbol, bars)
                    forecast = predict(self.config, meta, bars)
                    capture_forecast(self.config, self.store, forecast)
                    self.store.set(f"prediction:{symbol}", forecast)
                    self.cached[symbol] = key
                except Exception as exc:
                    self.store.event("error", {"symbol": symbol, "message": str(exc)[:240]})
        self.forecast_thread = threading.Thread(target=work, name="forecasts", daemon=True)
        self.forecast_thread.start()

    def regime_tick(self, symbols):
        """Market posture for all Alpaca bots (app/regime.py), refreshed every 4 hours by whichever bot gets there first."""
        if not (isinstance(Alpaca, type) and isinstance(self.broker, Alpaca)):
            return  # Test doubles have no daily index candles.
        if self.regime_thread and self.regime_thread.is_alive():
            return
        root = getattr(self.store, "root", self.store)
        try:
            age = (pd.Timestamp.now(tz="UTC") - pd.Timestamp(root.get("market_regime:alpaca")["at"])).total_seconds()
        except (KeyError, TypeError, ValueError):
            age = None
        # The attempt time is shared by all Alpaca bots, so a failing data request is retried every 15 minutes, not every cycle.
        if age is not None and age < 4 * 3600 or time.time() - (root.get("market_regime_attempt") or 0) < 900:
            return
        root.set("market_regime_attempt", time.time())
        config = replace(self.config, history_days=400)
        names = [s for s in dict.fromkeys(symbols) if s != self.config.benchmark][:40]

        def work():
            try:
                broker, frames = Alpaca(config), {}
                benchmark = broker.bars(self.config.benchmark)
                for symbol in names:
                    if self.stop.is_set():
                        return
                    try:
                        frames[symbol] = broker.bars(symbol)
                    except Exception:
                        continue
                regime.save(self.store, "alpaca", regime.posture(self.config, benchmark, frames, self.config.benchmark))
            except Exception as exc:
                try:
                    self.store.event("error", {"message": "Marktlage: " + str(exc)[:200]})
                except Exception:
                    pass
        self.regime_thread = threading.Thread(target=work, name="market-regime", daemon=True)
        self.regime_thread.start()

    def loop_tick(self):
        """Test and signal each activated version on its symbols, at most every 30 minutes."""
        slot = int(time.time() // 1800)
        versions = loop.active_versions(self.store)
        plans = {v: loop.version_symbols(self.config, self.store, r) for v, r in versions.items()}
        self.cached = {v: k for v, k in self.cached.items() if v in versions}
        def work():
            broker, frames = Alpaca(self.config), {}
            for version, record in versions.items():
                key = (slot, record["sha256"], tuple(plans[version]))
                if self.stop.is_set():
                    return
                if self.cached.get(version) == key or time.time() - self.forecast_attempts.get(version, 0) < 60:
                    continue
                self.forecast_attempts[version] = time.time()
                for symbol in plans[version]:
                    if symbol not in frames:
                        try:
                            frames[symbol] = broker.bars(symbol)
                        except Exception as exc:
                            frames[symbol] = None
                            self.store.event("error", {"symbol": symbol, "message": "Trading-Loop: " + str(exc)[:200]})
                try:
                    usable = {s: frames[s] for s in plans[version] if frames.get(s) is not None}
                    self.store.set(f"loop_results:{version}", loop.evaluate(self.config, record, usable))
                    self.cached[version] = key
                    self.store.set(f"loop_error:{version}", None)
                except Exception as exc:
                    self.store.set(f"loop_error:{version}", {"message": str(exc)[:240], "at": utcnow()})
                    self.store.event("error", {"message": str(exc)[:240]})
        self.forecast_thread = threading.Thread(target=work, name="trading-loop-signals", daemon=True)
        self.forecast_thread.start()

    def retest_tick(self, now=None):
        """Re-run stresstest.py when the dashboard asks and once a day before the open."""
        if self.retest_thread and self.retest_thread.is_alive() or not loop.available(self.config):
            return
        request = self.store.get("loop_retest_requested")
        today = (now or datetime.now(timezone.utc)).astimezone(ZoneInfo("America/New_York"))
        daily = today.hour >= loop.RETEST_HOUR and self.store.get("loop_retest_day") != today.date().isoformat()
        if not (request or daily):
            return
        if request:
            self.store.set("loop_retest_requested", None)
        elif daily:
            self.store.set("loop_retest_day", today.date().isoformat())
        versions = loop.retest_targets(self.config, (request or {}).get("version"), include_changed=bool(request))
        if not versions:
            return
        status = {"status": "running", "trigger": "manuell" if request else "täglich", "versions": versions,
                  "done": {}, "started_at": utcnow()}
        self.store.set("loop_retest", status)
        def work():
            try:
                for version in versions:
                    if self.stop.is_set():
                        return
                    self.store.set("loop_retest", {**status, "current": version})
                    status["done"][version] = loop.retest(self.config, version)
                self.store.set("loop_retest", {**status, "status": "fertig", "at": utcnow()})
            except Exception as exc:
                self.store.set("loop_retest", {**status, "status": "fehler", "message": str(exc)[:240], "at": utcnow()})
        self.retest_thread = threading.Thread(target=work, name="trading-loop-retest", daemon=True)
        self.retest_thread.start()

    def prediction(self, symbol):
        return loop.combine(self.store, symbol, self.config) if self.config.loop else self.store.get(f"prediction:{symbol}")

    def loop_risk(self, equity, owned_any):
        """risiko.py: stop per trade and the maximum drawdown from the account's peak."""
        rules = loop.risk_rules(self.config)
        if rules["ok"]:
            self.store.set("risk_rules", rules)
        # Invalid edits never remove protection from open positions: keep the last valid stop.
        self.rules = rules if rules["ok"] else {**(self.store.get("risk_rules") or rules), "ok": False, "message": rules["message"]}
        if not (self.store.get("loop_strategies") or owned_any):
            self.store.set("equity_peak", None)
            return self.store.get("halt")
        peak = max(float(self.store.get("equity_peak") or 0), equity)
        self.store.set("equity_peak", peak)
        drawdown = (peak - equity) / peak * 100 if peak > 0 else 0.
        limit = self.rules.get("max_drawdown")
        if limit and drawdown >= limit and not self.store.get("halt"):
            self.store.set("halt", {"at": utcnow(), "drawdown": round(drawdown, 2), "limit": limit, "peak": peak})
            self.store.set("entries_enabled", False)
            self.store.event("decision", {"symbol": "ALLE", "action": "SELL", "risk_exit": True,
                                          "reason": f"Maximaler Drawdown aus risiko.py erreicht ({drawdown:.1f} % ≥ {limit} %); Trading-Loop gestoppt"})
        return self.store.get("halt")

    def stop_limit(self):
        if self.config.loop:
            stop = (self.rules or {}).get("stop_loss")
            return stop / 100 if stop else self.config.stop_loss
        return self.config.stop_loss

    def loop_decision(self, forecast, now):
        signal, reason = forecast["signal"], forecast.get("reason", "")
        if signal != "BUY":
            return signal, reason
        if self.store.get("halt"):
            return "HOLD", "Drawdown-Stopp aus risiko.py aktiv; keine neuen Käufe"
        if not (self.rules or {}).get("ok"):
            return "HOLD", "risiko.py ist unvollständig; keine neuen Käufe"
        # A buy signal is valid only for the session right after its bar, like the backtest's next open.
        if forecast.get("target_session") not in self.sessions:
            return "HOLD", "Kaufsignal gilt nicht für die aktuelle Handelssitzung"
        return signal, reason

    def stale_forecast(self, forecast, now):
        meta = self.store.get(f"model:{forecast['symbol']}")
        return forecast_quality(self.config, meta, forecast, now)["reason"]

    def forecast_decision(self, forecast, now):
        if self.config.loop:
            return self.loop_decision(forecast, now)
        stale = self.stale_forecast(forecast, now)
        if stale:
            return "HOLD", stale
        signal, reason = combine(forecast, self.store.get(f"research:{forecast['symbol']}"), min_votes=self.config.min_votes)
        return signal, reason

    def queue_session(self, clock, now):
        if not self.config.queue_daily_orders or clock["is_open"]:
            return None
        try:
            opening = pd.Timestamp(clock["next_open"])
            if opening.tzinfo is not None and 0 < (opening - now).total_seconds() <= 7 * 86400:
                return opening.tz_convert("America/New_York").date().isoformat()
        except (KeyError, TypeError, ValueError):
            pass
        return None

    def cycle(self, snapshot=None, phase="all", allow_action=True):
        if not self.config.configured:
            self.store.set("engine", {"status": "setup", "message": "Add Alpaca credentials to .env", "at": utcnow()})
            return False
        if snapshot is None:
            account, clock = self.broker.account(), self.broker.clock()
            positions, orders = self.broker.positions(), self.broker.open_orders()
            reconciled = self.executor.reconcile()
        else:
            account, clock, positions, orders, reconciled = snapshot
        equity = float(account["equity"])
        prior = float(account.get("last_equity") or equity)
        loss_breach = prior > 0 and equity <= prior * (1 - self.config.daily_loss)
        day = pd.Timestamp(clock["timestamp"]).tz_convert("America/New_York").date().isoformat()
        if loss_breach:
            self.store.set("loss_halt_day", day)
            self.store.set("entries_enabled", False)
        loss_breach = loss_breach or self.store.get("loss_halt_day") == day
        self.store.set("account", {"equity": equity, "cash": float(account["cash"]), "buying_power": float(account["buying_power"]),
            "broker": "alpaca", "currency": account.get("currency", "USD"), "mode": "paper" if self.config.paper else "live",
            "daily_pnl": equity - prior, "positions": [{k: p.get(k, "us_equity" if k == "asset_class" else None) for k in ("symbol", "asset_class", "qty", "market_value", "unrealized_pl", "unrealized_plpc", "avg_entry_price")} for p in positions],
            "market_open": clock["is_open"], "loss_halt": loss_breach, "at": utcnow()})
        if time.time() - self.store.get("equity_sample", 0) >= 900:
            self.store.event("equity", {"equity": equity, "daily_pnl": equity - prior})
            self.store.set("equity_sample", time.time())
        now = pd.Timestamp(clock["timestamp"])
        local = now.tz_convert("America/New_York")
        queue_session = self.queue_session(clock, now)
        self.sessions = {s for s in (day if clock["is_open"] else None, queue_session) if s}
        entry_window = local.hour == 9 and 35 <= local.minute <= 59
        acted = not allow_action
        symbols = monitored_symbols(self.config, self.store, positions, orders)
        self.store.set("monitor_symbols", symbols)
        halt = None
        if self.config.loop:
            halt = self.loop_risk(equity, any(self.store.get(f"owned:{p['symbol']}", False) for p in positions))
        if phase != "decisions":
            for order in orders:
                if acted or order["side"] != "buy" or not order.get("client_order_id", "").startswith("ensemble-"):
                    continue
                if self.config.coordinated and not self.store.owns_order(order):
                    continue
                record = self.store.order(order.get("client_order_id", "")) or {}
                queued = record.get("queued_for_open", False)
                keep_queued, invalid_queue = False, False
                if queued:
                    target = record.get("session")
                    keep_queued = (self.config.queue_daily_orders and
                                   (queue_session is not None and target == queue_session
                                    or clock["is_open"] and target == day and local.hour == 9))
                    prediction = self.prediction(order["symbol"])
                    invalid_queue = (not prediction or prediction.get("target_session") != target
                                     or self.forecast_decision(prediction, now)[0] != "BUY"
                                     or order["symbol"] not in active_symbols(self.config, self.store)
                                     or not entries_ready(self.config, self.store))
                if (not self.store.get("entries_enabled", False) or loss_breach
                        or not (keep_queued if queued else entry_window) or invalid_queue):
                    self.broker.cancel(order["id"])
                    acted = True
            unresolved = self.store.unresolved_orders()
            # Risk exits run before predictions and news, including rotated-out holdings.
            for symbol in symbols:
                pos = next((p for p in positions if p["symbol"] == symbol), None)
                pending = any(o["symbol"] == symbol for o in [*orders, *unresolved])
                owned = self.store.get(f"owned:{symbol}", False)
                if not pos and not pending:
                    if owned and self.config.coordinated:
                        observed = self.store.get(f"flat_observed:{symbol}")
                        if observed is None:
                            self.store.set(f"flat_observed:{symbol}", time.time())
                            continue
                        if time.time() - observed < 15:
                            continue
                    if owned:
                        streak.closed(self.store, symbol)
                    self.store.set(f"owned:{symbol}", False)
                    self.store.set(f"exit_pending:{symbol}", False)
                    self.store.set(f"exit_reason:{symbol}", None)
                    self.store.set(f"exit_status:{symbol}", None)
                    if owned:
                        self.store.set(f"unbracketed:{symbol}", None)
                elif self.config.coordinated:
                    self.store.set(f"flat_observed:{symbol}", None)
                exit_reason = (self.store.get(f"exit_reason:{symbol}") or "Completing the previously requested exit") if self.store.get(f"exit_pending:{symbol}", False) else None
                if pos and float(pos["qty"]) > 0 and owned:
                    streak.remember(self.store, pos)
                    pnl_fraction = float(pos.get("unrealized_plpc") or 0)
                    if loss_breach:
                        exit_reason = "Account daily-loss limit reached"
                    elif pnl_fraction <= -self.stop_limit():
                        exit_reason = "Position stop-loss reached" + (" (risiko.py)" if self.config.loop else "")
                    elif halt:
                        exit_reason = "Maximaler Drawdown aus risiko.py erreicht; Position wird geschlossen"
                    elif self.config.loop and not loop.owner_version(self.store, symbol):
                        exit_reason = "Trading-Loop-Strategie abgeschaltet; Position wird geschlossen"
                    guard = self.store.get(f"unbracketed:{symbol}")
                    if guard and not exit_reason:
                        # Fractional entries carry no broker bracket; enforce its levels here.
                        if pnl_fraction <= -guard["stop"]:
                            exit_reason = "Stop-loss reached (bot-managed for fractional shares)"
                        elif guard.get("target") and pnl_fraction >= guard["target"]:
                            exit_reason = "Take-profit reached (bot-managed for fractional shares)"
                if exit_reason and pos and float(pos["qty"]) > 0 and owned:
                    # Keep the exit visible even if another symbol used this snapshot.
                    self.store.set(f"exit_pending:{symbol}", True)
                    self.store.set(f"exit_reason:{symbol}", exit_reason)
                    if clock["is_open"] and not acted:
                        status = self.executor.execute(symbol, "SELL", day, account, positions, orders, loss_breach=loss_breach, force_exit=True)
                        self.store.set(f"exit_status:{symbol}", status)
                        self.store.event("decision", {"symbol": symbol, "action": "SELL", "reason": exit_reason + "; " + status, "risk_exit": True})
                        acted = bool(self.executor.changed)
        if phase == "risk":
            return acted
        forecasts = [dict(p) for p in map(self.prediction, symbols) if p]
        # Consider sales first, then the highest predicted returns. A held stock, exhausted
        # allocation or duplicate intent must not starve other candidates.
        forecasts.sort(key=lambda f: (f["forecast_signal"] != "SELL", -f["expected_return"], f["symbol"]))
        candidates = set(active_symbols(self.config, self.store))
        for forecast in forecasts:
            symbol = forecast["symbol"]
            try:
                research = self.store.get(f"research:{symbol}")
                action, reason = self.forecast_decision(forecast, now)
                position = position_context(self.config, self.store, symbol, positions)
                action, reason = position_decision(action, reason, position)
                queued_buy = action == "BUY" and queue_session is not None
                exiting = position["owned"] and self.store.get(f"exit_pending:{symbol}", False)
                if exiting:
                    action = "SELL"
                    reason = (self.store.get(f"exit_reason:{symbol}") or "Completing the previously requested exit") + "; " + (self.store.get(f"exit_status:{symbol}") or "Exit pending")
                    if not clock["is_open"]:
                        reason = "Market closed; exit pending. " + reason
                elif not clock["is_open"] and not queued_buy:
                    reason = "Market closed; " + reason
                elif not reconciled:
                    reason = "Unresolved order outcome; new decisions blocked"
                elif action == "BUY" and (symbol not in candidates or not entries_ready(self.config, self.store)):
                    reason = "Waiting for a complete, fresh market scan and candidate selection"
                elif queued_buy and forecast.get("target_session") != queue_session:
                    reason = "Waiting for a completed daily forecast targeting the next market session"
                elif action == "BUY" and not entry_window and not queued_buy:
                    reason = "Outside the strategy entry window"
                elif not acted and action in {"BUY", "SELL"}:
                    if action == "SELL":
                        self.store.set(f"exit_pending:{symbol}", True)
                        self.store.set(f"exit_reason:{symbol}", reason)
                    queue_args = {"queued_for_open": True, "reference_price": forecast.get("last_close")} if queued_buy else {}
                    if self.config.loop and action == "BUY":
                        queue_args.update(stop_fraction=self.stop_limit() if self.rules.get("ok") else None,
                                          test=forecast.get("test"))
                        # Recorded before the order: the buying version decides this position's exit.
                        self.store.set(f"loop_owner:{symbol}", forecast["version"])
                    status = self.executor.execute(symbol, action, queue_session if queued_buy else day, account, positions, orders,
                                                   loss_breach=loss_breach, **queue_args)
                    if action == "SELL":
                        self.store.set(f"exit_status:{symbol}", status)
                    reason += "; " + status
                    acted = bool(self.executor.changed)
                votes = {forecast.get("version", "Trading-Loop"): forecast.get("signal")} if self.config.loop else ballots(forecast, research)
                forecast.update({"action": action, "reason": reason, "research": research,
                                 "votes": votes,
                                 "position": position, "decision_at": utcnow()})
                previous = self.store.get(f"forecast:{symbol}", {})
                if previous.get("action") != action or previous.get("reason") != reason:
                    self.store.event("decision", {"symbol": symbol, "action": action, "reason": reason})
                self.store.set(f"forecast:{symbol}", forecast)
            except Exception as exc:
                self.store.event("error", {"symbol": symbol, "message": str(exc)[:240]})
        # Network-heavy scanning, forecasting and LLM calls cannot stall risk polling.
        self.scan_tick()
        self.regime_tick(symbols)
        self.forecast_tick(symbols, day)
        self.research_tick(forecasts)
        self.store.set("engine", {"status": "running", "message": f"Monitoring {len(symbols)} symbols in {self.config.trading_mode} mode", "at": utcnow()})

        return acted

    def run(self):
        next_cycle = 0
        while not self.stop.is_set():
            try:
                if time.monotonic() >= next_cycle:
                    self.cycle()
                    next_cycle = time.monotonic() + self.config.poll_seconds
            except Exception as exc:
                self.store.set("engine", {"status": "error", "message": str(exc)[:240], "at": utcnow()})
                next_cycle = time.monotonic() + self.config.poll_seconds
            self.stop.wait(2)
