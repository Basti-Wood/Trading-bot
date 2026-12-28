from dataclasses import replace
import json
from unittest.mock import Mock, patch

import pandas as pd

from app.broker import BrokerError
from app.trading212 import Trading212, YahooData
from app.trading212_engine import context, source_signature, Trading212Engine
from app.web import create_app
from test_forecast import walk
from test_system import outlook
from test_trading212 import EngineFixture, Fixture, NOW, TICKER, SPEC, remote, instrument
from test_broker_routing import yahoo_chart


class PredictionExecutionTests(EngineFixture):
    def setUp(self):
        super().setUp()
        self.engine.store.set("entries_enabled", False)
        self.engine.daily.set("entries_enabled", True)
        self.forecast()

    def forecast(self, signal="BUY", **changes):
        self.engine.daily.set(f"prediction:{TICKER}", outlook(signal, TICKER, **{
            "bar_at": "2026-10-21T22:00:00Z", "target_session": "2026-10-23", "market_timezone": "Europe/Berlin",
            "source_signature": source_signature(self.cfg, SPEC), **changes}))

    def daily_position(self, qty=3, actual=3):
        self.engine.daily.reserve_order("daily-entry", {"symbol": TICKER, "side": "buy", "type": "limit", "qty": qty,
            "filled_qty": qty, "status": "filled", "position_generation": "legacy"})
        self.engine.daily.set(f"owned:{TICKER}", True)
        self.broker.positions.return_value = [{"symbol": TICKER, "qty": actual, "available_qty": actual,
            "avg_entry_price": 100, "current_price": 101, "market_value": actual * 101, "unrealized_pl": actual,
            "currency": "EUR", "instrument_currency": "EUR"}]

    def test_forecasts_can_buy_without_any_active_loop_version(self):
        self.engine.source.set("loop_strategies", {})
        self.engine.cycle(NOW)
        self.broker.submit.assert_called_once()
        self.assertEqual(self.broker.submit.call_args.args, (TICKER, "buy", 3))  # 1 % risk at a 15 % stop
        self.assertEqual(self.engine.store.owner(TICKER), "daily")
        self.assertEqual(self.engine.store.orders()[0]["strategy"], "daily")
        self.assertEqual(self.store.orders(), [])

    def test_alpaca_setup_and_us_market_state_do_not_gate_european_predictions(self):
        self.engine.config = replace(self.cfg, api_key="", api_secret="")
        self.store.set("account", {"market_open": True, "cash": 999999})
        self.engine.cycle(NOW)
        self.broker.submit.assert_called_once()
        self.assertEqual(self.broker.submit.call_args.args[0], TICKER)
        self.assertEqual(self.store.get("account")["cash"], 999999)

    def test_a_small_edge_or_a_replaced_model_cannot_buy(self):
        for changes, reason in (({"signal": "HOLD"}, "Vorsprung zum Markt zu klein"), ({"model_version": "old"}, "Neues Modell"),
                                ({"bar_at": "2026-10-10T22:00:00Z"}, "zu alt")):
            self.forecast(**changes)
            self.engine.cycle(NOW)
            self.assertIn(reason, self.engine.daily.get("stocks")[0]["reason"])
        self.broker.submit.assert_not_called()

    def test_imprecise_forecasts_buy_less(self):
        self.forecast(size=.5)  # usually misses by twice the allowed margin
        self.engine.cycle(NOW)
        self.assertEqual(self.engine.daily.get(f"sizing:{TICKER}")["binding"], "Fehlergrenze der Prognose")

    def test_the_strongest_forecast_buys_first_and_only_the_loss_limit_ends_a_position_early(self):
        self.assertEqual(self.engine.stop_fraction("daily", {}), .15)
        self.daily_position()
        self.broker.positions.return_value[0]["current_price"] = 120  # 20 % up: no fixed target any more
        self.engine.cycle(NOW)
        self.assertEqual(self.engine.daily.get("stocks")[0]["action"], "HOLD")
        self.assertEqual(self.broker.submit.call_args.kwargs, {"kind": "stop", "price": 85.})

    def test_losing_streak_pauses_this_book_only(self):
        from app import streak
        for symbol in ("A", "B", "C"):
            streak.remember(self.engine.daily, {"symbol": symbol, "unrealized_pl": -5, "market_value": 95})
            streak.closed(self.engine.daily, symbol)
        self.engine.cycle(NOW)
        self.broker.submit.assert_not_called()
        self.assertIn("Verlust-Trades", self.engine.daily.get("stocks")[0]["reason"])

    def test_sizing_decision_is_recorded_per_stock(self):
        self.engine.cycle(NOW)
        plan = self.engine.daily.get(f"sizing:{TICKER}")
        self.assertIn(plan["binding"], plan["limits"])
        self.assertGreater(plan["amount"], 0)

    def test_mapping_changes_invalidate_existing_forecasts(self):
        self.mapping.write_text(json.dumps({TICKER: {**SPEC, "yahoo": "OTHER.DE"}}))
        self.engine.cycle(NOW)
        self.broker.submit.assert_not_called()
        self.assertIn("Zuordnung geändert", self.engine.daily.get(f"forecast:{TICKER}")["reason"])

    def test_each_book_has_a_separate_capital_share(self):
        # The scalper's weight does not count here: it trades on Alpaca only.
        self.store.set("allocation", {"weights": {"trend": 0, "daily": 20, "loop": 80, "scalp": 100}})
        self.engine.cycle(NOW)
        self.assertEqual(self.broker.submit.call_args.args[2], 1)
        self.assertAlmostEqual(self.engine.share("loop"), .8)

    def test_closed_european_exchange_never_creates_a_buy(self):
        self.broker.session_for.return_value["open"] = False
        self.engine.cycle(NOW)
        self.broker.submit.assert_not_called()
        self.data.quote.assert_not_called()

    def test_paused_daily_book_still_protects_only_its_confirmed_shares(self):
        self.daily_position(qty=3, actual=8)
        self.engine.daily.set("entries_enabled", False)
        self.engine.cycle(NOW)
        self.assertEqual(self.broker.submit.call_args.args, (TICKER, "sell", 3.))
        self.assertEqual(self.broker.submit.call_args.kwargs["kind"], "stop")
        self.assertFalse(self.engine.store.get(f"owned:{TICKER}", False))

    def test_loop_cannot_adopt_or_sell_a_prediction_position(self):
        self.daily_position()
        self.engine.store.set("entries_enabled", True)
        self.engine.cycle(NOW)
        self.assertEqual(self.engine.store.owner(TICKER), "daily")
        loop_row = self.engine.store.get(f"forecast:{TICKER}")
        self.assertEqual(loop_row["action"], "WAIT")
        self.assertIn("gehören dem Prediction-Bot", loop_row["reason"])

    def test_daily_exit_survives_a_forecast_change_while_stop_is_canceled(self):
        self.daily_position()
        self.forecast("SELL")
        self.engine.daily.reserve_order("daily-stop", {"symbol": TICKER, "side": "sell", "type": "stop", "qty": 3,
            "filled_qty": 0, "status": "new", "broker_id": "stop", "position_generation": "legacy"})
        stop = Trading212.normalize_order(remote(oid="stop", side="SELL", kind="STOP"))
        self.broker.open_orders.return_value = [stop]
        self.engine.cycle(NOW)
        self.broker.cancel.assert_called_once_with("stop")
        self.broker.submit.assert_not_called()
        self.forecast()  # Now bullish, but the initiated exit must complete.
        self.broker.open_orders.return_value = []
        self.broker.order.return_value = {**stop, "status": "canceled"}
        self.engine.cycle(NOW)
        self.assertEqual(self.broker.submit.call_args.args, (TICKER, "sell", 3.))
        self.assertEqual(self.broker.submit.call_args.kwargs["kind"], "market")

    def test_loop_and_predictions_get_turns_without_duplicate_symbol_ownership(self):
        self.engine.store.set("entries_enabled", True)
        self.broker.submit.side_effect = [BrokerError("definite rejection", 422), Trading212.normalize_order(remote())]
        self.engine.cycle(NOW)
        self.assertIsNone(self.engine.store.owner(TICKER))
        self.engine.cycle(NOW)
        self.assertEqual(self.engine.store.owner(TICKER), "daily")
        self.assertEqual(self.broker.submit.call_count, 2)


class PredictionPipelineTests(EngineFixture):
    def tick(self, frames, specs=None):
        self.data.bars.side_effect = lambda item, spec, now: frames[item["ticker"]]
        self.broker.instrument.side_effect = lambda ticker: instrument(ticker)
        Trading212Engine.signals_tick(self.engine, NOW, specs or {ticker: SPEC for ticker in frames})
        self.engine.signals_thread.join(timeout=20)
        if self.engine.loop_thread:
            self.engine.loop_thread.join(timeout=5)

    def candles(self, seed=0):
        frame = walk(420, seed)
        frame.index = pd.bdate_range(end="2026-10-22", periods=len(frame), tz="Europe/Berlin").tz_convert("UTC")
        frame.attrs["market_timezone"] = "Europe/Berlin"
        return frame

    def test_every_listing_gets_its_forecast_and_chart_measured_against_the_european_index(self):
        index = self.cfg.trading212_benchmark
        frames = {TICKER: self.candles(1), index: self.candles(2), "NEWd_EQ": self.candles(3).tail(100)}
        self.tick(frames)
        forecast = self.engine.daily.get(f"prediction:{TICKER}")
        self.assertEqual((forecast["target_session"], forecast["market_timezone"]), ("2026-10-23", "Europe/Berlin"))
        self.assertEqual(forecast["source_signature"], source_signature(self.cfg, SPEC))
        self.assertEqual(len(self.engine.daily.get(f"prediction_chart:{TICKER}")["bars"]), 90)
        # One listing with too little history gets a reason, not a forecast, and does not stop the others.
        self.assertIsNone(self.engine.daily.get("prediction:NEWd_EQ"))
        self.assertIn("252 vollständige Tageskerzen", self.engine.prediction("NEWd_EQ", NOW)["reason"])
        self.assertIsNone(self.store.get(f"prediction:{TICKER}"))  # Alpaca's journal stays untouched.

    def test_a_renamed_index_is_still_found(self):
        self.engine.store.set("mapping_resolution", {"aliases": {self.cfg.trading212_benchmark: "NEW1d_EQ"}})
        self.tick({TICKER: self.candles(1), "NEW1d_EQ": self.candles(2)})
        self.assertTrue(self.engine.daily.get(f"prediction:{TICKER}"))

    def test_without_the_index_there_is_no_forecast_but_a_reason(self):
        self.tick({TICKER: self.candles(1)})
        self.assertIsNone(self.engine.daily.get(f"prediction:{TICKER}"))
        choice = self.engine.prediction(TICKER, NOW)
        self.assertEqual(choice["signal"], "HOLD")
        self.assertIn(self.cfg.trading212_benchmark, choice["reason"])

    def test_a_failing_loop_strategy_does_not_prevent_forecasts(self):
        self.engine.store.set("loop_strategies", self.engine.source.get("loop_strategies"))
        with patch("app.trading212_engine.loop.evaluate", side_effect=BrokerError("one bad strategy")):
            self.tick({TICKER: self.candles(1), self.cfg.trading212_benchmark: self.candles(2)})
        self.assertTrue(self.engine.daily.get(f"prediction:{TICKER}"))
        self.assertIn("one bad strategy", self.engine.store.get("loop_error:trend_v1")["message"])


class PredictionControlTests(Fixture):
    def client(self):
        cfg = replace(self.cfg, api_key="", api_secret="")
        app = create_app(cfg, self.store)
        return cfg, app.test_client()

    def test_prediction_switch_is_independent_of_alpaca_and_loop_activation(self):
        cfg, client = self.client()
        response = client.post("/api/trading212/control", json={"action": "resume", "strategy": "daily"},
                               headers={"X-Bot-Control": "dashboard"})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(context(cfg, "daily")[1].get("entries_enabled"))
        self.assertFalse(context(cfg)[1].get("entries_enabled", False))

    def test_top_control_can_enable_available_trading212_when_alpaca_is_unconfigured(self):
        cfg, client = self.client()
        response = client.post("/api/control", json={"action": "resume"}, headers={"X-Bot-Control": "dashboard"})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(context(cfg, "daily")[1].get("entries_enabled"))
        self.assertFalse(self.store.get("entries_enabled", False))

    def test_pause_all_reaches_daily_and_loop_without_disabling_protection(self):
        cfg, client = self.client()
        for mode in ("daily", "loop"):
            context(cfg, mode)[1].set("entries_enabled", True)
        response = client.post("/api/control", json={"action": "pause"}, headers={"X-Bot-Control": "dashboard"})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(all(not context(cfg, mode)[1].get("entries_enabled") for mode in ("daily", "loop")))

    def test_state_reports_independent_budgets(self):
        _, client = self.client()
        state = client.get("/api/state").get_json()["trading212"]
        self.assertEqual(state["prediction"]["share"], .5)
        self.assertEqual(state["loop"]["share"], .5)
        self.assertIn("parallel", state["execution_policy"])


class SourceIdentityTests(Fixture):
    def test_same_exchange_and_currency_cannot_mask_the_wrong_stock(self):
        data = YahooData(self.cfg)
        body = yahoo_chart()
        body["chart"]["result"][0]["meta"]["symbol"] = "SAP.DE"
        data.chart = Mock(return_value=body["chart"]["result"][0])
        with self.assertRaisesRegex(BrokerError, "symbol"):
            data.quote(instrument(), SPEC, pd.Timestamp("2026-10-23T12:00Z"))

    def test_an_unknown_instrument_type_is_not_accepted_as_equity(self):
        data = YahooData(self.cfg)
        body = yahoo_chart(kind="MUTUALFUND")
        data.chart = Mock(return_value=body["chart"]["result"][0])
        with self.assertRaises(BrokerError):
            data.bars(instrument(), SPEC, pd.Timestamp("2026-10-23T12:00Z"))
