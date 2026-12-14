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
    """Return (tier, milestone_pct, current_lock_floor_roi) for 5x leverage progressive tightening lock:
    3%->1%, 5%->2%, 7%->4%, 8%->5%, 10~20%->retain 70% (-30%), 20~35%->retain 80% (-20%),
    35~50%->retain 90% (-10%), >=50%->retain 95% (-5%).
    """
    if not math.isfinite(peak_net_roi_pct) or peak_net_roi_pct < 3.0:
        return 0, 0.0, 0.0
    if peak_net_roi_pct < 5.0:
        return 1, 3.0, 1.0
    if peak_net_roi_pct < 7.0:
        return 2, 5.0, 2.0
    if peak_net_roi_pct < 8.0:
        return 3, 7.0, 4.0
    if peak_net_roi_pct < 10.0:
        return 4, 8.0, 5.0
    if peak_net_roi_pct < 20.0:
        return 5, 10.0, round(peak_net_roi_pct * 0.70, 2)
    if peak_net_roi_pct < 35.0:
        return 6, 20.0, round(peak_net_roi_pct * 0.80, 2)
    if peak_net_roi_pct < 50.0:
        return 7, 35.0, round(peak_net_roi_pct * 0.90, 2)
    return 8, 50.0, round(peak_net_roi_pct * 0.95, 2)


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

        # ── 雙軌波段鎖利（ATR 波幅 ＋ Net ROE 雙軌觸發，優先於大週期保護，不受低槓桿限制）──
        atr_1m = float(closed_1m["atr"].iloc[-1]) if (closed_1m is not None and "atr" in closed_1m.columns) else 0.0
        if not math.isfinite(atr_1m) or atr_1m < 0:
            atr_1m = 0.0
        hw_px = float(extra.get("high_water_price") or entry_price)
        if side_u == "LONG":
            hw_px = max(hw_px, current_price, c1 if c1 > 0 else entry_price)
            max_price_gain = max(0.0, hw_px - entry_price)
            cur_price_gain = current_price - entry_price
        else:
            hw_px = min(hw_px if hw_px > 0 else entry_price, current_price, c1 if c1 > 0 else entry_price)
            max_price_gain = max(0.0, entry_price - hw_px)
            cur_price_gain = entry_price - current_price
        extra["high_water_price"] = hw_px

        # 1) 峰頂／谷底盤中急回吐 40% 即時鎖利（max_price_gain >= 1.5*1M_ATR 或 peak_net_roe >= +2.5%）
        in_trail_zone = (atr_1m > 0 and max_price_gain >= 1.5 * atr_1m) or (peak_net_roi_pct >= 2.5)
        if in_trail_zone:
            price_retrace_hit = max_price_gain > 0 and cur_price_gain <= (max_price_gain * 0.60)
            roe_retrace_hit = peak_net_roi_pct > 0 and net_roi_pct <= (peak_net_roi_pct * 0.60)
            if price_retrace_hit or roe_retrace_hit:
                return {
                    "reason": "EXIT_PEAK_INTRABAR_TRAIL",
                    "zh_label": f"峰谷盤中回吐40%鎖利{side_zh}",
                    "exit_category": "PROFIT_LOCK_EXIT",
                    "direct_market_exit": True,
                    "reduce_only": True,
                    "order_type": "MARKET",
                    "peak_net_roi_pct": peak_net_roi_pct,
                    "net_roi_pct": net_roi_pct,
                    "max_price_gain": max_price_gain,
                }

        # 2) 峰頂／谷底收線破 1M EMA5 立即平倉（max_price_gain >= 1.2*1M_ATR 或 peak_net_roe >= +2.0%，滿 2 根）
        in_peak_zone = (atr_1m > 0 and max_price_gain >= 1.2 * atr_1m) or (peak_net_roi_pct >= 2.0)
        if in_peak_zone and closed_1m is not None and len(closed_1m) >= 2 and c1 > 0:
            _o1_p = float(closed_1m["open"].iloc[-1]) if "open" in closed_1m.columns else c1
            _e5_s_p = (
                closed_1m["ema5"].astype(float)
                if "ema5" in closed_1m.columns
                else closed_1m["close"].astype(float).ewm(span=5, adjust=False).mean()
            )
            _e5_c_p, _e5_p_p = float(_e5_s_p.iloc[-1]), float(_e5_s_p.iloc[-2])
            _entry_ts_ms = _extract_entry_ts_ms(position)
            _bars_held = len(closed_1m)
            if _entry_ts_ms > 0 and "timestamp" in closed_1m.columns:
                try:
                    _tvs = [float(v) * 1000.0 if float(v) < 1e11 else float(v) for v in closed_1m["timestamp"].tolist()]
                    _bars_held = sum(1 for tv in _tvs if tv >= _entry_ts_ms)
                except (TypeError, ValueError):
                    _bars_held = len(closed_1m)
            if _bars_held >= 2:
                if side_u == "LONG" and c1 < _o1_p and c1 < _e5_c_p and _e5_c_p <= _e5_p_p:
                    return {
                        "reason": "EXIT_PEAK_EMA5_REVERSAL",
                        "zh_label": "峰頂收破1M_EMA5鎖利平多",
                        "exit_category": "PROFIT_LOCK_EXIT",
                        "direct_market_exit": True,
                        "reduce_only": True,
                        "order_type": "MARKET",
                        "peak_net_roi_pct": peak_net_roi_pct,
                        "net_roi_pct": net_roi_pct,
                    }
                if side_u == "SHORT" and c1 > _o1_p and c1 > _e5_c_p and _e5_c_p >= _e5_p_p:
                    return {
                        "reason": "EXIT_PEAK_EMA5_REVERSAL",
                        "zh_label": "谷底收破1M_EMA5鎖利平空",
                        "exit_category": "PROFIT_LOCK_EXIT",
                        "direct_market_exit": True,
                        "reduce_only": True,
                        "order_type": "MARKET",
                        "peak_net_roi_pct": peak_net_roi_pct,
                        "net_roi_pct": net_roi_pct,
                    }

        # 階梯式移動鎖利（3%->1%, 5%->2%, 7%->4%, 8%->5%, >10% 回撤40%保留60%）：跌破鎖利線立即市價平倉
        if tier >= 1 and net_roi_pct <= current_lock_floor_roi:
            zh_lock = (
                f"{tier}階鎖利({int(milestone)}%保{int(current_lock_floor_roi)}%){side_zh}"
                if tier <= 4
                else f"大波段回撤40%鎖利(保{current_lock_floor_roi:.2f}%){side_zh}"
            )
            return {
                "reason": f"EXIT_7TIER_LOCK_T{tier}_{side_u}",
                "zh_label": zh_lock,
                "exit_category": "PROFIT_LOCK_EXIT",
                "direct_market_exit": True,
                "reduce_only": True,
                "order_type": "MARKET",
                "tier": tier,
                "peak_net_roi_pct": peak_net_roi_pct,
                "net_roi_pct": net_roi_pct,
                "current_lock_floor_roi": current_lock_floor_roi,
            }

    # ── 階段一緊急逃生門（max_roe < 1.5% 單根極端反向巨幅 K 棒 > 2.5*ATR 破 1M 中軌，即使同根亦生效）──
    _peak_roe_now = float(extra.get("peak_net_roi_pct") or 0.0)
    _atr1_stage = float(closed_1m["atr"].iloc[-1]) if (closed_1m is not None and "atr" in closed_1m.columns) else 0.0
    if not math.isfinite(_atr1_stage) or _atr1_stage < 0:
        _atr1_stage = 0.0
    if _peak_roe_now < 1.5 and closed_1m is not None and len(closed_1m) >= 1 and mid_1m > 0 and c1 > 0 and _atr1_stage > 0:
        _o1_emg = float(closed_1m["open"].iloc[-1]) if "open" in closed_1m.columns else c1
        if side_u == "SHORT" and (c1 - _o1_emg) > 2.5 * _atr1_stage and c1 > mid_1m:
            return {
                "reason": "EXIT_SHORT_INITIAL_ABNORMAL_SPIKE",
                "zh_label": "初期極端暴拉(>2.5ATR)緊急平空",
                "exit_category": "STRUCTURE_BREAK_EXIT",
                "direct_market_exit": True,
                "reduce_only": True,
                "order_type": "MARKET",
            }
        if side_u == "LONG" and (_o1_emg - c1) > 2.5 * _atr1_stage and c1 < mid_1m:
            return {
                "reason": "EXIT_LONG_INITIAL_ABNORMAL_DUMP",
                "zh_label": "初期極端暴殺(>2.5ATR)緊急平多",
                "exit_category": "STRUCTURE_BREAK_EXIT",
                "direct_market_exit": True,
                "reduce_only": True,
                "order_type": "MARKET",
            }

    # ── 開倉同根 1M K 棒防秒平保護（除上述階梯鎖利或緊急逃生門外，禁止因同根盤中雜訊秒平洗單）──
    _entry_ts_ms_guard = _extract_entry_ts_ms(position)
    if _entry_ts_ms_guard > 0 and closed_1m is not None and len(closed_1m) >= 1 and "timestamp" in closed_1m.columns:
        try:
            _last_bar_ts = float(closed_1m["timestamp"].iloc[-1])
            _last_bar_ts_ms = int(_last_bar_ts * 1000.0) if _last_bar_ts < 1e11 else int(_last_bar_ts)
            if _last_bar_ts_ms <= _entry_ts_ms_guard:
                return None
        except (TypeError, ValueError):
            pass

    # ── 階段一（max_roe < 1.5%）：剛開倉防洗盤保護期（必須 3M EMA3 實質反轉 + 連 2 根收破雙線才平倉）──
    closed_3m_pre = _closed_rows(frame_3m)
    e3_c_pre = e3_p_pre = 0.0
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
        except (KeyError, TypeError, ValueError, IndexError):
            e3_c_pre = e3_p_pre = 0.0

    if _peak_roe_now < 1.5 and closed_1m is not None and len(closed_1m) >= 2 and mid_1m > 0 and c1 > 0:
        c2_st1 = float(closed_1m["close"].iloc[-2])
        mid_1m_prev_st1 = float(closed_1m["kc_middle"].iloc[-2]) if "kc_middle" in closed_1m.columns else mid_1m
        if e3_c_pre > 0 and e3_p_pre > 0:
            if side_u == "SHORT":
                # 平空：連 2 根收站上 1M 中軌與 3M EMA3，且 3M EMA3 嚴格拐頭向上 (e3_c > e3_p)
                if c1 > mid_1m and c2_st1 > mid_1m_prev_st1 and c1 > e3_c_pre and c2_st1 > e3_p_pre and e3_c_pre > e3_p_pre:
                    return {
                        "reason": "EXIT_SHORT_INITIAL_STRUCTURE_AND_EMA3_REVERSED",
                        "zh_label": "初期雙線破位且3M_EMA3實質轉多平空",
                        "exit_category": "STRUCTURE_BREAK_EXIT",
                        "direct_market_exit": True,
                        "reduce_only": True,
                        "order_type": "MARKET",
                    }
            else:
                # 平多（對稱）：連 2 根收跌破 1M 中軌與 3M EMA3，且 3M EMA3 嚴格拐頭向下 (e3_c < e3_p)
                if c1 < mid_1m and c2_st1 < mid_1m_prev_st1 and c1 < e3_c_pre and c2_st1 < e3_p_pre and e3_c_pre < e3_p_pre:
                    return {
                        "reason": "EXIT_LONG_INITIAL_STRUCTURE_AND_EMA3_REVERSED",
                        "zh_label": "初期雙線破位且3M_EMA3實質轉空平多",
                        "exit_category": "STRUCTURE_BREAK_EXIT",
                        "direct_market_exit": True,
                        "reduce_only": True,
                        "order_type": "MARKET",
                    }
        return None

    # ── 階段二（max_roe >= 1.5%）：兩線反向交叉前領先平倉（嚴格要求 3M EMA3 斜率實質反轉，剔除走平即平）──
    if e3_c_pre > 0 and e3_p_pre > 0 and c1 > 0 and mid_1m > 0:
        # 第二層（領先動能出場）：3M EMA3 嚴格反轉且已收線 K 棒穿破 3M EMA3（不等兩線正式交叉）
        if side_u == "LONG" and c1 < e3_c_pre and e3_c_pre < e3_p_pre:
            return {
                "reason": "EXIT_LONG_PRE_CROSS_EMA3_TURN",
                "zh_label": "死叉前3M_EMA3實質下彎領先平多",
                "exit_category": "STRUCTURE_BREAK_EXIT",
                "direct_market_exit": True,
                "reduce_only": True,
                "order_type": "MARKET",
            }
        if side_u == "SHORT" and c1 > e3_c_pre and e3_c_pre > e3_p_pre:
            return {
                "reason": "EXIT_SHORT_PRE_CROSS_EMA3_TURN",
                "zh_label": "金叉前3M_EMA3實質上彎領先平空",
                "exit_category": "STRUCTURE_BREAK_EXIT",
                "direct_market_exit": True,
                "reduce_only": True,
                "order_type": "MARKET",
            }

        # 第三層（雙線急速收斂預警出場）：收斂至 <= 30% max_spread + 收盤落入兩線夾層 + 3M EMA3 同步向中軌反轉
        cur_spread = abs(e3_c_pre - mid_1m)
        max_spread = max(float(extra.get("max_ema3_kc_spread") or 0.0), cur_spread)
        extra["max_ema3_kc_spread"] = max_spread
        if max_spread > 0 and cur_spread <= (0.30 * max_spread):
            if side_u == "LONG" and e3_c_pre > mid_1m and c1 <= e3_c_pre and e3_c_pre < e3_p_pre:
                return {
                    "reason": "EXIT_LONG_PRE_CROSS_CONVERGENCE",
                    "zh_label": "雙線急速收斂且EMA3下彎平多",
                    "exit_category": "STRUCTURE_BREAK_EXIT",
                    "direct_market_exit": True,
                    "reduce_only": True,
                    "order_type": "MARKET",
                    "cur_spread": cur_spread,
                    "max_spread": max_spread,
                }
            if side_u == "SHORT" and e3_c_pre < mid_1m and c1 >= e3_c_pre and e3_c_pre > e3_p_pre:
                return {
                    "reason": "EXIT_SHORT_PRE_CROSS_CONVERGENCE",
                    "zh_label": "雙線急速收斂且EMA3上彎平空",
                    "exit_category": "STRUCTURE_BREAK_EXIT",
                    "direct_market_exit": True,
                    "reduce_only": True,
                    "order_type": "MARKET",
                    "cur_spread": cur_spread,
                    "max_spread": max_spread,
                }

    # ── 出口 B1：1M 趨勢結構反轉平倉（EXIT_1M_TREND_REVERSAL，大週期 5M/3M 不得阻擋，多空嚴格對稱）──
    if closed_1m is not None and len(closed_1m) >= 2 and mid_1m > 0 and c1 > 0:
        c2 = float(closed_1m["close"].iloc[-2])
        o1 = float(closed_1m["open"].iloc[-1]) if "open" in closed_1m.columns else c1
        mid_1m_prev = float(closed_1m["kc_middle"].iloc[-2]) if "kc_middle" in closed_1m.columns else mid_1m
        ema5_1m_s = (
            closed_1m["ema5"].astype(float)
            if "ema5" in closed_1m.columns
            else closed_1m["close"].astype(float).ewm(span=5, adjust=False).mean()
        )
        ema5_1m = float(ema5_1m_s.iloc[-1])
        cur_roe = float(net_roi_pct) if (net_roi_pct is not None and math.isfinite(net_roi_pct)) else 0.0

        if side_u == "LONG":
            cond_a = (c1 < mid_1m) and (c2 < mid_1m_prev) and (ema5_1m < mid_1m)
            cond_b = (c1 < o1) and (c1 < mid_1m) and (c1 < ema5_1m) and (cur_roe <= 0.5)
            if cond_a or cond_b:
                return {
                    "reason": "EXIT_1M_TREND_REVERSAL",
                    "zh_label": "1M趨勢結構反轉平多",
                    "exit_category": "STRUCTURE_BREAK_EXIT",
                    "direct_market_exit": True,
                    "reduce_only": True,
                    "order_type": "MARKET",
                    "trigger_cond": "COND_A_2BAR_MID" if cond_a else "COND_B_BODY_MID_EMA5",
                }
        else:
            cond_a = (c1 > mid_1m) and (c2 > mid_1m_prev) and (ema5_1m > mid_1m)
            cond_b = (c1 > o1) and (c1 > mid_1m) and (c1 > ema5_1m) and (cur_roe <= 0.5)
            if cond_a or cond_b:
                return {
                    "reason": "EXIT_1M_TREND_REVERSAL",
                    "zh_label": "1M趨勢結構反轉平空",
                    "exit_category": "STRUCTURE_BREAK_EXIT",
                    "direct_market_exit": True,
                    "reduce_only": True,
                    "order_type": "MARKET",
                    "trigger_cond": "COND_A_2BAR_MID" if cond_a else "COND_B_BODY_MID_EMA5",
                }

    # ── 出口 B2：趨勢反轉平倉（主看深粉紅線 3M EMA3；價格仍守在 1M 中軌順勢側且未觸發鎖利則續抱）──
    closed_3m = _closed_rows(frame_3m)
    if closed_3m is not None and len(closed_3m) >= 2 and c1 > 0:
        try:
            _e3_s = (
                closed_3m["ema3"].astype(float)
                if "ema3" in closed_3m.columns
                else closed_3m["close"].astype(float).ewm(span=3, adjust=False).mean()
            )
            e3_c, e3_p = float(_e3_s.iloc[-1]), float(_e3_s.iloc[-2])
            if math.isfinite(e3_c) and math.isfinite(e3_p) and e3_c > 0 and e3_p > 0:
                if side_u == "LONG" and e3_c < e3_p and c1 < e3_c:
                    return {
                        "reason": "EXIT_3M_EMA3_REVERSAL_LONG",
                        "zh_label": "3M EMA3拐頭破線平多",
                        "exit_category": "STRUCTURE_BREAK_EXIT",
                        "direct_market_exit": True,
                        "reduce_only": True,
                        "order_type": "MARKET",
                    }
                if side_u == "SHORT" and e3_c > e3_p and c1 > e3_c:
                    return {
                        "reason": "EXIT_3M_EMA3_REVERSAL_SHORT",
                        "zh_label": "3M EMA3拐頭站上平空",
                        "exit_category": "STRUCTURE_BREAK_EXIT",
                        "direct_market_exit": True,
                        "reduce_only": True,
                        "order_type": "MARKET",
                    }
        except (KeyError, TypeError, ValueError, IndexError):
            pass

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
