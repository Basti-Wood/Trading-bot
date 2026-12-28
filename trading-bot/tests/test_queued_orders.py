"""Purchases sent after the close for the next regular session."""
from dataclasses import replace
from datetime import datetime, timezone
from unittest.mock import Mock

from app.broker import Alpaca
from app.web import create_app
from test_decisions import DecisionFixture
from test_system import TempCase


class QueuedOrderTests(DecisionFixture):
    def setUp(self):
        super().setUp()
        self.broker.clock.return_value.update(timestamp='2026-10-15T21:00:00Z',
            next_open='2026-10-16T13:30:00Z', is_open=False)
        self.prediction('BUY')
        self.forecast = {**self.store.get('prediction:SPY'), 'bar_at': '2026-10-15T04:00:00Z', 'target_session': '2026-10-16'}
        self.store.set('prediction:SPY', self.forecast)
        self.news('HOLD')

    def news(self, action):
        self.store.set('research:SPY', {'status': 'ready', 'action': action, 'at': '2026-10-15T20:30:00+00:00',
                                        'bar_at': self.forecast['bar_at']})

    def pending(self):
        self.decision()
        record = self.store.orders()[0]
        self.broker.order.return_value = {'id': 'accepted', 'status': 'new', 'filled_qty': '0'}
        self.broker.open_orders.return_value = [{'id': 'accepted', 'symbol': 'SPY', 'side': 'buy', 'type': 'limit',
            'client_order_id': record['client_id'], 'submitted_at': '2026-10-15T21:00:00Z'}]
        return record

    def test_closed_market_submits_a_limit_order_with_stop_for_the_target_session(self):
        forecast = self.decision()
        self.assertIn('wartet auf die Börsenöffnung am 2026-10-16', forecast['reason'])
        payload = self.broker.submit.call_args.args[0]
        self.assertEqual((payload['side'], payload['type'], payload['order_class'], payload['time_in_force']),
                         ('buy', 'limit', 'oto', 'gtc'))  # The stop outlives the first evening.
        self.assertFalse(payload['extended_hours'])
        self.assertEqual(payload['limit_price'], '100.20')
        self.assertEqual(payload['stop_loss'], {'stop_price': '85.00'})
        record = self.store.orders()[0]
        self.assertEqual(record['session'], '2026-10-16')
        self.assertTrue(record['queued_for_open'])
        self.broker.latest_price.assert_not_called()
        self.broker.quote.assert_not_called()

    def test_queue_survives_midnight_and_first_five_open_minutes_without_duplicate(self):
        record = self.pending()
        for timestamp, opened in [('2026-10-16T05:00:00Z', False), ('2026-10-16T13:30:00Z', True),
                                  ('2026-10-16T13:36:00Z', True)]:
            self.broker.clock.return_value.update(timestamp=timestamp, is_open=opened)
            self.decision()
        self.broker.cancel.assert_not_called()
        self.broker.submit.assert_called_once()
        self.assertEqual(len(self.store.orders()), 1)
        self.assertIn('2026-10-16', record['client_id'])

    def test_weekend_uses_monday_session_not_submission_date(self):
        self.broker.clock.return_value.update(timestamp='2026-10-16T21:00:00Z', next_open='2026-10-19T13:30:00Z')
        self.store.set('prediction:SPY', {**self.forecast, 'bar_at': '2026-10-16T04:00:00Z', 'target_session': '2026-10-19'})
        self.decision()
        self.assertEqual(self.store.orders()[0]['session'], '2026-10-19')

    def test_old_session_forecast_cannot_queue_for_new_session(self):
        self.store.set('prediction:SPY', {**self.forecast, 'target_session': '2026-10-15'})
        self.assertIn('nicht für die aktuelle Handelssitzung', self.decision()['reason'])
        self.broker.submit.assert_not_called()

    def test_missing_broker_next_open_cannot_queue(self):
        del self.broker.clock.return_value['next_open']
        self.decision()
        self.broker.submit.assert_not_called()

    def test_neutral_forecasts_do_not_queue_a_buy(self):
        self.store.set('prediction:SPY', {**self.forecast, 'forecast_signal': 'HOLD'})
        self.assertEqual(self.decision()['action'], 'WAIT')
        self.broker.submit.assert_not_called()

    def test_bearish_news_cancels_a_queued_entry(self):
        self.pending()
        self.news('SELL')
        self.assertEqual(self.decision()['action'], 'WAIT')
        self.broker.cancel.assert_called_once_with('accepted')
        self.broker.submit.assert_called_once()

    def test_neutralized_prediction_cancels_queue(self):
        self.pending()
        self.store.set('prediction:SPY', {**self.forecast, 'forecast_signal': 'HOLD'})
        self.decision()
        self.broker.cancel.assert_called_once_with('accepted')

    def test_paused_entries_cancel_queue(self):
        self.pending()
        self.store.set('entries_enabled', False)
        self.decision()
        self.broker.cancel.assert_called_once_with('accepted')

    def test_unfilled_queue_canceled_after_daily_entry_window(self):
        self.pending()
        self.broker.clock.return_value.update(timestamp='2026-10-16T14:00:00Z', is_open=True)
        self.decision()
        self.broker.cancel.assert_called_once_with('accepted')

    def test_queued_buy_reserves_capacity_across_candidates(self):
        self.pending()
        self.store.set('prediction:QQQ', {**self.forecast, 'symbol': 'QQQ'})
        self.decision()
        self.broker.submit.assert_called_once()

    def test_queue_rejects_invalid_prices_and_disabled_setting(self):
        for price in (None, 0, float('nan')):
            result = self.engine.executor.execute('SPY', 'BUY', '2026-10-16', self.broker.account(), [], [],
                                                  queued_for_open=True, reference_price=price, stop_fraction=.15)
            self.assertIn('Kein gültiger Kurs', result)
        self.engine.config = replace(self.cfg, queue_daily_orders=False)
        self.decision()
        self.broker.submit.assert_not_called()

    def test_no_llm_key_required_to_enable_entries(self):
        self.store.set('account', {'loss_halt': False})
        client = create_app(replace(self.cfg, llm_key=''), self.store).test_client()
        self.assertEqual(client.post('/api/control', json={'action': 'resume'},
            headers={'X-Bot-Control': 'dashboard'}).status_code, 200)


class ScalperQueueTests(TempCase):
    def test_scalper_cannot_queue_overnight(self):
        from app.execution import Executor
        from app.store import StrategyStore
        executor = Executor(replace(self.cfg, trading_mode='scalp', coordinated=True), StrategyStore(self.store, 'scalp'), Mock(base='paper'))
        result = executor.execute('SPY', 'BUY', '2026-10-16', {'status': 'ACTIVE'}, [], [], queued_for_open=True, reference_price=100.)
        self.assertIn('Only daily buy orders', result)
        executor.broker.submit.assert_not_called()


class CompletedSessionTests(TempCase):
    def test_half_day_completion_and_holiday_target(self):
        broker = Alpaca(self.cfg)
        broker.calendar = Mock(return_value=[{'date': '2026-11-25', 'close': '16:00'},
            {'date': '2026-11-27', 'close': '13:00'}, {'date': '2026-11-30', 'close': '16:00'}])
        broker.request = Mock(return_value={'bars': [
            {'t': f'2026-11-{day}T05:00:00Z', 'o': 100, 'h': 101, 'l': 99, 'c': 100, 'v': 1000} for day in (25, 27)]})
        before = broker.bars('SPY', datetime(2026, 11, 27, 18, 15, tzinfo=timezone.utc))
        self.assertEqual(before.index[-1].day, 25)
        after = broker.bars('SPY', datetime(2026, 11, 27, 18, 16, tzinfo=timezone.utc))
        self.assertEqual(after.index[-1].day, 27)
        self.assertEqual(after.attrs['target_session'], '2026-11-30')
        broker.calendar.assert_called_once()
