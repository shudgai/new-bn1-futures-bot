"""Persisted post-exit authorization shared by paper and demo accounts."""

import math
from typing import Any, Optional

from core.config import CONFIRM_CLOSE_BARS, MID_SLOPE_LOOKBACK, REENTRY_COOLDOWN_BARS


def post_exit_reentry_problem(
    account: Any,
    symbol: str,
    side: str,
    frame: Any,
    quote: float,
) -> Optional[str]:
    """Return a veto reason or None; all timing is measured on closed bars."""
    trades = getattr(account, "trades", [])
    last_trade = getattr(account, "last_closed_trades", {}).get(symbol)
    if not isinstance(last_trade, dict):
        last_trade = next((
            trade for trade in trades
            if trade.get("symbol") == symbol
            and str(trade.get("action") or "").upper().startswith("CLOSE_")
        ), None)
    if not isinstance(last_trade, dict):
        return None

    from core.services.candle_data import closed_entry_candles
    closed = closed_entry_candles(frame)
    if closed.empty or "timestamp" not in closed.columns:
        return "POST_EXIT_REENTRY_CLOSED_BARS_UNAVAILABLE"
    timeframe_ms = getattr(frame, "attrs", {}).get("timeframe_ms", 60_000)
    try:
        timeframe_ms = float(timeframe_ms)
        bar_ms = float(closed.iloc[-1]["timestamp"])
        if bar_ms < 1e11:
            bar_ms *= 1000.0
        exit_ts = float(
            last_trade.get("timestamp_ms")
            or last_trade.get("id")
            or getattr(account, "last_closed_at", {}).get(symbol)
            or 0.0
        )
        if 0 < exit_ts < 1e11:
            exit_ts *= 1000.0
    except (TypeError, ValueError, OverflowError):
        return "POST_EXIT_REENTRY_TIMESTAMP_INVALID"
    if not (math.isfinite(timeframe_ms) and timeframe_ms > 0 and math.isfinite(bar_ms) and bar_ms > 0 and math.isfinite(exit_ts) and exit_ts > 0):
        return "POST_EXIT_REENTRY_TIMESTAMP_INVALID"

    exit_bar = math.floor(exit_ts / timeframe_ms) * timeframe_ms
    bars_after_exit = int(max(0.0, (bar_ms - exit_bar) // timeframe_ms))
    if bars_after_exit < 1:
        return "POST_EXIT_REENTRY_SAME_BAR_BLOCKED"
    # The post-exit state is transient. After ten closed 1m bars, let the ordinary
    # entry funnel evaluate a fresh setup instead of carrying stale exit state forever.
    confirmation_window = max(10, CONFIRM_CLOSE_BARS, MID_SLOPE_LOOKBACK)
    if bars_after_exit > confirmation_window:
        return None

    from core.services.reverse_entry_cooldown_lock import is_profit_lock_reason
    reason = str(last_trade.get("reason") or "")
    closed_side = str(last_trade.get("side") or "").upper()
    side = str(side or "").upper()
    if is_profit_lock_reason(reason) and side == closed_side:
        if bars_after_exit < REENTRY_COOLDOWN_BARS:
            return f"PROFIT_LOCK_REENTRY_COOLDOWN ({bars_after_exit}/{REENTRY_COOLDOWN_BARS})"
        from core.gates.master_gate_funnel import MasterGateFunnel, market_snapshot_from_frame
        try:
            snapshot = market_snapshot_from_frame(frame, symbol, float(quote))
        except (KeyError, TypeError, ValueError, OverflowError, AttributeError, IndexError):
            return "PROFIT_LOCK_REENTRY_STRUCTURE_DATA_INVALID"
        if not MasterGateFunnel.is_profit_lock_reentry(snapshot, side):
            return "PROFIT_LOCK_REENTRY_TREND_OR_PULLBACK_INVALID"
    elif side != closed_side:
        # Stop, manual and trend exits never authorize an unconfirmed reversal.
        from core.gates.master_gate_funnel import MasterGateFunnel, market_snapshot_from_frame
        try:
            snapshot = market_snapshot_from_frame(frame, symbol, float(quote))
        except (KeyError, TypeError, ValueError, OverflowError, AttributeError, IndexError):
            return "REVERSAL_CONFIRMATION_DATA_INVALID"
        if not MasterGateFunnel.is_confirmed_reversal(snapshot, side):
            return "REVERSAL_CONFIRMATION_PENDING"
    return None
