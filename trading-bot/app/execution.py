"""One durable intent per symbol/side/session, reconciled against broker state."""
import hashlib
import math
from . import regime, sizing, streak
from .allocation import BOTS, bot_capital, bot_share, free_money
from .broker import BrokerError
from .store import utcnow

SIZED_BOTS = set(BOTS) - {"trend"}  # bots that share the "invested at most" limit of app/sizing.py
TERMINAL = {"filled", "canceled", "expired", "rejected", "replaced", "done_for_day"}
FAILED = {"rejected", "canceled", "expired"}


class Executor:
    def __init__(self, config, store, broker):
        self.config, self.store, self.broker = config, store, broker
        self.changed = False   # the last call changed something at the broker
        self.unfit = False     # the last purchase failed because of the instrument itself, not the moment

    def reconcile(self, open_orders=()):
        blocked = False
        resting = {o["id"] for o in open_orders if not float(o.get("filled_qty") or 0)}
        for local in self.store.unresolved_orders():
            if local.get("broker_id") in resting:
                continue  # Still open and unfilled; no extra request (stops rest for weeks).
            try:
                remote = self.broker.order(local["client_id"])
                self.store.update_order(local["client_id"], {**local, "status": remote["status"],
                    "broker_id": remote["id"], "filled_qty": remote.get("filled_qty"), "filled_avg_price": remote.get("filled_avg_price"),
                    "filled_at": remote.get("filled_at")})
            except BrokerError as exc:
                if exc.status == 404 and local.get("type") == "stop":
                    # Trying again is safe: Alpaca reserves the shares of an open stop and would refuse a second one.
                    self.store.update_order(local["client_id"], {**local, "status": "rejected"})
                    continue
                # A 404 after a timed-out POST is ambiguous: do not retry or discard it.
                blocked = True
        return not blocked

    def send(self, payload, session=None, queued_for_open=False):
        cid = payload["client_order_id"]
        record = {"symbol": payload["symbol"], "side": payload["side"], "qty": payload["qty"],
                  "status": "pending_submission", "mode": "paper" if self.config.paper else "live", "session": session,
                  "strategy": self.config.trading_mode, "queued_for_open": queued_for_open,
                  "limit_price": payload.get("limit_price"), "type": payload["type"], "stop_price": payload.get("stop_price")}
        if not self.store.reserve_order(cid, record):
            return "Diese Order wurde heute schon versucht"
        self.changed = True
        if payload["side"] == "buy":
            # Persist ownership before POST: an accepted order followed by a crash
            # must still receive stop/time exits when its position appears.
            self.store.set(f"owned:{payload['symbol']}", True)
        try:
            remote = self.broker.submit(payload)
        except BrokerError as exc:
            # Definite validation/auth errors are terminal. Timeouts/5xx remain uncertain.
            status = "rejected" if exc.status in {400, 401, 403, 422} else "unknown"
            self.store.update_order(cid, {**record, "status": status})
            return f"Order {status}; {exc}"
        self.store.update_order(cid, {**record, "status": remote["status"], "broker_id": remote["id"],
                                     "filled_qty": remote.get("filled_qty"), "filled_avg_price": remote.get("filled_avg_price"),
                                     "filled_at": remote.get("filled_at")})
        queued = f"; wartet auf die Börsenöffnung am {session}" if queued_for_open else ""
        return f"Order an Alpaca gesendet ({remote['status']}){queued}"

    def protect(self, symbol, qty, price, session):
        """A good-till-canceled stop for an open position; at most five attempts a day."""
        self.changed = False
        if any(o["symbol"] == symbol and o.get("type") == "stop" for o in self.store.unresolved_orders()):
            return False  # What became of the last attempt is not known yet.
        for attempt in range(1, 6):
            cid = f"ensemble-{self.scope()}-{self.config.trading_mode}-{session}-{symbol}-stop{attempt}"
            if not self.store.order(cid):
                self.send({"symbol": symbol, "side": "sell", "qty": str(qty), "type": "stop", "time_in_force": "gtc",
                           "stop_price": f"{price:.2f}", "client_order_id": cid}, session)
                break
        return self.changed

    def execute(self, symbol, action, session, account, positions, orders, *, loss_breach=False, force_exit=False,
                queued_for_open=False, reference_price=None, stop_fraction=None, target_fraction=None, test=None, size=1.,
                amount=None):
        """amount: what the Trend-Bot's own plan wants to spend; every other bot is sized here, from its stop and
        from the test (Trading-Loop) or the size (Prediction-Bot) of its signal."""
        cfg = self.config
        self.changed = self.unfit = False
        if queued_for_open and (cfg.scalp or cfg.trend or not cfg.queue_daily_orders or action != "BUY"):
            return "Only daily buy orders can be queued for the next regular session"
        if not cfg.paper and not cfg.allow_live:
            return "Live mode is not enabled"
        if account.get("trading_blocked") or account.get("account_blocked") or account.get("status") != "ACTIVE":
            return "Alpaca account is blocked or inactive"
        position = next((p for p in positions if p["symbol"] == symbol), None)
        qty = float(position["qty"]) if position else 0
        if qty < 0:
            return "Existing short position requires manual review; bot is long-only"
        symbol_orders = [o for o in orders if o["symbol"] == symbol]
        owned = self.store.get(f"owned:{symbol}", False)
        if cfg.coordinated:
            owner = self.store.owner(symbol)
            if owner and owner != cfg.trading_mode:
                return f"Symbol is owned by the {owner} strategy"
        closing = qty > 0 and owned and (action == "SELL" or loss_breach or force_exit)
        if qty > 0 and not owned:
            return "Diese Aktien hat der Bot nicht gekauft; er fasst sie nicht an"
        if closing:
            if symbol_orders:
                # Cancel bracket exits first, then wait for broker confirmation on the next cycle.
                for order in symbol_orders:
                    if order.get("type") in {"stop", "stop_limit", "limit"} and order.get("status") != "pending_cancel":
                        self.broker.cancel(order["id"])
                        self.changed = True
                return "löscht zuerst die wartenden Verkaufsorders"
            side = "sell"
            payload = {"symbol": symbol, "side": side, "qty": format(qty, ".9f").rstrip("0").rstrip("."),
                       "type": "market", "time_in_force": "day"}
        else:
            if action != "BUY":
                return "Kein Kauf gewünscht"
            if loss_breach:
                return "Tagesverlustgrenze erreicht; heute keine neuen Käufe"
            if not self.store.get("entries_enabled", False):
                return "Einstiege sind pausiert"
            if qty > 0 or symbol_orders:
                return "schon im Depot oder Order offen"
            if cfg.coordinated and owned:
                return "Wartet, bis der letzte Verkauf bestätigt ist"
            if any(o["side"] == "buy" for o in self.store.unresolved_orders()):
                return "Wartet auf das Ergebnis eines anderen Kaufs"
            if not cfg.trend and (cooldown := streak.status(cfg, self.store))["active"]:
                return cooldown["reason"]
            if not cfg.trend and not stop_fraction:
                return "Stop-Loss fehlt; Einstieg blockiert" + (" (risiko.py)" if cfg.loop else "")
            asset = self.broker.asset(symbol)
            if (not asset.get("tradable") or asset.get("status") != "active"
                    or asset.get("class", "us_equity") != "us_equity"):
                self.unfit = True
                return "Bei Alpaca nicht handelbar"
            # The scalper pays the ask; its take-profit and stop are measured from it.
            price = (reference_price if queued_for_open else self.broker.quote(symbol)[1] if cfg.scalp
                     else self.broker.latest_price(symbol))
            if not isinstance(price, (int, float)) or not math.isfinite(price) or not 0 < price < 1000000:
                return "Kein gültiger Kurs; Einstieg blockiert"
            capital = bot_capital(cfg, self.store, float(account["equity"]))
            strategy_capital = capital * bot_share(cfg, self.store)
            if strategy_capital <= 0:
                return "Kein Budget: Dieser Bot hat 0 % Gewicht"
            # If any entry is pending, wait for a fresh account snapshot before allocating again.
            if any(o["side"] == "buy" for o in orders):
                return "Wartet, bis ein anderer Kauf erledigt ist"
            cash = free_money(self.store, capital, min(float(account["cash"]), float(account["buying_power"])), positions)
            if cfg.trend:
                budget = min(amount, cash)
            else:
                owned_positions = [p for p in positions if self.store.get(f"owned:{p['symbol']}", False)]
                # The user's own holdings live outside the bots' budget, the Trend-Bot's funds outside this limit.
                gross = sum(abs(float(p["market_value"])) for p in positions
                            if not cfg.coordinated or self.store.owner(p["symbol"]) in SIZED_BOTS)
                plan_size = sizing.budget(capital=capital, share=bot_share(cfg, self.store), stop=stop_fraction,
                    gross_all=gross, gross_bot=sum(abs(float(p["market_value"])) for p in owned_positions),
                    open_risk_bot=sizing.open_risk(owned_positions, stop_fraction), cash=cash, size=size,
                    settings=sizing.settings(cfg, self.store), test=test, ceiling=regime.ceiling(self.store, "alpaca"))
                self.store.set(f"sizing:{symbol}", {**plan_size, "at": utcnow()})
                budget = plan_size["amount"]
                if budget <= 0:
                    return f"Kein Budget für einen Kauf: Grenze '{plan_size['binding']}' ist ausgeschöpft"
            if cfg.scalp:
                # Broker-reported capacity, when supplied, can only lower our cash cap.
                for field in ("daytrading_buying_power", "non_marginable_buying_power"):
                    if account.get(field) is not None:
                        budget = min(budget, float(account[field]))
            limit = math.ceil(price * (1.0005 if cfg.scalp else 1.002) * 100) / 100
            qty = math.floor(budget / limit)
            fractional = qty < 1
            if fractional and cfg.trend:
                self.unfit = True  # Alpaca keeps no resting stop for fractions; a cheaper fund takes over.
                return f"ein Anteil ({limit:.2f} $) kostet mehr als der freie Platz ({budget:.2f} $)"
            if fractional:
                # A share pricier than the budget is bought in fractions; Alpaca accepts
                # fractional day limit orders but not fractional brackets.
                if queued_for_open:
                    return "Das Budget reicht nicht für eine ganze Aktie; Bruchteile gehen erst bei offener Börse"
                if not asset.get("fractionable"):
                    return "Das Budget reicht nicht für eine ganze Aktie, und Bruchteile gibt es von dieser nicht"
                qty = math.floor(budget / limit * 10000) / 10000
                if qty * limit < 1:
                    return "Das Budget liegt unter Alpacas Mindestorder von 1 $"
            side = "buy"
            # Only the Scalper sets a target, and its stop may only tighten the configured loss limit. The Trading-Loop
            # and the Prediction-Bot sell by their own rules; the broker just holds their stop.
            stop, target = min(stop_fraction, cfg.stop_loss) if cfg.scalp else stop_fraction, target_fraction
            payload = {"symbol": symbol, "side": side, "qty": format(qty, "f").rstrip("0").rstrip("."), "type": "limit",
                       "limit_price": f"{limit:.2f}", "time_in_force": "day", "extended_hours": False}
            # Without broker-side legs, the engine enforces these levels on every poll.
            guard = {"stop": stop, "target": target} if fractional else None
            if cfg.trend:
                pass  # Its stop follows as a separate good-till-canceled order once the shares are there.
            elif not fractional and target is None:
                # Exit legs inherit the time in force: with "day" the stop would be gone after the first evening.
                payload.update({"order_class": "oto", "time_in_force": "gtc", "stop_loss": {"stop_price": f"{price * (1 - stop):.2f}"}})
            elif not fractional:
                payload.update({"order_class": "bracket", "time_in_force": "day" if cfg.scalp else "gtc",
                                "stop_loss": {"stop_price": f"{price * (1 - stop):.2f}"},
                                "take_profit": {"limit_price": f"{price * (1 + target):.2f}"}})
        # Include account/mode to prevent cross-account journal collisions, without exposing keys.
        scope = self.scope()
        base_id = f"ensemble-{scope}-{session}-{symbol}-{side}"
        if cfg.loop:
            # Distinct from daily IDs so both bots can trade a symbol on the same day.
            base_id = f"ensemble-{scope}-loop-{session}-{symbol}-{side}"
        if cfg.trend:
            # The switch for the trend rule can lead to several purchases and sales of a fund on one day.
            entries = len(self.store.session_entries(symbol, session))
            base_id = f"ensemble-{scope}-trend-{session}-{symbol}-{side}{entries + 1 if side == 'buy' else entries or ''}"
        if cfg.scalp:
            # Several round trips per day: number each entry; its exit carries the same number.
            entries = len(self.store.session_entries(symbol, session))
            base_id = f"ensemble-{scope}-scalp-{session.replace('-', '')}-{symbol}-{side[0]}{entries + 1 if side == 'buy' else max(1, entries)}"
        payload["client_order_id"] = base_id
        if side == "sell":
            # Fresh broker position quantities permit a bounded retry only after a
            # definite rejection/cancellation. Never retry an ambiguous/accepted exit.
            for attempt in range(3):
                cid = base_id + (f"-r{attempt}" if attempt else "")
                prior = self.store.order(cid)
                if not prior or prior.get("status") not in {"rejected", "canceled", "expired"}:
                    payload["client_order_id"] = cid
                    break
            else:
                return "Verkauf dreimal gescheitert; bitte die Position bei Alpaca prüfen"
        result = self.send(payload, session, queued_for_open=queued_for_open)
        if side == "buy" and self.changed:
            self.store.set(f"unbracketed:{symbol}", guard)
            if guard:
                result += "; Bruchteile, den Stop überwacht der Bot selbst"
        return result

    def scope(self):
        return hashlib.sha256((self.broker.base + self.config.api_key).encode()).hexdigest()[:8]
