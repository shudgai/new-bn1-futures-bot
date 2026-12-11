"""Ordered, evidence-backed priority exits for live positions."""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Mapping
from typing import Any, Callable

import numpy as np
import pandas as pd


ABNORMAL_SINGLE_ATR_MULT = 1.5
ABNORMAL_MULTI_ATR_MULT = 2.2
ABNORMAL_PCT_THRESHOLD = 0.008
CIRCUIT_BREAKER_COOLDOWN_SEC = 300
HARD_SL_ATR_MULT = 2.0
TRAILING_START_ATR = 1.5
TRAILING_DIST_ATR = 1.0
FLAT_EXIT_BUFFER_ATR = 0.3

_AUTHORIZATION_KEY = "priority_exit_authorization"
_STATE_KEY = "priority_exit_state"
_COOLDOWN_KEY = "priority_exit_cooldown_until"
_AUTHORIZATION_TTL_SEC = 30.0
logger = logging.getLogger(__name__)


def _number(row: Any, key: str) -> float | None:
    try:
        value = float(row.get(key))
    except (AttributeError, TypeError, ValueError, OverflowError):
        return None
    return value if math.isfinite(value) else None


def _timestamp_ms(value: Any) -> float | None:
    try:
        timestamp = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(timestamp) or timestamp <= 0:
        return None
    return timestamp if timestamp >= 1e11 else timestamp * 1000.0


def _live_ltf_pair(frame: Any, now: float) -> tuple[pd.Series, pd.Series] | None:
    if not isinstance(frame, pd.DataFrame) or len(frame) < 2:
        return None
    attrs = getattr(frame, "attrs", {})
    try:
        interval = float(attrs["timeframe_ms"])
        snapshot_ms = float(attrs["snapshot_ms"])
        if snapshot_ms < 1e11:
            snapshot_ms *= 1000.0
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    now_ms = now * 1000.0
    if (
        interval != 60_000
        or not math.isfinite(snapshot_ms)
        or not 0 <= now_ms - snapshot_ms <= 180_000
    ):
        return None
    current, previous = frame.iloc[-1], frame.iloc[-2]
    live_closed = current.get("is_closed")
    previous_closed = previous.get("is_closed")
    if (
        not isinstance(live_closed, (bool, np.bool_)) or bool(live_closed)
        or not isinstance(previous_closed, (bool, np.bool_))
        or not bool(previous_closed)
    ):
        return None
    current_ms = _timestamp_ms(current.get("timestamp"))
    previous_ms = _timestamp_ms(previous.get("timestamp"))
    if (
        current_ms is None or previous_ms is None
        or current_ms - previous_ms != interval
        or current_ms != math.floor(now_ms / interval) * interval
        or current_ms > snapshot_ms
        or previous_ms + interval > snapshot_ms
    ):
        return None
    return current, previous


def _closed_ltf_last(frame: Any) -> pd.Series | None:
    if not isinstance(frame, pd.DataFrame) or frame.empty:
        return None
    from core.services.candle_data import closed_entry_candles

    closed = closed_entry_candles(frame)
    return closed.iloc[-1] if not closed.empty else None


def _confirmed_true_pivot(
    position: Mapping[str, Any], frame: Any, quote: float,
) -> tuple[bool, dict[str, Any]]:
    side = str(position.get("side") or "").upper()
    expected_prefix = "TRUE_PEAK" if side == "LONG" else "TRUE_VALLEY"
    try:
        from core.gates.holding_protection_gate import has_confirmed_true_pivot

        confirmed, pivot_type, evidence = has_confirmed_true_pivot(
            position, frame, quote,
        )
    except (AttributeError, KeyError, TypeError, ValueError, IndexError, OverflowError):
        return False, {}
    if not confirmed or not str(pivot_type or "").upper().startswith(expected_prefix):
        return False, {}
    return True, {"true_pivot_type": pivot_type, **dict(evidence or {})}


def _post_entry_closed_bars(position: Mapping[str, Any], frame: Any) -> pd.DataFrame:
    from core.services.candle_data import closed_entry_candles

    closed = closed_entry_candles(frame)
    if closed.empty:
        return closed
    opened = _timestamp_ms(
        position.get("open_timestamp") or position.get("entry_timestamp")
    )
    if opened is None or "timestamp" not in closed.columns:
        return closed.iloc[:0].copy()
    stamps = pd.to_numeric(closed["timestamp"], errors="coerce")
    if stamps.isna().any():
        return closed.iloc[:0].copy()
    stamps_ms = stamps.where(stamps >= 1e11, stamps * 1000.0)
    first_full_bar = math.ceil(opened / _TIMEFRAME_MS) * _TIMEFRAME_MS
    return closed.loc[stamps_ms >= first_full_bar].copy()


_TIMEFRAME_MS = 60_000.0
_DOUBLE_TEST_TOLERANCE_ATR = 0.25
_FLAT_MA5_ATR = 0.02


def _midline_reversal_evidence(
    position: Mapping[str, Any], frame: Any,
) -> dict[str, Any] | None:
    side = str(position.get("side") or "").upper()
    if side not in ("LONG", "SHORT"):
        return None
    closed = _post_entry_closed_bars(position, frame)
    if len(closed) < 3:
        return None
    rows = closed.iloc[-3:]
    try:
        opens = [float(value) for value in rows["open"]]
        closes = [float(value) for value in rows["close"]]
        middles = [float(value) for value in rows["kc_middle"]]
        stamps = [float(value) for value in rows["timestamp"]]
        if not all(math.isfinite(value) and value > 0
                   for value in (*opens, *closes, *middles, *stamps)):
            return None
        if side == "SHORT":
            reversed_slope = middles[0] > middles[1] < middles[2]
            two_closes = all(
                closes[index] > opens[index]
                and closes[index] > middles[index]
                for index in (1, 2)
            )
        else:
            reversed_slope = middles[0] < middles[1] > middles[2]
            two_closes = all(
                closes[index] < opens[index]
                and closes[index] < middles[index]
                for index in (1, 2)
            )
        if not (reversed_slope and two_closes):
            return None
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    return {
        "trigger": "TWO_CLOSED_COUNTERTREND_BODIES_AND_KC_MIDLINE_REVERSAL",
        "side": side,
        "bar_timestamps": stamps,
        "closed_middles": middles,
        "closed_closes": closes,
    }


def _kc_midline_direction_reversed(
    position: Mapping[str, Any], frame: Any,
) -> bool:
    """Return true only after closed KC midline slope turns against the wave."""
    side = str(position.get("side") or "").upper()
    closed = _post_entry_closed_bars(position, frame)
    if side not in ("LONG", "SHORT") or len(closed) < 3:
        return False
    try:
        middles = [float(value) for value in closed.tail(3)["kc_middle"]]
        if not all(math.isfinite(value) and value > 0 for value in middles):
            return False
        if side == "LONG":
            return middles[1] >= middles[0] and middles[2] < middles[1]
        return middles[1] <= middles[0] and middles[2] > middles[1]
    except (KeyError, TypeError, ValueError, OverflowError):
        return False


def _wave_end_evidence(
    position: Mapping[str, Any], frame: Any,
) -> dict[str, Any] | None:
    side = str(position.get("side") or "").upper()
    if side not in ("LONG", "SHORT"):
        return None
    closed = _post_entry_closed_bars(position, frame)
    if len(closed) < 5:
        return None
    try:
        atr = float(closed.iloc[-1]["atr"])
        if not math.isfinite(atr) or atr <= 0:
            return None
        previous, current = closed.iloc[-2], closed.iloc[-1]
        prev_open, prev_close = float(previous["open"]), float(previous["close"])
        curr_open, curr_close = float(current["open"]), float(current["close"])
        curr_ma5 = float(current["ma5"])
        prev_ma5 = float(previous["ma5"])
        curr_high, curr_low = float(current["high"]), float(current["low"])
        if not all(math.isfinite(value) and value > 0 for value in (
            prev_open, prev_close, curr_open, curr_close, curr_ma5, prev_ma5,
            curr_high, curr_low,
        )):
            return None
        prior_body = abs(prev_close - prev_open)
        current_body = abs(curr_close - curr_open)

        curr_middle = float(current.get("kc_middle", 0.0) or 0.0)
        prev_middle = float(previous.get("kc_middle", 0.0) or 0.0)
        # 【守穩中軌結構續抱防洗】：
        # 多單持倉中：只要最新收盤價仍在 KC 中軌之上 (curr_close >= curr_middle) 且中軌走平或向上 (curr_middle >= prev_middle)，
        # 一律嚴禁提前判定波段頂部結束，堅定守穩中軌續抱！
        if side == "LONG" and curr_middle > 0:
            if curr_close >= curr_middle and curr_middle >= prev_middle:
                return None
        # 空單持倉中：只要最新收盤價仍在 KC 中軌之下 (curr_close <= curr_middle) 且中軌走平或向下 (curr_middle <= prev_middle)，
        # 一律嚴禁提前判定波段谷底結束，堅定守穩中軌續抱！
        if side == "SHORT" and curr_middle > 0:
            if curr_close <= curr_middle and curr_middle <= prev_middle:
                return None

        if side == "SHORT":
            engulfing = (
                prev_close < prev_open and curr_close > curr_open
                and curr_open <= prev_close and curr_close >= prev_open
                and current_body >= prior_body
                and curr_close > curr_ma5
                and curr_ma5 - prev_ma5 >= -_FLAT_MA5_ATR * atr
            )
            pivot_key, band_key = "low", "kc_lower"
            is_pivot = lambda before, center, after: (
                center < before and center < after
            )
        else:
            engulfing = (
                prev_close > prev_open and curr_close < curr_open
                and curr_open >= prev_close and curr_close <= prev_open
                and current_body >= prior_body
                and curr_close < curr_ma5
                and curr_ma5 - prev_ma5 <= _FLAT_MA5_ATR * atr
            )
            pivot_key, band_key = "high", "kc_upper"
            is_pivot = lambda before, center, after: (
                center > before and center > after
            )
        if not engulfing:
            return None

        pivots: list[tuple[int, float]] = []
        for index in range(1, len(closed) - 1):
            before = float(closed.iloc[index - 1][pivot_key])
            center = float(closed.iloc[index][pivot_key])
            after = float(closed.iloc[index + 1][pivot_key])
            if not all(math.isfinite(value) and value > 0
                       for value in (before, center, after)):
                return None
            if is_pivot(before, center, after):
                pivots.append((index, center))
        if len(pivots) < 2:
            return None
        first_index, first_extreme = pivots[-2]
        second_index, second_extreme = pivots[-1]
        if second_index >= len(closed) - 2 or second_index - first_index > 10:
            return None
        if side == "SHORT":
            double_test = (
                second_extreme >= first_extreme - _DOUBLE_TEST_TOLERANCE_ATR * atr
                and min(float(value) for value in closed.iloc[second_index:]["low"])
                    >= second_extreme - _DOUBLE_TEST_TOLERANCE_ATR * atr
            )
        else:
            double_test = (
                second_extreme <= first_extreme + _DOUBLE_TEST_TOLERANCE_ATR * atr
                and max(float(value) for value in closed.iloc[second_index:]["high"])
                    <= second_extreme + _DOUBLE_TEST_TOLERANCE_ATR * atr
            )
        if not double_test:
            return None
        if side == "SHORT":
            touched_outer_rail = any(
                float(row["low"]) <= float(row[band_key])
                for _, row in closed.iloc[:second_index + 1].iterrows()
            )
        else:
            touched_outer_rail = any(
                float(row["high"]) >= float(row[band_key])
                for _, row in closed.iloc[:second_index + 1].iterrows()
            )
        if not touched_outer_rail:
            return None
        return {
            "trigger": "OUTER_RAIL_WAVE_END_DOUBLE_TEST_ENGULFING",
            "side": side,
            "atr": atr,
            "first_test": first_extreme,
            "second_test": second_extreme,
            "test_tolerance_atr": _DOUBLE_TEST_TOLERANCE_ATR,
            "confirmation_bar_timestamp": current.get("timestamp"),
            "confirmation_close": curr_close,
            "ma5_slope": curr_ma5 - prev_ma5,
        }
    except (KeyError, TypeError, ValueError, OverflowError, IndexError):
        return None


def _abnormal_adverse_candle(
    side: str,
    candle: Mapping[str, Any] | pd.Series,
    *,
    quote: float | None = None,
    atr: float | None = None,
) -> tuple[str | None, dict[str, Any]]:
    opening = _number(candle, "open")
    close = float(quote) if quote is not None else _number(candle, "close")
    atr_value = atr if atr is not None else _number(candle, "atr")
    if (
        opening is None or opening <= 0 or close is None
        or not math.isfinite(close) or atr_value is None
        or not math.isfinite(atr_value) or atr_value <= 0
    ):
        return None, {}
    adverse_body = opening - close if side == "LONG" else close - opening
    if adverse_body <= 0:
        return None, {}
    adverse_pct = adverse_body / opening
    trigger = None
    if adverse_body >= ABNORMAL_SINGLE_ATR_MULT * atr_value:
        trigger = "SINGLE_CANDLE_ATR"
    elif adverse_pct >= ABNORMAL_PCT_THRESHOLD:
        trigger = "SINGLE_CANDLE_PERCENT"
    return trigger, {
        "side": side,
        "candle_open": opening,
        "candle_close": close,
        "adverse_body": adverse_body,
        "adverse_pct": adverse_pct,
        "atr": atr_value,
        "bar_timestamp": candle.get("timestamp"),
    }


def _update_ma5_turn_state(
    position: Mapping[str, Any],
    frame: Any,
    quote: float,
    state: dict[str, Any],
) -> tuple[dict[str, Any] | None, bool]:
    if not isinstance(frame, pd.DataFrame) or frame.empty:
        return None, False
    try:
        from core.services.candle_data import closed_entry_candles

        closed = closed_entry_candles(frame)
        if len(closed) < 4:
            return None, False
        closes = pd.to_numeric(closed["close"].tail(4), errors="coerce").to_numpy(
            dtype=float,
        )
        values = [*closes, float(quote)]
        if not all(math.isfinite(value) and value > 0 for value in values):
            return None, False
        ma5 = sum(values) / 5.0
        opening = _timestamp_ms(
            position.get("open_timestamp") or position.get("entry_timestamp")
        )
        live_bar_ms = _timestamp_ms(frame.iloc[-1].get("timestamp"))
        side = str(position.get("side") or "").upper()
        if opening is None or live_bar_ms is None or side not in ("LONG", "SHORT"):
            return None, False
    except (AttributeError, KeyError, TypeError, ValueError, IndexError, OverflowError):
        return None, False

    key = "ma5_turn_state"
    turn_state = state.get(key)
    if not isinstance(turn_state, dict):
        turn_state = {}
        state[key] = turn_state
    identity_matches = (
        turn_state.get("side") == side
        and turn_state.get("position_open_ms") == opening
    )
    try:
        previous_ma5 = float(turn_state["last_ma5"]) if identity_matches else math.nan
        previous_bar_ms = float(turn_state["bar_ms"]) if identity_matches else math.nan
    except (KeyError, TypeError, ValueError, OverflowError):
        previous_ma5 = previous_bar_ms = math.nan

    durable_before = (
        turn_state.get("side"),
        turn_state.get("position_open_ms"),
        turn_state.get("bar_ms"),
        turn_state.get("favorable_seen"),
        turn_state.get("adverse_ticks"),
    )
    if not identity_matches or previous_bar_ms != live_bar_ms:
        turn_state.update({
            "side": side,
            "position_open_ms": opening,
            "bar_ms": live_bar_ms,
            "last_ma5": ma5,
            "favorable_seen": (
                bool(turn_state.get("favorable_seen")) if identity_matches else False
            ),
            "adverse_ticks": 0,
        })
        return None, durable_before != (
            turn_state.get("side"),
            turn_state.get("position_open_ms"),
            turn_state.get("bar_ms"),
            turn_state.get("favorable_seen"),
            turn_state.get("adverse_ticks"),
        )

    epsilon = max(abs(ma5), abs(previous_ma5), 1.0) * 1e-12
    delta = ma5 - previous_ma5
    favorable = delta > epsilon if side == "LONG" else delta < -epsilon
    adverse = delta < -epsilon if side == "LONG" else delta > epsilon
    if favorable:
        turn_state["favorable_seen"] = True
        turn_state["adverse_ticks"] = 0
    elif adverse and turn_state.get("favorable_seen") is True:
        turn_state["adverse_ticks"] = int(turn_state.get("adverse_ticks") or 0) + 1
    else:
        turn_state["adverse_ticks"] = 0
    turn_state["last_ma5"] = ma5
    durable_after = (
        turn_state.get("side"),
        turn_state.get("position_open_ms"),
        turn_state.get("bar_ms"),
        turn_state.get("favorable_seen"),
        turn_state.get("adverse_ticks"),
    )
    changed = durable_before != durable_after
    if turn_state["adverse_ticks"] < 2:
        return None, changed
    return {
        "trigger": "TWO_CONSECUTIVE_LIVE_MA5_COUNTERTREND_OBSERVATIONS",
        "side": side,
        "quote": float(quote),
        "ma5": ma5,
        "previous_ma5": previous_ma5,
        "ma5_delta": delta,
        "adverse_observations": turn_state["adverse_ticks"],
        "bar_timestamp": live_bar_ms,
    }, changed


def _valid_authorization(
    position: Mapping[str, Any],
    metadata: Mapping[str, Any] | None,
    reason: str,
    quote: float,
    *,
    now: float | None = None,
) -> dict[str, Any] | None:
    auth = (metadata or {}).get(_AUTHORIZATION_KEY)
    if not isinstance(auth, Mapping):
        return None
    current_time = time.time() if now is None else float(now)
    try:
        issued_at = float(auth["issued_at"])
        expected_quote = float(auth["quote"])
        actual_quote = float(quote)
        expected_open = float(auth["position_open_timestamp"])
        actual_open = float(
            position.get("open_timestamp")
            or position.get("entry_timestamp")
            or (metadata or {}).get("open_timestamp")
        )
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    if actual_open >= 1e11:
        actual_open /= 1000.0
    if expected_open >= 1e11:
        expected_open /= 1000.0
    if (
        str(auth.get("reason") or "") != str(reason)
        or str(auth.get("side") or "").upper()
        != str(position.get("side") or "").upper()
        or not all(math.isfinite(value) for value in (
            issued_at, expected_quote, actual_quote, expected_open, actual_open,
        ))
        or not 0 <= current_time - issued_at <= _AUTHORIZATION_TTL_SEC
        or not math.isclose(
            expected_quote, actual_quote, rel_tol=1e-12, abs_tol=1e-12,
        )
        or not math.isclose(expected_open, actual_open, rel_tol=0, abs_tol=0.001)
        or not isinstance(auth.get("evidence"), Mapping)
    ):
        return None
    return dict(auth["evidence"])


def entry_circuit_breaker_cooldown_problem(
    account: Any, symbol: str, *, now: float | None = None,
) -> str | None:
    state = getattr(account, "entry_filter_last", None)
    if not isinstance(state, dict) or _COOLDOWN_KEY not in state:
        return None
    cooldowns = state.get(_COOLDOWN_KEY)
    if not isinstance(cooldowns, dict):
        return "BLOCKED_CIRCUIT_BREAKER_COOLDOWN_STATE_INVALID"
    if symbol not in cooldowns:
        return None
    until = cooldowns.get(symbol) if isinstance(cooldowns, dict) else None
    try:
        until_value = float(until)
        current_time = time.time() if now is None else float(now)
    except (TypeError, ValueError, OverflowError):
        return "BLOCKED_CIRCUIT_BREAKER_COOLDOWN_STATE_INVALID"
    if not math.isfinite(until_value) or not math.isfinite(current_time):
        return "BLOCKED_CIRCUIT_BREAKER_COOLDOWN_STATE_INVALID"
    if current_time < until_value:
        return "BLOCKED_CIRCUIT_BREAKER_COOLDOWN"
    if isinstance(cooldowns, dict):
        cooldowns.pop(symbol, None)
    return None


def evaluate_priority_exit(
    position: Mapping[str, Any],
    frame_1m: Any,
    frame_15m: Any,
    quote: float,
    metadata: dict[str, Any],
    *,
    now: float | None = None,
) -> dict[str, Any]:
    """Evaluate P0-P4 in strict priority order and update persistent trackers."""
    current_time = time.time() if now is None else float(now)
    try:
        price = float(quote)
    except (TypeError, ValueError, OverflowError):
        return {"priority": None, "reason": None, "evidence": {}, "state_changed": False}
    if not math.isfinite(current_time) or not math.isfinite(price) or price <= 0:
        return {"priority": None, "reason": None, "evidence": {}, "state_changed": False}

    side = str(position.get("side") or "").upper()
    if side not in ("LONG", "SHORT"):
        return {"priority": None, "reason": None, "evidence": {}, "state_changed": False}
    from core.services.lobster_5m_policy import (
        lobster_5m_ema7_1m_midline_exit_evidence,
        lobster_5m_policy_enabled,
    )
    if lobster_5m_policy_enabled(str(position.get("symbol") or "")):
        evidence = lobster_5m_ema7_1m_midline_exit_evidence(
            frame_1m, side, position=position,
            frame_5m=metadata.get("frame_5m") if isinstance(metadata, dict) else None,
            frame_15m=frame_15m,
        )
        return {
            "priority": 1 if evidence is not None else None,
            "reason": (
                str(evidence.get("reason") or "EXIT_BY_LOBSTER_1M_KC_EXIT")
                if evidence is not None else None
            ),
            "state_changed": False,
            "hold_reason": (
                None if evidence is not None
                else "LOBSTER_HOLD_5M_EMA7_OR_1M_MIDLINE_UNCONFIRMED"
            ),
            "evidence": evidence or {},
        }
    from core.symbol_aliases import is_lobster_symbol
    lobster_midline_policy = is_lobster_symbol(position.get("symbol"))
    from core.services.swing_pivot_rules import is_pivot_cycle_position

    pivot_cycle = is_pivot_cycle_position(position)

    state = metadata.get(_STATE_KEY)
    if not isinstance(state, dict):
        state = {}
        metadata[_STATE_KEY] = state
    state_changed = False

    # ═════════════════════════════════════════════════════════════════════
    # 【最高優先級 P0：階梯動態鎖利底線（Staged Profit Lock Floor）秒級強制觸發】
    # 當持倉利潤曾達標（Stage 1 或 Stage 2）並啟動保底鎖利線後：
    # 一旦即時報價/淨利跌破鎖利底線（如跌破 28.59U / 觸發價），不等收線、不等反轉，
    # 立即以最高優先級 P0 市價平倉鎖利落袋，絕不坐過山車吐回利潤！
    # ═════════════════════════════════════════════════════════════════════
    try:
        from core.services.exits.staged_profit_lock import evaluate_staged_profit_lock
        should_lock_exit, lock_reason, lock_meta = evaluate_staged_profit_lock(
            # evaluate_staged_profit_lock advances the persistent peak/floor
            # tracker. The caller supplies the live position mapping; do not
            # evaluate against a throwaway copy or skip pivot-cycle positions.
            position=position,
            current_price=price,
            side=side,
        )
        if should_lock_exit and lock_reason:
            return {
                "priority": 0,
                "reason": "PRIORITY_EXIT_P0_PROFIT_LOCK",
                "state_changed": state_changed,
                "evidence": {
                    "trigger": "STAGED_PROFIT_LOCK_FLOOR_BREACH",
                    "side": side,
                    "quote": price,
                    "original_reason": lock_reason,
                    **lock_meta,
                },
            }
    except Exception as exc:
        logging.getLogger(__name__).warning("PRIORITY_STAGED_PROFIT_LOCK_EVAL_ERROR error=%s", exc)

    live_pair = _live_ltf_pair(frame_1m, current_time)
    live, previous = live_pair if live_pair is not None else (None, None)
    entry = _number(position, "entry_price")
    entry_atr = (
        _number(position, "entry_atr")
        or _number(metadata, "entry_atr")
        or _number(position, "atr")
        or _number(metadata, "atr")
    )
    live_atr = _number(live, "atr") if live is not None else None
    if live_atr is None and previous is not None:
        live_atr = _number(previous, "atr")
    symbol = position.get("symbol")
    from core.symbol_aliases import is_meme_breakout_symbol
    is_wave_symbol = bool(symbol and is_meme_breakout_symbol(symbol))

    if is_wave_symbol and live is not None and previous is not None:
        reference_atr = _number(previous, "atr")
        opening = _number(live, "open")
        if reference_atr is not None and reference_atr > 0 and opening is not None:
            adverse_body = opening - price if side == "LONG" else price - opening
            if adverse_body >= 2.0 * reference_atr:
                return {
                    "priority": 0,
                    "reason": "PRIORITY_EXIT_P0_EXTREME_ADVERSE_BODY",
                    "state_changed": state_changed,
                    "evidence": {
                        "trigger": "SINGLE_REVERSE_BODY_AT_LEAST_2_ATR",
                        "side": side,
                        "quote": price,
                        "candle_open": opening,
                        "adverse_body": adverse_body,
                        "atr": reference_atr,
                        "bar_timestamp": live.get("timestamp"),
                    },
                }

    htf: dict[str, Any] = {"valid": False}
    if frame_15m is not None:
        from core.services.mtf_kc_state_machine import (
            evaluate_htf_kc_state,
            evaluate_ltf_kc_midline_direction,
        )

        htf = evaluate_htf_kc_state(frame_15m)
        ltf_midline = evaluate_ltf_kc_midline_direction(frame_1m)
    else:
        from core.services.mtf_kc_state_machine import evaluate_ltf_kc_midline_direction

        ltf_midline = evaluate_ltf_kc_midline_direction(frame_1m)
    htf_state = str(htf.get("state") or "").upper() if htf.get("valid") else ""
    previous_htf_state = str(state.get("htf_state") or "").upper()
    ltf_direction = (
        str(ltf_midline.get("direction") or "").upper()
        if ltf_midline.get("valid") else "UNKNOWN"
    )
    trend_hold_reason = None
    abnormal_hold_reason = None
    pivot_confirmed, pivot_evidence = _confirmed_true_pivot(
        position, frame_1m, price,
    )
    from core.services.candle_data import closed_consolidation_evidence
    pivot_chop = closed_consolidation_evidence(frame_1m, 12)
    in_consolidation = pivot_chop is None or bool(pivot_chop.get("is_consolidation"))
    if in_consolidation:
        pivot_confirmed = False
        if pivot_evidence is not None:
            pivot_evidence = {**pivot_evidence, "pivot_veto": "CONSOLIDATION"}
    pivot_cycle_waiting_for_minimum_bars = False

    if live is not None and live_atr is not None and live_atr > 0:
        interval_ms = 60_000.0
        live_bar_ms = _timestamp_ms(live.get("timestamp"))
        previous_bar_ms = _timestamp_ms(previous.get("timestamp"))
        pending = state.get("abnormal_exit_pending")
        if not isinstance(pending, dict):
            pending = None
        position_open_ms = _timestamp_ms(
            position.get("open_timestamp") or position.get("entry_timestamp")
        )
        if pending is not None and (
            pending.get("side") != side
            or _timestamp_ms(pending.get("bar_timestamp")) is None
            or pending.get("position_open_ms") != position_open_ms
        ):
            state.pop("abnormal_exit_pending", None)
            pending = None
            state_changed = True

        pending_bar_ms = (
            _timestamp_ms(pending.get("bar_timestamp"))
            if pending is not None else None
        )
        if pending is not None and pending.get("confirmed") is True:
            return {
                "priority": 0,
                "reason": "PRIORITY_EXIT_P0_CIRCUIT_BREAKER",
                "cooldown": True,
                "state_changed": state_changed,
                "evidence": {
                    **dict(pending.get("confirmed_evidence") or {}),
                    "trigger": "CONSECUTIVE_ABNORMAL_CANDLES",
                    "side": side,
                    "quote": price,
                    "close_retry": True,
                },
            }
        current_trigger, current_evidence = _abnormal_adverse_candle(
            side, live, quote=price, atr=live_atr,
        )
        second_trigger = None
        second_evidence: dict[str, Any] = {}
        if pending is not None and pending_bar_ms is not None:
            if live_bar_ms == pending_bar_ms + interval_ms and current_trigger:
                second_trigger = current_trigger
                second_evidence = current_evidence
            elif (
                previous_bar_ms == pending_bar_ms + interval_ms
                and previous is not None
            ):
                second_trigger, second_evidence = _abnormal_adverse_candle(
                    side, previous,
                )
                if second_trigger is None:
                    state.pop("abnormal_exit_pending", None)
                    pending = None
                    pending_bar_ms = None
                    state_changed = True
            elif (
                live_bar_ms is not None
                and live_bar_ms > pending_bar_ms + interval_ms
            ):
                state.pop("abnormal_exit_pending", None)
                pending = None
                pending_bar_ms = None
                state_changed = True

        if second_trigger:
            first_evidence = pending.get("evidence", {})
            second_candle_evidence = {
                **second_evidence,
                "trigger": second_trigger,
                "quote": price if live_bar_ms == pending_bar_ms + interval_ms
                else second_evidence.get("candle_close"),
            }
            pending["confirmed"] = True
            pending["confirmed_evidence"] = {
                "first_abnormal_candle": first_evidence,
                "second_abnormal_candle": second_candle_evidence,
            }
            state_changed = True
            return {
                "priority": 0,
                "reason": "PRIORITY_EXIT_P0_CIRCUIT_BREAKER",
                "cooldown": True,
                "state_changed": state_changed,
                "evidence": {
                    **pending["confirmed_evidence"],
                    "trigger": "CONSECUTIVE_ABNORMAL_CANDLES",
                    "side": side,
                    "quote": price,
                },
            }

        if pending is not None:
            abnormal_hold_reason = "WAITING_FOR_SECOND_CONSECUTIVE_ABNORMAL_CANDLE"

        if current_trigger:
            if pending is None:
                state["abnormal_exit_pending"] = {
                    "side": side,
                    "bar_timestamp": live_bar_ms,
                    "position_open_ms": position_open_ms,
                    "trigger": current_trigger,
                    "evidence": {**current_evidence, "trigger": current_trigger},
                }
                state_changed = True
                abnormal_hold_reason = (
                    "WAITING_FOR_SECOND_CONSECUTIVE_ABNORMAL_CANDLE"
                )
        elif pending is None:
            abnormal_hold_reason = None

    if htf.get("valid"):
        if htf_state != previous_htf_state:
            state["htf_state"] = htf_state
            state_changed = True
        reversal_direction = "DOWNTREND" if side == "LONG" else "UPTREND"
        if htf_state == reversal_direction:
            if ltf_direction == reversal_direction:
                trend_hold_reason = (
                    "VETO_MTF_EXIT_UNTIL_TRUE_PEAK"
                    if side == "LONG"
                    else "VETO_MTF_EXIT_UNTIL_TRUE_VALLEY"
                )
            else:
                trend_hold_reason = "VETO_MTF_LTF_MIDLINE_DIRECTION_UNCONFIRMED"

    from core.services.exits.hard_stop_service import POSITION_HARD_STOPS_ENABLED
    if POSITION_HARD_STOPS_ENABLED and entry is not None and entry > 0 and entry_atr is not None and entry_atr > 0:
        stop = (
            entry - HARD_SL_ATR_MULT * entry_atr
            if side == "LONG"
            else entry + HARD_SL_ATR_MULT * entry_atr
        )
        hard_stop_hit = price <= stop if side == "LONG" else price >= stop
        if hard_stop_hit:
            return {
                "priority": 2,
                "reason": "PRIORITY_EXIT_P2_ENTRY_HARD_STOP",
                "state_changed": state_changed,
                "evidence": {
                    "trigger": "ENTRY_ATR_HARD_STOP",
                    "side": side,
                    "quote": price,
                    "entry_price": entry,
                    "entry_atr": entry_atr,
                    "stop_price": stop,
                },
            }
    if in_consolidation:
        return {
            "priority": None,
            "reason": None,
            "state_changed": state_changed,
            "htf_valid": bool(htf.get("valid")),
            "htf_reason": htf.get("reason"),
            "hold_reason": "HOLD_CONSOLIDATION_NO_PIVOT_EXIT",
            "evidence": {
                "side": side,
                "consolidation_reason": (pivot_chop or {}).get("reason", "DATA_UNAVAILABLE"),
            },
        }

    from core.services.candle_data import closed_entry_candles
    closed_1m = closed_entry_candles(frame_1m)
    post_entry_closed = _post_entry_closed_bars(position, frame_1m)
    if not post_entry_closed.empty:
        bar = post_entry_closed.iloc[-1]
        stamp_ms = _timestamp_ms(bar.get("timestamp"))
        values = {key: _number(bar, key) for key in
                  ("open", "close", "ma5", "ma15", "kc_middle")}
        previous = closed_1m.iloc[-2] if len(closed_1m) >= 2 else None
        previous_ma5 = _number(previous, "ma5") if previous is not None else None
        fresh_completed_bar = (
            stamp_ms is not None
            and int(stamp_ms // _TIMEFRAME_MS) == int(current_time // 60) - 1
        )
        if fresh_completed_bar and all(v is not None and v > 0 for v in values.values()):
            opening, close = values["open"], values["close"]
            ma5, ma15, middle = values["ma5"], values["ma15"], values["kc_middle"]
            if (
                (
                    side == "SHORT" and close > middle and close > ma15
                    and ma5 > ma15 and previous_ma5 is not None
                    and ma5 > previous_ma5 and close > opening
                ) or (
                    side == "LONG" and close < middle and close < ma15
                    and ma5 < ma15 and previous_ma5 is not None
                    and ma5 < previous_ma5 and close < opening
                )
            ) and (
                not lobster_midline_policy
                or _kc_midline_direction_reversed(position, frame_1m)
            ):
                return {
                    "priority": 1,
                    "reason": "PRIORITY_EXIT_P1_SINGLE_BAR_KC_MID_MA15_REVERSAL",
                    "state_changed": state_changed,
                    "evidence": {
                        "trigger": "FRESH_CLOSED_BODY_CROSSED_KC_MID_AND_MA15",
                        "side": side,
                        "bar_timestamp": bar.get("timestamp"),
                        **values,
                        "previous_ma5": previous_ma5,
                    },
                }

    # 🚨【真峰谷最高優先獲利平倉鐵律】：
    # 只要已收線確認真峰頂（多單）或真谷底（空單），立即授權 PRIORITY_EXIT_P1_TRUE_PEAK_VALLEY 平倉獲利了結！
    # 絕不用等跌回/漲回 KC 中軌，一票否決任何「中軌結構續抱」！
    if pivot_confirmed:
        return {
            "priority": 1,
            "reason": "PRIORITY_EXIT_P1_TRUE_PEAK_VALLEY",
            "state_changed": state_changed,
            "evidence": {
                **pivot_evidence,
                "side": side,
                "quote": price,
            },
        }

    if pivot_cycle and not is_wave_symbol:
        return {
            "priority": None,
            "reason": None,
            "state_changed": state_changed,
            "htf_valid": bool(htf.get("valid")),
            "htf_reason": htf.get("reason"),
            "hold_reason": (
                "HOLD_PIVOT_CYCLE_MINIMUM_HOLD_BARS"
                if pivot_cycle_waiting_for_minimum_bars
                else "HOLD_PIVOT_CYCLE_UNTIL_TRUE_PIVOT"
            ),
            "evidence": {
                "side": side,
                "closed_bars_after_entry": len(
                    _post_entry_closed_bars(position, frame_1m)
                ),
            },
        }

    if is_wave_symbol:
        wave_end = _wave_end_evidence(position, frame_1m)
        if not lobster_midline_policy:
            midline_turned = True
        if wave_end is not None and midline_turned:
            return {
                "priority": 1,
                "reason": "PRIORITY_EXIT_P1_WAVE_END",
                "state_changed": state_changed,
                "evidence": wave_end,
            }
        if wave_end is not None and not midline_turned:
            trend_hold_reason = "HOLD_KC_MIDLINE_DIRECTION_UNCHANGED"
        midline_reversal = _midline_reversal_evidence(position, frame_1m)
        if midline_reversal is not None and midline_turned:
            return {
                "priority": 1,
                "reason": "PRIORITY_EXIT_P1_KC_MIDLINE_REVERSAL",
                "state_changed": state_changed,
                "evidence": midline_reversal,
            }
        if midline_reversal is not None and lobster_midline_policy:
            trend_hold_reason = "HOLD_KC_MIDLINE_DIRECTION_UNCHANGED"
        return {
            "priority": None,
            "reason": None,
            "state_changed": state_changed,
            "htf_valid": bool(htf.get("valid")),
            "htf_reason": htf.get("reason"),
            "hold_reason": trend_hold_reason or abnormal_hold_reason
            or "HOLD_WAVE_STRUCTURE_UNCONFIRMED",
            "evidence": {"htf_state": htf_state or None},
        }

    ma5_turn_evidence, ma5_state_changed = _update_ma5_turn_state(
        position, frame_1m, price, state,
    )
    state_changed = state_changed or ma5_state_changed

    # 🚨 2026-11-20 最高優先級妖幣持倉平倉鐵律（MA5 反向 + 連續 2 根實體反向共振）：
    # 空單持倉中 (HOLDING_SHORT)：
    #   立即平空條件：紅線 (MA5) 已經勾頭向上 (ma5 > prev_ma5)，且當前與前一根（連續 2 根）皆為綠色實體陽線 (GREEN)！
    #   未出現共振前，一律 HOLD (VETO_HOLD_MA5_COUNTERTREND_UNCONFIRMED) 死抱空單！
    # 多單持倉中 (HOLDING_LONG)：
    #   立即平多條件：紅線 (MA5) 已經彎頭向下 (ma5 < prev_ma5)，且當前與前一根（連續 2 根）皆為紅色實體陰線 (RED)！
    #   未出現共振前，一律 HOLD (VETO_HOLD_MA5_COUNTERTREND_UNCONFIRMED) 死抱多單！
    _is_meme = is_wave_symbol

    ma_alignment_hold = False
    two_bar_reversal_exit = False
    if _is_meme and closed_1m is not None and len(closed_1m) >= 2:
        last_closed = closed_1m.iloc[-1]
        prev_closed = closed_1m.iloc[-2]
        c_open = float(last_closed.get("open") or 0.0)
        c_close = float(last_closed.get("close") or 0.0)
        p_open = float(prev_closed.get("open") or 0.0)
        p_close = float(prev_closed.get("close") or 0.0)
        c_ma5 = float(last_closed.get("ma5") or 0.0)
        p_ma5 = float(prev_closed.get("ma5") or 0.0)

        if side == "SHORT":
            is_two_green = (c_close > c_open) and (p_close > p_open)
            ma5_slope_up = c_ma5 > p_ma5
            if is_two_green and ma5_slope_up:
                two_bar_reversal_exit = True
            else:
                ma_alignment_hold = True
        elif side == "LONG":
            is_two_red = (c_close < c_open) and (p_close < p_open)
            ma5_slope_down = c_ma5 < p_ma5
            if is_two_red and ma5_slope_down:
                two_bar_reversal_exit = True
            else:
                ma_alignment_hold = True

    if ma5_turn_evidence is not None:
        if _is_meme and not two_bar_reversal_exit and ma_alignment_hold:
            trend_hold_reason = "VETO_HOLD_MA5_COUNTERTREND_UNCONFIRMED"
        else:
            kc_held = False
            if closed_1m is not None and len(closed_1m) >= 2:
                last_closed = closed_1m.iloc[-1]
                last_mid = float(last_closed.get("kc_middle") or 0.0)
                prev_mid = float(closed_1m.iloc[-2].get("kc_middle") or 0.0)
                has_valid_kc = last_mid > 0 and prev_mid > 0 and math.isfinite(last_mid) and math.isfinite(prev_mid)
                if has_valid_kc:
                    if side == "SHORT":
                        kc_mid_slope_down = last_mid <= prev_mid or math.isclose(last_mid, prev_mid, rel_tol=1e-9)
                        price_under_structure = price <= last_mid or math.isclose(price, last_mid, rel_tol=1e-9)
                        if kc_mid_slope_down and price_under_structure and ltf_direction != "UPTREND":
                            kc_held = True
                    elif side == "LONG":
                        kc_mid_slope_up = last_mid >= prev_mid or math.isclose(last_mid, prev_mid, rel_tol=1e-9)
                        price_above_structure = price >= last_mid or math.isclose(price, last_mid, rel_tol=1e-9)
                        if kc_mid_slope_up and price_above_structure and ltf_direction != "DOWNTREND":
                            kc_held = True

            if kc_held:
                trend_hold_reason = "VETO_HOLD_KC_MIDDLE_STRUCTURE"
            else:
                return {
                    "priority": 3,
                    "reason": "PRIORITY_EXIT_P3_MA5_DIRECTION_REVERSAL",
                    "state_changed": state_changed,
                    "evidence": ma5_turn_evidence,
                }

    if pivot_confirmed:
        if _is_meme and not two_bar_reversal_exit and ma_alignment_hold:
            trend_hold_reason = "VETO_HOLD_MA5_COUNTERTREND_UNCONFIRMED"
        else:
            kc_mid_protective_hold = False
            if closed_1m is not None and len(closed_1m) >= 2:
                last_closed = closed_1m.iloc[-1]
                last_mid = float(last_closed.get("kc_middle") or 0.0)
                prev_mid = float(closed_1m.iloc[-2].get("kc_middle") or 0.0)
                last_lower = float(last_closed.get("kc_lower") or 0.0)
                last_upper = float(last_closed.get("kc_upper") or 0.0)
                if last_mid > 0 and prev_mid > 0 and math.isfinite(last_mid) and math.isfinite(prev_mid):
                    if side == "LONG":
                        kc_mid_not_reversed = last_mid >= prev_mid
                        not_breached_opposite = last_lower <= 0 or price >= last_lower
                        if kc_mid_not_reversed and not_breached_opposite:
                            kc_mid_protective_hold = True
                    elif side == "SHORT":
                        kc_mid_not_reversed = last_mid <= prev_mid
                        not_breached_opposite = last_upper <= 0 or price <= last_upper
                        if kc_mid_not_reversed and not_breached_opposite:
                            kc_mid_protective_hold = True

            if kc_mid_protective_hold:
                trend_hold_reason = "VETO_HOLD_KC_MIDDLE_UPTREND" if side == "LONG" else "VETO_HOLD_KC_MIDDLE_DOWNTREND"
            else:
                return {
                    "priority": 1,
                    "reason": "PRIORITY_EXIT_P1_TRUE_PEAK_VALLEY",
                    "state_changed": state_changed,
                    "evidence": {
                        **pivot_evidence,
                        "side": side,
                        "quote": price,
                    },
                }

    reversal_direction = "DOWNTREND" if side == "LONG" else "UPTREND"
    if htf.get("valid") and htf_state == reversal_direction:
        midline_reversed_for_exit = (
            not lobster_midline_policy
            or _kc_midline_direction_reversed(position, frame_1m)
        )
        if ltf_direction == reversal_direction and midline_reversed_for_exit:
            return {
                "priority": 1,
                "reason": "PRIORITY_EXIT_P1_MTF_KC_REVERSAL",
                "state_changed": state_changed,
                "evidence": {
                    "trigger": "CONFIRMED_MTF_KC_REVERSAL",
                    "side": side,
                    "quote": price,
                    "htf_state": htf_state,
                    "htf_closed_trend": htf.get("closed_trend"),
                    "ltf_midline_direction": ltf_direction,
                    "normalized_slope": htf.get("normalized_slope"),
                    "bar_timestamp": htf.get("bar_timestamp"),
                },
            }
        trend_hold_reason = (
            "HOLD_KC_MIDLINE_DIRECTION_UNCHANGED"
            if not midline_reversed_for_exit
            else "VETO_MTF_LTF_MIDLINE_DIRECTION_UNCONFIRMED"
        )

    if htf.get("valid"):
        flat_key = "flat_exit_armed_side"
        if htf_state == "FLAT":
            required_previous = "UPTREND" if side == "LONG" else "DOWNTREND"
            if previous_htf_state == required_previous:
                if state.get(flat_key) != side:
                    state[flat_key] = side
                    state_changed = True
        else:
            if state.pop(flat_key, None) is not None:
                state_changed = True
        if htf_state == "FLAT" and state.get(flat_key) == side:
            closed = _closed_ltf_last(frame_1m)
            close = _number(closed, "close")
            middle = _number(closed, "kc_middle")
            atr = _number(closed, "atr")
            if (
                close is not None and middle is not None
                and atr is not None and atr > 0
            ):
                threshold = middle - FLAT_EXIT_BUFFER_ATR * atr if side == "LONG" else middle + FLAT_EXIT_BUFFER_ATR * atr
                flat_exit_hit = close < threshold if side == "LONG" else close > threshold
                if flat_exit_hit:
                    trend_hold_reason = (
                        "VETO_FLAT_EXIT_UNTIL_TRUE_PEAK"
                        if side == "LONG" else "VETO_FLAT_EXIT_UNTIL_TRUE_VALLEY"
                    )

    return {
        "priority": None,
        "reason": None,
        "state_changed": state_changed,
        "htf_valid": bool(htf.get("valid")),
        "htf_reason": htf.get("reason"),
        "hold_reason": trend_hold_reason or abnormal_hold_reason,
        "evidence": {"htf_state": htf_state or None},
    }


async def evaluate_and_execute_exit(
    account: Any,
    symbol: str,
    position: Mapping[str, Any] | None,
    frame_1m: Any,
    frame_15m: Any,
    quote: float,
    close_position: Callable[..., Any],
    *,
    now: float | None = None,
) -> dict[str, Any] | None:
    """Evaluate the priority tree and route authorized exits through one closer."""
    if not isinstance(position, Mapping):
        return None
    current_time = time.time() if now is None else float(now)
    metadata_map = getattr(account, "position_meta", None)
    if not isinstance(metadata_map, dict):
        metadata_map = {}
        account.position_meta = metadata_map
    metadata = metadata_map.setdefault(symbol, {})
    if not isinstance(metadata, dict):
        metadata = {}
        metadata_map[symbol] = metadata

    position_state_before = dict(position.get("gross_profit_lock_state") or {})
    position_context = position if isinstance(position, dict) else dict(position)
    position_context.setdefault("symbol", symbol)
    decision = evaluate_priority_exit(
        position_context, frame_1m, frame_15m, quote, metadata, now=current_time,
    )
    if decision.get("priority") == 1 and metadata.pop(
        "mtf_pending_closed_bar_exit", None,
    ) is not None:
        decision["state_changed"] = True
    lock_state_changed = position_state_before != dict(
        position_context.get("gross_profit_lock_state") or {}
    )
    if decision.get("state_changed") or lock_state_changed:
        _persist_account_state(account, symbol, "PRIORITY_EXIT_TRACKER")
    reason = decision.get("reason")
    allowed_exit_reasons = {
        # Account/disaster protection and profit locking are independent of
        # ordinary trend exits. The only ordinary priority exit is confirmed
        # multi-timeframe reversal; 1m pivots, MA turns, and band stops cannot
        # close an otherwise healthy open position.
        "PRIORITY_EXIT_P0_PROFIT_LOCK",
        "PRIORITY_EXIT_P0_CIRCUIT_BREAKER",
        "PRIORITY_EXIT_P0_EXTREME_ADVERSE_BODY",
        "PRIORITY_EXIT_P1_MTF_KC_REVERSAL",
    }
    if reason and reason not in allowed_exit_reasons:
        logger.info(
            "PRIORITY_EXIT_BLOCKED_BY_HTF_ONLY_POLICY symbol=%s side=%s "
            "candidate_reason=%s",
            symbol, position.get("side"), reason,
        )
        return {
            "status": "HOLD",
            "symbol": symbol,
            "reason": "BLOCKED_SINGLE_POSITION_EXIT_POLICY",
            "candidate_reason": str(reason),
            "priority": None,
            "success": False,
        }
    if not reason:
        return {
            "status": "HOLD",
            "symbol": symbol,
            "reason": (
                str(decision.get("hold_reason")
                    or decision.get("htf_reason")
                    or "BLOCKED_HTF_KC_LIVE_DATA_INVALID")
                if (
                    decision.get("hold_reason")
                    or (frame_15m is not None and not decision.get("htf_valid"))
                )
                else "PRIORITY_EXIT_NO_TRIGGER"
            ),
            "priority": None,
            "success": False,
        }

    evidence = decision.get("evidence")
    if not isinstance(evidence, Mapping):
        logger.error("PRIORITY_EXIT_EVIDENCE_INVALID symbol=%s reason=%s", symbol, reason)
        return {
            "status": "HOLD", "symbol": symbol,
            "reason": "BLOCKED_PRIORITY_EXIT_EVIDENCE_INVALID",
            "priority": decision.get("priority"), "success": False,
        }
    if decision.get("cooldown"):
        entry_state = getattr(account, "entry_filter_last", None)
        if not isinstance(entry_state, dict):
            entry_state = {}
            account.entry_filter_last = entry_state
        cooldowns = entry_state.setdefault(_COOLDOWN_KEY, {})
        if not isinstance(cooldowns, dict):
            logger.critical("PRIORITY_EXIT_COOLDOWN_STATE_INVALID symbol=%s", symbol)
            return {
                "status": "HOLD", "symbol": symbol,
                "reason": "BLOCKED_CIRCUIT_BREAKER_COOLDOWN_STATE_INVALID",
                "priority": 0, "success": False,
            }
        try:
            previous_cooldown = float(cooldowns.get(symbol) or 0.0)
        except (TypeError, ValueError, OverflowError):
            logger.critical("PRIORITY_EXIT_COOLDOWN_STATE_INVALID symbol=%s", symbol)
            return {
                "status": "HOLD", "symbol": symbol,
                "reason": "BLOCKED_CIRCUIT_BREAKER_COOLDOWN_STATE_INVALID",
                "priority": 0, "success": False,
            }
        if not math.isfinite(previous_cooldown):
            logger.critical("PRIORITY_EXIT_COOLDOWN_STATE_INVALID symbol=%s", symbol)
            return {
                "status": "HOLD", "symbol": symbol,
                "reason": "BLOCKED_CIRCUIT_BREAKER_COOLDOWN_STATE_INVALID",
                "priority": 0, "success": False,
            }
        cooldowns[symbol] = max(
            previous_cooldown,
            current_time + CIRCUIT_BREAKER_COOLDOWN_SEC,
        )
        _persist_account_state(account, symbol, "PRIORITY_EXIT_COOLDOWN")

    try:
        open_timestamp = float(
            position.get("open_timestamp")
            or position.get("entry_timestamp")
            or metadata.get("open_timestamp")
        )
    except (TypeError, ValueError, OverflowError):
        logger.error("PRIORITY_EXIT_POSITION_ID_INVALID symbol=%s", symbol)
        return {
            "status": "HOLD", "symbol": symbol,
            "reason": "BLOCKED_PRIORITY_EXIT_POSITION_ID_INVALID",
            "priority": decision.get("priority"), "success": False,
        }
    metadata[_AUTHORIZATION_KEY] = {
        "reason": str(reason),
        "side": str(position.get("side") or "").upper(),
        "quote": float(quote),
        "position_open_timestamp": open_timestamp,
        "issued_at": current_time,
        "evidence": dict(evidence),
    }
    _persist_account_state(account, symbol, "PRIORITY_EXIT_AUTHORIZATION")
    priority = decision.get("priority")
    if priority == 0:
        logger.critical(
            "[🚨緊急熔斷平倉] symbol=%s side=%s reason=%s evidence=%s",
            symbol, position.get("side"), reason, dict(evidence),
        )
    else:
        priority_label = {
            1: "大週期方向反轉強制清倉",
            2: "硬止損或反向軌道破壞",
            3: "MA5 即時轉向確認",
            4: "大週期走平緩衝出場",
        }.get(priority, "未分類")
        logger.warning(
            "[平倉執行 | Priority %s %s] symbol=%s side=%s reason=%s evidence=%s",
            priority, priority_label, symbol, position.get("side"),
            reason, dict(evidence),
        )
    close_result = close_position(
        account,
        symbol,
        float(quote),
        str(reason),
        meta={
            "raw_df": frame_1m,
            "frame_15m": frame_15m,
            "is_bar_closed": False,
            "priority_exit_evidence": dict(evidence),
        },
    )
    if hasattr(close_result, "__await__"):
        close_result = await close_result
    success = bool(close_result)
    return {
        "status": "EXIT_EXECUTED" if success else "HOLD",
        "symbol": symbol,
        "reason": str(reason) if success else f"EXIT_BLOCKED_HOLD:{reason}",
        "priority": decision.get("priority"),
        "evidence": dict(evidence),
        "success": success,
    }


def _persist_account_state(account: Any, symbol: str, operation: str) -> bool:
    save_state = getattr(account, "save_state", None)
    if not callable(save_state):
        logger.error("%s_PERSIST_UNAVAILABLE symbol=%s", operation, symbol)
        return False
    try:
        try:
            save_state(strict=True)
        except TypeError:
            save_state()
    except Exception:
        logger.exception("%s_PERSIST_FAILED symbol=%s", operation, symbol)
        return False
    return True


__all__ = [
    "ABNORMAL_SINGLE_ATR_MULT",
    "ABNORMAL_MULTI_ATR_MULT",
    "ABNORMAL_PCT_THRESHOLD",
    "CIRCUIT_BREAKER_COOLDOWN_SEC",
    "HARD_SL_ATR_MULT",
    "TRAILING_START_ATR",
    "TRAILING_DIST_ATR",
    "FLAT_EXIT_BUFFER_ATR",
    "entry_circuit_breaker_cooldown_problem",
    "evaluate_priority_exit",
    "evaluate_and_execute_exit",
    "_valid_authorization",
]
