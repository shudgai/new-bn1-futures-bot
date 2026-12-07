"""Shared staged net-ROE lock used by scan-time and final-exit validation."""
from dataclasses import dataclass
import math
from typing import Optional, Tuple, Dict, Any


@dataclass(frozen=True)
class NetRoeLockConfig:
    """Arm at +10%, lock +4%, then rise to +12% at a +20% peak."""
    tier1_start: float = 10.0
    tier1_floor: float = 4.0
    tier2_start: float = 20.0
    tier2_floor: float = 12.0
    tier2_giveback: float = 8.0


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
    trailing_giveback_pct: Optional[float] = None,
) -> Tuple[Optional[float], int]:
    """Return +4% at a +10% peak, +12% at +20%, then trail by 8 points."""
    try:
        cfg = config or DEFAULT_LOCK_CONFIG
        peak = float(peak_net_roe_pct)
        if not math.isfinite(peak) or peak < cfg.tier1_start:
            return None, 0
        if peak < cfg.tier2_start:
            span = cfg.tier2_start - cfg.tier1_start
            floor_span = cfg.tier2_floor - cfg.tier1_floor
            return cfg.tier1_floor + (peak - cfg.tier1_start) * floor_span / span, 1
        giveback = max(
            cfg.tier2_giveback,
            float(trailing_giveback_pct or 0.0),
        )
        return max(cfg.tier2_floor, peak - giveback), 2
    except (TypeError, ValueError, OverflowError):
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
        from core.services.exits.staged_profit_lock import (
            calculate_staged_net_pnl_and_roe,
        )

        _, net_roe, _, _ = calculate_staged_net_pnl_and_roe(
            position, curr_price, pos_side,
        )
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
    單筆持倉之 Net ROE 動態鎖利：
    - Peak Net ROE 達 10% 啟動，底線由 +4% 緩升至峰值 +20% 時的 +12%。
      峰值超過 +20% 後，底線以峰值減 8 個百分點追蹤。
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

    extra = position.get("extra") if isinstance(position.get("extra"), dict) else {}
    pos_uid = str(
        position.get("position_uid")
        or extra.get("position_uid")
        or position.get("position_id")
        or position.get("id")
        or (
            f"{position.get('symbol', '')}:{pos_side}:"
            f"{position.get('open_timestamp_ms') or position.get('open_timestamp')}:"
            f"{position.get('entry_price')}:{position.get('qty', position.get('quantity'))}"
        )
    )
    state = position.get("net_roe_profit_lock_state")
    same_position = isinstance(state, dict) and state.get("position_uid") == pos_uid
    same_rule = (
        same_position
        and state.get("profit_lock_version") == "NET_ROE_10_20_4_12_V1"
    )
    if not same_position:
        state = {
            "position_uid": pos_uid,
            "profit_lock_active": False,
            "peak_net_roe": current_roe,
            "profit_lock_floor": None,
            "profit_lock_stage": 0,
            "profit_lock_version": "NET_ROE_10_20_4_12_V1",
        }
        position["net_roe_profit_lock_state"] = state

    prev_peak = state.get("peak_net_roe")
    if prev_peak is None or not math.isfinite(float(prev_peak)):
        peak_roe = current_roe
    else:
        peak_roe = max(float(prev_peak), current_roe)

    active = bool(state.get("profit_lock_active", False)) if same_rule else False
    stage = int(state.get("profit_lock_stage", 0) or 0) if same_rule else 0
    prev_floor = state.get("profit_lock_floor") if same_rule else None

    if peak_roe >= cfg.tier1_start:
        active = True
        candidate_floor, candidate_stage = tiered_net_roe_floor(peak_roe, cfg)
        stage = max(stage, candidate_stage)
        floor = candidate_floor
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
        "profit_lock_version": "NET_ROE_10_20_4_12_V1",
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
        "profit_lock_version": "NET_ROE_10_20_4_12_V1",
    }
    if active and floor is not None and has_reached_net_roe_floor(current_roe, floor):
        return True, "EXIT_BY_NET_ROE_PROFIT_LOCK", meta
    return False, None, meta
