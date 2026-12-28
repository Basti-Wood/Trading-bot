"""The shared forecast model: its inputs, its honest record, its rule, and its way through engine and dashboard."""
from dataclasses import replace
import json
from pathlib import Path
import sys
from unittest.mock import Mock, patch
import unittest

import numpy as np
import pandas as pd

from app import forecast as forecasting
from app.engine import Engine
from app.forecast import FEATURES, HORIZON, MODEL, STOCKS, TREES, decide, features, history, predict, score
from app.web import create_app
from test_system import TempCase, outlook

NOW = pd.Timestamp("2026-10-15T14:00:00Z")


def walk(days=420, seed=0, usual=.015, end="2026-10-14", zone="America/New_York"):
    """Daily candles of a random walk, stamped with their exchange's midnight."""
    random = np.random.default_rng(seed)
    close = 100 * np.exp(np.cumsum(random.normal(.0003, usual, days)))
    opening = close * np.exp(random.normal(0, usual / 3, days))
    index = pd.bdate_range(end=end, periods=days, tz=zone).tz_convert("UTC")
    return pd.DataFrame({"open": opening, "high": np.maximum(opening, close) * 1.004, "low": np.minimum(opening, close) * .996,
                         "close": close, "volume": 1e6}, index=index)


def tool():
    """tools/train_forecast.py, which is no package of the app."""
    folder = str(Path(__file__).resolve().parents[1] / "tools")
    with patch.object(sys, "path", [folder, *sys.path]):
        import train_forecast
    return train_forecast


class InputTests(TempCase):
    def test_future_prices_cannot_change_past_inputs(self):
        bars, index = walk(seed=1), walk(seed=2)
        changed, changed_index = bars.copy(), index.copy()
        changed.iloc[350:, :4] *= 3
        changed_index.iloc[350:, :4] *= .5
        day = bars.index[349]
        pd.testing.assert_frame_equal(features(bars, index).loc[:day], features(changed, changed_index).loc[:day])

    def test_one_model_fits_every_currency(self):
        bars, index = walk(seed=1), walk(seed=2)
        pence = bars.copy()
        pence.iloc[:, :4] *= 100
        pd.testing.assert_frame_equal(features(bars, index), features(pence, index))

    def test_london_candles_find_the_same_day_of_the_german_index(self):
        london, berlin = walk(seed=1, zone="Europe/London"), walk(seed=2, zone="Europe/Berlin")
        self.assertNotEqual(london.index[-1], berlin.index[-1])
        table, expected = features(london, berlin), features(walk(seed=1, zone="Europe/Berlin"), berlin)
        np.testing.assert_allclose(table.to_numpy(), expected.to_numpy())

    def test_a_holiday_at_home_is_bridged_but_not_a_missing_index(self):
        bars, index = walk(seed=1), walk(seed=2)
        self.assertEqual(features(bars, index.drop(index.index[-1])).index[-1], bars.index[-1])
        with self.assertRaisesRegex(ValueError, "Vergleichsindex"):
            predict(self.cfg, "SPY", bars, index.iloc[:-10])
        with self.assertRaisesRegex(ValueError, "252 vollständige Tageskerzen"):
            predict(self.cfg, "SPY", bars.tail(200), index)
        self.assertEqual(predict(self.cfg, "SPY", bars.tail(forecasting.HISTORY), index)[0]["symbol"], "SPY")


    def test_the_index_stands_still_on_a_day_without_its_candle(self):
        bars, index = walk(seed=1), walk(seed=2)
        still = index.copy()
        still.iloc[-3, :4] = index.close.iloc[-4]
        compared = ["beta", "ahead5", "ahead20", "ahead120"]
        table = features(bars, index.drop(index.index[-3]))
        pd.testing.assert_frame_equal(table[compared], features(bars, still)[compared])
        self.assertEqual(table.m_r5.iloc[-3], table.m_r5.iloc[-4])


class ModelTests(TempCase):
    def test_file_fits_the_code(self):
        self.assertEqual(len(MODEL["typical"]), len(FEATURES))
        self.assertLess(TREES["column"].max(), len(FEATURES))
        self.assertLess(TREES["right"].max(), len(TREES["column"]))
        self.assertGreater(len(STOCKS), 400)
        self.assertNotIn("SPY", STOCKS)
        self.assertEqual(set(MODEL["miss"]["weights"]), {"std5", "std20", "std60", "std250", "span20"})
        self.assertTrue((np.diff(MODEL["miss"]["ratio"]) > 0).all())

    def test_the_fast_answer_equals_a_plain_walk_through_every_tree(self):
        rows = np.random.default_rng(0).normal(size=(25, len(FEATURES)))

        def leaf(row, node):
            while TREES["column"][node] >= 0:
                node = node + 1 if row[TREES["column"][node]] <= TREES["value"][node] else TREES["right"][node]
            return TREES["value"][node]
        np.testing.assert_allclose(score(rows), [sum(leaf(row, root) for root in TREES["root"]) for row in rows])

    def test_the_training_tool_exports_exactly_what_it_learned(self):
        training, parts = tool(), []
        for seed in range(12):
            table = features(walk(500, seed + 10), walk(500, 99))
            # The outcome follows one input, so there is something to learn.
            table["outcome"] = table.usual * HORIZON ** .5 * (table.r5 + np.random.default_rng(seed).normal(size=len(table)))
            parts.append(table.tz_localize(None).assign(symbol=f"S{seed}").reset_index(names="date"))
        data, learners = pd.concat(parts, ignore_index=True).sort_values(["date", "symbol"], ignore_index=True), []

        def learner(real=training.HistGradientBoostingRegressor, **settings):
            learners.append(real(**settings))
            return learners[-1]
        with patch.object(training, "SETTINGS", {**training.SETTINGS, "max_iter": 20, "min_samples_leaf": 50}), \
                patch.object(training, "HistGradientBoostingRegressor", learner):
            model = training.train(data, "2026-06-01")
        trees = {key: np.array(value) for key, value in model["trees"].items()}
        fresh = features(walk(500, 50), walk(500, 98))[FEATURES]
        np.testing.assert_allclose(score(fresh, trees), learners[0].predict(fresh.to_numpy()), atol=1e-4)
        self.assertGreater(np.corrcoef(score(fresh, trees), fresh.r5)[0, 1], .8)
        self.assertEqual((model["trained_through"], len(model["typical"])), ("2026-05-31", len(FEATURES)))
        self.assertRegex(model["version"], "^2026-[0-9a-f]{8}$")

    def test_the_version_changes_with_the_content(self):
        content = {key: value for key, value in MODEL.items() if key not in ("version", "stocks")}
        self.assertEqual(MODEL["version"], tool().version("2026-01-01", content))
        self.assertNotEqual(MODEL["version"], tool().version("2026-01-01", {**content, "drift": .1}))


class ForecastTests(TempCase):
    def setUp(self):
        super().setUp()
        self.bars, self.index = walk(seed=1), walk(seed=2)

    def test_price_is_the_close_plus_the_usual_rise_plus_the_edge(self):
        forecast, chart = predict(self.cfg, "SPY", self.bars, self.index)
        self.assertAlmostEqual(forecast["price"], self.bars.close.iloc[-1] * (1 + forecast["usual_return"] + forecast["edge"]))
        self.assertAlmostEqual(forecast["expected_return"], forecast["usual_return"] + forecast["edge"])
        self.assertGreater(forecast["usual_return"], 0)
        self.assertEqual(forecast["bar_at"], self.bars.index[-1].isoformat())
        self.assertEqual([d["name"] for d in forecast["drivers"]], list(forecasting.GROUPS))
        typical = float(score([MODEL["typical"]])[0]) * features(self.bars, self.index).usual.iloc[-1] * HORIZON ** .5
        self.assertAlmostEqual(sum(d["impact"] for d in forecast["drivers"]) + typical, forecast["edge"])
        self.assertEqual(forecast["score"], chart["score"])
        json.dumps([forecast, chart], allow_nan=False)

    def test_a_wild_stock_misses_by_more_and_gets_a_smaller_position(self):
        calm = predict(self.cfg, "SPY", walk(seed=1, usual=.008), self.index)[0]
        wild = predict(self.cfg, "SPY", walk(seed=1, usual=.06), self.index)[0]
        self.assertLess(calm["miss"], .03)
        self.assertEqual(calm["size"], 1)
        self.assertGreater(wild["miss"], .05)
        self.assertAlmostEqual(wild["size"], .03 / wild["miss"])
        self.assertGreater(calm["within"], wild["within"])
        wide = predict(replace(self.cfg, prediction_error_margin=.2), "SPY", walk(seed=1, usual=.06), self.index)[0]
        self.assertEqual(wide["size"], 1)
        self.assertGreater(wide["within"], .9)

    def test_the_typical_miss_learns_from_the_stock_itself_within_limits(self):
        table = features(self.bars, self.index)
        fixed = float(forecasting.expected_miss(table).iloc[-1])
        for factor, expected in ((1., 1.), (3., 1.5), (.1, .7)):
            with patch("app.forecast.expected_miss", return_value=forecasting.expected_miss(table) / factor):
                learned = forecasting.typical_miss(table, self.bars) * factor
            with self.subTest(factor=factor):
                self.assertAlmostEqual(learned / fixed, expected, delta=.35 if factor == 1 else 1e-6)

    def test_past_forecasts_use_only_what_was_known_that_day(self):
        chart = predict(self.cfg, "SPY", self.bars, self.index)[1]
        for point in chart["line"][::12]:
            day = pd.Timestamp(point["made"])
            then = predict(self.cfg, "SPY", self.bars.loc[:day], self.index.loc[:day])[0]
            self.assertAlmostEqual(then["price"], point["price"])

    def test_only_days_after_the_training_years_count_and_are_compared_with_the_real_close(self):
        self.bars, self.index = walk(600, seed=1), walk(600, seed=2)
        chart = predict(self.cfg, "SPY", self.bars, self.index)[1]
        for point in chart["line"]:
            position = self.bars.index.get_loc(pd.Timestamp(point["made"])) + HORIZON
            self.assertEqual(point["x"], position - (len(self.bars) - 90))
            self.assertEqual(point["real"], self.bars.close.iloc[position] if position < len(self.bars) else None)
            if point["real"]:  # the miss is a share of the price on the day of the forecast
                self.assertAlmostEqual(point["off"], (point["real"] - point["price"]) / self.bars.close.iloc[position - HORIZON])
        self.assertEqual([point["real"] for point in chart["line"][-HORIZON:]], [None] * HORIZON)
        year = self.bars.index[self.bars.index > pd.Timestamp(MODEL["trained_through"], tz="UTC") + pd.Timedelta(days=1)]
        self.assertEqual(chart["score"]["days"], len(year) - HORIZON)
        misses = [abs(point["off"]) for point in history(features(self.bars, self.index).tail(60), self.bars, .03)["line"] if point["real"]]
        score = history(features(self.bars, self.index).tail(60), self.bars, .03)["score"]
        self.assertAlmostEqual(score["miss"], np.mean(misses))
        self.assertAlmostEqual(score["within"], np.mean(np.array(misses) <= .03))
        tail = self.bars.close.tail(60)
        rose = (tail.shift(-HORIZON) > tail)[:-HORIZON]
        self.assertAlmostEqual(score["rose"], rose.mean())
        old = history(features(self.bars, self.index).loc[:"2025-12-30"], self.bars.loc[:"2025-12-30"], .03)
        self.assertEqual((old["score"], old["line"], len(old["bars"])), (None, [], 90))


class DecisionTests(TempCase):
    def test_buys_above_the_minimum_edge_and_sells_below_zero(self):
        cfg = Mock(prediction_error_margin=.03, prediction_min_edge=.003, trading_mode="daily")
        for answer, expected in ((.4, "BUY"), (.02, "HOLD"), (-.02, "SELL")):  # times the usual five-day move of about 3 %
            with patch("app.forecast.score", side_effect=lambda rows, answer=answer: np.full(len(rows), answer)):
                forecast = predict(cfg, "SPY", walk(seed=1), walk(seed=2))[0]
            self.assertEqual((forecast["forecast_signal"], decide(cfg, forecast, NOW)[0]), (expected, expected))

    def test_news_can_only_stop_a_purchase(self):
        for signal in ("BUY", "HOLD", "SELL"):
            for news in ("BUY", "HOLD", "SELL"):
                expected = "HOLD" if (signal, news) == ("BUY", "SELL") else signal
                self.assertEqual(decide(self.cfg, outlook(signal), NOW, news)[0], expected)

    def test_old_unclear_or_replaced_forecasts_do_nothing(self):
        for changes, reason in (({"bar_at": "2026-10-01T04:00:00Z"}, "zu alt"), ({"bar_at": "2026-10-20T04:00:00Z"}, "zu alt"),
                                ({"bar_at": None}, "zu alt"), ({"bar_at": "2026-10-14"}, "unklar"), ({"model_version": "old"}, "Neues Modell"),
                                ({"min_edge": .001}, "neue Einstellungen"), ({"margin": .05}, "neue Einstellungen")):
            for signal in ("BUY", "SELL"):
                action, why = decide(self.cfg, {**outlook(signal), **changes}, NOW)
                self.assertEqual(action, "HOLD")
                self.assertIn(reason, why)


class IntegrationTests(TempCase):
    def test_engine_makes_forecasts_while_entries_are_paused_and_one_bad_stock_stops_no_other(self):
        cfg = replace(self.cfg, symbols=("AAA", "BAD", "CCC"))
        engine, broker = Engine(cfg, self.store), Mock()
        frames = {"SPY": walk(seed=9), "AAA": walk(seed=1), "BAD": walk(60), "CCC": walk(seed=3)}
        broker.bars.side_effect = lambda symbol: frames[symbol]
        with patch("app.engine.Alpaca", return_value=broker):
            engine.forecast_tick(["AAA", "BAD", "CCC"], "2026-10-15")
            engine.forecast_thread.join(20)
            engine.forecast_tick(["AAA", "CCC"], "2026-10-15")  # fresh for half an hour
        self.assertEqual([c.args[0] for c in broker.bars.call_args_list], ["SPY", "AAA", "BAD", "CCC"])
        self.assertFalse(self.store.get("entries_enabled"))
        self.assertTrue(self.store.get("prediction:AAA") and self.store.get("prediction:CCC"))
        self.assertIsNone(self.store.get("prediction:BAD"))
        client = create_app(cfg, self.store).test_client()
        state = client.get("/api/state").get_json()
        self.assertEqual(state["model"], {key: MODEL[key] for key in ("version", "horizon", "trained_through")})
        self.assertIn("252 vollständige Tageskerzen", state["symbols"][1]["error"])
        self.assertEqual((state["settings"]["prediction_error_margin"], state["settings"]["prediction_stop_loss"]), (.03, .15))
        chart = client.get("/api/predictions/alpaca/AAA").get_json()
        self.assertEqual((len(chart["bars"]), chart["horizon"], chart["margin"]), (90, HORIZON, .03))
        self.assertEqual(client.get("/api/predictions/alpaca/BAD").status_code, 404)
        self.assertEqual(client.get("/api/predictions/trading212/AAA").status_code, 404)
        self.assertEqual(client.get("/api/predictions/alpaca/a%20b").status_code, 404)


if __name__ == "__main__":
    unittest.main()
