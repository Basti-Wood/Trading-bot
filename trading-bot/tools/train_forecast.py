"""Build app/forecast_model.json, the Prediction-Bot's shared model, and test it on years it has not seen.

    python tools/train_forecast.py --data candles --through 2025          # train on 2003 to 2025, write the file
    python tools/train_forecast.py --data candles --test 2022 2026        # one model per year, trained on the years before
    python tools/train_forecast.py --data candles --test 2022 2026 --stocks SAP.DE SIE.DE --index EXS1.DE

The first run downloads the S&P 500 members of every year (Wikipedia) and their daily candles (Yahoo Finance) into
the --data folder: about 800 files in 20 minutes. Files older than 30 days are downloaded again. It needs only the bot's
own packages and about 4 GB of memory.
Companies that vanished from Yahoo are missing, so results are a little too good (docs/prediction-models.md).
"""
import argparse
from concurrent.futures import ProcessPoolExecutor
from functools import partial
import hashlib
import html
import json
from pathlib import Path
import re
import sys
import time

import numpy as np
import pandas as pd
import requests
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.linear_model import LinearRegression

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.forecast import FEATURES, HORIZON, features, score  # noqa: E402

FILE = Path(__file__).resolve().parents[1] / "app" / "forecast_model.json"
FIRST_YEAR = 2003
MISS = ["std5", "std20", "std60", "std250", "span20"]
# Found on 2010 to 2021; docs/prediction-models.md has the alternatives.
SETTINGS = {"max_iter": 400, "learning_rate": .03, "max_leaf_nodes": 63, "min_samples_leaf": 2000,
            "l2_regularization": 100, "max_features": .5, "early_stopping": False, "random_state": 0}


def download(url, **params):
    for attempt in range(6):
        response = requests.get(url, params=params, timeout=60, headers={"User-Agent": "Mozilla/5.0 (compatible; trading-bot)"})
        if response.ok or response.status_code == 404:
            return response
        time.sleep(15 * (attempt + 1))
    response.raise_for_status()


def members(folder):
    """{year: S&P 500 tickers in Yahoo's spelling}, from Wikipedia's list as it stood each 5 January."""
    path = folder / "members.json"
    saved = json.loads(path.read_text()) if path.exists() else {}
    for year in map(str, range(2008, pd.Timestamp.now().year + 1)):
        if year in saved:
            continue
        pages = download("https://en.wikipedia.org/w/api.php", action="query", prop="revisions", format="json", rvlimit=1,
                         titles="List of S&P 500 companies", rvstart=f"{year}-01-05T00:00:00Z", rvdir="older", rvprop="ids")
        revision = next(iter(pages.json()["query"]["pages"].values()))["revisions"][0]["revid"]
        text = download("https://en.wikipedia.org/w/index.php", oldid=revision).text
        tables = [[[html.unescape(re.sub(r"<[^>]+>", "", cell)).strip() for cell in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row, re.S)]
                   for row in re.findall(r"<tr.*?</tr>", table, re.S)] for table in re.findall(r"<table.*?</table>", text, re.S)]
        rows = max(tables, key=len)
        column = next(i for i, name in enumerate(rows[0]) if re.search("ticker|symbol", name, re.I))
        names = {row[column].split(":")[-1].strip().upper().replace(".", "-") for row in rows[1:] if len(row) > column}
        saved[year] = sorted(name for name in names if re.fullmatch(r"[A-Z][A-Z\-]{0,6}", name))
        path.write_text(json.dumps(saved))
        time.sleep(3)
    return {int(year): set(names) for year, names in saved.items()}


def candles(folder, symbol):
    """Split- and dividend-adjusted daily candles without broken rows, or None."""
    path = folder / f"{symbol}.csv"
    if not path.exists() or time.time() - path.stat().st_mtime > 30 * 86400:
        result = download(f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}", period1=0, period2=int(time.time()),
                          interval="1d", events="split,div").json()["chart"]["result"]
        frame = pd.DataFrame()
        if result and "timestamp" in result[0]:
            data, zone = result[0]["indicators"], result[0]["meta"]["exchangeTimezoneName"]
            days = pd.to_datetime(result[0]["timestamp"], unit="s", utc=True).tz_convert(zone).tz_localize(None).normalize()
            frame = pd.DataFrame({key: data["quote"][0][key] for key in ("open", "high", "low", "close", "volume")}, index=days, dtype=float)
            factor = pd.Series(data.get("adjclose", [{}])[0].get("adjclose") or frame.close, index=days, dtype=float) / frame.close
            frame[["open", "high", "low", "close"]] = frame[["open", "high", "low", "close"]].mul(factor.where(factor > 0).ffill().fillna(1.), axis=0)
        if len(frame) or not path.exists():  # a stock that has vanished since keeps its old candles
            frame.to_csv(path)
        time.sleep(1)
    frame = pd.read_csv(path, index_col=0, parse_dates=True)
    if len(frame) < 400:
        return None
    prices = ["open", "high", "low", "close"]
    frame = frame.loc[(frame[prices] > 0).all(axis=1), prices]
    frame = frame[~frame.index.duplicated(keep="last")]
    frame["high"], frame["low"] = frame[["open", "high", "close"]].max(axis=1), frame[["open", "low", "close"]].min(axis=1)
    before, after = frame.close / frame.close.shift(1), frame.close.shift(-1) / frame.close
    frame = frame[~((before > 1.5) & (after < .72) | (before < .67) & (after > 1.4))]  # single wrong prints
    jumps = frame.index[(frame.close / frame.close.shift(1) - 1).pipe(lambda move: (move > 1) | (move < -.7))]
    return frame[frame.index > jumps[-1]] if len(jumps) else frame  # reused tickers and missing splits


def rows(folder, index, symbol):
    """A stock's inputs, its outcome (next open to the open HORIZON days later) and that outcome's place."""
    frame = candles(folder, symbol)
    if frame is None or len(frame) < 400:
        return None
    table = features(frame, index).astype("float32")
    table["outcome"] = np.log(frame.open.shift(-1 - HORIZON) / frame.open.shift(-1)).reindex(table.index)
    table["symbol"] = symbol
    return table[table.index.year >= FIRST_YEAR].reset_index(names="date")


def load(folder, symbols, index):
    with ProcessPoolExecutor(4) as pool:
        parts = [part for part in pool.map(partial(rows, folder, candles(folder, index)), symbols, chunksize=8) if part is not None]
    return pd.concat(parts, ignore_index=True).sort_values(["date", "symbol"], ignore_index=True)


def short(values, digits=6):
    return [float(f"{value:.{digits}g}") for value in values]


def version(end, model):
    """Named after the content: a model built again with other prices or settings must not pass for the old one."""
    return f"{end[:4]}-{hashlib.sha256(json.dumps(model).encode()).hexdigest()[:8]}"


def train(table, end):
    """The model that could have been built at `end`: only outcomes known two weeks before it are used."""
    table = table[(table.date < pd.Timestamp(end) - pd.Timedelta(days=14)) & table.outcome.notna()]
    unit = table.usual * HORIZON ** .5
    # What it learns: the stock's place among all members over the next five days, risk taken into account.
    place = (table.outcome / unit).clip(-4, 4).groupby(table.date).rank(pct=True)
    every_other_day = pd.factorize(table.date)[0] % 2 == 0
    learner = HistGradientBoostingRegressor(**SETTINGS).fit(table.loc[every_other_day, FEATURES].to_numpy(),
                                                            (place[every_other_day] - .5) * 3)
    trees = {"root": [], "column": [], "value": [], "right": []}
    for (tree,) in learner._predictors:
        nodes, start = tree.nodes, len(trees["column"])
        leaf = nodes["is_leaf"].astype(bool)
        assert (nodes["left"][~leaf] == np.flatnonzero(~leaf) + 1).all()  # the lower branch always comes next
        base = float(learner._baseline_prediction.item()) / SETTINGS["max_iter"]
        trees["root"].append(start)
        trees["column"] += np.where(leaf, -1, nodes["feature_idx"].astype(int)).tolist()
        trees["value"] += short(np.where(leaf, nodes["value"] + base, nodes["num_threshold"]))
        trees["right"] += np.where(leaf, 0, nodes["right"].astype(int) + start).tolist()
    # How far prices usually move, from five measures of volatility.
    volatility, moved = np.log(table[MISS].clip(lower=.001)), np.log(table.outcome.abs().clip(lower=5e-4))
    line = LinearRegression().fit(volatility, moved)
    ratio = np.exp(moved - line.predict(volatility))
    share = [0, *np.arange(.05, 1, .05).round(2).tolist(), .98]
    model = {"horizon": HORIZON, "trained_through": str(pd.Timestamp(end).date() - pd.Timedelta(days=1)),
             "drift": round(float((np.expm1(table.outcome) / unit).median()), 4), "typical": short(table[FEATURES].median()),
             "miss": {"constant": round(float(line.intercept_ + np.log(ratio.mean())), 4),
                      "weights": dict(zip(MISS, short(line.coef_, 4))), "share": share,
                      "ratio": [0, *short(np.quantile(ratio / ratio.mean(), share[1:]), 4)]}, "trees": trees}
    return {"version": version(end, model), **model}


def test(table, forecast):
    """How close the forecasts came, and whether the stocks they preferred really did better."""
    real, known = np.expm1(table.outcome), table.outcome.notna()
    table, real, forecast = table[known], real[known], forecast[known]
    miss, unchanged = (real - forecast.price).abs(), real.abs()  # shares of the price on the day of the forecast
    order = pd.DataFrame({"date": table.date, "a": forecast.edge.groupby(table.date).rank(), "b": real.groupby(table.date).rank()})
    daily = order.groupby("date")[["a", "b"]].corr().iloc[0::2, 1]
    return {"forecasts": len(table), "within 3 %": (miss <= .03).mean(), "no change within 3 %": (unchanged <= .03).mean(),
            "average miss": miss.mean(), "no change misses by": unchanged.mean(),
            "direction right": ((forecast.price > 0) == (real > 0)).mean(), "order (0 = luck, 1 = perfect)": daily.mean()}


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--data", type=Path, default=Path("candles"), help="folder for downloaded candles")
    parser.add_argument("--through", type=int, help="train through this year and write the model file")
    parser.add_argument("--test", type=int, nargs=2, metavar=("FROM", "TO"), help="years to test, each with a model of its own")
    parser.add_argument("--stocks", nargs="*", help="Yahoo symbols to test on instead of the S&P 500 members")
    parser.add_argument("--index", default="SPY", help="Yahoo symbol of those stocks' home index fund")
    options = parser.parse_args()
    options.data.mkdir(parents=True, exist_ok=True)
    listed = members(options.data)
    table = load(options.data, sorted(set().union(*listed.values())), "SPY")
    years = table.date.dt.year.clip(lower=min(listed))
    table = table[[symbol in listed[year] for symbol, year in zip(table.symbol, years)]]
    print(f"{len(table)} days of {table.symbol.nunique()} stocks, {table.date.min().date()} to {table.date.max().date()}")
    if options.through:
        model = train(table, f"{options.through + 1}-01-01")
        model["stocks"] = [name.replace("-", ".") for name in sorted(listed[max(listed)])]
        FILE.write_text("{" + ",\n".join(f"{json.dumps(key)}: {json.dumps(value)}" for key, value in model.items()) + "}\n")
        print(f"{FILE}: {len(model['trees']['root'])} trees, trained through {model['trained_through']}")
    if options.test:
        sample = load(options.data, options.stocks, options.index) if options.stocks else table
        parts = []
        for year in range(options.test[0], options.test[1] + 1):
            model, days = train(table, f"{year}-01-01"), sample[sample.date.dt.year == year]
            unit = days.usual * HORIZON ** .5
            edge = unit * score(days[FEATURES], {key: np.array(value) for key, value in model["trees"].items()})
            parts.append((days, pd.DataFrame({"edge": edge, "price": edge + unit * model["drift"]})))
            print(year, {key: round(float(value), 4) for key, value in test(*parts[-1]).items()}, flush=True)
        print("all", {key: round(float(value), 4) for key, value in test(*map(pd.concat, zip(*parts))).items()})


if __name__ == "__main__":
    main()
