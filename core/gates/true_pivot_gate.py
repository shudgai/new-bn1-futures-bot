"""Fail-closed true-pivot authority for entry and position exits.

Generic pivot checks retain their ATR body/reversal filters. The dedicated 5M
close authority uses the approved three-bar body-midpoint and MA5 confirmation,
and does not wait for a later swing-structure break or 15M reversal.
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


def _valid_pivot_ohlc(row: Any) -> Optional[Dict[str, float]]:
    values = {
        key: _finite(row.get(key))
        for key in ("open", "high", "low", "close")
    }
    if any(value is None or value <= 0 for value in values.values()):
        return None
    opened = values["open"]
    high = values["high"]
    low = values["low"]
    close = values["close"]
    if high < max(opened, close) or low > min(opened, close) or low > high:
        return None
    return {key: float(value) for key, value in values.items()}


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
    """Authorize a confirmed post-entry 5m pivot without waiting for 15m reversal."""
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
        or len(closed) < 3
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

    side_u = str(held_side or "").upper()
    if side_u not in {"LONG", "SHORT"}:
        return False, "NOT_TRUE_PIVOT_BAD_SIDE", {}
    # Use only the latest left/extreme/confirmation trio. Falling back to an
    # older pivot lets the exit fire several bars after its confirmation.
    bars = closed.iloc[-3:]
    if not {"open", "high", "low", "close", "ma5"}.issubset(bars.columns):
        return False, "NOT_TRUE_PIVOT_5M_FIELDS_UNAVAILABLE", {}
    pivot_type = "PEAK" if side_u == "LONG" else "VALLEY"

    # Search the full confirmed history for a post-entry trio. Limiting to the
    # absolute latest three bars can invalidate a valid pivot because of one
    # unrelated trailing bar, while selecting an older pre-entry pivot must
    # remain blocked by the entry timestamp check.
    confirmed_before_entry_in_history = False
    for start in range(len(closed) - 3, -1, -1):
        trio = closed.iloc[start:start + 3]
        if not {"open", "high", "low", "close", "ma5"}.issubset(trio.columns):
            continue
        left, pivot, confirm = trio.iloc[0], trio.iloc[1], trio.iloc[2]
        left_ohlc = _valid_pivot_ohlc(left)
        pivot_ohlc = _valid_pivot_ohlc(pivot)
        confirm_ohlc = _valid_pivot_ohlc(confirm)
        if left_ohlc is None or pivot_ohlc is None or confirm_ohlc is None:
            continue
        pivot_timestamp = _finite(pivot.get("timestamp"))
        confirm_timestamp = _finite(confirm.get("timestamp"))
        if pivot_timestamp is not None and pivot_timestamp < 100_000_000_000:
            pivot_timestamp *= 1000.0
        if confirm_timestamp is not None and confirm_timestamp < 100_000_000_000:
            confirm_timestamp *= 1000.0
        confirm_ma5 = _finite(confirm.get("ma5"))
        pivot_midpoint = (pivot_ohlc["open"] + pivot_ohlc["close"]) / 2.0
        if (
            pivot_timestamp is None
            or confirm_timestamp is None
            or confirm_ma5 is None
            or confirm_ma5 <= 0
        ):
            continue
        if side_u == "LONG":
            confirmed = (
                pivot_ohlc["high"] > left_ohlc["high"]
                and float(confirm_ohlc["close"]) < pivot_midpoint
                and float(confirm_ohlc["close"]) < confirm_ma5
                and confirm_ohlc["close"] < confirm_ohlc["open"]
                and bool(
                    (
                        pd.to_numeric(trio.iloc[2:]["high"], errors="coerce")
                        < pivot_ohlc["high"]
                    ).all()
                )
            )
        else:
            confirmed = (
                pivot_ohlc["low"] < left_ohlc["low"]
                and float(confirm_ohlc["close"]) > pivot_midpoint
                and float(confirm_ohlc["close"]) > confirm_ma5
                and confirm_ohlc["close"] > confirm_ohlc["open"]
                and bool(
                    (
                        pd.to_numeric(trio.iloc[2:]["low"], errors="coerce")
                        > pivot_ohlc["low"]
                    ).all()
                )
            )
        if confirmed:
            if pivot_timestamp < opened_at or confirm_timestamp < opened_at:
                confirmed_before_entry_in_history = True
                continue
            return True, f"EXIT_BY_HTF_5M_TRUE_{pivot_type}", {
                "pivot_timestamp": pivot_timestamp,
                "confirm_timestamp": confirm_timestamp,
                "pivot_bar": pivot_ohlc,
                "confirm_bar": confirm_ohlc,
                "pivot_body_midpoint": pivot_midpoint,
                "confirm_ma5": confirm_ma5,
                "timeframe": "5m",
                "15m_veto_applied": False,
            }
    pivot_type = "PEAK" if side_u == "LONG" else "VALLEY"
    confirmed_before_entry = False
    for pivot_idx in (1,):
        left, pivot, confirm = (
            bars.iloc[pivot_idx - 1],
            bars.iloc[pivot_idx],
            bars.iloc[pivot_idx + 1],
        )
        left_ohlc = _valid_pivot_ohlc(left)
        pivot_ohlc = _valid_pivot_ohlc(pivot)
        confirm_ohlc = _valid_pivot_ohlc(confirm)
        if left_ohlc is None or pivot_ohlc is None or confirm_ohlc is None:
            return False, "NOT_TRUE_PIVOT_5M_INVALID_OHLC", {}

        pivot_timestamp = _finite(pivot.get("timestamp"))
        confirm_timestamp = _finite(confirm.get("timestamp"))
        if pivot_timestamp is not None and pivot_timestamp < 100_000_000_000:
            pivot_timestamp *= 1000.0
        if confirm_timestamp is not None and confirm_timestamp < 100_000_000_000:
            confirm_timestamp *= 1000.0
        if (
            pivot_timestamp is None
            or confirm_timestamp is None
        ):
            continue

        confirm_ma5 = _finite(confirm.get("ma5"))
        if confirm_ma5 is None or confirm_ma5 <= 0:
            return False, "NOT_TRUE_PIVOT_5M_MA5_UNAVAILABLE", {}
        pivot_midpoint = (
            pivot_ohlc["open"] + pivot_ohlc["close"]
        ) / 2.0
        later = bars.iloc[pivot_idx + 1:]
        if side_u == "LONG":
            confirmed = (
                pivot_ohlc["high"] > left_ohlc["high"]
                and bool(
                    (
                        pd.to_numeric(later["high"], errors="coerce")
                        < pivot_ohlc["high"]
                    ).all()
                )
                and confirm_ohlc["close"] < confirm_ohlc["open"]
                and confirm_ohlc["close"] < pivot_midpoint
                and confirm_ohlc["close"] < confirm_ma5
            )
        else:
            confirmed = (
                pivot_ohlc["low"] < left_ohlc["low"]
                and bool(
                    (
                        pd.to_numeric(later["low"], errors="coerce")
                        > pivot_ohlc["low"]
                    ).all()
                )
                and confirm_ohlc["close"] > confirm_ohlc["open"]
                and confirm_ohlc["close"] > pivot_midpoint
                and confirm_ohlc["close"] > confirm_ma5
            )
        if confirmed:
            if pivot_timestamp < opened_at or confirm_timestamp < opened_at:
                confirmed_before_entry = True
                continue
            return True, f"EXIT_BY_HTF_5M_TRUE_{pivot_type}", {
                "pivot_timestamp": pivot_timestamp,
                "confirm_timestamp": confirm_timestamp,
                "pivot_bar": pivot_ohlc,
                "confirm_bar": confirm_ohlc,
                "pivot_body_midpoint": pivot_midpoint,
                "confirm_ma5": confirm_ma5,
                "timeframe": "5m",
                "15m_veto_applied": False,
            }

    if confirmed_before_entry:
        return False, "NOT_TRUE_PIVOT_5M_BEFORE_POSITION_ENTRY", {}
    return False, f"NOT_TRUE_PIVOT_5M:{pivot_type}_NOT_CONFIRMED", {}


def is_urgent_safety_exit_reason(reason: str) -> bool:
    """Return whether a hard-safety or explicit immediate exit may bypass the 5m pivot gate.

    Generic HARD_STOP/HARD_SL/EMERGENCY labels also describe ordinary
    position-level exits, so they must remain subject to the HTF cycle gate.
    """
    reason_upper = str(reason or "").upper()
    return any(token in reason_upper for token in (
        "ACCOUNT_HARD_STOP", "ACCOUNT_CIRCUIT_BREAKER",
        "LIQUIDATION", "WATERFALL", "CATASTROPHIC",
        "FLASH_CRASH", "DATA_OUTAGE_HARD_STOP",
        "CIRCUIT_BREAKER_EMERGENCY_DATA_OUTAGE",
        "EXIT_BY_WS_SPIKE_CIRCUIT_BREAKER", "閃崩", "瀑布",
        "TURBO_PEAK_TRAILING_EXIT",
    ))
