"""Prediction-Bot and Scalper share one Alpaca account: ownership, limits and risk across both books."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from unittest.mock import Mock, patch
import unittest

import pandas as pd

from app.broker import BrokerError
from app.engine import Engine
from app.models import strategy_signature, train_worker
from app.portfolio import PortfolioEngine
from app.store import Store, StrategyStore, store_for_config, utcnow
from app.web import create_app
from test_system import TempCase, models

NOW = pd.Timestamp('2026-10-15T13:45:00Z')  # 09:45 New York: both bots may enter


class ParallelTests(TempCase):
    def setUp(self):
        super().setUp()
        self.cfg = replace(self.cfg, trading_mode='both', symbols=('AAA', 'BBB', 'CCC'), scalp_symbols=('BBB', 'CCC'))
        self.store.set('allocation', {'capital_fraction': 1, 'capital_cap': 0, 'weights': {'trend': 0, 'daily': 50, 'scalp': 50}})
        self.portfolio = PortfolioEngine(self.cfg, self.store)
        self.daily, self.loop, self.scalp, self.trend = self.portfolio.engines
        self.broker = Mock(base='paper')
        self.broker.account.return_value = {'status': 'ACTIVE', 'equity': '10000', 'last_equity': '10000',
            'cash': '10000', 'buying_power': '10000'}
        self.broker.clock.return_value = {'timestamp': NOW.isoformat(), 'next_close': '2026-10-15T20:00:00Z', 'is_open': True}
        self.broker.positions.return_value = []
        self.broker.open_orders.return_value = []
        self.broker.latest_price.return_value = 100
        self.broker.quote.return_value = (99.99, 100)
        self.broker.asset.return_value = {'tradable': True, 'status': 'active'}
        self.broker.submit.return_value = {'id': 'accepted', 'status': 'new', 'filled_qty': '0'}
        self.broker.order.return_value = {'id': 'accepted', 'status': 'filled', 'filled_qty': '4'}
        self.portfolio.broker = self.broker
        for engine in self.portfolio.engines:
            engine.broker = engine.executor.broker = self.broker
            engine.store.set('entries_enabled', True)
        for engine in (self.daily, self.loop):
            engine.scan_tick = engine.forecast_tick = engine.research_tick = Mock()
        self.scalp.train_tick = self.scalp.data_tick = self.trend.data_tick = Mock()

    def signal(self, symbol, action='BUY'):
        at = '2026-10-14T04:00:00Z'
        self.daily.store.set(f'model:{symbol}', {'version': 'v1', 'data_through': at,
                             'strategy_signature': strategy_signature(self.daily.config)})
        self.daily.store.set(f'prediction:{symbol}', {'symbol': symbol, 'model_version': 'v1', 'bar_at': at,
            'eligible': True, 'expected_return': .01, 'forecast_signal': action, 'trading_mode': 'daily', 'models': models(action)})
        self.daily.store.set(f'research:{symbol}', {'status': 'ready', 'at': utcnow(), 'bar_at': at, 'action': action, 'trading_mode': 'daily'})

    def scalp_signal(self, symbol, probability=.7):
        self.scalp.latest[symbol] = {'probability': probability, 'bar_at': (NOW - pd.Timedelta(seconds=90)).isoformat(),
                                     'close': 100., 'target': .10, 'stop': .10}

    def positions(self, started='2026-10-15T13:44:00Z'):
        positions = [{'symbol': 'AAA', 'qty': '4', 'market_value': '400', 'unrealized_plpc': '.001'},
                     {'symbol': 'BBB', 'qty': '4', 'market_value': '400', 'unrealized_plpc': '.001'}]
        self.daily.store.set('owned:AAA', True)
        self.scalp.store.set('owned:BBB', True)
        self.scalp.store.set('scalp_position:BBB', {'started_at': started})
        self.broker.positions.return_value = positions
        return positions

    def test_both_bots_buy_with_fresh_snapshots_and_independent_owners(self):
        self.signal('AAA')
        self.scalp_signal('BBB')
        self.portfolio.cycle()
        self.broker.submit.assert_called_once()
        self.assertEqual(self.broker.submit.call_args.args[0]['symbol'], 'AAA')
        self.broker.positions.return_value = [{'symbol': 'AAA', 'qty': '4', 'market_value': '400', 'unrealized_plpc': '.001'}]
        self.portfolio.cycle()
        self.assertEqual(self.broker.submit.call_count, 2)
        self.assertEqual(self.broker.submit.call_args.args[0]['symbol'], 'BBB')
        self.assertEqual(self.broker.account.call_count, 2)
        self.assertEqual(self.store.owner('AAA'), 'daily')
        self.assertEqual(self.store.owner('BBB'), 'scalp')
        self.assertEqual({o['strategy'] for o in self.store.orders()}, {'daily', 'scalp'})
        self.assertEqual({o['qty'] for o in self.store.orders()}, {'4'})

    def test_scalper_close_does_not_liquidate_daily_holdings(self):
        self.positions()
        self.broker.clock.return_value['timestamp'] = '2026-10-15T19:51:00Z'
        self.portfolio.cycle()
        payload = self.broker.submit.call_args.args[0]
        self.assertEqual((payload['symbol'], payload['side'], payload['qty']), ('BBB', 'sell', '4'))
        self.assertTrue(self.daily.store.get('owned:AAA'))
        self.assertFalse(self.scalp.store.get('owned:AAA'))

    def test_risk_in_one_bot_precedes_the_other_bots_entry(self):
        self.signal('AAA')
        self.scalp.store.set('owned:BBB', True)
        self.scalp.store.set('scalp_position:BBB', {'started_at': '2026-10-15T13:00:00Z'})  # hold time long over
        self.broker.positions.return_value = [{'symbol': 'BBB', 'qty': '4', 'market_value': '400', 'unrealized_plpc': '0'}]
        self.portfolio.cycle()
        self.broker.submit.assert_called_once()
        self.assertEqual(self.broker.submit.call_args.args[0]['side'], 'sell')
        self.assertEqual(self.broker.submit.call_args.args[0]['symbol'], 'BBB')

    def test_other_bot_cannot_buy_sell_or_cancel_owned_symbol(self):
        positions = self.positions()
        account = self.broker.account()
        for action in ('BUY', 'SELL'):
            result = self.scalp.executor.execute('AAA', action, '2026-10-15', account, positions,
                [{'symbol': 'AAA', 'side': 'sell', 'type': 'stop', 'id': 'daily-stop'}], force_exit=True)
            self.assertIn('daily strategy', result)
        self.broker.submit.assert_not_called()
        self.broker.cancel.assert_not_called()

    def test_pausing_one_bot_cancels_only_its_pending_entries(self):
        orders = []
        for engine, symbol, oid in ((self.daily, 'AAA', 'daily-order'), (self.scalp, 'BBB', 'scalp-order')):
            cid = 'ensemble-' + oid
            engine.store.reserve_order(cid, {'symbol': symbol, 'side': 'buy', 'status': 'new', 'strategy': engine.config.trading_mode})
            orders.append({'symbol': symbol, 'side': 'buy', 'id': oid, 'client_order_id': cid, 'submitted_at': '2026-10-15T13:44:30Z'})
        self.broker.open_orders.return_value = orders
        self.broker.order.return_value = {'id': 'remote', 'status': 'new', 'filled_qty': '0'}
        self.scalp.store.set('entries_enabled', False)
        self.portfolio.cycle()
        self.broker.cancel.assert_called_once_with('scalp-order')
        self.assertTrue(self.daily.store.get('entries_enabled'))

    def test_daily_loss_halt_pauses_both_books(self):
        self.positions()
        self.broker.account.return_value['equity'] = '9500'
        self.portfolio.cycle()
        self.assertFalse(self.daily.store.get('entries_enabled'))
        self.assertFalse(self.scalp.store.get('entries_enabled'))
        self.assertEqual(self.store.get('loss_halt_day'), '2026-10-15')
        self.assertTrue(self.store.get('account')['loss_halt'])

    def test_ambiguous_order_in_one_bot_blocks_both(self):
        self.daily.store.reserve_order('ensemble-unknown', {'symbol': 'AAA', 'side': 'buy', 'status': 'unknown', 'strategy': 'daily'})
        self.broker.order.side_effect = BrokerError('not found', 404)
        self.signal('CCC')
        self.scalp_signal('BBB')
        self.portfolio.cycle()
        self.broker.submit.assert_not_called()

    def test_capital_partition_and_global_cap(self):
        self.daily.store.set('owned:AAA', True)
        positions = [{'symbol': 'AAA', 'qty': '15', 'market_value': '1500'}]
        account = self.broker.account()
        # The Prediction-Bot's 50 % share (5000) is already 30 % invested.
        self.daily.executor.execute('CCC', 'BUY', '2026-10-15', account, positions, [])
        self.broker.submit.assert_not_called()
        self.scalp.executor.execute('BBB', 'BUY', '2026-10-15', account, positions, [], stop_fraction=.001, target_fraction=.001)
        self.broker.submit.assert_called_once()
        self.assertEqual(self.broker.submit.call_args.args[0]['qty'], '4')
        order = self.store.orders()[0]
        self.store.update_order(order['client_id'], {**order, 'status': 'filled'})
        # Another bot's holdings count toward the account-wide bot ceiling.
        self.store.set_owned('LOOPX', 'loop', True)
        positions.append({'symbol': 'LOOPX', 'qty': '15', 'market_value': '1500'})
        self.scalp.executor.execute('CCC', 'BUY', '2026-10-15', account, positions, [], stop_fraction=.001, target_fraction=.001)
        self.broker.submit.assert_called_once()

    def test_atomic_ownership_claim_cannot_be_won_by_both_bots(self):
        def reserve(engine):
            return engine.store.reserve_order('ensemble-' + engine.config.trading_mode,
                {'symbol': 'CCC', 'side': 'buy', 'status': 'pending_submission', 'strategy': engine.config.trading_mode})
        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(reserve, self.portfolio.engines))
        self.assertEqual(sum(results), 1)
        self.assertEqual(len(self.store.orders()), 1)

    def test_rotated_out_symbol_needs_two_flat_observations_before_release(self):
        self.daily.store.set('owned:OLD', True)
        with patch('app.engine.time.time', return_value=1000):
            self.portfolio.cycle()
        self.assertEqual(self.store.owner('OLD'), 'daily')
        with patch('app.engine.time.time', return_value=1016):
            self.portfolio.cycle()
        self.assertIsNone(self.store.owner('OLD'))

    def test_bot_state_is_separate_but_journal_is_shared(self):
        self.daily.store.set('model:AAA', {'version': 'daily-existing'})
        self.scalp.store.set('model:AAA', {'version': 'scalp-only'})
        self.assertEqual(store_for_config(self.scalp.config).get('model:AAA')['version'], 'scalp-only')
        self.assertEqual(self.store.get('model:AAA')['version'], 'daily-existing')
        with patch('app.models.Alpaca') as broker, patch('app.models.train_symbol') as train:
            broker.return_value.bars.return_value = 'bars'
            train_worker(self.daily.config, ['AAA'])
        self.assertIsInstance(train.call_args.args[1], StrategyStore)
        self.assertEqual(train.call_args.args[1].strategy, 'daily')
        self.assertIsNone(self.scalp.store.get('training'))

    def test_single_training_worker_limit(self):
        for engine in (self.daily, self.loop):
            engine.trainer = None
            engine.training_tick = Mock()
        def daily_tick(allow_start=True):
            if allow_start:
                self.daily.trainer = Mock()
        self.daily.training_tick.side_effect = daily_tick
        self.portfolio.training_tick()
        self.loop.training_tick.assert_called_once_with(allow_start=False)
        self.portfolio.training_tick()
        self.assertEqual(self.daily.training_tick.call_count, 3)

    def test_restart_keeps_ownership_and_pauses_all(self):
        self.positions()
        restarted = PortfolioEngine(self.cfg, Store(self.cfg.data_dir))
        self.assertFalse(any(engine.store.get('entries_enabled') for engine in restarted.engines))
        self.assertEqual(self.store.owner('AAA'), 'daily')
        self.assertEqual(self.store.owner('BBB'), 'scalp')
        with self.assertRaisesRegex(ValueError, 'TRADING_MODE=both'):
            Engine(replace(self.cfg, trading_mode='daily'), self.store)

    def test_positions_of_removed_day_trading_bots_pass_to_the_scalper(self):
        self.store.set('position_owner:OLDDT', 'daytrade')
        self.store.set('position_owner:OLDLD', 'loop_day')
        self.store.set('position_owner:KEEP', 'daily')
        restarted = PortfolioEngine(self.cfg, self.store)
        self.assertEqual(self.store.owner('OLDDT'), 'scalp')
        self.assertEqual(self.store.owner('OLDLD'), 'scalp')
        self.assertEqual(self.store.owner('KEEP'), 'daily')
        scalp = restarted.engines[2]
        scalp.broker = scalp.executor.broker = self.broker
        scalp.store.set('entries_enabled', True)
        self.broker.positions.return_value = [{'symbol': 'OLDDT', 'qty': '2', 'market_value': '200', 'unrealized_plpc': '0'}]
        scalp.cycle(phase='risk')
        payload = self.broker.submit.call_args.args[0]
        self.assertEqual((payload['symbol'], payload['side'], payload['type']), ('OLDDT', 'sell', 'market'))

    def test_dashboard_scopes_controls_forecasts_and_position_labels(self):
        self.positions()
        self.portfolio.cycle()
        self.daily.store.set('forecast:AAA', {'action': 'HOLD', 'horizon': 'daily'})
        client = create_app(self.cfg, self.store).test_client()
        daily = client.get('/api/state?strategy=daily').get_json()
        self.assertEqual(daily['portfolio_mode'], 'both')
        self.assertEqual([s['id'] for s in daily['strategies']], ['trend', 'daily', 'loop', 'scalp'])
        self.assertEqual(daily['symbols'][0]['forecast']['horizon'], 'daily')
        self.assertEqual({p['strategy'] for p in daily['account']['positions']}, {'daily', 'scalp'})
        self.assertEqual([r['symbol'] for r in daily['scalper']['rows']], ['BBB', 'CCC'])
        headers = {'X-Bot-Control': 'dashboard'}
        self.assertEqual(client.post('/api/control', json={'action': 'pause', 'strategy': 'scalp'}, headers=headers).status_code, 200)
        self.assertTrue(self.daily.store.get('entries_enabled'))
        self.assertFalse(self.scalp.store.get('entries_enabled'))
        self.assertEqual(client.post('/api/control', json={'action': 'resume'}, headers=headers).status_code, 200)
        self.assertTrue(self.scalp.store.get('entries_enabled'))
        self.assertEqual(client.get('/api/state?strategy=invalid').status_code, 400)
        self.assertEqual(client.post('/api/control', json={'action': 'pause', 'strategy': []}, headers=headers).status_code, 400)


class UpgradeTests(TempCase):
    def test_existing_daily_positions_models_and_journal_survive_upgrade(self):
        Engine(self.cfg, self.store)
        self.store.set('owned:SPY', True)
        self.store.set('model:SPY', {'version': 'existing-daily'})
        self.store.reserve_order('ensemble-legacy', {'symbol': 'SPY', 'side': 'buy', 'status': 'filled'})
        portfolio = PortfolioEngine(replace(self.cfg, trading_mode='both'), self.store)
        daily, loop, scalp, trend = portfolio.engines
        self.assertTrue(daily.store.get('owned:SPY'))
        self.assertFalse(scalp.store.get('owned:SPY'))
        self.assertEqual(daily.store.get('model:SPY')['version'], 'existing-daily')
        self.assertIsNone(scalp.store.get('model:SPY'))
        self.assertTrue(daily.store.owns_order({'client_order_id': 'ensemble-legacy'}))
        self.assertFalse(scalp.store.owns_order({'client_order_id': 'ensemble-legacy'}))
        self.assertEqual(len(self.store.orders()), 1)


if __name__ == '__main__':
    unittest.main()
