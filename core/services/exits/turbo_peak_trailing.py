"""Intrabar peak trailing exit reserved for outsized position surges."""

from __future__ import annotations

import math
from typing import Any, Mapping

TURBO_TRAIL_ARM_PCT = 0.018
TURBO_TRAIL_CALLBACK_PCT = 0.005
TURBO_TRAIL_REASON = "TURBO_PEAK_TRAILING_EXIT"
STATE_KEY = "turbo_peak_trailing"


def _number(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def _position_extra(position: Any) -> dict[str, Any] | None:
    if isinstance(position, dict):
        extra = position.get("extra")
        if not isinstance(extra, dict):
            extra = position["extra"] = {}
        return extra
    extra = getattr(position, "extra", None)
    return extra if isinstance(extra, dict) else None


def update_turbo_peak_trailing(
    position: Any,
    current_price: float,
    *,
    frame: Any = None,
    arm_pct: float = TURBO_TRAIL_ARM_PCT,
    callback_pct: float = TURBO_TRAIL_CALLBACK_PCT,
) -> dict[str, Any] | None:
    """Update persisted peak state and return evidence when the callback trips.

    The peak includes the current quote and the in-progress 1m candle extreme,
    while the callback is measured against the executable current quote.
    Percent values in returned evidence use human units (0.5 means 0.5%).
    """
    extra = _position_extra(position)
    side = str(
        position.get("side", "") if isinstance(position, Mapping)
        else getattr(getattr(position, "side", None), "value", getattr(position, "side", ""))
    ).upper()
    entry = _number(
        position.get("entry_price") if isinstance(position, Mapping)
        else getattr(position, "entry_price", None)
    )
    quote = _number(current_price)
    arm = _number(arm_pct)
    callback = _number(callback_pct)
    if (extra is None or side not in ("LONG", "SHORT") or entry is None
            or quote is None or entry <= 0 or quote <= 0 or arm is None
            or callback is None or arm <= 0 or callback <= 0):
        return None

    uid = str(
        extra.get("position_uid") or extra.get("position_id")
        or (position.get("position_uid") if isinstance(position, Mapping) else "")
        or (position.get("position_id") if isinstance(position, Mapping) else "")
        or (getattr(position, "open_timestamp_ms", 0) or "")
        or f"{side}:{entry:.12g}"
    )
    state = extra.get(STATE_KEY)
    if not isinstance(state, dict) or state.get("position_uid") != uid:
        state = {
            "position_uid": uid,
            "peak_price": entry,
            "trailing_armed": False,
        }
        extra[STATE_KEY] = state

    peak = _number(state.get("peak_price")) or entry
    live_high = live_low = None
    try:
        if frame is not None and len(frame) > 0 and not bool(frame.iloc[-1].get("is_closed", True)):
            live_high = _number(frame.iloc[-1].get("high"))
            live_low = _number(frame.iloc[-1].get("low"))
    except (AttributeError, KeyError, TypeError, ValueError, IndexError):
        pass

    favorable = [entry, quote]
    if side == "LONG" and live_high is not None and live_high > 0:
        favorable.append(live_high)
    if side == "SHORT" and live_low is not None and live_low > 0:
        favorable.append(live_low)
    peak = max(peak, *favorable) if side == "LONG" else min(peak, *favorable)
    move_pct = (peak - entry) / entry if side == "LONG" else (entry - peak) / entry
    armed = bool(state.get("trailing_armed")) or move_pct >= arm
    previously_triggered = bool(state.get("triggered"))
    drawdown = (peak - quote) / peak if side == "LONG" else (quote - peak) / peak
    triggered = previously_triggered or (armed and drawdown >= callback)
    state.update(
        position_uid=uid,
        peak_price=peak,
        trailing_armed=armed,
    )
    if not triggered:
        return None

    state.setdefault("triggered", True)
    details = {
        "reason": TURBO_TRAIL_REASON,
        "position_uid": uid,
        "side": side,
        "entry_price": entry,
        "peak_price": peak,
        "exit_price": quote,
        "drawdown_pct": drawdown * 100.0,
        "drawdown_fraction": drawdown,
        "peak_gain_pct": move_pct * 100.0,
        "arm_pct": arm * 100.0,
        "callback_pct": callback * 100.0,
        "trailing_armed": armed,
        "newly_triggered": not previously_triggered,
    }
    state["trigger_evidence"] = dict(details)
    return details


def clear_turbo_peak_trailing(position: Any) -> None:
    extra = _position_extra(position)
    if extra is not None:
        extra.pop(STATE_KEY, None)
