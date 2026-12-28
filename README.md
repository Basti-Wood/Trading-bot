# Signal Room trading bot

A dashboard with trading bots for **Alpaca** (US stocks and funds) and **Trading 212 Invest** (European listings), both on paper/demo accounts by default. Setup and all details: [trading-bot/README.md](trading-bot/README.md).

By default one strategy trades on both brokers, the **Trend-Bot**: it holds the S&P 500 and the Nasdaq 100 while they are above their 200-day average, and cash otherwise. The rule, its test results including the bad years, and its risk limits are in [trading-bot/docs/trend-bot.md](trading-bot/docs/trend-bot.md).

Three more bots are included and start with weight 0:

- **Prediction-Bot:** one forecasting model, learned from 20 years of S&P 500 stocks, estimates each stock's price in five trading days on both brokers. The bot buys the stocks that should beat the market. Over 30 models were compared for it; all results are in [trading-bot/docs/prediction-models.md](trading-bot/docs/prediction-models.md). News from a Llama model behind your FreeLLM proxy can stop a purchase.
- **Trading-Loop:** strategy files from `trading-bot/trading-loop`, stress-tested and tuned per stock.
- **Scalper:** many short trades a day on liquid US stocks, only where the morning test made money after costs. Alpaca only.

The dashboard shows the money and return of each account and of both together, every decision with its reason, and the orders. You set the share of each bot there. The two accounts have separate cash, orders and risk checks. See [Trading 212 setup](trading-bot/docs/trading212.md) for API permissions and market data.
