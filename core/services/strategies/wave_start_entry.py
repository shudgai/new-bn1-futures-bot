"""Persisted midline-break setup with Macro Gate retest authorization."""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

import pandas as pd

from core.services.candle_data import closed_entry_candles


_STATE_KEY = "kc_midline_wave_entry"
_SETUPS_KEY = "setups"
_OBSERVED_KEY = "last_observed_closed_bar"
_MIN_MA5_SLOPE_ATR = 0.05
_LATE_EXTENSION_ATR = 1.5
_MIN_LONG_KC_POSITION = 0.35
_MAX_SHORT_KC_POSITION = 0.65
_MAX_MACRO_BIAS_ATR = 1.2
_TIMEFRAME_MS = 60_000.0


def _number(row: Any, key: str) -> float | None:
    try:
        value = float(row.get(key))
    except (AttributeError, TypeError, ValueError, OverflowError):
        return None
    return value if math.isfinite(value) else None


def _bar_id(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(result) or result <= 0:
        return None
    return result if result >= 1e11 else result * 1000.0


def _wave_push_count(closed: pd.DataFrame, side: str) -> int:
    rows = closed.tail(20)
    pivots: list[tuple[str, float]] = []
    try:
        for index in range(1, len(rows) - 1):
            previous = rows.iloc[index - 1]
            current = rows.iloc[index]
            following = rows.iloc[index + 1]
            high = float(current["high"])
            low = float(current["low"])
            is_high = high > float(previous["high"]) and high > float(following["high"])
            is_low = low < float(previous["low"]) and low < float(following["low"])
            if is_high == is_low:
                continue
            pivot = ("HIGH", high) if is_high else ("LOW", low)
            if pivots and pivots[-1][0] == pivot[0]:
                more_extreme = (
                    pivot[1] > pivots[-1][1]
                    if pivot[0] == "HIGH"
                    else pivot[1] < pivots[-1][1]
                )
                if more_extreme:
                    pivots[-1] = pivot
            else:
                pivots.append(pivot)
    except (KeyError, TypeError, ValueError, OverflowError):
        return 0

    count = 0
    for index in range(len(pivots) - 3):
        first, second, third, fourth = pivots[index:index + 4]
        if side == "LONG":
            valid = (
                [first[0], second[0], third[0], fourth[0]]
                == ["LOW", "HIGH", "LOW", "HIGH"]
                and third[1] > first[1]
                and fourth[1] > second[1]
            )
        else:
            valid = (
                [first[0], second[0], third[0], fourth[0]]
                == ["HIGH", "LOW", "HIGH", "LOW"]
                and third[1] < first[1]
                and fourth[1] < second[1]
            )
        if valid:
            count += 1
    return count


def _persist(account: Any) -> bool:
    save_state = getattr(account, "save_state", None)
    if not callable(save_state):
        return False
    save_state()
    return True


def clear_wave_start_setup(account: Any, symbol: str) -> bool:
    state = getattr(account, "entry_filter_last", None)
    wave_state = state.get(_STATE_KEY) if isinstance(state, dict) else None
    setups = wave_state.get(_SETUPS_KEY) if isinstance(wave_state, dict) else None
    if not isinstance(setups, dict) or symbol not in setups:
        return False
    setups.pop(symbol, None)
    _persist(account)
    return True


def evaluate_wave_start_entry(
    frame: pd.DataFrame,
    quote: float,
    *,
    account: Any,
    symbol: str,
    requested_side: str | None = None,
) -> dict[str, Any] | None:
    """Observe a closed midline/MA cross, then authorize only a live retest."""
    if (
        account is None or not symbol
        or requested_side not in (None, "LONG", "SHORT")
        or not isinstance(frame, pd.DataFrame)
        or frame.empty
        or frame.attrs.get("timeframe_ms") != _TIMEFRAME_MS
        or "is_closed" not in frame.columns
        or bool(frame.iloc[-1].get("is_closed", True))
    ):
        return None

    positions = getattr(account, "positions", {})
    if isinstance(positions, Mapping) and symbol in positions:
        clear_wave_start_setup(account, symbol)
        return None

    closed = closed_entry_candles(frame)
    if len(closed) < 3:
        return None
    live = frame.iloc[-1]
    latest = closed.iloc[-1]
    previous = closed.iloc[-2]
    before_previous = closed.iloc[-3]
    live_bar_id = _bar_id(live.get("timestamp"))
    latest_bar_id = _bar_id(latest.get("timestamp"))
    previous_bar_id = _bar_id(previous.get("timestamp"))
    if (
        live_bar_id is None or latest_bar_id is None or previous_bar_id is None
        or live_bar_id - latest_bar_id != _TIMEFRAME_MS
        or latest_bar_id - previous_bar_id != _TIMEFRAME_MS
    ):
        return None

    state = getattr(account, "entry_filter_last", None)
    if not isinstance(state, dict):
        state = {}
        account.entry_filter_last = state
    wave_state = state.get(_STATE_KEY)
    if not isinstance(wave_state, dict):
        wave_state = {_SETUPS_KEY: {}, _OBSERVED_KEY: {}}
        state[_STATE_KEY] = wave_state
    setups = wave_state.get(_SETUPS_KEY)
    observed = wave_state.get(_OBSERVED_KEY)
    if not isinstance(setups, dict) or not isinstance(observed, dict):
        return None

    raw_observed = observed.get(symbol)
    try:
        observed_bar_id = float(raw_observed) if raw_observed is not None else None
    except (TypeError, ValueError, OverflowError):
        return None

    state_changed = False
    if observed_bar_id is None or not math.isfinite(observed_bar_id):
        observed[symbol] = latest_bar_id
        setups.pop(symbol, None)
        state_changed = True
    elif latest_bar_id > observed_bar_id:
        if latest_bar_id - observed_bar_id == _TIMEFRAME_MS:
            for side in ("LONG", "SHORT"):
                if requested_side not in (None, side):
                    continue
                middle = _number(latest, "kc_middle")
                previous_middle = _number(previous, "kc_middle")
                close = _number(latest, "close")
                previous_close = _number(previous, "close")
                ma5 = _number(latest, "ma5")
                previous_ma5 = _number(previous, "ma5")
                ma15 = _number(latest, "ma15")
                previous_ma15 = _number(previous, "ma15")
                opening = _number(latest, "open")
                atr = _number(previous, "atr")
                if not all(value is not None and value > 0 for value in (
                    middle, previous_middle, close, previous_close,
                    ma5, previous_ma5, ma15, previous_ma15, opening, atr,
                )):
                    continue
                if side == "LONG":
                    crossed_midline = previous_close <= previous_middle and close > middle
                    crossed_mas = previous_ma5 <= previous_ma15 and ma5 > ma15
                    directional_body = close > opening
                    aligned = middle > previous_middle
                else:
                    crossed_midline = previous_close >= previous_middle and close < middle
                    crossed_mas = previous_ma5 >= previous_ma15 and ma5 < ma15
                    directional_body = close < opening
                    aligned = middle < previous_middle
                ma5_steps = (
                    ma5 - previous_ma5,
                    previous_ma5 - _number(before_previous, "ma5")
                    if _number(before_previous, "ma5") is not None else 0.0,
                )
                slope_aligned = (
                    all(value > 0 for value in ma5_steps)
                    if side == "LONG"
                    else all(value < 0 for value in ma5_steps)
                )
                net_slope = abs(ma5 - float(_number(before_previous, "ma5") or ma5))
                if (
                    crossed_midline and crossed_mas and directional_body and aligned
                    and slope_aligned and net_slope >= _MIN_MA5_SLOPE_ATR * float(atr)
                ):
                    setups[symbol] = {
                        "side": side,
                        "setup_bar_id": latest_bar_id,
                        "setup_close": float(close),
                        "setup_atr": float(atr),
                    }
                    state_changed = True
                    break
        else:
            setups.pop(symbol, None)
            state_changed = True
        observed[symbol] = latest_bar_id
        state_changed = True

    setup = setups.get(symbol)
    if not isinstance(setup, dict):
        if state_changed:
            _persist(account)
        return None
    side = str(setup.get("side") or "").upper()
    if side not in ("LONG", "SHORT") or requested_side not in (None, side):
        if state_changed:
            _persist(account)
        return None

    try:
        setup_bar_id = float(setup["setup_bar_id"])
    except (KeyError, TypeError, ValueError, OverflowError):
        setups.pop(symbol, None)
        _persist(account)
        return None

    middle = _number(latest, "kc_middle")
    previous_middle = _number(previous, "kc_middle")
    atr = _number(latest, "atr")
    ma5_values = [_number(row, "ma5") for _, row in closed.iloc[-3:].iterrows()]
    ma15 = _number(latest, "ma15")
    previous_ma15 = _number(previous, "ma15")
    upper = _number(live, "kc_upper")
    lower = _number(live, "kc_lower")
    live_middle = _number(live, "kc_middle")
    raw_close = _number(live, "close")
    opening = _number(live, "open")
    high = _number(live, "high")
    low = _number(live, "low")
    try:
        price = float(quote)
    except (TypeError, ValueError, OverflowError):
        return None
    if (
        not all(value is not None and value > 0 for value in (
            middle, previous_middle, atr, ma15, previous_ma15,
            upper, lower, live_middle, raw_close, opening, high, low, *ma5_values,
        ))
        or not math.isfinite(price) or price <= 0
        or not lower < live_middle < upper
        or high < max(opening, raw_close, price)
        or low > min(opening, raw_close, price)
    ):
        return None

    kc_slope = float(middle) - float(previous_middle)
    aligned_trend = kc_slope > 0 if side == "LONG" else kc_slope < 0
    live_ma5 = float(_number(live, "ma5") or 0.0) + (price - float(raw_close)) / 5.0
    live_ma15 = float(_number(live, "ma15") or 0.0) + (price - float(raw_close)) / 15.0
    ma5_steps = [
        float(ma5_values[-2]) - float(ma5_values[-3]),
        float(ma5_values[-1]) - float(ma5_values[-2]),
        live_ma5 - float(ma5_values[-1]),
    ]
    directional_slopes = (
        all(value > 0 for value in ma5_steps)
        if side == "LONG"
        else all(value < 0 for value in ma5_steps)
    )
    ma_aligned = (
        price > live_ma5 > live_ma15 and live_ma5 > float(ma5_values[-1])
        if side == "LONG"
        else price < live_ma5 < live_ma15 and live_ma5 < float(ma5_values[-1])
    )
    net_slope = abs(live_ma5 - float(ma5_values[-2]))
    if (
        not aligned_trend or not directional_slopes or not ma_aligned
        or net_slope < _MIN_MA5_SLOPE_ATR * float(atr)
    ):
        if side == "LONG" and (
            not aligned_trend or live_ma5 <= live_ma15
        ):
            setups.pop(symbol, None)
            state_changed = True
        elif side == "SHORT" and (
            not aligned_trend or live_ma5 >= live_ma15
        ):
            setups.pop(symbol, None)
            state_changed = True
        if state_changed:
            _persist(account)
        return None

    width = float(upper) - float(lower)
    if width <= 0:
        return None
    kc_position = (price - float(lower)) / width
    if (
        side == "LONG" and kc_position > _MIN_LONG_KC_POSITION
    ) or (
        side == "SHORT" and kc_position < _MAX_SHORT_KC_POSITION
    ):
        if state_changed:
            _persist(account)
        return None

    bias_atr = abs(price - live_ma15) / float(atr)
    if bias_atr > _MAX_MACRO_BIAS_ATR:
        if state_changed:
            _persist(account)
        return None
    push_count = _wave_push_count(closed, side)
    if push_count >= 2 and bias_atr > _LATE_EXTENSION_ATR:
        if state_changed:
            _persist(account)
        return None

    body = abs(price - float(opening))
    upper_wick = float(high) - max(float(opening), price)
    lower_wick = min(float(opening), price) - float(low)
    if (
        (side == "LONG" and price <= float(opening))
        or (side == "SHORT" and price >= float(opening))
        or (side == "LONG" and upper_wick > body)
        or (side == "SHORT" and lower_wick > body)
    ):
        if state_changed:
            _persist(account)
        return None

    from core.gates.macro_candle_structure_gate import (
        MTF_KC_DIRECTIONAL_ENTRY,
        MacroCandleStructureGate,
    )

    allowed, _reason = MacroCandleStructureGate(
        max_bias_atr=_MAX_MACRO_BIAS_ATR,
    ).can_open(
        side,
        {
            "open": float(opening),
            "high": float(high),
            "low": float(low),
            "close": price,
        },
        {
            "kc_upper": float(upper),
            "kc_lower": float(lower),
            "kc_middle": float(live_middle),
            "ma15": live_ma15,
            "ma15_previous": float(previous_ma15),
            "kc_middle_previous": float(previous_middle),
            "kc_middle_current": float(middle),
            "atr": float(atr),
            "ma5": live_ma5,
            "ma5_current": live_ma5,
        },
        symbol=symbol,
        entry_pattern="CONTINUATION",
        structure_confirmation=MTF_KC_DIRECTIONAL_ENTRY,
        structure_confirmed=True,
    )
    if not allowed:
        if state_changed:
            _persist(account)
        return None

    if state_changed and not _persist(account):
        return None
    return {
        "action": "ENTER",
        "type": (
            "AUTHORIZED_BY_MIDLINE_BREAK_LONG"
            if side == "LONG"
            else "AUTHORIZED_BY_MIDLINE_BREAK_SHORT"
        ),
        "side": side,
        "price": price,
        "close_price": price,
        "is_midline_break": True,
        "wave_start_strategy": True,
        "entry_phase": "KC_MIDLINE_RETEST",
        "breakout_bar_id": setup_bar_id,
        "confirmation_bar_id": live_bar_id,
        "pair_confirmation_bar_id": latest_bar_id,
        "pending_signal_id": (
            f"WAVE_MIDLINE_RETEST:{side}:{int(setup_bar_id)}:{int(live_bar_id)}"
        ),
        "entry_atr": float(atr),
        "live_ma5": live_ma5,
        "live_ma15": live_ma15,
        "kc_position": kc_position,
        "ma15_bias_atr": bias_atr,
        "wave_push_count": push_count,
        "reason": "KC_MIDLINE_BREAK_SETUP_RETEST_CONFIRMED",
    }
