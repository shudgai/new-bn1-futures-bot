"""Service and symbol scope for the Lobster 3m+1m KC midline policy (port 8006)."""

import logging
import math
import os
import time

logger = logging.getLogger(__name__)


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
LOBSTER_MIDLINE_CONFIRM_BARS = 2
LOBSTER_PYRAMID_MAX_LAYERS = 3
LOBSTER_PYRAMID_MIN_STEP_ATR = 0.5
LOBSTER_PYRAMID_MIN_BARS_APART = 2

LOBSTER_LADDER_ACTIVATION_NET_ROE_PCT = max(1.0, min(100.0, float(os.getenv("LOBSTER_LADDER_ACTIVATION_NET_ROE_PCT", "12.0"))))
LOBSTER_LADDER_STEP_NET_ROE_PCT = max(0.5, min(50.0, float(os.getenv("LOBSTER_LADDER_STEP_NET_ROE_PCT", "3.0"))))
LOBSTER_LADDER_DRAWBACK_NET_ROE_PCT = max(0.5, min(50.0, float(os.getenv("LOBSTER_LADDER_DRAWBACK_NET_ROE_PCT", "5.0"))))
LOBSTER_LADDER_EXIT_REASON = "EXIT_BY_LOBSTER_LADDER_PROFIT_LOCK"
# 高檔反轉空（Layer A）：5M EMA7 單棒斜率增量上限（× 1M ATR14）
LOBSTER_EARLY_SHORT_SLOPE_INCR_ATR = 0.15
# 高檔反轉空（Layer A）：回顧最近 N 根已收線 1M 是否觸及上軌
LOBSTER_EARLY_SHORT_UPPER_LOOKBACK = 6
# 防追空底線：最新價距 1M KC 下軌 <= N × 1M ATR14 禁追空
LOBSTER_CHASE_SHORT_LOWER_ATR = 0.35
# 順勢空回踩中軌帶：1M KC 中軌 ± N × 1M ATR14
LOBSTER_SHORT_RETEST_MID_ATR = 0.25
# 高檔反轉空專屬止盈：浮盈門檻（× 1M ATR14）
LOBSTER_EARLY_SHORT_TP_PROFIT_ATR = 1.2
# 高檔反轉空專屬止盈：停檔反彈門檻（× 1M ATR14）
LOBSTER_EARLY_SHORT_TP_RETRACE_ATR = 0.4
# 底部均線壓制禁買多：逃離門檻（close > 5M EMA7 + N × 1M ATR14）
LOBSTER_BOTTOM_LONG_ESCAPE_ATR = 0.1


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


def lobster_quote_timestamp_is_fresh(timestamp, max_age_seconds: float = 5.0) -> bool:
    try:
        observed_at = float(timestamp)
        if observed_at >= 1e11:
            observed_at /= 1000.0
        age = time.time() - observed_at
        return (
            math.isfinite(observed_at)
            and math.isfinite(age)
            and 0 <= age <= max_age_seconds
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
            # Closed-bar data must not be newer than the quote (age_ms < 0 means the
            # last closed bar finishes after the quote arrived: future data, reject).
            # Allow 15s bar-boundary cache write grace on the stale side.
            if latest_open_ms <= 0 or age_ms < 0 or age_ms >= interval_ms + 15_000:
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
        expected_move_pct = (atr_1m / quote_value) if quote_value > 0 else 0.0
        if round_trip_cost_pct > 0 and expected_move_pct < 1.5 * round_trip_cost_pct:
            return None, "BLOCKED_LOW_EXPECTED_VOLATILITY_COST_COVERAGE", {
                **evidence,
                "expected_move_pct": expected_move_pct,
                "min_cost_covered_move_pct": 1.5 * round_trip_cost_pct,
            }

        long_macro = close_5m > ema_curr and slope_pct >= MIN_EMA7_SLOPE_PCT
        short_macro = close_5m < ema_curr and slope_pct <= -MIN_EMA7_SLOPE_PCT
        adaptive_min_slope = (
            min(MIN_EMA7_SLOPE_PCT, 0.15 * (atr_1m / max(close_5m, 1e-9)))
            if atr_1m > 0 and close_5m > 0 else MIN_EMA7_SLOPE_PCT
        )
        long_macro = close_5m > ema_curr and slope_pct >= adaptive_min_slope
        short_macro = close_5m < ema_curr and slope_pct <= -adaptive_min_slope
        early_long_macro = (
            close_5m > ema_curr
            and slope_pct >= -LOBSTER_EARLY_START_MAX_SLOPE_TOL
            and dir_3m == "UP" and dir_1m == "UP"
            and float(row_1m["close"]) > float(row_1m["open"])
        )
        # 已全面移除舊「觸及上軌/上影線逆勢摸頂放空」與 1M MA5/MA15 干擾邏輯
        _ema7_incr_atr = (ema_curr - ema_prev) / atr_1m if atr_1m > 0 else 0.0
        early_short_reversal = False
        evidence["adaptive_min_ema7_slope_pct"] = adaptive_min_slope
        evidence["early_start_authorized"] = bool(
            (early_long_macro and not long_macro) or (early_short_reversal and not short_macro)
        )
        evidence["reversal_confirmed"] = False
        side_hint = (
            "LONG" if long_macro
            else "SHORT" if (short_macro or early_short_reversal)
            else None
        )
        evidence["early_short_reversal"] = bool(early_short_reversal)
        evidence["ema7_incr_atr"] = _ema7_incr_atr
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
        def _try_early_entry_fallback(wait_reason: str):
            early_side, early_reason, early_ev = evaluate_lobster_early_entry(
                closed_1m,
                closed_3m,
                quote_value,
                frame_5m=closed_5m,
                symbol=symbol,
            )
            if early_side in {"LONG", "SHORT"}:
                logger.info(
                    "⚡ [%s] symbol=%s quote=%.6f size_ratio=%.2f ign_low=%.6f ign_high=%.6f fallback_from=%s",
                    early_reason,
                    symbol or "LOBSTER/USDT",
                    quote_value,
                    float(early_ev.get("size_ratio") or EARLY_ENTRY_SIZE_RATIO),
                    float(early_ev.get("ignition_low") or 0.0),
                    float(early_ev.get("ignition_high") or 0.0),
                    wait_reason,
                )
                merged = dict(evidence)
                merged.update(early_ev)
                merged["side"] = early_side
                merged["entry_track"] = "EARLY_ENTRY_3M_1M"
                merged["fallback_from_wait_reason"] = wait_reason
                return early_side, early_reason, merged
            return None, wait_reason, evidence

        if side_hint is None:
            wait_reason = (
                "WAIT_5M_EMA7_REVERSAL_CONFIRMATION"
                if (long_macro or short_macro)
                else "WAIT_5M_EMA7_TREND_OR_SLOPE"
            )
            return _try_early_entry_fallback(wait_reason)

        # 承認兩種 5M EMA7 多空確認狀態：剛反轉啟動 OR 趨勢延續中（連兩根同向）
        long_reversal_confirmed = (
            (prior_slope_pct <= 0.0 and turn_slope_pct > 0.0 and slope_pct > turn_slope_pct)
            or (turn_slope_pct > 0.0 and slope_pct > 0.0)
        )
        short_reversal_confirmed = (
            (prior_slope_pct >= 0.0 and turn_slope_pct < 0.0 and slope_pct < turn_slope_pct)
            or (turn_slope_pct < 0.0 and slope_pct < 0.0)
        )
        if side_hint == "LONG" and long_macro and not long_reversal_confirmed:
            return _try_early_entry_fallback("WAIT_5M_EMA7_REVERSAL_CONFIRMATION")
        if side_hint == "SHORT" and short_macro and not short_reversal_confirmed:
            return _try_early_entry_fallback("WAIT_5M_EMA7_REVERSAL_CONFIRMATION")
        evidence["reversal_confirmed"] = True

        # Layer A（高檔反轉空）：直接設 side=SHORT，跳過中軌共振檢查
        # 但仍須通過 overextension + structure VETO
        if early_short_reversal and not short_macro:
            side = "SHORT"
        elif side_hint == "LONG" and dir_3m == "UP" and dir_1m != "UP":
            # 規則 2：若 1M 中軌剛拐頭尚未明顯向上，允許進入統一開多防火牆驗證
            # 「3M KC 中軌明確向上且價格穩站 3M 中軌之上，且 1M 中軌不可持續陡峭下彎」
            side = "LONG"
        else:
            if dir_3m not in {"UP", "DOWN"} or dir_1m != dir_3m:
                return None, "WAIT_3M_1M_KC_MIDLINE_ALIGNMENT", evidence
            side = "LONG" if dir_3m == "UP" else "SHORT"
            if side != side_hint:
                return None, "WAIT_5M_EMA7_AND_KC_DIRECTION_MISMATCH", evidence

        # 廢除 5M EMA 與 1M/3M 中軌高低位置壓制死鎖；僅在 5M EMA 明顯陡峭逆向時攔截
        if side == "LONG" and slope_pct < -0.0005:
            return None, "BLOCKED_LOBSTER_5M_EMA_STEEP_DOWN_LONG", evidence
        if side == "SHORT" and slope_pct > 0.0005:
            return None, "BLOCKED_LOBSTER_5M_EMA_STEEP_UP_SHORT", evidence

            # 最高開多防火牆（規則 2 & 規則 4）：均線多頭開口/防黏合、1M/3M 中軌斜率、
            # 止跌陽線+50%實體、防爆拉針/上影線<=1.5x、上軌空間>2.5x雙邊手續費
            from core.services.entry_firewall import evaluate_lobster_long_market_rules
            long_fw_ok, long_fw_reason, long_fw_details = evaluate_lobster_long_market_rules(
                closed_1m, quote_value, frame_3m=closed_3m,
            )
            if not long_fw_ok:
                return None, str(long_fw_reason), {**evidence, **long_fw_details}
            evidence.update(long_fw_details)

        structure_problem = _lobster_structure_problem(
            side, row_1m, quote_value, atr_1m,
        )
        if structure_problem:
            return None, structure_problem, evidence

        bar_id_5m = int(evidence["bar_id_5m"])
        evidence.update({
            "side": side,
            "entry_layer": (
                "HIGH_REVERSAL"
                if (early_short_reversal and not short_macro and side == "SHORT")
                else "TREND"
            ),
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


def evaluate_lobster_trend_ladder_lock(position, side: str, current_price) -> tuple[str | None, dict]:
    """Symmetric trend-hold ladder profit lock: 12% activate, +3% step, 5% drawback."""
    try:
        from core.config import SLIPPAGE_PCT, TAKER_FEE_RATE

        data = (
            dict(position) if isinstance(position, dict)
            else position.to_dict() if callable(getattr(position, "to_dict", None))
            else vars(position) if position is not None else {}
        )
        side_u = str(side or data.get("side") or "").upper()
        entry = float(data.get("entry_price") or 0.0)
        qty = float(data.get("qty") or data.get("quantity") or data.get("amount") or 0.0)
        leverage = float(data.get("leverage") or 5.0)
        quote = float(current_price or 0.0)
        if side_u not in {"LONG", "SHORT"} or not all(math.isfinite(v) and v > 0 for v in (entry, qty, leverage, quote)):
            return None, {}

        slippage = max(0.0, float(data.get("slippage_pct", SLIPPAGE_PCT)))
        fee_rate = max(0.0, float(TAKER_FEE_RATE))
        exit_px = quote * (1.0 - slippage if side_u == "LONG" else 1.0 + slippage)
        raw_pnl = (exit_px - entry) * qty if side_u == "LONG" else (entry - exit_px) * qty
        fees = (entry + exit_px) * qty * fee_rate
        margin = float(data.get("margin") or (entry * qty / max(leverage, 1.0)))
        if not math.isfinite(margin) or margin <= 0:
            return None, {}
        net_roe_pct = ((raw_pnl - fees) / margin) * 100.0
        if not math.isfinite(net_roe_pct):
            return None, {}

        extra = data.get("extra") if isinstance(data.get("extra"), dict) else {}
        prev_state = extra.get("net_roi_profit_lock_state") if isinstance(extra.get("net_roi_profit_lock_state"), dict) else {}
        active = bool(prev_state.get("profit_lock_active", False))
        peak = float(prev_state.get("peak_net_roe") or 0.0)
        if not math.isfinite(peak):
            peak = 0.0

        if net_roe_pct >= LOBSTER_LADDER_ACTIVATION_NET_ROE_PCT:
            active = True
            if peak < LOBSTER_LADDER_ACTIVATION_NET_ROE_PCT:
                peak = net_roe_pct
            elif net_roe_pct >= peak + LOBSTER_LADDER_STEP_NET_ROE_PCT:
                peak = net_roe_pct
            elif net_roe_pct > peak:
                peak = net_roe_pct

        floor = (peak - LOBSTER_LADDER_DRAWBACK_NET_ROE_PCT) if active else 0.0
        tier = (
            1 + int(max(0.0, peak - LOBSTER_LADDER_ACTIVATION_NET_ROE_PCT) // LOBSTER_LADDER_STEP_NET_ROE_PCT)
            if active else 0
        )
        state = {
            "profit_lock_active": active,
            "peak_net_roe": round(peak, 4),
            "locked_roi_floor": round(floor, 4),
            "current_net_roe": round(net_roe_pct, 4),
            "tier": tier,
        }
        if isinstance(extra, dict):
            extra["net_roi_profit_lock_state"] = state
        if active and net_roe_pct <= floor:
            return LOBSTER_LADDER_EXIT_REASON, state
        return None, state
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return None, {}


def evaluate_lobster_independent_exit_risk(
    position, frame_1m, frame_5m, executable_price,
):
    """Evaluate EARLY_ENTRY strict stop loss and symmetric trend ladder profit lock."""
    early_reason, early_details = evaluate_lobster_early_entry_exit_risk(
        position, frame_1m, float(executable_price or 0.0),
    )
    if early_reason:
        return early_reason, None, early_details
    data = (
        dict(position) if isinstance(position, dict)
        else position.to_dict() if callable(getattr(position, "to_dict", None))
        else vars(position) if position is not None else {}
    )
    ladder_reason, ladder_state = evaluate_lobster_trend_ladder_lock(
        position, str(data.get("side") or ""), executable_price,
    )
    if ladder_reason:
        return ladder_reason, None, {"state": {"net_roi_profit_lock_state": ladder_state}}
    if ladder_state:
        return None, None, {"state": {"net_roi_profit_lock_state": ladder_state}}
    return None, None, {}


def evaluate_lobster_symmetric_pyramid_add(
    side: str,
    quote: float,
    atr: float,
    *,
    current_layers: int,
    last_entry_price: float,
    last_entry_bar_ms: int,
    current_bar_ms: int,
    dir_3m: str,
    dir_1m: str,
) -> tuple[bool, str]:
    """Symmetric Long/Short pyramid continuation guard (max layers, bar gap, ATR step)."""
    side_upper = str(side or "").upper()
    if side_upper not in {"LONG", "SHORT"}:
        return False, "BLOCKED_PYRAMID_INVALID_SIDE"
    if current_layers >= LOBSTER_PYRAMID_MAX_LAYERS:
        return False, "BLOCKED_PYRAMID_MAX_LAYERS_REACHED"
    if last_entry_bar_ms > 0 and current_bar_ms < last_entry_bar_ms + LOBSTER_PYRAMID_MIN_BARS_APART * 60_000:
        return False, "BLOCKED_PYRAMID_MIN_BAR_GAP"
    if not (math.isfinite(quote) and quote > 0 and math.isfinite(atr) and atr > 0 and math.isfinite(last_entry_price) and last_entry_price > 0):
        return False, "BLOCKED_PYRAMID_INVALID_PRICE_OR_ATR"
    expected_dir = "UP" if side_upper == "LONG" else "DOWN"
    if dir_3m != expected_dir or dir_1m != expected_dir:
        return False, "BLOCKED_PYRAMID_MIDLINE_NOT_ALIGNED"
    step = LOBSTER_PYRAMID_MIN_STEP_ATR * atr
    if side_upper == "LONG" and quote < last_entry_price + step:
        return False, "BLOCKED_PYRAMID_INSUFFICIENT_LONG_STEP"
    if side_upper == "SHORT" and quote > last_entry_price - step:
        return False, "BLOCKED_PYRAMID_INSUFFICIENT_SHORT_STEP"
    return True, f"PERMIT_SYMMETRIC_PYRAMID_{side_upper}"


# ---------------------------------------------------------------------------
# EARLY_ENTRY (trial size + strict stop loss + TREND_HOLD upgrade)
# ---------------------------------------------------------------------------
EARLY_ENTRY_SIZE_RATIO = 0.5
EARLY_ENTRY_TIME_STOP_BARS = 4
EARLY_ENTRY_MIN_PROFIT_PCT = 0.002
EARLY_ENTRY_SLIPPAGE_BUF_PCT = 0.0005
EARLY_ENTRY_MIN_BODY_RATIO = 0.50


def _closed_bars(frame) -> list[dict]:
    """Normalize DataFrame or list of bar dicts into closed bar dicts."""
    if frame is None:
        return []
    if isinstance(frame, list):
        return [b for b in frame if isinstance(b, dict) and b.get("is_closed", True)]
    if hasattr(frame, "to_dict"):
        records = frame.to_dict("records")
        return [b for b in records if b.get("is_closed", True)]
    return []


def _bar_body_ratio(bar: dict) -> float:
    high = float(bar.get("high") or 0.0)
    low = float(bar.get("low") or 0.0)
    open_p = float(bar.get("open") or 0.0)
    close_p = float(bar.get("close") or 0.0)
    span = high - low
    if span <= 0:
        return 0.0
    return abs(close_p - open_p) / span


def evaluate_lobster_early_entry(
    frame_1m,
    frame_3m,
    quote: float,
    *,
    frame_5m=None,
    current_side: str | None = None,
    symbol: str | None = None,
) -> tuple[str | None, str, dict]:
    """Evaluate symmetric LONG/SHORT EARLY_ENTRY when 5M EMA7 has not confirmed."""
    if current_side in {"LONG", "SHORT"}:
        return None, "EARLY_ENTRY_SKIPPED_SAME_OR_ACTIVE_POSITION", {}
    bars_1m = _closed_bars(frame_1m)
    bars_3m = _closed_bars(frame_3m)
    if len(bars_1m) < 6 or len(bars_3m) < 4:
        return None, "EARLY_ENTRY_INSUFFICIENT_BARS", {}

    last_1m = bars_1m[-1]
    prev_1m = bars_1m[-2]
    b1_close = float(last_1m["close"])
    b1_open = float(last_1m["open"])
    b1_high = float(last_1m["high"])
    b1_low = float(last_1m["low"])
    body_ratio = _bar_body_ratio(last_1m)

    # Short MA (EMA5) on closed 1m closes
    closes_1m = [float(b["close"]) for b in bars_1m[-10:]]
    ema_short = sum(closes_1m[-5:]) / 5.0

    # 3M structure & consecutive closes / swing break
    c3_1, c3_2, c3_3 = float(bars_3m[-3]["close"]), float(bars_3m[-2]["close"]), float(bars_3m[-1]["close"])
    h3_prev = max(float(b["high"]) for b in bars_3m[-4:-1])
    l3_prev = min(float(b["low"]) for b in bars_3m[-4:-1])
    mid_3m_prev = float(bars_3m[-2].get("kc_middle") or c3_2)
    mid_3m_curr = float(bars_3m[-1].get("kc_middle") or c3_3)

    # Non-extreme squeeze check
    kc_u = float(last_1m.get("kc_upper") or 0.0)
    kc_l = float(last_1m.get("kc_lower") or 0.0)
    atr_1m = float(last_1m.get("atr") or 0.0)
    if atr_1m <= 0:
        atr_1m = max(sum(float(b["high"]) - float(b["low"]) for b in bars_1m[-6:]) / 6.0, 1e-9)
    if kc_u > 0 and kc_l > 0 and b1_close > 0:
        if (kc_u - kc_l) / b1_close < 0.002:
            return None, "EARLY_ENTRY_BLOCKED_EXTREME_SQUEEZE", {}

    # LONG candidate (嚴格經過開多防火牆規則 2 & 4，禁止下跌半山腰接刀或黏合刷單)
    long_3m_ok = mid_3m_curr > mid_3m_prev
    long_3m_trig = (c3_3 > c3_2 > c3_1) or (c3_3 > h3_prev)
    long_1m_trig = (b1_close > b1_open) and (body_ratio > EARLY_ENTRY_MIN_BODY_RATIO) and (b1_close > ema_short)
    if long_3m_ok and (long_3m_trig or long_1m_trig):
        from core.services.entry_firewall import evaluate_lobster_long_market_rules
        long_fw_ok, long_fw_reason, long_fw_details = evaluate_lobster_long_market_rules(
            frame_1m, quote, frame_3m=frame_3m,
        )
        if not long_fw_ok:
            return None, str(long_fw_reason), long_fw_details
        if _lobster_structure_problem("LONG", last_1m, quote, atr_1m) is None:
            return (
                "LONG",
                "EARLY_ENTRY_LONG_TRIGGERED",
                {
                    "entry_mode": "EARLY_ENTRY",
                    "size_ratio": EARLY_ENTRY_SIZE_RATIO,
                    "ignition_high": b1_high,
                    "ignition_low": b1_low,
                    "entry_bar_ms": int(last_1m.get("open_time") or last_1m.get("timestamp") or 0),
                    **long_fw_details,
                },
            )
        return None, "EARLY_ENTRY_LONG_VETOED_ROOF_OR_WICK", {}

    # SHORT candidate (100% symmetric)
    short_3m_ok = mid_3m_curr <= mid_3m_prev * 1.0005
    short_3m_trig = (c3_3 < c3_2 < c3_1) or (c3_3 < l3_prev)
    short_1m_trig = (b1_close < b1_open) and (body_ratio > EARLY_ENTRY_MIN_BODY_RATIO) and (b1_close < ema_short)
    if short_3m_ok and (short_3m_trig or short_1m_trig):
        if _lobster_structure_problem("SHORT", last_1m, quote, atr_1m) is None:
            return (
                "SHORT",
                "EARLY_ENTRY_SHORT_TRIGGERED",
                {
                    "entry_mode": "EARLY_ENTRY",
                    "size_ratio": EARLY_ENTRY_SIZE_RATIO,
                    "ignition_high": b1_high,
                    "ignition_low": b1_low,
                    "entry_bar_ms": int(last_1m.get("open_time") or last_1m.get("timestamp") or 0),
                },
            )
        return None, "EARLY_ENTRY_SHORT_VETOED_FLOOR_OR_WICK", {}

    return None, "EARLY_ENTRY_NO_SIGNAL", {}


def evaluate_lobster_early_entry_exit_risk(
    position,
    frame_1m,
    executable_price: float,
) -> tuple[str | None, dict]:
    """Strict stop loss for EARLY_ENTRY positions before TREND_HOLD upgrade."""
    data = (
        dict(position) if isinstance(position, dict)
        else position.to_dict() if callable(getattr(position, "to_dict", None))
        else vars(position) if position is not None else {}
    )
    extra = dict(data.get("extra") or {})
    if extra.get("entry_mode") != "EARLY_ENTRY" or extra.get("early_entry_upgraded"):
        return None, {}

    side = str(data.get("side") or "").upper()
    entry_price = float(data.get("entry_price") or 0.0)
    if side not in {"LONG", "SHORT"} or entry_price <= 0 or executable_price <= 0:
        return None, {}

    ign_low = float(extra.get("early_entry_ignition_low") or 0.0)
    ign_high = float(extra.get("early_entry_ignition_high") or 0.0)
    entry_bar_ms = int(extra.get("early_entry_bar_ms") or 0)

    # 1. Structure fail (with slippage buffer)
    if side == "LONG" and ign_low > 0 and executable_price < ign_low * (1.0 - EARLY_ENTRY_SLIPPAGE_BUF_PCT):
        logger.warning(
            "🛑 [EARLY_ENTRY_SL_STRUCTURE_FAIL] side=LONG price=%.6f ign_low=%.6f",
            executable_price, ign_low,
        )
        return "EARLY_ENTRY_SL_STRUCTURE_FAIL", {"ignition_low": ign_low, "price": executable_price}
    if side == "SHORT" and ign_high > 0 and executable_price > ign_high * (1.0 + EARLY_ENTRY_SLIPPAGE_BUF_PCT):
        logger.warning(
            "🛑 [EARLY_ENTRY_SL_STRUCTURE_FAIL] side=SHORT price=%.6f ign_high=%.6f",
            executable_price, ign_high,
        )
        return "EARLY_ENTRY_SL_STRUCTURE_FAIL", {"ignition_high": ign_high, "price": executable_price}

    bars_1m = _closed_bars(frame_1m)
    if len(bars_1m) < 2:
        return None, {}
    last_bar = bars_1m[-1]
    prev_bar = bars_1m[-2]
    last_close = float(last_bar["close"])
    last_open = float(last_bar["open"])
    prev_close = float(prev_bar["close"])
    prev_open = float(prev_bar["open"])

    # 2. Reversal engulf kill
    if side == "LONG":
        engulf = last_close < last_open and last_close <= prev_open and last_open >= prev_close
        broke_prev = last_close < float(prev_bar["low"])
        if engulf or broke_prev:
            logger.warning(
                "🛑 [EARLY_ENTRY_SL_REVERSAL_KILL] side=LONG close=%.6f prev_low=%.6f",
                last_close, float(prev_bar["low"]),
            )
            return "EARLY_ENTRY_SL_REVERSAL_KILL", {"close": last_close, "prev_low": float(prev_bar["low"])}
    else:
        engulf = last_close > last_open and last_close >= prev_open and last_open <= prev_close
        broke_prev = last_close > float(prev_bar["high"])
        if engulf or broke_prev:
            logger.warning(
                "🛑 [EARLY_ENTRY_SL_REVERSAL_KILL] side=SHORT close=%.6f prev_high=%.6f",
                last_close, float(prev_bar["high"]),
            )
            return "EARLY_ENTRY_SL_REVERSAL_KILL", {"close": last_close, "prev_high": float(prev_bar["high"])}

    # 3. Time stop (3-5 1m bars without leaving cost zone)
    if entry_bar_ms > 0:
        bars_elapsed = sum(
            1 for b in bars_1m
            if int(b.get("open_time") or b.get("timestamp") or 0) > entry_bar_ms
        )
        if bars_elapsed >= EARLY_ENTRY_TIME_STOP_BARS:
            profit_pct = (
                (executable_price - entry_price) / entry_price if side == "LONG"
                else (entry_price - executable_price) / entry_price
            )
            ema_short = sum(float(b["close"]) for b in bars_1m[-5:]) / min(len(bars_1m), 5)
            crossed_back = (last_close < ema_short) if side == "LONG" else (last_close > ema_short)
            if profit_pct < EARLY_ENTRY_MIN_PROFIT_PCT or crossed_back:
                logger.warning(
                    "🛑 [EARLY_ENTRY_SL_TIME_EXPIRED] side=%s bars_elapsed=%d profit_pct=%.4f",
                    side, bars_elapsed, profit_pct,
                )
                return "EARLY_ENTRY_SL_TIME_EXPIRED", {
                    "bars_elapsed": bars_elapsed,
                    "profit_pct": profit_pct,
                }
    return None, {}


def evaluate_lobster_early_entry_upgrade(
    position,
    frame_1m,
    frame_5m,
    executable_price: float,
    *,
    quote_timestamp=None,
) -> tuple[bool, str, dict]:
    """Upgrade EARLY_ENTRY to TREND_HOLD when 5M EMA7 confirms direction.

    Re-checks data freshness and extreme roof/floor before authorizing remaining
    size add-on (1 - EARLY_ENTRY_SIZE_RATIO); if already overextended at extreme
    roof/floor, upgrades status to TREND_HOLD only with add_size_ratio=0.0.
    """
    data = (
        dict(position) if isinstance(position, dict)
        else position.to_dict() if callable(getattr(position, "to_dict", None))
        else vars(position) if position is not None else {}
    )
    extra = dict(data.get("extra") or {})
    if extra.get("entry_mode") != "EARLY_ENTRY" or extra.get("early_entry_upgraded"):
        return False, "", {}
    side = str(data.get("side") or "").upper()
    if side not in {"LONG", "SHORT"}:
        return False, "", {}
    bars_5m = _closed_bars(frame_5m)
    bars_1m = _closed_bars(frame_1m)
    if len(bars_5m) < 2 or not bars_1m:
        return False, "", {}
    if quote_timestamp is not None:
        latest_1m_ts = int(bars_1m[-1].get("open_time") or bars_1m[-1].get("timestamp") or 0)
        if latest_1m_ts > 0 and (int(quote_timestamp) - (latest_1m_ts + 60_000)) > 120_000:
            return False, "EARLY_ENTRY_UPGRADE_BLOCKED_STALE_DATA", {}
    ema7_curr = float(bars_5m[-1].get("ema7") or bars_5m[-1].get("close") or 0.0)
    ema7_prev = float(bars_5m[-2].get("ema7") or bars_5m[-2].get("close") or 0.0)
    confirmed = (ema7_curr > ema7_prev) if side == "LONG" else (ema7_curr < ema7_prev)
    if not confirmed:
        return False, "", {}
    atr_1m = float(bars_1m[-1].get("atr") or 0.0)
    if atr_1m <= 0:
        atr_1m = max(sum(float(b["high"]) - float(b["low"]) for b in bars_1m[-6:]) / min(len(bars_1m), 6), 1e-9)
    structure_problem = _lobster_structure_problem(side, frame_1m, executable_price, atr_1m)
    add_size_ratio = 0.0 if structure_problem is not None else (1.0 - EARLY_ENTRY_SIZE_RATIO)
    logger.info(
        "🚀 [EARLY_ENTRY_UPGRADED_TO_TREND_HOLD] side=%s price=%.6f add_size_ratio=%.2f defer_addon_reason=%s",
        side,
        executable_price,
        add_size_ratio,
        structure_problem or "NONE",
    )
    return True, "EARLY_ENTRY_UPGRADED_TO_TREND_HOLD", {
        "entry_mode": "TREND_HOLD",
        "early_entry_upgraded": True,
        "add_size_ratio": add_size_ratio,
        "addon_deferred_reason": structure_problem,
    }
