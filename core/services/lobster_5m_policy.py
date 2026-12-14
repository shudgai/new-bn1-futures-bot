"""Service and symbol scope for the Lobster 3m+1m KC midline policy (port 8006)."""

import math
import os
import time


from core.services.lobster_kc_exit_monitor import EXIT_REASONS

LOBSTER_DUAL_MIDLINE_EXIT_REASON = EXIT_REASONS["LONG_BODY"]
LOBSTER_TREND_EXIT_REASONS = frozenset({
    *EXIT_REASONS.values(),
})
LOBSTER_OUTER_PEAK_EXIT_REASON = "KC_OUTER_PEAK_TURN"
LOBSTER_OUTER_VALLEY_EXIT_REASON = "KC_OUTER_VALLEY_TURN"
LOBSTER_SAFETY_EXIT_REASONS = frozenset({
    "EXIT_INITIAL_ATR_HARD_STOP",
    "EXIT_BY_INITIAL_HARD_STOP",
    "HARD_STOP_LOSS",
    "CIRCUIT_BREAKER_HARD_SL",
})


KC_PEAK_MIN_NET_ROE = 0.03
LOBSTER_EARLY_START_MAX_SLOPE_TOL = 0.0001
LOBSTER_PEAK_EXIT_MIN_HOLD_BARS = 2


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


def lobster_quote_timestamp_is_fresh(timestamp, max_age_seconds: float = 15.0) -> bool:
    try:
        observed_at = float(timestamp)
        if observed_at >= 1e11:
            observed_at /= 1000.0
        age = time.time() - observed_at
        return (
            math.isfinite(observed_at)
            and math.isfinite(age)
            and -2.0 <= age <= max_age_seconds
        )
    except (TypeError, ValueError, OverflowError):
        return False


def _kc_midline_direction(
    closed_df, expected_interval_ms: int | None = None,
) -> tuple[str, float, float, int]:
    """Return the latest closed-bar KC direction and its timestamps."""
    if len(closed_df) < 2 or not {"kc_middle", "timestamp"}.issubset(closed_df.columns):
        return "FLAT", float("nan"), float("nan"), 0
    mids = closed_df["kc_middle"].tolist()
    stamps = closed_df["timestamp"].tolist()
    try:
        mids = [float(value) for value in mids]
        stamps = [float(value) for value in stamps]
    except (TypeError, ValueError, OverflowError):
        return "FLAT", float("nan"), float("nan"), 0
    if any(not math.isfinite(value) or value <= 0 for value in mids):
        return "FLAT", float("nan"), float("nan"), 0
    if any(not math.isfinite(value) or value <= 0 for value in stamps):
        return "FLAT", float("nan"), float("nan"), 0
    timestamps_ms = [value * 1000.0 if value < 1e11 else value for value in stamps]
    if expected_interval_ms is not None and (
        timestamps_ms[-1] - timestamps_ms[-2] != expected_interval_ms
    ):
        return "FLAT", float("nan"), float("nan"), 0
    prev_mid, curr_mid = mids[-2], mids[-1]
    direction = "UP" if curr_mid > prev_mid else (
        "DOWN" if curr_mid < prev_mid else "FLAT"
    )
    return direction, prev_mid, curr_mid, int(timestamps_ms[-1])


def _resolve_closed_3m_frame(frame_1m, frame_3m=None):
    """Resolve closed 3m candles with kc_middle, resampling from 1m if needed."""
    import pandas as pd
    from core.services.candle_data import closed_entry_candles

    if frame_3m is None and frame_1m is not None:
        attrs = getattr(frame_1m, "attrs", {}) or {}
        if isinstance(attrs, dict):
            frame_3m = attrs.get("df_3m")

    if isinstance(frame_3m, pd.DataFrame) and not frame_3m.empty:
        closed_3m = closed_entry_candles(frame_3m)
        if len(closed_3m) >= 2 and {"timestamp", "kc_middle"}.issubset(closed_3m.columns):
            stamps = pd.to_numeric(closed_3m["timestamp"], errors="coerce")
            stamps_ms = stamps.where(stamps >= 1e11, stamps * 1000.0)
            if (
                not stamps_ms.isna().any()
                and len(stamps_ms) >= 2
                and float(stamps_ms.iloc[-1] - stamps_ms.iloc[-2]) == 180_000.0
            ):
                return closed_3m

    closed_1m = closed_entry_candles(frame_1m)
    required = {"timestamp", "open", "high", "low", "close"}
    if closed_1m.empty or not required.issubset(closed_1m.columns):
        return None

    df = closed_1m.copy()
    ts_num = pd.to_numeric(df["timestamp"], errors="coerce")
    ts_ms = ts_num.where(ts_num >= 1e11, ts_num * 1000.0)
    df["_timestamp_ms"] = ts_ms
    df = df.dropna(subset=["_timestamp_ms"]).sort_values("_timestamp_ms")
    if df.empty:
        return None
    df["_bucket_ms"] = (df["_timestamp_ms"] // 180_000) * 180_000
    rows = []
    for bucket_ms, group in df.groupby("_bucket_ms", sort=True):
        stamps = group["_timestamp_ms"].astype("int64").tolist()
        if (
            len(group) != 3
            or stamps != [int(bucket_ms), int(bucket_ms) + 60_000, int(bucket_ms) + 120_000]
        ):
            continue
        rows.append({
            "timestamp": int(bucket_ms),
            "open": float(group.iloc[0]["open"]),
            "high": float(pd.to_numeric(group["high"], errors="coerce").max()),
            "low": float(pd.to_numeric(group["low"], errors="coerce").min()),
            "close": float(group.iloc[-1]["close"]),
        })
    agg = pd.DataFrame(rows)
    if len(agg) < 2:
        return None
    agg["kc_middle"] = agg["close"].ewm(span=20, adjust=False).mean()
    agg["is_closed"] = True
    agg.attrs.update({
        "timeframe_ms": 180_000,
        "is_closed_only": True,
        "trusted_closed": True,
    })
    return agg


def lobster_closed_5m_kc_evidence(frame_5m):
    """Compatibility helper returning closed KC direction from a frame."""
    try:
        from core.services.candle_data import closed_entry_candles

        closed = closed_entry_candles(frame_5m)
        if len(closed) < 2 or not {"timestamp", "kc_middle"}.issubset(closed.columns):
            return None
        direction, prev_mid, curr_mid, bar_id = _kc_midline_direction(
            closed, expected_interval_ms=300_000,
        )
        if not (math.isfinite(prev_mid) and math.isfinite(curr_mid) and bar_id > 0):
            return None
        return {
            "bar_id": bar_id,
            "trend_start_bar_id": bar_id,
            "direction": direction,
            "kc_middle": curr_mid,
            "prev_kc_middle": prev_mid,
            "close": float(closed.iloc[-1].get("close", curr_mid)),
            "open": float(closed.iloc[-1].get("open", curr_mid)),
            "kc_upper": float(closed.iloc[-1].get("kc_upper", curr_mid)),
            "kc_lower": float(closed.iloc[-1].get("kc_lower", curr_mid)),
            "atr": float(closed.iloc[-1].get("atr", 1.0) or 1.0),
        }
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, IndexError):
        return None


def _normalize_timestamp_ms(value):
    try:
        stamp = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    if not math.isfinite(stamp) or stamp <= 0:
        return 0
    return int(stamp * 1000.0 if stamp < 1e11 else stamp)


def _closed_entry_frame(frame, interval_ms, required_columns, timeframe):
    """Return a contiguous, validated warm-up window or a diagnostic payload."""
    import pandas as pd
    from core.services.candle_data import closed_entry_candles

    if not isinstance(frame, pd.DataFrame) or frame.empty:
        return None, {"timeframe": timeframe, "available_bars": 0}
    closed = closed_entry_candles(frame)
    if len(closed) < 20 or not set(required_columns).issubset(closed.columns):
        return None, {
            "timeframe": timeframe,
            "available_bars": len(closed),
            "required_bars": 20,
        }
    attrs = getattr(frame, "attrs", {}) or {}
    declared_interval = attrs.get("timeframe_ms") if isinstance(attrs, dict) else None
    if declared_interval is not None:
        try:
            if float(declared_interval) != float(interval_ms):
                return None, {
                    "timeframe": timeframe,
                    "available_bars": len(closed),
                    "invalid_interval_ms": declared_interval,
                }
        except (TypeError, ValueError, OverflowError):
            return None, {
                "timeframe": timeframe,
                "available_bars": len(closed),
                "invalid_interval_ms": declared_interval,
            }

    window = closed.iloc[-20:].copy()
    try:
        stamps = [_normalize_timestamp_ms(value) for value in window["timestamp"]]
        if (
            not all(stamps)
            or any(right - left != interval_ms for left, right in zip(stamps, stamps[1:]))
        ):
            return None, {
                "timeframe": timeframe,
                "available_bars": len(closed),
                "required_bars": 20,
                "reason": "NON_CONTIGUOUS_CLOSED_BARS",
            }
        numeric = window[list(required_columns)].apply(
            pd.to_numeric, errors="coerce",
        )
        values = numeric.to_numpy(dtype=float)
        if not all(math.isfinite(value) for value in values.flat):
            return None, {
                "timeframe": timeframe,
                "available_bars": len(closed),
                "reason": "NON_FINITE_INDICATORS",
            }
        if (numeric[["open", "high", "low", "close"]] <= 0).any().any():
            return None, {
                "timeframe": timeframe,
                "available_bars": len(closed),
                "reason": "INVALID_OHLC",
            }
        invalid_ohlc = (
            (numeric["high"] < numeric[["open", "close", "low"]].max(axis=1))
            | (numeric["low"] > numeric[["open", "close", "high"]].min(axis=1))
        )
        if invalid_ohlc.any():
            return None, {
                "timeframe": timeframe,
                "available_bars": len(closed),
                "reason": "INVALID_OHLC",
            }
    except (KeyError, TypeError, ValueError, OverflowError):
        return None, {
            "timeframe": timeframe,
            "available_bars": len(closed),
            "reason": "INVALID_CLOSED_DATA",
        }
    return closed, {}


def lobster_entry_bar_open_ms(frame_1m, quote_timestamp=None):
    """Resolve the current 5m candle identity from the quote or market snapshot."""
    attrs = getattr(frame_1m, "attrs", {}) or {}
    snapshot_ms = attrs.get("snapshot_ms") if isinstance(attrs, dict) else None
    stamp_ms = _normalize_timestamp_ms(quote_timestamp or snapshot_ms)
    if stamp_ms <= 0:
        try:
            from core.services.candle_data import closed_entry_candles

            closed = closed_entry_candles(frame_1m)
            if not closed.empty:
                stamp_ms = _normalize_timestamp_ms(closed.iloc[-1].get("timestamp")) + 60_000
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
            stamp_ms = 0
    return (stamp_ms // 300_000) * 300_000 if stamp_ms > 0 else 0


def lobster_last_entry_5m_bar_ms(owner, symbol):
    """Read the persisted Lobster entry-bar lock from an account/engine owner."""
    from core.symbol_aliases import to_canonical_display_symbol

    target = to_canonical_display_symbol(symbol)
    for candidate in (owner, getattr(owner, "account", None)):
        state_machines = getattr(candidate, "_step4_state_machines", None)
        if not isinstance(state_machines, dict):
            continue
        for state_symbol, state_machine in state_machines.items():
            if to_canonical_display_symbol(state_symbol) == target:
                try:
                    return int(getattr(state_machine, "last_lobster_5m_entry_bar_ms", 0) or 0)
                except (TypeError, ValueError, OverflowError):
                    return 0
    return 0


def _lobster_structure_problem(side, candle, quote, atr):
    """Apply the shared macro structure VETO without imposing MA slope rules."""
    try:
        opening = float(candle["open"])
        high = float(candle["high"])
        low = float(candle["low"])
        close = float(candle["close"])
        upper = float(candle["kc_upper"])
        lower = float(candle["kc_lower"])
        middle = float(candle["kc_middle"])
        ma15 = float(candle["ma15"])
        channel_width = upper - lower
        body = abs(close - opening)
        upper_wick = high - max(opening, close)
        lower_wick = min(opening, close) - low
        if (
            not all(math.isfinite(value) for value in (
                opening, high, low, close, upper, lower, middle, ma15, atr, quote,
            ))
            or channel_width <= 0 or atr <= 0 or high <= low
        ):
            return "BLOCKED_MACRO_CANDLE_STRUCTURE_INVALID"
        kc_position = (close - lower) / channel_width
        ma15_bias_atr = abs(close - ma15) / atr
        if side == "LONG" and kc_position > 0.95:
            return "BLOCKED_MACRO_CANDLE_STRUCTURE_ROOF_CHASE"
        if side == "SHORT" and kc_position < 0.05:
            return "BLOCKED_MACRO_CANDLE_STRUCTURE_FLOOR_CHASE"
        if ma15_bias_atr > 3.0:
            return "BLOCKED_MACRO_CANDLE_STRUCTURE_MA15_BIAS"
        if side == "LONG" and upper_wick > 1.5 * body and close < high:
            return "BLOCKED_MACRO_CANDLE_STRUCTURE_LONG_WICK_EXHAUSTION"
        if side == "SHORT" and lower_wick > 1.5 * body and close > low:
            return "BLOCKED_MACRO_CANDLE_STRUCTURE_SHORT_WICK_EXHAUSTION"
        return None
    except (KeyError, TypeError, ValueError, OverflowError):
        return "BLOCKED_MACRO_CANDLE_STRUCTURE_INVALID"


def evaluate_lobster_3m1m_entry(
    frame_1m, frame_3m=None, quote=None, *, frame_5m=None,
    quote_timestamp=None, symbol=None, last_entry_5m_bar_ms=0,
):
    """Require a confirmed two-bar 5m EMA7 reversal plus aligned closed 3m/1m KC."""
    try:
        import pandas as pd
        from core.config import (
            LOBSTER_ENTRY_EMA_PERIOD,
            LOBSTER_MAX_1M_KC_EXTENSION_ATR,
            MIN_CHANNEL_WIDTH_PCT,
            MIN_EMA7_SLOPE_PCT,
        )

        attrs = getattr(frame_1m, "attrs", {}) or {}
        if frame_5m is None and isinstance(attrs, dict):
            frame_5m = attrs.get("df_5m")
        if not isinstance(frame_1m, pd.DataFrame) or frame_1m.empty:
            return None, "WARMING_UP_DATA", {"timeframe": "1m", "available_bars": 0}
        closed_1m, warmup_1m = _closed_entry_frame(
            frame_1m, 60_000,
            ("timestamp", "open", "high", "low", "close", "kc_middle",
             "kc_upper", "kc_lower", "atr", "ma15"),
            "1m",
        )
        if closed_1m is None:
            return None, "WARMING_UP_DATA", warmup_1m
        closed_3m_source = _resolve_closed_3m_frame(frame_1m, frame_3m)
        closed_3m, warmup_3m = _closed_entry_frame(
            closed_3m_source, 180_000,
            ("timestamp", "open", "high", "low", "close", "kc_middle"),
            "3m",
        )
        if closed_3m is None:
            return None, "WARMING_UP_DATA", warmup_3m
        closed_5m, warmup_5m = _closed_entry_frame(
            frame_5m, 300_000,
            ("timestamp", "open", "high", "low", "close", "kc_middle",
             "kc_upper", "kc_lower", "atr"),
            "5m",
        )
        if closed_5m is None:
            return None, "WARMING_UP_DATA", warmup_5m
        frame_attrs = getattr(frame_1m, "attrs", {}) or {}
        snapshot_ms = _normalize_timestamp_ms(
            quote_timestamp
            or (frame_attrs.get("snapshot_ms") if isinstance(frame_attrs, dict) else None)
        )
        if snapshot_ms <= 0:
            return None, "BLOCKED_LOBSTER_ENTRY_QUOTE_TIME_INVALID", {}
        for timeframe, closed, interval_ms in (
            ("1m", closed_1m, 60_000),
            ("3m", closed_3m, 180_000),
            ("5m", closed_5m, 300_000),
        ):
            latest_open_ms = _normalize_timestamp_ms(
                closed.iloc[-1].get("timestamp"),
            )
            latest_close_ms = latest_open_ms + interval_ms
            age_ms = snapshot_ms - latest_close_ms
            # Allow 5s clock skew and 15s bar-boundary cache write grace window.
            if latest_open_ms <= 0 or age_ms < -5_000 or age_ms >= interval_ms + 15_000:
                return None, "BLOCKED_LOBSTER_ENTRY_DATA_STALE", {
                    "timeframe": timeframe,
                    "snapshot_ms": snapshot_ms,
                    "latest_open_ms": latest_open_ms,
                    "latest_close_ms": latest_close_ms,
                    "age_ms": age_ms,
                }

        dir_3m, prev_mid_3m, curr_mid_3m, bar_id_3m = _kc_midline_direction(
            closed_3m, expected_interval_ms=180_000,
        )
        dir_1m, prev_mid_1m, curr_mid_1m, bar_id_1m = _kc_midline_direction(
            closed_1m, expected_interval_ms=60_000,
        )
        try:
            closes_5m = pd.to_numeric(closed_5m["close"], errors="coerce")
            ema_values = closes_5m.ewm(
                span=int(LOBSTER_ENTRY_EMA_PERIOD), adjust=False,
            ).mean()
            ema_before_turn = float(ema_values.iloc[-3])
            ema_pre_turn = float(ema_values.iloc[-4])
            ema_turn = float(ema_values.iloc[-2])
            ema_prev = float(ema_values.iloc[-2])
            ema_curr = float(ema_values.iloc[-1])
            close_turn_5m = float(closes_5m.iloc[-2])
            close_5m = float(closes_5m.iloc[-1])
            prior_slope_pct = (
                ema_before_turn - ema_pre_turn
            ) / ema_pre_turn
            turn_slope_pct = (ema_turn - ema_before_turn) / ema_before_turn
            slope_pct = (ema_curr - ema_prev) / ema_prev
            row_1m = closed_1m.iloc[-1]
            row_5m = closed_5m.iloc[-1]
            mid_1m = float(row_1m["kc_middle"])
            mid_5m = float(row_5m["kc_middle"])
            if mid_1m <= 0 or mid_5m <= 0:
                return None, "BLOCKED_LOBSTER_ENTRY_DATA_INVALID", {}
            width_1m = (
                float(row_1m["kc_upper"]) - float(row_1m["kc_lower"])
            ) / mid_1m
            width_5m = (
                float(row_5m["kc_upper"]) - float(row_5m["kc_lower"])
            ) / mid_5m
            atr_1m = float(row_1m["atr"])
            quote_value = float(quote)
        except (KeyError, TypeError, ValueError, OverflowError, IndexError):
            return None, "BLOCKED_LOBSTER_ENTRY_DATA_INVALID", {}
        values = (
            prev_mid_3m, curr_mid_3m, prev_mid_1m, curr_mid_1m,
            ema_pre_turn, ema_before_turn, ema_turn, ema_prev, ema_curr,
            close_turn_5m, close_5m, prior_slope_pct, turn_slope_pct,
            slope_pct, width_1m, width_5m, atr_1m, quote_value,
        )
        if (
            not all(math.isfinite(value) for value in values)
            or any(value <= 0 for value in (
                prev_mid_3m, curr_mid_3m, prev_mid_1m, curr_mid_1m,
                ema_pre_turn, ema_before_turn, ema_turn, ema_prev, ema_curr,
                close_turn_5m, close_5m, width_1m, width_5m, atr_1m, quote_value,
            ))
            or width_1m <= 0 or width_5m <= 0 or atr_1m <= 0
        ):
            return None, "BLOCKED_LOBSTER_ENTRY_DATA_INVALID", {}

        evidence = {
            "entry_track": "5M_EMA7_3M_1M_KC_MIDLINE",
            "dir_5m": "UP" if slope_pct > 0 else "DOWN" if slope_pct < 0 else "FLAT",
            "dir_3m": dir_3m,
            "dir_1m": dir_1m,
            "ema7_5m": ema_curr,
            "prev_ema7_5m": ema_prev,
            "ema7_slope_pct": slope_pct,
            "prior_ema7_slope_pct": prior_slope_pct,
            "turn_ema7_slope_pct": turn_slope_pct,
            "turn_ema7_5m": ema_turn,
            "turn_close_5m": close_turn_5m,
            "turn_bar_id_5m": _normalize_timestamp_ms(
                closed_5m.iloc[-2]["timestamp"],
            ),
            "reversal_confirmation_bars": 2,
            "min_ema7_slope_pct": MIN_EMA7_SLOPE_PCT,
            "close_5m": close_5m,
            "kc_middle_3m": curr_mid_3m,
            "prev_kc_middle_3m": prev_mid_3m,
            "kc_middle": curr_mid_1m,
            "prev_kc_middle_1m": prev_mid_1m,
            "kc_upper": float(row_1m["kc_upper"]),
            "kc_lower": float(row_1m["kc_lower"]),
            "atr": atr_1m,
            "kc_width_1m_pct": width_1m,
            "kc_width_5m_pct": width_5m,
            "min_kc_width_pct": MIN_CHANNEL_WIDTH_PCT,
            "candle_bar_id": bar_id_1m,
            "bar_id_1m": bar_id_1m,
            "bar_id_3m": bar_id_3m,
            "bar_id_5m": _normalize_timestamp_ms(row_5m["timestamp"]),
            "candle_open": float(row_1m["open"]),
            "candle_close": float(row_1m["close"]),
            "candle_color": (
                "GREEN" if float(row_1m["close"]) > float(row_1m["open"])
                else "RED" if float(row_1m["close"]) < float(row_1m["open"])
                else "DOJI"
            ),
            "max_1m_band_extension_atr": LOBSTER_MAX_1M_KC_EXTENSION_ATR,
        }
        active_5m_bar_ms = lobster_entry_bar_open_ms(frame_1m, quote_timestamp)
        if active_5m_bar_ms <= 0:
            return None, "BLOCKED_LOBSTER_ENTRY_QUOTE_TIME_INVALID", evidence
        evidence["entry_5m_bar_open_ms"] = active_5m_bar_ms
        try:
            last_entry_bar = int(last_entry_5m_bar_ms or 0)
        except (TypeError, ValueError, OverflowError):
            last_entry_bar = 0
        if last_entry_bar == active_5m_bar_ms:
            return None, "BLOCKED_LOBSTER_5M_ENTRY_ALREADY_FILLED", evidence

        if width_5m < MIN_CHANNEL_WIDTH_PCT or width_1m < MIN_CHANNEL_WIDTH_PCT:
            return None, "BLOCKED_NARROW_KC_RANGE", evidence

        from core.config import SLIPPAGE_PCT, TAKER_FEE_RATE
        round_trip_cost_pct = 2.0 * (max(0.0, float(TAKER_FEE_RATE)) + max(0.0, float(SLIPPAGE_PCT)))
        try:
            _r5_high = float(closed_1m["high"].iloc[-5:].max())
            _r5_low = float(closed_1m["low"].iloc[-5:].min())
            _recent_5_range = max(0.0, _r5_high - _r5_low) if (math.isfinite(_r5_high) and math.isfinite(_r5_low)) else 0.0
        except (KeyError, TypeError, ValueError, IndexError):
            _recent_5_range = 0.0
        effective_vol_move = max(atr_1m, _recent_5_range * 0.35)
        expected_move_pct = (effective_vol_move / quote_value) if quote_value > 0 else 0.0
        if round_trip_cost_pct > 0 and expected_move_pct < 2.5 * round_trip_cost_pct:
            return None, "BLOCKED_LOW_EXPECTED_VOLATILITY_COST_COVERAGE", {
                **evidence,
                "expected_move_pct": expected_move_pct,
                "min_cost_covered_move_pct": 2.5 * round_trip_cost_pct,
                "effective_vol_move": effective_vol_move,
            }

        from core.services.entry_firewall import check_entry_rate_limit, check_loss_cooldown_reason
        _rl_ok, _rl_code, _rl_det = check_entry_rate_limit(symbol or "龙虾/USDT")
        if not _rl_ok:
            return None, _rl_code, {**evidence, **_rl_det}
        _cl_active, _cl_rem, _cl_reason = check_loss_cooldown_reason(symbol or "龙虾/USDT")
        if _cl_active:
            return None, _cl_reason, {
                **evidence,
                "cooldown_remaining_sec": _cl_rem,
            }

        # 5M EMA 中軌唯一方向紅綠燈：1M 收盤在 5M EMA 同側且斜率順向或走平（非明顯逆向）
        adaptive_min_slope = 0.0
        long_macro = float(row_1m["close"]) > ema_curr and slope_pct >= 0.0
        short_macro = float(row_1m["close"]) < ema_curr and slope_pct <= 0.0
        early_long_macro = (
            close_5m > ema_curr
            and slope_pct >= -LOBSTER_EARLY_START_MAX_SLOPE_TOL
            and dir_3m == "UP" and dir_1m == "UP"
            and float(row_1m["close"]) > float(row_1m["open"])
        )
        early_short_macro = (
            close_5m < ema_curr
            and slope_pct <= LOBSTER_EARLY_START_MAX_SLOPE_TOL
            and dir_3m == "DOWN" and dir_1m == "DOWN"
            and float(row_1m["close"]) < float(row_1m["open"])
        )
        evidence["adaptive_min_ema7_slope_pct"] = adaptive_min_slope
        evidence["early_start_authorized"] = bool(
            (early_long_macro and not long_macro) or (early_short_macro and not short_macro)
        )
        evidence["reversal_confirmed"] = bool(
            long_macro or short_macro or early_long_macro or early_short_macro
        )
        side_hint = (
            "LONG" if (long_macro or early_long_macro)
            else "SHORT" if (short_macro or early_short_macro)
            else None
        )

        # 雙通道早進場（通道 B：突破大週期棕色線 1~2 根內接力開倉，豁免 1M 外軌超買/天花板夾殺，多空對稱）
        from core.services.entry_firewall import evaluate_symmetric_dual_channel_early_entry
        _ch_b_relay_ok = False
        _ch_b_relay_meta = {}
        _f15_raw = (getattr(frame_1m, "attrs", {}) or {}).get("frame_15m") if frame_1m is not None else None
        _closed_15m_arg = _f15_raw.iloc[:-1] if (_f15_raw is not None and len(_f15_raw) >= 3) else None
        _probe_sides = [side_hint] if side_hint in {"LONG", "SHORT"} else ["LONG", "SHORT"]
        for _ps in _probe_sides:
            _dc_ok, _dc_code, _dc_msg, _dc_meta = evaluate_symmetric_dual_channel_early_entry(
                _ps, closed_1m, closed_5m, quote_value, closed_15m=_closed_15m_arg, symbol=symbol or "龙虾/USDT",
            )
            if not _dc_ok and _dc_code in {"BLOCK_LONG_EMA5_FLAT", "BLOCK_SHORT_EMA5_FLAT", "BLOCK_CHANNEL_B_AT_EXTREME_BAND"} and _ps == side_hint:
                return None, _dc_code, {**evidence, **_dc_meta}
            if _dc_ok and _dc_meta.get("channel") == "B":
                _ch_b_relay_ok = True
                _ch_b_relay_meta = _dc_meta
                side_hint = _ps
                evidence["dual_channel_code"] = _dc_code
                evidence["dual_channel_relay"] = True
                evidence["counter_15m_trend"] = bool(_dc_meta.get("counter_15m_trend", False))
                evidence["stagnant_bar_limit"] = int(_dc_meta.get("stagnant_bar_limit", 8))
                if _dc_meta.get("cooldown_early_unlocked"):
                    _cl_active = False
                    evidence["cooldown_early_unlocked"] = True
                break

        if _cl_active:
            return None, _cl_reason, {
                **evidence,
                "cooldown_remaining_sec": _cl_rem,
            }

        # 多空嚴格對稱 EMA5 位置硬性確認（收盤價 ＋ 即時報價微緩衝 tick_tol，通道 A / B 皆須滿足）
        if side_hint in {"LONG", "SHORT"}:
            _ema5_val = None
            try:
                if "ema5" in closed_1m.columns:
                    _raw_e5 = closed_1m["ema5"].iloc[-1]
                    if _raw_e5 is not None:
                        _ema5_val = float(_raw_e5)
                else:
                    _ema5_val = float(closed_1m["close"].astype(float).ewm(span=5, adjust=False).mean().iloc[-1])
            except (TypeError, ValueError, KeyError, IndexError):
                _ema5_val = None
            if _ema5_val is not None and math.isfinite(_ema5_val) and _ema5_val > 0.0:
                _tick_tol = max(0.10 * atr_1m, 0.0005 * _ema5_val)
                _c1_val = float(row_1m["close"])
                _ib_long = bool(_ch_b_relay_meta.get("intrabar_break")) and side_hint == "LONG"
                _ib_short = bool(_ch_b_relay_meta.get("intrabar_break")) and side_hint == "SHORT"
                if side_hint == "LONG":
                    if not ((_c1_val > _ema5_val or _ib_long) and quote_value >= (_ema5_val - _tick_tol)):
                        return None, "BLOCK_LONG_PRICE_BELOW_EMA5", {
                            **evidence, "close_1m": _c1_val, "ema5_1m": _ema5_val, "tick_tol": _tick_tol,
                        }
                    if not (_c1_val > float(row_1m["kc_middle"]) and _ema5_val > float(row_1m["kc_middle"])):
                        return None, "BLOCK_LONG_BELOW_1M_KC_MID", evidence
                    if not (_c1_val > float(row_1m["open"])):
                        return None, "BLOCK_LONG_BEARISH_CANDLE", evidence
                if side_hint == "SHORT":
                    if not ((_c1_val < _ema5_val or _ib_short) and quote_value <= (_ema5_val + _tick_tol)):
                        return None, "BLOCK_SHORT_PRICE_ABOVE_EMA5", {
                            **evidence, "close_1m": _c1_val, "ema5_1m": _ema5_val, "tick_tol": _tick_tol,
                        }
                    if not (_c1_val < float(row_1m["kc_middle"]) and _ema5_val < float(row_1m["kc_middle"])):
                        return None, "BLOCK_SHORT_ABOVE_1M_KC_MID", evidence
                    if not (_c1_val < float(row_1m["open"])):
                        return None, "BLOCK_SHORT_BULLISH_CANDLE", evidence

        if not _ch_b_relay_ok:
            if side_hint == "LONG" and quote_value > (
                float(row_1m["kc_upper"])
                + max(1.5, LOBSTER_MAX_1M_KC_EXTENSION_ATR) * atr_1m
            ):
                return None, "BLOCKED_OVEREXTENDED_FROM_1M_MID", evidence
            if side_hint == "SHORT" and quote_value < (
                float(row_1m["kc_lower"])
                - max(1.5, LOBSTER_MAX_1M_KC_EXTENSION_ATR) * atr_1m
            ):
                return None, "BLOCKED_OVEREXTENDED_FROM_1M_MID", evidence
        if side_hint is None:
            if long_macro or short_macro:
                return None, "WAIT_5M_EMA7_REVERSAL_CONFIRMATION", evidence
            return None, "WAIT_5M_EMA7_TREND_OR_SLOPE", evidence

        # 短線動能領先觸發（多空對稱）：1M KC 明確同向且 3M KC 不逆向（通道 B 接力允許 1M 剛轉平）
        if side_hint == "LONG":
            if (not _ch_b_relay_ok) and (dir_1m != "UP" or dir_3m == "DOWN"):
                return None, "WAIT_3M_1M_KC_MIDLINE_ALIGNMENT", evidence
            side = "LONG"
        else:
            if (not _ch_b_relay_ok) and (dir_1m != "DOWN" or dir_3m == "UP"):
                return None, "WAIT_3M_1M_KC_MIDLINE_ALIGNMENT", evidence
            side = "SHORT"

        # 第一道前置數值防火牆（排在 Qwen-VL 與資金計算之前）：EMA5 位於 KC 正中央 ±5% 禁開（暫緩不冷卻）
        if not _ch_b_relay_ok:
            from core.services.entry_firewall import evaluate_ema5_kc_center_firewall
            _ec_ok, _ec_code, _ec_det = evaluate_ema5_kc_center_firewall(side, closed_1m, closed_3m)
            evidence.update(_ec_det)
            if not _ec_ok:
                return None, _ec_code, evidence

        # 妖幣通道開口噴發或通道 B 突破棕色線接力時，豁免地板追空 / 天花板追多誤殺
        _prev_row_1m = closed_1m.iloc[-2]
        _kc_w_curr = float(row_1m["kc_upper"]) - float(row_1m["kc_lower"])
        _kc_w_prev = float(_prev_row_1m["kc_upper"]) - float(_prev_row_1m["kc_lower"])
        _meme_expanding = _kc_w_curr > _kc_w_prev
        structure_problem = None if (_meme_expanding or _ch_b_relay_ok) else _lobster_structure_problem(
            side, row_1m, quote_value, atr_1m,
        )
        if structure_problem:
            return None, structure_problem, evidence

        bar_id_5m = int(evidence["bar_id_5m"])
        evidence.update({
            "side": side,
            "trend_id": f"LOBSTER_MTF_{side}_{bar_id_5m}_{bar_id_3m}_{bar_id_1m}",
            "signal_id": (
                f"LOBSTER:MTF:{bar_id_5m}:{active_5m_bar_ms}:"
                f"{bar_id_3m}:{bar_id_1m}:{side}"
            ),
        })
        return side, f"LOBSTER_TRACK_5M_EMA7_{side}", evidence
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, IndexError):
        return None, "BLOCKED_LOBSTER_ENTRY_DATA_INVALID", {}


def evaluate_lobster_5m_dual_track_entry(
    frame_1m, frame_3m=None, frame_15m=None, quote=None, *,
    frame_5m=None, quote_timestamp=None, reentry_count=0, current_trend_id="",
):
    """Compatibility wrapper for callers using the former dual-track signature."""
    if frame_5m is None:
        attrs = getattr(frame_1m, "attrs", {}) or {}
        frame_5m = attrs.get("df_5m") if isinstance(attrs, dict) else None
    if frame_3m is not None:
        interval = getattr(frame_3m, "attrs", {}).get("timeframe_ms")
        if interval is not None and float(interval) == 300_000.0:
            frame_5m = frame_3m
            frame_3m = None
    return evaluate_lobster_3m1m_entry(
        frame_1m, frame_3m, quote, frame_5m=frame_5m,
        quote_timestamp=quote_timestamp,
    )


def evaluate_lobster_5m_trend_entry(
    frame_5m, frame_15m=None, quote=None, *, quote_timestamp=None,
):
    """Fail closed for callers still using the retired 5m-only entry authority."""
    return None, "BLOCKED_LOBSTER_5M_3M_1M_FRAMES_REQUIRED", {}


def lobster_5m_state_entry_authorized(
    signal, side, *, frame_1m=None, frame_3m=None, frame_5m=None, quote=None,
    quote_timestamp=None, last_entry_5m_bar_ms=0, symbol=None,
):
    """Revalidate the complete 5m/3m/1m entry state at account boundaries."""
    if not isinstance(signal, dict) or signal.get("valid") is not True:
        return False
    side_upper = str(side or "").upper()
    if side_upper not in {"LONG", "SHORT"} or signal.get("side") != side_upper:
        return False
    if (
        signal.get("entry_track") != "5M_EMA7_3M_1M_KC_MIDLINE"
        or not signal.get("signal_id")
    ):
        return False
    if frame_1m is None:
        return False
    verified_side, _, verified = evaluate_lobster_3m1m_entry(
        frame_1m, frame_3m, quote, frame_5m=frame_5m,
        quote_timestamp=quote_timestamp,
        last_entry_5m_bar_ms=last_entry_5m_bar_ms,
        symbol=symbol,
    )
    return bool(
        verified_side == side_upper
        and verified.get("signal_id") == signal.get("signal_id")
    )


def lobster_5m_ema7_1m_midline_exit_evidence(
    frame_1m, side: str, position=None, *, frame_3m=None, frame_5m=None,
    frame_15m=None, now_ms=None,
):
    """Compatibility entry point for the closed 1m KC/ATR exit monitor."""
    from core.services.lobster_kc_exit_monitor import evaluate_lobster_kc_exit

    attrs = getattr(frame_1m, "attrs", {}) or {}
    if frame_3m is None and isinstance(attrs, dict):
        frame_3m = attrs.get("df_3m")
    return evaluate_lobster_kc_exit(
        frame_1m, side, position, frame_3m=frame_3m, now_ms=now_ms,
    )


def lobster_dual_midline_exit_evidence(
    frame_1m, side: str, position=None, *, frame_3m=None, frame_5m=None,
    frame_15m=None, now_ms=None,
):
    """Compatibility alias for the closed-HTF exit authority."""
    return lobster_5m_ema7_1m_midline_exit_evidence(
        frame_1m, side, position,
        frame_3m=frame_3m, frame_5m=frame_5m, frame_15m=frame_15m,
        now_ms=now_ms,
    )


def lobster_htf_midline_exit_evidence(
    frame_1m, side: str, position=None, *, frame_5m=None, frame_15m=None,
    frame_3m=None, now_ms=None,
):
    """Compatibility entry point for the completed higher-timeframe exit."""
    return lobster_5m_ema7_1m_midline_exit_evidence(
        frame_1m, side, position,
        frame_3m=frame_3m, frame_5m=frame_5m, frame_15m=frame_15m,
        now_ms=now_ms,
    )


def lobster_outer_turn_exit_evidence(frame_1m, side: str, position=None):
    """Confirm a closed-bar reversal after price reached the holding-side KC rail."""
    try:
        import pandas as pd
        from core.services.candle_data import closed_entry_candles

        side_upper = str(side or "").upper()
        if side_upper not in {"LONG", "SHORT"} or not isinstance(frame_1m, pd.DataFrame):
            return None

        attrs = getattr(frame_1m, "attrs", {}) or {}
        timeframe_ms = attrs.get("timeframe_ms") if isinstance(attrs, dict) else None
        if timeframe_ms is not None and float(timeframe_ms) != 60_000.0:
            return None

        if "is_closed" in frame_1m.columns or (
            isinstance(attrs, dict)
            and (
                attrs.get("is_closed_only") is True
                or attrs.get("trusted_closed") is True
                or attrs.get("data_source") in ("closed_only", "history_db", "rest_closed")
            )
        ):
            closed = closed_entry_candles(frame_1m)
        else:
            # Legacy callers provide a closed-only frame without finality metadata.
            closed = frame_1m
        required = {
            "timestamp", "open", "high", "low", "close", "kc_upper", "kc_lower",
        }
        if len(closed) < 2 or not required.issubset(closed.columns):
            return None

        previous, current = closed.iloc[-2], closed.iloc[-1]
        fields = ("timestamp", "open", "high", "low", "close", "kc_upper", "kc_lower")
        prev_values = {key: float(previous[key]) for key in fields}
        curr_values = {key: float(current[key]) for key in fields}
        if not all(
            math.isfinite(value) and value > 0
            for value in (*prev_values.values(), *curr_values.values())
        ):
            return None
        if (
            prev_values["high"] < max(prev_values["open"], prev_values["close"])
            or prev_values["low"] > min(prev_values["open"], prev_values["close"])
            or curr_values["high"] < max(curr_values["open"], curr_values["close"])
            or curr_values["low"] > min(curr_values["open"], curr_values["close"])
            or prev_values["kc_upper"] <= prev_values["kc_lower"]
            or curr_values["kc_upper"] <= curr_values["kc_lower"]
        ):
            return None

        recent_bars = closed.iloc[-3:]
        if side_upper == "LONG":
            outside = any(
                float(row["high"]) > float(row["kc_upper"])
                for _, row in recent_bars.iterrows()
            )
            prev_body_mid = (prev_values["open"] + prev_values["close"]) / 2.0
            reversed_bar = (
                curr_values["close"] < curr_values["open"]
                and curr_values["close"] < curr_values["kc_upper"]
                and curr_values["close"] < prev_body_mid
            )
            reason = LOBSTER_OUTER_PEAK_EXIT_REASON
        else:
            outside = any(
                float(row["low"]) < float(row["kc_lower"])
                for _, row in recent_bars.iterrows()
            )
            prev_body_mid = (prev_values["open"] + prev_values["close"]) / 2.0
            reversed_bar = (
                curr_values["close"] > curr_values["open"]
                and curr_values["close"] > curr_values["kc_lower"]
                and curr_values["close"] > prev_body_mid
            )
            reason = LOBSTER_OUTER_VALLEY_EXIT_REASON
        if not (outside and reversed_bar):
            return None
        if position is not None:
            position_data = (
                dict(position) if isinstance(position, dict)
                else position.to_dict() if callable(getattr(position, "to_dict", None))
                else vars(position)
            )
            opened_at = 0.0
            for key in (
                "open_timestamp_ms", "open_timestamp", "entry_timestamp",
                "entry_kline_open_time",
            ):
                try:
                    opened_at = float(position_data.get(key) or 0.0)
                except (TypeError, ValueError, OverflowError):
                    opened_at = 0.0
                if math.isfinite(opened_at) and opened_at > 0:
                    break
            if not math.isfinite(opened_at) or opened_at <= 0:
                return None
            if opened_at < 1e11:
                opened_at *= 1000.0
            first_eligible_bar = (
                math.floor(opened_at / 60_000.0) * 60_000.0 + 60_000.0
            )
            if (
                prev_values["timestamp"] < first_eligible_bar
                or curr_values["timestamp"] < first_eligible_bar + 60_000.0
            ):
                return None
        return {
            "side": side_upper,
            "reason": reason,
            "bar_id_previous": int(prev_values["timestamp"]),
            "bar_id": int(curr_values["timestamp"]),
            "previous_high": prev_values["high"],
            "previous_low": prev_values["low"],
            "previous_close": prev_values["close"],
            "current_open": curr_values["open"],
            "current_close": curr_values["close"],
            "kc_upper_previous": prev_values["kc_upper"],
            "kc_lower_previous": prev_values["kc_lower"],
        }
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, IndexError):
        return None


def lobster_outer_turn_net_profit_evidence(
    position, side: str, current_price,
) -> dict[str, float] | None:
    """Require the existing fee/slippage-adjusted minimum before outer-rail exits."""
    try:
        from core.config import (
            CLOSE_ON_PROFIT_MIN_PNL_TO_FEE_RATIO,
            ONLY_CLOSE_ON_PROFIT_MIN_NET_USDT,
            SLIPPAGE_PCT,
            TAKER_FEE_RATE,
        )

        data = (
            dict(position) if isinstance(position, dict)
            else position.to_dict() if callable(getattr(position, "to_dict", None))
            else vars(position)
        )
        entry = float(data.get("entry_price") or 0.0)
        quantity = float(
            data.get("qty") or data.get("quantity") or data.get("amount") or 0.0
        )
        quote = float(current_price)
        side_upper = str(side or "").upper()
        fee_rate = float(TAKER_FEE_RATE)
        slippage = float(data.get("slippage_pct", SLIPPAGE_PCT))
        min_net = max(0.0, float(ONLY_CLOSE_ON_PROFIT_MIN_NET_USDT))
        fee_multiple = max(0.0, float(CLOSE_ON_PROFIT_MIN_PNL_TO_FEE_RATIO))
        values = (entry, quantity, quote, fee_rate, slippage, min_net, fee_multiple)
        if (
            side_upper not in {"LONG", "SHORT"}
            or not all(math.isfinite(value) for value in values)
            or entry <= 0 or quantity <= 0 or quote <= 0
            or fee_rate < 0 or not 0 <= slippage < 1
        ):
            return None
        exit_price = quote * (
            1.0 - slippage if side_upper == "LONG" else 1.0 + slippage
        )
        raw_pnl = (
            (exit_price - entry) * quantity if side_upper == "LONG"
            else (entry - exit_price) * quantity
        )
        fees = (entry + exit_price) * quantity * fee_rate
        net_pnl = raw_pnl - fees
        KC_PEAK_MIN_NET_ROE = 0.03
        leverage = float(data.get("leverage") or 5.0)
        initial_margin = (entry * quantity) / max(leverage, 1.0)
        net_roe = (net_pnl / initial_margin) if initial_margin > 0 else 0.0
        if (
            not math.isfinite(net_pnl)
            or net_pnl <= 0
            or net_pnl < min_net
            or raw_pnl < fees * fee_multiple
            or not math.isfinite(net_roe)
            or net_roe < KC_PEAK_MIN_NET_ROE
        ):
            return None
        return {
            "estimated_exit_price": exit_price,
            "estimated_raw_pnl": raw_pnl,
            "estimated_fees": fees,
            "estimated_net_pnl": net_pnl,
            "minimum_net_pnl": min_net,
            "minimum_fee_multiple": fee_multiple,
        }
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return None


def lobster_consecutive_2bar_midline_break_evidence(frame_1m, frame_5m, side: str, position=None):
    """Disabled under the 1m KC midline-only exit policy."""
    return None


def lobster_close_authority_problem(
    symbol: str, side: str, reason: str, frame_1m, frame_5m=None,
    position=None, current_price=None, frame_15m=None, frame_3m=None,
    metadata=None,
) -> str | None:
    """Enforce the dual-layer exit while preserving verified profit and safety exits."""
    if not lobster_5m_policy_enabled(symbol):
        return None
    reason_upper = str(reason or "").upper()
    if "MANUAL" in reason_upper or "手動" in str(reason or ""):
        return None
    if reason_upper in LOBSTER_SAFETY_EXIT_REASONS:
        from core.services.exits.hard_stop_service import hard_stop_reason
        position_data = (
            dict(position) if isinstance(position, dict)
            else position.to_dict() if callable(getattr(position, "to_dict", None))
            else vars(position) if position is not None else {}
        )
        position_data.setdefault("symbol", symbol)
        return None if hard_stop_reason(
            position_data, current_price, metadata=metadata,
        ) is not None else "BLOCKED_LOBSTER_HARD_STOP_NOT_REACHED"
    if (
        "CIRCUIT_BREAKER" in reason_upper
        or reason_upper.startswith("EMERGENCY_")
        or reason_upper.startswith("EARLY_ENTRY_SL_")
        or reason_upper == "EARLY_BREAKOUT_FAKEOUT_EXIT"
    ):
        return None

    if reason_upper == "EXIT_BY_NET_ROE_PROFIT_LOCK":
        from core.config import ENABLE_PROFIT_LOCK
        if not ENABLE_PROFIT_LOCK:
            return "BLOCKED_LOBSTER_PROFIT_LOCK_DISABLED"
        try:
            data = (
                dict(position) if isinstance(position, dict)
                else position.to_dict() if callable(getattr(position, "to_dict", None))
                else vars(position) if position is not None else {}
            )
            extra = dict(data.get("extra") or {})
            if isinstance(metadata, dict):
                extra.update(metadata)
            data["extra"] = extra
            from core.services.exits.net_roe_profit_lock import evaluate_net_roe_profit_lock
            should_exit, verified_reason, _ = evaluate_net_roe_profit_lock(
                data, float(current_price), str(side or "").upper(),
            )
            if should_exit and verified_reason == reason_upper:
                return None
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
            pass
        return "BLOCKED_LOBSTER_PROFIT_LOCK_NOT_REACHED"

    if reason_upper.startswith("LADDER_LOCK_TIER_"):
        from core.config import ENABLE_PROFIT_LOCK
        return (
            "BLOCKED_LOBSTER_LEGACY_PROFIT_LOCK"
            if ENABLE_PROFIT_LOCK
            else "BLOCKED_LOBSTER_PROFIT_LOCK_DISABLED"
        )

    from core.services.lobster_kc_exit_monitor import (
        LOBSTER_LIVE_EXIT_STATE_KEY,
        EXIT_REASONS,
    )
    live_exit_reasons = {
        EXIT_REASONS["INTRABAR_SPIKE"],
        EXIT_REASONS["PEAK_RETRACE"],
    }
    if reason_upper in live_exit_reasons:
        position_data = (
            dict(position) if isinstance(position, dict)
            else position.to_dict() if callable(getattr(position, "to_dict", None))
            else vars(position) if position is not None else {}
        )
        position_extra = dict(position_data.get("extra") or {})
        if isinstance(metadata, dict):
            position_extra.update(metadata)
        state = position_extra.get(LOBSTER_LIVE_EXIT_STATE_KEY)
        try:
            live_entry_price = float(state.get("entry_price") or 0.0)
            held_entry_price = float(position_data.get("entry_price") or 0.0)
        except (AttributeError, TypeError, ValueError, OverflowError):
            live_entry_price = held_entry_price = 0.0
        if (
            isinstance(state, dict)
            and state.get("pending_reason") == reason_upper
            and state.get("side") == str(side or "").upper()
            and math.isclose(
                live_entry_price,
                held_entry_price,
                rel_tol=1e-12,
                abs_tol=0.0,
            )
            and live_entry_price > 0
        ):
            return None
        return "BLOCKED_LOBSTER_INTRABAR_EXIT_UNCONFIRMED"

    if reason_upper not in LOBSTER_TREND_EXIT_REASONS:
        from core.services.exits.authorized_position_exit import (
            htf_cycle_exit_block_reason,
        )
        htf_block = htf_cycle_exit_block_reason(
            position, frame_1m, frame_5m=frame_5m, frame_15m=frame_15m,
        )
        if htf_block is not None:
            return htf_block
        return "BLOCKED_LOBSTER_CLOSE_REQUIRES_CLOSED_HTF_STRUCTURE"
    position_data = (
        dict(position) if isinstance(position, dict)
        else position.to_dict() if callable(getattr(position, "to_dict", None))
        else vars(position) if position is not None else {}
    )
    position_extra = dict(position_data.get("extra") or {})
    if isinstance(metadata, dict):
        position_extra.update(metadata)
    position_data["extra"] = position_extra
    ev = lobster_5m_ema7_1m_midline_exit_evidence(
        frame_1m, side, position=position_data,
        frame_3m=frame_3m, frame_5m=frame_5m, frame_15m=frame_15m, now_ms=(
            (getattr(frame_1m, "attrs", {}) or {}).get("snapshot_ms")
            if frame_1m is not None else None
        ),
    )
    return None if ev is not None and ev.get("reason") == reason_upper else "BLOCKED_LOBSTER_1M_KC_EXIT_UNCONFIRMED"


def lobster_midline_exit_reason(symbol: str, reason: str) -> bool:
    normalized = str(reason or "").strip().upper()
    from core.config import ENABLE_PROFIT_LOCK
    return bool(
        lobster_5m_policy_enabled(symbol)
        and (
            normalized in LOBSTER_TREND_EXIT_REASONS
            or (ENABLE_PROFIT_LOCK and normalized == "EXIT_BY_NET_ROE_PROFIT_LOCK")
        )
    )


def evaluate_lobster_independent_exit_risk(
    position, frame_1m, frame_5m, executable_price,
):
    """Disabled: no ATR/wick/band/large-candle early exit is allowed for LOBSTER."""
    return None, None, {}
