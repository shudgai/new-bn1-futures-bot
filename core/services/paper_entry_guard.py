"""Shared final authorization checks for the two paper-trading entry paths."""

from __future__ import annotations

from typing import Any, Optional
import math

import numpy as np


def paper_entry_precondition(frame: Any) -> tuple[bool, str]:
    """Apply the core-three-line Paper path's closed-bar chop and data checks."""
    from core.services.paper_dual_trend_policy import paper_core_three_line_market_problem

    problem = paper_core_three_line_market_problem(frame)
    if problem:
        return False, problem
    return True, "AUTHORIZED_NON_CONSOLIDATING_MARKET"


def paper_short_entry_problem(frame: Any, quote: Any, reason: Any = "") -> Optional[str]:
    """Fail closed unless a paper SHORT has closed-bar trend and live confirmation."""
    if "CORE_THREE_LINE" in str(reason or "").upper():
        from core.services.paper_dual_trend_policy import paper_entry_problem

        return paper_entry_problem(frame, "SHORT", quote=quote)

    from core.services.paper_dual_trend_policy import paper_swing_signal

    swing_signal = paper_swing_signal(frame)
    if (swing_signal.get("target_side") == "SHORT"
            and swing_signal.get("market_regime") != "RANGING"):
        # The closed-bar peak rule is the authority for this reversal entry;
        # ordinary trend-short checks would incorrectly reject the first turn.
        return None

    from core.services.candle_data import closed_entry_candles

    closed = closed_entry_candles(frame)
    required = {"open", "close", "ma15", "kc_middle", "timestamp"}
    if len(closed) < 15 or not required.issubset(closed.columns):
        return "BLOCKED_SHORT_ENTRY_HISTORY_INVALID"
    try:
        latest = closed.iloc[-1]
        previous = closed.iloc[-2]
        values = tuple(float(latest[key]) for key in ("open", "close", "ma15", "kc_middle"))
        previous_middle = float(previous["kc_middle"])
        executable_quote = float(quote)
        closing_prices = [float(value) for value in closed["close"].tail(14)]
        live_ma15 = (sum(closing_prices) + executable_quote) / 15.0
        if not all(math.isfinite(value) and value > 0 for value in (*values, previous_middle, executable_quote, live_ma15)):
            return "BLOCKED_SHORT_ENTRY_DATA_INVALID"
        opened, close, ma15, middle = values
    except (TypeError, ValueError, KeyError, IndexError, OverflowError):
        return "BLOCKED_SHORT_ENTRY_DATA_INVALID"

    if middle >= previous_middle:
        return "BLOCKED_SHORT_KC_MIDLINE_NOT_FALLING"
    if close >= ma15:
        return "BLOCKED_SHORT_CLOSED_BAR_NOT_BELOW_MA15"
    if close >= opened:
        return "BLOCKED_SHORT_CLOSED_BAR_NOT_BEARISH"
    if frame is not None and len(frame) and "is_closed" in frame.columns:
        live = frame.iloc[-1]
        finality = live.get("is_closed")
        if isinstance(finality, (bool, np.bool_)) and not bool(finality):
            try:
                live_open = float(live["open"])
            except (TypeError, ValueError, KeyError, OverflowError):
                return "BLOCKED_SHORT_LIVE_BAR_INVALID"
            if not math.isfinite(live_open) or live_open <= 0:
                return "BLOCKED_SHORT_LIVE_BAR_INVALID"
            if executable_quote >= live_open:
                return "BLOCKED_SHORT_LIVE_BAR_NOT_BEARISH"
    if executable_quote >= live_ma15:
        return "BLOCKED_SHORT_QUOTE_NOT_BELOW_MA15"

    # A route labelled as a peak/pivot reversal must carry an actual confirmed
    # three-bar peak. Ordinary trend continuation shorts need not be a pivot.
    reason_text = str(reason or "").upper()
    if "PIVOT" in reason_text or "PEAK" in reason_text:
        try:
            from core.services.low_latency_exit import has_confirmed_three_point_pivot

            confirmed, _ = has_confirmed_three_point_pivot(closed, "LONG")
        except Exception:
            confirmed = False
        if not confirmed:
            return "BLOCKED_SHORT_PIVOT_NOT_CONFIRMED"
    return None


def _canonical_symbol(value: Any) -> str:
    from core.symbol_aliases import to_canonical_display_symbol

    return to_canonical_display_symbol(str(value or ""))


def paper_cross_ledger_entry_problem(account: Any, symbol: str) -> Optional[str]:
    """Reject entries if either paper ledger has a position or order in progress."""
    target = _canonical_symbol(symbol)

    for position_symbol, position in getattr(account, "positions", {}).items():
        if not isinstance(position, dict):
            continue
        canonical = _canonical_symbol(position.get("symbol") or position_symbol)
        quantity = position.get("qty", position.get("amount", 0.0))
        try:
            active = abs(float(quantity or 0.0)) > 0.0
        except (TypeError, ValueError, OverflowError):
            active = True
        if canonical == target and active:
            return "BLOCKED_PAPER_ACCOUNT_POSITION_EXISTS"

    for attr, reason in (
        ("closing_lock", "BLOCKED_PAPER_ACCOUNT_CLOSE_IN_PROGRESS"),
        ("pending_limit_orders", "BLOCKED_PAPER_ACCOUNT_ORDER_PENDING"),
    ):
        values = getattr(account, attr, set() if attr == "closing_lock" else {})
        keys = values.keys() if isinstance(values, dict) else values
        if any(_canonical_symbol(item) == target for item in keys):
            return reason

    state_machines = getattr(account, "_step4_state_machines", {})
    for state_symbol, state_machine in state_machines.items():
        if _canonical_symbol(state_symbol) != target:
            continue
        status_value = getattr(state_machine, "status", None)
        status = str(getattr(status_value, "value", status_value) or "").upper()
        current = getattr(state_machine, "current_position", None)
        current_active = bool(getattr(current, "is_active", False))
        if current is not None and not hasattr(current, "is_active"):
            try:
                current_active = abs(float(getattr(current, "qty", 0.0) or 0.0)) > 0.0
            except (TypeError, ValueError, OverflowError):
                current_active = True
        if current_active or status in {"OPEN", "CLOSING"}:
            return "BLOCKED_STEP4_POSITION_OR_CLOSE_IN_PROGRESS"

    for attr, reason in (
        ("_paper_entry_in_progress", "BLOCKED_PAPER_ENTRY_IN_PROGRESS"),
        ("_step4_entry_in_progress", "BLOCKED_STEP4_ENTRY_IN_PROGRESS"),
        ("_step4_close_in_progress", "BLOCKED_STEP4_CLOSE_IN_PROGRESS"),
    ):
        values = getattr(account, attr, set())
        if target in {_canonical_symbol(item) for item in values}:
            return reason

    return None
