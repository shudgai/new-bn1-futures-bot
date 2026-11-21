"""Closed-bar MA3/Keltner reversal evidence shared by exits and atomic flips."""

import math

from core.services.candle_data import closed_entry_candles


def ma3_kc_rail_turn(frame, position):
    """Return a side-reversal signal only when the position is at least three bars old."""
    if not isinstance(position, dict) or frame is None:
        return None
    side = str(position.get("side") or "").upper()
    if side not in ("LONG", "SHORT"):
        return None
    closed = closed_entry_candles(frame)
    required = {
        "timestamp", "open", "high", "low", "close", "atr", "ma3", "ma5",
        "kc_upper", "kc_lower",
    }
    if len(closed) < 2 or not required.issubset(closed.columns):
        return None
    try:
        previous, current = closed.iloc[-2], closed.iloc[-1]
        opened_at = float(position.get("open_timestamp") or position.get("opened_at") or 0.0)
        stamp = float(current["timestamp"])
        if opened_at < 1e11:
            opened_at *= 1000.0
        if stamp < 1e11:
            stamp *= 1000.0
        values = [
            float(current[key]) for key in
            ("open", "high", "low", "close", "atr", "ma3", "ma5", "kc_upper", "kc_lower")
        ] + [
            float(previous[key]) for key in ("ma3", "kc_upper", "kc_lower")
        ]
        if (not all(math.isfinite(value) and value > 0 for value in values)
                or not math.isfinite(opened_at) or opened_at <= 0
                or stamp - opened_at < 3 * 60_000
                or float(current["high"]) < max(float(current["open"]), float(current["close"]))
                or float(current["low"]) > min(float(current["open"]), float(current["close"]))):
            return None
        opening, high, low, close, atr, ma3, ma5, upper, lower, prev_ma3, prev_upper, prev_lower = values
        if side == "LONG":
            valid = (
                close < opening
                and ma3 < prev_ma3
                and ma3 <= ma5
                and upper < prev_upper
                and high >= upper - 0.15 * atr
            )
            target = "SHORT"
        else:
            valid = (
                close > opening
                and ma3 > prev_ma3
                and ma3 >= ma5
                and lower > prev_lower
                and low <= lower + 0.15 * atr
            )
            target = "LONG"
        if not valid:
            return None
        return {
            "side": target,
            "bar_id": float(current["timestamp"]),
            "reason": "EXIT_BY_MA3_KC_RAIL_TURN",
        }
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, IndexError):
        return None
