"""Shared net-ROE profit lock used by scan-time and final-exit validation.

第一階段重構版本（2026-10 最新授權）：
1. 支援可設定階梯鎖利參數 NetRoeLockConfig。
2. 候選參數供回測比較：
   - 啟動前：淨 ROE 未達 +8%，不觸發一般峰值回撤鎖利。
   - 第一階段：峰值淨 ROE 達 +8% 後，鎖利底線固定為 +4%。
   - 第二階段：峰值淨 ROE 達 +15% 後，允許回吐 4 個百分點。
   - 第三階段：峰值淨 ROE 達 +30% 後，允許回吐 5 個百分點。
3. 嚴格邊界保護：階梯切換時保證鎖利底線「單調不下降 (Monotonic Non-Decreasing)」。
4. 多單 LONG 與空單 SHORT 嚴格鏡像對稱。
5. 淨 ROE 計算嚴格扣除開平倉雙邊手續費、滑價與真實槓桿保證金。
"""
from dataclasses import dataclass
import math
from typing import Optional, Tuple, Dict, Any


@dataclass(frozen=True)
class NetRoeLockConfig:
    """可配置之淨 ROE 動態鎖利參數"""
    tier1_start: float = 5.0
    tier1_floor: float = 0.0
    tier2_start: float = 10.0
    tier2_giveback: float = 3.0


DEFAULT_LOCK_CONFIG = NetRoeLockConfig()

PROFIT_LOCK_START_NET_ROE = DEFAULT_LOCK_CONFIG.tier1_start
PROFIT_LOCK_INITIAL_FLOOR_NET_ROE = DEFAULT_LOCK_CONFIG.tier1_floor
PROFIT_LOCK_TRAILING_START_PEAK_NET_ROE = DEFAULT_LOCK_CONFIG.tier2_start
PROFIT_LOCK_TRAILING_DRAWDOWN_PCT_POINTS = DEFAULT_LOCK_CONFIG.tier2_giveback
NET_ROE_LOCK_START_PCT = DEFAULT_LOCK_CONFIG.tier1_start
NET_ROE_LOCK_GIVEBACK_PCT = DEFAULT_LOCK_CONFIG.tier2_giveback


def should_arm_breakeven_lock(peak_net_roe_pct, favorable_move_atr):
    """Legacy break-even ratchet is retired; use the shared gross ROI ladder."""
    return False


def tiered_net_roe_floor(
    peak_net_roe_pct: float,
    config: Optional[NetRoeLockConfig] = None,
) -> Tuple[Optional[float], int]:
    """Legacy net-ROE ratchet is disabled in favor of gross ROI percent ladder."""
    return None, 0


def has_reached_net_roe_floor(current_net_roe_pct: float, floor_net_roe_pct: float) -> bool:
    """Treat touching or falling below the lock floor as a trigger, with float tolerance."""
    try:
        if current_net_roe_pct is None or floor_net_roe_pct is None:
            return False
        current, floor = float(current_net_roe_pct), float(floor_net_roe_pct)
        if not math.isfinite(current) or not math.isfinite(floor):
            return False
        return current < floor or math.isclose(
            current, floor, rel_tol=1e-9, abs_tol=1e-9,
        )
    except (TypeError, ValueError, OverflowError):
        return False


def calculate_net_roe_pct(
    position: Dict[str, Any],
    price: float,
    side: Optional[str] = None,
) -> Optional[float]:
    """
    計算單筆持倉在特定價格下的真實淨 ROE 百分比 (Net ROE%)。
    扣除雙邊手續費與滑價，與全系統估算淨損益完全對齊。
    """
    try:
        if not position or price is None:
            return None
        pos_side = str(side or position.get('side', '')).upper()
        if pos_side not in ('LONG', 'SHORT'):
            return None
        entry = float(position.get('entry_price') or 0.0)
        curr_price = float(price)
        if (
            not math.isfinite(entry)
            or not math.isfinite(curr_price)
            or entry <= 0
            or curr_price <= 0
        ):
            return None

        raw_qty = position.get('qty', position.get('quantity'))
        if raw_qty is None:
            return None
        qty = abs(float(raw_qty))
        if not math.isfinite(qty) or qty <= 0:
            return None
        leverage = float(position.get('leverage') or 5.0)
        if not math.isfinite(leverage) or leverage <= 0:
            return None
        initial_margin = (entry * qty) / leverage
        if not math.isfinite(initial_margin) or initial_margin <= 0:
            return None

        from core.config import SLIPPAGE_PCT, TAKER_FEE_RATE
        from core.services.exits.peak_trailing_exit import estimated_display_net_pnl

        sign = 1 if pos_side == 'LONG' else -1
        funding_fee = float(position.get('funding_fee') or position.get('realized_funding_fee') or 0.0)
        if not math.isfinite(funding_fee):
            funding_fee = 0.0
        net_pnl = estimated_display_net_pnl(
            entry, curr_price, qty, sign, TAKER_FEE_RATE, SLIPPAGE_PCT,
        ) - funding_fee
        net_roe = (net_pnl / initial_margin) * 100.0
        return net_roe if math.isfinite(net_roe) else None
    except (AttributeError, TypeError, ValueError, OverflowError):
        return None


def evaluate_net_roe_profit_lock(
    position: Dict[str, Any],
    current_price: float,
    side: Optional[str] = None,
    config: Optional[NetRoeLockConfig] = None,
) -> Tuple[bool, Optional[str], Dict[str, Any]]:
    """
    單筆持倉之新 Net ROE 動態鎖利：
    - Stage 1: Net ROE 首次達 5% 啟動鎖利，保護底線設為 0%。
    - Stage 2: Peak Net ROE 達 10%+ 切換動態回撤鎖利，保護線 = Peak Net ROE - 3 個百分點。
    - Peak Net ROE 單調遞增，不隨回落或重啟歸零；新 position_uid 獨立計算。
    """
    import time

    cfg = config or DEFAULT_LOCK_CONFIG
    pos_side = str(side or position.get("side", "")).upper()
    if pos_side not in ("LONG", "SHORT"):
        return False, None, {}

    current_roe = calculate_net_roe_pct(position, current_price, pos_side)
    if current_roe is None or not math.isfinite(current_roe):
        return False, None, {}

    pos_uid = str(position.get("position_uid") or position.get("position_id") or "")
    state = position.get("net_roe_profit_lock_state")
    if not isinstance(state, dict) or (pos_uid and state.get("position_uid") and state.get("position_uid") != pos_uid):
        state = {
            "position_uid": pos_uid,
            "profit_lock_active": False,
            "peak_net_roe": current_roe,
            "profit_lock_floor": None,
            "profit_lock_stage": 0,
            "profit_lock_version": "NET_ROE_V2",
        }
        position["net_roe_profit_lock_state"] = state

    prev_peak = state.get("peak_net_roe")
    if prev_peak is None or not math.isfinite(float(prev_peak)):
        peak_roe = current_roe
    else:
        peak_roe = max(float(prev_peak), current_roe)

    active = bool(state.get("profit_lock_active", False))
    stage = int(state.get("profit_lock_stage", 0) or 0)
    prev_floor = state.get("profit_lock_floor")

    if peak_roe >= cfg.tier2_start:
        active = True
        stage = 2
        floor = max(cfg.tier1_floor, peak_roe - cfg.tier2_giveback)
    elif peak_roe >= cfg.tier1_start:
        active = True
        stage = max(stage, 1)
        floor = cfg.tier1_floor
    else:
        floor = prev_floor

    if active and prev_floor is not None and floor is not None:
        floor = max(float(prev_floor), float(floor))

    now_ts = time.time()
    state.update({
        "position_uid": pos_uid,
        "profit_lock_active": active,
        "peak_net_roe": peak_roe,
        "profit_lock_floor": floor,
        "profit_lock_stage": stage,
        "last_profit_lock_update": now_ts,
        "profit_lock_version": "NET_ROE_V2",
    })
    position["profit_lock_active"] = active
    position["peak_net_roe"] = peak_roe
    position["profit_lock_floor"] = floor
    position["profit_lock_stage"] = stage
    position["last_profit_lock_update"] = now_ts

    meta = {
        "position_uid": pos_uid,
        "profit_lock_active": active,
        "peak_net_roe": peak_roe,
        "current_net_roe": current_roe,
        "profit_lock_floor": floor,
        "profit_lock_stage": stage,
        "profit_lock_version": "NET_ROE_V2",
    }
    if active and floor is not None and has_reached_net_roe_floor(current_roe, floor):
        return True, "EXIT_BY_NET_ROE_PROFIT_LOCK", meta
    return False, None, meta

    # 結合歷史最高價/最低價（若有）推算峰值
    entry_p = float(position.get("entry_price") or 0.0)
    if entry_p > 0:
        favorable_p = (
            max(float(position.get("highest_price") or entry_p), current_price)
            if pos_side == "LONG"
            else min(float(position.get("lowest_price") or entry_p), current_price)
        )
        favorable_roe = calculate_net_roe_pct(position, favorable_p, pos_side)
        if favorable_roe is not None and math.isfinite(favorable_roe):
            saved_peak = max(saved_peak, favorable_roe)

    peak_roe = max(saved_peak, current_roe)

    # 創新高即刻更新
    position["highest_net_roe"] = peak_roe
    position["peak_net_roe_pct"] = peak_roe
    state["peak_net_roe_pct"] = peak_roe

    # 檢查是否啟動（達 tier1_start）
    is_armed = bool(
        state.get("armed")
        or position.get("profit_lock_armed")
        or (peak_roe >= cfg.tier1_start)
        or math.isclose(peak_roe, cfg.tier1_start, rel_tol=1e-9, abs_tol=1e-9)
    )
    state["armed"] = is_armed
    position["profit_lock_armed"] = is_armed

    meta: Dict[str, Any] = {
        "current_net_roe_pct": round(current_roe, 4),
        "peak_net_roe_pct": round(peak_roe, 4),
        "armed": is_armed,
        "floor_net_roe_pct": None,
        "lock_tier": 0,
        "profit_lock_rule": "CONFIGURABLE_TIERED_NET_ROE_LOCK",
    }

    if not is_armed:
        return False, None, meta

    # 已啟動鎖利：計算當前階梯底線
    floor, tier = tiered_net_roe_floor(peak_roe, config=cfg)
    state["floor_net_roe_pct"] = floor
    state["lock_tier"] = tier
    meta["floor_net_roe_pct"] = floor
    meta["lock_tier"] = tier

    if floor is not None and has_reached_net_roe_floor(current_roe, floor):
        meta["cause"] = (
            f"淨 ROE 鎖利觸發 (EXIT_BY_RATCHET_PROFIT_LOCK): "
            f"最高 ROE {peak_roe:.2f}% (第 {tier} 階段) 跌破鎖利底線 {floor:.2f}%，"
            f"當前淨 ROE {current_roe:.2f}%"
        )
        return True, "EXIT_BY_RATCHET_PROFIT_LOCK", meta

    return False, None, meta
