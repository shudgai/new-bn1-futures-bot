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

        # ── 新增：3 道波段峰頂／谷底轉折鎖利防線（以扣費後 Net ROE 計算，優先於舊階梯停利與 5M 護航）──
        # 1. 峰頂／谷底盤中急回吐即時鎖利（peak_net_roe >= +4.0% 且回吐超 50% 免等收線秒平）
        if peak_net_roi_pct >= 4.0 and net_roi_pct <= (peak_net_roi_pct * 0.50):
            return {
                "reason": f"EXIT_PEAK_INTRABAR_TRAIL_{side_u}",
                "zh_label": f"峰頂急回吐50%即時鎖利{side_zh}" if side_u == "LONG" else f"谷底急回吐50%即時鎖利{side_zh}",
                "exit_category": "PROFIT_LOCK_EXIT",
                "reduce_only": True,
                "order_type": "MARKET",
                "peak_net_roi_pct": peak_net_roi_pct,
                "net_roi_pct": net_roi_pct,
            }

        if closed_1m is not None and len(closed_1m) >= 2:
            _c1_pk = float(closed_1m["close"].iloc[-1])
            _last_r_pk = closed_1m.iloc[-1]
            _o1_pk = float(_last_r_pk.get("open")) if (hasattr(_last_r_pk, "get") and _last_r_pk.get("open") is not None) else _c1_pk
            _ema5_pk = (
                float(closed_1m["ema5"].iloc[-1])
                if "ema5" in closed_1m.columns
                else float(closed_1m["close"].astype(float).ewm(span=5, adjust=False).mean().iloc[-1])
            )
            _bar_ts_pk = int(float(_last_r_pk.get("open_time") or _last_r_pk.get("timestamp") or 0)) if hasattr(_last_r_pk, "get") else 0
            if _bar_ts_pk > 0 and extra.get("last_peak_lock_bar_ts") != _bar_ts_pk:
                extra["last_peak_lock_bar_ts"] = _bar_ts_pk
                extra["bars_held_1m"] = int(extra.get("bars_held_1m") or 0) + 1
            _open_ts_ms = int(float(
                (position.get("open_timestamp_ms") if isinstance(position, dict) else getattr(position, "open_timestamp_ms", 0)) or 0
            ))
            _held_bars_1m = int(extra.get("bars_held_1m") or 0)
            if _open_ts_ms > 0 and _bar_ts_pk > _open_ts_ms:
                _held_bars_1m = max(_held_bars_1m, int((_bar_ts_pk - _open_ts_ms) // 60_000))

            # 2. 峰頂／谷底收線破 EMA5 轉折鎖利（滿 2 根 1M、peak >= +3.0%、當前淨利 >= +0.5%）
            if _held_bars_1m >= 2 and peak_net_roi_pct >= 3.0 and net_roi_pct >= 0.5:
                if side_u == "LONG" and _c1_pk < _o1_pk and _c1_pk < _ema5_pk:
                    return {
                        "reason": "EXIT_PEAK_EMA5_REVERSAL_LONG",
                        "zh_label": "峰頂收陰破EMA5鎖利平多",
                        "exit_category": "PROFIT_LOCK_EXIT",
                        "reduce_only": True,
                        "order_type": "MARKET",
                        "peak_net_roi_pct": peak_net_roi_pct,
                        "net_roi_pct": net_roi_pct,
                    }
                if side_u == "SHORT" and _c1_pk > _o1_pk and _c1_pk > _ema5_pk:
                    return {
                        "reason": "EXIT_PEAK_EMA5_REVERSAL_SHORT",
                        "zh_label": "谷底收陽站上EMA5鎖利平空",
                        "exit_category": "PROFIT_LOCK_EXIT",
                        "reduce_only": True,
                        "order_type": "MARKET",
                        "peak_net_roi_pct": peak_net_roi_pct,
                        "net_roi_pct": net_roi_pct,
                    }

            # 3. 高檔利潤大幅回吐保本防線（peak >= +2.5% 回吐至 <= +0.5% 且已收線破 1M KC 中軌與 EMA5）
            if peak_net_roi_pct >= 2.5 and net_roi_pct <= 0.5 and mid_1m > 0:
                if side_u == "LONG" and _c1_pk < mid_1m and _c1_pk < _ema5_pk:
                    return {
                        "reason": "EXIT_PROFIT_GIVEBACK_1M_MID_LONG",
                        "zh_label": "高檔回吐破1M中軌保本平多",
                        "exit_category": "PROFIT_LOCK_EXIT",
                        "reduce_only": True,
                        "order_type": "MARKET",
                        "peak_net_roi_pct": peak_net_roi_pct,
                        "net_roi_pct": net_roi_pct,
                    }
                if side_u == "SHORT" and _c1_pk > mid_1m and _c1_pk > _ema5_pk:
                    return {
                        "reason": "EXIT_PROFIT_GIVEBACK_1M_MID_SHORT",
                        "zh_label": "高檔回吐站上1M中軌保本平空",
                        "exit_category": "PROFIT_LOCK_EXIT",
                        "reduce_only": True,
                        "order_type": "MARKET",
                        "peak_net_roi_pct": peak_net_roi_pct,
                        "net_roi_pct": net_roi_pct,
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

    # ── 出口 B1（Tick 級潰敗熔斷 + 大週期插針即時保護，免等收線，最高硬風控絕不被盤整攔截）──
    atr_1m = float(closed_1m["atr"].iloc[-1]) if (closed_1m is not None and "atr" in closed_1m.columns) else 0.0
    if not math.isfinite(atr_1m) or atr_1m < 0:
        atr_1m = 0.0

    # 取得大週期結構線（棕色線：frame_5m["kc_middle"]，無效時自動降級）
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
        # 盤中極端反向插針貫穿大週期結構線（免等收線，多空嚴格對稱）
        if htf_valid:
            _black_swan_thresh = max(htf_spike_thresh, 1.5 * atr_1m) if atr_1m > 0 else htf_spike_thresh
            if side_u == "LONG" and (
                current_price < (htf_line - _black_swan_thresh)
                or (net_roi_pct <= -4.5 and current_price < (htf_line - htf_buffer))
            ):
                return {
                    "reason": "EMERGENCY_HTF_SPIKE_EXIT_LONG",
                    "zh_label": "大週期極端插針即時平多",
                    "exit_category": "STRUCTURE_BREAK_EXIT",
                    "reduce_only": True,
                    "order_type": "MARKET",
                    "cooldown_until_ts": compute_htf_cooldown_until_ts(),
                }
            if side_u == "SHORT" and (
                current_price > (htf_line + _black_swan_thresh)
                or (net_roi_pct <= -4.5 and current_price > (htf_line + htf_buffer))
            ):
                return {
                    "reason": "EMERGENCY_HTF_SPIKE_EXIT_SHORT",
                    "zh_label": "大週期極端插針即時平空",
                    "exit_category": "STRUCTURE_BREAK_EXIT",
                    "reduce_only": True,
                    "order_type": "MARKET",
                    "cooldown_until_ts": compute_htf_cooldown_until_ts(),
                }

    # ── 出口 B2（盤整期防中繼洗盤 ＋ 大週期結構線防線 ＋ 指標無效自動降級）──
    if closed_1m is not None and len(closed_1m) >= 3 and mid_1m > 0:
        closes_1m = closed_1m["close"].astype(float)
        ma1 = float(closes_1m.iloc[-1])
        ma3 = float(closes_1m.rolling(3).mean().iloc[-1])
        ema5_1m = float(closed_1m["ema5"].iloc[-1]) if "ema5" in closed_1m.columns else float(closes_1m.ewm(span=5, adjust=False).mean().iloc[-1])
        kc_w_1m = (
            float(closed_1m["kc_upper"].iloc[-1]) - float(closed_1m["kc_lower"].iloc[-1])
            if ("kc_upper" in closed_1m.columns and "kc_lower" in closed_1m.columns) else 0.0
        )
        in_consolidation = bool(kc_w_1m > 0 and (abs(ema5_1m - mid_1m) / kc_w_1m) < CONSOLIDATION_EMA5_CENTER_RATIO)

        # 取得已收線 1M K 棒時間戳記（用於防重複累加去重）
        last_row = closed_1m.iloc[-1]
        closed_bar_ts = int(float(last_row.get("open_time") or last_row.get("timestamp") or 0)) if hasattr(last_row, "get") else 0

        if in_consolidation and htf_valid:
            # 1. 綁定 closed_bar_ts 去重累加橫盤 K 棒計數
            if closed_bar_ts <= 0 or extra.get("last_consolidation_bar_ts") != closed_bar_ts:
                extra["last_consolidation_bar_ts"] = closed_bar_ts
                extra["consolidation_bars_held"] = int(extra.get("consolidation_bars_held") or 0) + 1
            cons_bars = int(extra.get("consolidation_bars_held") or 0)

            # 2. 大週期結構線突破判定（連續 2 根收盤突破 ±Buffer 或單根突破 ±2*Buffer，綁定 closed_bar_ts 去重）
            if side_u == "LONG":
                strong_break = ma1 < (htf_line - 2.0 * htf_buffer)
                std_break = ma1 < (htf_line - htf_buffer)
                slope_stalled = htf_line <= htf_prev
            else:
                strong_break = ma1 > (htf_line + 2.0 * htf_buffer)
                std_break = ma1 > (htf_line + htf_buffer)
                slope_stalled = htf_line >= htf_prev

            if strong_break:
                return {
                    "reason": f"EMERGENCY_HTF_LINE_BREAK_{side_u}",
                    "zh_label": f"大週期線強勢突破{side_zh}",
                    "exit_category": "STRUCTURE_BREAK_EXIT",
                    "reduce_only": True,
                    "order_type": "MARKET",
                    "cooldown_until_ts": compute_htf_cooldown_until_ts(),
                }
            if closed_bar_ts <= 0 or extra.get("last_htf_break_bar_ts") != closed_bar_ts:
                extra["last_htf_break_bar_ts"] = closed_bar_ts
                if std_break:
                    extra["htf_line_break_streak"] = int(extra.get("htf_line_break_streak") or 0) + 1
                else:
                    extra["htf_line_break_streak"] = 0
            if int(extra.get("htf_line_break_streak") or 0) >= 2:
                return {
                    "reason": f"EMERGENCY_HTF_LINE_BREAK_{side_u}",
                    "zh_label": f"大週期線連續2根突破{side_zh}",
                    "exit_category": "STRUCTURE_BREAK_EXIT",
                    "reduce_only": True,
                    "order_type": "MARKET",
                    "cooldown_until_ts": compute_htf_cooldown_until_ts(),
                }

            # 3. 橫盤超時 ＋ 大週期結構線斜率鈍化提前平倉（逆 15M 大趨勢單由 8 根縮短為 4 根）
            _cons_limit = 4 if bool(extra.get("counter_15m_trend", False)) else CONSOLIDATION_MAX_BARS
            if cons_bars >= _cons_limit and slope_stalled:
                return {
                    "reason": f"EMERGENCY_HTF_SLOPE_STALL_EXIT_{side_u}",
                    "zh_label": f"橫盤超時斜率走平{side_zh}",
                    "exit_category": "STRUCTURE_BREAK_EXIT",
                    "reduce_only": True,
                    "order_type": "MARKET",
                    "cooldown_until_ts": compute_htf_cooldown_until_ts(),
                }

            # 盤整期受大週期結構線保護繼續抱單（禁止單純因 1M KC 中軌被跨過而洗出）
            extra["htf_hold_status"] = "HOLD_CONSOLIDATION_HTF_PROTECTED"
            return None

        # 第二層：大週期結構線順勢護航（5M 棕色線仍順勢且收盤未破結構防線時，過濾 1M 小回踩洗盤繼續抱單）
        # 但若 1M 已明確實體破中軌（±0.15%）＋ EMA5 拐頭 ＋ 變色 K 棒，且已出現顯著浮虧（ROE <= -1.2%），
        # 放行至第三層提早逃生，避免被滯後 5M 斜率死鎖一路硬扛到 1M 反側外軌潰敗（-4U ~ -7U）
        o_1m = float(last_row.get("open")) if (hasattr(last_row, "get") and last_row.get("open") is not None) else ma1
        ema5_s = closed_1m["ema5"].astype(float) if "ema5" in closed_1m.columns else closes_1m.ewm(span=5, adjust=False).mean()
        ema5_curr = float(ema5_s.iloc[-1])
        ema5_prev = float(ema5_s.iloc[-2]) if len(ema5_s) >= 2 else ema5_curr
        _early_escape_long = (
            side_u == "LONG"
            and ma1 < mid_1m * (1.0 - 0.0015)
            and ema5_curr <= ema5_prev
            and ma1 < o_1m
            and net_roi_pct <= -3.5
        )
        _early_escape_short = (
            side_u == "SHORT"
            and ma1 > mid_1m * (1.0 + 0.0015)
            and ema5_curr >= ema5_prev
            and ma1 > o_1m
            and net_roi_pct <= -3.5
        )
        if htf_valid and htf_line is not None and not (_early_escape_long or _early_escape_short):
            htf_slope_val = htf_line - htf_prev
            htf_trend_aligned = (side_u == "LONG" and htf_slope_val > 0.0 and ma1 >= (htf_line - htf_buffer)) or (
                side_u == "SHORT" and htf_slope_val < 0.0 and ma1 <= (htf_line + htf_buffer)
            )
            if htf_trend_aligned:
                extra["htf_hold_status"] = "HOLD_HTF_TREND_PROTECTED"
                return None

        # 第三層（1M 結構鬆動 ＋ EMA5 走平/拐頭 ＋ K 線變色確認，多空嚴格對稱）

        if side_u == "LONG" and ma1 < mid_1m and ema5_curr <= ema5_prev:
            # 綠 K（陽線）或十字線代表買盤延續，禁止平多、繼續抱單
            if ma1 >= o_1m:
                extra["htf_hold_status"] = "HOLD_LONG_ON_GREEN_CANDLE"
                return None
            if ma1 < mid_1m * (1.0 - 0.0008) and ma1 < ma3:
                return {
                    "reason": "EMERGENCY_1M_MID_CROSS_LONG",
                    "zh_label": "破中軌死叉平多",
                    "exit_category": "STRUCTURE_BREAK_EXIT",
                    "reduce_only": True,
                    "order_type": "MARKET",
                }
        if side_u == "SHORT" and ma1 > mid_1m and ema5_curr >= ema5_prev:
            # 紅 K（陰線）或十字線代表賣壓延續，禁止平空、繼續抱單
            if ma1 <= o_1m:
                extra["htf_hold_status"] = "HOLD_SHORT_ON_RED_CANDLE"
                return None
            if ma1 > mid_1m * (1.0 + 0.0008) and ma1 > ma3:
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
