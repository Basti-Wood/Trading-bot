"""Price forecasts for the Prediction-Bot, five trading days ahead.

One boosted-tree model serves every stock on both brokers. It learned from the daily candles of the S&P 500 stocks
since 2003 and ships ready-made in forecast_model.json (built by tools/train_forecast.py); the bot itself trains
nothing. docs/prediction-models.md compares all tested models.

A forecast has two parts: the usual drift (stocks rise a little on average, riskier ones more) and the model's edge,
how much better or worse than the other stocks it expects this one to do. Next to it stands the typical miss: how
far the real price usually lands from such a forecast.
"""
from itertools import product
import json
from math import comb
from pathlib import Path

import numpy as np
import pandas as pd

from .store import utcnow

MODEL = json.loads((Path(__file__).parent / "forecast_model.json").read_text(encoding="utf-8"))
HORIZON = MODEL["horizon"]           # trading days
STOCKS = frozenset(MODEL["stocks"])  # US stocks like those the model learned from; the scanner offers only these
HISTORY = 252                        # completed candles needed before the first forecast
CHECKED = 250                        # past forecasts compared with the real prices
SESSIONS = 90                        # candles in the dashboard's chart
# The model's inputs, grouped as the dashboard explains them. The order is part of the model.
GROUPS = {
    "Kurs der letzten Tage": ["r1", "r2", "r5", "r10", "night", "day", "close_in_range", "rsi2", "low20"],
    "Kurs der letzten Monate": ["r20", "r60", "r120", "momentum", "nights20", "high250", "high20", "average50",
                                "average200", "rsi14"],
    "Schwankung": ["swing5", "swing250", "level", "range"],
    "Vergleich mit dem Markt": ["beta", "ahead5", "ahead20", "ahead120"],
    "Marktlage": ["m_r1", "m_r5", "m_r20", "m_r120", "m_swing", "m_close_in_range", "m_average200", "m_level"]}
FEATURES = [name for names in GROUPS.values() for name in names]
TREES = {key: np.array(values) for key, values in MODEL["trees"].items()}


def dates(bars):
    """The candles' calendar days. They are stamped with their exchange's midnight, for London and Berlin at different
    moments of the same day."""
    return (bars.index + pd.Timedelta(hours=12)).normalize()


def location(bars):
    """Where the close sits in the day's range, from -0.5 (low) to 0.5 (high)."""
    return ((bars.close - bars.low) / (bars.high - bars.low).replace(0, np.nan)).fillna(.5) - .5


def market_state(index):
    """The state of the stock's home market, from an index fund's candles."""
    log, move = np.log(index.close), np.log(index.close).diff()
    usual = move.rolling(60).std().clip(lower=.004)

    def change(days):
        return (log - log.shift(days)) / usual / days ** .5
    return pd.DataFrame({
        "market": move, "m_r1": move / usual, "m_r5": change(5), "m_r20": change(20), "m_r120": change(120),
        "m_swing": np.log(move.rolling(20).std() / move.rolling(250).std()), "m_close_in_range": location(index),
        "m_average200": (log - np.log(index.close.rolling(200).mean())) / usual / 200 ** .5,
        "m_level": np.log(move.rolling(20).std())})


def features(bars, index):
    """One row per completed day. Everything is measured in the stock's own usual daily move, so that one model fits
    calm and wild stocks in any market and currency."""
    close, log = bars.close, np.log(bars.close)
    move, span = log.diff(), np.log(bars.high / bars.low)
    usual = move.rolling(60).std().clip(lower=.004)
    # On a day without a candle of the index (a holiday there) it did not move, and its state is carried over, for up
    # to three days.
    market = market_state(index).set_axis(dates(index)).reindex(dates(bars)).set_axis(bars.index)
    index_move, market = market.pop("market").fillna(0), market.ffill(limit=3)
    beta = (move.rolling(120).cov(index_move) / index_move.rolling(120).var()).clip(-1, 4)
    night, up, size = np.log(bars.open / close.shift(1)), move.clip(lower=0), move.abs()

    def scaled(distance, days):
        return distance / usual / days ** .5

    def ahead(days):
        return scaled(log - log.shift(days) - beta * index_move.rolling(days).sum(), days)
    table = pd.DataFrame({
        "r1": move / usual, "r2": move.shift(1) / usual, "r5": scaled(log - log.shift(5), 5),
        "r10": scaled(log - log.shift(10), 10), "night": night / usual, "day": np.log(close / bars.open) / usual,
        "close_in_range": location(bars),
        "rsi2": (up.rolling(2).sum() / size.rolling(2).sum().replace(0, np.nan)).fillna(.5),
        "low20": scaled(log - log.rolling(20).min(), 20),
        "r20": scaled(log - log.shift(20), 20), "r60": scaled(log - log.shift(60), 60),
        "r120": scaled(log - log.shift(120), 120), "momentum": scaled(log.shift(20) - log.shift(250), 230),
        "nights20": scaled(night.rolling(20).sum(), 20),
        "high250": scaled(log - log.rolling(250, min_periods=200).max(), 250),
        "high20": scaled(log - log.rolling(20).max(), 20),
        "average50": scaled(log - np.log(close.rolling(50).mean()), 50),
        "average200": scaled(log - np.log(close.rolling(200).mean()), 200),
        "rsi14": (up.rolling(14).mean() / size.rolling(14).mean().replace(0, np.nan)).fillna(.5),
        "swing5": np.log(move.rolling(5).std().clip(lower=1e-4) / usual),
        "swing250": np.log(move.rolling(20).std().clip(lower=1e-4) / move.rolling(250, min_periods=200).std()),
        "level": np.log(usual), "range": np.log(span.clip(lower=1e-4) / span.rolling(20).mean().clip(lower=1e-4)),
        "beta": beta, "ahead5": ahead(5), "ahead20": ahead(20), "ahead120": ahead(120)}).join(market)[FEATURES]
    # Not for the trees, but for the size of a forecast and its typical miss.
    table["usual"] = usual
    for days in (5, 20, 60, 250):
        table[f"std{days}"] = move.rolling(days, min_periods=min(days, 120)).std()
    table["span20"] = (span ** 2).rolling(20).mean() ** .5
    return table.replace([np.inf, -np.inf], np.nan).dropna()


def score(rows, trees=TREES):
    """The model's answer per row: every tree is walked from its root to a leaf, then the leaves are added up."""
    rows, column, value, right = np.asarray(rows, float), trees["column"], trees["value"], trees["right"]
    node = np.tile(trees["root"], (len(rows), 1))
    while (inner := column[node] >= 0).any():
        lower = np.take_along_axis(rows, np.maximum(column[node], 0), axis=1) <= value[node]
        node = np.where(inner, np.where(lower, node + 1, right[node]), node)
    return value[node].sum(axis=1)


def explain(row):
    """(the model's answer for one row, what each group of inputs adds to it).

    Every combination of groups is tried, the others at their typical values. A group's share is its effect averaged
    over all orders in which the groups can join (Shapley values), so the shares add up to the answer.
    """
    count = len(GROUPS)
    joined = np.array(list(product((False, True), repeat=count)))
    scores = score(np.where(np.repeat(joined, [len(names) for names in GROUPS.values()], axis=1), row, MODEL["typical"]))
    weight = np.array([1 / (count * comb(count - 1, size)) for size in range(count)] + [0])
    size = joined.sum(axis=1)[:, None]
    return scores[-1], (np.where(joined, weight[size - 1], -weight[size]) * scores[:, None]).sum(axis=0)


def expected_miss(table):
    """How far a stock's price usually moves within HORIZON days, from its volatility: a fixed formula."""
    rule = MODEL["miss"]
    return np.exp(rule["constant"] + sum(weight * np.log(table[name].clip(lower=.001))
                                         for name, weight in rule["weights"].items()))


def typical_miss(table, bars):
    """Average distance (share of the price) between today's forecast and the real price.

    The fixed formula learns from this stock: if its price really moved 20 % further than expected in the last
    250 days, the answer grows by 20 %.
    """
    expected = expected_miss(table)
    moved = np.log(bars.close / bars.close.shift(HORIZON)).abs()
    known = pd.concat([moved, expected.shift(HORIZON)], axis=1).dropna().tail(250)
    factor = known.iloc[:, 0].mean() / known.iloc[:, 1].mean() if len(known) >= 60 else 1.
    return float(expected.iloc[-1] * min(1.5, max(.7, factor)))


def chance_within(margin, miss):
    """How often the real price lands within `margin` of a forecast whose typical miss is `miss`."""
    return float(np.interp(margin / miss, MODEL["miss"]["ratio"], MODEL["miss"]["share"]))


def predict(config, symbol, bars, index):
    """(today's forecast, chart of the past ones) from a stock's and its index's completed daily candles."""
    table = features(bars, index)
    if table.empty or table.index[-1] != bars.index[-1]:
        raise ValueError(f"{symbol}: {HISTORY} vollständige Tageskerzen und der Vergleichsindex sind nötig, "
                         f"{len(bars)} Kerzen liegen vor")
    row, unit, margin = table.iloc[-1], table.usual.iloc[-1] * HORIZON ** .5, config.prediction_error_margin
    answer, impacts = explain(row[FEATURES].to_numpy(float))
    close, usual, edge = float(bars.close.iloc[-1]), float(MODEL["drift"] * unit), float(answer * unit)
    miss, chart = typical_miss(table, bars), history(table, bars, margin)
    return {"symbol": symbol, "at": utcnow(), "bar_at": bars.index[-1].isoformat(), "model_version": MODEL["version"],
            "last_close": close, "price": close * (1 + usual + edge), "expected_return": usual + edge,
            "usual_return": usual, "edge": edge, "miss": miss, "margin": margin, "within": chance_within(margin, miss),
            "size": min(1., margin / miss), "score": chart["score"],
            "drivers": [{"name": name, "impact": float(impact * unit)} for name, impact in zip(GROUPS, impacts)],
            "forecast_signal": "BUY" if edge > config.prediction_min_edge else "SELL" if edge < 0 else "HOLD",
            "min_edge": config.prediction_min_edge, "horizon": f"next {HORIZON} trading days",
            "target_session": bars.attrs.get("target_session"),
            "market_timezone": bars.attrs.get("market_timezone", "America/New_York"),
            "source_signature": bars.attrs.get("source_signature"), "trading_mode": config.trading_mode}, chart


def history(table, bars, margin):
    """Forecasts for days the model never learned from, next to the close HORIZON trading days later."""
    past = table[table.index >= pd.Timestamp(MODEL["trained_through"], tz="UTC") + pd.Timedelta(days=1)]
    past = past.tail(CHECKED + HORIZON)
    close, real = bars.close.reindex(past.index), bars.close.shift(-HORIZON).reindex(past.index)
    price = close * (1 + past.usual * HORIZON ** .5 * (MODEL["drift"] + score(past[FEATURES])))
    # Measured against the price on the day of the forecast: dividing by the forecast would favour high forecasts,
    # dividing by the real price low ones.
    off, known, result = (real - price) / close, real.notna(), None
    if known.any():
        miss = off[known].abs()
        result = {"days": len(miss), "within": float((miss <= margin).mean()), "miss": float(miss.mean()),
                  "unchanged_miss": float((real / close - 1).abs()[known].mean()),
                  "direction": float(((price > close) == (real > close))[known].mean()),
                  "rose": float((real > close)[known].mean())}
    first = max(0, len(bars) - SESSIONS)
    line = [{"x": int(position) + HORIZON - first, "made": day.isoformat(), "price": float(price[day]),
             "real": float(real[day]) if known[day] else None, "off": float(off[day]) if known[day] else None}
            for day, position in zip(past.index, bars.index.get_indexer(past.index)) if position + HORIZON >= first]
    candles = [{"at": day.isoformat(), **{key: float(candle[key]) for key in ("open", "high", "low", "close")}}
               for day, candle in bars.tail(SESSIONS).iterrows()]
    return {"at": utcnow(), "margin": margin, "horizon": HORIZON, "bars": candles, "line": line, "score": result}


def refresh(config, store, symbol, bars, index):
    """Make a stock's forecast and keep it, with its chart, for the decision and the dashboard."""
    forecast, chart = predict(config, symbol, bars, index)
    store.set(f"prediction:{symbol}", forecast)
    store.set(f"prediction_chart:{symbol}", chart)
    store.set(f"prediction_error:{symbol}", None)


def problem(config, forecast, now):
    """Why a stored forecast must not be used, or None."""
    made_with = forecast.get("model_version"), forecast.get("min_edge"), forecast.get("margin")
    if made_with != (MODEL["version"], config.prediction_min_edge, config.prediction_error_margin):
        return "Neues Modell oder neue Einstellungen; die nächste Prognose folgt"
    try:
        age = (pd.Timestamp(now) - pd.Timestamp(forecast["bar_at"])).total_seconds()
    except (KeyError, TypeError, ValueError):
        return "Alter der Prognose unklar"
    return None if 0 <= age <= 7 * 86400 else "Tageskerzen sind zu alt für eine Prognose"


def percent(value, digits=2):
    return f"{value * 100:+.{digits}f} %".replace(".", ",")


def decide(config, forecast, now, news="HOLD"):
    """(BUY, SELL or HOLD, reason). News can only stop a purchase, never start a trade."""
    if stale := problem(config, forecast, now):
        return "HOLD", stale
    signal, edge = forecast["forecast_signal"], percent(forecast["edge"])
    if signal == "SELL":
        return signal, f"Prognose schwächer als der Markt ({edge} in {HORIZON} Tagen)"
    if signal == "HOLD":
        return signal, f"Vorsprung zum Markt zu klein ({edge} in {HORIZON} Tagen, nötig {percent(forecast['min_edge'], 1)})"
    if news == "SELL":
        return "HOLD", f"Vorsprung zum Markt {edge}, aber die Nachrichten sprechen gegen einen Kauf"
    return signal, f"Vorsprung zum Markt {edge} in {HORIZON} Tagen"
