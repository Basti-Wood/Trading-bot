"""The Scalper's one-minute chart: today's closed bars, its levels and its fills only."""
from dataclasses import replace
from unittest.mock import Mock
import unittest

import pandas as pd

from app.candles import day_chart, scalp_trades
from app.store import StrategyStore
from app.web import create_app
from test_system import TempCase

NOW = pd.Timestamp("2026-10-15T14:00:30Z")  # 10:00:30 New York


def minute_bars(start="2026-10-15 09:25", count=40):
    index = pd.date_range(pd.Timestamp(start, tz="America/New_York"), periods=count, freq="1min").tz_convert("UTC")
    return pd.DataFrame({"open": 100., "high": 100.2, "low": 99.8, "close": 100.1, "volume": 1000.}, index=index)


class ChartTests(unittest.TestCase):
    def test_only_closed_regular_session_bars_of_today(self):
        frame = pd.concat([minute_bars("2026-10-14 15:58", 2), minute_bars()])
        data = day_chart("SPY", frame, NOW)
        times = [pd.Timestamp(b["at"]).tz_convert("America/New_York").strftime("%H:%M") for b in data["bars"]]
        self.assertEqual((times[0], times[-1]), ("09:30", "09:59"))   # pre-market and the running bar are left out
        self.assertEqual(len(data["indicators"]["vwap"]), len(data["bars"]))
        self.assertAlmostEqual(data["indicators"]["vwap"][-1], (100.2 + 99.8 + 100.1) / 3)

    def test_levels_come_from_the_scalpers_latest_row(self):
        row = {"probability": .64, "bar_at": "x", "close": 100., "target": .08, "stop": .08}
        levels = day_chart("SPY", minute_bars(), NOW, row)["levels"]
        self.assertAlmostEqual(levels["target_price"], 100.08)
        self.assertAlmostEqual(levels["stop_price"], 99.92)
        self.assertIsNone(day_chart("SPY", None, NOW, {"close": None})["levels"])

    def test_fills_include_bracket_legs_and_ignore_other_bots(self):
        orders = [{"client_order_id": "ensemble-ab12-scalp-20261015-SPY-b1", "side": "buy", "status": "filled",
                   "filled_avg_price": "100.01", "filled_at": "2026-10-15T13:50:00Z", "filled_qty": "5",
                   "legs": [{"side": "sell", "status": "filled", "filled_avg_price": "100.09", "filled_at": "2026-10-15T13:53:00Z",
                             "filled_qty": "5"}, {"side": "sell", "status": "canceled"}]},
                  {"client_order_id": "ensemble-ab12-2026-10-15-SPY-buy", "side": "buy", "status": "filled",
                   "filled_avg_price": "99", "filled_at": "2026-10-15T13:31:00Z"}]
        trades = scalp_trades(orders)
        self.assertEqual([(t["side"], t["price"]) for t in trades], [("buy", 100.01), ("sell", 100.09)])


class EndpointTests(TempCase):
    def test_scalper_chart_endpoint_is_limited_to_its_stocks_and_cached(self):
        cfg = replace(self.cfg, trading_mode="both", scalp_symbols=("SPY",))
        broker = Mock()
        broker.multi_bars.return_value = {"SPY": minute_bars(count=600)}
        broker.closed_orders.return_value = []
        client = create_app(cfg, self.store, broker_factory=lambda c: broker).test_client()
        self.assertEqual(client.get("/api/scalper/chart/QQQ").status_code, 404)
        self.assertEqual(client.get("/api/scalper/chart/bad$").status_code, 400)
        first = client.get("/api/scalper/chart/SPY")
        self.assertEqual(first.status_code, 200)
        client.get("/api/scalper/chart/SPY")
        self.assertLessEqual(broker.multi_bars.call_count, 1)
        self.assertIsNotNone(StrategyStore(self.store, "scalp").get("scalp_chart:SPY"))


if __name__ == "__main__":
    unittest.main()
