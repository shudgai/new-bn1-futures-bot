"""Service and symbol scope for the Lobster 3m+1m KC midline policy (port 8006)."""

import math
import os


LOBSTER_TREND_EXIT_REASONS = frozenset({
    "EXIT_BY_LOBSTER_1M_KC_MIDLINE_REVERSAL",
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


def _kc_midline_direction_with_flat_hold(closed_df) -> tuple[str, float, float, int]:
    """Return (direction, prev_mid, curr_mid, curr_bar_id_ms) from closed bars.

    Flat segments (curr == prev) preserve the prior non-flat direction.
    """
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
    direction = "FLAT"
    prev_val = mids[0]
    for raw in mids[1:]:
        val = raw
        if val > prev_val:
            direction = "UP"
        elif val < prev_val:
            direction = "DOWN"
        prev_val = val
    curr_mid = mids[-1]
    prev_mid = mids[-2]
    ts = stamps[-1]
    if ts < 1e11:
        ts *= 1000.0
    return direction, prev_mid, curr_mid, int(ts)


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
        direction, prev_mid, curr_mid, bar_id = _kc_midline_direction_with_flat_hold(closed)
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


def evaluate_lobster_3m1m_entry(
    frame_1m, frame_3m=None, quote=None, *, quote_timestamp=None,
):
    """Evaluate 3m KC midline + 1m KC midline + closed 1m candle color entry."""
    try:
        import pandas as pd
        from core.services.candle_data import closed_entry_candles

        if not isinstance(frame_1m, pd.DataFrame) or frame_1m.empty:
            return None, "BLOCKED_LOBSTER_1M_DATA_UNAVAILABLE", {}
        closed_1m = closed_entry_candles(frame_1m)
        if len(closed_1m) < 2 or not {"open", "close", "kc_middle", "timestamp"}.issubset(closed_1m.columns):
            return None, "BLOCKED_LOBSTER_1M_CLOSED_DATA_UNAVAILABLE", {}

        closed_3m = _resolve_closed_3m_frame(frame_1m, frame_3m)
        if closed_3m is None or len(closed_3m) < 2:
            return None, "BLOCKED_LOBSTER_3M_DATA_UNAVAILABLE", {}

        dir_3m, prev_mid_3m, curr_mid_3m, bar_id_3m = _kc_midline_direction_with_flat_hold(closed_3m)
        dir_1m, prev_mid_1m, curr_mid_1m, bar_id_1m = _kc_midline_direction_with_flat_hold(closed_1m)
        if not (math.isfinite(curr_mid_3m) and math.isfinite(curr_mid_1m) and bar_id_1m > 0):
            return None, "BLOCKED_LOBSTER_KC_MIDLINE_INVALID", {}

        candle = closed_1m.iloc[-1]
        opening = float(candle["open"])
        close = float(candle["close"])
        if not (math.isfinite(opening) and math.isfinite(close) and opening > 0 and close > 0):
            return None, "BLOCKED_LOBSTER_1M_CANDLE_INVALID", {}

        is_green = close > opening
        is_red = close < opening
        side = None
        if dir_3m == "UP" and dir_1m == "UP" and is_green:
            side = "LONG"
        elif dir_3m == "DOWN" and dir_1m == "DOWN" and is_red:
            side = "SHORT"

        evidence = {
            "dir_3m": dir_3m,
            "dir_1m": dir_1m,
            "kc_middle_3m": curr_mid_3m,
            "prev_kc_middle_3m": prev_mid_3m,
            "kc_middle": curr_mid_1m,
            "prev_kc_middle_1m": prev_mid_1m,
            "kc_upper": float(candle.get("kc_upper", curr_mid_1m) or curr_mid_1m),
            "kc_lower": float(candle.get("kc_lower", curr_mid_1m) or curr_mid_1m),
            "atr": float(candle.get("atr", 1.0) or 1.0),
            "candle_bar_id": bar_id_1m,
            "bar_id_3m": bar_id_3m,
            "candle_open": opening,
            "candle_close": close,
            "candle_color": "GREEN" if is_green else "RED" if is_red else "DOJI",
        }
        if side is None:
            return None, "WAIT_3M_1M_KC_MIDLINE_ALIGNMENT", evidence

        evidence.update({
            "side": side,
            "entry_track": "3M_1M_MIDLINE",
            "trend_id": f"LOBSTER_3M1M_{side}_{bar_id_1m}",
            "signal_id": f"LOBSTER:3M1M:{bar_id_1m}:{side}",
        })
        return side, f"LOBSTER_TRACK_3M1M_{side}", evidence
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, IndexError):
        return None, "BLOCKED_LOBSTER_ENTRY_DATA_INVALID", {}


def evaluate_lobster_5m_dual_track_entry(
    frame_1m, frame_3m=None, frame_15m=None, quote=None, *,
    quote_timestamp=None, reentry_count=0, current_trend_id="",
):
    """Compatibility wrapper; the second frame is the 3m source, not a 5m frame."""
    return evaluate_lobster_3m1m_entry(
        frame_1m, frame_3m, quote, quote_timestamp=quote_timestamp,
    )


def evaluate_lobster_5m_trend_entry(
    frame_5m, frame_15m=None, quote=None, *, quote_timestamp=None,
):
    """Fail closed for callers still using the retired 5m-only entry authority."""
    return None, "BLOCKED_LOBSTER_3M1M_FRAMES_REQUIRED", {}


def lobster_5m_state_entry_authorized(
    signal, side, *, frame_1m=None, frame_3m=None, quote=None,
):
    """Validate the closed-bar 3m/1m entry evidence carried to account boundaries."""
    if not isinstance(signal, dict) or signal.get("valid") is not True:
        return False
    side_upper = str(side or "").upper()
    if side_upper not in {"LONG", "SHORT"} or signal.get("side") != side_upper:
        return False
    expected = (
        ("UP", "UP", "GREEN")
        if side_upper == "LONG"
        else ("DOWN", "DOWN", "RED")
    )
    try:
        bar_id = int(signal.get("candle_bar_id") or 0)
        mid_3m = float(signal.get("kc_middle_3m"))
        mid_1m = float(signal.get("kc_middle"))
        prev_3m = float(signal.get("prev_kc_middle_3m"))
        prev_1m = float(signal.get("prev_kc_middle_1m"))
    except (TypeError, ValueError, OverflowError):
        return False
    evidence_valid = bool(
        signal.get("entry_track") == "3M_1M_MIDLINE"
        and (signal.get("dir_3m"), signal.get("dir_1m"), signal.get("candle_color")) == expected
        and bar_id > 0
        and all(math.isfinite(value) and value > 0 for value in (mid_3m, mid_1m, prev_3m, prev_1m))
        and (mid_3m > prev_3m and mid_1m > prev_1m if side_upper == "LONG"
             else mid_3m < prev_3m and mid_1m < prev_1m)
        and signal.get("signal_id") == f"LOBSTER:3M1M:{bar_id}:{side_upper}"
    )
    if not evidence_valid:
        return False
    if frame_1m is None:
        return True
    verified_side, _, verified = evaluate_lobster_3m1m_entry(
        frame_1m, frame_3m, quote,
    )
    return bool(
        verified_side == side_upper
        and verified.get("signal_id") == signal.get("signal_id")
    )


def lobster_1m_midline_exit_evidence(frame_1m, side: str, position=None):
    """Return exit evidence only when closed 1m KC middle strictly reverses after entry bar."""
    try:
        from core.services.candle_data import closed_entry_candles

        side_upper = str(side or "").upper()
        if side_upper not in {"LONG", "SHORT"}:
            return None
        closed_1m = closed_entry_candles(frame_1m)
        if len(closed_1m) < 2 or not {"timestamp", "kc_middle"}.issubset(closed_1m.columns):
            return None
        prev_mid = float(closed_1m.iloc[-2]["kc_middle"])
        curr_mid = float(closed_1m.iloc[-1]["kc_middle"])
        ts = float(closed_1m.iloc[-1]["timestamp"])
        if ts < 1e11:
            ts *= 1000.0
        if not (math.isfinite(prev_mid) and math.isfinite(curr_mid) and math.isfinite(ts) and ts > 0):
            return None

        if position is not None:
            pos_get = position.get if isinstance(position, dict) else (lambda k, d=None: getattr(position, k, d))
            opened_ms = float(
                pos_get("entry_kline_open_time", 0)
                or pos_get("open_timestamp_ms", 0)
                or 0
            )
            if opened_ms <= 0:
                opened_sec = float(pos_get("open_timestamp", 0) or 0)
                opened_ms = opened_sec * 1000.0 if 0 < opened_sec < 1e11 else opened_sec
            if opened_ms <= 0:
                opened_sec = float(pos_get("entry_timestamp", 0) or 0)
                opened_ms = opened_sec * 1000.0 if 0 < opened_sec < 1e11 else opened_sec
            if not math.isfinite(opened_ms) or opened_ms <= 0:
                return None
            if opened_ms > 0:
                entry_1m_bar_id = int(opened_ms // 60_000) * 60_000
                if int(ts) <= entry_1m_bar_id:
                    return None

        # Flat (curr_mid == prev_mid) is NOT a reversal; only strict < (LONG) or > (SHORT) exits.
        reversed_now = (curr_mid < prev_mid) if side_upper == "LONG" else (curr_mid > prev_mid)
        if not reversed_now:
            return None
        return {
            "side": side_upper,
            "bar_id": int(ts),
            "prev_kc_middle_1m": prev_mid,
            "kc_middle_1m": curr_mid,
        }
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, IndexError):
        return None


def lobster_consecutive_2bar_midline_break_evidence(frame_1m, frame_5m, side: str, position=None):
    """Disabled under the 1m KC midline-only exit policy."""
    return None


def lobster_close_authority_problem(
    symbol: str, side: str, reason: str, frame_1m, frame_5m=None,
    position=None, current_price=None,
) -> str | None:
    """Allow close only on manual exit or confirmed closed 1m KC midline reversal."""
    if not lobster_5m_policy_enabled(symbol):
        return None
    reason_upper = str(reason or "").upper()
    if "MANUAL" in reason_upper or "手動" in str(reason or ""):
        return None
    if reason_upper not in LOBSTER_TREND_EXIT_REASONS:
        return "BLOCKED_LOBSTER_CLOSE_REQUIRES_1M_MIDLINE_REVERSAL"
    ev = lobster_1m_midline_exit_evidence(frame_1m, side, position=position)
    return None if ev is not None else "BLOCKED_LOBSTER_1M_MIDLINE_DIRECTION_UNCHANGED"


def lobster_midline_exit_reason(symbol: str, reason: str) -> bool:
    return bool(
        lobster_5m_policy_enabled(symbol)
        and str(reason or "").strip().upper() in LOBSTER_TREND_EXIT_REASONS
    )


def evaluate_lobster_independent_exit_risk(
    position, frame_1m, frame_5m, executable_price,
):
    """Disabled: no ATR/wick/band/large-candle early exit is allowed for LOBSTER."""
    return None, None, {}
