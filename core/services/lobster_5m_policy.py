"""Service and symbol scope for the Lobster 5m exit policy."""

import os
import math


LOBSTER_KC_SLOPE_THRESHOLD_ATR = 0.005
LOBSTER_ENTRY_MIN_BODY_ATR = 0.35
LOBSTER_ENTRY_MIN_BODY_RATIO = 0.25
LOBSTER_ENTRY_MAX_5M_MIDLINE_DISTANCE_ATR = 1.2
LOBSTER_15M_OPPOSITE_SLOPE_THRESHOLD_ATR = 0.05
LOBSTER_RETEST_NEAR_MID_ATR = 0.15
LOBSTER_PEAK_PROFIT_MIN_5M_ATR = 0.5
LOBSTER_PEAK_PROFIT_MIN_NET_ROE_PCT = 2.0
LOBSTER_TREND_EXIT_REASONS = frozenset({
    "EXIT_BY_HTF_5M_MIDLINE_REVERSAL",
    "EXIT_BY_VERIFIED_OUTER_KC_PEAK",
    "EXIT_BY_VERIFIED_OUTER_KC_VALLEY",
})


def lobster_5m_policy_enabled(symbol: str) -> bool:
    """Enable by default only for Lobster on the binance-8006 service."""
    from core.symbol_aliases import is_lobster_symbol

    if not is_lobster_symbol(symbol):
        return False
    from core.config import PORT
    if int(PORT) != 8006:
        return False
    configured = os.getenv("LOBSTER_5M_POLICY_ENABLED")
    if configured is not None:
        return configured.strip().lower() in {"1", "true", "yes", "on"}
    return True


def lobster_5m_state_entry_authorized(meta, side: str) -> bool:
    """Accept only a verified native-5m state-machine entry at account boundaries."""
    normalized_side = str(side or "").upper()
    if normalized_side not in {"LONG", "SHORT"}:
        return False
    if not isinstance(meta, dict):
        return False
    entry = meta.get("lobster_5m_state_entry")
    if not isinstance(entry, dict) or entry.get("valid") is not True:
        return False
    expected_direction = "UP" if normalized_side == "LONG" else "DOWN"
    try:
        bar_id = int(entry.get("bar_id") or 0)
    except (TypeError, ValueError, OverflowError):
        return False
    return (
        str(entry.get("side") or "").upper() == normalized_side
        and str(entry.get("direction") or "").upper() == expected_direction
        and bar_id > 0
    )


def lobster_closed_5m_kc_evidence(frame_5m):
    """Return closed 5m KC direction and turn evidence using the active KC formula."""
    try:
        from core.services.candle_data import closed_entry_candles

        closed = closed_entry_candles(frame_5m)
        required = {"timestamp", "kc_middle", "atr"}
        if len(closed) < 3 or not required.issubset(closed.columns):
            return None
        previous, current = closed.iloc[-2], closed.iloc[-1]
        older = closed.iloc[-3]
        values = [
            float(row[key]) for row in (older, previous, current)
            for key in ("timestamp", "kc_middle", "atr")
        ]
        if not all(math.isfinite(value) and value > 0 for value in values):
            return None
        previous_slope = (
            float(previous["kc_middle"]) - float(older["kc_middle"])
        ) / float(previous["atr"])
        current_slope = (
            float(current["kc_middle"]) - float(previous["kc_middle"])
        ) / float(current["atr"])
        threshold = LOBSTER_KC_SLOPE_THRESHOLD_ATR
        previous_direction = (
            "UP" if previous_slope > threshold else
            "DOWN" if previous_slope < -threshold else "FLAT"
        )
        direction = (
            "UP" if current_slope > threshold else
            "DOWN" if current_slope < -threshold else "FLAT"
        )
        stamp = float(current["timestamp"])
        if stamp < 1e11:
            stamp *= 1000.0
        trend_start_ms = int(stamp)
        if direction in ("UP", "DOWN"):
            desired = 1.0 if direction == "UP" else -1.0
            for index in range(len(closed) - 1, 0, -1):
                row = closed.iloc[index]
                prior_row = closed.iloc[index - 1]
                segment = (
                    float(row["kc_middle"]) - float(prior_row["kc_middle"])
                ) / float(row["atr"])
                if desired * segment <= threshold:
                    break
                start_stamp = float(row["timestamp"])
                trend_start_ms = int(start_stamp * (1000.0 if start_stamp < 1e11 else 1.0))
        return {
            "bar_id": int(stamp),
            "trend_start_bar_id": trend_start_ms,
            "previous_slope_atr": previous_slope,
            "slope_atr": current_slope,
            "previous_direction": previous_direction,
            "direction": direction,
            "kc_middle": float(current["kc_middle"]),
            "close": float(current.get("close", float("nan"))),
            "open": float(current.get("open", float("nan"))),
            "kc_upper": float(current["kc_upper"]),
            "kc_lower": float(current["kc_lower"]),
            "atr": float(current["atr"]),
            "turn_up": previous_direction in ("DOWN", "FLAT") and direction == "UP",
            "turn_down": previous_direction in ("UP", "FLAT") and direction == "DOWN",
        }
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, IndexError):
        return None


def lobster_native_5m_kc_state(frame_5m):
    """Match the chart label using the latest two verified closed native 5m bars."""
    try:
        from core.services.candle_data import closed_entry_candles

        closed = closed_entry_candles(frame_5m)
        if len(closed) < 2 or not {"timestamp", "kc_middle"}.issubset(closed.columns):
            return None
        previous, current = closed.iloc[-2], closed.iloc[-1]
        previous_mid = float(previous["kc_middle"])
        current_mid = float(current["kc_middle"])
        timestamp = float(current["timestamp"])
        if not all(
            math.isfinite(value) and value > 0
            for value in (previous_mid, current_mid, timestamp)
        ):
            return None
        tolerance = max(abs(previous_mid), abs(current_mid)) * 1e-12
        delta = current_mid - previous_mid
        direction = (
            "UP" if delta > tolerance else
            "DOWN" if -delta > tolerance else
            "FLAT"
        )
        bar_id = int(timestamp * (1000.0 if timestamp < 1e11 else 1.0))
        return {
            "bar_id": bar_id,
            "direction": direction,
            "previous_kc_middle": previous_mid,
            "kc_middle": current_mid,
            "tolerance": tolerance,
        }
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, IndexError):
        return None


def evaluate_lobster_5m_trend_entry(frame_5m, frame_15m, quote, *, quote_timestamp=None):
    """Authorize a Lobster entry only from the chart-matched closed 5m KC state."""
    evidence = lobster_closed_5m_kc_evidence(frame_5m)
    if evidence is None:
        return None, "BLOCKED_LOBSTER_5M_KC_STATE_UNAVAILABLE", {}
    direction = evidence["direction"]
    if direction == "FLAT":
        return None, "BLOCKED_LOBSTER_5M_KC_STATE_FLAT", evidence
    if evidence.get("turn_up") is True:
        direction = "UP"
    elif evidence.get("turn_down") is True:
        direction = "DOWN"
    else:
        return None, "BLOCKED_LOBSTER_5M_KC_TURN_NOT_CONFIRMED", evidence
    try:
        price = float(quote)
    except (TypeError, ValueError, OverflowError):
        return None, "BLOCKED_LOBSTER_EXECUTION_QUOTE_INVALID", evidence
    if not math.isfinite(price) or price <= 0:
        return None, "BLOCKED_LOBSTER_EXECUTION_QUOTE_INVALID", evidence
    from core.gates.htf_regime_gate import _lobster_quote_freshness_problem
    quote_problem = _lobster_quote_freshness_problem(quote_timestamp)
    if quote_problem:
        return None, quote_problem, evidence

    try:
        if frame_15m is None:
            return None, "BLOCKED_LOBSTER_15M_DATA_UNAVAILABLE", evidence
        from core.indicators.dual_timeframe_provider import DualTimeframeProvider
        summary = DualTimeframeProvider.get_15m_trend(frame_15m)
        macro_direction = str(summary.get("15m_big_trend") or "").upper()
        kc_direction = str(summary.get("15m_kc_trend") or "").upper()
        if macro_direction not in {"UP", "DOWN", "BULLISH", "BEARISH", "RANGE"} or kc_direction == "UNKNOWN":
            return None, "BLOCKED_LOBSTER_15M_DATA_INVALID", {
                **evidence, "15m_big_trend": macro_direction,
                "15m_kc_trend": kc_direction,
            }
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return None, "BLOCKED_LOBSTER_15M_DATA_INVALID", evidence

    side = "LONG" if direction == "UP" else "SHORT"
    if (side == "LONG" and macro_direction in {"DOWN", "BEARISH"}) or (
        side == "SHORT" and macro_direction in {"UP", "BULLISH"}
    ):
        return None, "BLOCKED_LOBSTER_15M_STRONG_OPPOSITE", {
            **evidence, "side": side, "15m_big_trend": macro_direction,
            "15m_kc_trend": kc_direction,
        }
    return side, f"LOBSTER_5M_KC_STATE_{direction}_{side}", {
        **evidence,
        "side": side,
        "15m_big_trend": macro_direction,
        "15m_kc_trend": kc_direction,
        "quote": price,
    }


def evaluate_lobster_5m_trend_exit(frame_5m, side, position):
    """Exit only when a completed 5m KC direction no longer matches the held side."""
    evidence = lobster_native_5m_kc_state(frame_5m)
    if evidence is None:
        return False, "BLOCKED_LOBSTER_5M_KC_STATE_UNAVAILABLE", {}
    side = str(side or "").upper()
    if side not in {"LONG", "SHORT"}:
        return False, "BLOCKED_LOBSTER_POSITION_SIDE_INVALID", evidence
    position_extra = (
        position.get("lobster_5m_state_entry")
        if isinstance(position, dict)
        else getattr(position, "extra", {}).get("lobster_5m_state_entry")
        if isinstance(getattr(position, "extra", None), dict)
        else None
    )
    try:
        entry_bar_id = int((position_extra or {}).get("bar_id") or 0)
    except (TypeError, ValueError, OverflowError):
        entry_bar_id = 0
    if entry_bar_id <= 0:
        raw_opened = (
            position.get("open_timestamp_ms") or position.get("open_timestamp")
            if isinstance(position, dict)
            else getattr(position, "open_timestamp_ms", 0) or getattr(position, "open_timestamp", 0)
        )
        try:
            opened_ms = float(raw_opened or 0)
        except (TypeError, ValueError, OverflowError):
            opened_ms = 0.0
        if 0 < opened_ms < 1e11:
            opened_ms *= 1000.0
        if not math.isfinite(opened_ms) or opened_ms <= 0:
            return False, "BLOCKED_LOBSTER_POSITION_TIME_INVALID", evidence
        entry_bar_id = int(opened_ms // 300_000) * 300_000
    if evidence["bar_id"] <= entry_bar_id:
        return False, "LOBSTER_5M_ENTRY_BAR_LOCK", {
            **evidence, "entry_bar_id": entry_bar_id,
        }
    closed_evidence = lobster_closed_5m_kc_evidence(frame_5m)
    if isinstance(closed_evidence, dict):
        if (
            (side == "LONG" and closed_evidence.get("turn_down") is True)
            or (side == "SHORT" and closed_evidence.get("turn_up") is True)
        ):
            return True, "EXIT_BY_HTF_5M_MIDLINE_REVERSAL", {
                **closed_evidence,
                "side": side,
                "entry_bar_id": entry_bar_id,
                "trend_ended": True,
                "kc_middle_turn_confirmed": True,
            }
    direction = evidence["direction"]
    if direction == "FLAT":
        return False, "LOBSTER_5M_TREND_FLAT_HOLD", {
            **evidence, "side": side, "entry_bar_id": entry_bar_id,
            "trend_ended": False,
        }
    ended = direction != ("UP" if side == "LONG" else "DOWN")
    if not ended:
        return False, "LOBSTER_5M_TREND_CONTINUES", evidence
    return True, "EXIT_BY_HTF_5M_MIDLINE_REVERSAL", {
        **evidence, "side": side, "entry_bar_id": entry_bar_id,
        "trend_ended": True,
    }


def evaluate_lobster_outer_kc_pivot_exit(
    frame_1m,
    frame_5m,
    side,
    position,
):
    """Return a full-close signal only for a post-entry confirmed pivot outside KC."""
    from core.services.candle_data import closed_entry_candles

    held_side = str(side or "").upper()
    if held_side not in {"LONG", "SHORT"}:
        return False, "LOBSTER_OUTER_PIVOT_INVALID_SIDE", {}

    if isinstance(position, dict):
        extra = position.get("extra") if isinstance(position.get("extra"), dict) else {}
        raw_opened = position.get("open_timestamp_ms") or position.get("open_timestamp")
    else:
        extra = getattr(position, "extra", {}) if isinstance(getattr(position, "extra", None), dict) else {}
        raw_opened = getattr(position, "open_timestamp_ms", 0) or getattr(position, "open_timestamp", 0)
    try:
        opened_ms = float(raw_opened or 0)
    except (TypeError, ValueError, OverflowError):
        opened_ms = 0.0
    if 0 < opened_ms < 1e11:
        opened_ms *= 1000.0
    if not math.isfinite(opened_ms) or opened_ms <= 0:
        return False, "LOBSTER_OUTER_PIVOT_POSITION_TIME_INVALID", {}

    def scan(candidate):
        if candidate is None:
            return None
        try:
            closed = closed_entry_candles(candidate)
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
            return None
        required = {"timestamp", "open", "high", "low", "close", "kc_upper", "kc_lower", "kc_middle"}
        if closed is None or len(closed) < 3 or not required.issubset(closed.columns):
            return None

        for start in range(len(closed) - 3, -1, -1):
            left, pivot, confirm = closed.iloc[start:start + 3].iloc[0], closed.iloc[start:start + 3].iloc[1], closed.iloc[start:start + 3].iloc[2]
            try:
                pivot_ts = float(pivot["timestamp"])
                confirm_ts = float(confirm["timestamp"])
                if pivot_ts < 1e11:
                    pivot_ts *= 1000.0
                if confirm_ts < 1e11:
                    confirm_ts *= 1000.0
                if pivot_ts < opened_ms or confirm_ts < opened_ms:
                    continue
                atr = float(confirm.get("atr") or pivot.get("atr") or 0.0)
                upper = float(pivot["kc_upper"])
                lower = float(pivot["kc_lower"])
                middle = float(pivot["kc_middle"])
                confirm_upper = float(confirm["kc_upper"])
                confirm_lower = float(confirm["kc_lower"])
                confirm_middle = float(confirm["kc_middle"])
                if held_side == "LONG":
                    peak = float(pivot["high"])
                    confirm_close = float(confirm["close"])
                    pivot_midpoint = (float(pivot["open"]) + float(pivot["close"])) / 2.0
                    ma5 = float(confirm.get("ma5") or confirm_middle)
                    confirm_ma3 = float(confirm.get("ma3") or confirm_close)
                    pivot_ma3 = float(pivot.get("ma3") or float(pivot["close"]))
                    ma3_turn_down = confirm_ma3 < pivot_ma3
                    confirmed = (
                        peak >= upper
                        and peak > float(left["high"])
                        and peak > float(confirm["high"])
                        and float(confirm["close"]) < float(confirm["open"])
                        and confirm_close < pivot_midpoint
                        and (confirm_close < ma5 or ma3_turn_down)
                        and math.isfinite(peak)
                        and math.isfinite(confirm_close)
                    )
                    if confirmed:
                        return {
                            "side": held_side,
                            "pivot_timestamp": pivot_ts,
                            "confirm_timestamp": confirm_ts,
                            "pivot_high": peak,
                            "kc_upper": upper,
                            "confirm_close": confirm_close,
                            "timeframe_ms": int(candidate.attrs.get("timeframe_ms") or 60_000),
                            "reason": "EXIT_BY_VERIFIED_OUTER_KC_PEAK",
                        }
                else:
                    valley = float(pivot["low"])
                    confirm_close = float(confirm["close"])
                    pivot_midpoint = (float(pivot["open"]) + float(pivot["close"])) / 2.0
                    ma5 = float(confirm.get("ma5") or confirm_middle)
                    confirm_ma3 = float(confirm.get("ma3") or confirm_close)
                    pivot_ma3 = float(pivot.get("ma3") or float(pivot["close"]))
                    ma3_turn_up = confirm_ma3 > pivot_ma3
                    confirmed = (
                        valley <= lower
                        and valley < float(left["low"])
                        and valley < float(confirm["low"])
                        and confirm_close > float(confirm["open"])
                        and confirm_close > pivot_midpoint
                        and (confirm_close > ma5 or ma3_turn_up)
                        and math.isfinite(valley)
                        and math.isfinite(confirm_close)
                    )
                    if confirmed:
                        return {
                            "side": held_side,
                            "pivot_timestamp": pivot_ts,
                            "confirm_timestamp": confirm_ts,
                            "pivot_low": valley,
                            "kc_lower": lower,
                            "confirm_close": confirm_close,
                            "timeframe_ms": int(candidate.attrs.get("timeframe_ms") or 60_000),
                            "reason": "EXIT_BY_VERIFIED_OUTER_KC_VALLEY",
                        }
            except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
                continue
        return None

    evidence = scan(frame_5m) or scan(frame_1m)
    if evidence is None:
        return False, "LOBSTER_OUTER_PIVOT_NOT_CONFIRMED", {}
    return True, evidence["reason"], evidence


def evaluate_lobster_5m_dual_track_entry(
    frame_1m, frame_5m, frame_15m, quote, *, quote_timestamp=None,
    reentry_count=0, current_trend_id="",
):
    """Evaluate symmetric closed-bar 5m trend entries, including counter-color retests."""
    try:
        import pandas as pd
        from core.services.candle_data import closed_entry_candles

        if not isinstance(frame_1m, pd.DataFrame) or frame_1m.empty:
            return None, "BLOCKED_LOBSTER_1M_DATA_UNAVAILABLE", {}
        if not isinstance(frame_5m, pd.DataFrame) or frame_5m.empty:
            return None, "BLOCKED_LOBSTER_5M_DATA_UNAVAILABLE", {}
        from core.gates.htf_regime_gate import _lobster_quote_freshness_problem
        quote_problem = _lobster_quote_freshness_problem(quote_timestamp)
        if quote_problem:
            return None, quote_problem, {}
        closed_1m = closed_entry_candles(frame_1m)
        closed_5m = closed_entry_candles(frame_5m)
        if len(closed_1m) < 1 or closed_5m.empty:
            return None, "BLOCKED_LOBSTER_CLOSED_CANDLE_DATA_UNAVAILABLE", {}
        candle = closed_1m.iloc[-1]
        previous_candle = closed_1m.iloc[-2] if len(closed_1m) >= 2 else None
        older_candle = closed_1m.iloc[-3] if len(closed_1m) >= 3 else None
        evidence_5m = lobster_closed_5m_kc_evidence(frame_5m)
        if evidence_5m is None:
            return None, "BLOCKED_LOBSTER_5M_KC_SLOPE_DATA_INVALID", {}
        required_1m = ("open", "high", "low", "close", "atr", "timestamp")
        values = [float(candle[key]) for key in required_1m]
        if not all(math.isfinite(value) and value > 0 for value in values):
            return None, "BLOCKED_LOBSTER_1M_CANDLE_INVALID", evidence_5m
        opening, high, low, close, atr, bar_id = values
        if low > min(opening, close) or high < max(opening, close) or high <= low:
            return None, "BLOCKED_LOBSTER_1M_CANDLE_INVALID", evidence_5m
        body = abs(close - opening)
        body_ratio = body / (high - low)
        body_atr = body / atr
        if body_atr < LOBSTER_ENTRY_MIN_BODY_ATR or body_ratio < LOBSTER_ENTRY_MIN_BODY_RATIO:
            return None, "BLOCKED_LOBSTER_ENTRY_BODY_TOO_SMALL", evidence_5m
        price = float(quote)
        if not math.isfinite(price) or price <= 0:
            return None, "BLOCKED_LOBSTER_EXECUTION_QUOTE_INVALID", evidence_5m
        macro_direction = "NEUTRAL"
        try:
            from core.indicators.dual_timeframe_provider import DualTimeframeProvider
            provider_15m = DualTimeframeProvider.get_15m_trend(frame_15m)
            provider_direction = str(
                provider_15m.get("15m_big_trend")
                if isinstance(provider_15m, dict) else ""
            ).upper()
            if provider_direction in ("UP", "BULLISH", "BULL", "LONG"):
                macro_direction = "UP"
            elif provider_direction in ("DOWN", "BEARISH", "BEAR", "SHORT"):
                macro_direction = "DOWN"
            elif provider_direction in ("RANGE", "NEUTRAL", "FLAT"):
                macro_direction = "NEUTRAL"
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
            provider_15m = None
        if (
            macro_direction == "NEUTRAL"
            and isinstance(frame_15m, pd.DataFrame)
            and not frame_15m.empty
        ):
            closed_15m = closed_entry_candles(frame_15m)
            if len(closed_15m) >= 2 and {"kc_middle", "atr"}.issubset(closed_15m.columns):
                p15, c15 = closed_15m.iloc[-2], closed_15m.iloc[-1]
                try:
                    atr_15m = float(c15["atr"])
                    slope_15m = (
                        float(c15["kc_middle"]) - float(p15["kc_middle"])
                    ) / atr_15m
                    if math.isfinite(atr_15m) and atr_15m > 0 and math.isfinite(slope_15m):
                        macro_direction = (
                            "UP" if slope_15m >= LOBSTER_15M_OPPOSITE_SLOPE_THRESHOLD_ATR else
                            "DOWN" if slope_15m <= -LOBSTER_15M_OPPOSITE_SLOPE_THRESHOLD_ATR else "NEUTRAL"
                        )
                except (TypeError, ValueError, ZeroDivisionError, OverflowError):
                    macro_direction = "NEUTRAL"

        mid = float(evidence_5m["kc_middle"])
        upper = float(evidence_5m["kc_upper"])
        lower = float(evidence_5m["kc_lower"])
        if not (math.isfinite(mid) and lower < mid < upper):
            return None, "BLOCKED_LOBSTER_5M_KC_CHANNEL_INVALID", evidence_5m
        direction = evidence_5m["direction"]
        trend_id = f"LOBSTER_5M_{direction}_{evidence_5m['trend_start_bar_id']}"
        reentries = (
            max(0, int(reentry_count or 0))
            if str(current_trend_id or "") == trend_id else 0
        )
        previous_close = (
            float(previous_candle["close"]) if previous_candle is not None else float("nan")
        )
        previous_open = (
            float(previous_candle["open"]) if previous_candle is not None else float("nan")
        )
        previous_body = abs(previous_close - previous_open) if previous_candle is not None else 0.0
        previous_volume = (
            float(previous_candle.get("volume", 0.0) or 0.0)
            if previous_candle is not None else 0.0
        )
        current_volume = float(candle.get("volume", 0.0) or 0.0)
        prior_to_previous_close = (
            float(older_candle["close"]) if older_candle is not None else float("nan")
        )
        atr_5m = float(evidence_5m["atr"])
        near_tol = LOBSTER_RETEST_NEAR_MID_ATR * atr_5m if math.isfinite(atr_5m) and atr_5m > 0 else 0.0
        turned_from_flat = evidence_5m["previous_direction"] == "FLAT"
        long_location = close > mid and price > mid
        short_location = close < mid and price < mid

        side = None
        track = None
        if direction == "UP" and long_location and macro_direction != "DOWN":
            green = close > opening
            healthy_green = (
                green and body_atr >= LOBSTER_ENTRY_MIN_BODY_ATR
                and body_ratio >= LOBSTER_ENTRY_MIN_BODY_RATIO
            )
            breakout = (
                (previous_close <= mid and close > mid and healthy_green)
                or (turned_from_flat and healthy_green)
                or (evidence_5m["turn_up"] and close > mid and healthy_green)
            )
            red_retest = (
                close < opening and previous_close > mid
                and float(candle["low"]) <= mid + near_tol
            )
            shrinking_red = (
                close < opening and previous_close > mid
                and previous_close > previous_open and previous_body > 0
                and body < previous_body / 3.0
                and previous_volume > 0 and current_volume < previous_volume
            )
            if breakout or red_retest or shrinking_red:
                side = "LONG"
                if evidence_5m["turn_up"] and breakout:
                    track = "A_TURN"
                else:
                    track = "BREAKOUT" if breakout else "SHRINKING_PULLBACK" if shrinking_red else "MIDLINE_RETEST"
        elif direction == "DOWN" and short_location and macro_direction != "UP":
            red = close < opening
            healthy_red = (
                red and body_atr >= LOBSTER_ENTRY_MIN_BODY_ATR
                and body_ratio >= LOBSTER_ENTRY_MIN_BODY_RATIO
            )
            breakdown = (
                (previous_close >= mid and close < mid and healthy_red)
                or (turned_from_flat and healthy_red)
                or (evidence_5m["turn_down"] and close < mid and healthy_red)
            )
            green_retest = (
                close > opening and previous_close < mid
                and float(candle["high"]) >= mid - near_tol
            )
            shrinking_green = (
                close > opening and previous_close < mid
                and previous_close < previous_open and previous_body > 0
                and body < previous_body / 3.0
                and previous_volume > 0 and current_volume < previous_volume
            )
            if breakdown or green_retest or shrinking_green:
                side = "SHORT"
                if evidence_5m["turn_down"] and breakdown:
                    track = "A_TURN"
                else:
                    track = "BREAKDOWN" if breakdown else "SHRINKING_BOUNCE" if shrinking_green else "MIDLINE_RETEST"
        if side is None:
            return None, "BLOCKED_LOBSTER_NO_CLOSED_5M_TREND_SETUP", {
                **evidence_5m, "macro_direction": macro_direction,
                "closed_1m_close": close, "closed_1m_open": opening,
                "closed_1m_color": "GREEN" if close > opening else "RED" if close < opening else "DOJI",
            }
        ma_columns = {"ma5", "ma15"}
        if (
            previous_candle is None
            or not ma_columns.issubset(closed_1m.columns)
        ):
            return None, "BLOCKED_LOBSTER_1M_MA_ALIGNMENT_DATA_UNAVAILABLE", {
                **evidence_5m, "side": side,
            }
        try:
            previous_ma5 = float(previous_candle["ma5"])
            current_ma5 = float(candle["ma5"])
            current_ma15 = float(candle["ma15"])
        except (TypeError, ValueError, OverflowError):
            return None, "BLOCKED_LOBSTER_1M_MA_ALIGNMENT_DATA_INVALID", {
                **evidence_5m, "side": side,
            }
        ma_values = (previous_ma5, current_ma5, current_ma15)
        if not all(math.isfinite(value) and value > 0 for value in ma_values):
            return None, "BLOCKED_LOBSTER_1M_MA_ALIGNMENT_DATA_INVALID", {
                **evidence_5m, "side": side,
            }
        ma_alignment_ok = (
            current_ma5 > current_ma15 and current_ma5 > previous_ma5
            if side == "LONG" else
            current_ma5 < current_ma15 and current_ma5 < previous_ma5
        )
        if not ma_alignment_ok:
            return None, "BLOCKED_LOBSTER_1M_MA_ALIGNMENT", {
                **evidence_5m,
                "side": side,
                "previous_ma5": previous_ma5,
                "current_ma5": current_ma5,
                "current_ma15": current_ma15,
            }
        atr_5m = float(evidence_5m["atr"])
        closed_5m_mid = float(evidence_5m["kc_middle"])
        closed_5m_upper = float(evidence_5m["kc_upper"])
        closed_5m_lower = float(evidence_5m["kc_lower"])
        if not (
            math.isfinite(atr_5m) and atr_5m > 0
            and math.isfinite(closed_5m_mid)
            and math.isfinite(closed_5m_upper)
            and math.isfinite(closed_5m_lower)
        ):
            return None, "BLOCKED_LOBSTER_5M_ENTRY_EXTENSION_DATA_INVALID", evidence_5m
        execution_reference = max(close, price) if side == "LONG" else min(close, price)
        distance_atr = abs(execution_reference - closed_5m_mid) / atr_5m
        beyond_entry_band = (
            execution_reference > closed_5m_upper
            if side == "LONG" else
            execution_reference < closed_5m_lower
        )
        if (
            distance_atr > LOBSTER_ENTRY_MAX_5M_MIDLINE_DISTANCE_ATR
            or beyond_entry_band
        ):
            return None, "BLOCKED_LOBSTER_5M_ENTRY_OVEREXTENDED", {
                **evidence_5m,
                "side": side,
                "entry_reference_price": execution_reference,
                "midline_distance_atr": distance_atr,
                "beyond_entry_band": beyond_entry_band,
                "max_midline_distance_atr": LOBSTER_ENTRY_MAX_5M_MIDLINE_DISTANCE_ATR,
            }
        result = {
            **evidence_5m,
            "side": side,
            "entry_track": track,
            "trend_id": trend_id,
            "signal_id": f"LOBSTER:{trend_id}:{int(bar_id)}:{side}:{track}",
            "candle_bar_id": int(bar_id),
            "candle_open": opening,
            "candle_close": close,
            "candle_high": high,
            "candle_low": low,
            "candle_color": "GREEN" if close > opening else "RED" if close < opening else "DOJI",
            "body_ratio": body_ratio,
            "body_atr": body_atr,
            "previous_ma5": previous_ma5,
            "current_ma5": current_ma5,
            "current_ma15": current_ma15,
            "midline_distance_atr": distance_atr,
            "macro_direction": macro_direction,
            "reentry_count": reentries,
        }
        return side, f"LOBSTER_TRACK_{track}_{side}", result
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, IndexError):
        return None, "BLOCKED_LOBSTER_ENTRY_DATA_INVALID", {}


def lobster_consecutive_2bar_midline_break_evidence(
    frame_1m, frame_5m, side: str, position=None,
):
    """Return evidence when two consecutive post-entry closed 1m bodies break the 5m KC midline."""
    try:
        from core.services.candle_data import closed_entry_candles

        side_upper = str(side or "").upper()
        if side_upper not in {"LONG", "SHORT"}:
            return None
        closed_1m = closed_entry_candles(frame_1m)
        if len(closed_1m) < 2 or not {"open", "close", "timestamp"}.issubset(closed_1m.columns):
            return None
        evidence_5m = lobster_closed_5m_kc_evidence(frame_5m)
        if evidence_5m is not None:
            mid_5m = float(evidence_5m["kc_middle"])
        else:
            closed_5m = closed_entry_candles(frame_5m)
            if closed_5m.empty or "kc_middle" not in closed_5m.columns:
                return None
            mid_5m = float(closed_5m.iloc[-1]["kc_middle"])
        if not math.isfinite(mid_5m) or mid_5m <= 0:
            return None

        prev_bar, curr_bar = closed_1m.iloc[-2], closed_1m.iloc[-1]
        prev_open, prev_close = float(prev_bar["open"]), float(prev_bar["close"])
        curr_open, curr_close = float(curr_bar["open"]), float(curr_bar["close"])
        prev_ts, curr_ts = float(prev_bar["timestamp"]), float(curr_bar["timestamp"])
        if prev_ts < 1e11:
            prev_ts *= 1000.0
        if curr_ts < 1e11:
            curr_ts *= 1000.0
        if not all(
            math.isfinite(val) and val > 0
            for val in (prev_open, prev_close, curr_open, curr_close, prev_ts, curr_ts)
        ):
            return None
        if curr_ts <= prev_ts:
            return None
        if abs(prev_close - prev_open) <= 0 or abs(curr_close - curr_open) <= 0:
            return None

        if position is not None:
            pos_get = position.get if isinstance(position, dict) else (lambda k, d=None: getattr(position, k, d))
            opened_ms = float(pos_get("open_timestamp_ms", 0) or 0)
            if opened_ms <= 0:
                opened_sec = float(pos_get("open_timestamp", 0) or 0)
                opened_ms = opened_sec * 1000.0 if 0 < opened_sec < 1e11 else opened_sec
            if opened_ms <= 0:
                return None
            entry_1m_bar_id = int(opened_ms // 60_000) * 60_000
            if int(prev_ts) < entry_1m_bar_id + 60_000:
                return None

        if side_upper == "LONG":
            broken = (
                prev_close < mid_5m and (prev_close < prev_open or prev_open < mid_5m)
                and curr_close < mid_5m and (curr_close < curr_open or curr_open < mid_5m)
            )
        else:
            broken = (
                prev_close > mid_5m and (prev_close > prev_open or prev_open > mid_5m)
                and curr_close > mid_5m and (curr_close > curr_open or curr_open > mid_5m)
            )
        if not broken:
            return None
        return {
            "kc_middle_5m": mid_5m,
            "prev_bar_id": int(prev_ts),
            "curr_bar_id": int(curr_ts),
            "prev_open": prev_open,
            "prev_close": prev_close,
            "curr_open": curr_open,
            "curr_close": curr_close,
            "side": side_upper,
        }
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, IndexError):
        return None


def lobster_close_authority_problem(
    symbol: str, side: str, reason: str, frame_1m, frame_5m=None,
    position=None, current_price=None,
) -> str | None:
    """Final close boundary for the 5m trend state machine and disaster stops."""
    if not lobster_5m_policy_enabled(symbol):
        return None
    reason_upper = str(reason or "").upper()
    if "MANUAL" in reason_upper or "手動" in str(reason or ""):
        return None
    if reason_upper in {
        "EXIT_BY_LOBSTER_2ATR_CIRCUIT_BREAKER",
        "EXIT_BY_LOBSTER_3ATR_BLACK_SWAN_CIRCUIT_BREAKER",
    }:
        try:
            authorized_reason, data_problem, _evidence = evaluate_lobster_independent_exit_risk(
                position, frame_1m, frame_5m, float(current_price),
            )
            allowed = data_problem is None
            if allowed and authorized_reason == reason:
                return None
            return "BLOCKED_LOBSTER_EXIT_NOT_AUTHORIZED"
        except (TypeError, ValueError, OverflowError, AttributeError):
            return "BLOCKED_LOBSTER_DISASTER_STOP_DATA_INVALID"
    if reason_upper in {
        "EXIT_BY_VERIFIED_OUTER_KC_PEAK",
        "EXIT_BY_VERIFIED_OUTER_KC_VALLEY",
    }:
        try:
            pivot_ok, pivot_reason, _evidence = evaluate_lobster_outer_kc_pivot_exit(
                frame_1m,
                frame_5m,
                side,
                position,
            )
            if pivot_ok and pivot_reason == reason_upper:
                return None
            return "BLOCKED_LOBSTER_OUTER_KC_PIVOT_NOT_CONFIRMED"
        except (TypeError, ValueError, OverflowError, AttributeError):
            return "BLOCKED_LOBSTER_OUTER_KC_PIVOT_DATA_INVALID"
    from core.services.exits.hard_stop_service import (
        is_account_or_market_circuit_breaker_reason,
    )
    if is_account_or_market_circuit_breaker_reason(reason_upper):
        return None
    if reason_upper in {
        "EXIT_INITIAL_ATR_HARD_STOP",
        "EXIT_BY_INITIAL_HARD_STOP",
        "HARD_STOP_LOSS",
        "CIRCUIT_BREAKER_HARD_SL",
    }:
        try:
            data = (
                position.to_dict()
                if callable(getattr(position, "to_dict", None))
                else dict(position or {})
            )
            stop = float(
                data.get("stop_loss_price")
                or data.get("initial_sl")
                or data.get("sl")
                or 0.0
            )
            price = float(current_price)
            held_side = str(data.get("side") or side or "").upper()
            hit = (
                math.isfinite(stop) and math.isfinite(price) and stop > 0 and price > 0
                and (
                    (held_side == "LONG" and price <= stop)
                    or (held_side == "SHORT" and price >= stop)
                )
            )
            return None if hit else "BLOCKED_LOBSTER_HARD_STOP_NOT_HIT"
        except (TypeError, ValueError, OverflowError):
            return "BLOCKED_LOBSTER_HARD_STOP_DATA_INVALID"
    if reason_upper not in LOBSTER_TREND_EXIT_REASONS:
        return "BLOCKED_LOBSTER_CLOSE_REQUIRES_5M_TREND_STATE"
    side = str(side or "").upper()
    if side not in {"LONG", "SHORT"} or position is None:
        return "BLOCKED_LOBSTER_5M_TREND_EXIT_DATA_UNAVAILABLE"
    attrs = getattr(frame_1m, "attrs", {}) or {}
    if frame_5m is None and isinstance(attrs, dict):
        frame_5m = attrs.get("df_5m")
    try:
        should_exit, verified_reason, _evidence = evaluate_lobster_5m_trend_exit(
            frame_5m, side, position,
        )
    except (TypeError, ValueError, OverflowError, AttributeError):
        return "BLOCKED_LOBSTER_5M_TREND_EXIT_DATA_INVALID"
    if should_exit and verified_reason == reason:
        return None
    return f"BLOCKED_{verified_reason}"


def evaluate_lobster_independent_exit_risk(
    position, frame_1m, frame_5m, executable_price: float,
):
    """Return independent hard-stop, catastrophe, and Net-ROE profit-lock exits."""
    try:
        from core.services.candle_data import closed_entry_candles

        data = (
            position.to_dict()
            if callable(getattr(position, "to_dict", None))
            else position if isinstance(position, dict) else dict(position)
        )
        extra = data.get("extra") if isinstance(data.get("extra"), dict) else {}
        side = str(data.get("side") or "").upper()
        entry = float(data.get("entry_price") or 0.0)
        qty = float(data.get("qty", data.get("quantity", 0.0)) or 0.0)
        price = float(executable_price)
        entry_atr = float(extra.get("entry_atr") or data.get("entry_atr") or 0.0)
        if (
            side not in {"LONG", "SHORT"}
            or not all(math.isfinite(value) and value > 0 for value in (entry, qty, price, entry_atr))
        ):
            return None, "BLOCKED_LOBSTER_RISK_DATA_INVALID", {}

        adverse = entry - price if side == "LONG" else price - entry
        if adverse >= 2.0 * entry_atr:
            return "EXIT_BY_LOBSTER_2ATR_CIRCUIT_BREAKER", None, {
                "entry_reference": entry, "executable_price": price,
                "adverse_move": adverse, "entry_atr": entry_atr,
                "threshold_atr": 2.0,
            }

        closed_1m = closed_entry_candles(frame_1m)
        closed_5m = closed_entry_candles(frame_5m)
        if not closed_1m.empty and not closed_5m.empty:
            one = closed_1m.iloc[-1]
            five = closed_5m.iloc[-1]
            op, close = float(one["open"]), float(one["close"])
            atr = float(one["atr"])
            mid, upper, lower = (
                float(five[key]) for key in ("kc_middle", "kc_upper", "kc_lower")
            )
            valid = all(math.isfinite(v) and v > 0 for v in (op, close, atr, mid, upper, lower))
            if valid:
                black_swan = (
                    side == "LONG" and close < op and op - close >= 3.0 * atr
                    and close < lower and price < lower
                ) or (
                    side == "SHORT" and close > op and close - op >= 3.0 * atr
                    and close > upper and price > upper
                )
                if black_swan:
                    return "EXIT_BY_LOBSTER_3ATR_BLACK_SWAN_CIRCUIT_BREAKER", None, {
                        "candle_body": abs(close - op), "atr": atr,
                        "close": close, "kc_upper": upper, "kc_lower": lower,
                    }

        # Lobster ordinary positions are held until the native 5m cycle reverses.
        # Net-ROE profit locks are not an independent early-exit authority.
        return None, None, {}
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, IndexError):
        return None, "BLOCKED_LOBSTER_RISK_DATA_INVALID", {}
