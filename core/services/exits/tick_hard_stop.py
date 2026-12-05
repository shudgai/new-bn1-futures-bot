"""Legacy tick-stop diagnostics.

Single-position hard stops are disabled by policy. Account-level circuit
breakers and verified extreme-waterfall exits are handled by their own gates.
"""
from __future__ import annotations

import logging
import math
from typing import Any, Dict, Optional, Tuple

logger = logging.getLogger("uvicorn.error")

# Retained for reading legacy position metadata only; neither value authorizes
# a close while single-position stops are disabled.
HARD_STOP_NET_ROE_PCT: float = -2.5
STRUCTURE_BREAK_BUFFER: float = 0.001
TAKER_FEE_RATE: float = 0.0004              # 單邊手續費率（0.04%）
DOUBLE_FEE_RATE: float = TAKER_FEE_RATE * 2  # 雙邊手續費率
# ────────────────────────────────────────────────────────────────────────────


def _compute_net_roe(
    side: str,
    entry_price: float,
    current_price: float,
    leverage: float,
    fee_rate: float = DOUBLE_FEE_RATE,
) -> float:
    """計算含雙邊手續費的即時淨 ROE（%）。"""
    if entry_price <= 0 or leverage <= 0:
        return 0.0
    raw_pct = (
        (current_price - entry_price) / entry_price
        if side == "LONG"
        else (entry_price - current_price) / entry_price
    )
    net_pct = raw_pct - fee_rate  # 扣除雙邊手續費
    return net_pct * leverage * 100.0  # 轉為 ROE %


def evaluate_tick_hard_stop(
    position: Dict[str, Any],
    current_quote: float,
    *,
    leverage: float = 5.0,
    stop_structure_price: Optional[float] = None,
    peak_net_roe: Optional[float] = None,
) -> Tuple[bool, str, Dict[str, Any]]:
    """Return diagnostics without authorizing a single-position stop close.

    Args:
        position: 當前持倉 dict，含 'side', 'entry_price', 'leverage', 'stop_structure_price', 'peak_net_roe'。
        current_quote: 當前即時報價（WebSocket tick）。
        leverage: 槓桿倍數（優先從 position 取）。
        stop_structure_price: 開倉時設定的結構防守位（優先從 position 取）。
        peak_net_roe: 本倉歷史最高淨 ROE %（優先從 position 取）。

    Returns:
        (should_exit, reason, details)
    """
    if not position or current_quote <= 0:
        return False, "TICK_STOP_INVALID_INPUT", {}

    side = str((position or {}).get("side") or "").upper()
    if side not in ("LONG", "SHORT"):
        return False, "TICK_STOP_INVALID_SIDE", {}

    entry_price = float(position.get("entry_price") or 0.0)
    if entry_price <= 0:
        return False, "TICK_STOP_INVALID_ENTRY", {}

    lev = float(position.get("leverage") or leverage or 5.0)
    # 支援 PositionSnapshot.to_dict() 把 extra 包成巢狀 dict，或 PositionDTO 展開頂層
    _pos_extra: Dict[str, Any] = position.get("extra") or {}
    struct_price = float(
        position.get("stop_structure_price")
        or _pos_extra.get("stop_structure_price")
        or stop_structure_price
        or 0.0
    )
    pk_roe = float(
        position.get("peak_net_roe")
        or _pos_extra.get("peak_net_roe")
        or peak_net_roe
        or 0.0
    )

    current_net_roe = _compute_net_roe(side, entry_price, current_quote, lev)

    return False, "POSITION_HARD_STOP_DISABLED", {
        "side": side,
        "current_net_roe": current_net_roe,
        "peak_net_roe": pk_roe,
        "stop_structure_price_ignored": struct_price or None,
    }


def compute_stop_structure_price(
    side: str,
    current_price: float,
    df_1m: Any = None,
    kc_middle: Optional[float] = None,
    lookback_bars: int = 20,
) -> float:
    """開倉時計算防守位 (stop_structure_price)。

    優先級：
    1. 近期 `lookback_bars` 根 1m K 線的波段低點（多單）/ 波段高點（空單）
    2. 大週期 KC 中軌
    3. 以當前價格 × 1.5% 作為最後 fallback

    Args:
        side: 'LONG' 或 'SHORT'
        current_price: 當前進場價格
        df_1m: 1m DataFrame
        kc_middle: 大週期 KC 中軌價格
        lookback_bars: 回溯 K 線數

    Returns:
        stop_structure_price (float)
    """
    side = str(side or "").upper()
    if side not in ("LONG", "SHORT"):
        return 0.0

    # 嘗試從 K 線計算近期波段低/高
    swing_price = 0.0
    try:
        import pandas as pd
        if df_1m is not None and not df_1m.empty and len(df_1m) >= 3:
            recent = df_1m.iloc[-min(lookback_bars, len(df_1m)):]
            if side == "LONG":
                swing_price = float(recent["low"].min())
            else:
                swing_price = float(recent["high"].max())
    except Exception:
        swing_price = 0.0

    # 選用：波段低/高點 vs KC 中軌，只採嚴格位於開倉價保護側的候選值，避免開倉即誤觸發
    if side == "LONG":
        candidates = [p for p in [swing_price, kc_middle] if p and 0 < p < current_price]
        if candidates:
            return max(candidates)  # 多單：取較高的防守位（更嚴格）
        return current_price * (1.0 - 0.015)  # fallback: -1.5%
    else:
        candidates = [p for p in [swing_price, kc_middle] if p and p > current_price]
        if candidates:
            return min(candidates)  # 空單：取較低的防守位（更嚴格）
        return current_price * (1.0 + 0.015)  # fallback: +1.5%
