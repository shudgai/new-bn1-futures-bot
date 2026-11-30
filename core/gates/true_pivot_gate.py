"""Mathematically-confirmed true peak / true valley gates (Fail-Closed).

User directive: 「可以用數學算出是不是真谷底真峰頂嗎？若行不是真峰谷就不要開倉平倉」
- OPEN_LONG requires a mathematically-confirmed TRUE VALLEY.
- OPEN_SHORT requires a mathematically-confirmed TRUE PEAK.
- Closing LONG requires a TRUE PEAK; closing SHORT requires a TRUE VALLEY.
- Safety exits (① emergency + ④ GROSS_STAGED_PROFIT_LOCK) bypass upstream
  via holding_protection_gate.is_safety_exit_reason.

Math (closed bars only, never the live bar):
    closed  = confirmed closed candles (closed_entry_candles)
    pivot   = closed.iloc[-2]
    confirm = closed.iloc[-1]
    left     = the closed candle immediately before the candidate pivot
    TRUE VALLEY:
        p.low < left.low; later lows stay above p.low; c.close > c.open;
        c.close > (p.open + p.close) / 2;
        |c.close - c.open| >= 0.35 * confirm_atr;
        (c.close - p.low) >= 0.45 * pivot_atr
    TRUE PEAK: p.high > left.high; later highs stay below p.high; mirrored
    candle-body and ATR checks. A swing pivot is local; it need not exceed
    every earlier high/low in the loaded history.
"""
from __future__ import annotations

import math
from typing import Any, Dict, Optional, Tuple

import pandas as pd

TRUE_PIVOT_MIN_CONFIRM_BODY_ATR = 0.35
TRUE_PIVOT_MIN_REVERSAL_ATR = 0.45
_MIN_CLOSED_BARS = 4


def _finite(value: Any) -> Optional[float]:
    try:
        v = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return v if math.isfinite(v) else None


def _bar_atr(row: Any, atr_override: Optional[float]) -> Optional[float]:
    v = _finite(row.get("atr")) if row is not None else None
    if v is not None and v > 0:
        return v
    o = _finite(atr_override)
    return o if o is not None and o > 0 else None


def true_pivot_confirmed(
    frame: Any,
    required_pivot: str,
    atr_override: Optional[float] = None,
) -> Tuple[bool, str, Dict[str, Any]]:
    """Return (ok, code, details). Fail-Closed on any invalid input."""
    try:
        from core.services.candle_data import closed_entry_candles

        closed_df = closed_entry_candles(frame)
    except Exception:
        closed_df = None
    if not isinstance(closed_df, pd.DataFrame) or len(closed_df) < _MIN_CLOSED_BARS:
        return False, "NOT_TRUE_PIVOT_INSUFFICIENT_CLOSED_BARS", {}

    side = str(required_pivot or "").upper()
    if side not in {"PEAK", "VALLEY"}:
        return False, "NOT_TRUE_PIVOT_BAD_PIVOT", {}

    # The peak/valley itself stays fixed while confirmation develops. Scan a
    # four-closed-bar window so the MA/shape confirmation is not forced onto
    # the single bar immediately after the extreme.
    lowest_candidate = max(1, len(closed_df) - 5)
    invalid_ohlc = False
    missing_atr = False
    for pivot_idx in range(len(closed_df) - 2, lowest_candidate - 1, -1):
        pivot = closed_df.iloc[pivot_idx]
        left = closed_df.iloc[pivot_idx - 1]
        after = closed_df.iloc[pivot_idx + 1:]
        p_open = _finite(pivot.get("open"))
        p_high = _finite(pivot.get("high"))
        p_low = _finite(pivot.get("low"))
        p_close = _finite(pivot.get("close"))
        left_high = _finite(left.get("high"))
        left_low = _finite(left.get("low"))
        if None in (p_open, p_high, p_low, p_close, left_high, left_low):
            invalid_ohlc = True
            continue
        if p_high < p_low:
            invalid_ohlc = True
            continue
        pivot_atr = _bar_atr(pivot, atr_override)
        if pivot_atr is None:
            missing_atr = True
            continue

        for confirm_idx in range(pivot_idx + 1, len(closed_df)):
            confirm = closed_df.iloc[confirm_idx]
            c_open = _finite(confirm.get("open"))
            c_high = _finite(confirm.get("high"))
            c_low = _finite(confirm.get("low"))
            c_close = _finite(confirm.get("close"))
            if None in (c_open, c_high, c_low, c_close):
                invalid_ohlc = True
                continue
            if c_high < c_low:
                invalid_ohlc = True
                continue
            confirm_atr = _bar_atr(confirm, atr_override)
            if confirm_atr is None:
                missing_atr = True
                continue

            if side == "VALLEY":
                not_revisited = bool((after["low"] > p_low).all())
                ok = (
                    p_low < left_low
                    and not_revisited
                    and c_low > p_low
                    and c_close > c_open
                    and c_close > (p_open + p_close) / 2.0
                    and abs(c_close - c_open) >= TRUE_PIVOT_MIN_CONFIRM_BODY_ATR * confirm_atr
                    and (c_close - p_low) >= TRUE_PIVOT_MIN_REVERSAL_ATR * pivot_atr
                )
                if ok:
                    return True, "TRUE_VALLEY_PIVOT_CONFIRMED", {
                        "pivot_bar": {"open": p_open, "high": p_high, "low": p_low, "close": p_close},
                        "confirm_bar": {"open": c_open, "high": c_high, "low": c_low, "close": c_close},
                        "pivot_atr": pivot_atr, "confirm_atr": confirm_atr,
                        "left_low": left_low, "confirm_body": abs(c_close - c_open),
                        "reversal": c_close - p_low,
                        "pivot_timestamp": pivot.get("timestamp"),
                        "confirm_timestamp": confirm.get("timestamp"),
                    }
            else:
                not_revisited = bool((after["high"] < p_high).all())
                ok = (
                    p_high > left_high
                    and not_revisited
                    and c_high < p_high
                    and c_close < c_open
                    and c_close < (p_open + p_close) / 2.0
                    and abs(c_open - c_close) >= TRUE_PIVOT_MIN_CONFIRM_BODY_ATR * confirm_atr
                    and (p_high - c_close) >= TRUE_PIVOT_MIN_REVERSAL_ATR * pivot_atr
                )
                if ok:
                    return True, "TRUE_PEAK_PIVOT_CONFIRMED", {
                        "pivot_bar": {"open": p_open, "high": p_high, "low": p_low, "close": p_close},
                        "confirm_bar": {"open": c_open, "high": c_high, "low": c_low, "close": c_close},
                        "pivot_atr": pivot_atr, "confirm_atr": confirm_atr,
                        "left_high": left_high, "confirm_body": abs(c_open - c_close),
                        "reversal": p_high - c_close,
                        "pivot_timestamp": pivot.get("timestamp"),
                        "confirm_timestamp": confirm.get("timestamp"),
                    }

    if invalid_ohlc:
        return False, "NOT_TRUE_PIVOT_INVALID_OHLC", {}
    if missing_atr:
        return False, "NOT_TRUE_PIVOT_ATR_UNAVAILABLE", {}
    return False, "NOT_TRUE_PEAK" if side == "PEAK" else "NOT_TRUE_VALLEY", {}


def entry_pivot_authority(
    frame: Any, side: str, atr_override: Optional[float] = None
) -> Tuple[bool, str, Dict[str, Any]]:
    """OPEN_LONG needs a true VALLEY; OPEN_SHORT needs a true PEAK."""
    side_u = str(side or "").upper()
    if side_u == "LONG":
        return true_pivot_confirmed(frame, "VALLEY", atr_override)
    if side_u == "SHORT":
        return true_pivot_confirmed(frame, "PEAK", atr_override)
    return False, "NOT_TRUE_PIVOT_BAD_SIDE", {}


def close_pivot_authority(
    frame: Any, held_side: str, atr_override: Optional[float] = None
) -> Tuple[bool, str, Dict[str, Any]]:
    """Closing LONG needs a true PEAK; closing SHORT needs a TRUE VALLEY."""
    side_u = str(held_side or "").upper()
    if side_u == "LONG":
        return true_pivot_confirmed(frame, "PEAK", atr_override)
    if side_u == "SHORT":
        return true_pivot_confirmed(frame, "VALLEY", atr_override)
    return False, "NOT_TRUE_PIVOT_BAD_SIDE", {}


def close_5m_pivot_authority(
    frame: Any,
    held_side: str,
    *,
    position: Any = None,
    entry_timestamp_ms: Optional[float] = None,
    frame_5m: Any = None,
    frame_15m: Any = None,
    atr_override: Optional[float] = None,
) -> Tuple[bool, str, Dict[str, Any]]:
    """Require a confirmed 5m pivot and a weakening 15m trend before ordinary close."""
    candidate = frame_5m
    if candidate is None:
        attrs = getattr(frame, "attrs", {}) if frame is not None else {}
        if isinstance(attrs, dict):
            candidate = attrs.get("df_5m")
    if candidate is None and isinstance(frame, pd.DataFrame):
        candidate = frame
    if not isinstance(candidate, pd.DataFrame):
        return False, "NOT_TRUE_PIVOT_5M_DATA_UNAVAILABLE", {}

    timeframe_ms = candidate.attrs.get("timeframe_ms")
    if timeframe_ms is not None:
        try:
            if int(timeframe_ms) != 300_000:
                return False, "NOT_TRUE_PIVOT_5M_TIMEFRAME_MISMATCH", {}
        except (TypeError, ValueError, OverflowError):
            return False, "NOT_TRUE_PIVOT_5M_TIMEFRAME_INVALID", {}

    from core.services.candle_data import closed_entry_candles

    try:
        closed = closed_entry_candles(candidate)
    except (TypeError, ValueError, KeyError, IndexError, OverflowError):
        closed = pd.DataFrame()
    if (
        not isinstance(closed, pd.DataFrame)
        or len(closed) < _MIN_CLOSED_BARS
        or "timestamp" not in closed.columns
    ):
        return False, "NOT_TRUE_PIVOT_5M_CLOSED_DATA_UNAVAILABLE", {}
    timestamps = pd.to_numeric(closed["timestamp"], errors="coerce")
    diffs = timestamps.diff().iloc[1:]
    if timestamps.isna().any() or (
        len(diffs) and not ((diffs == 300_000).all() or (diffs == 300).all())
    ):
        return False, "NOT_TRUE_PIVOT_5M_CLOSED_DATA_INVALID", {}

    opened_at = _finite(entry_timestamp_ms)
    if opened_at is None and position is not None:
        to_dict = getattr(position, "to_dict", None)
        position_data = to_dict() if callable(to_dict) else position
        timestamp_keys = (
            "open_timestamp_ms", "entry_timestamp_ms", "timestamp_ms",
            "open_timestamp", "timestamp",
        )
        if isinstance(position_data, dict):
            for key in timestamp_keys:
                opened_at = _finite(position_data.get(key))
                if opened_at is not None and opened_at > 0:
                    break
        else:
            for key in timestamp_keys:
                opened_at = _finite(getattr(position_data, key, None))
                if opened_at is not None and opened_at > 0:
                    break
    if opened_at is None or opened_at <= 0:
        return False, "NOT_TRUE_PIVOT_POSITION_TIME_UNAVAILABLE", {}
    if opened_at < 100_000_000_000:
        opened_at *= 1000.0

    ok, code, details = close_pivot_authority(
        candidate, held_side, atr_override,
    )
    if not ok:
        return False, f"NOT_TRUE_PIVOT_5M:{code}", details

    pivot_timestamp = _finite(details.get("pivot_timestamp"))
    confirm_timestamp = _finite(details.get("confirm_timestamp"))
    if pivot_timestamp is not None and pivot_timestamp < 100_000_000_000:
        pivot_timestamp *= 1000.0
    if confirm_timestamp is not None and confirm_timestamp < 100_000_000_000:
        confirm_timestamp *= 1000.0
    if (
        pivot_timestamp is None
        or confirm_timestamp is None
        or pivot_timestamp < opened_at
        or confirm_timestamp < opened_at
    ):
        return False, "NOT_TRUE_PIVOT_5M_BEFORE_POSITION_ENTRY", details

    side_u = str(held_side or "").upper()
    attrs = getattr(frame, "attrs", {}) if frame is not None else {}
    if not isinstance(attrs, dict):
        attrs = {}
    resolved_5m = frame_5m if frame_5m is not None else attrs.get("df_5m")
    resolved_15m = frame_15m if frame_15m is not None else attrs.get("df_15m")
    try:
        from core.gates.htf_trend_lock import _five_line_direction, _resolve_pairs

        pairs = _resolve_pairs(frame, resolved_5m, resolved_15m)
        macro = pairs.get("15m") or pairs.get("5m")
        if not isinstance(macro, dict):
            return False, "VETO_HTF_TREND_DATA_UNAVAILABLE", details
        macro_direction = _five_line_direction(macro)
        ma15 = float(macro["ma15"])
        prev_ma15 = float(macro["prev_ma15"])
        close = float(macro["close"])
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        return False, "VETO_HTF_TREND_DATA_INVALID", {**details, "error": str(exc)}

    if not all(math.isfinite(value) and value > 0 for value in (ma15, prev_ma15, close)):
        return False, "VETO_HTF_TREND_DATA_INVALID", details
    expected_direction = "UPTREND" if side_u == "LONG" else "DOWNTREND"
    trend_holds = (
        macro_direction == expected_direction
        or side_u == "LONG" and ma15 > prev_ma15 and close >= ma15
    ) or (
        side_u == "SHORT" and ma15 < prev_ma15 and close <= ma15
    )
    if trend_holds:
        return False, "VETO_HTF_TREND_CONTINUES", {
            **details,
            "timeframe": "15m" if pairs.get("15m") is not None else "5m",
            "htf_direction": macro_direction,
            "htf_close": close,
            "htf_ma15": ma15,
            "htf_prev_ma15": prev_ma15,
        }

    pivot_type = "PEAK" if side_u == "LONG" else "VALLEY"
    details = {**details, "timeframe": "5m"}
    return True, f"EXIT_BY_HTF_5M_TRUE_{pivot_type}", details


def is_urgent_safety_exit_reason(reason: str) -> bool:
    """Return whether an account/emergency stop may bypass the 5m pivot exit."""
    reason_upper = str(reason or "").upper()
    return any(token in reason_upper for token in (
        "HARD_STOP", "HARD_SL", "STOP_LOSS", "CIRCUIT_BREAKER",
        "EMERGENCY", "WATERFALL", "CATASTROPHIC", "LIQUIDATION",
        "FLASH_CRASH", "OPPOSITE_KC_BAND_BREACH", "DATA_OUTAGE_HARD_STOP",
        "閃崩", "瀑布",
    ))
