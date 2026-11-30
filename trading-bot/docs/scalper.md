# Scalper (Alpaca)

A simple Alpaca bot for many short trades a day on a fixed list of very liquid stocks. Code: `app/scalper.py`.

## How it decides

1. **Every morning before the open** each stock in `SCALP_SYMBOLS` gets one small model: a logistic regression on nine numbers from the last minutes. The inputs are the returns over 1, 3, 5 and 15 minutes, the distance to VWAP, the fast/slow EMA gap, the position in the 15-minute range, the volume against its average, and the time of day. It learns from about 15 trading days of one-minute bars.
2. **The question it answers:** starting now, does the price reach the **take-profit** before the **stop** within `SCALP_HOLD_MINUTES` (10)?
   - Take-profit is the larger of `SCALP_MIN_PROFIT_USD` (5 ¢) per share and `SCALP_ATR_MULTIPLE` × the one-minute ATR (the average size of a one-minute move).
   - Stop is the take-profit × `SCALP_STOP_RATIO`.
3. **The morning test decides who may trade.** The model is trained without the last 5 trading days. Then it trades them on paper exactly as live, with `SCALP_COST_USD` (2 ¢ per share) for spread and slippage. A stock may buy that day only with at least 20 test trades and a profit after costs. The dashboard shows each stock's result.
4. **During the day**, from 09:45 to 15:30 New York time, the latest probability is computed every 30 seconds after each closed one-minute bar. A stock buys when:
   - the probability is at least `SCALP_MIN_PROBABILITY` (60 %),
   - the bid/ask spread is at most half the take-profit,
   - fewer than `SCALP_MAX_POSITIONS` positions are open,
   - the stock has had fewer than `SCALP_MAX_ENTRIES_PER_STOCK` buys today,
   - at least 2 minutes have passed since its last trade.
5. **The buy is a bracket order.** The take-profit and the stop sit at Alpaca, measured from the ask actually paid. The bot sells whatever is still open after the hold time, and everything 10 minutes before the close. Buys that don't fill within a minute are cancelled.
6. If no one-minute data arrives in the morning (for example Alpaca is unreachable), training is retried every 10 minutes instead of idling for the day. After a restart the models are trained again straight away.
7. The usual limits still apply. Position size follows the dashboard percentages, the losing-streak pause, the account daily-loss halt and the market posture (`docs/sizing-and-risk.md`). Long only: a predicted fall means "no trade".

## What to expect

One-minute moves are close to random, and a 2 ¢ spread per share eats a 5 ¢ target fast. A walk-forward test on 19 days of real one-minute data (10 stocks, November 2026) gave these results:

| Setting | Trades | Average per share after costs |
|---|---|---|
| Default (60 %, 10 min) | 32 | −46 ¢ |
| 55 % | 182 | −29 ¢ |
| Stop twice the target, trading nearly every chance | 933 | −4.5 ¢ |

So on most days few or no stocks will pass the morning test, and the Scalper will trade little or not at all. That is the gate doing its job: it only trades a stock whose recent behaviour paid after costs. A loss-making strategy running constantly is what makes an account spiral down.

To watch it trade anyway on the **paper** account, set `SCALP_PAPER_TRADE_UNVALIDATED=true`. That setting is ignored on a live account. Expect paper losses roughly the size of the costs.

Notes:
- With the free IEX feed, quotes and one-minute bars come from one exchange only, so spreads can look wider and bars thinner than the real market. `ALPACA_DATA_FEED=sip` (paid) gives the full market.
- Accounts under $25,000 may hit the broker's pattern-day-trading limits; check Alpaca's current rules.

## Chart

The Scalper panel has a one-minute candle chart per stock: today's closed candles, VWAP, EMA 9 and EMA 21, the current take-profit and stop (dashed), and the Scalper's fills, including take-profit and stop legs that Alpaca filled.

## Switching it on

Dashboard → Budget & Gewichtung → give the **Scalper** a weight and press Speichern. Then switch on its entries in its card or with "Alle Bots einschalten". The Scalper panel lists every stock's morning test, current probability, take-profit/stop and last decision.
