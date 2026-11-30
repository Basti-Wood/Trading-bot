"""Intraday strategy files: stress-tested in the trading-loop folder, but no bot trades them any more."""
from dataclasses import replace
import importlib
import json
import sys
import unittest

import numpy as np
import pandas as pd

from app import loop
from test_loop import REAL_STRESSTEST, make_loop_dir
from test_system import TempCase

INTRADAY = '''"""intraday: buys at the first bar after N bars of a session, holds HALTEN bars."""
from backtesting import Strategy
import risiko

SYMBOL = "{symbol}"
ZEITRAHMEN = "{timeframe}"
HALTEN = 6
PARAMETER = {{"HALTEN": [3, 6, 200]}}


class Strategie(Strategy):
    def init(self):
        self.start = None

    def next(self):
        n = len(self.data)
        if not self.position and n % 7 == 0:
            self.buy(size=.95, sl=risiko.stop_preis(self.data.Close[-1]))
            self.start = n
        elif self.position and n - self.start >= HALTEN:
            self.position.close()
'''


def sessions(days=45, minutes=5, seed=4):
    rng = np.random.default_rng(seed)
    per_day = 390 // minutes
    index = pd.DatetimeIndex([d + pd.Timedelta(hours=9, minutes=30) + pd.Timedelta(minutes=minutes * k)
                              for d in pd.bdate_range("2026-08-03", periods=days) for k in range(per_day)])
    close = 50 * np.exp(np.cumsum(rng.normal(.00005, .002, len(index))))
    return pd.DataFrame({"Open": close, "High": close * 1.002, "Low": close * .998, "Close": close, "Volume": 1000.}, index=index)


def write(folder, name="intra_v1", symbol="AAA", timeframe="5Min"):
    path = folder / "strategien" / f"{name}.py"
    path.write_text(INTRADAY.format(symbol=symbol, timeframe=timeframe), encoding="utf-8")
    return path


def report(folder, path, symbol="AAA", stop=5, drawdown=20):
    data = {"strategie": path.stem, "symbol": symbol, "ergebnis": "gruen", "urteil": "GRÜN", "rendite": 1.,
            "risiko": {"stop_loss": stop, "max_drawdown": drawdown}, "sha256": loop.file_hash(path)}
    (folder / "berichte" / f"{path.stem}.json").write_text(json.dumps(data), encoding="utf-8")


@unittest.skipUnless(REAL_STRESSTEST.is_file(), "needs trading-loop/stresstest.py")
class IntradayStressTests(TempCase):
    def setUp(self):
        super().setUp()
        self.folder = make_loop_dir(self.temp.name)
        sys.path.insert(0, str(self.folder))
        self.addCleanup(self.unload)
        self.stresstest = importlib.import_module("stresstest")

    def unload(self):
        sys.path.remove(str(self.folder))
        for name in ("stresstest", "risiko"):
            sys.modules.pop(name, None)

    def test_positions_never_stay_open_overnight_and_the_last_sessions_decide(self):
        module = self.stresstest.lade_strategie(write(self.folder))
        prices = sessions()
        entry, _, stats = self.stresstest.pruefe(module, prices)
        trades = stats["_trades"]
        self.assertTrue(len(trades))
        # HALTEN=200 would hold across days; the session close still ends every trade the same day.
        self.assertTrue((trades.EntryTime.dt.date == trades.ExitTime.dt.date).all())
        self.assertLessEqual(trades.ExitTime.dt.time.max(), pd.Timestamp("15:55").time())
        self.assertEqual((entry["methode"], entry["zeitrahmen"]), ("walk_forward", "5Min"))
        days = prices.index.normalize().unique()
        self.assertEqual(entry["test"]["von"], f"{days[-self.stresstest.TEST_SITZUNGEN]:%Y-%m-%d}")
        self.assertEqual(entry["urteil"], self.stresstest.urteil_werte(entry["rendite"], entry["max_drawdown"], entry["trades"],
                                                                       self.stresstest.MIN_TRADES_INTRADAY))
        json.dumps(entry, allow_nan=False)

    def test_a_running_session_is_not_mistaken_for_its_close(self):
        index = pd.DatetimeIndex([pd.Timestamp("2026-10-20 15:40") + pd.Timedelta(minutes=5 * k) for k in range(4)]
                                 + [pd.Timestamp("2026-10-21 09:30") + pd.Timedelta(minutes=5 * k) for k in range(4)])
        self.assertEqual(list(self.stresstest.schluss_kerzen(index)), [False, True, True, True, False, False, False, False])
        # Half days end with their last bar.
        half = pd.DatetimeIndex([pd.Timestamp("2026-11-27 12:40") + pd.Timedelta(minutes=5 * k) for k in range(4)]
                                + [pd.Timestamp("2026-11-30 09:30")])
        self.assertEqual(list(self.stresstest.schluss_kerzen(half))[:4], [False, True, True, True])

    def test_too_little_intraday_history_is_refused(self):
        module = self.stresstest.lade_strategie(write(self.folder))
        with self.assertRaisesRegex(ValueError, "Handelstage"):
            self.stresstest.pruefe(module, sessions(days=30))


class IntradayRoutingTests(TempCase):
    def setUp(self):
        super().setUp()
        self.folder = make_loop_dir(self.temp.name)
        self.cfg = replace(self.cfg, loop_dir=self.folder)

    def test_intraday_versions_are_listed_but_cannot_be_activated(self):
        for name, timeframe in (("intra_v1", "5Min"), ("hour_v1", "1Hour")):
            report(self.folder, write(self.folder, name, timeframe=timeframe))
        info = {v["version"]: v for v in loop.catalogue(self.cfg)}
        self.assertEqual((info["intra_v1"]["status"], info["intra_v1"]["tradable"]), ("nicht_handelbar", False))
        self.assertIn("Scalper", info["hour_v1"]["note"])
        self.assertEqual(loop.retest_targets(self.cfg), [])


if __name__ == "__main__":
    unittest.main()
