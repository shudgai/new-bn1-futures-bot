"""Sole 2-exit system for 龙虾/USDT (NO percentage hard stop, NO 5M EMA5 hold veto, 100% symmetric LONG/SHORT):
Exit A (highest direct priority): 7-tier progressive anti-washout margin Net ROI trailing TP (shared `current_lock_floor_roi`).
Exit B (before +3.0% activation): Closed-bar 1M KC midline cross exit (0.08% buffer) + Tick-level opposite 1M outer band collapse.
"""

from __future__ import annotations

import math
from typing import Any, Dict, Optional, Tuple

# 唯一一套 7 階漸進收緊抗洗盤移動停利
SEVEN_TIER_FIXED_BANDS: Tuple[Tuple[int, float, float, float], ...] = (
    (1, 3.0, 5.0, 1.0),
    (2, 5.0, 7.0, 2.0),
    (3, 7.0, 8.0, 4.0),
    (4, 8.0, 10.0, 5.0),
)
MIDLINE_BREAK_BUFFER_PCT = 0.0008  # 0.08% 過濾 1 tick 摩擦毛刺


def reset_exit_dynamic_state(extra: Optional[Dict[str, Any]], state_machine: Any = None) -> None:
    """Clean-reset all dynamic lock state immediately upon position close (position_amt == 0)."""
    if isinstance(extra, dict):
        for key in (
            "peak_net_roi_pct", "current_net_roi_pct", "current_lock_floor_roi",
            "lock_tier", "lock_floor_pct",
            "consolidation_bars_held", "last_consolidation_bar_ts",
            "htf_line_break_streak", "last_htf_break_bar_ts",
            "dynamic_lock_floor_price", "net_roi_profit_lock_state",
            "htf_hold_status", "_peak_roi_pos_key", "high_water_price",
        ):
            extra.pop(key, None)
    if state_machine is not None:
        for attr in ("consolidation_bars_held", "htf_line_break_streak"):
            if hasattr(state_machine, attr):
                setattr(state_machine, attr, 0)


def is_timestamp_cooldown_active(cooldown_until_ts: float, now_ts: Optional[float] = None) -> bool:
    import time as _time
    now_val = float(now_ts if now_ts is not None else _time.time())
    return float(cooldown_until_ts or 0.0) > now_val


def compute_htf_cooldown_until_ts(exit_ts: Optional[float] = None, cooldown_sec: float = 120.0) -> float:
    import time as _time
    base = float(exit_ts if exit_ts is not None else _time.time())
    return base + float(cooldown_sec)


def compute_step_lock_tier_and_floor(peak_net_roi_pct: float) -> Tuple[int, float, float]:
    """Return (tier, milestone_pct, current_lock_floor_roi) for 7-tier margin Net ROI %."""
    if not math.isfinite(peak_net_roi_pct) or peak_net_roi_pct < 3.0:
        return 0, 0.0, 0.0
    for t_idx, lo, hi, fl in SEVEN_TIER_FIXED_BANDS:
        if lo <= peak_net_roi_pct < hi:
            return t_idx, lo, fl
    if peak_net_roi_pct < 20.0:
        return 5, 10.0, round(peak_net_roi_pct * 0.60, 2)
    if peak_net_roi_pct < 40.0:
        return 6, 20.0, round(peak_net_roi_pct * 0.72, 2)
    return 7, 40.0, round(peak_net_roi_pct * 0.82, 2)


def _compute_lock_floor_price(
    side_u: str,
    entry_price: float,
    leverage: float,
    floor_roi_pct: float,
    fee_rate: float = 0.0005,
) -> float:
    if entry_price <= 0 or leverage <= 0 or floor_roi_pct <= 0:
        return 0.0
    # Approximate price corresponding to net_roi_pct == floor_roi_pct
    delta_pct = (floor_roi_pct / 100.0) / leverage + 2.0 * fee_rate
    if side_u == "LONG":
        return round(entry_price * (1.0 + delta_pct), 8)
    return round(entry_price * (1.0 - delta_pct), 8)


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
    **_kwargs,
) -> Optional[Dict[str, Any]]:
    """Sole 2-exit evaluator (NO percentage hard stop, NO 5M EMA5 hold veto, 100% symmetric LONG/SHORT):
    Exit A (direct highest priority): 7-tier progressive anti-washout margin Net ROI trailing TP.
    Exit B (before +3.0% activation): Closed-bar 1M KC midline cross exit + Tick-level opposite 1M outer band collapse.
    """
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
    leverage = max(float(data.get("leverage") or 5.0), 1.0)
    if entry_price <= 0:
        return None
    extra = position.get("extra") if isinstance(position, dict) else getattr(position, "extra", None)
    if not isinstance(extra, dict):
        extra = {}

    closed_1m = _closed_rows(frame_1m)
    mid_1m = float(closed_1m["kc_middle"].iloc[-1]) if (closed_1m is not None and "kc_middle" in closed_1m.columns) else 0.0
    c1 = float(closed_1m["close"].iloc[-1]) if (closed_1m is not None and "close" in closed_1m.columns) else 0.0
    side_zh = "平多" if side_u == "LONG" else "平空"

    # ── 出口 A（最高無條件直通優先級）：7 階漸進收緊抗洗盤移動停利（peak_net_roi_pct >= 3.0% 啟動）──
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
            extra["current_lock_floor_roi"] = 0.0
            extra["lock_tier"] = 0
            extra["lock_floor_pct"] = 0.0

        peak_net_roi_pct = max(float(extra.get("peak_net_roi_pct") or 0.0), net_roi_pct)
        extra["peak_net_roi_pct"] = round(peak_net_roi_pct, 4)
        extra["current_net_roi_pct"] = round(net_roi_pct, 4)

        tier, milestone, current_lock_floor_roi = compute_step_lock_tier_and_floor(peak_net_roi_pct)
        re_cnt = int(extra.get("re_entry_count_in_wave") or 0)
        extra["lock_tier"] = tier
        extra["lock_floor_pct"] = current_lock_floor_roi
        extra["current_lock_floor_roi"] = current_lock_floor_roi
        lock_price = _compute_lock_floor_price(side_u, entry_price, leverage, current_lock_floor_roi) if tier > 0 else 0.0
        extra["dynamic_lock_floor_price"] = lock_price
        extra["net_roi_profit_lock_state"] = {
            "active": tier > 0,
            "tier": tier,
            "peak_net_roi": round(peak_net_roi_pct, 2),
            "current_net_roi": round(net_roi_pct, 2),
            "locked_roi_floor": current_lock_floor_roi,
            "current_lock_floor_roi": current_lock_floor_roi,
            "lock_floor_price": lock_price,
            "re_entry_count_in_wave": re_cnt,
            "rule": (
                f"無硬止損模式｜第{tier}階鎖利（最高淨ROI +{peak_net_roi_pct:.2f}% / 鎖利底線 +{current_lock_floor_roi:.2f}% / 延續接回 {re_cnt}/2）"
                if tier > 0
                else f"無硬止損模式｜未啟動（最高淨ROI +{peak_net_roi_pct:.2f}% / 需達 +3.0% / 延續接回 {re_cnt}/2）"
            ),
        }

        # 第 1~4 階（3%->1%, 5%->2%, 7%->4%, 8%->5%）：盤中即時跌破 current_lock_floor_roi 立即無條件直通市價全平
        if 1 <= tier <= 4 and net_roi_pct < current_lock_floor_roi:
            return {
                "reason": f"EXIT_7TIER_LOCK_T{tier}_{side_u}",
                "zh_label": f"{tier}階鎖利({int(milestone)}%保{int(current_lock_floor_roi)}%){side_zh}",
                "exit_category": "PROFIT_LOCK_EXIT",
                "direct_market_exit": True,
                "reduce_only": True,
                "order_type": "MARKET",
                "tier": tier,
                "peak_net_roi_pct": peak_net_roi_pct,
                "net_roi_pct": net_roi_pct,
                "current_lock_floor_roi": current_lock_floor_roi,
            }

        # 第 5~7 階：結構回吐止盈（破 1M KC 中軌）＋ 防閃崩硬底線（Tick 級）
        if tier >= 5:
            closed_broke_1m_mid = (
                (c1 > 0 and mid_1m > 0)
                and ((c1 < mid_1m) if side_u == "LONG" else (c1 > mid_1m))
            )
            if tier == 5:
                flash_floor = round(peak_net_roi_pct * 0.45, 2)
                drawdown_label = "40%"
            elif tier == 6:
                flash_floor = round(peak_net_roi_pct * 0.58, 2)
                drawdown_label = "28%"
            else:
                flash_floor = round(peak_net_roi_pct * 0.70, 2)
                drawdown_label = "18%"

            # (b) 防閃崩硬底線（Tick 級）
            if net_roi_pct < flash_floor:
                return {
                    "reason": f"EXIT_7TIER_LOCK_T{tier}_FLASH_{side_u}",
                    "zh_label": f"{tier}階閃崩硬底線{side_zh}",
                    "exit_category": "PROFIT_LOCK_EXIT",
                    "direct_market_exit": True,
                    "reduce_only": True,
                    "order_type": "MARKET",
                    "tier": tier,
                    "peak_net_roi_pct": peak_net_roi_pct,
                    "net_roi_pct": net_roi_pct,
                    "current_lock_floor_roi": current_lock_floor_roi,
                }
            # (a) 結構回吐止盈（回吐達 current_lock_floor_roi 且已收線 1M 破 1M KC 中軌）
            if net_roi_pct <= current_lock_floor_roi and closed_broke_1m_mid:
                return {
                    "reason": f"EXIT_7TIER_LOCK_T{tier}_STRUCT_{side_u}",
                    "zh_label": f"{tier}階破軌回吐{drawdown_label}{side_zh}",
                    "exit_category": "PROFIT_LOCK_EXIT",
                    "direct_market_exit": True,
                    "reduce_only": True,
                    "order_type": "MARKET",
                    "tier": tier,
                    "peak_net_roi_pct": peak_net_roi_pct,
                    "net_roi_pct": net_roi_pct,
                    "current_lock_floor_roi": current_lock_floor_roi,
                }

    # ── 出口 B（未達 +3.0% 啟動線前）：多空雙向提早有效破 1M 中軌交叉平倉 ＋ 穿反向 1M 外軌潰敗熔斷 ──
    # 完全無視 3M/5M 均線走平或未轉向，絕不硬扛虧損
    if closed_1m is not None and len(closed_1m) >= 1:
        upper_1m = float(closed_1m["kc_upper"].iloc[-1]) if "kc_upper" in closed_1m.columns else 0.0
        lower_1m = float(closed_1m["kc_lower"].iloc[-1]) if "kc_lower" in closed_1m.columns else 0.0
        # (b) Tick 級極端穿「反向」1M 外軌潰敗熔斷
        if side_u == "LONG" and lower_1m > 0 and current_price < lower_1m:
            return {
                "reason": "EMERGENCY_1M_OUTER_COLLAPSE_LONG",
                "zh_label": "穿軌潰敗平多",
                "exit_category": "STRUCTURE_BREAK_EXIT",
                "direct_market_exit": True,
                "reduce_only": True,
                "order_type": "MARKET",
            }
        if side_u == "SHORT" and upper_1m > 0 and current_price > upper_1m:
            return {
                "reason": "EMERGENCY_1M_OUTER_COLLAPSE_SHORT",
                "zh_label": "穿軌潰敗平空",
                "exit_category": "STRUCTURE_BREAK_EXIT",
                "direct_market_exit": True,
                "reduce_only": True,
                "order_type": "MARKET",
            }

    # (a) 已收線有效破 1M KC 中軌交叉逃命（過濾 0.08% 摩擦毛刺，多空嚴格對稱）
    if closed_1m is not None and len(closed_1m) >= 2 and mid_1m > 0 and c1 > 0:
        mid_1m_prev = float(closed_1m["kc_middle"].iloc[-2]) if "kc_middle" in closed_1m.columns else mid_1m
        close_s = closed_1m["close"].astype(float)
        ma1 = float(close_s.iloc[-1])
        ma3 = float(closed_1m["ma3"].iloc[-1]) if "ma3" in closed_1m.columns else float(close_s.tail(3).mean())

        if side_u == "LONG":
            if c1 < mid_1m * (1.0 - MIDLINE_BREAK_BUFFER_PCT) and (ma1 < ma3 or mid_1m < mid_1m_prev):
                return {
                    "reason": "EXIT_1M_MID_CROSS_LONG",
                    "zh_label": "破中軌死叉平多",
                    "exit_category": "STRUCTURE_BREAK_EXIT",
                    "direct_market_exit": True,
                    "reduce_only": True,
                    "order_type": "MARKET",
                }
        else:
            if c1 > mid_1m * (1.0 + MIDLINE_BREAK_BUFFER_PCT) and (ma1 > ma3 or mid_1m > mid_1m_prev):
                return {
                    "reason": "EXIT_1M_MID_CROSS_SHORT",
                    "zh_label": "破中軌金叉平空",
                    "exit_category": "STRUCTURE_BREAK_EXIT",
                    "direct_market_exit": True,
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
    **_kwargs,
) -> Tuple[Optional[str], float, Dict[str, Any]]:
    """Evaluate sole 2-exit system (7-tier direct trailing TP + 1M mid cross / opposite outer collapse)."""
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
