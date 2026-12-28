"""Market scanner and broker quotes."""
from dataclasses import replace
import time
from unittest.mock import Mock, patch
import unittest

import pandas as pd

from app.broker import Alpaca, BrokerError
from app.store import utcnow
from app.universe import scan, screen, active_symbols, monitored_symbols, entries_ready
from app.web import create_app
from test_system import TempCase


class UniverseTests(TempCase):
    def snapshot(self, price=100, volume=100000):
        return {'latestTrade': {'p': price}, 'prevDailyBar': {'c': 100, 'v': volume,
                't': (pd.Timestamp.now(tz='UTC') - pd.Timedelta(days=1)).isoformat()},
                'dailyBar': {'c': price, 'v': volume}}

    def test_liquidity_price_stale_and_nonfinite_filters(self):
        now = pd.Timestamp.now(tz='UTC')
        self.assertIsNotNone(screen(self.cfg, 'ABC', self.snapshot(), now))
        for item in (self.snapshot(price=1), self.snapshot(volume=1), self.snapshot(price=float('nan')),
                     {'prevDailyBar': {'c': 100, 'v': 100000, 't': '2000-01-01T00:00:00Z'}}, {}):
            self.assertIsNone(screen(self.cfg, 'ABC', item, now))

    def test_complete_universe_is_batched_and_shortlisted_without_otc(self):
        cfg = replace(self.cfg, universe_mode='market', scan_candidates=4)
        broker = Mock()
        assets = [{'symbol': f'S{i}', 'class': 'us_equity', 'status': 'active', 'tradable': True, 'exchange': 'NASDAQ'} for i in range(205)]
        broker.assets.return_value = assets + [{**assets[0], 'symbol': 'OTC', 'exchange': 'OTC'}, {**assets[0], 'symbol': 'NO', 'tradable': False}]
        broker.snapshots.side_effect = lambda batch: {s: self.snapshot(price=100+int(s[1:])/100) for s in batch}
        stop = Mock()
        stop.is_set.return_value = stop.wait.return_value = False
        known = patch('app.universe.STOCKS', {'S3', 'S7'})
        known.start()
        self.addCleanup(known.stop)
        scan(cfg, self.store, broker, stop)
        state = self.store.get('universe')
        self.assertEqual([len(c.args[0]) for c in broker.snapshots.call_args_list], [100, 100, 5])
        self.assertEqual(state['total_assets'], 205)
        self.assertEqual(state['covered'], 205)
        # The Trading-Loop's list holds the most active of all stocks, the Prediction-Bot's only those its model knows.
        self.assertEqual(state['symbols'], ['S204', 'S203', 'S202', 'S201'])
        self.assertEqual(active_symbols(cfg, self.store), ['S7', 'S3'])
        self.assertTrue(entries_ready(cfg, self.store))
        self.store.set('owned:OLD', True)
        watched = monitored_symbols(cfg, self.store, [{'symbol': 'OLD'}, {'symbol': 'MANUAL'}])
        self.assertIn('OLD', watched)
        self.assertNotIn('MANUAL', watched)

    def test_partial_scan_cannot_replace_selection_or_allow_entries(self):
        cfg = replace(self.cfg, universe_mode='market')
        old = {'symbols': ['OLD'], 'scanned_at': time.time(), 'feed': 'iex'}
        self.store.set('universe', old)
        broker, stop = Mock(), Mock()
        broker.assets.return_value = [{'symbol': 'NEW', 'class': 'us_equity', 'status': 'active', 'tradable': True, 'exchange': 'NYSE'}]
        broker.snapshots.side_effect = BrokerError('Rate limit', 429)
        stop.is_set.return_value = stop.wait.return_value = False
        scan(cfg, self.store, broker, stop)
        self.assertEqual(self.store.get('universe'), old)
        self.assertFalse(entries_ready(cfg, self.store))
        self.store.set('scan_status', {'status': 'ready'})
        self.store.set('universe', {**old, 'scanned_at': time.time()-100000})
        self.assertFalse(entries_ready(cfg, self.store))

    def test_dashboard_handles_empty_market_universe(self):
        cfg = replace(self.cfg, universe_mode='market')
        state = create_app(cfg, self.store).test_client().get('/api/state').get_json()
        self.assertEqual(state['symbols'], [])
        self.assertEqual(state['settings']['universe_mode'], 'market')


class QuoteTests(TempCase):
    def test_quote_freshness_and_spread(self):
        broker = Alpaca(self.cfg)
        for quote in ({'bp': 99, 'ap': 101, 't': utcnow()}, {'bp': 100, 'ap': 100.1, 't': '2020-01-01T00:00:00Z'},
                      {'bp': 100.2, 'ap': 100.1, 't': utcnow()}):
            broker.request = Mock(return_value={'quote': quote})
            with self.assertRaises(BrokerError): broker.quote('SPY')
        broker.request = Mock(return_value={'quote': {'bp': 100, 'ap': 100.1, 't': utcnow()}})
        self.assertEqual(broker.quote('SPY'), (100, 100.1))


if __name__ == "__main__":
    unittest.main()
