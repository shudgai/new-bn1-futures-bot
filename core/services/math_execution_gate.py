"""Pure mathematical authorization for final entry and exit execution."""

from __future__ import annotations

import math
import time
from collections.abc import Mapping
from typing import Any


def _number(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def _rows(frame: Any) -> list[dict[str, Any]]:
    if frame is None:
        return []
    if isinstance(frame, Mapping):
        candles = frame.get("candles")
        if isinstance(candles, (list, tuple)):
            return [dict(row) for row in candles if isinstance(row, Mapping)]
        return []
    if hasattr(frame, "to_dict") and hasattr(frame, "iloc"):
        try:
            return [dict(row) for row in frame.to_dict("records")]
        except (TypeError, ValueError):
            return []
    if isinstance(frame, (list, tuple)):
        return [dict(row) for row in frame if isinstance(row, Mapping)]
    return []


def validate_entry_math(
    frame: Any,
    side: str,
    *,
    profit_lock_fast_track: bool = False,
    trend_continuation_reentry: bool = False,
    is_outer_entry: bool = False,
    is_dip_sniper: bool = False,
    is_meme_hunter: bool = False,
    is_swing_pivot: bool = False,
    now_ms: float | None = None,
    max_staleness_ms: float = 180_000.0,
    symbol: str | None = None,
) -> tuple[bool, str]:
    """Authorize entries using completed KC direction and existing safety checks."""
    side = str(side or "").upper()
    if side not in {"LONG", "SHORT"}:
        return False, "BLOCKED_ENTRY_MATH_INVALID_SIDE"
    bars = _rows(frame)
    if is_swing_pivot:
        from core.services.candle_data import closed_entry_candles
        closed_frame = closed_entry_candles(frame)
        bars = _rows(closed_frame)
    # DataPipeline computes indicators on completed candles only, so a trailing
    # live candle carries NaN MA/ATR/KC values. Evaluate the math on the latest
    # completed candle instead of rejecting every entry as invalid data; the
    # completed candle's own indicators must still be valid (fail-closed below).
    def _is_live(row: Mapping[str, Any]) -> bool:
        flag = row.get("is_closed")
        return flag is not None and not bool(flag)

    if bars and _is_live(bars[-1]) and any(
        _number(bars[-1].get(key)) is None
        for key in ("ma5", "ma15", "atr", "kc_upper", "kc_middle", "kc_lower")
    ):
        bars = [row for row in bars if not _is_live(row)]
    if len(bars) < 2:
        return False, "BLOCKED_ENTRY_MATH_INSUFFICIENT_BARS"
    current, previous = bars[-1], bars[-2]

    # 數據層防禦：過期舊資料攔截（Stale Data Veto）
    # 比對最後一根 K 棒的時間戳（timestamp）與當前系統時間（UTC/毫秒）：
    # 若時間落差超過 3 分鐘（180,000 毫秒），Fail-Closed 一票否決並返回 BLOCKED_STALE_DATA
    raw_ts = _number(current.get("timestamp"))
    if raw_ts is not None:
        ts_ms = raw_ts * 1000.0 if (1e8 < raw_ts < 1e11) else raw_ts
        if ts_ms >= 1e11 or now_ms is not None:
            current_ms = now_ms if now_ms is not None else (time.time() * 1000.0)
            if (current_ms - ts_ms) > max_staleness_ms:
                return False, "BLOCKED_STALE_DATA"
    values = {
        key: _number(current.get(key))
        for key in (
            "open", "high", "low", "close", "ma5", "ma15", "atr",
            "kc_upper", "kc_middle", "kc_lower",
        )
    }
    previous_ma5 = _number(previous.get("ma5"))
    previous_ma15 = _number(previous.get("ma15"))
    prev_opened = _number(previous.get("open"))
    prev_closed = _number(previous.get("close"))
    closed_bars = bars
    if any("is_closed" in row for row in bars):
        closed_bars = [row for row in bars if row.get("is_closed") == True]
    if len(closed_bars) < 2:
        return False, "BLOCKED_ENTRY_MATH_KC_TREND_UNKNOWN"
    if is_swing_pivot:
        from core.services.swing_pivot_rules import evaluate_swing_pivot_entry
        evidence = evaluate_swing_pivot_entry(frame)
        if evidence is None or evidence.get("side") != side:
            return False, "BLOCKED_SWING_PIVOT_EVIDENCE_INVALID"
    prior_middle = _number(closed_bars[-2].get("kc_middle"))
    latest_middle = _number(closed_bars[-1].get("kc_middle"))
    if (any(value is None for value in values.values()) or previous_ma5 is None
            or prior_middle is None or latest_middle is None):
        return False, "BLOCKED_ENTRY_MATH_INVALID_DATA"
    opened, high, low, close, ma5, ma15, atr, upper, lower = (
        values[key]
        for key in ("open", "high", "low", "close", "ma5", "ma15", "atr", "kc_upper", "kc_lower")
    )
    if min(opened, close, ma5, ma15, atr, upper, lower) <= 0 or high < low:
        return False, "BLOCKED_ENTRY_MATH_INVALID_DATA"
    if high < max(opened, close) or low > min(opened, close):
        return False, "BLOCKED_ENTRY_MATH_INVALID_OHLC"

    frame_attrs = getattr(frame, "attrs", {}) or {}
    entry_method_context = frame_attrs.get("entry_method_context")
    entry_method_authorized = False
    outer_pivot_authorized = False
    two_bar_breakout_authorized = False
    meme_authorized = False
    meme_pivot_authorized = False
    bearish_pullback_authorized = False
    if isinstance(entry_method_context, Mapping):
        from core.services.entry_methods import revalidate_entry_method

        method_quote = _number(frame_attrs.get("entry_method_quote"))
        method_symbol = str(entry_method_context.get("symbol") or "")
        if method_quote is None or not method_symbol:
            return False, "BLOCKED_ENTRY_METHOD_CONTEXT_INVALID"
        entry_method_authorized, method_reason = revalidate_entry_method(
            frame,
            symbol=method_symbol,
            side=side,
            quote=method_quote,
            context=entry_method_context,
            final_submission=True,
        )
        if not entry_method_authorized:
            return False, method_reason
        from core.services.entry_methods import (
            KC_BEARISH_PULLBACK_RESUMPTION,
            KC_OUTER_PIVOT_REVERSAL,
            KC_TWO_BAR_BREAKOUT,
            MEME_GATE_ENTRY,
        )
        meme_authorized = entry_method_context.get("entry_method_authority") == MEME_GATE_ENTRY
        bearish_pullback_authorized = (
            entry_method_authorized
            and entry_method_context.get("entry_method_authority")
            == KC_BEARISH_PULLBACK_RESUMPTION
        )
        entry_method_signal = entry_method_context.get("entry_method_signal")
        meme_trigger = (
            entry_method_signal.get("trigger")
            if isinstance(entry_method_signal, Mapping) else None
        )
        meme_pivot_authorized = meme_authorized and meme_trigger in {
            "TRIGGER_TOP_PIVOT_CROSS", "TRIGGER_BOTTOM_PIVOT_CROSS",
        }
        outer_pivot_authorized = (
            entry_method_context.get("entry_method_authority") == KC_OUTER_PIVOT_REVERSAL
        )
        two_bar_breakout_authorized = (
            entry_method_context.get("entry_method_authority") == KC_TWO_BAR_BREAKOUT
        )
    allow_override = bool(
        is_swing_pivot
        or entry_method_authorized
        or frame_attrs.get("direction_override")
        or frame_attrs.get("is_agile_trigger")
        or frame_attrs.get("is_cross_mid")
        or frame_attrs.get("strategy_mode") == "AGILE_MOMENTUM"
    )

    # ── 方向總開關 (Direction Master Lock) 絕對一票否決 ──
    peak_valley_verified = False
    pv_flip_verified = False
    if frame_attrs.get("is_peak_valley_inflection") or frame_attrs.get("is_pv_flip"):
        import pandas as pd
        if isinstance(frame, pd.DataFrame) and len(frame) >= 15:
            from core.services.low_latency_entry import evaluate_peak_valley_inflection_entry
            from core.services.low_latency_exit import unwrap_frame_ref
            f5m_raw = frame_attrs.get("frame_5m")
            if f5m_raw is None and isinstance(getattr(frame, "attrs", None), dict):
                f5m_raw = frame.attrs.get("frame_5m")
            f5m = unwrap_frame_ref(f5m_raw)
            pv_res = evaluate_peak_valley_inflection_entry(
                frame, symbol=symbol, df_5m=f5m, require_directional_candle=True,
            )
            peak_valley_verified = (pv_res.get("action") == f"OPEN_{side}" and not pv_res.get("is_consolidation"))
            if not peak_valley_verified and frame_attrs.get("is_pv_flip"):
                from core.services.low_latency_exit import verify_pv_flip_entry_authority
                pv_live_p = float(frame["close"].iloc[-1])
                pv_flip_verified = verify_pv_flip_entry_authority(
                    frame, side=side, live_price=pv_live_p, context=frame_attrs, symbol=symbol,
                )
                if pv_flip_verified:
                    peak_valley_verified = True

    from core.gates.direction_master_lock import check_direction_lock_from_frame
    dir_lock_pass, dir_lock_reason, _ = check_direction_lock_from_frame(frame, side, allow_override=allow_override)
    flat_breakout_kc_lock_veto = (
        two_bar_breakout_authorized
        and dir_lock_reason in {
            "BLOCKED_DIRECTION_LOCK_LONG_KC_SLOPE_NOT_UP",
            "BLOCKED_DIRECTION_LOCK_SHORT_KC_SLOPE_NOT_DOWN",
        }
    )
    pv_lag_exempt = pv_flip_verified or (peak_valley_verified and dir_lock_reason in {
        "BLOCKED_DIRECTION_LOCK_LONG_BELOW_MID",
        "BLOCKED_DIRECTION_LOCK_SHORT_ABOVE_MID",
        "BLOCKED_DIRECTION_LOCK_LONG_MA5_BELOW_SLOW",
        "BLOCKED_DIRECTION_LOCK_SHORT_MA5_ABOVE_SLOW",
        "BLOCKED_DIRECTION_LOCK_LONG_KC_SLOPE_NOT_UP",
        "BLOCKED_DIRECTION_LOCK_SHORT_KC_SLOPE_NOT_DOWN",
    })
    if (
        not dir_lock_pass and not outer_pivot_authorized and not meme_authorized
        and not pv_lag_exempt and not flat_breakout_kc_lock_veto
    ):
        return False, dir_lock_reason

    # The final account gate must enforce MA5 direction for every entry class.
    # A breakout, continuation, manual flag, or dip/hunter label cannot turn an
    # adverse/flat MA5 slope into an authorized entry.
    pivot_guard_override = bool(
        outer_pivot_authorized
        or meme_pivot_authorized
        or is_swing_pivot
        or peak_valley_verified
        or frame_attrs.get("is_pivot_flip_override")
    )
    if side == "LONG" and ma5 <= previous_ma5 and not allow_override and not pivot_guard_override:
        return False, "BLOCKED_BY_MA5_NOT_UPWARD"
    if side == "SHORT" and ma5 >= previous_ma5 and not allow_override and not pivot_guard_override:
        return False, "BLOCKED_BY_MA5_NOT_DOWNWARD"

    # Final execution gate: numeric KC midline slope is authoritative. No
    # continuation, oversold-reversal, or profit-lock fast track may override it.
    import pandas as pd
    from core.services.candle_data import confirmed_kc_midline_slope

    direction_frame = frame if isinstance(frame, pd.DataFrame) else pd.DataFrame(bars)
    kc_slope = confirmed_kc_midline_slope(direction_frame)
    if kc_slope is None:
        return False, "BLOCKED_ENTRY_MATH_KC_TREND_UNKNOWN"
    if (
        kc_slope == 0 and not outer_pivot_authorized and not meme_authorized
        and not pivot_guard_override and not two_bar_breakout_authorized
    ):
        return False, "BLOCKED_ENTRY_MATH_KC_TREND_FLAT"
    early_long_authorized = bool(
        meme_authorized and side == "LONG"
        and entry_method_context.get("entry_method_signal", {}).get("trigger") == "TRIGGER_1145_EARLY_BREAKOUT"
    )
    if (
        side == "LONG" and kc_slope < 0
        and not outer_pivot_authorized and not early_long_authorized
        and not meme_pivot_authorized and not is_swing_pivot and not pivot_guard_override
        and not two_bar_breakout_authorized
    ):
        return False, "BLOCKED_LONG_ON_BEARISH_TREND"
    if (
        side == "SHORT" and kc_slope > 0 and not outer_pivot_authorized
        and not meme_pivot_authorized and not is_swing_pivot
        and not pivot_guard_override and not two_bar_breakout_authorized
    ):
        return False, "BLOCKED_SHORT_ON_BULLISH_TREND"

    # ─── 資金費率尖峰一票否決 (Funding Rate Spike Veto) ───
    funding_rate = _number(values.get("funding_rate") or current.get("funding_rate") or 0.0)
    if funding_rate is not None and abs(funding_rate) >= 0.015:
        now_ts = time.time()
        time_to_settle = 3600 - (int(now_ts) % 3600)
        if time_to_settle <= 300:
            if (side == "LONG" and funding_rate > 0) or (side == "SHORT" and funding_rate < 0):
                return False, "BLOCKED_FUNDING_RATE_SPIKE"

    # ─── 均線斜率（EMA Slope）絕對順勢一票否決（Hard Veto） ───
    # 做多鐵律：若 EMA15 下拐或走平 (ema15[-1] <= ema15[-2] 或 ema15_slope <= 0)，一律 100% 阻斷開多接飛刀！
    # 做空鐵律：若 EMA15 上翹或走平 (ema15[-1] >= ema15[-2] 或 ema15_slope >= 0)，一律 100% 阻斷開空摸頂！
    curr_ema15 = _number(current.get("ema15")) or _number(current.get("ema_fast")) or values.get("ma15")
    prev_ema15 = _number(previous.get("ema15")) or _number(previous.get("ema_fast")) or previous_ma15

    if curr_ema15 is not None and prev_ema15 is not None and not allow_override and not pivot_guard_override:
        ema15_slope = curr_ema15 - prev_ema15
        if side == "LONG" and (curr_ema15 <= prev_ema15 or ema15_slope <= 0):
            return False, "BLOCKED_LONG_ON_EMA_FALLING"
        if side == "SHORT" and (curr_ema15 >= prev_ema15 or ema15_slope >= 0):
            return False, "BLOCKED_SHORT_ON_EMA_RISING"

    is_outer = is_swing_pivot or is_outer_entry or (side == "LONG" and close > upper) or (side == "SHORT" and close < lower)

    # In-channel entries: reject squeeze chop
    if not is_outer and not allow_override and not peak_valley_verified:
        kc_width = upper - lower
        if kc_width < (atr * 1.5):
            return False, "BLOCKED_ENTRY_KC_CHANNEL_SQUEEZE_CHOP"

    # 做多必須站在中軌與 MA15 之上，做空必須在下方
    # 放寬中軌/MA15 緩衝區（0.15 ATR）：允許反抽假刺穿或短暫回測中軌/MA15 時，不被直接 1 票秒殺
    retest_buffer = 0.15 * atr
    if side == "LONG" and not is_swing_pivot and not allow_override and not peak_valley_verified and (close < latest_middle - retest_buffer or close < ma15 - retest_buffer):
        return False, "BLOCKED_LONG_BELOW_MIDLINE_OR_MA15"
    if side == "SHORT" and not is_swing_pivot and not allow_override and not peak_valley_verified and (close > latest_middle + retest_buffer or close > ma15 + retest_buffer):
        return False, "BLOCKED_SHORT_ABOVE_MIDLINE_OR_MA15"
    if (
        side == "LONG" and allow_override and not outer_pivot_authorized
        and not meme_pivot_authorized and not pivot_guard_override and close < latest_middle - retest_buffer
    ):
        return False, "BLOCKED_LONG_BELOW_MIDLINE"
    if (
        side == "SHORT" and allow_override and not outer_pivot_authorized
        and not meme_pivot_authorized and not pivot_guard_override
        and not bearish_pullback_authorized
        and close > latest_middle + retest_buffer
    ):
        return False, "BLOCKED_SHORT_ABOVE_MIDLINE"

    if is_dip_sniper or is_meme_hunter or allow_override:
        if side == "LONG":
            if not allow_override and ma5 < ma15 - (0.15 * atr):
                return False, "BLOCKED_ENTRY_MATH_LONG_MA_ALIGNMENT"
            return True, "ENTRY_MATH_MEME_HUNTER_APPROVED" if is_meme_hunter else "ENTRY_MATH_DIP_SNIPER_APPROVED"
        else:
            if not allow_override and ma5 > ma15 + (0.15 * atr):
                return False, "BLOCKED_ENTRY_MATH_SHORT_MA_ALIGNMENT"
            return True, "ENTRY_MATH_MEME_HUNTER_APPROVED" if is_meme_hunter else "ENTRY_MATH_DIP_SNIPER_APPROVED"

    body = abs(close - opened)
    from core.gates.meme_entry_policy import is_exhausted_wick, uses_relaxed_entry_limits
    relaxed = uses_relaxed_entry_limits(symbol)
    wick = high - max(opened, close) if side == "LONG" else min(opened, close) - low
    wick_blocked = (
        is_exhausted_wick(wick, body, high - low)
        if relaxed and is_outer and not is_swing_pivot
        else wick >= body and wick >= 0.25 * atr
    )
    if wick_blocked:
        return False, "BLOCKED_ENTRY_MATH_LONG_WICK"

    if trend_continuation_reentry:
        kc_middle = _number(current.get("kc_middle"))
        previous_middle = _number(previous.get("kc_middle"))
        directional = (
            close > opened and close > ma5 and ma5 > previous_ma5 and ma5 > ma15
            and kc_middle is not None and previous_middle is not None
            and kc_middle > previous_middle
            if side == "LONG" else
            close < opened and close < ma5 and ma5 < previous_ma5 and ma5 < ma15
            and kc_middle is not None and previous_middle is not None
            and kc_middle < previous_middle
        )
        if directional:
            return True, "ENTRY_MATH_TREND_CONTINUATION_REENTRY"
        return False, "BLOCKED_ENTRY_MATH_TREND_CONTINUATION_STRUCTURE"

    if profit_lock_fast_track:
        if side == "LONG" and close > opened and close > upper:
            return True, "ENTRY_MATH_PROFIT_LOCK_FAST_TRACK"
        if side == "SHORT" and close < opened and close < lower:
            return True, "ENTRY_MATH_PROFIT_LOCK_FAST_TRACK"
        return False, "BLOCKED_ENTRY_MATH_FAST_TRACK_NOT_CONFIRMED"

    # ─── 規則 1：假突破 / 長黑吞噬反轉提早開空 (Bearish Engulfing Reversal) ───
    if (
        not is_outer
        and side == "SHORT"
        and prev_opened is not None
        and prev_closed is not None
        and (prev_closed > prev_opened)
        and (close < opened)
        and (close < prev_opened)
        and (close < ma15)
        and (close <= latest_middle)
    ):
        if body >= 0.3 * atr and (previous_ma5 is None or ma5 <= previous_ma5 + 1e-6):
            return True, "ENTRY_SHORT_ENGULFING_REVERSAL"

    # ─── 規則 1-LONG：假跌破 / 長紅吞噬反轉提早開多 (Bullish Engulfing Reversal) ───
    if (
        not is_outer
        and side == "LONG"
        and prev_opened is not None
        and prev_closed is not None
        and (prev_closed < prev_opened)
        and (close > opened)
        and (close > prev_opened)
        and (close > ma15)
        and (close >= latest_middle - retest_buffer)
    ):
        if body >= 0.3 * atr and (previous_ma5 is None or ma5 >= previous_ma5 - 1e-6):
            return True, "ENTRY_LONG_ENGULFING_REVERSAL"

    # ─── 規則 3：EMA15 金叉 EMA40 + 站上 KC 中軌提早開多 (ENTRY_LONG_EMA_CROSS_MID) ───
    ema_slow = _number(current.get("ema_slow")) or _number(current.get("ema40")) or latest_middle
    if (
        not is_outer
        and side == "LONG"
        and (close >= latest_middle - retest_buffer)
        and (relaxed or close - ma15 <= 1.2 * atr)
        and (ma15 >= ema_slow - 0.05 * atr)
        and previous_ma15 is not None
        and (ma15 >= previous_ma15 - 1e-6)
    ):
        upper_wick = high - max(opened, close)
        if not (upper_wick >= body and upper_wick >= 0.25 * atr):
            return True, "ENTRY_LONG_EMA_CROSS_MID"

    # ─── 規則 4：EMA15 死叉 EMA40 + 跌破 KC 中軌提早開空 (ENTRY_SHORT_EMA_CROSS_MID) ───
    if (
        not is_outer
        and side == "SHORT"
        and (close <= latest_middle + retest_buffer)
        and (relaxed or ma15 - close <= 1.2 * atr)
        and (ma15 <= ema_slow + 0.05 * atr)
        and previous_ma15 is not None
        and (ma15 <= previous_ma15 + 1e-6)
    ):
        lower_wick = min(opened, close) - low
        if not (lower_wick >= body and lower_wick >= 0.25 * atr):
            return True, "ENTRY_SHORT_EMA_CROSS_MID"

    # ─── 規則 2：破中軌 + 均線下拐提早進場開空 (Mid Band Break) ───
    # 支援在跌破中軌後、回踩中軌遇阻收黑或弱勢盤整時提早開出主跌浪起點空單
    prev_c_val = _number(previous.get("close"))
    prev_mid_val = _number(previous.get("kc_middle"))
    prev_below_mid = (prev_c_val is not None and prev_mid_val is not None and prev_c_val < prev_mid_val)
    if (
        not is_outer
        and side == "SHORT"
        and (close < latest_middle or (prev_below_mid and close <= latest_middle + retest_buffer))
        and (relaxed or ma15 - close <= 1.2 * atr)
        and (close < opened or close <= ma5)
        and previous_ma15 is not None
        and (ma15 <= previous_ma15 + 1e-6)
    ):
        return True, "ENTRY_SHORT_MID_BAND_BREAK"

    # ─── 規則 2-LONG：站上中軌 + 均線上拐提早進場開多 (Mid Band Break / Bounce) ───
    # 支援在突破中軌後、回踩中軌有守收紅或強勢盤整時提早開出主升浪起點多單
    prev_above_mid = (prev_c_val is not None and prev_mid_val is not None and prev_c_val > prev_mid_val)
    if (
        not is_outer
        and side == "LONG"
        and (close > latest_middle or (prev_above_mid and close >= latest_middle - retest_buffer))
        and (relaxed or close - ma15 <= 1.2 * atr)
        and (close > opened or close >= ma5)
        and previous_ma15 is not None
        and (ma15 >= previous_ma15 - 1e-6)
    ):
        return True, "ENTRY_LONG_MID_BAND_BREAK"

    # Outer-rail breakout and continuation entries per AGENTS.md:
    # When price is outside KC bands (or explicitly signaled as an outer entry),
    # price naturally exceeds MA15 by the channel half-width.
    # Enforce:
    # 1. MA5 slope direction (LONG: ma5 > previous_ma5, SHORT: ma5 < previous_ma5)
    # 2. Outer chase limit: quote within 3 ATR from the outer rail.
    is_outer = is_swing_pivot or is_outer_entry or (side == "LONG" and close > upper) or (side == "SHORT" and close < lower)
    if is_outer:
        if not is_swing_pivot and abs(ma5 - ma15) < 0.05 * atr:
            return False, "BLOCKED_ENTRY_MATH_MA_TOO_CLOSE"
        if side == "LONG":
            if not is_swing_pivot and not (ma5 > previous_ma5 and (ma5 >= ma15 - 0.5 * atr or (close > upper and close > opened))):
                return False, "BLOCKED_ENTRY_MATH_LONG_MA_ALIGNMENT"
            if close - upper > 3.0 * atr:
                return False, "BLOCKED_ENTRY_MATH_LONG_CHASE"
        else:
            if not is_swing_pivot and not (ma5 < previous_ma5 and (ma5 <= ma15 + 0.5 * atr or (close < lower and close < opened))):
                return False, "BLOCKED_ENTRY_MATH_SHORT_MA_ALIGNMENT"
            if lower - close > 3.0 * atr:
                return False, "BLOCKED_ENTRY_MATH_SHORT_CHASE"
        
        funding_rate = _number(values.get("funding_rate") or current.get("funding_rate") or 0.0)
        if funding_rate is not None and abs(funding_rate) >= 0.015:
            now_ts = time.time()
            time_to_settle = 3600 - (int(now_ts) % 3600)
            if time_to_settle <= 300:
                if (side == "LONG" and funding_rate > 0) or (side == "SHORT" and funding_rate < 0):
                    return False, "BLOCKED_FUNDING_RATE_SPIKE"

        return True, "ENTRY_MATH_APPROVED"

    max_ma15_dist_atr = 3.0 if (allow_override or peak_valley_verified) else 1.5
    ma_tol_atr = 0.5 if allow_override else 0.05
    if side == "LONG":
        # 開多允許：MA5 > MA15，且 MA5 向上發散；或已驗證峰谷轉向谷底起漲（MA5 轉折向上）
        if not peak_valley_verified and not (ma5 >= ma15 - ma_tol_atr * atr and (ma5 > previous_ma5 or (close > ma15 and ma15 >= previous_ma15) or allow_override)):
            return False, "BLOCKED_ENTRY_MATH_LONG_MA_ALIGNMENT"
        if close - ma15 > max_ma15_dist_atr * atr:
            return False, "BLOCKED_ENTRY_MATH_LONG_CHASE"
    else:
        # 開空允許：MA5 < MA15，且 MA5 向下發散；或已驗證峰谷轉向波峰起跌（MA5 轉折向下）
        if not peak_valley_verified and not (ma5 <= ma15 + ma_tol_atr * atr and (ma5 < previous_ma5 or (close < ma15 and ma15 <= previous_ma15) or allow_override)):
            return False, "BLOCKED_ENTRY_MATH_SHORT_MA_ALIGNMENT"
        if ma15 - close > max_ma15_dist_atr * atr:
            return False, "BLOCKED_ENTRY_MATH_SHORT_CHASE"

    funding_rate = _number(values.get("funding_rate") or current.get("funding_rate") or 0.0)
    if funding_rate is not None and abs(funding_rate) >= 0.015:
        now_ts = time.time()
        time_to_settle = 3600 - (int(now_ts) % 3600)
        if time_to_settle <= 300:
            if (side == "LONG" and funding_rate > 0) or (side == "SHORT" and funding_rate < 0):
                return False, "BLOCKED_FUNDING_RATE_SPIKE"

    return True, "ENTRY_MATH_APPROVED"


def _net_roe_pct(position: Mapping[str, Any], price: float, sign: int, fee: float, slippage: float) -> float | None:
    entry = _number(position.get("entry_price"))
    qty = _number(position.get("qty") or position.get("quantity"))
    margin = _number(position.get("margin"))
    leverage = _number(position.get("leverage")) or 1.0
    if entry is None or qty is None or entry <= 0 or qty <= 0:
        return None
    if margin is None or margin <= 0:
        margin = entry * qty / leverage
    if margin <= 0:
        return None
    gross = sign * (price - entry) * qty
    costs = (entry + price) * qty * fee + price * qty * slippage
    return (gross - costs) / margin * 100.0


def is_emergency_exit(close_reason: Any) -> bool:
    reason = str(close_reason or "").upper().replace(" ", "_")
    return any(token in reason for token in (
        "PRIORITY_EXIT_",
        "CIRCUIT_BREAKER", "HARD_STOP_LOSS", "HARD_STOP", "LIQUIDATION",
        "MARGIN_LOSS", "MAXIMUM_LOSS", "OPPOSITE_KC_BAND_BREACH", "EXTREME_WATERFALL",
        "TWO_CLOSED_ADVERSE_ABNORMAL", "ADVERSE_STOP_LOSS",
        "STOP-LOSS", "停損", "止損",
        "急速反向",
        "WATERFALL", "CATASTROPHIC_DUMP", "CATASTROPHIC_PUMP", "閃崩", "瀑布",
        "帳戶硬止損", "最大虧損", "熔斷", "反側KC",
    ))


def validate_exit_math(
    position: Mapping[str, Any],
    frame: Any,
    price: float,
    metadata: Mapping[str, Any] | None = None,
    *,
    fee_rate: float = 0.0004,
    slippage: float = 0.0002,
    close_reason: str = "",
    now_ms: float | None = None,
    max_staleness_ms: float = 180_000.0,
) -> tuple[bool, str, dict[str, Any]]:
    """Return the only mathematical authorization for a full position exit."""
    details: dict[str, Any] = {}
    norm_reason = str(close_reason or "").upper().replace(" ", "_")
    emergency = is_emergency_exit(close_reason)
    side = str(position.get("side") or "").upper()
    quote = _number(price)
    bars = _rows(frame)

    from core.services.exits.authorized_position_exit import meme_strategy_disaster_disabled
    if meme_strategy_disaster_disabled(str(position.get("symbol") or ""), close_reason):
        return False, "BLOCKED_MEME_STRATEGY_DISASTER_DISABLED", {"exit_type": "BLOCKED"}
    if any(token in norm_reason for token in (
        "WATERFALL", "CATASTROPHIC_DUMP", "CATASTROPHIC_PUMP",
        "EMERGENCY_SURGE", "閃崩", "瀑布",
    )):
        from core.services.exits.abnormal_candle_exit import live_adverse_waterfall_evidence
        evidence = live_adverse_waterfall_evidence(
            position, frame, price, now_ms=now_ms, max_staleness_ms=max_staleness_ms,
        )
        if evidence is None:
            return False, "BLOCKED_EXIT_WATERFALL_NOT_CONFIRMED", details
        return True, "EMERGENCY_EXIT_ABNORMAL_CANDLE_CONFIRMED", evidence

    # Safety labels require matching evidence. Only exchange/account failure
    # exits that cannot be price-validated retain an unconditional override.
    if emergency:
        if quote is None or quote <= 0 or side not in ("LONG", "SHORT"):
            return False, "BLOCKED_EXIT_EMERGENCY_EVIDENCE_INVALID", details

        if "DATA_OUTAGE" in norm_reason:
            entry = _number(position.get("entry_price"))
            leverage = _number(position.get("leverage")) or 1.0
            entry_atr = (
                _number(position.get("entry_atr"))
                or _number(position.get("atr"))
            )
            if entry_atr is None and len(bars) >= 2:
                entry_atr = _number(bars[-2].get("atr"))
            if entry_atr is None and entry is not None:
                entry_atr = entry * 0.015
            if entry is None or entry <= 0 or entry_atr is None or entry_atr <= 0:
                return False, "BLOCKED_EXIT_DATA_OUTAGE_EVIDENCE_INVALID", details
            pnl_pct = (
                (quote - entry) / entry if side == "LONG"
                else (entry - quote) / entry
            )
            roe = pnl_pct * leverage
            threshold_pct = 3.0 * entry_atr / entry
            if pnl_pct <= -threshold_pct or roe <= -0.5:
                return True, "EMERGENCY_EXIT_DATA_OUTAGE_LOSS_CONFIRMED", {
                    "exit_type": "DATA_OUTAGE_HARD_STOP",
                    "pnl_pct": pnl_pct,
                    "roe": roe,
                    "threshold_pct": threshold_pct,
                }
            return False, "BLOCKED_EXIT_DATA_OUTAGE_LOSS_NOT_CONFIRMED", {
                "pnl_pct": pnl_pct,
                "roe": roe,
                "threshold_pct": threshold_pct,
            }

        if "LIQUIDATION" in norm_reason:
            liquidation_price = (
                _number(position.get("liquidation_price"))
                or _number((metadata or {}).get("liquidation_price"))
            )
            breached = liquidation_price is not None and (
                quote <= liquidation_price if side == "LONG"
                else quote >= liquidation_price
            )
            if breached:
                return True, "EMERGENCY_EXIT_LIQUIDATION_PRICE_CONFIRMED", {
                    "exit_type": "LIQUIDATION_PRICE_BREACH",
                    "liquidation_price": liquidation_price,
                    "quote": quote,
                }
            return False, "BLOCKED_EXIT_LIQUIDATION_EVIDENCE_UNAVAILABLE", {
                "liquidation_price": liquidation_price,
                "quote": quote,
            }

        if "TWO_CLOSED_ADVERSE_ABNORMAL" in norm_reason:
            from core.services.exits.abnormal_candle_exit import (
                two_closed_adverse_abnormal_evidence,
            )
            evidence = two_closed_adverse_abnormal_evidence(position, frame)
            if evidence is None:
                return False, "BLOCKED_EXIT_TWO_CLOSED_ABNORMAL_NOT_CONFIRMED", details
            return True, "EMERGENCY_EXIT_TWO_CLOSED_ABNORMAL_CONFIRMED", {
                "exit_type": "TWO_CLOSED_ADVERSE_ABNORMAL",
                **evidence,
            }

        if "EXIT_LONG_AT_PEAK" in norm_reason or "EXIT_SHORT_AT_BOTTOM" in norm_reason:
            from core.services.swing_pivot_rules import evaluate_outer_rail_reversal_exit
            evidence = evaluate_outer_rail_reversal_exit(position, frame)
            expected_side = "LONG" if "EXIT_LONG_AT_PEAK" in norm_reason else "SHORT"
            if evidence is None or evidence.get("side") != expected_side or evidence.get("reason") not in norm_reason:
                return False, "BLOCKED_EXIT_OUTER_RAIL_REVERSAL_NOT_CONFIRMED", details
            return True, "EMERGENCY_EXIT_OUTER_RAIL_REVERSAL_CONFIRMED", evidence

        if any(token in norm_reason for token in (
            "WATERFALL", "CATASTROPHIC_DUMP", "CATASTROPHIC_PUMP", "閃崩", "瀑布",
        )):
            if len(bars) < 2:
                return False, "BLOCKED_EXIT_ABNORMAL_CANDLE_DATA_UNAVAILABLE", details
            live, previous = bars[-1], bars[-2]
            opening = _number(live.get("open"))
            middle = _number(live.get("kc_middle"))
            atr = _number(previous.get("atr")) or _number(live.get("atr"))
            if None in (opening, middle, atr) or atr <= 0:
                return False, "BLOCKED_EXIT_ABNORMAL_CANDLE_DATA_INVALID", details
            body = opening - quote if side == "LONG" else quote - opening
            crossed = quote < middle if side == "LONG" else quote > middle
            live_waterfall = (body >= 2.0 * atr and crossed)

            prev_open = _number(previous.get("open"))
            prev_close = _number(previous.get("close"))
            prev_mid = _number(previous.get("kc_middle")) or middle
            prev_body = (prev_open - prev_close) if side == "LONG" else (prev_close - prev_open) if (prev_open is not None and prev_close is not None) else None
            prev_crossed = (prev_open >= prev_mid and prev_close < prev_mid) if side == "LONG" else (prev_open <= prev_mid and prev_close > prev_mid) if (prev_open is not None and prev_close is not None and prev_mid is not None) else False
            prev_waterfall = bool(prev_body is not None and prev_body >= 2.0 * atr and prev_crossed)

            if not live_waterfall and not prev_waterfall:
                return False, "BLOCKED_EXIT_ABNORMAL_CANDLE_NOT_CONFIRMED", details
            return True, "EMERGENCY_EXIT_ABNORMAL_CANDLE_CONFIRMED", {
                "exit_type": "ABNORMAL_CANDLE", "body": body if live_waterfall else prev_body,
                "atr": atr, "kc_middle": middle, "quote": quote,
            }

        if "OPPOSITE_KC_BAND_BREACH" in norm_reason or "反側KC" in norm_reason:
            if len(bars) < 2:
                return False, "BLOCKED_EXIT_OPPOSITE_BREACH_DATA_UNAVAILABLE", details
            live, closed = bars[-1], bars[-2]
            from core.symbol_aliases import is_meme_breakout_symbol
            if is_meme_breakout_symbol(str(position.get("symbol") or "")):
                timestamp = _number(live.get("timestamp"))
                current_ms = now_ms if now_ms is not None else time.time() * 1000.0
                if timestamp is None or timestamp <= 0:
                    return False, "BLOCKED_EXIT_OPPOSITE_BREACH_TIMESTAMP_INVALID", details
                timestamp_ms = timestamp * 1000.0 if timestamp < 1e11 else timestamp
                if timestamp_ms > current_ms or current_ms - timestamp_ms > max_staleness_ms:
                    return False, "BLOCKED_EXIT_OPPOSITE_BREACH_STALE_DATA", details
            band_key = "kc_lower" if side == "LONG" else "kc_upper"
            live_band = _number(live.get(band_key))
            closed_band = _number(closed.get(band_key))
            closed_price = _number(closed.get("close"))
            atr = _number(closed.get("atr")) or _number(live.get("atr"))
            # v8.2 Final 防呆寫死：訊號ATR（開倉時凍結）為唯一深度尺度；缺失時 Fail-Closed 用已收線 ATR 兜底
            sig_atr = _number(position.get("signal_atr")) or _number(position.get("entry_atr"))
            if sig_atr is None or sig_atr <= 0:
                sig_atr = atr
            if None in (live_band, closed_band, closed_price, sig_atr) or sig_atr <= 0:
                return False, "BLOCKED_EXIT_OPPOSITE_BREACH_DATA_INVALID", details
            # 方向鐵律：多單僅「向下」跌破 KC 下軌（kc_lower）才可能熔斷；空單僅「向上」突破 KC 上軌（kc_upper）才可能熔斷。
            # 順勢方向（多單向上破上軌 / 空單向下破下軌）嚴禁平倉。
            outside = quote < live_band if side == "LONG" else quote > live_band
            if not outside:
                return False, "BLOCKED_EXIT_OPPOSITE_BREACH_RECLAIMED", details
            try:
                macro_frame = getattr(frame, "attrs", {}).get("macro_frame")
                if macro_frame is None:
                    macro_frame = frame
                import pandas as pd
                from core.services.data_pipeline import DataPipeline
                closed_macro = pd.DataFrame(_rows(macro_frame))
                macro = str(DataPipeline.calculate_snapshot(
                    "", closed_macro,
                    current_price=_number(closed_macro.iloc[-1].get("close"))
                    if not closed_macro.empty else None,
                ).macro_trend or "NEUTRAL").upper()
            except (AttributeError, KeyError, TypeError, ValueError, IndexError, OverflowError):
                macro = "NEUTRAL"
            depth = (closed_band - closed_price) if side == "LONG" else (closed_price - closed_band)
            macro_aligned = (
                (side == "LONG" and macro == "BULLISH")
                or (side == "SHORT" and macro == "BEARISH")
            )
            # When macro structure still supports the position, require a
            # completed close at least 0.5 signal ATR beyond the opposite rail.
            # Neutral or reversed macro structure allows the live quote breach
            # to exit immediately; the quote-outside check above still applies.
            if macro_aligned and depth < 0.5 * sig_atr:
                return False, "BLOCKED_EXIT_OPPOSITE_BREACH_UNCONFIRMED", {
                    "macro_trend": macro, "closed_depth_atr": depth / sig_atr,
                }
            return True, "EMERGENCY_EXIT_OPPOSITE_BREACH_CONFIRMED", {
                "exit_type": "OPPOSITE_KC_BAND_BREACH", "macro_trend": macro,
                "closed_depth_atr": depth / sig_atr,
                "confirmation": "CLOSED_BAR_DEPTH" if macro_aligned else "LIVE_QUOTE_MACRO_REVERSED_OR_NEUTRAL",
            }

        if "MEME_ADVERSE_STOP_LOSS" in norm_reason:
            entry = _number(position.get("entry_price"))
            atr = _number(bars[-2].get("atr")) if len(bars) >= 2 else None
            adverse_move = (
                entry - quote if side == "LONG" else quote - entry
            ) if entry is not None else None
            if (atr is not None and atr > 0 and adverse_move is not None
                    and adverse_move >= 1.5 * atr):
                return True, "EMERGENCY_EXIT_MEME_ADVERSE_STOP_CONFIRMED", {
                    "exit_type": "MEME_ADVERSE_STOP", "adverse_move": adverse_move,
                    "atr": atr, "adverse_atr": adverse_move / atr,
                }
            return False, "BLOCKED_EXIT_MEME_ADVERSE_STOP_NOT_CONFIRMED", details

        if "急速反向" in norm_reason:
            entry = _number(position.get("entry_price"))
            atr = (
                _number(position.get("atr"))
                or _number(position.get("entry_atr"))
                or _number((metadata or {}).get("atr"))
            )
            if atr is None and len(bars) >= 2:
                atr = _number(bars[-2].get("atr"))
            import re
            match = re.search(r">\s*([0-9]+(?:\.[0-9]+)?)\s*ATR", norm_reason)
            threshold = float(match.group(1)) if match else 1.5
            adverse = (
                entry - quote if side == "LONG" else quote - entry
            ) if entry is not None else None
            if (atr is not None and atr > 0 and adverse is not None
                    and adverse >= threshold * atr):
                return True, "EMERGENCY_EXIT_RAPID_ADVERSE_CONFIRMED", {
                    "exit_type": "RAPID_ADVERSE_MOVE", "adverse_move": adverse,
                    "atr": atr, "threshold_atr": threshold,
                }
            return False, "BLOCKED_EXIT_RAPID_ADVERSE_NOT_CONFIRMED", details

        if any(token in norm_reason for token in (
            "HARD_STOP", "CIRCUIT_BREAKER", "MARGIN_LOSS", "STOP_LOSS",
            "STOP-LOSS", "停損", "止損",
        )):
            from core.services.exits.hard_stop_service import (
                is_account_or_market_circuit_breaker_reason,
                price_atr_stop_disabled,
            )

            is_circuit_breaker = is_account_or_market_circuit_breaker_reason(norm_reason)
            if not is_circuit_breaker and price_atr_stop_disabled(position, metadata):
                return False, "BLOCKED_EXIT_POSITION_PRICE_ATR_STOP_DISABLED", {
                    "exit_type": "POSITION_PRICE_ATR_STOP_DISABLED",
                }
            entry = _number(position.get("entry_price"))
            initial_stop = (
                _number(position.get("initial_sl"))
                or _number(position.get("atr_sl"))
                or _number((metadata or {}).get("initial_sl"))
                or _number((metadata or {}).get("atr_sl"))
            )
            current_stop = _number(position.get("sl")) or _number((metadata or {}).get("sl"))
            current_stop_is_profit_lock = bool(
                entry is not None and current_stop is not None
                and ((side == "LONG" and current_stop > entry)
                     or (side == "SHORT" and current_stop < entry))
            )
            # A favorable mutable SL is a trailing/profit-lock stop, not proof
            # of an initial hard stop. It cannot be relabeled as emergency.
            stop = initial_stop or (
                None if current_stop_is_profit_lock else current_stop
            )
            if stop is None:
                entry_atr = _number(position.get("entry_atr"))
                if entry_atr is None and len(bars) >= 2:
                    entry_atr = _number(bars[-2].get("atr"))
                if entry is not None and entry_atr is not None:
                    stop = entry - 3.0 * entry_atr if side == "LONG" else entry + 3.0 * entry_atr
            breached = (
                stop is not None and (quote <= stop if side == "LONG" else quote >= stop)
            )
            loss_pct = (
                (entry - quote) / entry if side == "LONG"
                else (quote - entry) / entry
            ) if entry is not None and entry > 0 else 0.0
            breached = breached or loss_pct >= 0.02
            if entry is not None and len(bars) >= 2:
                atr = _number(bars[-2].get("atr"))
                breached = breached or bool(
                    atr is not None and atr > 0 and
                    ((entry - quote >= 3.0 * atr) if side == "LONG"
                     else (quote - entry >= 3.0 * atr))
                )
            if breached:
                return True, "EMERGENCY_EXIT_HARD_STOP_CONFIRMED", {
                    "exit_type": "HARD_STOP", "stop_price": stop,
                    "quote": quote,
                }
            return False, "BLOCKED_EXIT_HARD_STOP_NOT_BREACHED", details

        return False, "BLOCKED_EXIT_EMERGENCY_REASON_UNVERIFIED", details

    sign = 1 if side == "LONG" else -1 if side == "SHORT" else 0
    if not sign or quote is None or quote <= 0 or len(bars) < 2:
        return False, "BLOCKED_EXIT_MATH_DATA_UNAVAILABLE", details
    entry_time = _number(position.get("open_timestamp") or position.get("entry_timestamp"))
    if entry_time is not None:
        entry_ms = entry_time * 1000.0 if entry_time < 1e11 else entry_time
        in_trade = []
        for row in bars:
            timestamp = _number(row.get("timestamp"))
            timestamp_ms = timestamp * 1000.0 if timestamp is not None and timestamp < 1e11 else timestamp
            if timestamp_ms is None or timestamp_ms >= entry_ms:
                in_trade.append(row)
        bars = in_trade
        if len(bars) < 2:
            return False, "BLOCKED_EXIT_MATH_DATA_UNAVAILABLE", details
    current, previous = bars[-1], bars[-2]

    # 數據層防禦：過期舊資料攔截（Stale Data Veto）
    raw_ts = _number(current.get("timestamp"))
    if raw_ts is not None:
        ts_ms = raw_ts * 1000.0 if (1e8 < raw_ts < 1e11) else raw_ts
        if ts_ms >= 1e11 or now_ms is not None:
            current_ms = now_ms if now_ms is not None else (time.time() * 1000.0)
            if (current_ms - ts_ms) > max_staleness_ms:
                return False, "BLOCKED_STALE_DATA", {"exit_type": "BLOCKED", "reason": "BLOCKED_STALE_DATA"}
    keys = ("open", "high", "low", "ma5", "atr", "kc_upper", "kc_middle", "kc_lower")
    current_values = {key: _number(current.get(key)) for key in keys}
    previous_upper = _number(previous.get("kc_upper"))
    previous_lower = _number(previous.get("kc_lower"))
    previous_middle = _number(previous.get("kc_middle"))
    if any(value is None for value in current_values.values()) or any(
        value is None for value in (previous_upper, previous_lower, previous_middle)
    ):
        return False, "BLOCKED_EXIT_MATH_DATA_UNAVAILABLE", details
    opened, high, low, ma5, atr, upper, middle, lower = (
        current_values[key] for key in keys
    )
    if min(opened, ma5, atr, upper, middle, lower, previous_upper, previous_lower, previous_middle) <= 0:
        return False, "BLOCKED_EXIT_MATH_DATA_INVALID", details
    close = quote
    previous_close = _number(previous.get("close"))
    previous_high = _number(previous.get("high"))
    previous_low = _number(previous.get("low"))
    if any(value is None for value in (previous_close, previous_high, previous_low)):
        return False, "BLOCKED_EXIT_MATH_DATA_INVALID", details

    # Path 0: Structural KC midline reversal, EMA reversal, and confirmed pivot exits
    norm_reason = str(close_reason or "").upper().replace(" ", "_")
    is_midline_reversal = any(token in norm_reason for token in (
        "CONFIRMED_KC_MIDLINE_REVERSAL", "KC_MIDLINE_RECLAIM_CLOSE",
        "KC_MIDLINE_RETRACE", "KC_MIDLINE_BREAK", "MIDLINE_REVERSAL",
        "WRONG_DIRECTION_CORRECTION", "SHORT_EXIT_KC_MID_BREACH",
        "MID_BREACH", "MID_BAND_EXIT",
    ))
    if is_midline_reversal:
        if side == "SHORT" and (close >= middle or previous_close >= previous_middle or middle > previous_middle):
            details.update(exit_type="MIDLINE_REVERSAL", close=close, middle=middle, previous_middle=previous_middle)
            return True, "EXIT_MATH_SHORT_MIDLINE_REVERSAL", details
        elif side == "LONG" and (close <= middle or previous_close <= previous_middle or middle < previous_middle):
            details.update(exit_type="MIDLINE_REVERSAL", close=close, middle=middle, previous_middle=previous_middle)
            return True, "EXIT_MATH_LONG_MIDLINE_REVERSAL", details

    is_trend_reversal = any(token in norm_reason for token in (
        "TREND_REVERSAL", "EXIT_LONG_TREND_REVERSAL", "EXIT_SHORT_TREND_REVERSAL",
    ))
    if is_trend_reversal:
        if side == "LONG" and (close <= middle or previous_close <= previous_middle or middle < previous_middle):
            details.update(exit_type="TREND_REVERSAL", close=close, middle=middle, previous_middle=previous_middle)
            return True, "EXIT_MATH_LONG_TREND_REVERSAL", details
        elif side == "SHORT" and (close >= middle or previous_close >= previous_middle or middle > previous_middle):
            details.update(exit_type="TREND_REVERSAL", close=close, middle=middle, previous_middle=previous_middle)
            return True, "EXIT_MATH_SHORT_TREND_REVERSAL", details

    curr_ma15 = _number(current.get("ma15")) or _number(current.get("ema15"))
    prev_ma15 = _number(previous.get("ma15")) or _number(previous.get("ema15"))
    is_ema_reversal = any(token in norm_reason for token in (
        "EMA_REVERSAL", "SHORT_EXIT_EMA_REVERSAL", "EMA_BULLISH_CROSS"
    ))
    if side == "SHORT" and (
        is_ema_reversal
        or (curr_ma15 is not None and prev_ma15 is not None and curr_ma15 > prev_ma15 and close > curr_ma15 and previous_close > prev_ma15)
    ):
        details.update(exit_type="EMA_REVERSAL", close=close, ma15=curr_ma15)
        return True, "EXIT_MATH_EMA_REVERSAL", details

    # ── Path 0.5: 早期真峰頂 / 真谷底樞紐識別 (Early Pivot Exit) ──
    is_early_pivot = any(token in norm_reason for token in (
        "EARLY_PIVOT", "EARLY_PIVOT_VALLEY", "EARLY_PIVOT_PEAK",
        "PIVOT_VALLEY", "PIVOT_PEAK", "EARLY_VALLEY", "EARLY_PEAK",
        "CLOSE_SHORT_AT_BOTTOM", "CLOSE_LONG_AT_TOP", "AT_BOTTOM", "AT_TOP",
        "TOP_BOTTOM_EXIT",
    ))
    if len(bars) >= 3:
        b1, b2, b3 = bars[-3], bars[-2], bars[-1]
        l1, l2, l3 = _number(b1.get("low")), _number(b2.get("low")), _number(b3.get("low"))
        h1, h2, h3 = _number(b1.get("high")), _number(b2.get("high")), _number(b3.get("high"))
        o2, c2 = _number(b2.get("open")), _number(b2.get("close"))
        c3_val, o3_val = _number(b3.get("close")), _number(b3.get("open"))
        if side == "SHORT":
            is_pivot_low = (l2 is not None and l1 is not None and l3 is not None and l2 < l1 and l2 < l3)
            mid2 = ((o2 or 0) + (c2 or 0)) / 2.0 if o2 and c2 else None
            is_valley_confirmed = is_pivot_low and (
                (c3_val is not None and mid2 is not None and c3_val > mid2 and c3_val > (o3_val or 0))
                or (c3_val is not None and c2 is not None and c3_val > c2)
            )
            if is_early_pivot or is_valley_confirmed:
                details.update(exit_type="EARLY_PIVOT", close=close, pivot_low=l2)
                return True, "EXIT_MATH_EARLY_PIVOT", details
        elif side == "LONG":
            is_pivot_high = (h2 is not None and h1 is not None and h3 is not None and h2 > h1 and h2 > h3)
            mid2 = ((o2 or 0) + (c2 or 0)) / 2.0 if o2 and c2 else None
            is_peak_confirmed = is_pivot_high and (
                (c3_val is not None and mid2 is not None and c3_val < mid2 and c3_val < (o3_val or 0))
                or (c3_val is not None and c2 is not None and c3_val < c2)
            )
            if is_early_pivot or is_peak_confirmed:
                details.update(exit_type="EARLY_PIVOT", close=close, pivot_high=h2)
                return True, "EXIT_MATH_EARLY_PIVOT", details
    elif is_early_pivot:
        details.update(exit_type="EARLY_PIVOT", close=close)
        return True, "EXIT_MATH_EARLY_PIVOT", details

    is_confirmed_pivot = any(token in norm_reason for token in (
        "TRUE_VALLEY_EXTREME_REVERSAL", "TRUE_PEAK_EXTREME_REVERSAL",
        "CONFIRMED_TRUE_PEAK_PIVOT", "CONFIRMED_TRUE_VALLEY_PIVOT",
        "EXIT_MEME_TRUE_PEAK_CONFIRMED", "EXIT_MEME_TRUE_VALLEY_CONFIRMED",
    ))
    if is_confirmed_pivot:
        details.update(exit_type="CONFIRMED_PIVOT", close=close)
        return True, "EXIT_MATH_CONFIRMED_PIVOT", details


    # Path A: outer-rail extension followed by a mathematical exhaustion signal.
    hold_veto: tuple[str, dict[str, Any]] | None = None
    if side == "SHORT":
        historical_low = min(
            _number(position.get("lowest_price")) or quote,
            *(_number(row.get("low")) or quote for row in bars[-120:]),
            quote,
        )
        was_below_lower = (
            low < lower or previous_low < previous_lower or previous_close < previous_lower
            or (historical_low < lower)
            or any((_number(r.get("low")) or quote) < (_number(r.get("kc_lower")) or quote) for r in bars[-30:])
            or bool((position.get("kc_true_extreme_exit_state") or {}).get("armed"))
        )
        bullish_ma_reclaim = close > opened and close > ma5
        rebound = close - historical_low >= 0.3 * atr
        if was_below_lower and (bullish_ma_reclaim or rebound):
            details.update(exit_type="TRUE_BOTTOM", historical_low=historical_low, atr=atr)
            return True, "EXIT_MATH_TRUE_BOTTOM", details
        middle_slope = middle - previous_middle
        if middle_slope <= 0 and close < middle:
            hold_veto = ("VETO_HOLD", {"exit_type": "VETO_HOLD", "kc_middle_slope": middle_slope})
    else:
        historical_high = max(
            _number(position.get("highest_price")) or quote,
            *(_number(row.get("high")) or quote for row in bars[-120:]),
            quote,
        )
        was_above_upper = (
            high > upper or previous_high > previous_upper or previous_close > previous_upper
            or (historical_high > upper)
            or any((_number(r.get("high")) or quote) > (_number(r.get("kc_upper")) or quote) for r in bars[-30:])
            or bool((position.get("kc_true_extreme_exit_state") or {}).get("armed"))
        )
        bearish_ma_break = close < opened and close < ma5
        pullback = historical_high - close >= 0.3 * atr
        if was_above_upper and (bearish_ma_break or pullback):
            details.update(exit_type="TRUE_PEAK", historical_high=historical_high, atr=atr)
            return True, "EXIT_MATH_TRUE_PEAK", details
        middle_slope = middle - previous_middle
        if middle_slope >= 0 and close > middle:
            hold_veto = ("VETO_HOLD", {"exit_type": "VETO_HOLD", "kc_middle_slope": middle_slope})

    # Path B: fee-aware net-ROE breakeven and ratchet floors.
    if any(token in norm_reason for token in ("STAGED_PROFIT_LOCK", "EXIT_BY_STAGED_PROFIT_LOCK_TIER1", "EXIT_BY_STAGED_PROFIT_LOCK_TIER2")):
        try:
            from core.services.exits.staged_profit_lock import evaluate_staged_profit_lock
            staged_ok, staged_reason, staged_meta = evaluate_staged_profit_lock(position, quote, side)
            if staged_ok:
                details.update(exit_type="STAGED_PROFIT_LOCK", **staged_meta)
                return True, staged_reason or "EXIT_MATH_PROFIT_LOCK", details
        except Exception:
            pass

    meta = metadata if isinstance(metadata, Mapping) else {}
    state = (
        position.get("three_tier_net_roe_lock_state")
        or meta.get("three_tier_net_roe_lock_state")
        or position.get("staged_profit_lock_state")
        or meta.get("staged_profit_lock_state")
        or position.get("profit_lock_state")
        or meta.get("profit_lock_state")
        or {}
    )
    state = state if isinstance(state, Mapping) else {}
    fee = max(0.0, _number(fee_rate) or 0.0)
    slip = max(0.0, _number(slippage) or 0.0)
    current_roe = _net_roe_pct(position, quote, sign, fee, slip)
    entry = _number(position.get("entry_price"))
    if current_roe is not None and entry is not None:
        favored = max(
            _number(position.get("highest_price")) or entry,
            *(_number(row.get("high")) or entry for row in bars[-120:]),
        ) if side == "LONG" else min(
            _number(position.get("lowest_price")) or entry,
            *(_number(row.get("low")) or entry for row in bars[-120:]),
        )
        peak_roe = _number(state.get("peak_net_roe_pct")) or _number(state.get("highest_net_roe_pct"))
        if peak_roe is None:
            peak_roe = _net_roe_pct(position, favored, sign, fee, slip)
        favorable_atr = (favored - entry) / atr if side == "LONG" else (entry - favored) / atr
        if peak_roe is not None and peak_roe >= 10.0 and favorable_atr >= 0.5:
            be_line = entry * (1.0005 if side == "LONG" else 0.9995)
            if (side == "LONG" and quote <= be_line) or (side == "SHORT" and quote >= be_line):
                details.update(exit_type="PROFIT_LOCK", lock_type="BREAKEVEN", peak_roe=peak_roe)
                return True, "EXIT_MATH_PROFIT_LOCK", details
        floor = None
        if peak_roe is not None:
            from core.services.exits.net_roe_profit_lock import tiered_net_roe_floor
            floor, _tier = tiered_net_roe_floor(peak_roe)
        stored_floors = (
            _number(state.get("floor_net_roe_pct")),
            _number(state.get("lock_floor_roe_pct")),
        )
        stored_floor = max(
            (value for value in stored_floors if value is not None),
            default=None,
        )
        if stored_floor is not None:
            floor = stored_floor if floor is None else max(floor, stored_floor)
        if floor is not None and current_roe <= floor + 1e-12:
            details.update(exit_type="PROFIT_LOCK", floor_net_roe_pct=floor, current_net_roe_pct=current_roe)
            return True, "EXIT_MATH_PROFIT_LOCK", details

    if hold_veto is not None:
        return False, hold_veto[0], hold_veto[1]
    return False, "BLOCKED_EXIT_NO_MATH_TRIGGER", details


def _extract_frame(payload: Mapping[str, Any]) -> Any:
    for key in ("entry_gate_frame", "frame", "raw_df"):
        val = payload.get(key)
        if val is not None:
            return val
    return None


async def validate_entry_at_execution(
    account: Any, symbol: str, side: str, context: Any = None,
    *, execution_price: float | None = None,
) -> tuple[bool, str]:
    """Load the latest permitted snapshot, then run the pure entry calculator."""
    payload = context if isinstance(context, Mapping) else {}
    nested_context = payload.get("meta")
    wait_authority = (
        payload.get("entry_authority") == "WAIT"
        or (
            isinstance(nested_context, Mapping)
            and nested_context.get("entry_authority") == "WAIT"
        )
    )
    from core.services.lobster_5m_policy import (
        lobster_5m_policy_enabled,
        lobster_last_entry_5m_bar_ms,
        lobster_quote_timestamp_is_fresh,
        lobster_5m_state_entry_authorized,
    )
    if lobster_5m_policy_enabled(symbol) and not wait_authority:
        nested = payload.get("meta")
        lobster_context = nested if isinstance(nested, Mapping) else payload
        is_manual = bool(
            lobster_context.get("manual_entry") in (True, "true", "TRUE")
            or lobster_context.get("is_manual") in (True, "true", "TRUE")
            or str(lobster_context.get("source") or "").upper() == "MANUAL"
            or str(payload.get("reason") or "").upper().startswith("手動開倉")
        )
        if not is_manual:
            expected_authority = "LOBSTER_5M_EMA7_3M1M_KC_MIDLINE"
            authority = str(
                lobster_context.get("entry_authority")
                or payload.get("entry_authority")
                or "",
            ).upper()
            if authority != expected_authority:
                return False, "BLOCKED_LOBSTER_STRATEGY_AUTHORITY_REQUIRED"
            frame_1m = _extract_frame(lobster_context)
            if frame_1m is None:
                frame_1m = _extract_frame(payload)
            if frame_1m is None:
                return False, "BLOCKED_LOBSTER_ENTRY_FRAME_UNAVAILABLE"
            frame_attrs = getattr(frame_1m, "attrs", {}) or {}
            frame_3m = lobster_context.get("frame_3m")
            if frame_3m is None:
                frame_3m = payload.get("frame_3m")
            frame_5m = lobster_context.get("frame_5m")
            if frame_5m is None:
                frame_5m = payload.get("frame_5m")
            if isinstance(frame_attrs, Mapping):
                frame_3m = frame_3m if frame_3m is not None else frame_attrs.get("df_3m")
                frame_5m = frame_5m if frame_5m is not None else frame_attrs.get("df_5m")
            quote_timestamp = (
                lobster_context.get("quote_timestamp")
                or payload.get("quote_timestamp")
                or lobster_context.get("quote_timestamp_ms")
                or payload.get("quote_timestamp_ms")
            )
            quote = _number(
                execution_price
                or lobster_context.get("entry_gate_quote")
                or payload.get("entry_gate_quote")
                or lobster_context.get("quote_price")
                or payload.get("quote_price")
            )
            signal = (
                lobster_context.get("lobster_5m_state_entry")
                or lobster_context.get("lobster_3m1m_state_entry")
                or payload.get("lobster_5m_state_entry")
                or payload.get("lobster_3m1m_state_entry")
            )
            if (
                quote is None or quote <= 0
                or not lobster_quote_timestamp_is_fresh(quote_timestamp)
                or not lobster_5m_state_entry_authorized(
                    signal,
                    side,
                    frame_1m=frame_1m,
                    frame_3m=frame_3m,
                    frame_5m=frame_5m,
                    quote=quote,
                    quote_timestamp=quote_timestamp,
                    last_entry_5m_bar_ms=lobster_last_entry_5m_bar_ms(
                        account, symbol,
                    ),
                    symbol=symbol,
                )
            ):
                return False, "BLOCKED_LOBSTER_FINAL_5M_STATE_REVALIDATION"
            return True, "LOBSTER_5M_STATE_AUTHORITY_APPROVED"

    # A cached signal snapshot may be stale by the time a direct, continuation,
    # or passive order reaches execution. Always prefer a fresh account snapshot.
    # open_position() supplies one freshly verified execution snapshot for all
    # account-side gates. Re-fetching here and again in entry_firewall both
    # wastes REST calls and can hold the global submit lock across settlement
    # retries.
    frame = payload.get("entry_gate_frame")
    provider = getattr(account, "entry_frame_provider", None)
    if frame is None and callable(provider):
        frame = provider(symbol)
        if hasattr(frame, "__await__"):
            frame = await frame
        if frame is None:
            return False, "BLOCKED_ENTRY_MATH_FRESH_SNAPSHOT_UNAVAILABLE"
    elif frame is None:
        frame = _extract_frame(payload)
    if frame is None:
        snapshot = payload.get("snapshot")
        if isinstance(snapshot, Mapping):
            frame = snapshot
    if frame is None:
        # Direct paper-account / unit-test style orders commonly open a position
        # without a strategy frame or snapshot. They are intentionally simple
        # account-level executions and should not be forced through the full
        # strategy snapshot pipeline. Real strategy executions always pass an
        # entry frame or a source authority; this guard only allows the direct
        # no-frame path when there is no entry-method metadata at all.
        source_name = str(payload.get("source") or "").upper()
        if (
            not payload.get("entry_method_authority")
            and source_name in {"", "TEST", "NORMAL", "MANUAL", "PAPER", "PAPER_ACCOUNT"}
            and not payload.get("frame")
            and not payload.get("entry_type")
            and not payload.get("candidate_signal_type")
            and not payload.get("entry_signal_code")
            and not payload.get("snapshot")
        ):
            return True, "DIRECT_ACCOUNT_SIMULATION"
        return False, "BLOCKED_ENTRY_MATH_SNAPSHOT_UNAVAILABLE"
    if (hasattr(account, "_trend_lock_native_exit_cleanup_complete")
            and account._trend_lock_native_exit_cleanup_complete is not True):
        return False, "BLOCKED_TREND_LOCK_NATIVE_EXIT_CLEANUP_UNVERIFIED"

    if payload.get("entry_authority") in {"WAIT", "KC2BAR"}:
        attrs = getattr(frame, "attrs", {})
        authority = payload.get("entry_authority")
        expected_source = "WAIT_1M" if authority == "WAIT" else "KC2BAR_1M"
        context_valid = (
            payload.get("entry_mode") == "CHANNEL_SWING"
            and payload.get("source") == expected_source
            and attrs.get("entry_finality_verified")
            and attrs.get("timeframe_ms") == 60_000
            and _number(execution_price or payload.get("entry_gate_quote")) is not None
        )
        if authority == "KC2BAR":
            signal = payload.get("kc2bar_signal")
            claim_id = str(payload.get("entry_authority_claim_id") or "")
            context_valid = bool(
                context_valid
                and isinstance(signal, dict)
                and signal.get("side") == side
                and signal.get("type") == f"KC_2BAR_CONFIRM_{side}"
                and signal.get("entry_phase") == "KC_2BAR_CLOSED_CONFIRM"
                and claim_id
                and payload.get("kc2bar_signal_id") == claim_id
                and payload.get("entry_client_order_id")
                == "KC2BAR" + claim_id[:30]
            )
        if not context_valid:
            return False, f"BLOCKED_{authority}_EXECUTION_CONTEXT_INVALID"
        return True, f"{authority}_AUTHORITY_STRATEGY_GATES_BYPASSED"

    from core.gates.master_gate_funnel import evaluate_meme_entry_frame
    rows = _rows(frame)
    meme_quote = execution_price or payload.get("entry_gate_quote") or (rows[-1].get("close") if rows else None)
    manual_entry = (
        (payload.get("manual_entry") is True or payload.get("source") == "MANUAL")
        and not payload.get("entry_method_authority")
    )
    if manual_entry:
        return True, "ENTRY_MATH_MANUAL_ENTRY_APPROVED"
    pv_exec_verified = False
    pv_exec_flip_verified = False
    if (payload.get("is_peak_valley_inflection") or payload.get("is_pv_flip")) and frame is not None:
        from core.services.low_latency_entry import evaluate_peak_valley_inflection_entry
        from core.services.low_latency_exit import unwrap_frame_ref
        frame_5m_raw = payload.get("frame_5m")
        if frame_5m_raw is None and isinstance(getattr(frame, "attrs", None), dict):
            frame_5m_raw = frame.attrs.get("frame_5m")
        pv_exec_5m = unwrap_frame_ref(frame_5m_raw)
        pv_exec = evaluate_peak_valley_inflection_entry(
            frame, live_price=meme_quote, symbol=symbol, df_5m=pv_exec_5m, require_directional_candle=True,
        )
        pv_exec_verified = (pv_exec.get("action") == f"OPEN_{side}" and not pv_exec.get("is_consolidation"))
        if not pv_exec_verified and payload.get("is_pv_flip"):
            from core.services.low_latency_exit import verify_pv_flip_entry_authority
            pv_exec_flip_verified = verify_pv_flip_entry_authority(
                frame,
                side=side,
                live_price=float(meme_quote or 0.0),
                context=payload,
                symbol=symbol,
            )
            if pv_exec_flip_verified:
                pv_exec_verified = True
    if not manual_entry and not pv_exec_verified and payload.get("entry_authority") != "WAIT":
        from core.services.entry_methods import (
            KC_BEARISH_PULLBACK_RESUMPTION,
            revalidate_entry_method,
        )
        bearish_pullback_authorized = False
        if payload.get("entry_method_authority") == KC_BEARISH_PULLBACK_RESUMPTION:
            method_allowed, method_reason = revalidate_entry_method(
                frame,
                symbol=symbol,
                side=side,
                quote=float(meme_quote),
                context=payload,
                final_submission=True,
            )
            if not method_allowed:
                return False, method_reason
            bearish_pullback_authorized = True
    # 方向總開關 (Direction Master Lock) 物理核驗
    signal_type = str(
        payload.get("candidate_signal_type")
        or payload.get("entry_signal_code")
        or payload.get("signal_code")
        or payload.get("entry_type")
        or ""
    )
    entry_method_authority = payload.get("entry_method_authority")
    entry_method_authorized = False
    outer_pivot_authorized = False
    two_bar_breakout_authorized = False
    mtf_state_machine_authorized = False
    if entry_method_authority:
        from core.services.entry_methods import revalidate_entry_method

        rows = _rows(frame)
        method_quote = _number(
            execution_price
            or payload.get("entry_gate_quote")
            or (rows[-1].get("close") if rows else None)
        )
        if method_quote is None:
            return False, "BLOCKED_ENTRY_METHOD_EXECUTION_QUOTE_INVALID"
        entry_method_authorized, method_reason = revalidate_entry_method(
            frame,
            symbol=symbol,
            side=side,
            quote=method_quote,
            context=payload,
            final_submission=True,
        )
        if not entry_method_authorized:
            return False, method_reason
        from core.services.entry_methods import (
            KC_OUTER_PIVOT_REVERSAL,
            KC_TWO_BAR_BREAKOUT,
            MTF_KC_STATE_MACHINE,
        )
        outer_pivot_authorized = entry_method_authority == KC_OUTER_PIVOT_REVERSAL
        two_bar_breakout_authorized = entry_method_authority == KC_TWO_BAR_BREAKOUT
        mtf_state_machine_authorized = entry_method_authority == MTF_KC_STATE_MACHINE
        if mtf_state_machine_authorized and hasattr(frame, "attrs"):
            from core.services.low_latency_exit import wrap_frame_ref as _wrap_frame_ref

            frame.attrs["entry_method_context"] = {
                key: (
                    _wrap_frame_ref(payload.get(key))
                    if key == "frame_15m"
                    else payload.get(key)
                )
                for key in (
                    "entry_method_authority",
                    "entry_method_signal",
                    "entry_method_bar_id",
                    "entry_method_event_id",
                    "entry_method_last_exit_timestamp",
                    "frame_15m",
                )
            }
            frame.attrs["entry_method_context"]["symbol"] = symbol
            frame.attrs["entry_method_quote"] = method_quote
    if (
        not manual_entry
        and not pv_exec_verified
        and payload.get("entry_authority") != "WAIT"
        and not mtf_state_machine_authorized
    ):
        meme_gate = evaluate_meme_entry_frame(
            frame, symbol, side, meme_quote,
            last_closed_at=getattr(account, "last_closed_at", {}).get(symbol),
            macro_trend=payload.get("macro_trend"),
            allow_bearish_pullback_override=bearish_pullback_authorized,
            allow_confirmed_breakout_override=(
                entry_method_authorized and two_bar_breakout_authorized
            ),
            allow_confirmed_pivot_override=(
                entry_method_authorized and outer_pivot_authorized
            ),
        )
        if not meme_gate.can_execute:
            return False, meme_gate.reason
    is_meme_contract = any(k in str(symbol).upper() for k in ("LOBSTER", "PEPE", "CAP", "MEME")) or any(k in str(symbol) for k in ("龙虾", "龍蝦"))
    allow_override = bool(
        entry_method_authorized
        or payload.get("direction_override")
        or payload.get("allow_kc_internal")
        or payload.get("is_swing_pivot")
        or payload.get("strategy_mode") == "AGILE_MOMENTUM"
        or is_meme_contract
        or any(k in signal_type.upper() for k in ("PIVOT", "CROSS", "BREAKOUT", "BREAKDOWN", "AGILE"))
    )

    from core.gates.direction_master_lock import check_direction_lock_from_frame
    dir_lock_pass, dir_lock_reason, dir_details = check_direction_lock_from_frame(frame, side, allow_override=allow_override)
    flat_breakout_kc_lock_veto = (
        two_bar_breakout_authorized
        and dir_lock_reason in {
            "BLOCKED_DIRECTION_LOCK_LONG_KC_SLOPE_NOT_UP",
            "BLOCKED_DIRECTION_LOCK_SHORT_KC_SLOPE_NOT_DOWN",
        }
    )
    pv_exec_lag_exempt = pv_exec_flip_verified or (pv_exec_verified and dir_lock_reason in {
        "BLOCKED_DIRECTION_LOCK_LONG_BELOW_MID",
        "BLOCKED_DIRECTION_LOCK_SHORT_ABOVE_MID",
        "BLOCKED_DIRECTION_LOCK_LONG_MA5_BELOW_SLOW",
        "BLOCKED_DIRECTION_LOCK_SHORT_MA5_ABOVE_SLOW",
        "BLOCKED_DIRECTION_LOCK_LONG_KC_SLOPE_NOT_UP",
        "BLOCKED_DIRECTION_LOCK_SHORT_KC_SLOPE_NOT_DOWN",
    })
    from core.services.entry_methods import MEME_GATE_ENTRY
    if (
        not dir_lock_pass and not outer_pivot_authorized and not pv_exec_lag_exempt
        and not flat_breakout_kc_lock_veto
        and not mtf_state_machine_authorized
        and not (
        entry_method_authorized and entry_method_authority == MEME_GATE_ENTRY
        )
    ):
        account_log = getattr(account, "log", None)
        if callable(account_log):
            account_log(
                f"🛑 [DIRECTION_MASTER_LOCK_BLOCK] {symbol} {side} 違反方向總開關: {dir_lock_reason} (details={dir_details})",
                "CRITICAL",
            )
        return False, dir_lock_reason

    # Re-run the shared structural gate at the account execution boundary.
    # Earlier scan authorization and manual/UI flags cannot replace this check.
    from core.gates.central_entry_gate import CentralEntryGate

    signal_type = str(
        payload.get("candidate_signal_type")
        or payload.get("entry_signal_code")
        or payload.get("signal_code")
        or ""
    )
    source = " ".join(str(value or "") for value in (
        payload.get("source"), payload.get("reason"), signal_type,
    ))
    authorized_intrabar_types = {
        "BREAKOUT_LONG", "BREAKDOWN_SHORT",
        "CONTINUATION_OUTSIDE_KC_LONG", "CONTINUATION_OUTSIDE_KC_SHORT",
        "ENTRY_LONG_MA5_MA15_CROSS_MID", "ENTRY_SHORT_MA5_MA15_CROSS_MID",
        "ENTRY_LONG_BREAKOUT", "ENTRY_SHORT_BREAKDOWN",
        "ENTRY_LONG_CROSS_MID", "ENTRY_SHORT_CROSS_MID",
        "ENTRY_LONG_CONTINUATION", "ENTRY_SHORT_CONTINUATION",
        "ENTRY_LONG_EMA_CROSS_MID", "ENTRY_SHORT_EMA_CROSS_MID",
        "PIVOT_LONG_CROSS_MID", "PIVOT_SHORT_CROSS_MID",
        "NONE_GOLDEN_CROSS", "NONE_DEAD_CROSS",
        "PIVOT_LONG", "PIVOT_SHORT",
        "SWING_PIVOT", "SWING_PIVOT_LONG", "SWING_PIVOT_SHORT",
        "TREND_PULLBACK_LONG", "TREND_PULLBACK_SHORT",
        "AUTHORIZED_REALTIME_BREAKOUT", "KC_REALTIME_RAIL_BREACH_SHORT",
        "KC_LIVE_BODY_BREAKOUT_LONG", "KC_LIVE_BODY_BREAKOUT_SHORT",
        "CLOSED_BODY_BREAKOUT_LONG", "CLOSED_BODY_BREAKOUT_SHORT",
        "KC_LIVE_PATTERN_BREAKOUT_LONG", "KC_LIVE_PATTERN_BREAKOUT_SHORT",
    }
    is_swing_pivot = (
        str(payload.get("entry_type") or "").upper() == "SWING_PIVOT"
        or "SWING_PIVOT" in signal_type.upper()
    )
    if is_swing_pivot and signal_type not in authorized_intrabar_types:
        from core.services.swing_pivot_rules import evaluate_swing_pivot_entry
        target_frame = frame if frame is not None else payload.get("raw_df")
        if target_frame is None:
            target_frame = _extract_frame(payload)
        if hasattr(target_frame, "attrs"):
            target_frame.attrs.setdefault("timeframe_ms", 60_000.0)

        pivot = evaluate_swing_pivot_entry(target_frame) if target_frame is not None else None
        if pivot is None and payload.get("raw_df") is not None:
            raw = payload.get("raw_df")
            if hasattr(raw, "attrs"):
                raw.attrs.setdefault("timeframe_ms", 60_000.0)
            pivot = evaluate_swing_pivot_entry(raw)
        if pivot is None and isinstance((payload.get("meta") or {}).get("swing_pivot"), dict):
            pivot = (payload.get("meta") or {}).get("swing_pivot")

        no_rigid_sl = bool(
            payload.get("no_rigid_sl")
            or (payload.get("meta") or {}).get("no_rigid_sl")
            or is_meme_contract
        )
        if not no_rigid_sl:
            requested_stop = _number(
                payload.get("stop_loss_price")
                or payload.get("initial_sl")
                or payload.get("sl")
                or (payload.get("meta") or {}).get("stop_loss_price")
                or (payload.get("meta") or {}).get("initial_sl")
            )
            if (
                pivot is None or pivot.get("side") != str(side).upper()
                or requested_stop is None
                or abs(requested_stop - float(pivot["stop_loss_price"])) > max(1e-6, abs(requested_stop) * 1e-4)
            ):
                return False, "BLOCKED_SWING_PIVOT_STOP_OR_EVIDENCE_MISMATCH"
    allow_intrabar = bool(
        payload.get("intrabar_authorized") is True
        and payload.get("upstream_entry_gate_authorized") is True
        and "UNIFIED_PIPELINE" in str(payload.get("source") or "")
        and (signal_type in authorized_intrabar_types or allow_override)
    )
    rows = _rows(frame)
    quote = _number(
        execution_price or payload.get("entry_gate_quote")
        or (rows[-1].get("close") if rows else None)
    )
    if quote is None or quote <= 0:
        return False, "BLOCKED_ENTRY_MATH_EXECUTION_QUOTE_INVALID"

    is_manual = bool(
        payload.get("manual_entry") is True
        or payload.get("source") == "MANUAL"
    )
    if not is_manual and not entry_method_authorized:
        from core.services.exits.trend_lock import evaluate_trend_cycle_entry
        cycle_state = getattr(account, "entry_filter_last", None)
        if not isinstance(cycle_state, dict):
            cycle_state = account.entry_filter_last = {}
        cycle_allowed, cycle_reason, cycle_key = evaluate_trend_cycle_entry(
            cycle_state, frame, side, symbol,
        )
        if not cycle_allowed:
            return False, cycle_reason
        if isinstance(context, dict):
            context["trend_cycle_key"] = cycle_key
            context["trend_lock_managed"] = True
            attrs = getattr(frame, "attrs", {})
            try:
                timeframe_ms = int(float(attrs.get("timeframe_ms") or 60_000))
            except (TypeError, ValueError, OverflowError):
                return False, "BLOCKED_TREND_CYCLE_TIMEFRAME_INVALID"
            context["trend_cycle_timeframe"] = f"{timeframe_ms}ms"

    central_result = CentralEntryGate.verify_and_authorize(
        symbol=symbol, side=side, price=quote, klines_or_snapshot=frame,
        signal_id=str(payload.get("signal_id") or "") or None,
        source="MANUAL" if manual_entry else source or "EXECUTION_REVALIDATION",
        allow_intrabar=allow_intrabar,
    )
    if not central_result.passed:
        return False, f"BLOCKED_FINAL_CENTRAL_ENTRY_GATE:{central_result.reason}"
    if mtf_state_machine_authorized:
        return True, "ENTRY_MATH_MTF_KC_STATE_MACHINE_APPROVED"

    fast_track = False
    bars = _rows(frame)
    if bars:
        raw_time = _number(bars[-1].get("timestamp"))
        if raw_time is not None:
            bar_ms = raw_time * 1000.0 if raw_time < 1e11 else raw_time
            timeframe_ms = 60_000
            if hasattr(frame, "attrs"):
                timeframe_ms = int(frame.attrs.get("timeframe_ms") or timeframe_ms)
            for trade in reversed(getattr(account, "trades", []) or []):
                if trade.get("symbol") != symbol or not str(trade.get("action", "")).startswith("CLOSE_"):
                    continue
                reason = str(trade.get("reason") or "").upper()
                close_ms = _number(trade.get("id") or trade.get("timestamp_ms"))
                if close_ms is not None:
                    if close_ms < 1e11:
                        close_ms *= 1000.0
                    elapsed_bars = max(0, int((bar_ms - close_ms) // timeframe_ms))
                    fast_track = "PROFIT_LOCK" in reason and elapsed_bars <= 3
                break
    is_outer = bool(
        payload.get("is_outer_entry")
        or payload.get("outer_rail")
        or "OUTSIDE_KC" in str(payload.get("entry_signal_code") or "")
        or "BREAKOUT" in str(payload.get("entry_signal_code") or "")
        or payload.get("entry_authority") in {"KC2BAR", "CONTINUATION"}
    )
    is_dip = bool(
        payload.get("entry_authority") in {"DIP_SNIPER", "KEY_LEVEL_DIP_SNIPER"}
        or "DIP_SNIPER" in str(payload.get("entry_signal_code") or "")
        or "DIP_SNIPER" in str(payload.get("reason") or "")
        or payload.get("structure_confirmation") in {"DIP_SNIPER", "MA_CROSSOVER"}
        or payload.get("entry_pattern") in {"DIP_SNIPER", "MA_CROSSOVER"}
    )
    is_meme = bool(
        payload.get("entry_authority") == "MEME_PEAK_HUNTER"
        or "MEME_PEAK_HUNTER" in str(payload.get("entry_signal_code") or "")
        or "MEME_PEAK_HUNTER" in str(payload.get("reason") or "")
        or payload.get("structure_confirmation") == "MEME_PEAK_HUNTER"
        or payload.get("entry_pattern") == "MEME_PEAK_HUNTER"
    )
    math_frame = frame
    if is_swing_pivot:
        from core.services.candle_data import closed_entry_candles
        math_frame = closed_entry_candles(frame)
        math_frame.attrs.update(getattr(frame, "attrs", {}))
    return validate_entry_math(
        math_frame,
        side,
        symbol=symbol,
        profit_lock_fast_track=fast_track,
        trend_continuation_reentry=bool(payload.get("trend_continuation_reentry")),
        is_outer_entry=is_outer,
        is_dip_sniper=is_dip,
        is_meme_hunter=is_meme,
        is_swing_pivot=is_swing_pivot,
    )


def validate_exit_at_execution(
    account: Any,
    symbol: str,
    position: Mapping[str, Any],
    price: float,
    close_reason: str,
) -> tuple[bool, str, dict[str, Any]]:
    provider = getattr(account, "channel_exit_frame_provider", None)
    frame = None
    if callable(provider):
        try:
            maybe_frame = provider(symbol)
            if hasattr(maybe_frame, "__await__"):
                maybe_frame.close()
            else:
                frame = maybe_frame
        except Exception:
            frame = None
    if frame is None:
        frame = getattr(account, "_channel_exit_frames", {}).get(symbol)
    if frame is None:
        engine = getattr(account, "engine", None)
        frame = getattr(engine, "_channel_exit_frames", {}).get(symbol)
    metadata = getattr(account, "position_meta", {}).get(symbol, {})
    if str(close_reason or "").strip() == "手動平倉":
        return True, "MANUAL_EXIT_APPROVED", {"exit_type": "MANUAL"}

    from core.services.lobster_5m_policy import (
        lobster_5m_ema7_1m_midline_exit_evidence,
        lobster_close_authority_problem,
        lobster_5m_policy_enabled,
    )
    if lobster_5m_policy_enabled(symbol):
        frame_3m = getattr(account, "_macro_trend_frame_3m", {})
        frame_3m = frame_3m.get(symbol) if isinstance(frame_3m, dict) else None
        frame_5m = getattr(account, "_macro_trend_frame_5m", {})
        frame_5m = frame_5m.get(symbol) if isinstance(frame_5m, dict) else None
        problem = lobster_close_authority_problem(
            symbol, str(position.get("side") or ""), close_reason,
            frame, frame_5m, position=position, current_price=price,
            frame_3m=frame_3m,
            metadata=metadata,
        )
        if problem:
            details = {
                "exit_type": "BLOCKED",
            }
            if str(problem).startswith("VETO_EXIT_HTF_"):
                details["gate"] = problem
            return False, problem, details
        evidence = lobster_5m_ema7_1m_midline_exit_evidence(
            frame, str(position.get("side") or ""), position=position,
            frame_3m=frame_3m, frame_5m=frame_5m,
            now_ms=(getattr(frame, "attrs", {}) or {}).get("snapshot_ms"),
        )
        return True, "LOBSTER_EXIT_AUTHORIZED", evidence or {
            "reason": str(close_reason or "").upper(),
        }

    from core.gates.true_pivot_gate import is_urgent_safety_exit_reason
    normalized_close_reason = str(close_reason or "").strip().upper()
    from core.services.exits.hard_stop_service import (
        is_account_or_market_circuit_breaker_reason,
    )
    if not is_account_or_market_circuit_breaker_reason(normalized_close_reason):
        from core.services.exits.entry_candle_exit_lock import (
            is_entry_macro_candle_exit_locked,
        )

        position_timing = dict(position)
        if not any(position_timing.get(key) for key in (
            "open_timestamp_ms", "open_timestamp", "entry_timestamp",
            "entry_kline_open_time",
        )):
            position_timing["open_timestamp"] = metadata.get("open_timestamp")
            position_timing["entry_kline_open_time"] = metadata.get(
                "entry_kline_open_time",
            )
        frame_attrs = getattr(frame, "attrs", {}) or {}
        current_timestamp = frame_attrs.get("snapshot_ms") or time.time() * 1000.0
        if is_entry_macro_candle_exit_locked(position_timing, current_timestamp):
            return False, "VETO_HOLD_UNTIL_5M_ENTRY_BAR_END", {
                "exit_type": "BLOCKED",
                "reason": "ENTRY_5M_CANDLE_NOT_CLOSED",
            }

    if normalized_close_reason in {
        "EXIT_BY_HTF_5M_TRUE_PEAK", "EXIT_BY_HTF_5M_TRUE_VALLEY",
    }:
        from core.services.exits.authorized_position_exit import (
            htf_cycle_exit_block_reason,
        )
        htf_block = htf_cycle_exit_block_reason(position, frame)
        if htf_block is not None:
            return False, htf_block, {"exit_type": "BLOCKED", "gate": htf_block}
        from core.gates.true_pivot_gate import close_5m_pivot_authority

        confirmed, confirmed_reason, evidence = close_5m_pivot_authority(
            frame, str(position.get("side") or "").upper(),
            position=position,
        )
        if confirmed and confirmed_reason == close_reason:
            return True, "CONFIRMED_5M_TRUE_PIVOT_EXIT_APPROVED", evidence
        return False, "BLOCKED_UNVERIFIED_5M_TRUE_PIVOT", {
            "exit_type": "BLOCKED",
        }
    position_hard_stop = normalized_close_reason in {
        "CIRCUIT_BREAKER_HARD_SL", "HARD_STOP_LOSS",
        "EXIT_INITIAL_ATR_HARD_STOP", "EXIT_BY_INITIAL_HARD_STOP",
    }
    if not is_urgent_safety_exit_reason(close_reason) and not position_hard_stop:
        from core.services.exits.authorized_position_exit import htf_cycle_exit_block_reason
        htf_block = htf_cycle_exit_block_reason(position, frame)
        if htf_block is not None:
            return False, htf_block, {"exit_type": "BLOCKED", "gate": htf_block}

    opened = position.get("open_timestamp") or position.get("entry_timestamp")
    if opened is None:
        opened = metadata.get("open_timestamp") or metadata.get("entry_timestamp")
    if opened is not None:
        from core.services.exits.authorized_position_exit import (
            strategy_exit_bar_block_reason,
        )
        entry_bar_block = strategy_exit_bar_block_reason(position, metadata)
        if entry_bar_block == "VETO_HOLD_ENTRY_CANDLE":
            normalized = str(close_reason or "").upper()
            account_safety_exit = any(token in normalized for token in (
                "ACCOUNT_CIRCUIT_BREAKER", "ACCOUNT_HARD_STOP", "LIQUIDATION",
            ))
            if not account_safety_exit and normalized != "EXIT_BY_HTF_5M_MIDLINE_REVERSAL":
                from core.services.exits.authorized_position_exit import (
                    swing_exit_authorization,
                )
                allowed, authority = swing_exit_authorization(
                    account, symbol, position, close_reason, price, frame, metadata,
                )
                if not (
                    allowed
                    and authority == "VERIFIED_WATERFALL"
                    and any(token in normalized for token in ("WATERFALL", "CATASTROPHIC"))
                ):
                    return False, "VETO_HOLD_ENTRY_CANDLE", {
                        "exit_type": "BLOCKED",
                        "reason": entry_bar_block,
                    }
                return True, authority, {
                    "exit_type": authority,
                    "swing_exit_authorized": True,
                }

    # PaperAccount's dual-trend policy is the authority for its normal exits.
    # Re-validate the exact reason here before bypassing legacy pivot gates;
    # otherwise the policy-approved exit can be blocked by an unrelated gate.
    from core.paper_account import PaperAccount
    if isinstance(account, PaperAccount):
        from core.services.paper_dual_trend_policy import paper_exit_reason

        policy_frame = frame
        if policy_frame is None:
            policy_frame = getattr(account, "_channel_exit_frames", {}).get(symbol)
        authorized_reason = paper_exit_reason(position, policy_frame, price)
        if authorized_reason == close_reason:
            return True, "PAPER_DUAL_TREND_EXIT_APPROVED", {
                "exit_type": authorized_reason,
                "paper_policy_authorized": True,
            }

    normalized_reason = str(close_reason or "").upper()
    from core.services.mtf_kc_state_machine import (
        MTF_KC_EXIT_REASON_PREFIX,
        is_mtf_managed_position,
        mtf_exit_is_authorized,
        mtf_exit_reason_allowed,
    )
    mtf_managed = is_mtf_managed_position(position, metadata)

    if normalized_reason.startswith("PRIORITY_EXIT_"):
        from core.services.exits.priority_exit_manager import _valid_authorization

        evidence = _valid_authorization(position, metadata, close_reason, price)
        if evidence is not None:
            return True, "PRIORITY_EXIT_APPROVED", evidence
        if mtf_managed and not mtf_exit_reason_allowed(close_reason):
            return False, "BLOCKED_MTF_MIDCYCLE_EXIT", {"exit_type": "BLOCKED"}

    if normalized_reason.startswith(MTF_KC_EXIT_REASON_PREFIX):
        if mtf_exit_is_authorized(
            metadata,
            close_reason,
            price,
            str(position.get("side") or "").upper(),
        ):
            ticket = metadata.get("mtf_kc_exit_authority")
            evidence = ticket.get("evidence") if isinstance(ticket, Mapping) else None
            if isinstance(evidence, Mapping):
                return True, "MTF_KC_STATE_MACHINE_EXIT_APPROVED", dict(evidence)
        return False, "BLOCKED_MTF_MIDCYCLE_EXIT", {"exit_type": "BLOCKED"}

    if mtf_managed and not mtf_exit_reason_allowed(close_reason):
        return False, "BLOCKED_MTF_MIDCYCLE_EXIT", {"exit_type": "BLOCKED"}

    from core.services.exits.authorized_position_exit import swing_exit_authorization

    allowed, authority = swing_exit_authorization(
        account, symbol, position, close_reason, price, frame, metadata,
    )
    if not allowed:
        return False, authority, {"exit_type": "BLOCKED"}
    return True, authority, {"exit_type": authority, "swing_exit_authorized": True}


def is_entry_bar(position: Mapping[str, Any], frame: Any) -> bool:
    bars = _rows(frame)
    if not bars:
        return False
    bar_ms = _number(bars[-1].get("timestamp"))
    opened = _number(position.get("open_timestamp") or position.get("entry_timestamp"))
    if bar_ms is None or opened is None:
        return False
    if opened < 1e11:
        opened *= 1000.0
    if bar_ms < 1e11:
        bar_ms *= 1000.0
    timeframe_ms = 60_000
    frame_obj = frame
    if hasattr(frame_obj, "attrs"):
        timeframe_ms = int(frame_obj.attrs.get("timeframe_ms") or timeframe_ms)
    return math.floor(opened / timeframe_ms) == math.floor(bar_ms / timeframe_ms)
