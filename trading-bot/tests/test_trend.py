"""Trend-Bot: one rule on both brokers, run through the real engines against in-memory accounts."""
from dataclasses import replace
import json
import unittest
from unittest.mock import Mock

import numpy as np
import pandas as pd

from app import trend
from app.allocation import free_money, validate
from app.broker import BrokerError
from app.portfolio import PortfolioEngine
from app.trading212_engine import Trading212Engine
from app.web import create_app
from fake_brokers import FakeAlpaca, FakeCandles, FakeTrading212, candles
from test_loop import make_loop_dir
from test_system import TempCase

SP, NDX = trend.ALPACA
HEADERS = {"X-Bot-Control": "dashboard"}
XETRA = {ticker: spec for funds in trend.XETRA.values() for ticker, spec in funds.items()}


class RuleTests(unittest.TestCase):
    def plan(self, up=(True, True), lots=None, capital=10000, cash=10000, funds=trend.ALPACA, **options):
        signals = {i: {"up": u, "distance": .05 if u else -.05} for i, u in zip(funds, up)}
        return trend.plan(funds, signals, lots or {}, capital, cash, **options)

    def test_the_state_changes_only_outside_the_two_percent_band(self):
        close = pd.Series([100.] * 200 + [101.9, 102.1, 99, 98.2, 97, 101])
        up, average = trend.states(close)
        self.assertEqual(list(up[200:]), [False, True, True, True, False, False])
        self.assertFalse(up[:200].any())  # No average, no position.
        self.assertTrue(average[:199].isna().all())

    def test_a_signal_never_uses_later_candles(self):
        close = 100 * np.exp(np.cumsum(np.random.default_rng(7).normal(.0002, .012, 900)))
        frame, up = candles(close, "2026-10-14"), trend.states(pd.Series(close))[0]
        self.assertGreater((up != up.shift()).sum(), 4)
        for k in (200, 201, 333, 512, 700, 900):
            result = trend.signal(frame.iloc[:k])
            self.assertEqual((result["up"], result["close"]), (up[k - 1], close[k - 1]))
        self.assertIsNone(trend.signal(frame.iloc[:199]))

    def test_signal_names_the_day_the_thresholds_and_a_bounded_chart(self):
        frame = candles([100.] * 300 + [110.] * 5, "2026-10-14", target="2026-10-15")
        result = trend.signal(frame)
        self.assertEqual((result["up"], result["since"], result["bar_day"], result["target_session"]),
                         (True, "2026-10-08", "2026-10-14", "2026-10-15"))
        self.assertAlmostEqual(result["buy_above"], result["average"] * 1.02)
        self.assertAlmostEqual(result["sell_below"], result["average"] * .98)
        self.assertEqual((len(result["chart"]["bars"]), len(result["chart"]["average"])), (trend.CHART_BARS,) * 2)

    def test_each_index_gets_half_and_the_second_only_what_is_left(self):
        rows = self.plan()
        self.assertEqual([(r["buy"][0], r["amount"]) for r in rows], [("VOO", 4900), ("QQQM", 4900)])
        short = self.plan(cash=6000)
        self.assertEqual((short[0]["amount"], short[1]["buy"]), (4900, []))  # 1,100 left is under a quarter of the slot.
        self.assertIn("Zu wenig freies Geld", short[1]["reason"])

    def test_a_partly_filled_slot_is_topped_up_with_another_fund(self):
        row = self.plan(lots={"VOO": 2000})[0]
        self.assertEqual((row["buy"], row["amount"], row["held"]), (["SPYM", "IVV"], 2900, ["VOO"]))
        self.assertEqual(self.plan(lots={"VOO": 4000})[0]["buy"], [])  # Close enough: positions are never re-sized.
        self.assertEqual(self.plan(lots={"VOO": 9000})[0]["sell"], [])

    def test_only_a_known_downtrend_sells(self):
        down, up = self.plan((False, True), {"VOO": 4900, "SPYM": 100, "QQQM": 4900})
        self.assertEqual((down["sell"], up["sell"]), (["VOO", "SPYM"], []))
        unknown = self.plan((None, True), {"VOO": 4900})[0]
        self.assertEqual((unknown["sell"], unknown["buy"]), ([], []))
        self.assertEqual(self.plan((False, False), {"VOO": 4900}, capital=0)[0]["sell"], ["VOO"])  # Also with weight 0.

    def test_always_invested_ignores_the_trend_and_missing_signals(self):
        rows = self.plan((False, None), always=True)
        self.assertEqual([r["buy"][0] for r in rows], ["VOO", "QQQM"])
        self.assertEqual(self.plan((False, False), {"VOO": 4900}, always=True)[0]["sell"], [])

    def test_blocked_funds_give_way_and_blocked_indices_wait(self):
        rows = self.plan(blocked={"VOO": "vergeben", NDX: "Pause"})
        self.assertEqual((rows[0]["buy"], rows[1]["buy"], rows[1]["reason"]), (["SPYM", "IVV"], [], "Pause"))
        rows = self.plan(blocked={"VOO": "a", "SPYM": "b", "IVV": "c"})
        self.assertEqual((rows[0]["buy"], rows[0]["reason"]), ([], "a"))

    def test_only_the_latest_session_may_trade(self):
        signals = {SP: {"up": True, "target_session": "2026-10-15"}, NDX: {"up": False, "target_session": "2026-10-14"}}
        fresh = trend.fresh(signals, "2026-10-15")
        self.assertEqual((fresh[SP]["up"], fresh[NDX]["up"]), (True, None))
        self.assertIsNone(trend.fresh({SP: {"up": True, "target_session": None}}, "2026-10-15")[SP]["up"])

    def test_prices_stay_on_steps_that_xetra_accepts(self):
        import math
        for price, expected in ((60.184, 60.19), (60.18, 60.18), (702.11, 702.2), (702.1, 702.1), (1300.2, 1301)):
            self.assertEqual(trend.on_step(price, math.ceil), expected)


class AlpacaTests(TempCase):
    def setUp(self):
        super().setUp()
        self.cfg = replace(self.cfg, trading_mode="both", loop_dir=make_loop_dir(self.temp.name))
        self.broker = FakeAlpaca({"VOO": 600., "SPYM": 80., "IVV": 650., "QQQM": 250., "QQQ": 600., "AAA": 100.})
        self.start()
        self.signal(True, True)

    def start(self):
        self.portfolio = PortfolioEngine(self.cfg, self.store)
        self.bot = self.portfolio.engines[-1]
        self.portfolio.broker = self.broker
        for engine in self.portfolio.engines:
            engine.broker = engine.executor.broker = self.broker
            engine.scan_tick = engine.forecast_tick = engine.research_tick = engine.train_tick = engine.data_tick = Mock()
        self.bot.store.set("entries_enabled", True)

    def signal(self, *ups):
        session = str(self.broker.now.date())
        self.bot.store.set("signals", {index: {"fund": funds[0], "up": up, "distance": .05 if up else -.05, "target_session": session}
                                       for (index, funds), up in zip(trend.ALPACA.items(), ups)})

    def go(self, cycles=6):
        for _ in range(cycles):
            self.portfolio.cycle()
            self.assertEqual(self.store.get("portfolio_engine")["status"], "running", self.store.get("portfolio_engine")["message"])
            for fund in self.broker.prices:  # Polls are 30 seconds apart in reality.
                if seen := self.bot.store.get(f"flat_observed:{fund}"):
                    self.bot.store.set(f"flat_observed:{fund}", seen - 20)

    def day(self, moment, *ups):
        self.broker.at(moment)
        self.signal(*ups)
        self.go()

    def held(self):
        return {s: qty for s, (qty, _) in self.broker.held.items()}

    def stops(self):
        return {o["symbol"]: (o["qty"], float(o["stop_price"])) for o in self.broker.open() if o["type"] == "stop"}

    def row(self, index):
        return next(r for r in self.bot.store.get("trend_rows") if r["index"] == index)

    def test_buys_both_indices_and_leaves_a_lasting_stop_at_the_broker(self):
        self.go()
        self.assertEqual(self.held(), {"VOO": 8, "QQQM": 19})
        self.assertEqual(self.stops(), {"VOO": (8, 480), "QQQM": (19, 200)})
        # Plain orders, and the first fund is protected before the second one is bought.
        self.assertEqual([(o["type"], o["time_in_force"], o["order_class"]) for o in self.broker.orders],
                         [("limit", "day", None), ("stop", "gtc", None)] * 2)
        self.go()
        self.assertEqual(len(self.broker.orders), 4)  # Nothing more to do until a signal changes.
        self.assertEqual({r["action"] for r in self.bot.store.get("trend_rows")}, {"HOLD"})
        self.assertEqual({self.store.owner(s) for s in self.held()}, {"trend"})

    def test_a_broken_trend_sells_that_index_only_and_returns_without_a_pause(self):
        self.go()
        self.day("2026-10-16T14:00:00Z", False, True)
        self.assertEqual(self.held(), {"QQQM": 19})
        self.assertEqual(self.stops(), {"QQQM": (19, 200)})
        self.assertIn("Abwärtstrend", self.row(SP)["reason"])
        self.assertIsNone(self.bot.store.get(f"pause:{SP}"))
        self.day("2026-10-19T14:00:00Z", True, True)
        self.assertEqual(self.held(), {"QQQM": 19, "VOO": 8})

    def test_a_sale_waits_for_the_open_and_survives_a_changed_signal(self):
        self.go()
        self.broker.at("2026-10-16T13:32:00Z")  # 09:32 in New York
        self.signal(False, True)
        self.go()
        self.assertEqual(self.held(), {"VOO": 8, "QQQM": 19})
        self.broker.at("2026-10-16T13:36:00Z")
        while self.broker.open("VOO"):
            self.go(1)  # First step of the sale: the stop is canceled.
        self.signal(None, True)
        self.go()
        self.assertEqual(self.held(), {"QQQM": 19})

    def test_a_stop_out_pauses_the_index_for_four_weeks(self):
        self.go()
        self.broker.at("2026-10-16T14:00:00Z")
        self.broker.move("VOO", 470)
        self.signal(True, True)
        self.go()
        self.assertEqual(self.held(), {"QQQM": 19})
        self.assertEqual(self.bot.store.get(f"pause:{SP}"), "2026-11-13")
        self.assertIn("Stop-Loss", self.bot.store.history("decision", 1)[0]["reason"])
        self.day("2026-11-12T15:00:00Z", True, True)
        self.assertEqual(self.held(), {"QQQM": 19})
        self.assertIn("Pause", self.row(SP)["reason"])
        self.day("2026-11-13T15:00:00Z", True, True)
        self.assertIn("VOO", self.held())

    def test_a_partly_filled_stop_leads_to_a_pause_and_not_to_a_purchase(self):
        self.go()
        self.broker.at("2026-10-16T14:00:00Z")
        self.signal(True, True)
        self.broker.prices["VOO"] = 481.  # Bounced after the stop at 480 sold six of the eight shares.
        self.broker.fill(self.broker.open("VOO")[0], 479, part=6)
        self.broker.last_equity = self.broker.equity()  # The daily loss limit is not what prevents a purchase here.
        self.go()
        self.assertEqual(self.held(), {"VOO": 2, "QQQM": 19})
        self.assertEqual((self.row(SP)["action"], "Stop-Loss" in self.row(SP)["reason"]), ("SELL", True))
        self.broker.move("VOO", 480)
        self.go()
        self.assertEqual(self.held(), {"QQQM": 19})
        self.assertEqual(self.bot.store.get(f"pause:{SP}"), "2026-11-13")

    def test_the_emergency_brake_sells_everything_until_the_user_resets_it(self):
        self.go()
        client = create_app(self.cfg, self.store).test_client()
        post = lambda action: client.post("/api/control", json={"action": action, "strategy": "trend"}, headers=HEADERS)
        self.broker.at("2026-10-16T14:00:00Z")
        self.broker.cash -= 3500  # Whatever the reason: the account is 35 % below its peak.
        self.go()
        self.assertEqual((self.held(), self.broker.open()), ({}, []))
        halt = client.get("/api/state").get_json()["trend"]["alpaca"]["halt"]
        self.assertEqual((halt["limit"], round(halt["drawdown"])), (30, 35))
        self.assertEqual(post("resume").status_code, 409)
        self.day("2026-10-19T14:00:00Z", True, True)
        self.assertEqual(self.held(), {})
        self.assertEqual(post("reset_peak").status_code, 200)
        self.go()
        self.assertEqual(self.held(), {})  # Resetting alone buys nothing.
        self.assertEqual(post("resume").status_code, 200)
        self.go()
        self.assertEqual(set(self.held()), {"VOO", "QQQM"})
        self.assertIsNone(self.bot.store.get("halt"))

    def test_a_paused_bot_buys_nothing_but_still_protects_and_sells(self):
        self.go()
        self.bot.store.set("entries_enabled", False)
        self.broker.cancel(self.broker.open("VOO")[0]["id"])  # Alpaca drops such orders after 90 days.
        self.go()
        self.assertEqual(self.stops(), {"VOO": (8, 480), "QQQM": (19, 200)})
        self.day("2026-10-16T14:00:00Z", False, True)
        self.assertEqual(self.held(), {"QQQM": 19})
        self.day("2026-10-19T14:00:00Z", True, True)
        self.assertEqual(self.held(), {"QQQM": 19})
        self.assertIn("pausiert", self.row(SP)["reason"])

    def test_restart_pauses_purchases_and_keeps_the_positions(self):
        self.go()
        PortfolioEngine(self.cfg, self.store)
        self.assertFalse(self.bot.store.get("entries_enabled"))
        self.start()
        sent = len(self.broker.orders)
        self.go()
        self.assertEqual((len(self.broker.orders), set(self.held())), (sent, {"VOO", "QQQM"}))

    def test_a_bad_day_blocks_purchases_but_sells_nothing(self):
        self.signal(True, None)
        self.go()
        self.assertEqual(self.held(), {"VOO": 8})
        self.broker.last_equity *= 1.03
        self.signal(True, True)
        self.go()
        self.assertEqual(self.held(), {"VOO": 8})
        self.assertIn("Tagesverlust", self.row(NDX)["reason"])
        self.day("2026-10-16T14:00:00Z", True, True)
        self.assertEqual(self.held(), {"VOO": 8, "QQQM": 19})

    def test_foreign_untradable_and_expensive_funds_give_way_to_the_next(self):
        self.broker.held["VOO"] = [3., 600.]  # The user's own shares are never touched.
        self.broker.untradable.add("QQQM")
        self.go(12)
        self.assertEqual(self.held()["VOO"], 3)
        self.assertEqual(set(self.held()), {"VOO", "SPYM", "QQQ"})
        self.assertEqual(set(self.stops()), {"SPYM", "QQQ"})

    def test_a_fund_that_costs_more_than_its_slot_gives_way(self):
        self.broker.prices["VOO"] = 5000.
        self.go()
        self.assertEqual(set(self.held()), {"SPYM", "QQQM"})

    def test_an_unfilled_purchase_is_canceled_and_tried_again_a_few_times(self):
        self.broker.fills = False
        self.go()
        self.assertEqual([o["symbol"] for o in self.broker.open()], ["VOO"])  # One purchase at a time.
        for start in pd.date_range("2026-10-15T14:16Z", periods=8, freq="16min"):
            self.broker.at(start)
            self.go(4)
        sent = [(o["symbol"], o["client_order_id"][-4:]) for o in self.broker.orders]
        # The indices take turns; after four attempts a fund makes room for the next one on the same index.
        self.assertEqual(sent, [(fund, f"buy{n}") for n in range(1, 5) for fund in ("VOO", "QQQM")] + [("SPYM", "buy1")])
        self.assertEqual({o["status"] for o in self.broker.orders[:-1]}, {"canceled"})
        self.broker.fills = True
        self.broker.match()
        self.go()
        self.assertEqual({index for index, funds in trend.ALPACA.items() if set(funds) & set(self.held())}, {SP, NDX})
        self.assertEqual(len(self.held()), 2)

    def test_freed_money_is_added_in_the_next_fund_with_its_own_stop(self):
        weights = lambda trend_bot, daily: self.store.set("allocation", {"weights": {"trend": trend_bot, "daily": daily}})
        weights(50, 50)
        self.go()
        self.assertEqual(self.held(), {"VOO": 4, "QQQM": 9})
        weights(100, 0)
        self.go(12)
        self.assertEqual(self.held(), {"VOO": 4, "QQQM": 9, "SPYM": 31, "QQQ": 4})
        self.assertEqual(self.stops(), {"VOO": (4, 480), "QQQM": (9, 200), "SPYM": (31, 64), "QQQ": (4, 480)})
        self.day("2026-10-16T14:00:00Z", False, True)
        self.assertEqual(self.held(), {"QQQM": 9, "QQQ": 4})

    def test_the_trend_rule_can_be_switched_off_and_on(self):
        self.signal(False, False)
        self.go()
        self.assertEqual(self.held(), {})
        self.store.set("allocation", {"weights": {"trend": 100}, "trend_filter": False})
        self.go()
        self.assertEqual(self.held(), {"VOO": 8, "QQQM": 19})
        self.assertIn("Immer investiert", self.row(SP)["reason"])
        self.store.set("allocation", {"weights": {"trend": 100}, "trend_filter": True})
        self.go(12)
        self.assertEqual(self.held(), {})

    def test_purchases_only_during_the_regular_session(self):
        for moment, is_open in (("2026-10-15T13:32:00Z", True), ("2026-10-15T19:50:00Z", True), ("2026-10-15T22:00:00Z", False)):
            self.broker.at(moment)
            self.broker.is_open = is_open
            self.go(3)
            self.assertEqual(self.broker.orders, [])
            self.assertIn("Kauft zur Börsenzeit", self.row(SP)["reason"])

    def test_a_stop_without_shares_is_removed(self):
        self.go()
        self.broker.cash += self.broker.held.pop("VOO")[0] * 600  # Sold by hand while the stop order kept resting.
        self.go(12)
        self.assertEqual(set(self.stops()), {"QQQM"})
        self.assertIsNone(self.store.owner("VOO"))
        self.assertIsNotNone(self.bot.store.get(f"pause:{SP}"))

    def test_a_lost_stop_order_is_sent_again(self):
        real = self.broker.submit
        def lossy(payload):
            if payload["type"] == "stop" and payload["client_order_id"].endswith("stop1"):
                raise BrokerError("Alpaca request failed; order outcome may need reconciliation")
            return real(payload)
        self.broker.submit = lossy
        self.go(12)
        self.assertEqual(self.stops(), {"VOO": (8, 480), "QQQM": (19, 200)})

    def test_no_second_stop_while_the_first_ones_fate_is_unknown(self):
        real, look, sent = self.broker.submit, self.broker.order, []
        def lost(payload):
            if payload["type"] != "stop":
                return real(payload)
            sent.append(payload["symbol"])
            raise BrokerError("Alpaca request failed; order outcome may need reconciliation")
        self.broker.submit = lost
        self.broker.order = Mock(side_effect=BrokerError("Alpaca returned HTTP 503", 503))
        self.go()
        self.assertEqual(sent, ["VOO"])  # Otherwise the day's five attempts would be gone within minutes.
        self.broker.submit, self.broker.order = real, look
        self.go()
        self.assertEqual(self.stops(), {"VOO": (8, 480), "QQQM": (19, 200)})

    def test_a_stop_that_was_accepted_without_an_answer_stays_the_only_one(self):
        real, look, found, late = self.broker.submit, self.broker.open_orders, self.broker.order, []
        def silent(payload):
            reply = real(payload)
            if payload["type"] == "stop" and not late:
                late.append(reply["id"])
                raise BrokerError("Alpaca request failed; order outcome may need reconciliation")
            return reply
        def order(client_id):
            if late and found(client_id)["id"] == late[0]:
                raise BrokerError("not found", 404)
            return found(client_id)
        self.broker.submit, self.broker.order = silent, order
        self.broker.open_orders = lambda: [o for o in look() if o["id"] not in late]
        self.go(3)
        late[:] = ["visible from now on"]
        self.go()
        self.assertEqual([o["symbol"] for o in self.broker.orders if o["type"] == "stop"], ["VOO", "QQQM"])
        self.assertEqual(self.stops(), {"VOO": (8, 480), "QQQM": (19, 200)})

    def test_a_refused_stop_is_shown_and_watched_by_the_bot(self):
        real = self.broker.submit
        def picky(payload):
            if payload["type"] == "stop" and payload["symbol"] == "VOO":
                raise BrokerError("Alpaca returned HTTP 403 for POST /v2/orders", 403)
            return real(payload)
        self.broker.submit = picky
        self.go(12)
        self.assertEqual((self.held(), set(self.stops())), ({"VOO": 8, "QQQM": 19}, {"QQQM"}))
        self.assertIn("VOO ohne Stop bei Alpaca", self.row(SP)["reason"])
        self.assertNotIn("ohne Stop", self.row(NDX)["reason"])
        self.broker.move("VOO", 479)
        self.go()
        self.assertEqual(self.held(), {"QQQM": 19})
        self.assertIsNotNone(self.bot.store.get(f"pause:{SP}"))

    def test_a_fund_can_be_sold_twice_on_one_day(self):
        rule = lambda on: self.store.set("allocation", {"weights": {"trend": 100}, "trend_filter": on})
        self.go()
        self.day("2026-10-16T14:00:00Z", False, True)
        self.assertEqual(self.held(), {"QQQM": 19})
        rule(False)
        self.go()
        self.assertEqual(self.held(), {"QQQM": 19, "VOO": 8})
        rule(True)
        self.go()
        self.assertEqual(self.held(), {"QQQM": 19})

    def test_a_stop_out_after_hundreds_of_other_orders_still_pauses(self):
        self.go()
        with self.store.db() as db:
            db.executemany("INSERT INTO orders VALUES (?,?,?)", ((f"other-{n}", f"2026-12-31T{n:05}", json.dumps(
                {"symbol": "AAA", "side": "buy", "status": "canceled", "strategy": "scalp"})) for n in range(2000)))
        self.broker.at("2026-10-16T14:00:00Z")
        self.broker.move("VOO", 470)
        self.go()
        self.assertEqual(self.bot.store.get(f"pause:{SP}"), "2026-11-13")

    def test_all_bots_together_stay_within_the_budget(self):
        self.store.set("allocation", {"capital_fraction": .3, "weights": {"trend": 100}})
        self.broker.held["AAA"], self.broker.cash = [20., 100.], 8000.
        self.store.set_owned("AAA", "daily", True)  # A bot whose weight is 0 by now still holds 2,000 of the 3,000.
        self.go(12)
        self.assertEqual(self.held(), {"AAA": 20, "VOO": 1, "SPYM": 4})
        self.assertIn("Zu wenig freies Geld", self.row(NDX)["reason"])
        del self.broker.held["AAA"]
        self.broker.cash += 2000
        self.store.set_owned("AAA", "daily", False)
        self.go(12)
        self.assertEqual(self.held(), {"VOO": 1, "SPYM": 4, "QQQM": 5})

    def test_only_what_the_bots_hold_counts_towards_their_budget(self):
        self.broker.held.update({"AAA": [20., 100.], "VOO": [1., 600.]})
        self.assertEqual(free_money(self.store, 3000, 1e6, self.broker.positions()), 3000)
        self.store.set_owned("VOO", "trend", True)
        self.assertEqual(free_money(self.store, 3000, 1e6, self.broker.positions()), 2400)
        self.assertEqual(free_money(self.store, 3000, 500, self.broker.positions()), 500)

    def test_the_funds_do_not_use_up_the_other_bots_limit(self):
        self.store.set("allocation", {"weights": {"trend": 50, "daily": 50}})
        self.go()
        daily = self.portfolio.engines[0]
        daily.store.set("entries_enabled", True)
        status = daily.executor.execute("AAA", "BUY", "2026-10-15", self.broker.account(), self.broker.positions(), self.broker.open_orders(),
                                        stop_fraction=.15)
        self.assertIn("Order an Alpaca gesendet", status)

    def test_signals_come_from_completed_daily_candles(self):
        frames = {"VOO": candles([100.] * 250 + [110.], "2026-10-14", target="2026-10-15")}
        self.broker.bars = Mock(side_effect=lambda fund: frames[fund])
        self.bot.data_tick = trend.TrendEngine.data_tick.__get__(self.bot)
        self.bot.data_tick()
        self.bot.thread.join(timeout=5)
        signals = self.bot.store.get("signals")
        self.assertEqual((signals[SP]["up"], signals[SP]["target_session"]), (True, "2026-10-15"))
        self.assertIn("QQQM", signals[NDX]["error"])
        self.bot.data_tick = Mock()
        self.go()
        self.assertEqual(self.held(), {"VOO": 8})  # One missing index does not hold up the other.
        self.assertIn("QQQM", self.row(NDX)["reason"])
        self.broker.at("2026-10-16T14:00:00Z")     # The new candle is not there yet: nothing changes.
        self.go()
        self.assertEqual(self.held(), {"VOO": 8})
        self.assertIn("Tageskerze", self.row(SP)["reason"])


class Trading212Tests(TempCase):
    def setUp(self):
        super().setUp()
        mapping = self.cfg.data_dir / "instruments.json"
        mapping.write_text("{}")
        self.cfg = replace(self.cfg, trading_mode="both", loop_dir=make_loop_dir(self.temp.name), trading212_enabled=True,
                           trading212_key="k212", trading212_secret="s212", trading212_instruments=mapping)
        self.broker = FakeTrading212(XETRA, {"SXR8d_EQ": 700., "VUAAd_EQ": 120., "SPYLd_EQ": 15., "VUSAd_EQ": 110.,
                                             "XNASd_EQ": 60., "SXRVd_EQ": 1300., "EQQQd_EQ": 540.})
        self.start()

    def start(self):
        self.engine = Trading212Engine(self.cfg, self.store, self.broker, FakeCandles(self.broker))
        self.engine.signals_tick = self.engine.trend_tick = Mock()
        self.book = self.engine.trend
        self.book.set("entries_enabled", True)
        self.signal(True, True)

    def signal(self, *ups):
        session = str(self.broker.now.date())
        self.book.set("signals", {index: {"fund": next(iter(funds)), "up": up, "distance": .05 if up else -.05, "target_session": session}
                                  for (index, funds), up in zip(trend.XETRA.items(), ups)})

    def go(self, cycles=6):
        for _ in range(cycles):
            self.engine.cycle(self.broker.now)
            for fund in self.broker.prices:
                if seen := self.book.get(f"flat_observed:{fund}"):
                    self.book.set(f"flat_observed:{fund}", seen - 40)

    def day(self, moment, *ups):
        self.broker.now = pd.Timestamp(moment)
        self.signal(*ups)
        self.go()

    held, stops = AlpacaTests.held, AlpacaTests.stops

    def store_orders(self, status):
        return [o for o in self.book.orders() if o["status"] == status]

    def row(self, index):
        return next(r for r in self.book.get("trend_rows") if r["index"] == index)

    def test_buys_the_euro_funds_and_protects_them(self):
        self.go()
        self.assertEqual(self.held(), {"SXR8d_EQ": 6, "XNASd_EQ": 81})
        self.assertEqual(self.stops(), {"SXR8d_EQ": (6, 560), "XNASd_EQ": (81, 48)})
        self.assertEqual([o["limit_price"] for o in self.broker.orders if o["side"] == "buy"], [702.1, 60.18])
        sent = len(self.broker.orders)
        self.go()
        self.assertEqual(len(self.broker.orders), sent)
        self.assertEqual({r["action"] for r in self.book.get("trend_rows")}, {"HOLD"})

    def test_a_partly_filled_stop_leads_to_a_pause_and_not_to_a_purchase(self):
        self.go()
        self.broker.prices["XNASd_EQ"] = 48.1
        self.broker.fill(self.broker.open("XNASd_EQ")[0], 47.9, part=70)
        self.engine.config = replace(self.engine.config, daily_loss=.1)  # Not what prevents a purchase here.
        self.go()
        self.assertEqual(self.held(), {"SXR8d_EQ": 6, "XNASd_EQ": 11})
        self.assertEqual((self.row(NDX)["action"], "Stop-Loss" in self.row(NDX)["reason"]), ("SELL", True))
        self.broker.move("XNASd_EQ", 48)
        self.go()
        self.assertEqual(self.held(), {"SXR8d_EQ": 6})
        self.assertEqual(self.book.get(f"pause:{NDX}"), "2026-11-12")

    def test_a_broken_trend_sells_and_a_stop_out_pauses(self):
        self.go()
        self.day("2026-10-16T08:00Z", False, True)
        self.assertEqual(self.held(), {"XNASd_EQ": 81})
        self.assertIsNone(self.book.get(f"pause:{SP}"))
        self.day("2026-10-19T08:00Z", True, True)
        self.assertEqual(self.held(), {"XNASd_EQ": 81, "SXR8d_EQ": 6})
        self.broker.move("XNASd_EQ", 47)
        self.go()
        self.assertEqual(self.held(), {"SXR8d_EQ": 6})
        self.assertEqual(self.book.get(f"pause:{NDX}"), "2026-11-16")
        self.day("2026-11-13T09:00Z", True, True)
        self.assertEqual(self.held(), {"SXR8d_EQ": 6})
        self.day("2026-11-16T09:00Z", True, True)
        self.assertIn("XNASd_EQ", self.held())

    def test_missing_and_expensive_funds_give_way_to_the_next(self):
        self.broker.prices["SXR8d_EQ"] = 6000.
        del self.broker.listings["XNASd_EQ"]
        self.go(12)
        self.assertEqual(self.held(), {"VUSAd_EQ": 44, "SXRVd_EQ": 3})

    def test_an_index_without_any_fund_says_so_and_the_other_trades(self):
        for ticker in trend.XETRA[SP]:
            del self.broker.listings[ticker]
        del self.engine.trend_tick
        self.engine.data.frames = {"XNASd_EQ": candles([50.] * 250 + [60.], "2026-10-14", "Europe/Berlin")}
        self.engine.cycle(self.broker.now)
        self.engine.trend_thread.join(timeout=5)
        self.go()
        self.assertEqual(set(self.held()), {"XNASd_EQ"})
        self.assertIn("SXR8, VUSA, VUAA, SPYL", self.row(SP)["reason"])

    def test_a_slow_sale_is_waited_for(self):
        self.go()
        match, self.broker.match = self.broker.match, lambda: None  # The exchange interrupts trading: nothing is filled.
        self.day("2026-10-16T08:00Z", False, True)
        self.assertEqual([(o["type"], o["status"]) for o in self.broker.orders if o["symbol"] == "SXR8d_EQ"],
                         [("limit", "filled"), ("stop", "canceled"), ("market", "new")])
        self.broker.match = match
        match()
        self.go()
        self.assertEqual(self.held(), {"XNASd_EQ": 81})

    def test_a_refused_sale_is_tried_again_but_not_in_every_round(self):
        self.go()
        submit, refused = self.broker.submit, []

        def refuse(symbol, side, qty, *, kind, price=None):
            if kind != "market":
                return submit(symbol, side, qty, kind=kind, price=price)
            refused.append(self.broker.now)
            raise BrokerError("refused", 400)
        self.broker.submit = refuse
        self.day("2026-10-16T08:00Z", False, True)
        self.go(12)
        self.assertEqual(len(refused), 4)
        self.broker.now += pd.Timedelta(minutes=15)
        self.go(12)
        self.assertEqual(len(refused), 5)
        self.broker.submit = submit
        self.broker.now += pd.Timedelta(minutes=15)
        self.go()
        self.assertEqual(self.held(), {"XNASd_EQ": 81})

    def test_a_bad_day_and_a_pause_block_purchases_but_not_the_sale(self):
        self.signal(True, None)
        self.go()
        self.broker.cash -= 300  # -3 % on the day
        self.signal(True, True)
        self.go()
        self.assertEqual(self.held(), {"SXR8d_EQ": 6})
        self.assertTrue(self.book.get("entries_enabled"))  # Only this day; the other two books stay off until re-enabled.
        self.assertIn("Tagesverlust", self.row(NDX)["reason"])
        self.book.set("entries_enabled", False)
        self.day("2026-10-16T08:00Z", False, True)
        self.assertEqual(self.held(), {})
        self.assertIn("pausiert", self.row(NDX)["reason"])

    def test_the_emergency_brake_sells_and_the_dashboard_resets_it(self):
        self.go()
        self.broker.cash -= 3500
        self.day("2026-10-16T08:00Z", True, True)
        self.assertEqual((self.held(), self.broker.open()), ({}, []))
        client = create_app(self.cfg, self.store).test_client()
        post = lambda action: client.post("/api/trading212/control", json={"action": action, "strategy": "trend"}, headers=HEADERS)
        self.assertEqual(client.get("/api/state").get_json()["trading212"]["trend"]["halt"]["limit"], 30)
        self.assertEqual(post("resume").status_code, 409)
        self.assertEqual(post("reset_peak").status_code, 200)
        self.assertEqual(post("resume").status_code, 200)
        self.go()
        self.assertEqual(set(self.held()), {"SXR8d_EQ", "XNASd_EQ"})

    def test_purchases_wait_for_xetra(self):
        self.broker.now = pd.Timestamp("2026-10-15T16:00Z")
        self.go(3)
        self.assertEqual(self.broker.orders, [])
        self.assertIn("Xetra", self.row(SP)["reason"])

    def test_a_fund_the_broker_refuses_gives_way_to_the_next(self):
        real = self.broker.submit
        def picky(symbol, side, qty, **options):
            if symbol == "SXR8d_EQ":
                raise BrokerError("instrument disabled", 400)
            return real(symbol, side, qty, **options)
        self.broker.submit = picky
        self.go()
        self.assertEqual(set(self.held()), {"VUSAd_EQ", "XNASd_EQ"})
        self.assertEqual([o["symbol"] for o in self.store_orders("rejected")], ["SXR8d_EQ"])

    def test_a_broken_mapping_file_stops_only_the_other_bots(self):
        self.cfg.trading212_instruments.write_text("{ broken")
        for _ in range(6):
            with self.assertRaises(BrokerError):  # The engine shows it as its error.
                self.engine.cycle(self.broker.now)
        self.assertEqual(self.held(), {"SXR8d_EQ": 6, "XNASd_EQ": 81})
        self.assertEqual(self.stops(), {"SXR8d_EQ": (6, 560), "XNASd_EQ": (81, 48)})

    def test_all_bots_together_stay_within_the_budget(self):
        self.engine.config = replace(self.cfg, trading212_capital_fraction=.3)
        sap = {"symbol": "SAP", "mic": "XETR", "currency": "EUR", "isin": "DE0007164600"}
        self.broker.listings.update(FakeTrading212({"SAPd_EQ": sap}, {}).listings)
        self.broker.prices["SAPd_EQ"], self.broker.cash = 100., 7000.
        self.broker.held["SAPd_EQ"] = [30., 100.]  # The user added 10 shares by hand: only the bot's 20 count.
        self.engine.daily.reserve_order("sap", {"symbol": "SAPd_EQ", "side": "buy", "qty": 20, "filled_qty": 20, "type": "limit",
                                                "status": "filled", "strategy": "daily", "position_generation": "sap"})
        self.engine.daily.set("position_generation:SAPd_EQ", "sap")
        self.go(12)
        self.assertEqual(self.held(), {"SAPd_EQ": 30, "SXR8d_EQ": 1})

    def test_restart_pauses_purchases_and_keeps_the_positions(self):
        self.go()
        Trading212Engine(self.cfg, self.store, self.broker, FakeCandles(self.broker))
        self.assertFalse(self.book.get("entries_enabled"))
        sent = len(self.broker.orders)
        self.go()
        self.assertEqual((len(self.broker.orders), set(self.held())), (sent, {"SXR8d_EQ", "XNASd_EQ"}))

    def test_the_scalper_weight_does_not_count_here(self):
        self.store.set("allocation", {"weights": {"trend": 50, "scalp": 50}})
        self.go()
        self.assertEqual(self.held(), {"SXR8d_EQ": 6, "XNASd_EQ": 81})


class MirrorTests(unittest.TestCase):
    def test_both_brokers_follow_the_same_signals_the_same_way(self):
        alpaca, european = AlpacaTests(), Trading212Tests()
        for case in (alpaca, european):
            case.setUp()
            self.addCleanup(case.doCleanups)
        indices = lambda case, funds: {i for i, names in funds.items() if set(names) & set(case.held())}
        rng = np.random.default_rng(3)
        for day in pd.bdate_range("2026-10-16", periods=12):
            ups = [bool(v) for v in rng.random(2) > .4]
            alpaca.day(f"{day.date()}T15:00:00Z", *ups)
            european.day(f"{day.date()}T09:00:00Z", *ups)
            expected = {i for i, up in zip((SP, NDX), ups) if up}
            self.assertEqual((indices(alpaca, trend.ALPACA), indices(european, trend.XETRA)), (expected, expected))


class DashboardTests(TempCase):
    def setUp(self):
        super().setUp()
        mapping = self.cfg.data_dir / "instruments.json"
        mapping.write_text("{}")
        self.cfg = replace(self.cfg, trading_mode="both", loop_dir=make_loop_dir(self.temp.name), trading212_enabled=True,
                           trading212_key="k212", trading212_secret="s212", trading212_instruments=mapping)
        self.client = create_app(self.cfg, self.store).test_client()
        self.portfolio = PortfolioEngine(self.cfg, self.store)
        self.bot = self.portfolio.engines[-1].store
        self.european = Trading212Engine(self.cfg, self.store, Mock(), Mock()).trend

    def test_the_state_shows_both_brokers_and_no_candles(self):
        signal = trend.load("VOO", lambda _: candles([100.] * 250 + [110.], "2026-10-14", target="2026-10-15"))
        rows = trend.plan(trend.ALPACA, {SP: signal}, {}, 10000, 10000)
        for store in (self.bot, self.european):
            store.set("signals", {SP: signal})
            store.set("trend_rows", trend.table(rows, {SP: signal}, {}))
        state = self.client.get("/api/state").get_json()
        self.assertEqual((state["trend"]["alpaca"]["share"], state["trading212"]["trend"]["share"]), (1, 1))
        self.assertEqual((state["trend"]["stop_loss"], state["trend"]["max_drawdown"]), (.2, .3))
        for view in (state["trend"]["alpaca"], state["trading212"]["trend"]):
            self.assertEqual((view["rows"][0]["fund"], view["rows"][0]["action"], view["entries_enabled"]), ("VOO", "WAIT", False))
        self.assertNotIn("bars", str(state["trend"]))
        for broker, currency in (("alpaca", "USD"), ("trading212", "EUR")):
            chart = self.client.get(f"/api/trend/chart/{broker}/S%26P%20500").get_json()
            self.assertEqual((chart["currency"], chart["fund"], len(chart["chart"]["bars"])), (currency, "VOO", 251))
        self.assertEqual(self.client.get("/api/trend/chart/alpaca/DAX").status_code, 404)
        self.assertEqual(self.client.get("/api/trend/chart/other/S%26P%20500").status_code, 404)

    def test_weights_switch_and_controls(self):
        post = lambda path, body: self.client.post(path, json=body, headers=HEADERS)
        body = {"capital_fraction": 1, "capital_cap": 0, "weights": {"trend": 80, "daily": 20}, "trend_filter": False}
        self.assertEqual(post("/api/allocation", body).status_code, 200)
        saved = self.client.get("/api/state").get_json()["allocation"]
        self.assertEqual((saved["weights"]["trend"], saved["trend_filter"], saved["renewed"]), (80, False, False))
        del body["trend_filter"]  # An older dashboard tab does not change the switch.
        post("/api/allocation", body)
        self.assertFalse(self.client.get("/api/state").get_json()["allocation"]["trend_filter"])
        self.assertTrue(validate({**body, "trend_filter": True})["trend_filter"])
        self.assertEqual(post("/api/trading212/control", {"action": "resume", "strategy": "trend"}).status_code, 200)
        self.assertTrue(self.european.get("entries_enabled"))
        self.store.set("account", {"equity": 10000, "positions": []})
        self.assertEqual(post("/api/control", {"action": "resume", "strategy": "trend"}).status_code, 200)
        self.assertTrue(self.bot.get("entries_enabled"))
        self.assertEqual(post("/api/control", {"action": "pause", "strategy": "trend"}).status_code, 200)
        self.assertFalse(self.bot.get("entries_enabled"))
        self.assertTrue(self.european.get("entries_enabled"))  # Each broker has its own switch.

    def test_diagnosis_names_only_what_the_weighted_bots_need(self):
        self.european.set("trend_rows", [{"index": SP, "up": True, "reason": "Aufwärtstrend"}])
        steps = lambda: [s["step"] for s in self.client.get("/api/state").get_json()["trading212"]["diagnosis"]]
        self.assertIn("Trend-Bot", steps())
        self.assertNotIn("Prognosen", steps())
        self.store.set("allocation", {"weights": {"trend": 0, "daily": 100}})
        self.assertIn("Prognosen", steps())
        self.assertNotIn("Trend-Bot", steps())

    def test_the_read_only_view_answers_for_a_fund(self):
        token = "r" * 40
        client = create_app(replace(self.cfg, readonly_token=token), self.store).test_client()
        signal = {"fund": "VOO", "up": True, "distance": .01, "close": 600., "average": 594.}
        self.bot.set("trend_rows", trend.table(trend.plan(trend.ALPACA, {SP: signal}, {"SPYM": 4900}, 10000, 0), {SP: signal}, {}))
        get = lambda path: client.get(path, headers={"Authorization": "Bearer " + token}).get_json()
        bot = next(b for b in get("/api/readonly/summary")["bots"] if b["id"] == "trend")
        self.assertEqual((bot["name"], bot["decisions"][0]["index"]), ("Trend-Bot", SP))
        for fund in ("VOO", "SPYM"):  # The signal fund and the one actually held.
            self.assertEqual(get(f"/api/readonly/stocks/{fund}")["bots"]["trend"]["index"], SP)
        self.assertNotIn("trend", get("/api/readonly/stocks/AAPL")["bots"])


if __name__ == "__main__":
    unittest.main()
