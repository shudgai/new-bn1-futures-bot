"""Shared closed-candle rules for paper-trading entries and exits."""

from __future__ import annotations

import math
from typing import Any, Optional

import pandas as pd
import numpy as np


def _closed_frame(frame: Any) -> pd.DataFrame:
    from core.services.candle_data import closed_entry_candles

    if not isinstance(frame, pd.DataFrame) or frame.empty:
        return pd.DataFrame()
    closed = closed_entry_candles(frame).copy()
    if closed.empty or "close" not in closed:
        return pd.DataFrame()
    for name, window in (("ma3", 3), ("ma5", 5), ("ma15", 15)):
        if name not in closed:
            closed[name] = pd.to_numeric(closed["close"], errors="coerce").rolling(
                window, min_periods=window,
            ).mean()
        else:
            closed[name] = pd.to_numeric(closed[name], errors="coerce")
    return closed


CORE_THREE_LINE_MAX_DEVIATION_RATIO = 0.012
CORE_THREE_LINE_MAX_CANDLE_RANGE_RATIO = 0.02


def to_epoch_seconds(value: Any) -> Optional[int]:
    """Normalize epoch seconds or milliseconds into integer seconds."""
    try:
        timestamp = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(timestamp) or timestamp <= 0 or timestamp >= 1e14:
        return None
    return int(timestamp // 1000.0) if timestamp >= 1e11 else int(timestamp)


def align_1m_candle_ts_sec(value: Any) -> Optional[int]:
    """Align an epoch timestamp (sec or ms) down to its 1m candle open second."""
    ts_sec = to_epoch_seconds(value)
    if ts_sec is None:
        return None
    return (ts_sec // 60) * 60


def _minute_open_timestamp_ms(value: Any) -> Optional[int]:
    aligned_sec = align_1m_candle_ts_sec(value)
    return aligned_sec * 1000 if aligned_sec is not None else None


def current_1m_candle_open_time_ms(
    frame: Any, fallback_ms: Optional[int] = None,
) -> Optional[int]:
    """Return the aligned open time of the current 1m candle, or None if unknown."""
    try:
        if isinstance(frame, pd.DataFrame) and not frame.empty and "timestamp" in frame:
            row = frame.iloc[-1]
            row_open_ms = _minute_open_timestamp_ms(row.get("timestamp"))
            if row_open_ms is not None:
                if bool(row.get("is_closed", False)):
                    row_open_ms += 60_000
                    now_ms = int(fallback_ms or 0)
                    if now_ms > 0 and now_ms // 60_000 * 60_000 - row_open_ms > 60_000:
                        return None
                return row_open_ms
    except (AttributeError, TypeError, ValueError, IndexError, OverflowError):
        return None
    return _minute_open_timestamp_ms(fallback_ms)


def position_entry_candle_open_time_ms(position: Any) -> Optional[int]:
    extra = getattr(position, "extra", None)
    if isinstance(position, dict):
        extra = position.get("extra")
    if not isinstance(extra, dict):
        extra = {}
    for key in (
        "entry_candle_open_ts",
        "entry_candle_open_time_ms",
        "entry_candle_open_time",
        "candle_open_time",
    ):
        value = _minute_open_timestamp_ms(extra.get(key))
        if value is not None:
            return value
    opened_at = (
        position.get("open_timestamp_ms") or position.get("open_timestamp")
        if isinstance(position, dict)
        else getattr(position, "open_timestamp_ms", 0)
    )
    return _minute_open_timestamp_ms(opened_at)


def _position_entry_timestamp_sec(position: Any) -> Optional[int]:
    extra = getattr(position, "extra", None)
    if isinstance(position, dict):
        extra = position.get("extra")
    if isinstance(extra, dict):
        sec_val = to_epoch_seconds(extra.get("entry_timestamp_sec"))
        if sec_val is not None:
            return sec_val
    opened_at = (
        position.get("open_timestamp_ms") or position.get("open_timestamp")
        if isinstance(position, dict)
        else getattr(position, "open_timestamp_ms", 0)
    )
    return to_epoch_seconds(opened_at)


def is_entry_candle_locked(
    position: Any, frame: Any, now_ms: Optional[int] = None,
) -> bool:
    entry_bar_sec = align_1m_candle_ts_sec(position_entry_candle_open_time_ms(position))
    current_bar_sec = align_1m_candle_ts_sec(current_1m_candle_open_time_ms(frame, now_ms))
    if entry_bar_sec is None or current_bar_sec is None or current_bar_sec <= entry_bar_sec:
        return True
    # Condition (b): latest closed 1m bar's close time must be strictly after entry timestamp.
    entry_ts_sec = _position_entry_timestamp_sec(position)
    if entry_ts_sec is not None and isinstance(frame, pd.DataFrame) and not frame.empty and "timestamp" in frame:
        closed = _closed_frame(frame)
        if closed.empty:
            return True
        last_closed_open_sec = align_1m_candle_ts_sec(closed.iloc[-1].get("timestamp"))
        if last_closed_open_sec is None or (last_closed_open_sec + 60) <= entry_ts_sec:
            return True
    return False


def update_wave_direction(state_machine: Any, direction: str) -> bool:
    """Reset the per-wave count when the higher-timeframe direction changes or turns FLAT."""
    if direction not in ("UPTREND", "DOWNTREND", "FLAT"):
        return False
    prev_dir = getattr(state_machine, "wave_trend_direction", None)
    if prev_dir == direction:
        return False
    state_machine.wave_trend_direction = direction
    state_machine.wave_trade_count = 0
    # 僅在真正確立方向轉換 (UPTREND <-> DOWNTREND 或首次建立明確方向) 時切換 wave_id 與重置 re_entry_count_in_wave；
    # 短暫 FLAT 不重置波段 Re-Entry 計數（第 10.4 節）。
    prev_wave_dir = str(getattr(state_machine, "wave_direction", "") or "")
    if direction in ("UPTREND", "DOWNTREND") and prev_wave_dir != direction:
        import time as _time
        import uuid as _uuid
        now_ms = int(_time.time() * 1000)
        state_machine.wave_direction = direction
        state_machine.wave_started_at = now_ms
        state_machine.wave_id = f"{direction}_{now_ms}_{_uuid.uuid4().hex[:8]}"
        state_machine.re_entry_count_in_wave = 0
    return True


def _paper_core_three_line_data(frame: Any) -> dict:
    try:
        timeframe_ms = float(getattr(frame, "attrs", {}).get("timeframe_ms", 60_000))
    except (TypeError, ValueError, OverflowError):
        timeframe_ms = 0.0
    if not math.isfinite(timeframe_ms) or timeframe_ms != 60_000:
        return {"reason": "PAPER_CORE_THREE_LINE_TIMEFRAME_INVALID"}

    closed = _closed_frame(frame)
    required = (
        "timestamp", "open", "high", "low", "close", "ma3", "ma5", "ma15",
        "kc_middle", "kc_upper", "kc_lower", "atr",
    )
    if len(closed) < 15 or not set(required).issubset(closed.columns):
        return {"reason": "PAPER_CORE_THREE_LINE_DATA_INSUFFICIENT"}

    try:
        recent = closed.tail(15).copy()
        values = recent[list(required)].apply(pd.to_numeric, errors="coerce")
        array = values.to_numpy(dtype=float)
        if not np.isfinite(array).all() or (array <= 0).any():
            return {"reason": "PAPER_CORE_THREE_LINE_DATA_INVALID"}
        timestamps = values["timestamp"].to_numpy(dtype=float)
        if not np.all(np.diff(timestamps) == 60_000.0):
            return {"reason": "PAPER_CORE_THREE_LINE_DATA_INVALID"}

        recent.loc[:, list(required)] = values
        for _, bar in recent.iterrows():
            if (
                bar.high < max(bar.open, bar.close, bar.low)
                or bar.low > min(bar.open, bar.close, bar.high)
                or bar.kc_upper <= bar.kc_lower
                or not bar.kc_lower < bar.kc_middle < bar.kc_upper
            ):
                return {"reason": "PAPER_CORE_THREE_LINE_DATA_INVALID"}

        current = recent.iloc[-1]
        previous = recent.iloc[-2]
        lines = ("kc_middle", "ma5", "ma15")
        slopes = {
            name: float(current[name]) - float(previous[name])
            for name in lines
        }
        direction = (
            "UPTREND" if all(value > 0 for value in slopes.values())
            else "DOWNTREND" if all(value < 0 for value in slopes.values())
            else None
        )

        flat_window = recent.tail(6)
        middle_start = float(flat_window.iloc[0]["kc_middle"])
        from core.services.candle_data import (
            CONSOLIDATION_MAX_MIDLINE_MOVE_ATR_5_BARS,
        )

        middle_move = abs(float(current["kc_middle"]) - middle_start)
        middle_move_ratio = middle_move / middle_start
        is_middle_flat = (
            middle_move
            <= CONSOLIDATION_MAX_MIDLINE_MOVE_ATR_5_BARS * float(current["atr"])
        )
        ma_pairs = (
            ("ma3", "ma5"), ("ma3", "ma15"), ("ma3", "kc_middle"),
            ("ma5", "ma15"), ("ma5", "kc_middle"), ("ma15", "kc_middle"),
        )
        cross_count = 0
        cross_window = recent.tail(5)
        for fast, slow in ma_pairs:
            spread = (
                cross_window[fast].to_numpy(dtype=float)
                - cross_window[slow].to_numpy(dtype=float)
            )
            cross_count += sum(
                (left < 0 < right) or (right < 0 < left)
                for left, right in zip(spread, spread[1:])
            )

        return {
            "reason": None,
            "direction": direction,
            "slopes": slopes,
            "is_kc_middle_flat": is_middle_flat,
            "kc_middle_move_ratio_5_bars": middle_move_ratio,
            "cross_count_5_bars": cross_count,
            "closed_bar": current.to_dict(),
            "previous_bar": previous.to_dict(),
        }
    except (AttributeError, KeyError, TypeError, ValueError, IndexError, OverflowError):
        return {"reason": "PAPER_CORE_THREE_LINE_DATA_INVALID"}


def paper_core_three_line_direction(frame: Any) -> Optional[str]:
    """Return a direction only when closed KC middle, MA5, and MA15 all slope together."""
    data = _paper_core_three_line_data(frame)
    return data.get("direction") if not data.get("reason") else None


def paper_core_three_line_market_problem(frame: Any) -> Optional[str]:
    """Reject invalid, flat, or tangled closed-bar data before Paper entry evaluation."""
    data = _paper_core_three_line_data(frame)
    if data.get("reason"):
        return str(data["reason"])
    if data["is_kc_middle_flat"]:
        return "BLOCKED_CORE_THREE_LINE_KC_MIDLINE_FLAT"
    if data["cross_count_5_bars"] >= 2 and data["direction"] is None:
        return "BLOCKED_CORE_THREE_LINE_CHOP"
    return None


def paper_core_three_line_signal(frame: Any) -> dict:
    """Evaluate the Paper-only core-three-line entry using completed 1m candles."""
    data = _paper_core_three_line_data(frame)
    if data.get("reason"):
        return {**data, "target_side": None}
    if data["is_kc_middle_flat"]:
        return {
            **data,
            "target_side": None,
            "reason": "BLOCKED_CORE_THREE_LINE_KC_MIDLINE_FLAT",
        }
    if data["direction"] is None:
        reason = (
            "BLOCKED_CORE_THREE_LINE_CHOP"
            if data["cross_count_5_bars"] >= 2
            else "BLOCKED_CORE_THREE_LINE_SLOPES_NOT_ALIGNED"
        )
        return {**data, "target_side": None, "reason": reason}

    bar = data["closed_bar"]
    side = "LONG" if data["direction"] == "UPTREND" else "SHORT"
    close = float(bar["close"])
    opened = float(bar["open"])
    middle = float(bar["kc_middle"])
    ma3 = float(bar["ma3"])
    ma5 = float(bar["ma5"])
    ma15 = float(bar["ma15"])
    candle_range_ratio = (float(bar["high"]) - float(bar["low"])) / close
    deviation_ratio = abs(close - middle) / middle

    if candle_range_ratio > CORE_THREE_LINE_MAX_CANDLE_RANGE_RATIO:
        reason = "BLOCKED_CORE_THREE_LINE_EXTREME_CANDLE_RANGE"
    elif deviation_ratio > CORE_THREE_LINE_MAX_DEVIATION_RATIO:
        reason = "BLOCKED_CORE_THREE_LINE_MIDLINE_DEVIATION"
    elif side == "LONG" and ma3 <= ma5:
        reason = "BLOCKED_CORE_THREE_LINE_MA3_NOT_ABOVE_MA5"
    elif side == "SHORT" and ma3 >= ma5:
        reason = "BLOCKED_CORE_THREE_LINE_MA3_NOT_BELOW_MA5"
    elif side == "LONG" and not (close > middle and close > ma15 and close > opened):
        reason = "BLOCKED_CORE_THREE_LINE_LONG_CLOSE_CONFIRMATION"
    elif side == "SHORT" and not (close < middle and close < ma15 and close < opened):
        reason = "BLOCKED_CORE_THREE_LINE_SHORT_CLOSE_CONFIRMATION"
    else:
        reason = None

    return {
        **data,
        "target_side": side if reason is None else None,
        "reason": reason or f"CORE_THREE_LINE_{side}_CONFIRMED",
        "candle_range_ratio": candle_range_ratio,
        "deviation_ratio": deviation_ratio,
    }


def paper_entry_problem(
    frame: Any,
    side: Any,
    quote: Optional[float] = None,
    *,
    account: Any = None,
    htf_trend: Optional[str] = None,
    last_closed_side: Any = None,
    last_closed_timestamp_ms: Any = None,
) -> Optional[str]:
    """Authorize the Paper-only core-three-line entry from a completed 1m candle,
    or via bidirectional trend-flip breakout exemption when HTF confirms reversal.
    """
    side = str(getattr(side, "value", side) or "").upper()
    if side not in {"LONG", "SHORT"}:
        return "PAPER_CORE_THREE_LINE_INVALID_SIDE"

    from core.services.strategies.unified_entry_strategy import evaluate_trend_flip_breakout_exemption

    symbol_name = str(getattr(frame, "attrs", {}).get("symbol", "") or "")
    flip_exempt, flip_reason, _ = evaluate_trend_flip_breakout_exemption(
        frame,
        side,
        price=quote,
        account=account,
        symbol=symbol_name,
        htf_trend=htf_trend,
        last_closed_side=last_closed_side,
        last_closed_timestamp_ms=last_closed_timestamp_ms,
    )
    if flip_reason == "BLOCKED_SAME_BAR_OPPOSITE_CLOSE":
        return "BLOCKED_SAME_BAR_OPPOSITE_CLOSE"

    signal = paper_core_three_line_signal(frame)
    if not flip_exempt:
        if signal.get("reason") and signal.get("target_side") is None:
            return str(signal["reason"])
        if signal.get("target_side") != side:
            return "BLOCKED_CORE_THREE_LINE_DIRECTION_MISMATCH"
    else:
        if signal.get("reason") and str(signal.get("reason")).startswith("PAPER_CORE_THREE_LINE_"):
            return str(signal["reason"])

    bar = signal["closed_bar"]
    middle = float(bar["kc_middle"])
    ma15 = float(bar["ma15"])
    if quote is not None:
        try:
            executable_quote = float(quote)
        except (TypeError, ValueError, OverflowError):
            return "BLOCKED_CORE_THREE_LINE_QUOTE_INVALID"
        if not math.isfinite(executable_quote) or executable_quote <= 0:
            return "BLOCKED_CORE_THREE_LINE_QUOTE_INVALID"
        live_deviation = abs(executable_quote - middle) / middle
        if live_deviation > CORE_THREE_LINE_MAX_DEVIATION_RATIO and not flip_exempt:
            return "BLOCKED_CORE_THREE_LINE_LIVE_DEVIATION"
        if side == "LONG" and not (executable_quote > middle and (flip_exempt or executable_quote > ma15)):
            return "BLOCKED_CORE_THREE_LINE_LIVE_SUPPORT_LOST"
        if side == "SHORT" and not (executable_quote < middle and (flip_exempt or executable_quote < ma15)):
            return "BLOCKED_CORE_THREE_LINE_LIVE_RESISTANCE_LOST"

    from core.gates.macro_candle_structure_gate import (
        CORE_THREE_LINE_ENTRY,
        MacroCandleStructureGate,
    )

    previous = signal["previous_bar"]
    indicators = {
        "kc_upper": float(bar["kc_upper"]),
        "kc_lower": float(bar["kc_lower"]),
        "kc_middle": middle,
        "kc_middle_current": middle,
        "kc_middle_previous": float(previous["kc_middle"]),
        "ma15": ma15,
        "ma15_previous": float(previous["ma15"]),
        "ma5": float(bar["ma5"]),
        "ma5_current": float(bar["ma5"]),
        "ma5_previous": float(previous["ma5"]),
        "ma3_current": float(bar["ma3"]),
        "atr": float(bar["atr"]),
    }
    allowed, reason = MacroCandleStructureGate(max_bias_atr=1.8).can_open(
        side,
        bar,
        indicators,
        symbol=symbol_name or None,
        entry_pattern="CONTINUATION",
        structure_confirmation=CORE_THREE_LINE_ENTRY,
        structure_confirmed=True,
        trend_flip_exempt=flip_exempt,
    )
    if not allowed:
        return f"BLOCKED_MACRO_CANDLE_STRUCTURE:{reason}"
    return None


def paper_swing_signal(frame: Any) -> dict:
    """Pure-math swing classifier; only completed candles can authorize a pivot."""
    try:
        timeframe_ms = float(getattr(frame, "attrs", {}).get("timeframe_ms", 60_000) or 0.0)
    except (TypeError, ValueError, OverflowError):
        timeframe_ms = 0.0
    if not math.isfinite(timeframe_ms) or timeframe_ms != 60_000:
        return {"market_regime": "RANGING", "pattern": "RANGING_NO_TRADE",
                "target_side": None, "reason": "PAPER_SWING_TIMEFRAME_INVALID"}
    closed = _closed_frame(frame)
    required = {
        "timestamp", "open", "high", "low", "close", "ma3", "ma5", "ma15",
        "kc_middle", "kc_upper", "kc_lower", "atr",
    }
    if len(closed) < 12 or not required.issubset(closed.columns):
        return {"market_regime": "RANGING", "pattern": "RANGING_NO_TRADE",
                "target_side": None, "reason": "PAPER_SWING_DATA_INSUFFICIENT"}
    try:
        bars = closed.tail(12).copy()
        vals = bars[list(required)].apply(pd.to_numeric, errors="coerce")
        if vals.isna().any().any():
            raise ValueError("missing values")
        arr = vals.to_numpy(dtype=float)
        if not np.isfinite(arr).all() or (arr <= 0).any():
            raise ValueError("invalid values")
        timestamps = vals["timestamp"].to_numpy(dtype=float)
        if not np.all(np.diff(timestamps) == 60_000.0):
            raise ValueError("non-contiguous one-minute bars")
        bars.loc[:, list(required)] = vals
        for _, bar in bars.iterrows():
            if (bar.high < bar.low or bar.low > min(bar.open, bar.close)
                    or bar.high < max(bar.open, bar.close)):
                raise ValueError("invalid OHLC")

        current = bars.iloc[-1]
        prior = bars.iloc[-2]
        atr = float(current.atr)
        channel_width = float(current.kc_upper - current.kc_lower)
        if channel_width <= 0:
            raise ValueError("invalid channel")

        ma15_base = float(bars.iloc[-4].ma15)
        kc_base = float(bars.iloc[-4].kc_middle)
        ma15_slope = abs(float(current.ma15) - ma15_base) / ma15_base
        kc_slope = abs(float(current.kc_middle) - kc_base) / kc_base
        kc_width_ratio = channel_width / atr
        cross_count = 0
        for fast, slow in (("ma3", "ma5"), ("ma3", "ma15"), ("ma5", "ma15")):
            spread = bars[fast] - bars[slow]
            cross_count += int(((spread * spread.shift(1)) < 0).sum())
        ma_spread = float(bars.iloc[-1][["ma3", "ma5", "ma15"]].max()
                          - bars.iloc[-1][["ma3", "ma5", "ma15"]].min())
        tangled_flat = (
            ma15_slope < 0.0005 and kc_slope < 0.0005
            and ma_spread <= 0.25 * atr and cross_count >= 2
        )
        narrow_flat = kc_width_ratio < 2.2 and ma15_slope < 0.0005
        recent = closed.tail(12)
        touches_band = bool(
            ((pd.to_numeric(recent["high"], errors="coerce") >= pd.to_numeric(recent["kc_upper"], errors="coerce"))
             | (pd.to_numeric(recent["low"], errors="coerce") <= pd.to_numeric(recent["kc_lower"], errors="coerce"))).any()
        )
        no_recent_extreme = not touches_band
        is_ranging = tangled_flat or narrow_flat or no_recent_extreme
        base = {
            "market_regime": "RANGING" if is_ranging else "SWING_TREND",
            "pattern": "RANGING_NO_TRADE" if is_ranging else "IN_SWING_HOLD",
            "target_side": None,
            "tangled_flat": tangled_flat,
            "narrow_flat": narrow_flat,
            "kc_width_atr": kc_width_ratio,
            "ma15_slope_pct": ma15_slope,
            "ma_cross_count": cross_count,
            "recent_band_touch": touches_band,
            "reason": "PAPER_SWING_RANGING_LOCK" if is_ranging else "PAPER_SWING_NO_CONFIRMED_PIVOT",
        }
        if len(closed) < 4:
            return {**base, "market_regime": "RANGING", "pattern": "RANGING_NO_TRADE",
                    "reason": "PAPER_SWING_PIVOT_HISTORY_INSUFFICIENT"}

        # Keep a verified extreme alive for up to four closed bars. The MA
        # crossover and the MA5 bend can lag the first reversal candle by one
        # or two minutes; requiring every event on the immediately next bar
        # made the pivot slide out of the old three-row window.
        peak_signal = None
        valley_signal = None
        for pivot_idx in range(len(bars) - 2, max(0, len(bars) - 5) - 1, -1):
            pivot = bars.iloc[pivot_idx]
            left = bars.iloc[pivot_idx - 1]
            post_pivot = bars.iloc[pivot_idx + 1:]
            if post_pivot.empty:
                continue
            post_diff = post_pivot.ma3 - post_pivot.ma5
            prior_diff = float(pivot.ma3 - pivot.ma5)
            crossed_down = prior_diff >= 0 and any(
                float(post_diff.iloc[j - 1]) >= 0 and float(post_diff.iloc[j]) < 0
                for j in range(1, len(post_diff))
            )
            crossed_up = prior_diff <= 0 and any(
                float(post_diff.iloc[j - 1]) <= 0 and float(post_diff.iloc[j]) > 0
                for j in range(1, len(post_diff))
            )
            bearish_seen = bool((post_pivot.close < post_pivot.open).any())
            bullish_seen = bool((post_pivot.close > post_pivot.open).any())
            peak = bool(
                float(pivot.high) >= float(pivot.kc_upper)
                and float(pivot.high) > float(left.high)
                and bool((post_pivot.high < float(pivot.high)).all())
                and bearish_seen and crossed_down
                and float(current.ma3) < float(current.ma5)
                and float(current.ma5) < float(prior.ma5)
            )
            valley = bool(
                float(pivot.low) <= float(pivot.kc_lower)
                and float(pivot.low) < float(left.low)
                and bool((post_pivot.low > float(pivot.low)).all())
                and bullish_seen and crossed_up
                and float(current.ma3) > float(current.ma5)
                and float(current.ma5) > float(prior.ma5)
            )
            if peak:
                peak_signal = pivot
                break
            if valley:
                valley_signal = pivot
                break
        if peak_signal is not None and valley_signal is not None:
            return {**base, "market_regime": "RANGING", "pattern": "RANGING_NO_TRADE",
                    "reason": "PAPER_SWING_CONFLICTING_PIVOTS"}
        if peak_signal is not None:
            return {**base, "pattern": "PEAK_TURN_DOWN", "target_side": "SHORT",
                    "reason": "PAPER_SWING_PEAK_REVERSED_CONFIRMED",
                    "pivot_timestamp": peak_signal.get("timestamp"),
                    "confirm_timestamp": current.get("timestamp")}
        if valley_signal is not None:
            return {**base, "pattern": "VALLEY_TURN_UP", "target_side": "LONG",
                    "reason": "PAPER_SWING_VALLEY_REVERSED_CONFIRMED",
                    "pivot_timestamp": valley_signal.get("timestamp"),
                    "confirm_timestamp": current.get("timestamp")}
        return base
    except (AttributeError, TypeError, ValueError, KeyError, IndexError, OverflowError):
        return {"market_regime": "RANGING", "pattern": "RANGING_NO_TRADE",
                "target_side": None, "reason": "PAPER_SWING_DATA_INVALID"}


def paper_exit_reason(
    position: dict, frame: Any, quote: Any, include_profit_lock: bool = True,
) -> Optional[str]:
    """Return an authorized exit using completed candle closes only."""
    side = str((position or {}).get("side") or "").upper()
    if side not in {"LONG", "SHORT"}:
        return None
    try:
        live_quote = float(quote)
        entry = float(position.get("entry_price") or 0.0)
        extra = position.get("extra") if isinstance(position.get("extra"), dict) else {}
        entry_atr = float(
            position.get("entry_atr")
            or position.get("signal_atr")
            or extra.get("entry_atr")
            or 0.0
        )
        if not all(math.isfinite(v) and v > 0 for v in (live_quote, entry)):
            return None
        closed = _closed_frame(frame)
        if closed.empty or "close" not in closed:
            return None
        decision_close = float(closed.iloc[-1].close)
        if not math.isfinite(decision_close) or decision_close <= 0:
            return None
        from core.services.exits.hard_stop_service import POSITION_HARD_STOPS_ENABLED
        if POSITION_HARD_STOPS_ENABLED:
            frozen_stop = float(
                position.get("initial_sl") or extra.get("initial_sl") or 0.0
            )
            if frozen_stop <= 0 and math.isfinite(entry_atr) and entry_atr > 0:
                hard_stop_dist = max(3.0 * entry_atr, entry * 0.015)
                hard_stop_dist = min(hard_stop_dist, entry * 0.02)
                frozen_stop = (
                    entry - hard_stop_dist
                    if side == "LONG" else entry + hard_stop_dist
                )
            if (
                frozen_stop > 0
                and (side == "LONG" and decision_close <= frozen_stop
                     or side == "SHORT" and decision_close >= frozen_stop)
            ):
                return "EXIT_BY_FROZEN_1_5_ATR_HARD_STOP"

        from core.gates.htf_trend_lock import (
            _resolve_pairs,
            has_htf_trend_data,
            htf_cycle_ended_evidence,
            is_htf_aligned_with_position,
        )
        if has_htf_trend_data(frame):
            if htf_cycle_ended_evidence(frame, side) is not None:
                return "EXIT_BY_HTF_CYCLE_END"
            if is_htf_aligned_with_position(frame, side):
                # State A: HTF trend continues -> strictly hold, ignore LTF pullbacks & profit-lock trims.
                return None

        if include_profit_lock:
            staged_lock_reason = paper_staged_profit_lock(position, frame, current_price=live_quote)
            if staged_lock_reason:
                return staged_lock_reason

        signal = paper_swing_signal(frame)
        reverse_side = "SHORT" if side == "LONG" else "LONG"
        if signal.get("target_side") != reverse_side:
            return None
        opened_at = float(
            position.get("open_timestamp_ms")
            or position.get("open_timestamp")
            or position.get("timestamp") or 0.0
        )
        pivot_ts = float(signal.get("pivot_timestamp") or 0.0)
        if opened_at > 0 and pivot_ts > 0:
            opened_at_ms = opened_at * 1000.0 if opened_at < 1e11 else opened_at
            pivot_ts_ms = pivot_ts * 1000.0 if pivot_ts < 1e11 else pivot_ts
            if pivot_ts_ms <= opened_at_ms:
                return None

        # Priority 4 normal-pullback protection: if 15m KC_middle & MA15 remain aligned
        # with the held position and 1m closed body has not broken both 1m KC_middle & MA15
        # with MA5 turning, treat as normal pullback and hold.
        pairs = _resolve_pairs(frame)
        p15 = pairs.get("15m") if isinstance(pairs, dict) else None
        if isinstance(p15, dict):
            p15_aligned = (
                (p15["mid"] > p15["prev_mid"] and p15["ma15"] > p15["prev_ma15"])
                if side == "LONG"
                else (p15["mid"] < p15["prev_mid"] and p15["ma15"] < p15["prev_ma15"])
            )
            if p15_aligned and len(closed) >= 2 and {"kc_middle", "ma15", "ma5"}.issubset(closed.columns):
                curr_c = closed.iloc[-1]
                prev_c = closed.iloc[-2]
                c_close = float(curr_c["close"])
                c_kc_mid = float(curr_c["kc_middle"])
                c_ma15 = float(curr_c["ma15"])
                c_ma5 = float(curr_c["ma5"])
                prev_ma5 = float(prev_c["ma5"])
                broken_both_and_turned = (
                    (c_close < c_kc_mid and c_close < c_ma15 and c_ma5 < prev_ma5)
                    if side == "LONG"
                    else (c_close > c_kc_mid and c_close > c_ma15 and c_ma5 > prev_ma5)
                )
                if not broken_both_and_turned:
                    return None

        # In ranging conditions a confirmed opposite extreme closes the held
        # position, but paper_entry_problem keeps the reverse entry locked.
        return (
            "EXIT_BY_RANGING_SWING_TURN_NO_REVERSE"
            if signal.get("market_regime") == "RANGING"
            else "EXIT_BY_CONFIRMED_SWING_REVERSAL"
        )
    except (TypeError, ValueError, KeyError, IndexError, OverflowError):
        return None
    return None


def paper_staged_profit_lock(
    position: dict, frame: Any, current_price: Any = None,
) -> Optional[str]:
    """Evaluate Step 4's initial-margin-based net-ROI profit lock."""
    try:
        if not isinstance(position, dict):
            return None
        if current_price is None:
            closed = _closed_frame(frame)
            if closed.empty or "close" not in closed:
                return None
            close_price = float(closed.iloc[-1].close)
        else:
            close_price = float(current_price)
        if not math.isfinite(close_price) or close_price <= 0:
            return None
        extra = position.get("extra") if isinstance(position.get("extra"), dict) else {}
        payload = dict(extra)
        payload.update({key: value for key, value in position.items() if key != "extra"})
        from core.services.exits.staged_profit_lock import (
            evaluate_net_roi_staged_profit_lock,
        )

        hit, reason, _meta = evaluate_net_roi_staged_profit_lock(
            payload, close_price, side=str(payload.get("side") or "").upper(),
        )
        state_keys = (
            "initial_margin", "entry_fee", "peak_net_roi", "locked_roi_floor",
            "current_net_roi", "current_net_pnl", "net_roi_profit_lock_state",
        )
        for key in state_keys:
            if key in payload:
                position[key] = payload[key]
                if isinstance(extra, dict):
                    extra[key] = payload[key]
        return str(reason or "EXIT_BY_GROSS_STAGED_PROFIT_LOCK") if hit else None
    except (TypeError, ValueError, KeyError, OverflowError, ZeroDivisionError):
        return None
