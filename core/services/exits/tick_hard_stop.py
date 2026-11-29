"""Tick-level hard stop & breakeven protection — 毫秒級即時止損模組。

每次收到 WebSocket tick (即時報價) 後呼叫，不等 K 線收盤。

觸發條件（依優先級）：
1. P0 ROE 硬止損：淨 ROE（含雙邊手續費）< -2.5% → 立即市價平倉
2. P1 結構破位止損：即時價格跌破多單 stop_structure_price×(1-0.001)
                   或漲破空單 stop_structure_price×(1+0.001) → 市價平倉
3. P2 保本平倉：peak_net_roe >= +2.5% 且 current_net_roe 回落至 ≤ +0.2% → 保本平倉
"""
from __future__ import annotations

import logging
import math
from typing import Any, Dict, Optional, Tuple

logger = logging.getLogger("uvicorn.error")

# ── 可調參數 ────────────────────────────────────────────────────────────────
HARD_STOP_NET_ROE_PCT: float = -2.5          # P0 硬止損 ROE 閾值（%，負值）
STRUCTURE_BREAK_BUFFER: float = 0.001        # P1 結構破位緩衝（0.1%）
BREAKEVEN_PEAK_THRESHOLD_PCT: float = 2.0   # P2 保本啟動的最高浮盈（%）（2026-11-29 授權降為 2.0%）
BREAKEVEN_FLOOR_NET_ROE_PCT: float = 0.2    # P2 保本鎖定的最低淨 ROE（%）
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
    """即時報價到來時評估是否需要硬止損或保本平倉。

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

    # ── P0：ROE 硬止損 ────────────────────────────────────────────────────
    if current_net_roe <= HARD_STOP_NET_ROE_PCT:
        reason = "TICK_HARD_STOP_ROE"
        logger.warning(
            "🛑 [TICK_HARD_STOP] P0 ROE硬止損 side=%s entry=%.6f quote=%.6f "
            "net_roe=%.2f%% <= %.2f%% → 立即市價平倉",
            side, entry_price, current_quote, current_net_roe, HARD_STOP_NET_ROE_PCT,
        )
        return True, reason, {
            "trigger": "P0_HARD_STOP_ROE",
            "side": side,
            "entry_price": entry_price,
            "current_quote": current_quote,
            "current_net_roe": current_net_roe,
            "threshold_net_roe": HARD_STOP_NET_ROE_PCT,
        }

    # ── P1：結構破位止損 ──────────────────────────────────────────────────
    if struct_price > 0:
        if side == "LONG":
            break_level = struct_price * (1.0 - STRUCTURE_BREAK_BUFFER)
            structure_broken = current_quote < break_level
        else:
            break_level = struct_price * (1.0 + STRUCTURE_BREAK_BUFFER)
            structure_broken = current_quote > break_level

        if structure_broken:
            reason = "TICK_HARD_STOP_STRUCTURE_BREAK"
            logger.warning(
                "🛑 [TICK_STRUCTURE_BREAK] P1 結構破位止損 side=%s entry=%.6f "
                "stop_structure=%.6f break_level=%.6f quote=%.6f → 市價平倉",
                side, entry_price, struct_price, break_level, current_quote,
            )
            return True, reason, {
                "trigger": "P1_STRUCTURE_BREAK",
                "side": side,
                "entry_price": entry_price,
                "stop_structure_price": struct_price,
                "break_level": break_level,
                "current_quote": current_quote,
                "current_net_roe": current_net_roe,
            }

    # ── P2：保本平倉（peak ROE 曾達 +2.5% 且回落至 +0.2%）────────────────
    if pk_roe >= BREAKEVEN_PEAK_THRESHOLD_PCT and current_net_roe <= BREAKEVEN_FLOOR_NET_ROE_PCT:
        reason = "TICK_BREAKEVEN_EXIT"
        logger.info(
            "🔒 [TICK_BREAKEVEN] P2 保本平倉 side=%s peak_roe=%.2f%% current_roe=%.2f%% "
            "<= floor=%.2f%% → 保本平倉",
            side, pk_roe, current_net_roe, BREAKEVEN_FLOOR_NET_ROE_PCT,
        )
        return True, reason, {
            "trigger": "P2_BREAKEVEN_EXIT",
            "side": side,
            "peak_net_roe": pk_roe,
            "current_net_roe": current_net_roe,
            "floor_net_roe": BREAKEVEN_FLOOR_NET_ROE_PCT,
            "current_quote": current_quote,
        }

    return False, "TICK_STOP_HOLD", {
        "side": side,
        "current_net_roe": current_net_roe,
        "peak_net_roe": pk_roe,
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
