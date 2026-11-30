"""Today's one-minute candles for the Scalper panel, with its levels and fills. Chart code never places orders."""
import math

import pandas as pd

from .scalper import NY, regular


def finite(value):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def scalp_trades(orders):
    """Filled scalper buys and the sells that closed them (bracket legs or the bot's own exits)."""
    out = []
    for order in orders:
        if "-scalp-" not in (order.get("client_order_id") or ""):
            continue
        for item in [order, *(order.get("legs") or [])]:
            price, at = finite(item.get("filled_avg_price")), item.get("filled_at")
            if price and at and item.get("status") in {"filled", "partially_filled"}:
                out.append({"at": at, "side": item.get("side"), "price": price, "qty": finite(item.get("filled_qty"))})
    return sorted(out, key=lambda t: t["at"])


def day_chart(symbol, frame, now, row=None, trades=()):
    """Completed regular-session bars of today, VWAP and the scalper's EMA 9/21, its levels and fills."""
    now = pd.Timestamp(now)
    bars = regular(frame) if frame is not None else None
    if bars is None or bars.empty:
        bars = pd.DataFrame(columns=["open", "high", "low", "close", "volume"], dtype=float)
    else:
        bars = bars[~bars.index.duplicated(keep="last")].sort_index()
        bars = bars[(bars.index.tz_convert(NY).date == now.tz_convert(NY).date()) & (bars.index + pd.Timedelta(minutes=1) <= now)]
    typical = (bars.high + bars.low + bars.close) / 3
    volume = bars.volume.cumsum().where(lambda v: v > 0)
    indicators = {"vwap": ((typical * bars.volume).cumsum() / volume).fillna(typical),
                  "ema9": bars.close.ewm(span=9, adjust=False).mean(), "ema21": bars.close.ewm(span=21, adjust=False).mean()}
    levels = None
    if row and row.get("close") is not None and row.get("target") is not None:
        levels = {"probability": row.get("probability"), "bar_at": row.get("bar_at"), "close": row["close"],
                  "target_price": row["close"] + row["target"], "stop_price": row["close"] - row["stop"]}
    return {"symbol": symbol, "day": str(now.tz_convert(NY).date()), "at": now.isoformat(),
            "bars": [{"at": at.isoformat(), **{k: finite(r[k]) for k in ("open", "high", "low", "close", "volume")}}
                     for at, r in bars.iterrows()],
            "indicators": {k: [finite(v) for v in series] for k, series in indicators.items()},
            "levels": levels, "trades": list(trades)}
