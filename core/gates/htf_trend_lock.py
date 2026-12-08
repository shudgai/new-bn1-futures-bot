"""Closed-candle 5m/15m trend checks shared by entry and exit gates."""

import math
from typing import Any, Dict, Optional

import numpy as np
import pandas as pd

from core.services.candle_data import closed_entry_candles

_HTF_LINES = {
    "kc_upper": ("prev_upper", "upper"),
    "kc_middle": ("prev_mid", "mid"),
    "kc_lower": ("prev_lower", "lower"),
    "ma5": ("prev_ma5", "ma5"),
    "ma15": ("prev_ma15", "ma15"),
}


def _closed_pair(frame: Any, expected_ms: int):
    if not isinstance(frame, pd.DataFrame) or frame.empty:
        return None
    timeframe_ms = frame.attrs.get("timeframe_ms")
    if timeframe_ms is not None and int(timeframe_ms) != expected_ms:
        return None
    closed = closed_entry_candles(frame)
    if len(closed) < 2:
        return None
    try:
        prev, curr = closed.iloc[-2], closed.iloc[-1]
        values = {
            "prev_mid": float(prev["kc_middle"]),
            "mid": float(curr["kc_middle"]),
            "prev_lower": float(prev["kc_lower"]),
            "lower": float(curr["kc_lower"]),
            "prev_upper": float(prev["kc_upper"]),
            "upper": float(curr["kc_upper"]),
            "prev_ma5": float(prev["ma5"]),
            "ma5": float(curr["ma5"]),
            "prev_ma15": float(prev["ma15"]),
            "ma15": float(curr["ma15"]),
            "prev_close": float(prev["close"]),
            "close": float(curr["close"]),
            "open": float(curr["open"]),
        }
        if "timestamp" in prev and "timestamp" in curr:
            values["prev_timestamp"] = float(prev["timestamp"])
            values["timestamp"] = float(curr["timestamp"])
        if not all(math.isfinite(v) and v > 0 for v in values.values()):
            return None
        history = closed.iloc[-4:]
        if len(history) == 4 and "timestamp" in history:
            timestamps = pd.to_numeric(history["timestamp"], errors="coerce").to_numpy(dtype=float)
            if (
                np.isfinite(timestamps).all()
                and np.all(np.diff(timestamps) == expected_ms)
            ):
                for alias, column in (
                    ("upper", "kc_upper"),
                    ("mid", "kc_middle"),
                    ("lower", "kc_lower"),
                    ("ma5", "ma5"),
                    ("ma15", "ma15"),
                ):
                    line_values = pd.to_numeric(
                        history[column], errors="coerce",
                    ).to_numpy(dtype=float)
                    if not np.isfinite(line_values).all() or (line_values <= 0).any():
                        return None
                    values[f"prev3_{alias}"] = float(line_values[0])
                    values[f"prev2_{alias}"] = float(line_values[1])
                    values[f"prev_{alias}"] = float(line_values[2])
                    values[alias] = float(line_values[3])
        return values
    except (KeyError, TypeError, ValueError, OverflowError, IndexError):
        return None


def summarize_htf_frames(frame_5m: Any, frame_15m: Any) -> Dict[str, Any]:
    """Create a small attrs-safe snapshot; never attach DataFrames to DataFrame.attrs."""
    return {
        "5m": _closed_pair(frame_5m, 300_000),
        "15m": _closed_pair(frame_15m, 900_000),
    }


def evaluate_5m_cycle_start_entry_window(
    frame_1m: Any, frame_5m: Any, *, side: str, quote_timestamp: Any = None,
) -> tuple[bool, str, Dict[str, Any]]:
    """Allow a confirmed 5m entry only during the first live 1m bar of its next cycle."""
    try:
        normalized_side = str(side or "").upper()
        if normalized_side not in {"LONG", "SHORT"}:
            return False, "BLOCKED_5M_ENTRY_INVALID_SIDE", {}
        if not isinstance(frame_1m, pd.DataFrame) or not isinstance(frame_5m, pd.DataFrame):
            return False, "BLOCKED_5M_ENTRY_WINDOW_DATA_INVALID", {}
        if (
            float(frame_1m.attrs.get("timeframe_ms", 0)) != 60_000
            or float(frame_5m.attrs.get("timeframe_ms", 0)) != 300_000
            or len(frame_1m) < 2
        ):
            return False, "BLOCKED_5M_ENTRY_WINDOW_DATA_INVALID", {}

        live_1m = frame_1m.iloc[-1]
        previous_1m = frame_1m.iloc[-2]
        if (
            not isinstance(live_1m.get("is_closed"), (bool, np.bool_))
            or bool(live_1m.get("is_closed"))
            or not isinstance(previous_1m.get("is_closed"), (bool, np.bool_))
            or not bool(previous_1m.get("is_closed"))
        ):
            return False, "BLOCKED_5M_ENTRY_WINDOW_DATA_INVALID", {}

        closed_5m = closed_entry_candles(frame_5m)
        direction_metrics = _closed_pair(frame_5m, 300_000)
        if closed_5m.empty or direction_metrics is None:
            return False, "BLOCKED_5M_ENTRY_WINDOW_DATA_INVALID", {}

        live_1m_ms = float(live_1m["timestamp"])
        last_5m_ms = float(closed_5m.iloc[-1]["timestamp"])
        if live_1m_ms < 1e11:
            live_1m_ms *= 1000.0
        if last_5m_ms < 1e11:
            last_5m_ms *= 1000.0
        expected_5m_start_ms = last_5m_ms + 300_000.0
        previous_mid = float(direction_metrics["prev_mid"])
        current_mid = float(direction_metrics["mid"])
        delta = current_mid - previous_mid
        values = (live_1m_ms, last_5m_ms, expected_5m_start_ms)
        if not all(math.isfinite(value) and value > 0 for value in values):
            return False, "BLOCKED_5M_ENTRY_WINDOW_DATA_INVALID", {}

        details = {
            "confirmed_5m_bar_ms": last_5m_ms,
            "entry_5m_bar_ms": expected_5m_start_ms,
            "live_1m_bar_ms": live_1m_ms,
            "confirmed_5m_direction": (
                "UP" if delta > 0 else "DOWN" if delta < 0 else "FLAT"
            ),
            "5m_mid_delta": delta,
        }
        if (
            (normalized_side == "LONG" and delta <= 0)
            or (normalized_side == "SHORT" and delta >= 0)
        ):
            return False, "BLOCKED_5M_DIRECTION_MISMATCH", details
        if live_1m_ms != expected_5m_start_ms:
            return False, "BLOCKED_5M_ENTRY_NOT_FIRST_1M_BAR", details

        if quote_timestamp is not None:
            quote_ms = float(quote_timestamp)
            if quote_ms < 1e11:
                quote_ms *= 1000.0
            if (
                not math.isfinite(quote_ms)
                or not expected_5m_start_ms <= quote_ms < expected_5m_start_ms + 60_000.0
            ):
                return False, "BLOCKED_5M_ENTRY_QUOTE_OUTSIDE_FIRST_1M", details

        return True, "PERMIT_5M_CYCLE_START_ENTRY", details
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, IndexError):
        return False, "BLOCKED_5M_ENTRY_WINDOW_DATA_INVALID", {}


def _resolve_pairs(frame: Any, frame_5m: Any = None, frame_15m: Any = None):
    attrs = getattr(frame, "attrs", {})
    summary = attrs.get("htf_trend_summary", {}) if isinstance(attrs, dict) else {}
    sources = {"5m": (frame_5m, 300_000), "15m": (frame_15m, 900_000)}
    pairs = {}
    for label, (source, expected_ms) in sources.items():
        data = _closed_pair(source, expected_ms) if source is not None else None
        if data is None and source is None and isinstance(summary, dict):
            candidate = summary.get(label)
            if isinstance(candidate, dict):
                try:
                    normalized = {key: float(value) for key, value in candidate.items()}
                    if all(math.isfinite(value) and value > 0 for value in normalized.values()):
                        data = normalized
                except (TypeError, ValueError, OverflowError):
                    data = None
        pairs[label] = data
    return pairs


def _five_line_direction(data: Dict[str, Any]) -> str:
    deltas = []
    for line, (previous_key, current_key) in _HTF_LINES.items():
        try:
            previous = float(data[previous_key])
            current = float(data[current_key])
        except (KeyError, TypeError, ValueError, OverflowError):
            return "UNKNOWN"
        if not math.isfinite(previous) or not math.isfinite(current):
            return "UNKNOWN"
        deltas.append(current - previous)
    if all(delta > 0 for delta in deltas):
        return "UPTREND"
    if all(delta < 0 for delta in deltas):
        return "DOWNTREND"
    return "MIXED"


def htf_cycle_start_evidence(
    frame: Any, side: str, frame_5m: Any = None, frame_15m: Any = None,
) -> Optional[Dict[str, Any]]:
    """Confirm a fresh primary-HTF cycle: one opposite slope, then two aligned closes."""
    side = str(side or "").upper()
    if side not in {"LONG", "SHORT"}:
        return None
    pairs = _resolve_pairs(frame, frame_5m, frame_15m)
    primary_label = "15m" if pairs.get("15m") is not None else (
        "5m" if pairs.get("5m") is not None else None
    )
    if primary_label is None:
        return None
    primary = pairs[primary_label]
    target_delta = 1 if side == "LONG" else -1
    slopes = {}
    for line, (_, current_key) in _HTF_LINES.items():
        prefix = current_key
        try:
            values = [
                float(primary[f"prev3_{prefix}"]),
                float(primary[f"prev2_{prefix}"]),
                float(primary[f"prev_{prefix}"]),
                float(primary[prefix]),
            ]
        except (KeyError, TypeError, ValueError, OverflowError):
            return None
        if not all(math.isfinite(value) and value > 0 for value in values):
            return None
        first, second, third = (
            values[1] - values[0],
            values[2] - values[1],
            values[3] - values[2],
        )
        aligned = (
            first < 0 and second > 0 and third > 0
            if target_delta > 0 else
            first > 0 and second < 0 and third < 0
        )
        if not aligned:
            return None
        slopes[line] = (first, second, third)
    return {
        "reason": "HTF_FRESH_FIVE_LINE_CYCLE_START",
        "primary_tf": primary_label,
        "side": side,
        "line_slopes": slopes,
    }


def _is_htf_early_turn_aligned(pairs: Dict[str, Any], side: str) -> bool:
    """Allow aligned closed 5m direction while 15m is neutral, unless it opposes."""
    side = str(side or "").upper()
    if side not in {"LONG", "SHORT"}:
        return False
    want_up = side == "LONG"
    p5 = pairs.get("5m")
    p15 = pairs.get("15m")
    if not isinstance(p5, dict) or not isinstance(p15, dict):
        return False
    try:
        p5_prev_mid = float(p5["prev_mid"])
        p5_mid = float(p5["mid"])
        p5_prev_ma5 = float(p5["prev_ma5"])
        p5_ma5 = float(p5["ma5"])
        p5_close = float(p5["close"])
        p15_prev_mid = float(p15["prev_mid"])
        p15_mid = float(p15["mid"])
        p15_ma5 = float(p15["ma5"])
        p15_ma15 = float(p15["ma15"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return False
    values = (
        p5_prev_mid, p5_mid, p5_prev_ma5, p5_ma5, p5_close,
        p15_prev_mid, p15_mid, p15_ma5, p15_ma15,
    )
    if not all(math.isfinite(value) and value > 0 for value in values):
        return False

    current_5m_slope = p5_mid - p5_prev_mid
    if want_up:
        aligned_5m = (
            current_5m_slope > 0
            and p5_ma5 > p5_prev_ma5
            and p5_close > p5_mid
        )
        opposing_15m = p15_mid < p15_prev_mid and p15_ma5 < p15_ma15
    else:
        aligned_5m = (
            current_5m_slope < 0
            and p5_ma5 < p5_prev_ma5
            and p5_close < p5_mid
        )
        opposing_15m = p15_mid > p15_prev_mid and p15_ma5 > p15_ma15
    return aligned_5m and not opposing_15m


def validate_htf_entry_trend(
    frame: Any, side: str, frame_5m: Any = None, frame_15m: Any = None,
    *, symbol: Any = None,
) -> tuple[bool, str, Dict[str, Any]]:
    """Require HTF state (15m/5m) to be aligned with `side` and not opposed."""
    side = str(side or "").upper()
    if side not in {"LONG", "SHORT"}:
        return False, "BLOCKED_HTF_INVALID_SIDE", {}

    attrs = getattr(frame, "attrs", {})
    if not isinstance(attrs, dict):
        attrs = {}
    resolved_5m = frame_5m if frame_5m is not None else attrs.get("df_5m")
    resolved_15m = frame_15m if frame_15m is not None else attrs.get("df_15m")
    try:
        from core.services.lobster_5m_policy import lobster_5m_policy_enabled
        lobster = lobster_5m_policy_enabled(symbol or attrs.get("symbol"))
    except ImportError:
        lobster = False

    # ── 大週期三態 CHOP 一票否決 ──────────────────────────────────────────────
    # 若大週期處於震盪 / 糾結（CHOP）狀態，不論 side 為何，直接拒絕開倉。
    _regime_state = "UNKNOWN"
    try:
        from core.gates.htf_regime_gate import classify_htf_three_state
        _regime_state, _regime_reason, _ = classify_htf_three_state(
            resolved_15m, resolved_5m, frame, symbol=symbol,
        )
        if _regime_state == "CHOP" or (lobster and _regime_state == "UNKNOWN"):
            reason_code = "NEUTRAL" if _regime_state == "NEUTRAL" else "CHOP"
            return False, f"BLOCKED_HTF_REGIME_{reason_code}: {_regime_reason}", {}
        expected_regime = "BULLISH" if side == "LONG" else "BEARISH"
        if _regime_state in {"BULLISH", "BEARISH"} and _regime_state != expected_regime:
            return False, (
                f"BLOCKED_HTF_REGIME_DIRECTION_MISMATCH:"
                f"state={_regime_state}:side={side}:{_regime_reason}"
            ), {
                "htf_regime": _regime_state,
                "expected_regime": expected_regime,
                "side": side,
            }
    except Exception as exc:
        if lobster:
            return False, f"BLOCKED_HTF_REGIME_DATA_INVALID:{type(exc).__name__}", {}
        pass  # Fail-open：Gate 資料不足時繼續下方原有邏輯
    if lobster:
        from core.services.lobster_5m_policy import evaluate_lobster_3m1m_entry

        frame_3m = attrs.get("df_3m")
        authorized_side, reason, evidence = evaluate_lobster_3m1m_entry(
            frame, frame_3m,
        )
        if authorized_side != side:
            return False, reason, evidence
        return True, reason, evidence
    # ─────────────────────────────────────────────────────────────────────────

    pairs = _resolve_pairs(frame, resolved_5m, resolved_15m)
    if any(value is None for value in pairs.values()):
        return False, "BLOCKED_HTF_TREND_DATA_UNAVAILABLE", {
            "valid_frames": [key for key, value in pairs.items() if value is not None],
        }
    want_up = side == "LONG"
    primary_label = "5m"
    primary_5m = pairs[primary_label]
    primary_delta = float(primary_5m["mid"]) - float(primary_5m["prev_mid"])
    expected_dir = "UPTREND" if want_up else "DOWNTREND"
    primary_direction = (
        "UPTREND" if primary_delta > 0 else
        "DOWNTREND" if primary_delta < 0 else "FLAT"
    )
    if (want_up and primary_delta <= 0) or (not want_up and primary_delta >= 0):
        return False, "BLOCKED_HTF_PRIMARY_5M_DIRECTION_MISMATCH", {
            "5m_direction": primary_direction,
            "5m_mid_delta": primary_delta,
            "expected_direction": expected_dir,
            "side": side,
        }
    overall_dir = htf_direction(
        frame, frame_5m=resolved_5m, frame_15m=resolved_15m,
    )
    try:
        from core.services.lobster_5m_policy import lobster_5m_policy_enabled
        lobster = lobster_5m_policy_enabled(symbol or attrs.get("symbol"))
    except ImportError:
        lobster = False
    if lobster:
        # The symbol-specific regime already confirms closed 15m EMA20 plus
        # closed 5m KC direction. Do not let the legacy five-line/EMA40
        # aggregate veto that aligned KC regime.
        overall_dir = expected_dir if _regime_state == (
            "BULLISH" if want_up else "BEARISH"
        ) else "FLAT"
    cycle_start = htf_cycle_start_evidence(
        frame, side, frame_5m=resolved_5m, frame_15m=resolved_15m,
    )
    regime_directional_fallback = False
    opposing = []
    details = {}
    for label, data in pairs.items():
        up = data["mid"] > data["prev_mid"] and data["ma5"] > data["ma15"]
        down = data["mid"] < data["prev_mid"] and data["ma5"] < data["ma15"]
        opposes = (down if want_up else up) if not lobster else False
        (opposing if opposes else []).append(label)
        five_dir = _five_line_direction(data)
        details[label] = {
            "kc_mid_slope": data["mid"] - data["prev_mid"],
            "ma5": data["ma5"], "ma15": data["ma15"],
            "five_line_direction": five_dir,
            "supports_entry": (
                (overall_dir == expected_dir) if label == primary_label
                else ((up and want_up) or (down and not want_up))
            ),
            "opposes_entry": opposes,
            "strict_directional": overall_dir == expected_dir and label == primary_label,
        }
    # 只有當整體方向明確反向（DOWNTREND 要做多 / UPTREND 要做空）時才算真正對抗趨勢。
    # 若 overall_dir == "FLAT"，代表大週期尚無明確方向，不應誤判為「反向趨勢」；
    # 若 5m 已明確轉向目標方向且 15m 已解除反向趨勢並出現轉向動能（非純水平 FLAT 震盪），
    # 允許進入下一關 MacroCandleStructureGate 審查，避免轉向第一波延誤 15~45 分鐘。
    opposite_dir = "DOWNTREND" if want_up else "UPTREND"
    if opposing and overall_dir == opposite_dir:
        return False, "BLOCKED_HTF_OPPOSING_TREND", details
    early_turn_ok = (overall_dir == "FLAT") and _is_htf_early_turn_aligned(pairs, side)
    if overall_dir == "FLAT":
        p5 = pairs.get("5m")
        regime_directional_fallback = (
            _regime_state == ("BULLISH" if want_up else "BEARISH")
            and isinstance(p5, dict)
            and (
                p5["mid"] >= p5["prev_mid"] and p5["close"] > p5["mid"]
                if want_up
                else p5["mid"] <= p5["prev_mid"] and p5["close"] < p5["mid"]
            )
        )
    if (
        overall_dir != expected_dir
        and not early_turn_ok
        and not regime_directional_fallback
    ):
        return False, "BLOCKED_HTF_NO_ALIGNED_TREND_OR_TURN", details

    try:
        from core.gates.macro_candle_structure_gate import (
            MTF_KC_DIRECTIONAL_ENTRY,
            MacroCandleStructureGate,
        )
        closed = closed_entry_candles(resolved_5m)
        if closed.empty:
            return False, "BLOCKED_MACRO_5M_CANDLE_DATA_UNAVAILABLE", details
        current = closed.iloc[-1]
        indicators = {
            "kc_upper": float(current["kc_upper"]),
            "kc_lower": float(current["kc_lower"]),
            "kc_middle": float(current["kc_middle"]),
            "ma15": float(current["ma15"]),
            "atr": float(current["atr"]),
        }
        if len(closed) >= 2:
            previous = closed.iloc[-2]
            indicators["ma15_previous"] = float(previous["ma15"])
            indicators["kc_middle_previous"] = float(previous["kc_middle"])
            indicators["ma5_current"] = float(current["ma5"])
        resolved_symbol = symbol or (getattr(frame, "attrs", {}) or {}).get("symbol")
        macro_allowed, macro_reason = MacroCandleStructureGate(
            max_bias_atr=1.2,
        ).can_open(
            side,
            current.to_dict(),
            indicators,
            symbol=resolved_symbol,
            entry_pattern="CONTINUATION",
            structure_confirmation=MTF_KC_DIRECTIONAL_ENTRY,
            structure_confirmed=True,
            # This candidate has already passed the closed 5m/15m direction
            # checks above. The legacy 0.35/0.65 KC-location veto labels most
            # normal trend pullbacks as late-chase entries, so use the dedicated
            # MTF exception while retaining MA15-bias and candle-exhaustion vetoes.
            ignore_directional_entry_kc_location=True,
        )
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return False, "BLOCKED_MACRO_CANDLE_DATA_INVALID", details
    if not macro_allowed:
        return False, "BLOCKED_MACRO_CANDLE_STRUCTURE:" + macro_reason, details
    details[primary_label]["cycle_start"] = cycle_start
    details[primary_label]["regime_directional_fallback"] = regime_directional_fallback
    return True, "PERMIT_HTF_TREND_OR_TURN", details


def htf_direction(
    frame: Any, frame_5m: Any = None, frame_15m: Any = None,
) -> str:
    """Return the 5m core direction; 15m is contextual and cannot override it."""
    pairs = _resolve_pairs(frame, frame_5m, frame_15m)
    primary = pairs.get("5m")
    if primary is None:
        return "UNKNOWN"
    try:
        middle_delta = float(primary["mid"]) - float(primary["prev_mid"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return "UNKNOWN"
    if not math.isfinite(middle_delta):
        return "UNKNOWN"
    return "UPTREND" if middle_delta > 0 else "DOWNTREND" if middle_delta < 0 else "FLAT"


def htf_frame_direction(frame: Any, timeframe: str) -> str:
    """Classify one confirmed timeframe by the exact KC middle-line delta."""
    timeframe_ms = {"5m": 300_000, "15m": 900_000}.get(str(timeframe).lower())
    if timeframe_ms is None:
        return "UNKNOWN"
    data = _closed_pair(frame, timeframe_ms)
    if data is None:
        return "UNKNOWN"
    delta = float(data["mid"]) - float(data["prev_mid"])
    if not math.isfinite(delta):
        return "UNKNOWN"
    return "UPTREND" if delta > 0 else "DOWNTREND" if delta < 0 else "FLAT"


def htf_cycle_ended_evidence(
    frame: Any, side: str, frame_5m: Any = None, frame_15m: Any = None,
) -> Optional[Dict[str, Any]]:
    """Return evidence when the HTF cycle supporting `side` has ended (flat or reversed)."""
    side = str(side or "").upper()
    if side not in {"LONG", "SHORT"}:
        return None
    pairs = _resolve_pairs(frame, frame_5m, frame_15m)
    primary_label = "5m" if pairs.get("5m") is not None else None
    if primary_label is None:
        return None
    primary = pairs[primary_label]
    overall_direction = htf_direction(frame, frame_5m, frame_15m)
    opposite_direction = "DOWNTREND" if side == "LONG" else "UPTREND"
    if overall_direction == opposite_direction:
        reason = "HTF_FIVE_LINE_REVERSAL"
        htf_state = "STATE_C_REVERSAL"
    elif overall_direction == "FLAT":
        reason = "HTF_TREND_INVALIDATED_FLAT"
        htf_state = "STATE_B_FLAT_EXIT"
    else:
        return None
    line_slopes = {
        line: float(primary[current]) - float(primary[previous])
        for line, (previous, current) in _HTF_LINES.items()
    }
    return {
        "reason": reason,
        "htf_state": htf_state,
        "primary_tf": primary_label,
        "side": side,
        "kc_middle": primary["mid"],
        "prev_kc_middle": primary["prev_mid"],
        "ma5": primary["ma5"],
        "ma15": primary["ma15"],
        "line_slopes": line_slopes,
    }


def has_htf_trend_data(
    frame: Any, frame_5m: Any = None, frame_15m: Any = None,
) -> bool:
    """Return True when both 5m and 15m closed HTF snapshots are valid."""
    pairs = _resolve_pairs(frame, frame_5m, frame_15m)
    return all(value is not None for value in pairs.values())


def htf_reversal_evidence(
    frame: Any, side: str, frame_5m: Any = None, frame_15m: Any = None,
) -> Optional[Dict[str, Any]]:
    """Return confirmed 5m KC middle-line reversal evidence for the held side."""
    side = str(side or "").upper()
    if side not in {"LONG", "SHORT"}:
        return None
    pairs = _resolve_pairs(frame, frame_5m, frame_15m)
    if pairs.get("5m") is None:
        return None
    evidence: Dict[str, Any] = {}
    data = pairs["5m"]
    if (
        (side == "LONG" and float(data["mid"]) >= float(data["prev_mid"]))
        or (side == "SHORT" and float(data["mid"]) <= float(data["prev_mid"]))
    ):
        return None
    evidence["htf_5m"] = {
        "kc_middle": data["mid"], "prev_kc_middle": data["prev_mid"],
        "ma5": data["ma5"], "ma15": data["ma15"],
        "line_slopes": {
            line: float(data[current]) - float(data[previous])
            for line, (previous, current) in _HTF_LINES.items()
        },
    }
    return evidence


def is_htf_aligned_with_position(
    frame: Any, side: str, frame_5m: Any = None, frame_15m: Any = None,
) -> bool:
    """Return True only when the 5m KC middle-line direction aligns with the position."""
    side_upper = str(side or "").upper()
    if side_upper not in {"LONG", "SHORT"}:
        return False
    direction = htf_direction(frame, frame_5m, frame_15m)
    if side_upper == "LONG" and direction == "UPTREND":
        return True
    if side_upper == "SHORT" and direction == "DOWNTREND":
        return True
    return False


def classify_htf_discipline_state(
    frame: Any,
    position_side: Optional[str] = None,
    frame_5m: Any = None,
    frame_15m: Any = None,
) -> Dict[str, Any]:
    """Classify the current market/position into the strict 4-state HTF discipline."""
    side_upper = str(position_side or "").upper()
    direction = htf_direction(frame, frame_5m, frame_15m)
    if side_upper in {"LONG", "SHORT"}:
        expected = "UPTREND" if side_upper == "LONG" else "DOWNTREND"
        opposite = "DOWNTREND" if side_upper == "LONG" else "UPTREND"
        if direction == expected:
            return {
                "state": "STATE_A",
                "action": "續抱",
                "htf_direction": direction,
                "target_side": side_upper,
            }
        if direction == opposite:
            return {
                "state": "STATE_C",
                "action": "平倉反手",
                "htf_direction": direction,
                "target_side": "SHORT" if side_upper == "LONG" else "LONG",
            }
        if direction == "FLAT":
            return {
                "state": "STATE_B",
                "action": "先平倉轉為空手觀望",
                "htf_direction": direction,
                "target_side": None,
            }
        return {
            "state": "STATE_A",
            "action": "續抱",
            "htf_direction": direction,
            "target_side": side_upper,
        }

    if direction in {"UPTREND", "DOWNTREND"}:
        candidate_side = "LONG" if direction == "UPTREND" else "SHORT"
        if htf_cycle_start_evidence(frame, candidate_side, frame_5m=frame_5m, frame_15m=frame_15m) is not None:
            return {
                "state": "STATE_D",
                "action": "新開倉",
                "htf_direction": direction,
                "target_side": candidate_side,
            }
    return {
        "state": "STATE_D",
        "action": "空手觀望",
        "htf_direction": direction,
        "target_side": None,
    }


def evaluate_htf_only_entry(
    frame: Any,
    *,
    frame_5m: Any = None,
    frame_15m: Any = None,
    quote: float = 0.0,
    quote_timestamp: Any = None,
    symbol: Any = None,
) -> tuple[Optional[str], str, Dict[str, Any]]:
    """純大週期 (5m/15m) 開倉評估：只有在偵測到大週期趨勢啟動或明確方向時才授權開倉。

    完全不依賴 1m/3m 小週期開倉訊號，大週期資料不足或處於 CHOP/FLAT 無轉向時一律回傳 None。
    """
    attrs = getattr(frame, "attrs", {}) if frame is not None else {}
    if not isinstance(attrs, dict):
        attrs = {}
    resolved_5m = frame_5m if frame_5m is not None else attrs.get("df_5m")
    resolved_15m = frame_15m if frame_15m is not None else attrs.get("df_15m")
    resolved_3m = attrs.get("df_3m")

    # LOBSTER entry authority uses only completed 3m/1m KC midlines.
    try:
        from core.services.lobster_5m_policy import lobster_5m_policy_enabled
        is_lobster = lobster_5m_policy_enabled(symbol or attrs.get("symbol"))
    except ImportError:
        is_lobster = False
    if is_lobster:
        from core.services.lobster_5m_policy import evaluate_lobster_3m1m_entry
        side, reason, evidence = evaluate_lobster_3m1m_entry(
            frame,
            resolved_3m,
            quote,
            quote_timestamp=quote_timestamp,
        )
        return side, reason, {
            **evidence,
            "trigger_tag": "LOBSTER_3M1M_KC_MIDLINE",
        }
    if not has_htf_trend_data(frame, frame_5m=resolved_5m, frame_15m=resolved_15m):
        return None, "BLOCKED_HTF_DATA_UNAVAILABLE", {}

    pairs = _resolve_pairs(frame, resolved_5m, resolved_15m)
    p5 = pairs.get("5m")
    overall_dir = htf_direction(frame, frame_5m=resolved_5m, frame_15m=resolved_15m)

    regime_state = "UNKNOWN"
    regime_reason = ""
    early_turn_side = None
    try:
        from core.services.lobster_5m_policy import lobster_5m_policy_enabled
        lobster = lobster_5m_policy_enabled(symbol)
    except ImportError:
        lobster = False
    try:
        from core.gates.htf_regime_gate import (
            classify_htf_three_state,
            evaluate_htf_regime_entry_gate,
        )
        regime_state, regime_reason, _ = classify_htf_three_state(
            resolved_15m, resolved_5m, frame, symbol=symbol,
        )
        if lobster and regime_state == "NEUTRAL":
            early_pairs = _resolve_pairs(frame, resolved_5m, resolved_15m)
            if _is_htf_early_turn_aligned(early_pairs, "LONG"):
                early_turn_side = "LONG"
            elif _is_htf_early_turn_aligned(early_pairs, "SHORT"):
                early_turn_side = "SHORT"
        if regime_state in ("CHOP", "UNKNOWN") or (
            lobster and regime_state == "NEUTRAL" and early_turn_side is None
        ):
            return None, f"BLOCKED_HTF_REGIME_{regime_state}:{regime_reason}", {
                "htf_direction": overall_dir,
                "regime_state": regime_state,
            }
    except ImportError:
        evaluate_htf_regime_entry_gate = None

    cand_side: Optional[str] = None
    trigger_tag = ""
    if lobster and regime_state in {"BULLISH", "BEARISH"}:
        cand_side = "LONG" if regime_state == "BULLISH" else "SHORT"
        trigger_tag = f"HTF_REGIME_{regime_state}_5M_ALIGNED"
    elif lobster and early_turn_side in {"LONG", "SHORT"}:
        cand_side = early_turn_side
        trigger_tag = f"HTF_NEUTRAL_15M_5M_ALIGNED_{cand_side}"
    elif overall_dir == "UPTREND":
        cand_side = "LONG"
        trigger_tag = "HTF_UPTREND"
    elif overall_dir == "DOWNTREND":
        cand_side = "SHORT"
        trigger_tag = "HTF_DOWNTREND"
    elif overall_dir == "FLAT":
        if _is_htf_early_turn_aligned(pairs, "LONG"):
            cand_side = "LONG"
            trigger_tag = "HTF_5M_ALIGNED_LONG"
        elif _is_htf_early_turn_aligned(pairs, "SHORT"):
            cand_side = "SHORT"
            trigger_tag = "HTF_5M_ALIGNED_SHORT"
        elif (
            regime_state == "BULLISH"
            and isinstance(p5, dict)
            and p5["mid"] >= p5["prev_mid"]
            and p5["close"] > p5["mid"]
        ):
            cand_side = "LONG"
            trigger_tag = "HTF_REGIME_BULLISH_5M_ALIGNED"
        elif (
            regime_state == "BEARISH"
            and isinstance(p5, dict)
            and p5["mid"] <= p5["prev_mid"]
            and p5["close"] < p5["mid"]
        ):
            cand_side = "SHORT"
            trigger_tag = "HTF_REGIME_BEARISH_5M_ALIGNED"

    if cand_side is None:
        return None, f"BLOCKED_HTF_NO_CYCLE_START(dir={overall_dir},regime={regime_state})", {
            "htf_direction": overall_dir,
            "regime_state": regime_state,
        }

    if evaluate_htf_regime_entry_gate is not None:
        rg_ok, rg_reason, rg_det = evaluate_htf_regime_entry_gate(
            side=cand_side,
            df_15m=resolved_15m,
            df_5m=resolved_5m,
            df_1m=frame,
            current_price=float(quote or 0.0),
            symbol=symbol,
            current_price_timestamp=quote_timestamp,
        )
        if not rg_ok:
            return None, rg_reason, rg_det

    htf_ok, htf_reason, htf_det = validate_htf_entry_trend(
        frame, cand_side, frame_5m=resolved_5m, frame_15m=resolved_15m, symbol=symbol,
    )
    if not htf_ok:
        return None, htf_reason, htf_det

    return cand_side, f"{trigger_tag}:{htf_reason}", {
        "htf_direction": overall_dir,
        "regime_state": regime_state,
        "trigger_tag": trigger_tag,
        **(htf_det if isinstance(htf_det, dict) else {}),
    }
