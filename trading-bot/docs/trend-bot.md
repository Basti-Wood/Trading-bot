# Trend-Bot

The Trend-Bot is the default strategy on **both** brokers. It holds a fund on the S&P 500 and a fund on the Nasdaq 100 while each index is in an uptrend, and cash otherwise. Alpaca and Trading 212 run the same code (`app/trend.py`), each on its own account and its own candles.

It replaces the old approach (many stocks, 5 % stop, 10 % target) as the default because the old bots had no measurable edge. The numbers are below. Nothing here is a promise: the rule lost money in some years, including late 2026.

## The rule

| | |
|---|---|
| Buy | The daily close is more than **2 % above** the average of the last 200 closes |
| Sell | The daily close is more than **2 % below** it |
| In between | Nothing changes |
| When | In the session after the close that decided: Alpaca 09:35–15:45 New York, Trading 212 09:05–17:00 German time |
| How much | Half of the bot's budget per index, 98 % of it invested. Whole shares only |
| Safety stop | 20 % below each purchase price, resting at the broker. After a stop-out the index pauses for 28 days |
| Emergency brake | 30 % below the account's highest value: the bot sells everything, stops, and waits for **Höchststand zurücksetzen** |
| Bad day | If the account is down 2 % on the day, the bot buys nothing more that day. It keeps its funds |

That is about four trades a year. Weeks without any trade are normal.

**Switch in *Budget & Gewichtung*:** "Trend-Bot: im Abwärtstrend verkaufen und in bar warten". Switched off, the bot always holds both funds and ignores the trend. The stop and the emergency brake stay active.

## Funds

| Index | Alpaca (USD) | Trading 212 (EUR, Xetra) |
|---|---|---|
| S&P 500 | VOO, then SPYM, IVV | SXR8, then VUSA, VUAA, SPYL |
| Nasdaq 100 | QQQM, then QQQ | XNAS, then SXRV, EQQQ |

The first fund that is available and affordable is bought. The later ones step in when a fund is not tradable on the account, costs more than the free slot, or is already held outside this bot. They also take the rest when a slot was only partly filled, for example because money was still tied up in another bot: all bots together stay within the bot budget. Each purchase keeps its own price and stop, and positions are never re-sized.

The Trading 212 funds are found by ISIN, exchange and currency in your account's own instrument list. They do not have to be in `config/trading212-instruments.json`.

## Why this rule

**Where Trading 212's gain came from.** The three prediction models of that time were replayed on both stock lists with the bots' own rules (2019 to December 2026, monthly retraining, costs included).

| | Trading 212 list | Alpaca scanner list |
|---|---|---|
| Correlation of a forecast with the next day's return | −0.02 to 0.00 | 0.00 to 0.02 |
| Trades that made money | 38 % | 36 % |
| Return a year | 2.1 % | 1.2 % |
| Just holding the same stocks with the same money invested | 4.5 % | 5.4 % |
| Return since 2 November 2026 | +1.4 % | −1.9 % |
| The list itself since 2 November 2026 | +0.7 % | −5.5 % |

The models had no forecasting skill on either list. What differed was the list: Trading 212 traded 20 large European companies and index funds, which held up. Alpaca traded the day's most volatile movers, which fell. The rest was luck. This Trading 212 setup made 1 % or more in 44 % of all eight-week windows since 2019, and lost money in 32 % of them.

So there was no prediction skill to copy to Alpaca. The lesson is to hold broad, solid things and stay out of the daily movers, and that is what both accounts do now. (The Prediction-Bot has had a new model since then, see [prediction-models.md](prediction-models.md).)

**What else was tested.** All eight Trading-Loop versions stayed far behind holding, and the Scalper lost money on real one-minute data. None of the tested ways to pick S&P 500 stocks (momentum, low volatility, size, equal weight; membership as of each date) beat the two index funds in both test periods, although that test flatters stock picking because many delisted companies are missing.

## Test results

Signal from the close, order at the next open, 0.05 % cost per side on Alpaca and 0.10 % on Trading 212, no interest on cash, no taxes, 20 % stop, **without** the emergency brake. Each cell: return a year / worst fall from a previous high. The US test uses SPY and QQQ, the Xetra test SXR8 and SXRV, because their history is longer.

| Period | Trend rule (default) | Always invested (switch off) | Holding both funds |
|---|---|---|---|
| US funds 2000–2025 | 7.7 % / −35 % | 8.1 % / −69 % | 8.0 % / −67 % |
| US funds 2004–2015 | 6.7 % / −20 % | 8.9 % / −53 % | 9.5 % / −54 % |
| US funds 2016–2025 | 13.3 % / −22 % | 17.4 % / −30 % | 17.6 % / −31 % |
| Xetra funds 2011–2015 | 15.4 % / −20 % | 21.3 % / −17 % | 21.6 % / −17 % |
| Xetra funds 2016–2025 | 11.0 % / −24 % | 16.1 % / −31 % | 16.3 % / −31 % |

2026 was kept aside and looked at once, after the rule was final:

| 2026 | Trend rule | Always invested |
|---|---|---|
| US funds, to 24 December | 0.0 % / −12 % | 9.5 % / −16 % |
| Xetra funds, to 23 December | 8.1 % / −13 % | 18.5 % / −13 % |
| US funds since 2 November | −5.0 % | −2.1 % |
| Xetra funds since 2 November | −5.2 % | +1.1 % |

How to read this:

- **The trend rule is insurance.** It roughly halved the big crashes and cost about 3–6 % a year since 2004. In quiet or quickly recovering markets, like 2026, it sells low and buys back higher.
- **Being always invested made more money** in every period, with falls of 50 % and more in 2000–2002 and 2008.
- **Neither earns steadily.** Over any 8 weeks of 2016–2025 the rule made at least 1 % in 60 % of cases and lost money in 25 %. The worst 8 weeks were −19 %.
- **Losing years of the rule:** 2000 −17 %, 2001 −3 %, 2002 −5 %, 2008 −9 %, 2011 −4 %, 2015 −7 %, 2022 −14 % (Xetra funds −21 %).
- **The emergency brake** would have stopped the trend rule once since 2000 (January 2002). With "always invested" it would have sold in October 2000, October 2008 and on 23 March 2020, the low of that crash. So with the rule switched off, expect the brake to sell near the bottom of such a crash; `TREND_MAX_DRAWDOWN` sets where.
- **Hindsight.** The rule and its values (200 days, 2 %) are textbook values and were not tuned, and the stop width was chosen on data before 2016. But choosing these two indices is partly hindsight: they were among the best of the last 15 years.

## Different risk limits

The Trend-Bot does not use the limits in [sizing-and-risk.md](sizing-and-risk.md), because they were made for many small stock positions.

| | Trend-Bot | Other bots |
|---|---|---|
| Invested at most | 98 % of its share | 30 % |
| Per position | 49 % | 10 % |
| Stop | 20 % | Prediction-Bot 15 %, Trading-Loop `risiko.py`, Scalper at most 5 % |
| Account drawdown that stops the bot | 30 % | Trading-Loop 10 %, Prediction-Bot on Trading 212 15 %, others none |
| 2 % loss of the account in one day | No purchases that day | Sells and pauses |
| Weak market, losing streak | No extra rule | Buys less, pauses 24 h |

An index often falls 5 to 10 % without a crash. A tight stop sells there and misses the recovery. Tighter stops made the long tests worse, not safer: with 10 % the 2000–2015 return fell from 4.5 % to 3.3 % a year and the worst fall grew from −35 % to −40 %. Change the two limits with `TREND_STOP_LOSS` and `TREND_MAX_DRAWDOWN` in `.env`.

The two accounts are watched separately. A swing of the Trend-Bot's funds also moves the account value that the other bots' daily-loss and drawdown limits look at.

## First start after the update

1. Weights saved before the Trend-Bot existed no longer count. Until you save new ones it is **Trend-Bot 100, all others 0**, on both brokers. The same weights now also split the Trading 212 account; `TRADING212_PREDICTION_SHARE` is gone.
2. Entries are paused after every restart. Switch on the Trend-Bot in its panel, for each broker.
3. Bots with weight 0 buy nothing more, but keep managing what they still own. The Trend-Bot uses that money once those positions are sold.
4. An index that is in a downtrend stays in cash until its close is 2 % above the average. The panel shows both thresholds.

## Orders

- Purchases are limit orders slightly above the current price. An unfilled one is canceled after 15 minutes and tried again, on Alpaca at most four times per fund and day.
- After a purchase the bot places one stop order for the whole position. It is good-till-canceled. Alpaca drops such orders after 90 days, and the bot then places a new one. If Alpaca refuses the stop, the bot tries up to five times a day. The panel says so while a fund has no stop there; the bot then watches the 20 % itself, as long as it is running.
- To sell, the bot first cancels the stop and then sells at the market. Between fill and stop, and between cancellation and sale, there is no protection at the broker, usually for less than a minute. It takes longer if the exchange interrupts trading or the sale is refused: the bot then waits or sends the sale again (Alpaca: at most three attempts a day; Trading 212: three at once, then one every 15 minutes). If a purchase on Alpaca fills only in parts, the stop follows after the rest is canceled, at most 15 minutes later.
- A stop does not guarantee a price: after an overnight gap the sale can be far lower.
- While a fund is being sold, nothing else on the same index is bought, even if the sale fills in parts.
- Trading 212 accepts at most 95 % of the free money for one order, and pending orders at most 120 % away from the price (both from its [staff's answers](https://community.trading212.com/t/pls-remove-stop-loss-value-is-too-far-from-the-current-market-price-solved/6794), not from its API documentation).

**Not tested:** no order has been sent to a real broker from here. Which of the Xetra funds your Trading 212 account offers is only known once it is connected; if none is available, the panel says so. Paper accounts pay no dividends, so the US funds will show slightly less than a real account.
