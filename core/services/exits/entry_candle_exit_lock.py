"""Entry-candle protection for exchange-synchronized positions."""

import math
from typing import Any, Mapping, MutableMapping, Sequence


ENTRY_CANDLE_TIMEFRAME_MS = 60_000
ENTRY_MACRO_CANDLE_TIMEFRAME_MS = 300_000

_RESET_EXIT_STATE_KEYS = (
    "highest_price",
    "lowest_price",
    "highest_pnl_pct",
    "peak_pnl_pct",
    "peak_roe",
    "peak_profit_updated_at",
    "breakeven_armed",
    "breakeven_locked",
    "profit_floor_armed",
    "is_breakeven_moved",
    "profit_lock_usdt_v2",
    "three_tier_net_roe_lock_state",
    "staged_profit_lock_state",
    "profit_true_pivot_exit_pending_v1",
    "channel_peak_profit_exit_state",
    "lobster_1m_kc_exit_state_v1",
    "lobster_intrabar_exit_state_v1",
    "open_timestamp",
    "entry_kline_open_time",
)

_PRESERVE_RISK_STATE_KEYS = frozenset({
    "sl",
    "tp",
    "stop_loss",
    "atr",
    "entry_atr",
    "atr_sl",
    "atr_tp",
    "atr_protection_version",
    "initial_sl",
    "initial_risk",
})


def _timestamp_ms(value: Any) -> float | None:
    try:
        timestamp = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(timestamp) or timestamp <= 0:
        return None
    return timestamp * 1000.0 if timestamp < 1e11 else timestamp


def current_candle_open_ms(timestamp_ms: Any) -> int | None:
    stamp = _timestamp_ms(timestamp_ms)
    if stamp is None:
        return None
    return int(stamp // ENTRY_CANDLE_TIMEFRAME_MS * ENTRY_CANDLE_TIMEFRAME_MS)


def _frame_current_candle_open_ms(frame: Any) -> int | None:
    try:
        timeframe_ms = float(getattr(frame, "attrs", {}).get("timeframe_ms", 0))
        if not math.isfinite(timeframe_ms) or timeframe_ms != ENTRY_CANDLE_TIMEFRAME_MS:
            return None
        if frame is None or frame.empty or "timestamp" not in frame:
            return None
        row = frame.iloc[-1]
        bar_open = current_candle_open_ms(row.get("timestamp"))
        if bar_open is None:
            return None
        if bool(row.get("is_closed", False)):
            bar_open += ENTRY_CANDLE_TIMEFRAME_MS
        return bar_open
    except (AttributeError, TypeError, ValueError, IndexError, OverflowError):
        return None


def entry_candle_open_ms(position: Mapping[str, Any]) -> int | None:
    stored = _timestamp_ms(position.get("entry_kline_open_time"))
    if stored is not None:
        return int(stored // ENTRY_CANDLE_TIMEFRAME_MS * ENTRY_CANDLE_TIMEFRAME_MS)
    opened = _timestamp_ms(
        position.get("open_timestamp") or position.get("entry_timestamp")
    )
    if opened is None:
        return None
    return int(opened // ENTRY_CANDLE_TIMEFRAME_MS * ENTRY_CANDLE_TIMEFRAME_MS)


def is_entry_candle_exit_locked(
    position: Mapping[str, Any], timestamp_ms: Any, *, frame: Any = None,
) -> bool:
    entry_bar = entry_candle_open_ms(position)
    current_bar = current_candle_open_ms(timestamp_ms)
    frame_bar = _frame_current_candle_open_ms(frame)
    if frame_bar is not None:
        current_bar = frame_bar
    return entry_bar is not None and current_bar is not None and current_bar <= entry_bar


def is_entry_macro_candle_exit_locked(
    position: Mapping[str, Any], timestamp_ms: Any,
) -> bool:
    """Hold ordinary exits until the 5m candle containing the entry has closed.

    A new 5m candle must have started before this guard releases. This prevents
    quote-driven exits from closing a fresh position during its entry candle.
    """
    opened = _timestamp_ms(
        position.get("entry_kline_open_time")
        or position.get("open_timestamp_ms")
        or position.get("open_timestamp")
        or position.get("entry_timestamp")
    )
    current = _timestamp_ms(timestamp_ms)
    if opened is None or current is None:
        # Missing timing evidence must not authorize an ordinary same-candle exit.
        return True
    entry_bar = int(opened // ENTRY_MACRO_CANDLE_TIMEFRAME_MS * ENTRY_MACRO_CANDLE_TIMEFRAME_MS)
    current_bar = int(current // ENTRY_MACRO_CANDLE_TIMEFRAME_MS * ENTRY_MACRO_CANDLE_TIMEFRAME_MS)
    return current_bar <= entry_bar


def adverse_price_loss_pct(position: Mapping[str, Any], price: Any) -> float | None:
    try:
        side = str(position.get("side") or "").upper()
        entry = float(position.get("entry_price") or 0.0)
        current = float(price)
    except (TypeError, ValueError, OverflowError):
        return None
    if (
        side not in ("LONG", "SHORT")
        or not math.isfinite(entry)
        or not math.isfinite(current)
        or entry <= 0
        or current <= 0
    ):
        return None
    return max(
        0.0,
        (entry - current) / entry if side == "LONG"
        else (current - entry) / entry,
    )


def entry_candle_exit_allowed(
    position: Mapping[str, Any],
    price: Any,
    timestamp_ms: Any,
    close_reason: str,
    *,
    is_manual: bool = False,
    frame: Any = None,
) -> bool:
    if is_manual and str(close_reason or "").strip() == "手動平倉":
        return True
    reason = str(close_reason or "").upper()
    from core.services.lobster_5m_policy import LOBSTER_TREND_EXIT_REASONS
    if reason in LOBSTER_TREND_EXIT_REASONS:
        return True
    if reason == "CIRCUIT_BREAKER_HARD_SL":
        from core.services.lobster_5m_policy import lobster_5m_policy_enabled
        if lobster_5m_policy_enabled(str(position.get("symbol") or "")):
            return True
        return (
            not is_entry_macro_candle_exit_locked(position, timestamp_ms)
            and not is_entry_candle_exit_locked(
                position, timestamp_ms, frame=frame,
            )
        )
    from core.services.exits.hard_stop_service import (
        is_account_or_market_circuit_breaker_reason,
    )
    if is_account_or_market_circuit_breaker_reason(reason):
        return True
    if reason in {
        "HARD_STOP_LOSS",
        "EXIT_INITIAL_ATR_HARD_STOP",
        "EXIT_BY_INITIAL_HARD_STOP",
    }:
        from core.services.lobster_5m_policy import lobster_5m_policy_enabled
        if lobster_5m_policy_enabled(str(position.get("symbol") or "")):
            from core.services.exits.hard_stop_service import POSITION_HARD_STOPS_ENABLED
            return bool(POSITION_HARD_STOPS_ENABLED)
    if is_entry_macro_candle_exit_locked(position, timestamp_ms):
        return False
    if any(token in reason for token in ("NET_ROE", "PROFIT_LOCK", "STAGED_PROFIT_LOCK")):
        return True
    one_minute_locked = is_entry_candle_exit_locked(
        position, timestamp_ms, frame=frame,
    )
    return not one_minute_locked


def initialize_synced_position_state(
    metadata: MutableMapping[str, Any],
    *,
    side: str,
    entry_price: float,
    observed_at_ms: int,
    state_keys: Sequence[str] = (),
) -> int:
    """Discard prior-position exit state and anchor a newly discovered position."""
    for key in set(_RESET_EXIT_STATE_KEYS).union(
        key for key in state_keys if key not in _PRESERVE_RISK_STATE_KEYS
    ):
        metadata.pop(key, None)

    entry_bar = current_candle_open_ms(observed_at_ms)
    if entry_bar is None:
        raise ValueError("invalid exchange position observation timestamp")
    metadata.update({
        "side": str(side).upper(),
        "entry_price": float(entry_price),
        "open_timestamp": float(observed_at_ms) / 1000.0,
        "entry_kline_open_time": entry_bar,
        "highest_price": float(entry_price),
        "lowest_price": float(entry_price),
        "highest_pnl_pct": 0.0,
        "breakeven_armed": False,
        "breakeven_locked": False,
    })
    return entry_bar
