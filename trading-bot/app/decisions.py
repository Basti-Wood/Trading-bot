"""Translate a market outlook into an action for this strategy's holdings."""
from .allocation import NAMES


def position_context(config, store, symbol, positions):
    position = next((p for p in positions if p["symbol"] == symbol), None)
    qty = float(position["qty"]) if position else 0.0
    claimed = bool(store.get(f"owned:{symbol}", False))
    owner = store.owner(symbol) if config.coordinated else config.trading_mode if claimed else None
    return {
        "qty": qty,
        "owned": qty > 0 and claimed,
        "strategy": owner or ("external" if qty else None),
        "avg_entry_price": position.get("avg_entry_price") if position else None,
        "unrealized_pl": position.get("unrealized_pl") if position else None,
        "unrealized_plpc": position.get("unrealized_plpc") if position else None,
    }


def not_ours(owner):
    """Why this bot leaves shares alone that another bot or the user bought."""
    return f"Diese Aktien gehören {f'dem {NAMES[owner]}' if owner in NAMES else 'dir selbst'}; dieser Bot fasst sie nicht an"


def position_decision(signal, reason, position):
    """Neutral is WAIT when flat, HOLD when owned; only bearish evidence sells.

    Entry cost never vetoes a bearish exit. Protective exits are handled by the
    engine before forecasts and override this discretionary decision.
    """
    if position["qty"] < 0:
        return "WAIT", "Leerverkaufte Aktie auf dem Konto; bitte selbst prüfen, der Bot fasst sie nicht an"
    if position["qty"] > 0 and not position["owned"]:
        return "WAIT", not_ours(position["strategy"])
    if position["owned"]:
        if signal == "SELL":
            return "SELL", reason + "; wird verkauft, egal ob mit Gewinn oder Verlust"
        if signal == "BUY":
            return "HOLD", reason + "; schon im Depot, kein Nachkauf"
        return "HOLD", reason + "; bleibt im Depot"
    if signal == "BUY":
        return "BUY", reason
    return "WAIT", reason
