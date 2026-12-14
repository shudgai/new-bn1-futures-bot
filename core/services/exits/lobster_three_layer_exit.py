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

# 多空對稱・防中繼洗盤與大週期結構線（棕色線 5M EMA20）預設參數
HTF_STRUCT_BUFFER_ATR_MULT = 0.25
HTF_STRUCT_BUFFER_PCT = 0.0012
HTF_SPIKE_THRESHOLD_ATR_MULT = 0.80
HTF_SPIKE_THRESHOLD_PCT = 0.0035
CONSOLIDATION_MAX_BARS = 8
CONSOLIDATION_EMA5_CENTER_RATIO = 0.08
POST_HTF_BREAK_COOLDOWN_SEC = 120.0


def reset_exit_dynamic_state(extra: Optional[Dict[str, Any]], state_machine: Any = None) -> None:
    """Clean-reset all dynamic lock and consolidation counters immediately upon position close."""
    if isinstance(extra, dict):
        for key in (
            "peak_net_roi_pct", "current_net_roi_pct", "lock_tier", "lock_floor_pct",
            "consolidation_bars_held", "last_consolidation_bar_ts",
            "htf_line_break_streak", "last_htf_break_bar_ts",
            "dynamic_lock_floor_price", "net_roi_profit_lock_state",
        ):
            extra.pop(key, None)
    if state_machine is not None:
        for attr in ("consolidation_bars_held", "htf_line_break_streak"):
            if hasattr(state_machine, attr):
                setattr(state_machine, attr, 0)


def is_timestamp_cooldown_active(cooldown_until_ts: float, now_ts: Optional[float] = None) -> bool:
    """Timestamp-based anti-whipsaw cooldown (never uses a sticky boolean flag)."""
    import time as _time
    now_val = float(now_ts if now_ts is not None else _time.time())
    return float(cooldown_until_ts or 0.0) > now_val


def compute_htf_cooldown_until_ts(exit_ts: Optional[float] = None, cooldown_sec: float = POST_HTF_BREAK_COOLDOWN_SEC) -> float:
    import time as _time
    base = float(exit_ts if exit_ts is not None else _time.time())
    return base + float(cooldown_sec)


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

        # ── 【快出口 1】峰頂／谷底盤中急回吐即時鎖利（peak_net_roe >= +4.0% 回吐超過 45%）──
        if peak_net_roi_pct >= 4.0 and net_roi_pct <= (peak_net_roi_pct * 0.55):
            return {
                "reason": "EXIT_PEAK_INTRABAR_TRAIL",
                "zh_label": f"峰頂急回吐鎖利{side_zh}",
                "exit_category": "PROFIT_LOCK_EXIT",
                "reduce_only": True,
                "order_type": "MARKET",
                "peak_net_roi_pct": peak_net_roi_pct,
                "net_roi_pct": net_roi_pct,
            }

        # ── 【快出口 2】峰頂／谷底收線破 1M EMA5 轉折鎖利（peak >= +3.5% 且持倉滿 2 根）──
        if closed_1m is not None and len(closed_1m) >= 2:
            _c1_f = float(closed_1m["close"].iloc[-1])
            _o1_f = float(closed_1m["open"].iloc[-1]) if "open" in closed_1m.columns else _c1_f
            _ema5_1m_s = (
                closed_1m["ema5"].astype(float)
                if "ema5" in closed_1m.columns
                else closed_1m["close"].astype(float).ewm(span=5, adjust=False).mean()
            )
            _e5_1m_c = float(_ema5_1m_s.iloc[-1])
            _e5_1m_p = float(_ema5_1m_s.iloc[-2])

            # 計算持倉已收線根數（若無 entry_ts 則以 len(closed_1m) >= 2 認定）
            _entry_ts_ms = _extract_entry_ts_ms(position)
            _bars_held = len(closed_1m)
            if _entry_ts_ms > 0 and "timestamp" in closed_1m.columns:
                try:
                    _ts_vals = [float(v) * 1000.0 if float(v) < 1e11 else float(v) for v in closed_1m["timestamp"].tolist()]
                    _bars_held = sum(1 for tv in _ts_vals if tv >= _entry_ts_ms)
                except (TypeError, ValueError):
                    _bars_held = len(closed_1m)

            if peak_net_roi_pct >= 3.5 and _bars_held >= 2 and net_roi_pct >= 0.5:
                if side_u == "LONG" and _c1_f < _o1_f and _c1_f < _e5_1m_c:
                    return {
                        "reason": "EXIT_PEAK_EMA5_REVERSAL",
                        "zh_label": "峰頂收破EMA5鎖利平多",
                        "exit_category": "PROFIT_LOCK_EXIT",
                        "reduce_only": True,
                        "order_type": "MARKET",
                        "peak_net_roi_pct": peak_net_roi_pct,
                        "net_roi_pct": net_roi_pct,
                    }
                if side_u == "SHORT" and _c1_f > _o1_f and _c1_f > _e5_1m_c:
                    return {
                        "reason": "EXIT_PEAK_EMA5_REVERSAL",
                        "zh_label": "谷底收破EMA5鎖利平空",
                        "exit_category": "PROFIT_LOCK_EXIT",
                        "reduce_only": True,
                        "order_type": "MARKET",
                        "peak_net_roi_pct": peak_net_roi_pct,
                        "net_roi_pct": net_roi_pct,
                    }

            # ── 【中出口 1】波段保本防線（peak >= +2.0% 破 1M KC 中軌且 1M EMA5 拐頭、淨浮盈 <= +0.3%）──
            if peak_net_roi_pct >= 2.0 and mid_1m > 0 and net_roi_pct <= 0.3:
                if side_u == "LONG" and _c1_f < mid_1m and _e5_1m_c < _e5_1m_p:
                    return {
                        "reason": "EXIT_PROFIT_GIVEBACK_1M_MID",
                        "zh_label": "波段保本破1M中軌平多",
                        "exit_category": "PROFIT_LOCK_EXIT",
                        "reduce_only": True,
                        "order_type": "MARKET",
                        "peak_net_roi_pct": peak_net_roi_pct,
                        "net_roi_pct": net_roi_pct,
                    }
                if side_u == "SHORT" and _c1_f > mid_1m and _e5_1m_c > _e5_1m_p:
                    return {
                        "reason": "EXIT_PROFIT_GIVEBACK_1M_MID",
                        "zh_label": "波段保本破1M中軌平空",
                        "exit_category": "PROFIT_LOCK_EXIT",
                        "reduce_only": True,
                        "order_type": "MARKET",
                        "peak_net_roi_pct": peak_net_roi_pct,
                        "net_roi_pct": net_roi_pct,
                    }

    # ── 極端硬停損（盤中即時穿透 5M 中軌 > 1.5 * 1M_ATR 或 ROE <= -4.0%）──
    atr_1m = float(closed_1m["atr"].iloc[-1]) if (closed_1m is not None and "atr" in closed_1m.columns) else 0.0
    if not math.isfinite(atr_1m) or atr_1m < 0:
        atr_1m = 0.0
    atr_5m = float(closed_5m["atr"].iloc[-1]) if (closed_5m is not None and "atr" in closed_5m.columns) else 0.0
    if not math.isfinite(atr_5m) or atr_5m < 0:
        atr_5m = 0.0

    # 取得大週期結構線（5M EMA 中軌：與前端 EMA20 / kc_middle 完全同源）
    htf_line = 0.0
    htf_prev = 0.0
    if closed_5m is not None and len(closed_5m) >= 2:
        col_htf = "kc_middle" if "kc_middle" in closed_5m.columns else ("ema20" if "ema20" in closed_5m.columns else "")
        if col_htf:
            try:
                _hc = float(closed_5m[col_htf].iloc[-1])
                _hp = float(closed_5m[col_htf].iloc[-2])
                if math.isfinite(_hc) and math.isfinite(_hp) and _hc > 0 and _hp > 0:
                    htf_line, htf_prev = _hc, _hp
            except (KeyError, TypeError, ValueError, IndexError):
                htf_line = htf_prev = 0.0
    htf_valid = htf_line > 0 and htf_prev > 0
    htf_buffer = max(HTF_STRUCT_BUFFER_ATR_MULT * atr_1m, HTF_STRUCT_BUFFER_PCT * htf_line) if htf_valid else 0.0
    htf_spike_thresh = max(HTF_SPIKE_THRESHOLD_ATR_MULT * atr_1m, HTF_SPIKE_THRESHOLD_PCT * htf_line) if htf_valid else 0.0

    if htf_valid:
        _black_swan_thresh = max(htf_spike_thresh, 1.5 * atr_1m) if atr_1m > 0 else htf_spike_thresh
        if side_u == "LONG" and (
            current_price < (htf_line - _black_swan_thresh)
            or (net_roi_pct is not None and net_roi_pct <= -4.0)
        ):
            return {
                "reason": "EMERGENCY_HTF_SPIKE_EXIT_LONG",
                "zh_label": "極端硬停損即時平多",
                "exit_category": "STRUCTURE_BREAK_EXIT",
                "reduce_only": True,
                "order_type": "MARKET",
                "cooldown_until_ts": compute_htf_cooldown_until_ts(),
            }
        if side_u == "SHORT" and (
            current_price > (htf_line + _black_swan_thresh)
            or (net_roi_pct is not None and net_roi_pct <= -4.0)
        ):
            return {
                "reason": "EMERGENCY_HTF_SPIKE_EXIT_SHORT",
                "zh_label": "極端硬停損即時平空",
                "exit_category": "STRUCTURE_BREAK_EXIT",
                "reduce_only": True,
                "order_type": "MARKET",
                "cooldown_until_ts": compute_htf_cooldown_until_ts(),
            }

    # ── 【中出口 2 防單根反向洗盤確認】＋【慢出口 5M EMA 中軌結構底線 ＋ 橫盤超時】──
    if closed_1m is not None and len(closed_1m) >= 2 and htf_valid:
        c1_slow = float(closed_1m["close"].iloc[-1])
        c2_slow = float(closed_1m["close"].iloc[-2])
        htf_slope_slow = htf_line - htf_prev
        min_slope_5m = max(0.012 * atr_5m, 0.0001 * htf_line)
        peak_for_mid = float(extra.get("peak_net_roi_pct") or 0.0)

        # 慢出口 1：已收線 K 棒明確跌破／站上 5M EMA 中軌 (± buffer) 或 5M EMA 中軌斜率正式反轉
        if side_u == "LONG":
            if c1_slow < (htf_line - htf_buffer) or htf_slope_slow < -min_slope_5m:
                return {
                    "reason": "EXIT_5M_EMA_MID_BREAK_LONG",
                    "zh_label": "破5M EMA中軌結構平多",
                    "exit_category": "STRUCTURE_BREAK_EXIT",
                    "reduce_only": True,
                    "order_type": "MARKET",
                }
        else:
            if c1_slow > (htf_line + htf_buffer) or htf_slope_slow > min_slope_5m:
                return {
                    "reason": "EXIT_5M_EMA_MID_BREAK_SHORT",
                    "zh_label": "站上5M EMA中軌結構平空",
                    "exit_category": "STRUCTURE_BREAK_EXIT",
                    "reduce_only": True,
                    "order_type": "MARKET",
                }

        # 中出口 2：防單根反向 K 棒穿 1M KC 中軌洗盤（未達 +2% 且 5M 仍順勢時，單根穿 1M 中軌不平，須連 2 根收在反側才平）
        if peak_for_mid < 2.0 and mid_1m > 0:
            mid_1m_prev = float(closed_1m["kc_middle"].iloc[-2]) if "kc_middle" in closed_1m.columns else mid_1m
            if side_u == "LONG" and htf_slope_slow > 0:
                if c1_slow < mid_1m:
                    if c2_slow < mid_1m_prev:
                        return {
                            "reason": "EXIT_1M_MID_CONFIRMED_2BAR_LONG",
                            "zh_label": "連2根收破1M中軌確認平多",
                            "exit_category": "STRUCTURE_BREAK_EXIT",
                            "reduce_only": True,
                            "order_type": "MARKET",
                        }
                    extra["htf_hold_status"] = "HOLD_1M_MID_SINGLE_BAR_WAIT"
                    return None
            elif side_u == "SHORT" and htf_slope_slow < 0:
                if c1_slow > mid_1m:
                    if c2_slow > mid_1m_prev:
                        return {
                            "reason": "EXIT_1M_MID_CONFIRMED_2BAR_SHORT",
                            "zh_label": "連2根站上1M中軌確認平空",
                            "exit_category": "STRUCTURE_BREAK_EXIT",
                            "reduce_only": True,
                            "order_type": "MARKET",
                        }
                    extra["htf_hold_status"] = "HOLD_1M_MID_SINGLE_BAR_WAIT"
                    return None

        # 慢出口 2：橫盤超時（連續 6 根 1M K 棒未創新高／新低且 5M 中軌斜率走平鈍化）
        if abs(htf_slope_slow) <= min_slope_5m:
            bar_ts = int(closed_1m["timestamp"].iloc[-1]) if "timestamp" in closed_1m.columns else 0
            last_cons_ts = int(extra.get("last_consolidation_bar_ts") or 0)
            high_1m = float(closed_1m["high"].iloc[-1]) if "high" in closed_1m.columns else c1_slow
            low_1m = float(closed_1m["low"].iloc[-1]) if "low" in closed_1m.columns else c1_slow
            made_new_extreme = False
            if side_u == "LONG":
                prev_hw = float(extra.get("high_water_price") or entry_price)
                if high_1m > prev_hw:
                    extra["high_water_price"] = high_1m
                    made_new_extreme = True
            else:
                prev_lw = float(extra.get("high_water_price") or entry_price)
                if low_1m < prev_lw:
                    extra["high_water_price"] = low_1m
                    made_new_extreme = True

            if made_new_extreme:
                extra["consolidation_bars_held"] = 0
                extra["last_consolidation_bar_ts"] = bar_ts
            elif bar_ts == 0 or bar_ts != last_cons_ts:
                extra["consolidation_bars_held"] = int(extra.get("consolidation_bars_held") or 0) + 1
                extra["last_consolidation_bar_ts"] = bar_ts

            if int(extra.get("consolidation_bars_held") or 0) >= 6:
                return {
                    "reason": "EXIT_CONSOLIDATION_TIMEOUT",
                    "zh_label": f"橫盤超時鈍化{side_zh}",
                    "exit_category": "STRUCTURE_BREAK_EXIT",
                    "reduce_only": True,
                    "order_type": "MARKET",
                }
        else:
            extra["consolidation_bars_held"] = 0

        extra["htf_hold_status"] = "HOLD_HTF_TREND_PROTECTED"
        return None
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
