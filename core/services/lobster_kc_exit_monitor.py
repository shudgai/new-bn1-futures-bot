"""Closed-candle 1m KC exit monitor for the Lobster 8006 position policy."""

from __future__ import annotations

import logging
import math
from typing import Any

import pandas as pd


logger = logging.getLogger(__name__)

LOBSTER_EXIT_STATE_KEY = "lobster_1m_kc_exit_state_v1"

EXIT_REASONS = {
    "LONG_BODY": "EXIT_BY_LOBSTER_1M_KC_LONG_BODY_FAST",
    "MEDIUM_2BAR": "EXIT_BY_LOBSTER_1M_KC_MEDIUM_2BAR",
    "SMALL_3BAR": "EXIT_BY_LOBSTER_1M_KC_SMALL_3BAR",
    "3M_MIDLINE": "EXIT_BY_LOBSTER_3M_KC_MIDLINE_BREAK",
}

_PATH_LABELS = {
    EXIT_REASONS["LONG_BODY"]: "長K快平",
    EXIT_REASONS["MEDIUM_2BAR"]: "中K連2平倉",
    EXIT_REASONS["SMALL_3BAR"]: "小K觀察超時",
    EXIT_REASONS["3M_MIDLINE"]: "破3M中軌平倉",
}


def _position_data(position: Any) -> dict[str, Any]:
    if isinstance(position, dict):
        return position
    if callable(getattr(position, "to_dict", None)):
        data = position.to_dict()
        extra = getattr(position, "extra", None)
        if isinstance(extra, dict):
            data["extra"] = extra
        return data
    return vars(position)


def _milliseconds(value: Any) -> int | None:
    try:
        stamp = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(stamp) or stamp <= 0:
        return None
    return int(stamp * 1000.0 if stamp < 1e11 else stamp)


def _closed_frame(frame: Any, interval_ms: int) -> pd.DataFrame:
    from core.services.candle_data import closed_entry_candles

    if not isinstance(frame, pd.DataFrame) or frame.empty:
        return pd.DataFrame()
    attrs = getattr(frame, "attrs", {}) or {}
    timeframe_ms = attrs.get("timeframe_ms") if isinstance(attrs, dict) else None
    if timeframe_ms is not None:
        try:
            if float(timeframe_ms) != interval_ms:
                return pd.DataFrame()
        except (TypeError, ValueError, OverflowError):
            return pd.DataFrame()
    closed = closed_entry_candles(frame)
    required = {"timestamp", "open", "high", "low", "close", "kc_middle"}
    if len(closed) < 2 or not required.issubset(closed.columns):
        return pd.DataFrame()
    stamps = pd.to_numeric(closed["timestamp"], errors="coerce")
    stamps_ms = stamps.where(stamps >= 1e11, stamps * 1000.0)
    if (
        stamps_ms.isna().any()
        or (stamps_ms <= 0).any()
        or (stamps_ms.diff().iloc[1:] != interval_ms).any()
    ):
        return pd.DataFrame()
    return closed.assign(_timestamp_ms=stamps_ms)


def _valid_bar(row: Any) -> tuple[float, float, float, float, float] | None:
    try:
        values = tuple(
            float(row[key])
            for key in ("open", "high", "low", "close", "kc_middle")
        )
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    if (
        not all(math.isfinite(value) and value > 0 for value in values)
        or values[2] > min(values[0], values[3])
        or values[1] < max(values[0], values[3])
    ):
        return None
    return values


def _atr14(closed: pd.DataFrame) -> float | None:
    try:
        high = pd.to_numeric(closed["high"], errors="coerce")
        low = pd.to_numeric(closed["low"], errors="coerce")
        close = pd.to_numeric(closed["close"], errors="coerce")
        previous_close = close.shift(1)
        true_range = pd.concat(
            (high - low, (high - previous_close).abs(), (low - previous_close).abs()),
            axis=1,
        ).max(axis=1)
        value = float(true_range.rolling(14, min_periods=14).mean().iloc[-1])
        return value if math.isfinite(value) and value > 0 else None
    except (KeyError, TypeError, ValueError, OverflowError, IndexError):
        return None


def _state_for(position_data: dict[str, Any], side: str) -> dict[str, Any]:
    extra = position_data.get("extra")
    if not isinstance(extra, dict):
        extra = {}
        position_data["extra"] = extra
    state = extra.get(LOBSTER_EXIT_STATE_KEY)
    if not isinstance(state, dict):
        state = {}
    position_id = str(
        position_data.get("position_uid")
        or position_data.get("position_id")
        or position_data.get("open_timestamp_ms")
        or position_data.get("open_timestamp")
        or ""
    )
    if state.get("side") != side or state.get("position_id") != position_id:
        state = {
            "version": 1,
            "side": side,
            "position_id": position_id,
            "active": False,
            "count": 0,
            "kind": "",
            "last_close_time_ms": 0,
            "pending_reason": "",
            "last_path": "",
            "last_body_atr": None,
        }
    extra[LOBSTER_EXIT_STATE_KEY] = state
    return state


def _evidence(state: dict[str, Any], reason: str) -> dict[str, Any]:
    return {
        "reason": reason,
        "path": _PATH_LABELS[reason],
        "body_atr": state.get("last_body_atr"),
        "bar_close_time_ms": state.get("last_close_time_ms"),
        "observation_count": int(state.get("count") or 0),
        "observation_kind": state.get("kind") or "",
    }


def evaluate_lobster_kc_exit(
    frame_1m: Any,
    side: str,
    position: Any,
    *,
    frame_3m: Any = None,
) -> dict[str, Any] | None:
    """Evaluate one newly closed 1m bar and persist its observation state."""
    side_upper = str(side or "").upper()
    if side_upper not in {"LONG", "SHORT"} or position is None:
        return None
    try:
        position_data = _position_data(position)
        state = _state_for(position_data, side_upper)
        pending_reason = str(state.get("pending_reason") or "")
        if pending_reason in _PATH_LABELS:
            return _evidence(state, pending_reason)

        closed = _closed_frame(frame_1m, 60_000)
        if len(closed) < 15:
            return None
        current = closed.iloc[-1]
        previous = closed.iloc[-2]
        current_values = _valid_bar(current)
        previous_values = _valid_bar(previous)
        atr = _atr14(closed)
        if current_values is None or previous_values is None or atr is None:
            return None

        opened_at = _milliseconds(
            position_data.get("open_timestamp_ms")
            or position_data.get("open_timestamp")
            or position_data.get("entry_timestamp")
            or position_data.get("entry_kline_open_time")
        )
        close_time_ms = int(current["_timestamp_ms"]) + 60_000
        if opened_at is None or close_time_ms <= opened_at:
            return None
        if close_time_ms <= int(state.get("last_close_time_ms") or 0):
            return None

        opened, high, low, close, middle = current_values
        previous_middle = previous_values[4]
        body = abs(close - opened)
        body_atr = body / atr
        adverse_color = close < opened if side_upper == "LONG" else close > opened
        doji = close == opened
        safe_side = close >= middle if side_upper == "LONG" else close <= middle
        adverse_slope = (
            middle < previous_middle if side_upper == "LONG"
            else middle > previous_middle
        )
        precondition = adverse_slope or not safe_side

        state["last_close_time_ms"] = close_time_ms
        state["last_body_atr"] = round(body_atr, 4)
        state["last_close"] = close
        state["last_kc_middle"] = middle

        if precondition and adverse_color and body_atr >= 1.2:
            reason = EXIT_REASONS["LONG_BODY"]
            state.update({
                "active": True,
                "pending_reason": reason,
                "last_path": _PATH_LABELS[reason],
            })
            logger.info(
                "LOBSTER_EXIT_PATH side=%s path=%s body_atr=%.4f close_time_ms=%s",
                side_upper, _PATH_LABELS[reason], body_atr, close_time_ms,
            )
            return _evidence(state, reason)

        if safe_side:
            was_active = bool(state.get("active"))
            state.update({"active": False, "count": 0, "kind": ""})
            state["last_path"] = "1M_KC_MIDLINE_HOLD"
            if was_active:
                logger.info(
                    "LOBSTER_EXIT_PATH side=%s path=觀察解除_收盤回到安全側 body_atr=%.4f close_time_ms=%s",
                    side_upper, body_atr, close_time_ms,
                )
            return None

        if not precondition and not state.get("active"):
            return None
        state["active"] = True

        if adverse_color:
            kind = "MEDIUM" if body_atr >= 0.6 else "SMALL"
        elif doji:
            kind = "SMALL"
        else:
            kind = ""

        if not kind:
            state.update({"count": 0, "kind": ""})
        elif state.get("kind") == kind:
            state["count"] = int(state.get("count") or 0) + 1
        else:
            state.update({"kind": kind, "count": 1})

        if kind == "MEDIUM" and int(state["count"]) >= 2:
            reason = EXIT_REASONS["MEDIUM_2BAR"]
        elif kind == "SMALL" and int(state["count"]) >= 3:
            reason = EXIT_REASONS["SMALL_3BAR"]
        else:
            reason = ""

        if not reason and _three_minute_midline_broken(
            frame_3m, side_upper, close_time_ms,
        ):
            reason = EXIT_REASONS["3M_MIDLINE"]

        if reason:
            state.update({
                "pending_reason": reason,
                "last_path": _PATH_LABELS[reason],
            })
            logger.info(
                "LOBSTER_EXIT_PATH side=%s path=%s body_atr=%.4f close_time_ms=%s count=%s",
                side_upper, _PATH_LABELS[reason], body_atr, close_time_ms,
                int(state.get("count") or 0),
            )
            return _evidence(state, reason)

        logger.info(
            "LOBSTER_EXIT_PATH side=%s path=觀察中_%s count=%s body_atr=%.4f close_time_ms=%s",
            side_upper, kind or "等待反向K", int(state.get("count") or 0),
            body_atr, close_time_ms,
        )
        return None
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, IndexError):
        logger.exception("LOBSTER_EXIT_MONITOR_EVALUATION_FAILED side=%s", side_upper)
        return None


def _three_minute_midline_broken(
    frame_3m: Any, side: str, one_minute_close_time_ms: int,
) -> bool:
    closed = _closed_frame(frame_3m, 180_000)
    if closed.empty:
        return False
    row = closed.iloc[-1]
    values = _valid_bar(row)
    if values is None:
        return False
    close_time_ms = int(row["_timestamp_ms"]) + 180_000
    if close_time_ms > one_minute_close_time_ms:
        return False
    close, middle = values[3], values[4]
    return close < middle if side == "LONG" else close > middle


def exit_monitor_status(state: Any, *, has_position: bool) -> dict[str, Any]:
    """Return a display-safe status for the dashboard."""
    if not has_position:
        return {"status": "FLAT", "label": "無持倉"}
    if not isinstance(state, dict):
        return {"status": "PROTECTING", "label": "1M KC中軌：趨勢保護中"}

    reason = str(state.get("pending_reason") or "")
    if reason in _PATH_LABELS:
        ratio = state.get("last_body_atr")
        ratio_text = f" ({float(ratio):.1f}x ATR)" if ratio is not None else ""
        return {
            "status": "EXIT_PENDING",
            "reason": reason,
            "body_atr": ratio,
            "label": f"觸發平倉：{_PATH_LABELS[reason]}{ratio_text} 立即平倉",
        }

    if state.get("active"):
        kind = str(state.get("kind") or "")
        count = int(state.get("count") or 0)
        threshold = 2 if kind == "MEDIUM" else 3 if kind == "SMALL" else 0
        kind_label = {"MEDIUM": "中K", "SMALL": "小K"}.get(kind, "KC中軌")
        counter = f" ({count}/{threshold})" if threshold else ""
        return {
            "status": "OBSERVING",
            "kind": kind,
            "count": count,
            "threshold": threshold,
            "label": f"1M{kind_label}觀察中{counter}：未破 3M中軌，等待轉回",
        }
    return {"status": "PROTECTING", "label": "1M KC中軌：趨勢保護中"}
