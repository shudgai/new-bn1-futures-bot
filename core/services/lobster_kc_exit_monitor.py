"""Closed-candle 1m KC exit monitor for the Lobster 8006 position policy."""

from __future__ import annotations

import logging
import math
import time
from typing import Any

import pandas as pd


logger = logging.getLogger(__name__)

LOBSTER_EXIT_STATE_KEY = "lobster_1m_kc_exit_state_v1"
LOBSTER_LIVE_EXIT_STATE_KEY = "lobster_intrabar_exit_state_v1"

EXIT_REASONS = {
    "INTRABAR_SPIKE": "EXIT_BY_LOBSTER_INTRABAR_2ATR_SPIKE",
    "PEAK_RETRACE": "EXIT_BY_LOBSTER_PEAK_RETRACE_22ATR",
    "LONG_BODY": "EXIT_BY_LOBSTER_1M_KC_LONG_BODY_FAST",
    "MEDIUM_2BAR": "EXIT_BY_LOBSTER_1M_KC_MEDIUM_2BAR",
    "SMALL_3BAR": "EXIT_BY_LOBSTER_1M_KC_SMALL_3BAR",
    "3M_MIDLINE": "EXIT_BY_LOBSTER_3M_KC_MIDLINE_BREAK",
}

_PATH_LABELS = {
    EXIT_REASONS["INTRABAR_SPIKE"]: "盤中插針瞬殺",
    EXIT_REASONS["PEAK_RETRACE"]: "跨分鐘浮盈回吐",
    EXIT_REASONS["LONG_BODY"]: "長K快平",
    EXIT_REASONS["MEDIUM_2BAR"]: "中K連2平倉",
    EXIT_REASONS["SMALL_3BAR"]: "小K觀察超時",
    EXIT_REASONS["3M_MIDLINE"]: "破3M中軌平倉",
}

_LIVE_EXIT_REASONS = frozenset({
    EXIT_REASONS["INTRABAR_SPIKE"],
    EXIT_REASONS["PEAK_RETRACE"],
})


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


def _quote_is_fresh(frame: Any, now_ms: Any) -> tuple[bool, int | None]:
    attrs = getattr(frame, "attrs", {}) or {}
    timestamp = _milliseconds(
        now_ms or (attrs.get("snapshot_ms") if isinstance(attrs, dict) else None)
    )
    if timestamp is None:
        return False, None
    age_ms = int(time.time() * 1000) - timestamp
    return 0 <= age_ms <= 3_000, timestamp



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


def _closed_middle_slope(frame: Any, interval_ms: int) -> str | None:
    closed = _closed_frame(frame, interval_ms)
    if len(closed) < 2:
        return None
    try:
        current = float(closed.iloc[-1]["kc_middle"])
        previous = float(closed.iloc[-2]["kc_middle"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    if not all(math.isfinite(value) and value > 0 for value in (current, previous)):
        return None
    if current > previous:
        return "UP"
    if current < previous:
        return "DOWN"
    return "FLAT"


def _all_holding_trends_align(
    frame_1m: Any,
    frame_3m: Any,
    side: str,
) -> bool:
    """Suppress 1.2 ATR opposite-bar fast exit only when every available macro trend agrees."""
    attrs = getattr(frame_1m, "attrs", {}) or {}
    frame_5m = attrs.get("df_5m") if isinstance(attrs, dict) else None
    frame_15m = attrs.get("df_15m") if isinstance(attrs, dict) else None
    if frame_3m is None:
        frame_3m = attrs.get("df_3m") if isinstance(attrs, dict) else None
    if frame_3m is None or frame_5m is None or frame_15m is None:
        return False

    slopes = (
        _closed_middle_slope(frame_1m, 60_000),
        _closed_middle_slope(frame_3m, 180_000),
        _closed_middle_slope(frame_5m, 300_000),
        _closed_middle_slope(frame_15m, 900_000),
    )
    if any(slope is None or slope == "FLAT" for slope in slopes):
        return False

    aligned = "DOWN" if str(side).upper() == "SHORT" else "UP"
    return all(slope == aligned for slope in slopes)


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


def _position_identity(position_data: dict[str, Any]) -> str:
    return str(
        position_data.get("position_uid")
        or position_data.get("position_id")
        or position_data.get("open_timestamp_ms")
        or position_data.get("open_timestamp")
        or ""
    )


def _evidence(state: dict[str, Any], reason: str) -> dict[str, Any]:
    return {
        "reason": reason,
        "path": _PATH_LABELS[reason],
        "body_atr": state.get("last_body_atr"),
        "bar_close_time_ms": state.get("last_close_time_ms"),
        "observation_count": int(state.get("count") or 0),
        "observation_kind": state.get("kind") or "",
    }


def evaluate_lobster_intrabar_exit(
    frame_1m: Any,
    side: str,
    position: Any,
    current_price: Any,
    *,
    now_ms: Any = None,
) -> dict[str, Any] | None:
    """Evaluate live 1m safety exits using only closed-bar ATR."""
    side_upper = str(side or "").upper()
    if side_upper not in {"LONG", "SHORT"} or position is None:
        return None
    try:
        fresh, quote_time_ms = _quote_is_fresh(frame_1m, now_ms)
        if not fresh or quote_time_ms is None:
            return None
        import pandas as pd

        if not isinstance(frame_1m, pd.DataFrame) or frame_1m.empty:
            return None
        position_data = _position_data(position)
        extra = position_data.get("extra")
        if not isinstance(extra, dict):
            extra = {}
            position_data["extra"] = extra
        state = extra.get(LOBSTER_LIVE_EXIT_STATE_KEY)
        position_id = _position_identity(position_data)
        if (
            not isinstance(state, dict)
            or state.get("side") != side_upper
            or state.get("position_id") != position_id
        ):
            state = {
                "version": 1,
                "side": side_upper,
                "position_id": position_id,
                "pending_reason": "",
                "entry_price": None,
                "highest_price": None,
                "lowest_price": None,
                "last_body_atr": None,
                "last_body_pct": None,
                "quote_timestamp_ms": None,
            }
            extra[LOBSTER_LIVE_EXIT_STATE_KEY] = state
        pending_reason = str(state.get("pending_reason") or "")
        if pending_reason in _LIVE_EXIT_REASONS:
            return {
                "reason": pending_reason,
                "path": _PATH_LABELS[pending_reason],
                "body_atr": state.get("last_body_atr"),
                "body_pct": state.get("last_body_pct"),
                "quote_timestamp_ms": state.get("quote_timestamp_ms"),
                "highest_price": state.get("highest_price"),
                "lowest_price": state.get("lowest_price"),
            }

        closed = _closed_frame(frame_1m, 60_000)
        if len(closed) < 15:
            return None
        atr = _atr14(closed)
        if atr is None:
            return None
        entry_price = float(position_data.get("entry_price") or 0.0)
        price = float(current_price)
        if not all(math.isfinite(value) and value > 0 for value in (entry_price, price)):
            return None
        state["entry_price"] = entry_price

        highest = float(
            state.get("highest_price") or extra.get("highest_price") or entry_price
        )
        lowest = float(
            state.get("lowest_price") or extra.get("lowest_price") or entry_price
        )
        highest = max(highest, entry_price, price)
        lowest = min(lowest, entry_price, price)
        state.update({"highest_price": highest, "lowest_price": lowest})
        extra["highest_price"] = max(
            float(extra.get("highest_price") or entry_price), highest,
        )
        extra["lowest_price"] = min(
            float(extra.get("lowest_price") or entry_price), lowest,
        )

        live = frame_1m.iloc[-1]
        if bool(live.get("is_closed", True)):
            return None
        live_values = _valid_bar(live)
        if live_values is None:
            return None
        live_open_ms = _milliseconds(live.get("timestamp"))
        if (
            live_open_ms is None
            or live_open_ms // 60_000 != quote_time_ms // 60_000
        ):
            return None
        opened = live_values[0]
        open_timestamp_ms = _milliseconds(
            position_data.get("open_timestamp_ms")
            or position_data.get("open_timestamp")
            or position_data.get("entry_timestamp")
            or position_data.get("entry_kline_open_time")
        )
        if open_timestamp_ms is None or live_open_ms < open_timestamp_ms // 60_000 * 60_000:
            return None

        adverse_body = opened - price if side_upper == "LONG" else price - opened
        body_pct = adverse_body / opened
        if (
            adverse_body >= 2.0 * atr
            and body_pct >= 0.005
            and ((side_upper == "LONG" and price < opened)
                 or (side_upper == "SHORT" and price > opened))
        ):
            reason = EXIT_REASONS["INTRABAR_SPIKE"]
        else:
            peak_move_pct = (
                (highest - entry_price) / entry_price
                if side_upper == "LONG"
                else (entry_price - lowest) / entry_price
            )
            retrace = highest - price if side_upper == "LONG" else price - lowest
            retrace_pct = retrace / highest if side_upper == "LONG" else retrace / lowest
            reason = (
                EXIT_REASONS["PEAK_RETRACE"]
                if peak_move_pct >= 0.005
                and retrace >= 2.2 * atr
                and retrace_pct >= 0.006
                else ""
            )

        if not reason:
            state["quote_timestamp_ms"] = quote_time_ms
            return None

        evidence_body = (
            adverse_body
            if reason == EXIT_REASONS["INTRABAR_SPIKE"]
            else retrace
        )
        evidence_body_pct = (
            body_pct
            if reason == EXIT_REASONS["INTRABAR_SPIKE"]
            else retrace_pct
        )
        state.update({
            "pending_reason": reason,
            "last_body_atr": round(evidence_body / atr, 4),
            "last_body_pct": round(evidence_body_pct, 6),
            "quote_timestamp_ms": quote_time_ms,
            "last_path": _PATH_LABELS[reason],
            "trigger_price": price,
            "atr": atr,
        })
        evidence = {
            "reason": reason,
            "path": _PATH_LABELS[reason],
            "body_atr": state["last_body_atr"],
            "body_pct": state["last_body_pct"],
            "quote_timestamp_ms": quote_time_ms,
            "highest_price": highest,
            "lowest_price": lowest,
            "atr": atr,
            "trigger_price": price,
        }
        logger.warning(
            "LOBSTER_EXIT_PATH side=%s path=%s body_atr=%.4f body_pct=%.6f "
            "price=%.12g quote_timestamp_ms=%s",
            side_upper, _PATH_LABELS[reason], evidence_body / atr, evidence_body_pct,
            price, quote_time_ms,
        )
        return evidence
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, IndexError):
        logger.exception("LOBSTER_INTRABAR_EXIT_EVALUATION_FAILED side=%s", side_upper)
        return None


def evaluate_lobster_kc_exit(
    frame_1m: Any,
    side: str,
    position: Any,
    *,
    frame_3m: Any = None,
    now_ms: Any = None,
) -> dict[str, Any] | None:
    """Evaluate one newly closed 1m bar and persist its observation state."""
    side_upper = str(side or "").upper()
    if side_upper not in {"LONG", "SHORT"} or position is None:
        return None
    try:
        position_data = _position_data(position)
        extra = position_data.get("extra")
        existing_state = (
            extra.get(LOBSTER_EXIT_STATE_KEY)
            if isinstance(extra, dict) else None
        )
        pending_reason = (
            str(existing_state.get("pending_reason") or "")
            if isinstance(existing_state, dict) else ""
        )
        holding_trends_aligned = _all_holding_trends_align(
            frame_1m,
            frame_3m,
            side_upper,
        )
        if holding_trends_aligned and isinstance(existing_state, dict):
            existing_state.update({
                "pending_reason": "",
                "last_path": "HOLD_ALL_TRENDS_ALIGNED",
            })
        if pending_reason in _PATH_LABELS:
            if not holding_trends_aligned:
                return _evidence(existing_state, pending_reason)

        fresh, _ = _quote_is_fresh(frame_1m, now_ms)
        if not fresh:
            return None
        state = _state_for(position_data, side_upper)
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
        body = abs(close - opened)
        body_atr = body / atr
        adverse_color = close < opened if side_upper == "LONG" else close > opened
        doji = close == opened
        safe_side = close >= middle if side_upper == "LONG" else close <= middle
        precondition = close < middle if side_upper == "LONG" else close > middle

        state["last_close_time_ms"] = close_time_ms
        state["last_body_atr"] = round(body_atr, 4)
        state["last_close"] = close
        state["last_kc_middle"] = middle

        body_pct = body / opened
        if (
            precondition and adverse_color and body_atr >= 1.2
            and body_pct >= 0.003
            and not holding_trends_aligned
        ):
            reason = EXIT_REASONS["LONG_BODY"]
            state.update({
                "active": True,
                "pending_reason": reason,
                "last_path": _PATH_LABELS[reason],
                "last_body_pct": round(body_pct, 6),
            })
            logger.info(
                "LOBSTER_EXIT_PATH side=%s path=%s body_atr=%.4f close_time_ms=%s",
                side_upper, _PATH_LABELS[reason], body_atr, close_time_ms,
            )
            return _evidence(state, reason)

        if holding_trends_aligned:
            state.update({
                "active": False,
                "count": 0,
                "kind": "",
                "last_path": "HOLD_ALL_TRENDS_ALIGNED",
            })
            return None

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

    live_state = state.get(LOBSTER_LIVE_EXIT_STATE_KEY)
    if isinstance(live_state, dict):
        live_reason = str(live_state.get("pending_reason") or "")
        if live_reason in _LIVE_EXIT_REASONS:
            ratio = live_state.get("last_body_atr")
            ratio_text = f" ({float(ratio):.1f}x ATR)" if ratio is not None else ""
            return {
                "status": "EXIT_PENDING",
                "reason": live_reason,
                "body_atr": ratio,
                "label": f"觸發平倉：{_PATH_LABELS[live_reason]}{ratio_text} 立即平倉",
            }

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
