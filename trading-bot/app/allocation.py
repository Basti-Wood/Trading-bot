"""Bot budget and per-bot weights, adjustable from the dashboard without a restart.

The budget is the share of account equity (optionally capped in dollars) that the
automatic traders may use together. Weights split that budget between them.
External holdings are observed and stay outside the bots' allowances.
"""
import math

from . import sizing

BOTS = ("trend", "daily", "loop", "scalp")
TRADING212_BOTS = ("trend", "daily", "loop")  # the scalper needs minute data and trades on Alpaca only
NAMES = {"trend": "Trend-Bot", "daily": "Prediction-Bot", "loop": "Trading-Loop", "scalp": "Scalper"}
DEFAULT_WEIGHTS = {"trend": 100, "daily": 0, "loop": 0, "scalp": 0}


def allocation(config, store):
    saved = store.get("allocation") or {}
    weights = {k: v for k, v in (saved.get("weights") or {}).items() if k in BOTS}
    # Weights saved before the Trend-Bot existed do not count: it takes over until the user saves new ones.
    renewed = bool(weights) and "trend" not in weights
    weights = {**DEFAULT_WEIGHTS, **({} if renewed else weights)}
    return {"capital_fraction": saved.get("capital_fraction", config.capital_fraction),
            "capital_cap": saved.get("capital_cap", config.capital),
            "weights": weights, "renewed": renewed, "trend_filter": saved.get("trend_filter", True),
            "sizing": sizing.settings(config, store), "saved_at": saved.get("at")}


def validate(body):
    """Clean dashboard input or raise ValueError with a message for the user."""
    try:
        fraction = float(body["capital_fraction"])
        cap = float(body.get("capital_cap") or 0)
        # A bot the dashboard does not send keeps weight 0.
        weights = {bot: float(body["weights"].get(bot, 0)) for bot in BOTS}
    except (AttributeError, KeyError, TypeError, ValueError):
        raise ValueError("Budget, Obergrenze und Gewichtungen als Zahlen angeben")
    if not math.isfinite(fraction) or not .01 <= fraction <= 1:
        raise ValueError("Bot-Budget muss zwischen 1 % und 100 % des Kontos liegen")
    if not math.isfinite(cap) or cap != 0 and not 100 <= cap <= 10000000:
        raise ValueError("Obergrenze muss 0 (keine) oder zwischen 100 und 10.000.000 USD liegen")
    if any(not math.isfinite(w) or not 0 <= w <= 100 for w in weights.values()):
        raise ValueError("Jede Gewichtung muss zwischen 0 und 100 liegen")
    if sum(weights.values()) <= 0:
        raise ValueError("Mindestens ein Bot braucht eine Gewichtung über 0")
    result = {"capital_fraction": fraction, "capital_cap": cap, "weights": {k: round(v, 1) for k, v in weights.items()},
              "trend_filter": body.get("trend_filter") is not False}
    cleaned = sizing.validate(body.get("sizing"))
    if cleaned:
        result["sizing"] = cleaned
    return result


def managed(config):
    """True for the combined portfolio and each of its child strategies."""
    return config.coordinated or config.trading_mode == "both"


def bot_capital(config, store, equity):
    """Capital all automatic traders may use together at the current equity."""
    if not managed(config):
        return config.sizing_capital(equity)
    current = allocation(config, store)
    base = max(0., equity) * current["capital_fraction"]
    return min(base, current["capital_cap"]) if current["capital_cap"] else base


def free_money(store, capital, cash, positions):
    """What a purchase may spend: all bots together stay within their common budget, whichever of them holds the rest."""
    return min(cash, capital - sum(abs(float(p["market_value"])) for p in positions if store.owner(p["symbol"])))


def bot_share(config, store, strategy=None, among=BOTS):
    """This bot's fraction of the bot capital; among: the bots that share this account."""
    if not managed(config):
        return config.strategy_fraction
    weights = {k: v for k, v in allocation(config, store)["weights"].items() if k in among}
    total = sum(weights.values())
    return weights.get(strategy or config.trading_mode, 0) / total if total else 0.
