"""Scalper: labels follow the bracket, the morning test gates buying, and the engine enters and exits."""
from dataclasses import replace
from unittest.mock import Mock
import unittest

import numpy as np
import pandas as pd

from app import scalper
from app.config import Config
from app.store import StrategyStore
from test_system import TempCase


def session_bars(days=14, seed=1, pattern=False):
    """Regular-session one-minute bars; with pattern, a jump of 0.3 % is followed by a further rise."""
    rng = np.random.default_rng(seed)
    frames = []
    for day in pd.bdate_range("2026-10-01", periods=days):
        index = pd.date_range(pd.Timestamp(f"{day.date()} 09:30", tz="America/New_York"), periods=390, freq="1min").tz_convert("UTC")
        steps = rng.normal(0, .0008, 390)
        if pattern:
            for i in range(20, 380, 25):
                steps[i] = .003                    # visible jump ...
                steps[i + 1:i + 6] = .0015         # ... and the move that follows it
        close = 100 * np.exp(np.cumsum(steps))
        opens = np.r_[close[0], close[:-1]]
        frames.append(pd.DataFrame({"open": opens, "high": np.maximum(opens, close) + .01, "low": np.minimum(opens, close) - .01,
                                    "close": close, "volume": 1000.}, index=index))
    return pd.concat(frames)


class ModelTests(unittest.TestCase):
    cfg = Config(scalp_min_profit=.05, scalp_atr_mult=0., scalp_cost=.02, scalp_horizon=5)

    def frame(self, closes, highs=None, lows=None):
        index = pd.date_range(pd.Timestamp("2026-10-01 10:00", tz="America/New_York"), periods=len(closes), freq="1min").tz_convert("UTC")
        closes = np.asarray(closes, dtype=float)
        bars = pd.DataFrame({"open": closes, "high": highs if highs is not None else closes, "low": lows if lows is not None else closes,
                             "close": closes, "volume": 1.}, index=index)
        return scalper.features(bars)

    def test_take_profit_first_wins_and_costs_are_paid(self):
        frame = self.frame([100, 100.02, 100.06, 99.9, 99.9, 99.9, 99.9])
        won, result = scalper.outcomes(self.cfg, frame)
        self.assertTrue(won[0])
        self.assertAlmostEqual(result[0], .05 - .02)

    def test_stop_first_or_both_in_one_bar_is_a_loss(self):
        frame = self.frame([100, 99.94, 100.2, 100.2, 100.2, 100.2])
        won, result = scalper.outcomes(self.cfg, frame)
        self.assertFalse(won[0])
        self.assertAlmostEqual(result[0], -.05 - .02)
        both = self.frame([100, 100, 100], highs=[100, 100.1, 100], lows=[100, 99.9, 100])
        self.assertFalse(scalper.outcomes(self.cfg, both)[0][0])

    def test_no_level_closes_at_the_end_of_the_hold_time(self):
        frame = self.frame([100, 100.01, 100.02, 100.03, 100.02, 100.01, 99.99, 99.98])
        _, result = scalper.outcomes(self.cfg, frame)
        self.assertAlmostEqual(result[0], .01 - .02)  # close five bars later minus costs

    def test_a_real_pattern_passes_the_test_and_noise_does_not(self):
        cfg = Config(scalp_min_profit=.05, scalp_atr_mult=0., scalp_cost=.01, scalp_horizon=5, scalp_min_probability=.6)
        found = scalper.train(cfg, session_bars(pattern=True))
        self.assertTrue(found["tradable"], found["reason"])
        self.assertGreater(found["validation"]["avg_cents"], 0)
        noise = scalper.train(replace(cfg, scalp_cost=.03), session_bars(seed=7))
        self.assertFalse(noise["tradable"])

    def test_too_little_history_is_reported_not_traded(self):
        with self.assertRaisesRegex(ValueError, "sessions"):
            scalper.train(self.cfg, session_bars(days=4))


class EngineTests(TempCase):
    def setUp(self):
        super().setUp()
        self.cfg = replace(self.cfg, trading_mode="scalp", coordinated=True, scalp_symbols=("AAA",))
        self.store.set("allocation", {"capital_fraction": 1, "capital_cap": 0, "weights": {"trend": 0, "scalp": 100}})
        self.broker = Mock(base="paper")
        self.broker.account.return_value = {"status": "ACTIVE", "equity": "10000", "last_equity": "10000",
                                            "cash": "10000", "buying_power": "10000"}
        self.broker.quote.return_value = (99.99, 100.)
        self.broker.asset.return_value = {"tradable": True, "status": "active", "fractionable": True}
        self.broker.submit.return_value = {"id": "accepted", "status": "new", "filled_qty": "0"}
        self.engine = scalper.ScalpEngine(self.cfg, StrategyStore(self.store, "scalp"), broker=self.broker)
        self.engine.train_tick = self.engine.data_tick = Mock()
        self.engine.store.set("entries_enabled", True)
        self.now = pd.Timestamp("2026-10-15T15:00:30Z")  # 11:00 New York

    def snapshot(self, positions=(), orders=(), now=None):
        clock = {"timestamp": (now or self.now).isoformat(), "next_close": "2026-10-15T20:00:00Z", "is_open": True}
        return (self.broker.account(), clock, list(positions), list(orders), True)

    def signal(self, probability=.7):
        self.engine.latest = {"AAA": {"probability": probability, "bar_at": (self.now - pd.Timedelta(seconds=90)).isoformat(),
                                      "close": 100., "target": .10, "stop": .10}}

    def test_confident_signal_buys_with_a_bracket_from_the_ask(self):
        self.signal()
        self.engine.cycle(self.snapshot())
        payload = self.broker.submit.call_args.args[0]
        self.assertEqual(payload["order_class"], "bracket")
        self.assertEqual(payload["take_profit"]["limit_price"], "100.10")
        self.assertEqual(payload["stop_loss"]["stop_price"], "99.90")
        self.assertIn("-scalp-", payload["client_order_id"])
        self.assertTrue(self.engine.store.get("scalp_position:AAA")["started_at"])

    def test_weak_signal_wide_spread_or_late_session_do_not_buy(self):
        self.signal(.55)
        self.engine.cycle(self.snapshot())
        self.signal()
        self.broker.quote.return_value = (99.90, 100.)  # spread 10 ¢ > half the 10 ¢ target
        self.engine.cycle(self.snapshot())
        self.broker.quote.return_value = (99.99, 100.)
        late = pd.Timestamp("2026-10-15T19:45:30Z")
        self.engine.latest["AAA"]["bar_at"] = (late - pd.Timedelta(seconds=90)).isoformat()
        self.engine.cycle(self.snapshot(now=late))
        self.broker.submit.assert_not_called()
        reasons = {r["symbol"]: r["reason"] for r in self.engine.store.get("scalp_rows")}
        self.assertIn("09:45", reasons["AAA"])

    def test_hold_time_and_close_force_an_exit(self):
        self.engine.store.set("owned:AAA", True)
        self.engine.store.set("scalp_position:AAA", {"started_at": (self.now - pd.Timedelta(minutes=12)).isoformat()})
        position = {"symbol": "AAA", "qty": "10", "market_value": "1000", "unrealized_pl": "1", "unrealized_plpc": ".001"}
        self.engine.cycle(self.snapshot(positions=[position]), phase="risk")
        payload = self.broker.submit.call_args.args[0]
        self.assertEqual((payload["side"], payload["type"]), ("sell", "market"))

    def test_a_day_without_any_data_is_retried_and_a_restart_trains_at_once(self):
        engine = scalper.ScalpEngine(self.cfg, StrategyStore(self.store, "scalp"), broker=self.broker)
        self.broker.multi_bars.side_effect = ConnectionError("Alpaca unreachable")
        engine.train_tick("2026-10-15")
        engine.train_thread.join(5)
        self.assertIsNone(engine.model_day)
        self.assertEqual(engine.store.get("training")["status"], "failed")
        engine.last_training = 0  # ten minutes later
        self.broker.multi_bars.side_effect = None
        self.broker.multi_bars.return_value = {"AAA": session_bars(days=12)}
        engine.train_tick("2026-10-15")
        engine.train_thread.join(30)
        self.assertEqual(engine.model_day, "2026-10-15")
        self.assertEqual(engine.store.get("training")["status"], "complete")
        restarted = scalper.ScalpEngine(self.cfg, StrategyStore(self.store, "scalp"), broker=self.broker)
        restarted.train_tick("2026-10-15")
        self.assertIsNotNone(restarted.train_thread)
        restarted.train_thread.join(30)

    def test_an_unfilled_buy_is_canceled_after_a_minute(self):
        self.signal()
        self.engine.cycle(self.snapshot())
        cid = self.broker.submit.call_args.args[0]["client_order_id"]
        order = {"id": "o1", "symbol": "AAA", "side": "buy", "status": "new", "client_order_id": cid,
                 "submitted_at": (self.now - pd.Timedelta(seconds=90)).isoformat()}
        self.engine.cycle(self.snapshot(orders=[order]), phase="risk")
        self.broker.cancel.assert_called_once_with("o1")


if __name__ == "__main__":
    unittest.main()
