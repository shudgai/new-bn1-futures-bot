"""Shared, fail-closed confirmation for ordinary P3 KC midline exits."""

import math
from typing import Any, Dict, Optional

from core.services.candle_data import closed_entry_candles


def p3_midline_exit_evidence(
    frame: Any, side: str, frame_5m: Any = None, frame_15m: Any = None,
) -> Optional[Dict[str, Any]]:
    """Return P3 evidence only when 1m and both HTFs confirm reversal."""
    side = str(side or "").upper()
    if side not in {"LONG", "SHORT"} or frame is None:
        return None
    try:
        timeframe_ms = getattr(frame, "attrs", {}).get("timeframe_ms")
        if timeframe_ms is not None and int(timeframe_ms) != 60_000:
            return None
        closed = closed_entry_candles(frame)
        if len(closed) < 2:
            return None
        current, previous = closed.iloc[-1], closed.iloc[-2]
        close = float(current["close"])
        opening = float(current["open"])
        middle = float(current["kc_middle"])
        ma5 = float(current["ma5"])
        prev_ma5 = float(previous["ma5"])
        upper = float(current["kc_upper"])
        prev_upper = float(previous["kc_upper"])
        lower = float(current["kc_lower"])
        prev_lower = float(previous["kc_lower"])
        values = (close, opening, middle, ma5, prev_ma5, upper, prev_upper, lower, prev_lower)
        if not all(math.isfinite(value) and value > 0 for value in values):
            return None
        if side == "LONG":
            passed = (
                close < middle and close < ma5
                and middle < float(previous["kc_middle"])
                and upper < prev_upper and ma5 < prev_ma5
                and close < opening
            )
        else:
            passed = (
                close > middle and close > ma5
                and middle > float(previous["kc_middle"])
                and lower > prev_lower and ma5 > prev_ma5
                and close > opening
            )
        if not passed:
            return None
        from core.gates.htf_trend_lock import htf_reversal_evidence
        htf = htf_reversal_evidence(frame, side, frame_5m, frame_15m)
        if htf is None:
            return None
        return {
            "p3_close": close,
            "p3_kc_middle": middle,
            "p3_ma5": ma5,
            "p3_prev_ma5": prev_ma5,
            "p3_kc_upper": upper,
            "p3_prev_kc_upper": prev_upper,
            "p3_kc_lower": lower,
            "p3_prev_kc_lower": prev_lower,
            **htf,
        }
    except (AttributeError, KeyError, TypeError, ValueError, IndexError, OverflowError):
        return None
