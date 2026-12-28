# Price forecasts: which models were tested, how close they came, what the 3 % margin does

The Prediction-Bot asks one question every day: *what will this stock cost in five trading days, and will it do better than the others?* In December 2026 its three old models were compared with 30 others on the stocks both accounts trade. The best one replaced them. This page shows all results, including the bad ones.

**In short**

* The new model puts the stocks in the right order a little better than chance. That held for both brokers' stocks and, weaker, in the years 2022–2026, which it had never seen. The three old models could not do it in those years.
* No model predicts the exact price. In 2022–2026 a forecast for five trading days ahead landed within 3 % of the real price in 58 % of cases for the S&P 500 stocks and in 67 % for the European list. "The price stays the same" does almost as well.
* In the tests the bot earned 0.5 % to 4 % of its budget a year more than holding the same stocks with the same money invested. That is too little and too uneven to call it proven.
* The 3 % margin makes positions smaller in stocks that are hard to forecast. It does not make the forecasts better.

## What a forecast consists of

**Price in five trading days = today's close × (1 + usual rise + edge)**

* **Usual rise.** Stocks rise a little on average, risky ones more. The bot takes 0.09 × the stock's usual daily move × √5. For a stock that usually moves 1.5 % a day that is +0.3 %.
* **Edge.** How much better or worse than the other stocks the model expects this one to do. This is the model's real work.
* **Usual miss.** How far the real price usually lands from such a forecast. It follows from how much the stock has been moving lately, and is corrected by what really happened to this stock in the last 250 days.

The model is 400 boosted decision trees with up to 63 leaves each. It learned from the daily candles of the S&P 500 stocks since 2003 (two million stock days; the trees use every second day) and looks at 35 inputs: the stock's last days and months, how much it swings, how it did compared with the market, and the state of the market itself. The same model serves both brokers.

## How the models were tested

**Stocks.** Four lists: the 20 European stocks of the Trading 212 list, 11 much-traded US stocks and funds, an imitation of the bot's own Alpaca scanner for every single day, and all S&P 500 members of each day.

**Years.** Every forecast uses only what was known on that day; each model learns from earlier years only, and the shared models were rebuilt every January. All choices were made on **2010–2021**. The years **2022–2026** stayed closed until the choice was final and were then opened once.

**Three questions:**

1. **How close?** A miss is the distance between forecast and real price, in percent of the price on the day of the forecast. "Closer" says how much smaller the average miss is than that of the simplest guess, *the price stays the same*.
2. **Right order?** Does the model put the stocks of a day in the right order? 0 is pure chance, 1 would be perfect. In brackets stands the t-value: above 3 it is hardly luck.
3. **Money?** The bot's rules with 0.1 % cost per order, compared with simply holding all stocks of the list with the same share of money invested.

The tests count from the next opening, when the bot can buy, to the opening five trading days later. The dashboard compares closing prices.

## Results on the older years (2010–2021), five days ahead

| Model | 20 European stocks: closer | order | US stocks: closer | order |
|---|---:|---:|---:|---:|
| **Simple rules** | | | | |
| The price stays the same | 0.0 % | – | 0.0 % | – |
| Usual rise by risk, no model | +0.9 % | +0.006 (0.6) | +0.7 % | −0.003 (−0.3) |
| The stock's own average rise of 6 years | +0.5 % | +0.021 (2.1) | +0.5 % ᵇ | +0.026 (2.7) ᵇ |
| **The old bot: three models per stock** | | | | |
| Ridge regression | −0.2 % | +0.017 (2.0) | −0.5 % ᵃ | +0.013 (2.8) ᵃ |
| Extra Trees | −0.1 % | +0.020 (2.4) | −0.3 % ᵃ | +0.015 (3.1) ᵃ |
| Histogram Gradient Boosting | −2.2 % | +0.015 (2.1) | −2.8 % ᵃ | +0.010 (2.5) ᵃ |
| The middle of the three | 0.0 % | +0.021 (2.5) | −0.4 % ᵃ | +0.015 (3.2) ᵃ |
| **Other models, one per stock** | | | | |
| AR (last days' moves) | +0.1 % | +0.020 (2.3) | +0.1 % ᵃ | +0.011 (2.3) ᵃ |
| ARMA | −2.6 % | +0.025 (2.8) | −1.4 % ᵇ | +0.024 (3.0) ᵇ |
| Exponential smoothing (ETS) | −0.1 % | −0.003 (−0.5) | 0.0 % ᵇ | −0.001 (−0.1) ᵇ |
| Theta | +0.3 % | +0.023 (2.0) | +0.4 % ᵇ | +0.013 (1.5) ᵇ |
| Ridge, 39 inputs | −0.7 % | +0.029 (3.2) | −1.4 % ᵃ | +0.012 (2.5) ᵃ |
| Lasso | −2.0 % | +0.026 (3.0) | – | – |
| Nearest neighbours | −0.3 % | +0.021 (2.7) | – | – |
| Support vector regression | +0.4 % | +0.023 (2.4) | – | – |
| Extra Trees | −0.1 % | +0.020 (2.3) | – | – |
| Gradient boosting | −1.3 % | +0.013 (1.6) | – | – |
| **Ready-made AI models for time series, used as they are** | | | | |
| Chronos-Bolt (Amazon), from prices | −0.6 % | +0.035 (2.9) | −1.2 % ᵇ | +0.029 (3.0) ᵇ |
| Chronos-Bolt, from daily moves | −0.6 % | +0.003 (0.3) | −0.6 % ᵇ | −0.004 (−0.5) ᵇ |
| Chronos-2 (Amazon), from prices | −2.7 % | −0.030 (−2.1) | −1.5 % ᵇ | −0.019 (−1.5) ᵇ |
| Chronos-2, from daily moves | −0.9 % | +0.024 (1.4) | – | – |
| TimesFM 2.5 (Google), from prices | −1.9 % | −0.019 (−1.1) | – | – |
| TimesFM 2.5, from daily moves | −4.0 % | −0.026 (−1.0) | – | – |
| **One shared model, learned from the S&P 500 stocks** | | | | |
| Ridge | +1.0 % | +0.018 (1.7) | +0.8 % | +0.012 (1.4) |
| Neural network (MLP) | +0.9 % | +0.020 (1.8) | +0.8 % | +0.010 (1.1) |
| Neural network GRU, reads 60 days | +0.9 % | +0.026 (2.4) | +0.8 % | +0.012 (1.3) |
| Neural network LSTM, reads 60 days | +0.9 % | +0.022 (2.1) | +0.8 % | +0.011 (1.3) |
| Neural network TCN, reads 60 days | +0.9 % | +0.019 (1.7) | +0.8 % | +0.009 (1.1) |
| Neural network Transformer, reads 60 days | +0.9 % | +0.019 (1.7) | +0.8 % | +0.010 (1.1) |
| Extra Trees | +1.0 % | +0.037 (3.4) | +0.8 % | +0.018 (2.1) |
| Random Forest | +1.0 % | +0.030 (2.8) | +0.8 % | +0.020 (2.6) |
| CatBoost | +1.0 % | +0.032 (3.1) | +0.8 % | +0.023 (2.9) |
| XGBoost | +1.0 % | +0.030 (2.9) | +0.8 % | +0.028 (3.7) |
| LightGBM | +1.0 % | +0.037 (3.7) | +0.8 % | +0.028 (4.0) |
| LightGBM, bigger | +1.0 % | +0.041 (4.5) | +0.7 % | +0.031 (5.2) |
| scikit-learn boosted trees | +1.0 % | +0.035 (3.5) | +0.8 % | +0.028 (4.2) |
| **scikit-learn boosted trees, bigger (chosen)** | +1.0 % | +0.040 (4.3) | +0.7 % | +0.030 (5.0) |

ᵃ 150 of the S&P 500 stocks. ᵇ 41 US stocks. Without a letter: all S&P 500 members. A dash means not tested there. The ready-made AI models were only asked on every 5th to 20th trading day, because they are slow. They may also have seen some of these prices when they were trained.

What the table says:

* **Nobody gets much closer than "the price stays the same".** The best models make the average miss about 1 % smaller: 2.65 % instead of 2.68 % for the European stocks. Most of that comes from the usual rise, not from cleverness.
* **The old bot's models were no closer than that simple guess**, and one of them (Histogram Gradient Boosting) was clearly further off because its forecasts were far too big.
* **One shared model beats one model per stock**, even on the European stocks it never saw. A single stock has too little history to learn from.
* **Decision trees order the stocks better than neural networks.**
* **The ready-made AI models were all further off than the simple guess.** Only Chronos-Bolt put the stocks in a useful order, but less well than the chosen model on the same days (0.035 against 0.045 for the European stocks, 0.029 against 0.038 for the US stocks).
* The trees of scikit-learn, LightGBM, XGBoost and CatBoost are about equally good. The bot uses scikit-learn, which it needs anyway.

One model for only the 20 European stocks was tried too, in 16 kinds: from 2.3 % further away to 0.4 % closer, order at most 0.015. Twenty stocks are not enough to learn from.

## Which settings matter

Order (see question 2) on the older years for different settings; the first five blocks with LightGBM, the last two with the final scikit-learn model.

| Setting | Tried | All S&P 500 stocks | 20 European stocks |
|---|---|---:|---:|
| **Years to learn from** | 3 | 0.006 | 0.016 |
| | 6 | 0.018 | 0.015 |
| | 12 | 0.028 | 0.035 |
| | **about 20 (all since 2003)** | 0.027 | 0.035 |
| **What it learns** (20 years) | the stock's distance from the day's average | 0.027 | 0.035 |
| | **the stock's place in the day's order** | 0.028 | 0.037 |
| **Days ahead** (20 years) | 1 | 0.026 | 0.038 |
| | **5** | 0.028 | 0.037 |
| | 20 | 0.007 | 0.005 |
| **Inputs** (20 years) | only the stock itself | 0.022 | 0.029 |
| | plus the comparison with the market | 0.021 | 0.029 |
| | plus the state of the market and volume | 0.028 | 0.037 |
| | **the same without volume** | 0.029 | 0.032 |
| **Size of the trees** (6 years) | 7 leaves | 0.011 | 0.012 |
| | 15 leaves | 0.013 | 0.018 |
| | 31 leaves | 0.018 | 0.015 |
| | 63 leaves | 0.019 | 0.017 |
| **Final model: trees × leaves** | 200 × 31 | 0.028 | 0.035 |
| | **400 × 63** | 0.030 | 0.040 |
| | 400 × 127 | 0.031 | 0.041 |
| | 800 × 63 | 0.030 | 0.037 |
| **Final model: how old it may get** | **1 year** | 0.030 | 0.040 |
| | 3 years | 0.028 | 0.043 |

* **A long history matters most.** Three years teach it almost nothing, 12 to 20 years a lot.
* **One day ahead** is just as easy to put in order, but the expected gain of one day is smaller than the trading costs. **Twenty days ahead** nothing works.
* **Volume is not needed.** That is lucky, because Alpaca's free data only contains the volume of one exchange.
* Averaging several models brought nothing measurable. Bigger trees than 400 × 63 brought nothing either.
* A model that is three years old still works, so there is no need to train it every day.

## The check on the years 2022–2026

These years were opened once, after the model, its settings and the trading rules were final. Two things were known before: a preview of the dashboard had shown a few forecasts for 2026 once the choice was final, and the old bot had been replayed on 2019–2026 earlier ([trend-bot.md](trend-bot.md)).

One mistake was corrected afterwards. On exchange days without a price for the European index fund (up to three a year), its last move was counted again. The European numbers for 2022–2026 are calculated again without it: the bot's return fell from 4.0 to 3.9 % a year and its extra from 1.2 to 1.0 %, everything else rounds to the same number. The older European numbers still contain it (one to five days a year). The model and all US numbers are not affected.

| | All S&P 500 stocks | Scanner stocks | 11 US stocks | 20 European stocks |
|---|---:|---:|---:|---:|
| **Forecast within 3 % of the real price** | 58.4 % | 47.7 % | 54.3 % | 67.2 % |
| "The price stays the same" within 3 % | 58.4 % | 47.5 % | 54.1 % | 66.9 % |
| Average miss | 3.3 % | 4.4 % | 3.8 % | 2.7 % |
| Closer than "the price stays the same" | 0.0 % | +0.6 % | +0.6 % | +0.7 % |
| Direction right | 52 % | 53 % | 54 % | 55 % |
| Always saying "up" | 53 % | 53 % | 54 % | 55 % |
| **Order (t)** | 0.021 (2.3) | 0.038 (2.8) | 0.004 (0.2) | 0.037 (2.8) |
| Order on the older years, for comparison | 0.030 (5.0) | 0.047 (6.5) | 0.044 (4.0) | 0.040 (4.3) |

The old bot's models on exactly the same days (the middle of its three forecasts):

| | 150 S&P 500 stocks | 11 US stocks | 20 European stocks |
|---|---:|---:|---:|
| Closer than "the price stays the same", old | −1.1 % | −1.5 % | −0.9 % |
| Closer, **new** | +0.1 % | +0.6 % | +0.7 % |
| Order (t), old | −0.001 (−0.2) | 0.004 (0.2) | −0.012 (−0.9) |
| Order (t), **new** | 0.021 (2.1) | 0.004 (0.2) | 0.037 (2.8) |

* **The skill at picking stocks shrank, but it is still there** for the European list, the scanner stocks and the S&P 500 as a whole. Among the 11 US stocks it was gone, and in 2023 it was missing almost everywhere.
* **The prices themselves were hardly closer than the simple guess**, and the direction was right no more often than by always saying "up". US stocks moved more than in the older years, so every method hit less often: 58 % instead of 66 % for the S&P 500 stocks.
* **A model that was never renewed after 2021 was about as good** as one renewed every year.

## What the 3 % margin does

`PREDICTION_ERROR_MARGIN=0.03` is the distance from the real price that counts as acceptable. The bot uses it in three places:

1. **Position size.** If a stock's forecasts usually miss by more than 3 %, its "Einsatz pro Aktie" (10 % of the bot's budget) shrinks in proportion: at a usual miss of 6 % to one half. Another limit is stricter for calm stocks (at most 1 % of the budget at risk with a 15 % stop, so 6.7 % per stock). The margin therefore only bites above a usual miss of about 4.5 %.
2. **An honest chance.** The dashboard shows how likely today's forecast lands within 3 %. On average that was honest in 2022–2026: 60 % promised and 58 % reached for the S&P 500 stocks, 68 % and 67 % for the European list. High promises were too high, though: where it said about 84 %, only 76 % came true (S&P 500).
3. **A check.** For every stock it shows how many of the last 250 forecasts landed within 3 %, next to the simple guess.

**The margin does not make forecasts more accurate**, it makes the bot more careful. It costs a little return, because the wildest stocks also brought the biggest gains (table below). A strict version, *only buy stocks with a usual miss up to 3 %*, was clearly worse and is not used.

## Does it make money?

The bot buys above an edge of 0.3 %, sells below 0, uses a stop of 15 % and invests at most 30 % of its budget. "Extra" is the return per year beyond holding all stocks of the list with the same share of money invested.

| | All S&P 500 stocks | Scanner stocks | 11 US stocks | 20 European stocks |
|---|---:|---:|---:|---:|
| **2010–2021**, the years used for choosing | | | | |
| Bot, return on its budget per year | 6.9 % | 6.6 % | 5.3 % | 3.5 % |
| Whole list, same money invested | 4.5 % | 3.7 % | 3.6 % | 3.1 % |
| Extra (t) | +2.5 % (1.6) | +2.9 % (2.1) | +1.7 % (2.0) | +0.5 % (0.6) |
| Worst fall from a previous high | 18 % | 8 % | 7 % | 15 % |
| **2022–2026**, opened once | | | | |
| Bot, return on its budget per year | 3.3 % | 7.7 % | 3.6 % | 3.9 % |
| Whole list, same money invested | 2.7 % | 3.4 % | 1.9 % | 2.9 % |
| Extra (t) | +0.9 % (0.4) | +4.2 % (1.6) | +1.7 % (1.4) | +1.0 % (0.8) |
| Money invested on average | 26 % | 20 % | 9 % | 18 % |
| Worst fall from a previous high | 7 % | 6 % | 5 % | 5 % |
| Trades per year | 180 | 147 | 66 | 76 |
| Trades that made money | 56 % | 58 % | 58 % | 58 % |

* The returns count the bot's whole budget. Most of it stays in cash, for which no interest is counted. "Extra" is the average of the daily differences, so it can be slightly off from subtracting the two lines above it.
* **The gains are uneven.** For the S&P 500 and the scanner stocks about 70 % of the older extra came from 2020 alone. In 2017 the bot was behind on all four lists, in 2023 on three of them.
* The old bot's models and rules, in the same test for 2022–2026 with two of three votes: 1.4 % a year against 3.3 % for the European list, 1.6 % against 4.2 % for the 11 US stocks.
* Without the 3 % margin the bot would have earned 0.2 to 1.5 % a year more on the older years, and between nothing and 1 % more in 2022–2026.

**Selling rules with the new model, older years, extra per year:**

| Rule | All S&P 500 stocks | Scanner stocks | 11 US stocks | 20 European stocks |
|---|---:|---:|---:|---:|
| Before: stop 5 %, target 10 % | 1.4 % | 1.7 % | −0.1 % | −0.1 % |
| Stop 5 %, no target | 2.7 % | 3.1 % | 1.4 % | 0.7 % |
| Stop 15 %, target 10 % | 2.5 % | 1.8 % | 1.5 % | 0.7 % |
| Stop 15 %, no target | 4.0 % | 3.8 % | 1.7 % | 0.7 % |
| **The same with the 3 % margin (in the bot)** | 2.5 % | 2.9 % | 1.7 % | 0.5 % |
| Only stocks with a usual miss up to 3 % | −0.4 % | 0.4 % | −0.3 % | −0.1 % |

A tight stop sells good stocks on a bad day, and a target cuts off the best ones.

## What to keep in mind

* **The edge is small.** It shows over hundreds of trades, not in a single one. About four of ten trades lose.
* **No money test reached the bar of t = 3.** The order of the stocks is better than chance; that this leaves a profit after costs is not proven.
* **Companies that disappeared are missing** from the free price data (Yahoo Finance): it has only 268 S&P 500 stocks for 2003 and 443 for 2021. That makes all results a little too good.
* The European list and the 11 US stocks were picked by hand, knowing which companies did well. The fairest numbers are those of all S&P 500 stocks.
* Taxes, currency fees and gaps at the opening beyond the 0.1 % cost are not included. The news filter could not be tested.
* Past results promise nothing. The Prediction-Bot starts with weight 0; test it on the paper accounts.

## Settings

| `.env` | Default | Meaning |
|---|---|---|
| `PREDICTION_MIN_EDGE` | `0.003` | Buy when the edge is larger than this (0.3 %) |
| `PREDICTION_STOP_LOSS` | `0.15` | Emergency stop below the purchase price |
| `PREDICTION_ERROR_MARGIN` | `0.03` | The 3 % margin |

## Rebuild the model

The bot needs no training, and a model three years old did as well as a fresh one. If you want one that includes the year 2026, run this in the `trading-bot` folder in January. It takes about half an hour, mostly for downloading prices, and needs about 4 GB of free memory. The bot keeps running meanwhile:

```sh
docker compose run --rm --no-deps -v ./app:/app/app -v ./tools:/app/tools -v ./candles:/app/candles trading-bot python tools/train_forecast.py --data candles --through 2026
docker compose up -d --build
```

The first command writes `app/forecast_model.json`, the second one restarts the bot with it. The dashboard's track record then starts anew after the last year the model has seen, because only later days are an honest test.

With `--test 2022 2026` instead of `--through 2026` the tool repeats the check above for these years and writes nothing. Without Docker, `python tools/train_forecast.py …` does the same.
