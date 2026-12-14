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
            "max_ema3_kc_spread",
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
    """Return (tier, milestone_pct, current_lock_floor_roi) for 5x leverage step trailing profit lock:
    - < 10%: no profit lock (tier=0, floor=0.0)
    - >= 10%: every +5% milestone step:
      * 10% ~ < 20%: -40% drawdown (retain 60%: 10%->6%, 15%->9%)
      * 20% ~ < 40%: -30% drawdown (retain 70%: 20%->14%, 25%->17.5%, 30%->21%, 35%->24.5%)
      * 40% ~ < 50%: -20% drawdown (retain 80%: 40%->32%, 45%->36%)
      * >= 50%:      -10% drawdown (retain 90%: 50%->45%, 55%->49.5%, 60%->54%...)
    """
    if not math.isfinite(peak_net_roi_pct) or peak_net_roi_pct < 10.0:
        return 0, 0.0, 0.0
    step_idx = int((peak_net_roi_pct - 10.0) // 5.0)
    milestone = 10.0 + step_idx * 5.0
    if milestone < 20.0:
        retain = 0.60
    elif milestone < 40.0:
        retain = 0.70
    elif milestone < 50.0:
        retain = 0.80
    else:
        retain = 0.90
    return 1 + step_idx, milestone, round(milestone * retain, 2)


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
                else f"無硬止損模式｜未啟動（最高淨ROI +{peak_net_roi_pct:.2f}% / 需達 +10.0% / 延續接回 {re_cnt}/2）"
            ),
        }

        # 10% 起步階梯式移動鎖利（peak_roe >= 10% 由本條完全接管）
        if tier >= 1 and net_roi_pct <= current_lock_floor_roi:
            return {
                "reason": f"EXIT_7TIER_LOCK_T{tier}_{side_u}",
                "zh_label": f"第{tier}階鎖利({int(milestone)}%保{current_lock_floor_roi:.1f}%){side_zh}",
                "exit_category": "PROFIT_LOCK_EXIT",
                "direct_market_exit": True,
                "reduce_only": True,
                "order_type": "MARKET",
                "tier": tier,
                "peak_net_roi_pct": peak_net_roi_pct,
                "net_roi_pct": net_roi_pct,
                "current_lock_floor_roi": current_lock_floor_roi,
            }

        # 規則 3：浮盈 5.0% ~ 9.9% 保本防線（回落至 <= 1.5% 立即市價平倉，確保覆蓋手續費與滑價）
        if 5.0 <= peak_net_roi_pct < 10.0 and net_roi_pct <= 1.5:
            return {
                "reason": "EXIT_BREAKEVEN_GUARD_1_5PCT",
                "zh_label": f"浮盈5%保本防線(+1.5%){side_zh}",
                "exit_category": "PROFIT_LOCK_EXIT",
                "direct_market_exit": True,
                "reduce_only": True,
                "order_type": "MARKET",
                "peak_net_roi_pct": peak_net_roi_pct,
                "net_roi_pct": net_roi_pct,
            }

    # 取得 3M EMA3 與 3M ATR（供規則 2 使用）
    closed_3m_pre = _closed_rows(frame_3m)
    e3_c_pre = e3_p_pre = atr_3m_pre = 0.0
    if closed_3m_pre is not None and len(closed_3m_pre) >= 2:
        try:
            _e3_pre_s = (
                closed_3m_pre["ema3"].astype(float)
                if "ema3" in closed_3m_pre.columns
                else closed_3m_pre["close"].astype(float).ewm(span=3, adjust=False).mean()
            )
            _ec, _ep = float(_e3_pre_s.iloc[-1]), float(_e3_pre_s.iloc[-2])
            if math.isfinite(_ec) and math.isfinite(_ep) and _ec > 0 and _ep > 0:
                e3_c_pre, e3_p_pre = _ec, _ep
            if "atr" in closed_3m_pre.columns:
                _a3 = float(closed_3m_pre["atr"].iloc[-1])
                if math.isfinite(_a3) and _a3 > 0:
                    atr_3m_pre = _a3
        except (KeyError, TypeError, ValueError, IndexError):
            e3_c_pre = e3_p_pre = atr_3m_pre = 0.0

    # 規則 2(2)：1M 極端反向吞噬緊急反應（單根 1M 反向實體 > 1.8 * 1M_ATR 且收盤穿過 3M EMA3，無需等 3M 收線）
    atr_1m = float(closed_1m["atr"].iloc[-1]) if (closed_1m is not None and "atr" in closed_1m.columns) else 0.0
    if not math.isfinite(atr_1m) or atr_1m < 0:
        atr_1m = 0.0
    if closed_1m is not None and len(closed_1m) >= 1 and c1 > 0 and atr_1m > 0 and e3_c_pre > 0:
        o1_ex = float(closed_1m["open"].iloc[-1]) if "open" in closed_1m.columns else c1
        if side_u == "LONG" and (o1_ex - c1) > 1.8 * atr_1m and c1 < e3_c_pre:
            return {
                "reason": "EXIT_1M_EXTREME_ENGULF",
                "zh_label": "1M極端長黑吞噬穿EMA3緊急平多",
                "exit_category": "STRUCTURE_BREAK_EXIT",
                "direct_market_exit": True,
                "reduce_only": True,
                "order_type": "MARKET",
            }
        if side_u == "SHORT" and (c1 - o1_ex) > 1.8 * atr_1m and c1 > e3_c_pre:
            return {
                "reason": "EXIT_1M_EXTREME_ENGULF",
                "zh_label": "1M極端長紅吞噬穿EMA3緊急平空",
                "exit_category": "STRUCTURE_BREAK_EXIT",
                "direct_market_exit": True,
                "reduce_only": True,
                "order_type": "MARKET",
            }

    # ── 開倉同根 1M K 棒防秒平保護（除鎖利、保本防線、極端吞噬外，禁止同根秒平）──
    _entry_ts_ms_guard = _extract_entry_ts_ms(position)
    if _entry_ts_ms_guard > 0 and closed_1m is not None and len(closed_1m) >= 1 and "timestamp" in closed_1m.columns:
        try:
            _last_bar_ts = float(closed_1m["timestamp"].iloc[-1])
            _last_bar_ts_ms = int(_last_bar_ts * 1000.0) if _last_bar_ts < 1e11 else int(_last_bar_ts)
            if _last_bar_ts_ms <= _entry_ts_ms_guard:
                return None
        except (TypeError, ValueError):
            pass

    # 規則 1：開倉初期結構失效保護（3 根 1M 結構確認版，EXIT_STRUCTURE_INVALIDATED，不觸發 LAST_EXIT_SL_LOCK）
    if closed_1m is not None and len(closed_1m) >= 3 and mid_1m > 0 and c1 > 0:
        _bars_held_r1 = len(closed_1m)
        if _entry_ts_ms_guard > 0 and "timestamp" in closed_1m.columns:
            try:
                _ts_r1 = [float(v) * 1000.0 if float(v) < 1e11 else float(v) for v in closed_1m["timestamp"].tolist()]
                _bars_held_r1 = sum(1 for tv in _ts_r1 if tv > _entry_ts_ms_guard)
            except (TypeError, ValueError):
                _bars_held_r1 = len(closed_1m)
        if _bars_held_r1 >= 3:
            c2 = float(closed_1m["close"].iloc[-2])
            c3 = float(closed_1m["close"].iloc[-3])
            m2 = float(closed_1m["kc_middle"].iloc[-2]) if "kc_middle" in closed_1m.columns else mid_1m
            m3 = float(closed_1m["kc_middle"].iloc[-3]) if "kc_middle" in closed_1m.columns else m2
            # 條件 A：1M 中軌連續 3 根收破 + 斜率反轉 + 最新收盤同時失守 3M EMA3
            cond_a = (
                (c1 < mid_1m and c2 < m2 and c3 < m3 and mid_1m < m2 and (e3_c_pre <= 0 or c1 < e3_c_pre))
                if side_u == "LONG"
                else (c1 > mid_1m and c2 > m2 and c3 > m3 and mid_1m > m2 and (e3_c_pre <= 0 or c1 > e3_c_pre))
            )
            # 條件 B：進場參考結構點（開倉前 5 根 1M 波段低點/高點）失守超過 0.8 * 1M_ATR
            cond_b = False
            if atr_1m > 0:
                ref_low = float(extra.get("entry_ref_swing_low") or 0.0)
                ref_high = float(extra.get("entry_ref_swing_high") or 0.0)
                if side_u == "LONG" and ref_low > 0 and c1 < (ref_low - 0.8 * atr_1m):
                    cond_b = True
                elif side_u == "SHORT" and ref_high > 0 and c1 > (ref_high + 0.8 * atr_1m):
                    cond_b = True
            if cond_a or cond_b:
                return {
                    "reason": "EXIT_STRUCTURE_INVALIDATED",
                    "zh_label": f"初期3根結構失效{side_zh}",
                    "exit_category": "STRUCTURE_BREAK_EXIT",
                    "skip_sl_lock": True,
                    "direct_market_exit": True,
                    "reduce_only": True,
                    "order_type": "MARKET",
                }

    # 規則 2(1)：3M EMA3 正式轉向平倉（含最小斜率死區 deadzone = max(0.15*3M_ATR, entry_price*0.0005)）
    if e3_c_pre > 0 and e3_p_pre > 0 and c1 > 0:
        deadzone = max(0.15 * atr_3m_pre, entry_price * 0.0005)
        if side_u == "LONG" and (e3_p_pre - e3_c_pre) >= deadzone and c1 < e3_c_pre:
            return {
                "reason": "EXIT_3M_EMA3_REVERSAL_LONG",
                "zh_label": "3M EMA3轉向下(過死區)破線平多",
                "exit_category": "STRUCTURE_BREAK_EXIT",
                "direct_market_exit": True,
                "reduce_only": True,
                "order_type": "MARKET",
            }
        if side_u == "SHORT" and (e3_c_pre - e3_p_pre) >= deadzone and c1 > e3_c_pre:
            return {
                "reason": "EXIT_3M_EMA3_REVERSAL_SHORT",
                "zh_label": "3M EMA3轉向上(過死區)破線平空",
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
