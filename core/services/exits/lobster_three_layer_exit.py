"""Sole 2-exit system for 龙虾/USDT (NO percentage hard stop):
Exit A (highest priority): 7-tier progressive anti-washout margin Net ROI trailing TP.
Exit B (before 3.0% activation): Pure closed-bar 3M structure break exit (symmetric LONG/SHORT).
"""

from __future__ import annotations

import math
from typing import Any, Dict, Optional, Tuple

# 唯一一套階梯移動停利（10% 前固定 4 階；10% 起每 +3% 升一階、回吐 5% 盤中即時全平）
SEVEN_TIER_FIXED_BANDS: Tuple[Tuple[int, float, float, float], ...] = (
    (1, 3.0, 5.0, 1.0),
    (2, 5.0, 7.0, 2.0),
    (3, 7.0, 8.0, 4.0),
    (4, 8.0, 10.0, 5.0),
)
STEP_LOCK_START_PCT = 10.0
STEP_LOCK_INCREMENT_PCT = 3.0
STEP_LOCK_DRAWBACK_PCT = 5.0


def compute_step_lock_tier_and_floor(peak_net_roi_pct: float) -> Tuple[int, float, float]:
    """Return (tier, milestone_pct, floor_pct) for margin Net ROI %."""
    if not math.isfinite(peak_net_roi_pct) or peak_net_roi_pct < 3.0:
        return 0, 0.0, 0.0
    for t_idx, lo, hi, fl in SEVEN_TIER_FIXED_BANDS:
        if lo <= peak_net_roi_pct < hi:
            return t_idx, lo, fl
    steps = int((peak_net_roi_pct - STEP_LOCK_START_PCT) // STEP_LOCK_INCREMENT_PCT)
    milestone = STEP_LOCK_START_PCT + steps * STEP_LOCK_INCREMENT_PCT
    floor = round(milestone - STEP_LOCK_DRAWBACK_PCT, 2)
    return 5 + steps, milestone, floor


def _extract_entry_ts_ms(position: Any) -> int:
    if isinstance(position, dict):
        data = position
    elif callable(getattr(position, "to_dict", None)):
        data = position.to_dict()
    else:
        data = vars(position)
    for key in (
        "entry_kline_open_time",
        "open_timestamp_ms",
        "open_timestamp",
        "entry_timestamp",
    ):
        try:
            val = float(data.get(key) or 0.0)
        except (TypeError, ValueError, OverflowError):
            val = 0.0
        if math.isfinite(val) and val > 0:
            return int(val * 1000.0) if val < 1e11 else int(val)
    return 0


def _closed_rows(frame: Any):
    if frame is None or len(frame) == 0:
        return None
    if hasattr(frame, "columns") and "is_closed" in frame.columns:
        closed = frame[frame["is_closed"] != False]  # noqa: E712
        return closed if len(closed) > 0 else None
    return frame


def compute_position_net_roi_pct(
    position: Any,
    current_price: float,
    *,
    fee_rate: float = 0.0005,
) -> Optional[float]:
    """Precision margin Net ROI % using initial_margin = (entry_price * qty) / leverage."""
    side_u = str(
        position.get("side") if isinstance(position, dict) else getattr(position.side, "value", position.side)
    ).upper()
    if side_u not in {"LONG", "SHORT"} or not (math.isfinite(current_price) and current_price > 0):
        return None
    data = (
        position if isinstance(position, dict)
        else position.to_dict() if callable(getattr(position, "to_dict", None))
        else vars(position)
    )
    entry_price = float(data.get("entry_price") or 0.0)
    qty = float(data.get("qty") or data.get("quantity") or data.get("amount") or 0.0)
    leverage = max(float(data.get("leverage") or 5.0), 1.0)
    if entry_price <= 0:
        return None
    if qty <= 0:
        qty = 1.0
    initial_margin_usdt = (entry_price * qty) / leverage
    if initial_margin_usdt <= 0:
        return None
    unrealized_pnl = (
        (current_price - entry_price) * qty if side_u == "LONG"
        else (entry_price - current_price) * qty
    )
    open_fee = entry_price * qty * fee_rate
    est_close_fee = current_price * qty * fee_rate
    return ((unrealized_pnl - open_fee - est_close_fee) / initial_margin_usdt) * 100.0


def evaluate_lobster_tick_emergency_exit(
    position: Any,
    frame_1m: Any,
    frame_3m: Any,
    current_price: float,
    *,
    frame_5m: Any = None,
) -> Optional[Dict[str, Any]]:
    """Sole 2-exit evaluator (NO percentage hard stop):
    Exit A (highest priority): 7-tier progressive anti-washout margin Net ROI trailing TP.
    Exit B (before 3.0% activation): Pure closed-bar 3M structure break exit (symmetric LONG/SHORT).
    """
    side_u = str(
        position.get("side") if isinstance(position, dict) else getattr(position.side, "value", position.side)
    ).upper()
    if side_u not in {"LONG", "SHORT"} or not (math.isfinite(current_price) and current_price > 0):
        return None
    entry_price = float(
        (position.get("entry_price") if isinstance(position, dict) else getattr(position, "entry_price", 0.0)) or 0.0
    )
    if entry_price <= 0:
        return None
    extra = position.get("extra") if isinstance(position, dict) else getattr(position, "extra", None)
    if not isinstance(extra, dict):
        extra = {}

    closed_1m = _closed_rows(frame_1m)
    closed_3m = _closed_rows(frame_3m)
    closed_5m = _closed_rows(frame_5m)
    mid_1m = float(closed_1m["kc_middle"].iloc[-1]) if (closed_1m is not None and "kc_middle" in closed_1m.columns) else 0.0
    side_zh = "平多" if side_u == "LONG" else "平空"

    # ── 出口 A（最高優先級）：7 階漸進收緊抗洗盤移動停利（peak_net_roi_pct >= 3.0% 啟動）──
    net_roi_pct = compute_position_net_roi_pct(position, current_price)
    if net_roi_pct is not None and math.isfinite(net_roi_pct):
        pos_key = str(
            (position.get("position_uid") or position.get("position_id") or _extract_entry_ts_ms(position))
            if isinstance(position, dict)
            else (getattr(position, "position_uid", "") or getattr(position, "position_id", "") or _extract_entry_ts_ms(position))
        )
        if pos_key and extra.get("_peak_roi_pos_key") != pos_key:
            extra["_peak_roi_pos_key"] = pos_key
            extra["peak_net_roi_pct"] = 0.0
            extra["lock_tier"] = 0
            extra["lock_floor_pct"] = 0.0

        peak_net_roi_pct = max(float(extra.get("peak_net_roi_pct") or 0.0), net_roi_pct)
        extra["peak_net_roi_pct"] = round(peak_net_roi_pct, 4)
        extra["current_net_roi_pct"] = round(net_roi_pct, 4)

        _tier, _milestone, _floor = compute_step_lock_tier_and_floor(peak_net_roi_pct)
        re_cnt = int(extra.get("re_entry_count_in_wave") or 0)
        extra["lock_tier"] = _tier
        extra["lock_floor_pct"] = _floor
        extra["net_roi_profit_lock_state"] = {
            "active": _tier > 0,
            "tier": _tier,
            "peak_net_roi": round(peak_net_roi_pct, 2),
            "current_net_roi": round(net_roi_pct, 2),
            "locked_roi_floor": _floor,
            "re_entry_count_in_wave": re_cnt,
            "rule": (
                f"無硬止損模式｜第{_tier}階鎖利({int(_milestone)}%保{int(_floor)}%)（峰值 +{peak_net_roi_pct:.2f}% / 底線 +{_floor:.2f}% / 接回 {re_cnt}/2）"
                if _tier > 0
                else f"無硬止損模式｜未啟動（峰值 +{peak_net_roi_pct:.2f}% / 需達 +3.0% / 接回 {re_cnt}/2）"
            ),
        }

        # 全階梯統一：盤中即時跌破當前鎖利底線立即市價全平（10%+ 每+3%升一階、回吐5%）
        if _tier > 0 and net_roi_pct < _floor:
            return {
                "reason": f"EMERGENCY_STEP_LOCK_T{_tier}_{side_u}",
                "zh_label": f"{_tier}階鎖利({int(_milestone)}%保{int(_floor)}%){side_zh}",
                "exit_category": "PROFIT_LOCK_EXIT",
                "reduce_only": True,
                "order_type": "MARKET",
                "lock_tier": _tier,
                "peak_net_roi_pct": peak_net_roi_pct,
                "net_roi_pct": net_roi_pct,
            }

    # ── 出口 B1（Tick 級潰敗熔斷，無百分比硬止損）：盤中即時價強勢穿破 1M KC 反側外軌立即市價全平 ──
    if closed_1m is not None and len(closed_1m) >= 1:
        upper_1m = float(closed_1m["kc_upper"].iloc[-1]) if "kc_upper" in closed_1m.columns else 0.0
        lower_1m = float(closed_1m["kc_lower"].iloc[-1]) if "kc_lower" in closed_1m.columns else 0.0
        if side_u == "LONG" and lower_1m > 0 and current_price < lower_1m:
            return {
                "reason": "EMERGENCY_1M_OUTER_COLLAPSE_LONG",
                "zh_label": "穿軌潰敗平多",
                "exit_category": "STRUCTURE_BREAK_EXIT",
                "reduce_only": True,
                "order_type": "MARKET",
            }
        if side_u == "SHORT" and upper_1m > 0 and current_price > upper_1m:
            return {
                "reason": "EMERGENCY_1M_OUTER_COLLAPSE_SHORT",
                "zh_label": "穿軌潰敗平空",
                "exit_category": "STRUCTURE_BREAK_EXIT",
                "reduce_only": True,
                "order_type": "MARKET",
            }

    # ── 出口 B2（提早有效破 1M KC 中軌 ±0.08% 緩衝 + MA1/MA3 交叉逃命，解決太晚平多/平空）──
    if closed_1m is not None and len(closed_1m) >= 3 and mid_1m > 0:
        closes_1m = closed_1m["close"].astype(float)
        ma1 = float(closes_1m.iloc[-1])
        ma3 = float(closes_1m.rolling(3).mean().iloc[-1])
        if side_u == "LONG" and ma1 < mid_1m * (1.0 - 0.0008) and ma1 < ma3:
            return {
                "reason": "EMERGENCY_1M_MID_CROSS_LONG",
                "zh_label": "破中軌死叉平多",
                "exit_category": "STRUCTURE_BREAK_EXIT",
                "reduce_only": True,
                "order_type": "MARKET",
            }
        if side_u == "SHORT" and ma1 > mid_1m * (1.0 + 0.0008) and ma1 > ma3:
            return {
                "reason": "EMERGENCY_1M_MID_CROSS_SHORT",
                "zh_label": "破中軌金叉平空",
                "exit_category": "STRUCTURE_BREAK_EXIT",
                "reduce_only": True,
                "order_type": "MARKET",
            }
    return None


def evaluate_lobster_three_layer_exit(
    frame_1m: Any,
    position: Any,
    current_price: float,
    *,
    frame_3m: Any = None,
    frame_5m: Any = None,
    frame_15m: Any = None,
    now_ms: Any = None,
    min_notional: float = 5.0,
) -> Tuple[Optional[str], float, Dict[str, Any]]:
    """Evaluate sole 2-exit system (7-tier trailing TP + pure 3M structure break, NO hard stop)."""
    emergency_ev = evaluate_lobster_tick_emergency_exit(
        position, frame_1m, frame_3m, float(current_price or 0.0), frame_5m=frame_5m,
    )
    if emergency_ev is not None:
        return str(emergency_ev["reason"]), 1.0, {
            "stage": -1,
            "exit_reason": emergency_ev["reason"],
            **emergency_ev,
        }
    return None, 0.0, {"reason": "HOLD", "no_hard_stop_mode": True}
