"""Explicit candle finality at the market-data snapshot boundary."""

import math
import re
import sys
from typing import Any, Dict, Optional

import numpy as np
import pandas as pd

CANDLE_STATUS_CLOSED = "CLOSED"
CANDLE_STATUS_LIVE = "LIVE"
CANDLE_STATUS_UNKNOWN = "UNKNOWN"


def mark_candle_closure(frame: pd.DataFrame, timeframe: str, snapshot_ms: int) -> pd.DataFrame:
    match = re.fullmatch(r"([1-9][0-9]*)([mhdw])", timeframe)
    if not match:
        raise ValueError("Unsupported candle timeframe")
    interval = int(match[1]) * {"m": 60000, "h": 3600000, "d": 86400000, "w": 604800000}[match[2]]
    result = frame.copy()
    if "timestamp" not in result.columns:
        result["is_closed"] = False
        result["candle_status"] = CANDLE_STATUS_UNKNOWN
        result.attrs["timeframe_ms"] = interval
        result.attrs["snapshot_ms"] = snapshot_ms
        return result

    stamps = pd.to_numeric(result["timestamp"], errors="coerce")
    valid_stamps = stamps.notna() & (stamps > 0)

    # 明確區分 CLOSED、LIVE、UNKNOWN
    is_closed_mask = valid_stamps & (stamps + interval <= snapshot_ms)
    result["is_closed"] = is_closed_mask

    status_series = pd.Series(CANDLE_STATUS_UNKNOWN, index=result.index)
    status_series[valid_stamps & is_closed_mask] = CANDLE_STATUS_CLOSED
    status_series[valid_stamps & ~is_closed_mask] = CANDLE_STATUS_LIVE
    result["candle_status"] = status_series

    result.attrs["timeframe_ms"] = interval
    result.attrs["snapshot_ms"] = snapshot_ms
    return result


def closed_entry_candles(frame: Optional[pd.DataFrame]) -> pd.DataFrame:
    """Use explicit finality; unknown/unverified frames are rejected.

    Never reclassify a cached live candle using a later wall-clock time.
    A closed-only snapshot with trusted source marker retains all completed candles.
    """
    if frame is None or frame.empty:
        return pd.DataFrame()

    # 檢查是否有可信任的純收線資料來源標記 (Trusted closed-only marker)
    is_trusted_closed_only = False
    if hasattr(frame, "attrs") and isinstance(frame.attrs, dict):
        if (
            frame.attrs.get("is_closed_only") is True
            or frame.attrs.get("data_source") in ("closed_only", "history_db", "rest_closed")
            or frame.attrs.get("trusted_closed") is True
        ):
            is_trusted_closed_only = True

    if "is_closed" in frame.columns:
        mask = frame["is_closed"].map(lambda value: isinstance(value, (bool, np.bool_)) and bool(value))
        result = frame.loc[mask].copy()
        # Invalid ordering or a closed row after an unfinished row is not a valid snapshot.
        if mask.any():
            last_closed_pos = int(np.flatnonzero(mask.to_numpy())[-1])
            if not mask.iloc[:last_closed_pos + 1].all():
                return frame.iloc[:0].copy()
        else:
            return frame.iloc[:0].copy()
    elif is_trusted_closed_only:
        # 可信任純收線來源：保留全部已收線 K 棒，絕不切除最後一根！
        result = frame.copy()
        result["is_closed"] = True
        result["candle_status"] = CANDLE_STATUS_CLOSED
    else:
        # UNKNOWN 收線狀態：缺少 is_closed 且無可信任來源標記，禁止預設為 True，拒絕通過！
        return frame.iloc[:0].copy()

    # 資料完整性檢驗 (Data Integrity Validation)
    if "timestamp" in result.columns:
        stamps = pd.to_numeric(result["timestamp"], errors="coerce")
        # 1. 檢查 timestamp 缺失 (NaN) 或 非法值 (<= 0)
        if stamps.isna().any() or (stamps <= 0).any():
            return frame.iloc[:0].copy()
        # 2. 檢查重複時間戳
        if stamps.duplicated().any():
            return frame.iloc[:0].copy()
        # 3. 檢查倒序或非單調嚴格遞增
        if not stamps.is_monotonic_increasing or (stamps.diff().iloc[1:] <= 0).any():
            return frame.iloc[:0].copy()
        # 4. 檢查整段時間間隔與中間斷檔
        interval = frame.attrs.get("timeframe_ms") if hasattr(frame, "attrs") else None
        if len(stamps) >= 2:
            diffs = stamps.diff().iloc[1:]
            if interval:
                # 支援毫秒 (interval) 與 秒級 (interval // 1000) 格式相容
                int_val = int(interval)
                sec_val = int_val // 1000 if int_val >= 1000 else int_val
                if ((diffs != int_val) & (diffs != sec_val)).any():
                    return frame.iloc[:0].copy()
            else:
                # 若未指定 timeframe_ms，檢查間隔是否保持一致（單一間隔，無中間斷檔或跳空漏棒）
                if len(diffs.unique()) > 1:
                    return frame.iloc[:0].copy()

    return result


def closed_ma_cross_count(frame: Optional[pd.DataFrame], lookback: int = 10) -> Optional[int]:
    """Count strict MA5/MA15 crosses in contiguous, explicitly closed candles."""
    if not isinstance(frame, pd.DataFrame) or lookback < 2:
        return None
    closed = closed_entry_candles(frame)
    if len(closed) < lookback or not {"timestamp", "ma5", "ma15"}.issubset(closed.columns):
        return None
    try:
        recent = closed.tail(lookback)
        values = recent[["timestamp", "ma5", "ma15"]].to_numpy(dtype=float)
        timeframe_ms = float(frame.attrs.get("timeframe_ms", 60_000))
        if (not math.isfinite(timeframe_ms) or timeframe_ms != 60_000
                or not np.isfinite(values).all() or (values <= 0).any()):
            return None
        if not np.all(np.diff(values[:, 0]) == timeframe_ms):
            return None
        signs = np.sign(values[:, 1] - values[:, 2])
        nonzero_signs = signs[signs != 0]
        return int(np.count_nonzero(nonzero_signs[1:] != nonzero_signs[:-1]))
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return None


CONSOLIDATION_LOOKBACK = 12
CONSOLIDATION_MA_SPREAD_UNLOCK_RATIO = 0.0005
CONSOLIDATION_MA_GAP_CHANNEL_FRACTION = 0.25
CONSOLIDATION_MAX_MIDLINE_MOVE_ATR_5_BARS = 0.20
CONSOLIDATION_MA5_WAVE_MIN_TURNS = 3
CONSOLIDATION_MA5_WAVE_MAX_NET_EFFICIENCY = 0.25
CONSOLIDATION_MA5_WAVE_MAX_RANGE_ATR = 1.25
CONSOLIDATION_MA5_WAVE_MIN_PATH_ATR = 0.35


def closed_consolidation_evidence(
    frame: Optional[pd.DataFrame],
    lookback: int = CONSOLIDATION_LOOKBACK,
) -> Optional[dict]:
    """Classify closed 1m consolidation from MA crossings, MA gap, or KC squeeze."""
    if not isinstance(frame, pd.DataFrame) or lookback < 5:
        return None
    closed = closed_entry_candles(frame)
    required = {
        "timestamp", "ma5", "ma15", "kc_upper", "kc_middle", "kc_lower", "atr",
    }
    if len(closed) < lookback or not required.issubset(closed.columns):
        return None
    try:
        recent = closed.tail(lookback)
        values = recent[list(required)].apply(pd.to_numeric, errors="coerce")
        array = values.to_numpy(dtype=float)
        if not np.isfinite(array).all() or (array <= 0).any():
            return None
        rows = recent[["ma5", "ma15", "kc_upper", "kc_middle", "kc_lower", "atr"]].to_numpy(dtype=float)
        ma5, ma15, upper, middle, lower, atr = rows.T
        if (
            (upper <= lower).any()
            or (middle <= lower).any()
            or (middle >= upper).any()
        ):
            return None
        timeframe_ms = float(frame.attrs.get("timeframe_ms", 60_000))
        stamps = recent["timestamp"].to_numpy(dtype=float)
        if (
            not math.isfinite(timeframe_ms)
            or timeframe_ms != 60_000
            or not np.all(np.diff(stamps) == timeframe_ms)
        ):
            return None

        cross_count = closed_ma_cross_count(frame, lookback)
        if cross_count is None:
            return None
        gap_ratio = abs(float(ma5[-1] - ma15[-1])) / float(ma15[-1])
        kc_width_ratio = float(upper[-1] - lower[-1]) / float(middle[-1])
        min_ma_gap_ratio = kc_width_ratio * CONSOLIDATION_MA_GAP_CHANNEL_FRACTION

        kc_five = rows[-5:]
        upper_delta = float(kc_five[-1, 2] - kc_five[0, 2])
        middle_delta = float(kc_five[-1, 3] - kc_five[0, 3])
        lower_delta = float(kc_five[-1, 4] - kc_five[0, 4])
        start_width = float(kc_five[0, 2] - kc_five[0, 4])
        end_width = float(kc_five[-1, 2] - kc_five[-1, 4])
        kc_contracting_flat = (
            upper_delta <= 0
            and lower_delta >= 0
            and end_width <= start_width
            and abs(middle_delta)
            <= CONSOLIDATION_MAX_MIDLINE_MOVE_ATR_5_BARS * float(atr[-1])
        )
        ma5_deltas = np.diff(ma5)
        atr_scale = float(np.median(atr))
        ma5_deadband = max(1e-12, atr_scale * 0.02)
        ma5_signs = np.sign(np.where(np.abs(ma5_deltas) <= ma5_deadband, 0, ma5_deltas))
        nonzero_ma5_signs = ma5_signs[ma5_signs != 0]
        ma5_wave_turns = int(
            np.count_nonzero(nonzero_ma5_signs[1:] != nonzero_ma5_signs[:-1])
        )
        ma5_path = float(np.abs(ma5_deltas).sum())
        ma5_wave_net_efficiency = (
            abs(float(ma5[-1] - ma5[0])) / ma5_path if ma5_path > 0 else 0.0
        )
        ma5_wave_range_atr = float(np.ptp(ma5)) / atr_scale
        ma5_wave_path_atr = ma5_path / atr_scale
        ma5_regular_wave = bool(
            ma5_wave_turns >= CONSOLIDATION_MA5_WAVE_MIN_TURNS
            and ma5_wave_net_efficiency <= CONSOLIDATION_MA5_WAVE_MAX_NET_EFFICIENCY
            and ma5_wave_range_atr <= CONSOLIDATION_MA5_WAVE_MAX_RANGE_ATR
            and ma5_wave_path_atr >= CONSOLIDATION_MA5_WAVE_MIN_PATH_ATR
        )

        diff_curr = float(ma5[-1] - ma15[-1])
        diff_prev = float(ma5[-2] - ma15[-2])
        is_diverging = (
            (diff_curr < 0 and diff_curr < diff_prev) or
            (diff_curr > 0 and diff_curr > diff_prev)
        )

        close_curr = float(recent['close'].iloc[-1]) if 'close' in recent else float('nan')
        mid_curr = float(middle[-1])
        ma5_curr = float(ma5[-1])
        ma15_curr = float(ma15[-1])
        ma5_prev = float(ma5[-2])
        ma15_prev = float(ma15[-2])

        # 即時開口解鎖（優先權高於歷史交叉計數）：
        # ma_spread_pct >= 0.0005 (0.05% 以上) 或 收盤價突破 KC_mid 且 MA5 剛完成金叉/死叉
        just_golden_crossed = (ma5_prev <= ma15_prev and ma5_curr > ma15_curr)
        just_death_crossed = (ma5_prev >= ma15_prev and ma5_curr < ma15_curr)
        mid_breakout = (
            (just_golden_crossed and math.isfinite(close_curr) and close_curr > mid_curr) or
            (just_death_crossed and math.isfinite(close_curr) and close_curr < mid_curr)
        )

        ma_spread_unlocked = gap_ratio >= CONSOLIDATION_MA_SPREAD_UNLOCK_RATIO or mid_breakout

        # 盤整鎖定條件：僅當 ma_spread_pct < 0.0005（高度粘合）且最近 12 根 K 線內交叉次數 >= 3 次
        is_chopping = (
            gap_ratio < CONSOLIDATION_MA_SPREAD_UNLOCK_RATIO
            and cross_count >= 3
            and not ma_spread_unlocked
        )
        reason = "VETO_MA5_MA15_CHOP" if is_chopping else None
        return {
            "is_consolidation": reason is not None,
            "reason": reason,
            "cross_count_12": cross_count,
            "ma_gap_ratio": gap_ratio,
            "ma_spread_unlocked": ma_spread_unlocked,
            "min_ma_gap_ratio": min_ma_gap_ratio,
            "ma5_wave_turns": ma5_wave_turns,
            "ma5_wave_net_efficiency": ma5_wave_net_efficiency,
            "ma5_wave_range_atr": ma5_wave_range_atr,
            "ma5_wave_path_atr": ma5_wave_path_atr,
            "ma5_regular_wave": ma5_regular_wave,
            "kc_contracting_flat": kc_contracting_flat,
            "kc_upper_delta_5": upper_delta,
            "kc_middle_delta_5": middle_delta,
            "kc_lower_delta_5": lower_delta,
        }
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return None


def confirmed_kc_midline_slope(frame: Optional[pd.DataFrame]) -> Optional[float]:
    """Compare only the latest two explicitly completed KC basis values."""
    if not isinstance(frame, pd.DataFrame):
        return None
    closed = closed_entry_candles(frame)
    if len(closed) < 2 or not {"timestamp", "high", "low", "close"}.issubset(closed.columns):
        return None
    try:
        from core.services.technical_indicators import compute_keltner_channels

        middle = compute_keltner_channels(closed)["kc_middle"]
        values = np.column_stack(
            [
                pd.to_numeric(closed["timestamp"], errors="coerce").iloc[-2:].to_numpy(dtype=float),
                middle.iloc[-2:].to_numpy(dtype=float),
            ]
        )
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    if not np.isfinite(values).all() or (values <= 0).any():
        return None
    interval = frame.attrs.get("timeframe_ms", 60_000)
    if not isinstance(interval, (int, float)) or not math.isfinite(interval) or interval <= 0:
        return None
    delta = values[1, 0] - values[0, 0]
    if delta not in (interval, interval / 1000):
        return None
    return float(values[1, 1] - values[0, 1])


def kc_midline_exit_hold_evidence(
    frame: Optional[pd.DataFrame],
    side: str,
    *,
    slope_only: bool = False,
) -> Dict[str, Any]:
    """Return closed-bar evidence for KC midline holding protection.

    ``slope_only`` is used by paper trading: a price close across the middle
    line alone does not authorize an exit. The middle line must show two
    consecutive completed-bar slopes against the position before an ordinary
    exit is released, filtering a one-bar slope twitch. The default retains
    the existing combined price/slope policy for other execution modes.
    """
    normalized_side = str(side).upper()
    if normalized_side not in ("LONG", "SHORT"):
        return {"valid": False, "hold": True, "reason": "INVALID_SIDE"}

    closed = closed_entry_candles(frame)
    if len(closed) < 2 or not {"timestamp", "high", "low", "close"}.issubset(closed.columns):
        return {"valid": False, "hold": True, "reason": "CLOSED_KC_DATA_UNAVAILABLE"}

    try:
        from core.services.technical_indicators import compute_keltner_channels

        middle_values = compute_keltner_channels(closed)["kc_middle"]
        latest = closed.iloc[-1]
        close = float(latest["close"])
        middle = float(middle_values.iloc[-1])
        slope = confirmed_kc_midline_slope(frame)
    except (AttributeError, KeyError, TypeError, ValueError, IndexError, OverflowError):
        return {"valid": False, "hold": True, "reason": "CLOSED_KC_DATA_INVALID"}

    if (slope is None or not np.isfinite([close, middle, slope]).all()
            or close <= 0 or middle <= 0):
        return {"valid": False, "hold": True, "reason": "CLOSED_KC_DATA_INVALID"}

    close_still_holds_side = (
        close >= middle if normalized_side == "LONG" else close <= middle
    )
    recent_deltas = None
    reversal_confirmed = False
    if slope_only:
        if len(closed) < 3:
            return {
                "valid": False,
                "hold": True,
                "reason": "KC_MIDLINE_REVERSAL_HISTORY_UNAVAILABLE",
                "side": normalized_side,
                "slope_only": True,
                "hold_basis": "KC_MIDLINE_DIRECTION_UNCHANGED",
            }
        try:
            recent_midlines = middle_values.iloc[-3:].to_numpy(dtype=float)
            recent_deltas = np.diff(recent_midlines)
            stamps = closed.iloc[-3:]["timestamp"].to_numpy(dtype=float)
            interval = float(frame.attrs.get("timeframe_ms", 60_000))
            if (
                not np.isfinite(recent_midlines).all()
                or (recent_midlines <= 0).any()
                or not np.isfinite(stamps).all()
                or not math.isfinite(interval)
                or interval <= 0
                or not (
                    np.all(np.diff(stamps) == interval)
                    or np.all(np.diff(stamps) == interval / 1000.0)
                )
            ):
                return {
                    "valid": False,
                    "hold": True,
                    "reason": "KC_MIDLINE_REVERSAL_HISTORY_INVALID",
                    "side": normalized_side,
                    "slope_only": True,
                    "hold_basis": "KC_MIDLINE_DIRECTION_UNCHANGED",
                }
            reversal_confirmed = bool(
                np.all(recent_deltas < 0)
                if normalized_side == "LONG"
                else np.all(recent_deltas > 0)
            )
        except (AttributeError, KeyError, TypeError, ValueError, IndexError, OverflowError):
            return {
                "valid": False,
                "hold": True,
                "reason": "KC_MIDLINE_REVERSAL_HISTORY_INVALID",
                "side": normalized_side,
                "slope_only": True,
                "hold_basis": "KC_MIDLINE_DIRECTION_UNCHANGED",
            }
        kc_direction_unchanged = not reversal_confirmed
    else:
        kc_direction_unchanged = (
            slope >= 0 if normalized_side == "LONG" else slope <= 0
        )
    hold = (
        kc_direction_unchanged
        if slope_only else close_still_holds_side and kc_direction_unchanged
    )
    return {
        "valid": True,
        "hold": hold,
        "side": normalized_side,
        "closed_close": close,
        "closed_kc_middle": middle,
        "kc_middle_slope": slope,
        "recent_kc_middle_deltas": (
            recent_deltas.tolist() if recent_deltas is not None else None
        ),
        "reversal_confirmed": reversal_confirmed,
        "reversal_confirmation_bars": 2 if slope_only else 1,
        "close_still_holds_side": close_still_holds_side,
        "kc_direction_unchanged": kc_direction_unchanged,
        "slope_only": bool(slope_only),
        "hold_basis": "KC_MIDLINE_DIRECTION_UNCHANGED",
    }


def missed_breakout_trend_problem(frame: Optional[pd.DataFrame], side: str) -> Optional[str]:
    """Require strict closed-KC and explicit higher-timeframe alignment for continuation."""
    normalized_side = str(side).upper()
    expected_macro = {"LONG": "BULLISH", "SHORT": "BEARISH"}.get(normalized_side)
    if expected_macro is None:
        return "BLOCKED_CONTINUATION_SIDE_INVALID"
    slope = confirmed_kc_midline_slope(frame)
    if slope is None:
        return "BLOCKED_CONTINUATION_KC_MIDLINE_INVALID"
    if (normalized_side == "LONG" and slope <= 0) or (
        normalized_side == "SHORT" and slope >= 0
    ):
        return "BLOCKED_CONTINUATION_KC_MIDLINE_DIRECTION"
    macro = str(
        getattr(frame, "attrs", {}).get("macro_trend_htf") or ""
    ).upper()
    if macro != expected_macro:
        return "BLOCKED_CONTINUATION_MACRO_TREND_MISMATCH"
    return None


def log_entry_gate(engine, symbol, side, stage, reason, bar_id=None, **details):
    """Bounded last-decision cache: expose silent gates without per-tick spam."""
    cache = getattr(engine, "_entry_gate_diagnostics", None)
    if not isinstance(cache, dict):
        cache = engine._entry_gate_diagnostics = {}
    key = (symbol, side, stage)
    fingerprint = (bar_id, reason)
    if cache.get(key) == fingerprint:
        return
    cache[key] = fingerprint

    from core.services.order_audit_trail import OrderAuditTrail

    reason_text = str(reason)
    if "HTF_REGIME" in reason_text:
        audit_gate = "HTF_REGIME"
    elif "HTF_TREND" in reason_text or "HTF_STATE" in reason_text:
        audit_gate = "HTF_TREND_LOCK"
    elif "POST_EXIT" in reason_text or "STALE_PRE_EXIT" in reason_text:
        audit_gate = "POST_EXIT_REENTRY"
    elif reason_text.startswith("WAIT_"):
        audit_gate = "WAIT_ENTRY"
    else:
        audit_gate = str(details.get("gate") or stage)
    OrderAuditTrail.record_entry_gate_block(
        symbol=symbol,
        side=side,
        gate=audit_gate,
        reason=reason_text,
        signal_bar_ms=bar_id,
        details={"source_stage": stage, **details},
    )

    # 同步紀錄至 _intercept_events 供前端 K 線圖繪製攔截 Marker
    if any(kw in str(reason) for kw in ("REJECT", "BLOCKED", "FAIL", "VETO", "CHOP", "WAIT_")):
        events = getattr(engine, "_intercept_events", None)
        if not isinstance(events, dict):
            events = engine._intercept_events = {}
        sym_events = events.setdefault(symbol, [])
        import time as _t
        try:
            raw_bar_ts = float(bar_id)
            if not math.isfinite(raw_bar_ts) or raw_bar_ts <= 0:
                raise ValueError("invalid bar timestamp")
            # Candle timestamps may arrive in either Unix seconds or milliseconds.
            ev_ts = int(raw_bar_ts * 1000 if raw_bar_ts < 1e11 else raw_bar_ts)
        except (TypeError, ValueError, OverflowError):
            ev_ts = int(_t.time() * 1000)
        sym_events.append({
            "timestamp": ev_ts,
            "symbol": symbol,
            "side": side,
            "stage": stage,
            "reason": str(reason),
            "details": details,
        })
        if len(sym_events) > 100:
            sym_events.pop(0)

    caller = sys._getframe(1)
    source = f"{caller.f_code.co_filename}:{caller.f_lineno}"
    text = f"ENTRY_GATE source={source} stage={stage} symbol={symbol} side={side} bar={bar_id} reason={reason}"
    if details:
        text += " " + " ".join(f"{key}={value}" for key, value in details.items())
    engine.account.log(text, "INFO")
    print(text, flush=True)


def closed_entry_problem(frame):
    required = {"open", "high", "low", "close", "kc_upper", "kc_lower", "atr"}
    if not required.issubset(frame.columns):
        return "WAIT_INVALID_MARKET_DATA"
    try:
        values = frame.iloc[-2:][list(required)].astype(float)
        if not np.isfinite(values.to_numpy()).all() or (values <= 0).any().any():
            return "WAIT_INVALID_MARKET_DATA"
        if (values["kc_lower"] >= values["kc_upper"]).any():
            return "WAIT_INVALID_MARKET_DATA"
    except (TypeError, ValueError):
        return "WAIT_INVALID_MARKET_DATA"
    return None


def entry_frame_evidence(frame):
    """Serializable, closed-only evidence; never advances strategy state."""
    closed = closed_entry_candles(frame)
    if closed.empty:
        return {'closed_count': 0}
    keys = ('timestamp', 'open', 'high', 'low', 'close', 'ma3', 'ma5', 'ma15',
            'atr', 'kc_upper', 'kc_middle', 'kc_lower')
    rows = [{key: float(row[key]) for key in keys if key in row}
            for _, row in closed.tail(6).iterrows()]
    return {'closed_count': len(closed), 'is_closed': True, 'candles': rows,
            'previous5_low': float(closed['low'].iloc[-6:-1].min()) if len(closed) >= 6 else None,
            'previous5_high': float(closed['high'].iloc[-6:-1].max()) if len(closed) >= 6 else None}
