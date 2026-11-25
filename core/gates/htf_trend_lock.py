"""Closed-candle 5m/15m trend checks shared by entry and exit gates."""

import math
from typing import Any, Dict, Optional

import pandas as pd

from core.services.candle_data import closed_entry_candles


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
            "ma5": float(curr["ma5"]),
            "ma15": float(curr["ma15"]),
            "prev_close": float(prev["close"]),
            "close": float(curr["close"]),
            "open": float(curr["open"]),
        }
        if not all(math.isfinite(v) and v > 0 for v in values.values()):
            return None
        return values
    except (KeyError, TypeError, ValueError, OverflowError, IndexError):
        return None


def summarize_htf_frames(frame_5m: Any, frame_15m: Any) -> Dict[str, Any]:
    """Create a small attrs-safe snapshot; never attach DataFrames to DataFrame.attrs."""
    return {
        "5m": _closed_pair(frame_5m, 300_000),
        "15m": _closed_pair(frame_15m, 900_000),
    }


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


def validate_htf_entry_trend(
    frame: Any, side: str, frame_5m: Any = None, frame_15m: Any = None,
) -> tuple[bool, str, Dict[str, Any]]:
    """Require at least one aligned/turning HTF and reject opposing trend evidence."""
    side = str(side or "").upper()
    if side not in {"LONG", "SHORT"}:
        return False, "BLOCKED_HTF_INVALID_SIDE", {}
    pairs = _resolve_pairs(frame, frame_5m, frame_15m)
    if any(value is None for value in pairs.values()):
        return False, "BLOCKED_HTF_TREND_DATA_UNAVAILABLE", {
            "valid_frames": [key for key, value in pairs.items() if value is not None],
        }
    want_up = side == "LONG"
    aligned, opposing = [], []
    details = {}
    for label, data in pairs.items():
        up = data["mid"] > data["prev_mid"] and data["ma5"] > data["ma15"]
        down = data["mid"] < data["prev_mid"] and data["ma5"] < data["ma15"]
        # Reversal confirmation is based on the closed HTF middle-band slope
        # and MA5/MA15 alignment. Requiring the HTF candle color or outer rail
        # to turn as well delayed exits after both HTF midlines had reversed.
        turn_up = data["mid"] >= data["prev_mid"] and data["ma5"] >= data["ma15"]
        turn_down = data["mid"] <= data["prev_mid"] and data["ma5"] <= data["ma15"]
        supports = (up or turn_up) if want_up else (down or turn_down)
        opposes = down if want_up else up
        (aligned if supports else []).append(label)
        (opposing if opposes else []).append(label)
        details[label] = {
            "kc_mid_slope": data["mid"] - data["prev_mid"],
            "ma5": data["ma5"], "ma15": data["ma15"],
            "supports_entry": supports, "opposes_entry": opposes,
        }
    if opposing:
        return False, "BLOCKED_HTF_OPPOSING_TREND", details
    if not aligned:
        return False, "BLOCKED_HTF_NO_ALIGNED_TREND_OR_TURN", details
    return True, "PERMIT_HTF_TREND_OR_TURN", details


def has_htf_trend_data(
    frame: Any, frame_5m: Any = None, frame_15m: Any = None,
) -> bool:
    """Return True when both 5m and 15m closed HTF snapshots are valid."""
    pairs = _resolve_pairs(frame, frame_5m, frame_15m)
    return all(value is not None for value in pairs.values())


def htf_reversal_evidence(
    frame: Any, side: str, frame_5m: Any = None, frame_15m: Any = None,
) -> Optional[Dict[str, Any]]:
    """Require both 5m and 15m KC middle and MA5/MA15 to reverse the position."""
    side = str(side or "").upper()
    if side not in {"LONG", "SHORT"}:
        return None
    pairs = _resolve_pairs(frame, frame_5m, frame_15m)
    if any(value is None for value in pairs.values()):
        return None
    evidence: Dict[str, Any] = {}
    for label, data in pairs.items():
        reversed_now = (
            data["mid"] <= data["prev_mid"] and data["ma5"] <= data["ma15"]
            if side == "LONG" else
            data["mid"] >= data["prev_mid"] and data["ma5"] >= data["ma15"]
        )
        if not reversed_now:
            return None
        evidence[f"htf_{label}"] = {
            "kc_middle": data["mid"], "prev_kc_middle": data["prev_mid"],
            "ma5": data["ma5"], "ma15": data["ma15"],
        }
    return evidence
