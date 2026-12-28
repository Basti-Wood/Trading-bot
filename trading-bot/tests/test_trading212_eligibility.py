"""Listing discovery must match what can actually be traded, and the diagnosis must say what is missing."""
import time
from unittest.mock import Mock

from app.trading212 import resolve_mappings, Trading212
from app.trading212_engine import context
from app.web import create_app
from test_system import outlook
from test_trading212 import Fixture, EngineFixture, instrument, SPEC, TICKER, NOW


class ListingResolutionTests(Fixture):
    def test_absent_ticker_resolves_only_to_one_matching_listing(self):
        actual = {**instrument(), "ticker": "SIEMENSd_EQ"}
        result = resolve_mappings({TICKER: SPEC}, {actual["ticker"]: actual})
        self.assertEqual(result["specs"], {"SIEMENSd_EQ": SPEC})
        self.assertEqual(result["aliases"], {TICKER: "SIEMENSd_EQ"})
        self.assertEqual(result["errors"], {})

    def test_exact_ticker_takes_precedence_over_other_matching_listings(self):
        result = resolve_mappings({TICKER: SPEC}, {TICKER: instrument(), "ALTd_EQ": {**instrument(), "ticker": "ALTd_EQ"}})
        self.assertEqual(result["specs"], {TICKER: SPEC})
        self.assertEqual(result["aliases"], {})

    def test_us_wrong_currency_type_isin_or_exchange_cannot_resolve_a_missing_ticker(self):
        cases = [
            {"ticker": "SIE_US_EQ"}, {"currencyCode": "USD"}, {"type": "CFD"}, {"isin": "DE0007164600"},
            {"schedule": {"mic": "XNYS", "exchange": "NYSE"}},
            {"schedule": {"mic": "XETR", "exchange": "unknown", "mic_source": "mapping"}},
        ]
        for changes in cases:
            item = {**instrument(), "ticker": "OTHERd_EQ", **changes}
            result = resolve_mappings({TICKER: SPEC}, {item["ticker"]: item})
            self.assertEqual(result["specs"], {}, changes)
            self.assertIn(TICKER, result["errors"])

    def test_ambiguous_candidates_and_existing_ownership_require_review(self):
        items = {name: {**instrument(), "ticker": name} for name in ("NEWd_EQ", "ALTd_EQ")}
        result = resolve_mappings({TICKER: SPEC}, items)
        self.assertEqual(result["specs"], {})
        self.assertIn("2 matching", result["errors"][TICKER])
        result = resolve_mappings({TICKER: SPEC}, {"NEWd_EQ": items["NEWd_EQ"]}, {TICKER})
        self.assertEqual(result["specs"], {})
        self.assertIn("reconcile existing", result["errors"][TICKER])

    def test_missing_listings_do_not_remove_valid_stocks(self):
        result = resolve_mappings({TICKER: SPEC, "MISSINGd_EQ": {**SPEC, "isin": "DE0007100000"}}, {TICKER: instrument()})
        self.assertEqual(result["specs"], {TICKER: SPEC})
        self.assertEqual(list(result["errors"]), ["MISSINGd_EQ"])

    def test_a_duplicate_alias_does_not_replace_a_directly_configured_ticker(self):
        actual = "NEWd_EQ"
        result = resolve_mappings({TICKER: SPEC, actual: SPEC}, {actual: {**instrument(), "ticker": actual}})
        self.assertEqual(result["specs"], {actual: SPEC})
        self.assertEqual(result["aliases"], {})
        self.assertEqual(list(result["errors"]), [TICKER])

    def test_us_exchanges_are_excluded_instead_of_reported_as_unknown(self):
        broker = Trading212(self.cfg)
        exchanges = [{"name": name, "workingSchedules": [{"id": i}]} for i, name in enumerate(
            ("NYSE", "NASDAQ", "OTC Markets", "London Stock Exchange NON-ISA", "Unrecognised exchange"))]
        broker.cached = Mock(side_effect=lambda path, _: [] if path.endswith("instruments") else exchanges)
        broker.metadata()
        self.assertEqual(broker.unknown_exchanges, ["Unrecognised exchange"])

    def test_an_unknown_name_cannot_make_a_us_mic_trade_on_trading212(self):
        spec = {**SPEC, "mic": "XNYS"}
        item = {**instrument(), "schedule": {"mic": "XNYS", "exchange": "Unrecognised exchange"}}
        self.assertEqual(resolve_mappings({TICKER: spec}, {TICKER: item})["specs"], {})
        broker = Trading212(self.cfg)
        broker.metadata = Mock(return_value={TICKER: item})
        broker.request = Mock()
        with self.assertRaisesRegex(Exception, "verified non-US"):
            broker.submit(TICKER, "buy", 1, kind="market")
        broker.request.assert_not_called()


class NativeTickerExecutionTests(EngineFixture):
    def test_orders_and_ownership_use_the_verified_native_ticker(self):
        actual = "SIEMENSd_EQ"
        item = {**instrument(), "ticker": actual}
        self.broker.metadata.return_value = {actual: item}
        self.broker.instrument.return_value = item
        result = self.engine.store.get("loop_results:trend_v1")
        result["symbols"][actual] = result["symbols"].pop(TICKER)
        self.engine.store.set("loop_results:trend_v1", result)
        self.engine.cycle(NOW)
        self.assertEqual(self.broker.submit.call_args.args[0], actual)
        self.assertEqual(self.engine.store.orders()[0]["symbol"], actual)
        self.assertEqual(self.engine.store.owner(actual), "loop")
        self.assertIsNone(self.engine.store.owner(TICKER))
        self.assertEqual(self.engine.store.get("mapping_resolution")["aliases"], {TICKER: actual})
        self.assertEqual(self.store.orders(), [])

    def test_a_renamed_holding_is_not_automatically_adopted_after_a_flat_observation(self):
        actual = "SIEMENSd_EQ"
        self.filled_position()
        self.broker.positions.return_value[0]["symbol"] = actual
        self.broker.metadata.return_value = {actual: {**instrument(), "ticker": actual}}
        self.engine.store.set(f"flat_observed:{TICKER}", time.time() - 31)
        self.engine.cycle(NOW)
        resolution = self.engine.store.get("mapping_resolution")
        self.assertEqual(resolution["specs"], {})
        self.assertIn("reconcile existing", resolution["errors"][TICKER])
        self.assertIsNone(self.engine.store.owner(actual))
        self.broker.submit.assert_not_called()


class DiagnosticDetailTests(EngineFixture):
    def test_failed_computations_are_reported_separately_from_red_tests(self):
        self.engine.store.set("loop_strategies", self.engine.source.get("loop_strategies"))
        self.engine.store.set("loop_results:trend_v1", {})
        self.engine.store.set("loop_error:trend_v1", {"message": "worker timed out"})
        client = create_app(self.cfg, self.store).test_client()
        state = client.get("/api/state").get_json()["trading212"]
        tests = state["loop"]["tests"]
        self.assertEqual(tests[0]["status"], "error")
        self.assertEqual(tests[0]["tested"], 0)
        self.assertEqual(tests[0]["error"], "worker timed out")
        step = next(s for s in state["diagnosis"] if s["step"] == "Trading-Loop")
        self.assertIn("worker timed out", step["detail"])

    def test_missing_forecasts_or_orders_are_a_waiting_state(self):
        daily = context(self.cfg, "daily")[1]
        def steps():
            state = create_app(self.cfg, self.store).test_client().get("/api/state").get_json()["trading212"]
            return {s["step"]: s for s in state["diagnosis"]}
        daily.set("stocks", [{"symbol": TICKER, "signal": "HOLD", "forecast": {"reason": "Wartet auf die erste Prognose"}}])
        self.assertEqual((steps()["Prognosen"]["ok"], steps()["Orders"]["ok"]), (None, None))
        self.assertIn("0 von 1 Werten", steps()["Prognosen"]["detail"])
        daily.set("stocks", [{"symbol": TICKER, "signal": "BUY", "forecast": outlook("BUY", TICKER)}])
        self.assertTrue(steps()["Prognosen"]["ok"])
        self.assertIn(f"1 von 1 Werten, Kaufsignal heute: {TICKER}", steps()["Prognosen"]["detail"])
