"""Sole 2-exit system for 龙虾/USDT (NO percentage hard stop):
Exit A (highest priority): 7-tier progressive anti-washout margin Net ROI trailing TP.
Exit B (before 3.0% activation): Pure closed-bar 3M structure break exit (symmetric LONG/SHORT).
"""

from __future__ import annotations

import math
from typing import Any, Dict, Optional, Tuple

# 唯一一套 7 階漸進收緊抗洗盤移動停利（無任何百分比硬止損，已徹底清除所有舊版鎖利）
SEVEN_TIER_FIXED_BANDS: Tuple[Tuple[int, float, float, float], ...] = (
    (1, 3.0, 5.0, 1.0),
    (2, 5.0, 7.0, 2.0),
    (3, 7.0, 8.0, 4.0),
    (4, 8.0, 10.0, 5.0),
)
# (tier, min_peak, max_peak, structure_keep_ratio, flash_crash_keep_ratio, struct_drawback_pct, flash_drawback_pct)
SEVEN_TIER_TRAIL_BANDS: Tuple[Tuple[int, float, float, float, float, int, int], ...] = (
    (5, 10.0, 20.0, 0.60, 0.45, 40, 55),
    (6, 20.0, 40.0, 0.72, 0.58, 28, 42),
    (7, 40.0, 1e9, 0.82, 0.70, 18, 30),
)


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

        _tier = 0
        _floor = 0.0
        for t_idx, lo, hi, fl in SEVEN_TIER_FIXED_BANDS:
            if lo <= peak_net_roi_pct < hi:
                _tier, _floor = t_idx, fl
                break
        if _tier == 0 and peak_net_roi_pct >= 10.0:
            for t_idx, lo, hi, s_keep, f_keep, s_db, f_db in SEVEN_TIER_TRAIL_BANDS:
                if lo <= peak_net_roi_pct < hi:
                    _tier = t_idx
                    _floor = round(peak_net_roi_pct * s_keep, 2)
                    break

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
                f"無硬止損模式｜第{_tier}階鎖利（峰值 +{peak_net_roi_pct:.2f}% / 底線 +{_floor:.2f}% / 接回 {re_cnt}/2）"
                if _tier > 0
                else f"無硬止損模式｜未啟動（峰值 +{peak_net_roi_pct:.2f}% / 需達 +3.0% / 接回 {re_cnt}/2）"
            ),
        }

        # 第 1~4 階：盤中即時跌破保底鎖利線即市價全平
        for t_idx, lo, hi, fl in SEVEN_TIER_FIXED_BANDS:
            if lo <= peak_net_roi_pct < hi:
                if net_roi_pct < fl:
                    return {
                        "reason": f"EMERGENCY_7TIER_{t_idx}_{side_u}",
                        "zh_label": f"{t_idx}階鎖利({int(lo)}%保{int(fl)}%){side_zh}",
                        "exit_category": "PROFIT_LOCK_EXIT",
                        "reduce_only": True,
                        "order_type": "MARKET",
                        "lock_tier": t_idx,
                        "peak_net_roi_pct": peak_net_roi_pct,
                        "net_roi_pct": net_roi_pct,
                    }
                break

        # 第 5~7 階：漸進收緊（(b) 閃崩硬底線 Tick 級；(a) 破軌回吐結構止盈需已收線 1M 破中軌）
        if peak_net_roi_pct >= 10.0:
            for t_idx, lo, hi, s_keep, f_keep, s_db, f_db in SEVEN_TIER_TRAIL_BANDS:
                if lo <= peak_net_roi_pct < hi:
                    if net_roi_pct < peak_net_roi_pct * f_keep:
                        return {
                            "reason": f"EMERGENCY_7TIER_{t_idx}_FLASH_{side_u}",
                            "zh_label": f"{t_idx}階閃崩硬底線{side_zh}",
                            "exit_category": "PROFIT_LOCK_EXIT",
                            "reduce_only": True,
                            "order_type": "MARKET",
                            "lock_tier": t_idx,
                            "peak_net_roi_pct": peak_net_roi_pct,
                            "net_roi_pct": net_roi_pct,
                        }
                    if net_roi_pct < peak_net_roi_pct * s_keep and closed_1m is not None and mid_1m > 0:
                        last_close_1m = float(closed_1m["close"].iloc[-1])
                        broke_mid = (last_close_1m < mid_1m) if side_u == "LONG" else (last_close_1m > mid_1m)
                        if broke_mid:
                            return {
                                "reason": f"EMERGENCY_7TIER_{t_idx}_TRAIL_{side_u}",
                                "zh_label": f"{t_idx}階破軌回吐{s_db}%{side_zh}",
                                "exit_category": "PROFIT_LOCK_EXIT",
                                "reduce_only": True,
                                "order_type": "MARKET",
                                "lock_tier": t_idx,
                                "peak_net_roi_pct": peak_net_roi_pct,
                                "net_roi_pct": net_roi_pct,
                            }
                    break

    # ── 出口 B1（Tick 級潰敗熔斷，無百分比硬止損）：盤中即時價強勢穿破 1M KC 反側外軌立即市價全平 ──
    if closed_1m is not None and len(closed_1m) >= 1:
        upper_1m = float(closed_1m["kc_upper"].iloc[-1]) if "kc_upper" in closed_1m.columns else 0.0
        lower_1m = float(closed_1m["kc_lower"].iloc[-1]) if "kc_lower" in closed_1m.columns else 0.0
        if side_u == "LONG" and lower_1m > 0 and current_price < lower_1m:
            return {
                "reason": "EMERGENCY_1M_OUTER_COLLAPSE_LONG",
                "zh_label": "破1M下軌潰敗平多",
                "exit_category": "STRUCTURE_BREAK_EXIT",
                "reduce_only": True,
                "order_type": "MARKET",
            }
        if side_u == "SHORT" and upper_1m > 0 and current_price > upper_1m:
            return {
                "reason": "EMERGENCY_1M_OUTER_COLLAPSE_SHORT",
                "zh_label": "破1M上軌潰敗平空",
                "exit_category": "STRUCTURE_BREAK_EXIT",
                "reduce_only": True,
                "order_type": "MARKET",
            }

    # ── 出口 B2（已收線 3M 趨勢結構破位離場，防單根插針）──
    if closed_1m is not None and len(closed_1m) >= 1 and closed_3m is not None and len(closed_3m) >= 2:
        last_close_1m = float(closed_1m["close"].iloc[-1])
        mid3_curr = float(closed_3m["kc_middle"].iloc[-1])
        mid3_prev = float(closed_3m["kc_middle"].iloc[-2])

        # 破位快速通道空單防誤平保護
        if side_u == "SHORT" and extra.get("is_fast_track_short"):
            entry_ts_ms = _extract_entry_ts_ms(position)
            bars_held = int((closed_1m["open_time"].astype(float) > entry_ts_ms).sum()) if (entry_ts_ms > 0 and "open_time" in closed_1m.columns) else 2
            if bars_held < 2:
                if mid_1m > 0 and last_close_1m > mid_1m:
                    return {
                        "reason": "EMERGENCY_FAST_TRACK_FAIL_SHORT",
                        "zh_label": "破位失敗平空",
                        "exit_category": "STRUCTURE_BREAK_EXIT",
                        "reduce_only": True,
                        "order_type": "MARKET",
                    }
                return None

        e5_down = False
        e5_up = False
        if closed_5m is not None and len(closed_5m) >= 2:
            col_5m = "ema7" if "ema7" in closed_5m.columns else ("kc_middle" if "kc_middle" in closed_5m.columns else "close")
            try:
                e5_c = float(closed_5m[col_5m].iloc[-1])
                e5_p = float(closed_5m[col_5m].iloc[-2])
                e5_down = e5_c < e5_p
                e5_up = e5_c > e5_p
            except (KeyError, TypeError, ValueError, IndexError):
                pass

        if side_u == "LONG" and last_close_1m < mid3_curr and (mid3_curr < mid3_prev or e5_down):
            return {
                "reason": "EMERGENCY_3M_STRUCTURE_BREAK_LONG",
                "zh_label": "3M結構破位平多",
                "exit_category": "STRUCTURE_BREAK_EXIT",
                "reduce_only": True,
                "order_type": "MARKET",
            }
        if side_u == "SHORT" and last_close_1m > mid3_curr and (mid3_curr > mid3_prev or e5_up):
            return {
                "reason": "EMERGENCY_3M_STRUCTURE_BREAK_SHORT",
                "zh_label": "3M結構破位平空",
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
