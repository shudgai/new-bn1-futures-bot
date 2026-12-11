"""Account-level circuit breakers are separate from disabled position hard stops."""
import math
from typing import Dict, Any, Optional
from collections.abc import Mapping
import pandas as pd
from core.interfaces.exit_interface import IExitStrategy

POSITION_HARD_STOPS_ENABLED = False
NEW_POSITION_LOSS_POLICY = "ACCOUNT_CIRCUIT_BREAKER_OR_EXTREME_WATERFALL_ONLY"
LOBSTER_HARD_STOP_MAX_LOSS_PCT = 0.02
LOBSTER_HARD_STOP_ATR_MULTIPLE = 3.0


def is_account_or_market_circuit_breaker_reason(reason):
    """Only verified account/market emergencies bypass ordinary exit protection."""
    normalized = str(reason or "").upper().replace(" ", "_")
    return any(token in normalized for token in (
        "ACCOUNT_HARD_STOP",
        "ACCOUNT_CIRCUIT_BREAKER",
        "ACCOUNT_MARGIN_LOSS",
        "LIQUIDATION",
        "CIRCUIT_BREAKER_HARD_SL",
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
    symbol = (
        position.get("symbol") if isinstance(position, Mapping)
        else getattr(position, "symbol", None)
    )
    if not symbol and isinstance(metadata, Mapping):
        symbol = metadata.get("symbol")
    if lobster_5m_policy_enabled(str(symbol or "")):
        return False
    if not POSITION_HARD_STOPS_ENABLED:
        return True
    return False


def _lobster_hard_stop_price(
    position: Mapping[str, Any],
    metadata: Optional[Mapping[str, Any]] = None,
) -> Optional[float]:
    entry = _positive_number(position.get("entry_price"))
    if entry is None:
        return None
    sources = (position, metadata or {})
    entry_atr = None
    for source in sources:
        for key in ("entry_atr", "signal_atr"):
            entry_atr = _positive_number(source.get(key))
            if entry_atr is not None:
                break
        if entry_atr is not None:
            break
    distance = entry * LOBSTER_HARD_STOP_MAX_LOSS_PCT
    if entry_atr is not None:
        distance = min(distance, LOBSTER_HARD_STOP_ATR_MULTIPLE * entry_atr)
    side = str(position.get("side") or "").upper()
    if side == "LONG":
        return entry - distance
    if side == "SHORT":
        return entry + distance
    return None


def _positive_number(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if number > 0 and math.isfinite(number) else None


def hard_stop_reason(position, price, metadata=None):
    """Trigger the fixed entry-time protective stop if live price crosses it."""
    try:
        if price_atr_stop_disabled(position):
            return None
        side = str(position.get("side") or "").upper()
        price = float(price)
        if not math.isfinite(price) or price <= 0:
            return None
        from core.services.lobster_5m_policy import lobster_5m_policy_enabled
        if lobster_5m_policy_enabled(str(position.get("symbol") or "")):
            stop = _lobster_hard_stop_price(position, metadata)
            if stop is None:
                return None
            if (side == "LONG" and price <= stop) or (
                side == "SHORT" and price >= stop
            ):
                return "CIRCUIT_BREAKER_HARD_SL"
            return None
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
    lobster_enabled = lobster_5m_policy_enabled(symbol)
    if not lobster_enabled and not POSITION_HARD_STOPS_ENABLED:
        return False
    from core.symbol_aliases import to_canonical_display_symbol
    canonical_sym = to_canonical_display_symbol(symbol)
    positions = getattr(account, "positions", {})
    pos = positions.get(canonical_sym) or positions.get(symbol)
    if not pos or abs(float(pos.get("amount", 0.0) or pos.get("qty", 0.0))) <= 0:
        return False
    metadata_by_symbol = getattr(account, "position_meta", {})
    metadata = (
        metadata_by_symbol.get(canonical_sym) or metadata_by_symbol.get(symbol) or {}
        if isinstance(metadata_by_symbol, Mapping) else {}
    )

    # Paper trading's fixed ATR stop is confirmed against a completed close;
    # a live quote or wick must not trip it. Account-level circuit breakers
    # remain handled by their independent emergency path.
    from core.paper_account import PaperAccount
    if isinstance(account, PaperAccount) and not lobster_enabled:
        frame = getattr(account, "_channel_exit_frames", {}).get(symbol)
        if frame is None:
            frame = getattr(account, "_channel_exit_frames", {}).get(canonical_sym)
        from core.services.paper_dual_trend_policy import paper_exit_reason

        if paper_exit_reason(pos, frame, price) != "EXIT_BY_FROZEN_1_5_ATR_HARD_STOP":
            return False
        reason = "CIRCUIT_BREAKER_HARD_SL"
    else:
        position_for_stop = dict(pos)
        position_for_stop.setdefault("symbol", symbol)
        reason = hard_stop_reason(
            position_for_stop, price, metadata=metadata,
        )

    if reason:
        from core.services.execution_manager import ExecutionManager
        entry_price = float(pos.get("entry_price") or 0.0)
        side = str(pos.get("side") or "").upper()
        loss_pct = (entry_price - price) / entry_price if side == "LONG" else (price - entry_price) / entry_price
        threshold_detail = "固定止損線"
        if lobster_enabled and entry_price > 0:
            stop_price = _lobster_hard_stop_price(position_for_stop, metadata)
            if stop_price is not None:
                threshold_detail = (
                    f"門檻={abs(entry_price - stop_price) / entry_price:.2%}"
                    " (min(3*entry_ATR, 2%))"
                )
        log_msg = (
            f"⚡ [CIRCUIT_BREAKER_HARD_SL] {canonical_sym} {side} 達到熔斷硬止損！"
            f"現價={price} 進場價={entry_price} 虧損率={loss_pct*100:.2f}% "
            f"({threshold_detail})，"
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
        reason = hard_stop_reason(
            position, price, metadata=kwargs.get("metadata"),
        )
        if reason:
            return "HARD_STOP_" + reason
        return None
