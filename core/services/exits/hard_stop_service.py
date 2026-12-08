"""Account-level circuit breakers are separate from disabled position hard stops."""
from typing import Dict, Any, Optional
from collections.abc import Mapping
import pandas as pd
from core.interfaces.exit_interface import IExitStrategy

POSITION_HARD_STOPS_ENABLED = False
NEW_POSITION_LOSS_POLICY = "ACCOUNT_CIRCUIT_BREAKER_OR_EXTREME_WATERFALL_ONLY"


def is_account_or_market_circuit_breaker_reason(reason):
    """Only verified account/market emergencies bypass ordinary exit protection."""
    normalized = str(reason or "").upper().replace(" ", "_")
    return any(token in normalized for token in (
        "ACCOUNT_HARD_STOP",
        "ACCOUNT_CIRCUIT_BREAKER",
        "ACCOUNT_MARGIN_LOSS",
        "LIQUIDATION",
        "DATA_OUTAGE_HARD_STOP",
        "CIRCUIT_BREAKER_EMERGENCY_DATA_OUTAGE",
        "EXIT_BY_WS_SPIKE_CIRCUIT_BREAKER",
        "EXIT_BY_CIRCUIT_BREAKER_HARD_SL",
        "EXIT_BY_LOBSTER_2ATR_CIRCUIT_BREAKER",
        "EXIT_BY_LOBSTER_3ATR_BLACK_SWAN_CIRCUIT_BREAKER",
        "EXIT_BY_EXTREME_WATERFALL",
        "EXIT_LONG_EMERGENCY_WATERFALL",
        "EXIT_SHORT_EMERGENCY_SURGE",
        "EMERGENCY_DUMP_EXIT",
        "EMERGENCY_EXTREME_ADVERSE_BAR",
        "CATASTROPHIC",
        "FLASH_CRASH",
        "WATERFALL",
    ))


def price_atr_stop_disabled(
    position: Mapping[str, Any], metadata: Optional[Mapping[str, Any]] = None,
) -> bool:
    """Return whether per-position hard stops are disabled."""
    from core.services.lobster_5m_policy import lobster_5m_policy_enabled
    symbol = position.get("symbol") if isinstance(position, Mapping) else None
    if lobster_5m_policy_enabled(str(symbol or "")):
        return True
    if not POSITION_HARD_STOPS_ENABLED:
        return True
    return False


def hard_stop_reason(position, price):
    """Trigger the fixed entry-time protective stop if live price crosses it."""
    try:
        if price_atr_stop_disabled(position):
            return None
        side = str(position.get("side") or "").upper()
        price = float(price)
        stop = float(position.get("initial_sl") or position.get("sl") or position.get("stop_loss") or 0.0)
        if side == "LONG" and stop > 0 and price <= stop:
            return "CIRCUIT_BREAKER_HARD_SL"
        if side == "SHORT" and stop > 0 and price >= stop:
            return "CIRCUIT_BREAKER_HARD_SL"
    except (AttributeError, TypeError, ValueError, OverflowError):
        return None
    return None


async def enforce_hard_stop(account, symbol, price):
    """Apply per-position hard stops when enabled; account breakers run separately."""
    from core.services.lobster_5m_policy import lobster_5m_policy_enabled
    if lobster_5m_policy_enabled(symbol):
        return False
    if not POSITION_HARD_STOPS_ENABLED:
        return False
    from core.symbol_aliases import to_canonical_display_symbol
    canonical_sym = to_canonical_display_symbol(symbol)
    positions = getattr(account, "positions", {})
    pos = positions.get(canonical_sym) or positions.get(symbol)
    if not pos or abs(float(pos.get("amount", 0.0) or pos.get("qty", 0.0))) <= 0:
        return False

    # Paper trading's fixed ATR stop is confirmed against a completed close;
    # a live quote or wick must not trip it. Account-level circuit breakers
    # remain handled by their independent emergency path.
    from core.paper_account import PaperAccount
    if isinstance(account, PaperAccount):
        frame = getattr(account, "_channel_exit_frames", {}).get(symbol)
        if frame is None:
            frame = getattr(account, "_channel_exit_frames", {}).get(canonical_sym)
        from core.services.paper_dual_trend_policy import paper_exit_reason

        if paper_exit_reason(pos, frame, price) != "EXIT_BY_FROZEN_1_5_ATR_HARD_STOP":
            return False
        reason = "CIRCUIT_BREAKER_HARD_SL"
    else:
        reason = hard_stop_reason(pos, price)

    if reason:
        from core.services.execution_manager import ExecutionManager
        entry_price = float(pos.get("entry_price") or 0.0)
        side = str(pos.get("side") or "").upper()
        loss_pct = (entry_price - price) / entry_price if side == "LONG" else (price - entry_price) / entry_price
        log_msg = (
            f"⚡ [CIRCUIT_BREAKER_HARD_SL] {canonical_sym} {side} 達到熔斷硬止損！"
            f"現價={price} 進場價={entry_price} 虧損率={loss_pct*100:.2f}% (門檻 -2.0%)，"
            f"毫秒級市價熔斷平倉！"
        )
        if hasattr(account, "log"):
            account.log(log_msg, "CRITICAL")

        closed = await ExecutionManager.close_position(
            account,
            canonical_sym,
            price,
            reason,
            meta={"is_bar_closed": False},
        )
        return bool(closed)

    return False


class HardStopExitStrategy(IExitStrategy):
    """OOP Strategy class implementing IExitStrategy for hard stop loss evaluation."""

    def evaluate_exit(
        self,
        position: Dict[str, Any],
        frame: pd.DataFrame,
        price: float,
        **kwargs: Any
    ) -> Optional[str]:
        reason = hard_stop_reason(position, price)
        if reason:
            return "HARD_STOP_" + reason
        return None
