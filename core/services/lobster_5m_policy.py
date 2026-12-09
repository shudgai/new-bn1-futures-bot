"""Service and symbol scope for the Lobster 3m+1m KC midline policy (port 8006)."""

import math
import os
import time


LOBSTER_TREND_EXIT_REASONS = frozenset({
    "EXIT_BY_LOBSTER_3M1M_EMA10_MIDLINE_REVERSAL",
    "EXIT_BY_LOBSTER_1M_KC_MIDLINE_REVERSAL",
    "KC_OUTER_PEAK_TURN",
    "KC_OUTER_VALLEY_TURN",
})
LOBSTER_DUAL_MIDLINE_EXIT_REASON = "EXIT_BY_LOBSTER_3M1M_EMA10_MIDLINE_REVERSAL"
LOBSTER_OUTER_PEAK_EXIT_REASON = "KC_OUTER_PEAK_TURN"
LOBSTER_OUTER_VALLEY_EXIT_REASON = "KC_OUTER_VALLEY_TURN"
LOBSTER_SAFETY_EXIT_REASONS = frozenset({
    "EXIT_INITIAL_ATR_HARD_STOP",
    "EXIT_BY_INITIAL_HARD_STOP",
    "HARD_STOP_LOSS",
    "CIRCUIT_BREAKER_HARD_SL",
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


def evaluate_lobster_3m1m_entry(
    frame_1m, frame_3m=None, quote=None, *, quote_timestamp=None, symbol=None,
):
    """Authorize only aligned closed 3m/1m KC midlines and a matching 1m candle."""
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

        dir_3m, prev_mid_3m, curr_mid_3m, bar_id_3m = _kc_midline_direction(
            closed_3m, expected_interval_ms=180_000,
        )
        dir_1m, prev_mid_1m, curr_mid_1m, bar_id_1m = _kc_midline_direction(
            closed_1m, expected_interval_ms=60_000,
        )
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
    signal, side, *, frame_1m=None, frame_3m=None, quote=None, symbol=None,
):
    """Revalidate the closed 3m/1m signal at account boundaries."""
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
        return False
    verified_side, _, verified = evaluate_lobster_3m1m_entry(
        frame_1m, frame_3m, quote, symbol=symbol,
    )
    return bool(
        verified_side == side_upper
        and verified.get("signal_id") == signal.get("signal_id")
    )


def lobster_dual_midline_exit_evidence(
    frame_1m, side: str, position=None, *, frame_3m=None, frame_5m=None,
    now_ms=None,
):
    """Require a closed 5m EMA10 unlock and aligned closed 1m/3m KC states."""
    try:
        side_upper = str(side or "").upper()
        if side_upper not in {"LONG", "SHORT"} or position is None:
            return None
        from core.services.candle_data import closed_entry_candles

        closed_1m = closed_entry_candles(frame_1m)
        if len(closed_1m) < 2 or not {
            "timestamp", "kc_middle", "close",
        }.issubset(closed_1m.columns):
            return None
        attrs = getattr(frame_1m, "attrs", {}) or {}
        if frame_3m is None and isinstance(attrs, dict):
            frame_3m = attrs.get("df_3m")
        if frame_5m is None and isinstance(attrs, dict):
            frame_5m = attrs.get("df_5m")
        closed_3m = _resolve_closed_3m_frame(frame_1m, frame_3m)
        closed_5m = closed_entry_candles(frame_5m)
        timeframe_5m = getattr(frame_5m, "attrs", {}).get("timeframe_ms")
        if (
            closed_3m is None or len(closed_3m) < 2
            or len(closed_5m) < 10
            or timeframe_5m is None or float(timeframe_5m) != 300_000.0
            or not {"timestamp", "kc_middle"}.issubset(closed_3m.columns)
            or not {"timestamp", "close"}.issubset(closed_5m.columns)
        ):
            return None

        dir_1m, _, mid_1m, bar_1m = _kc_midline_direction(
            closed_1m, expected_interval_ms=60_000,
        )
        dir_3m, _, mid_3m, bar_3m = _kc_midline_direction(
            closed_3m, expected_interval_ms=180_000,
        )
        from core.services.mapped_5m_kc import closed_5m_ema10_evidence

        macro = closed_5m_ema10_evidence(frame_5m)
        if macro is None:
            return None
        close_5m = float(macro["close"])
        ema10_5m = float(macro["ema10"])
        bar_5m = int(macro["bar_id"])
        position_data = (
            dict(position) if isinstance(position, dict)
            else position.to_dict() if callable(getattr(position, "to_dict", None))
            else vars(position)
        )
        entry_ts = 0.0
        for key in (
            "entry_kline_open_time", "open_timestamp_ms",
            "open_timestamp", "entry_timestamp",
        ):
            try:
                entry_ts = float(position_data.get(key) or 0.0)
            except (TypeError, ValueError, OverflowError):
                entry_ts = 0.0
            if math.isfinite(entry_ts) and entry_ts > 0:
                break
        if not math.isfinite(entry_ts) or entry_ts <= 0:
            return None
        if entry_ts < 1e11:
            entry_ts *= 1000.0
        snapshot_ms = now_ms
        if snapshot_ms is None and isinstance(attrs, dict):
            snapshot_ms = attrs.get("snapshot_ms")
        from core.services.exits.entry_candle_exit_lock import (
            is_entry_macro_candle_exit_locked,
        )
        if is_entry_macro_candle_exit_locked(position_data, snapshot_ms):
            return None
        expected_state = "UP" if side_upper == "SHORT" else "DOWN"
        if (
            dir_1m != expected_state
            or dir_3m != expected_state
            or not all(math.isfinite(value) and value > 0 for value in (
                mid_1m, mid_3m, close_5m, ema10_5m,
            ))
            or bar_1m + 60_000 <= entry_ts
            or bar_3m + 180_000 <= entry_ts
            or bar_5m + 300_000 <= entry_ts
        ):
            return None
        macro_unlocked = close_5m > ema10_5m if side_upper == "SHORT" else close_5m < ema10_5m
        if not macro_unlocked:
            return None
        return {
            "side": side_upper,
            "timeframe": "5m+3m+1m",
            "reason": LOBSTER_DUAL_MIDLINE_EXIT_REASON,
            "bar_id_1m": bar_1m,
            "bar_id_3m": bar_3m,
            "bar_id_5m": bar_5m,
            "kc_middle_1m": mid_1m,
            "kc_middle_3m": mid_3m,
            "direction_1m": dir_1m,
            "direction_3m": dir_3m,
            "close_5m": close_5m,
            "ema10_5m": ema10_5m,
            "macro_unlocked": True,
        }
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, IndexError):
        return None


def lobster_htf_midline_exit_evidence(
    frame_1m, side: str, position=None, *, frame_5m=None, frame_15m=None,
    frame_3m=None, now_ms=None,
):
    """Compatibility entry point; all Lobster exits use the dual-timeframe gate."""
    return lobster_dual_midline_exit_evidence(
        frame_1m, side, position,
        frame_3m=frame_3m, frame_5m=frame_5m, now_ms=now_ms,
    )


def lobster_outer_turn_exit_evidence(frame_1m, side: str):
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

        if side_upper == "LONG":
            outside = (
                prev_values["high"] >= prev_values["kc_upper"]
                or prev_values["close"] > prev_values["kc_upper"]
            )
            reversed_bar = (
                curr_values["high"] < prev_values["high"]
                and curr_values["close"] < prev_values["close"]
                and curr_values["close"] < curr_values["open"]
            )
            reason = LOBSTER_OUTER_PEAK_EXIT_REASON
        else:
            outside = (
                prev_values["low"] <= prev_values["kc_lower"]
                or prev_values["close"] < prev_values["kc_lower"]
            )
            reversed_bar = (
                curr_values["low"] > prev_values["low"]
                and curr_values["close"] > prev_values["close"]
                and curr_values["close"] > curr_values["open"]
            )
            reason = LOBSTER_OUTER_VALLEY_EXIT_REASON
        if not (outside and reversed_bar):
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
    if "CIRCUIT_BREAKER" in reason_upper:
        return None
    if reason_upper in LOBSTER_SAFETY_EXIT_REASONS:
        from core.services.exits.hard_stop_service import POSITION_HARD_STOPS_ENABLED
        return None if POSITION_HARD_STOPS_ENABLED else "BLOCKED_LOBSTER_POSITION_HARD_STOP_DISABLED"

    if reason_upper == "EXIT_BY_NET_ROE_PROFIT_LOCK":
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
        try:
            requested_tier = int(reason_upper.rsplit("_", 1)[-1])
            data = (
                dict(position) if isinstance(position, dict)
                else position.to_dict() if callable(getattr(position, "to_dict", None))
                else vars(position) if position is not None else {}
            )
            extra = data.get("extra")
            lock_state = extra.get("net_roi_profit_lock_state") if isinstance(extra, dict) else None
            if not isinstance(lock_state, dict) and isinstance(metadata, dict):
                lock_state = metadata.get("net_roi_profit_lock_state")
            tier = int((lock_state or {}).get("tier") or 0)
            floor = float((lock_state or {}).get("locked_roi_floor") or 0.0)
            entry = float(data.get("entry_price") or 0.0)
            leverage = float(data.get("leverage") or 5.0)
            price = float(current_price)
            from core.services.exits.tick_hard_stop import _compute_net_roe
            net_roe = _compute_net_roe(str(side or "").upper(), entry, price, leverage)
            if (
                requested_tier > 0 and tier >= requested_tier
                and floor > 0 and math.isfinite(net_roe) and net_roe <= floor
            ):
                return None
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
            pass
        return "BLOCKED_LOBSTER_PROFIT_LOCK_NOT_REACHED"

    if reason_upper in {
        LOBSTER_OUTER_PEAK_EXIT_REASON,
        LOBSTER_OUTER_VALLEY_EXIT_REASON,
    }:
        evidence = lobster_outer_turn_exit_evidence(frame_1m, side)
        if evidence is not None and evidence["reason"] == reason_upper:
            return None
        return "BLOCKED_LOBSTER_OUTER_KC_TURN_UNCONFIRMED"

    if reason_upper not in LOBSTER_TREND_EXIT_REASONS:
        return "BLOCKED_LOBSTER_CLOSE_REQUIRES_5M_EMA10_AND_1M_3M_MIDLINE"
    ev = lobster_htf_midline_exit_evidence(
        frame_1m, side, position=position,
        frame_5m=frame_5m, frame_15m=frame_15m,
        frame_3m=frame_3m, now_ms=(
            (getattr(frame_1m, "attrs", {}) or {}).get("snapshot_ms")
            if frame_1m is not None else None
        ),
    )
    return None if ev is not None else "BLOCKED_LOBSTER_DUAL_MIDLINE_OR_EMA10_UNCONFIRMED"


def lobster_midline_exit_reason(symbol: str, reason: str) -> bool:
    normalized = str(reason or "").strip().upper()
    return bool(
        lobster_5m_policy_enabled(symbol)
        and (
            normalized in LOBSTER_TREND_EXIT_REASONS
            or normalized.startswith("LADDER_LOCK_TIER_")
            or normalized == "EXIT_BY_NET_ROE_PROFIT_LOCK"
        )
    )


def evaluate_lobster_independent_exit_risk(
    position, frame_1m, frame_5m, executable_price,
):
    """Disabled: no ATR/wick/band/large-candle early exit is allowed for LOBSTER."""
    return None, None, {}
