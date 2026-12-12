"""Exit defense for 龙虾/USDT positions using closed HTF structure and optional profit lock."""

from __future__ import annotations

import math
from typing import Any, Dict, Optional, Tuple

# 唯一一套五階抗洗盤移動停利（已徹底清除舊版 7 階 LADDER_TIERS 與舊現貨比例鎖利）
FIVE_TIER_LOCK_BANDS: Tuple[Tuple[int, float, float, float], ...] = (
    (1, 3.0, 5.0, 1.0),
    (2, 5.0, 7.0, 2.0),
    (3, 7.0, 8.0, 4.0),
    (4, 8.0, 10.0, 5.0),
)
TIER5_ACTIVATION_NET_ROI_PCT = 10.0
TIER5_STRUCTURE_KEEP_RATIO = 0.60   # 回吐 40% + 收盤破 1M KC 中軌
TIER5_FLASH_CRASH_KEEP_RATIO = 0.45  # 盤中閃崩回吐 55% 硬底線


def compute_position_net_roi_pct(
    position: Any,
    current_price: float,
    *,
    fee_rate: float = 0.0005,
) -> Optional[float]:
    """Precision margin net ROI % using initial_margin = (entry * qty) / leverage."""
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
        # Fallback when qty omitted in synthetic unit tests: use unit qty=1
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


def _closed_midline_direction(frame: Any) -> Optional[str]:
    """Return 'UP' or 'DOWN' from closed bars t-1 vs t-2, or None if flat/invalid."""
    if frame is None or len(frame) < 2:
        return None
    # If frame has >= 3 rows and last row is forming, callers may pass closed frame or full frame.
    # Here we check iloc[-1] vs iloc[-2] when frame is closed, or if 'kc_middle' is present.
    try:
        m1 = float(frame["kc_middle"].iloc[-1])
        m2 = float(frame["kc_middle"].iloc[-2])
    except (KeyError, TypeError, ValueError, IndexError):
        return None
    if not (math.isfinite(m1) and math.isfinite(m2)):
        return None
    if m1 > m2:
        return "UP"
    if m1 < m2:
        return "DOWN"
    return None


def _bar_ts_ms(frame: Any) -> int:
    if frame is None or len(frame) == 0:
        return 0
    row = frame.iloc[-1]
    ts_val = row.get("timestamp", row.get("open_time", 0)) if hasattr(row, "get") else 0
    try:
        bar_id = int(float(ts_val))
    except (TypeError, ValueError, OverflowError):
        return 0
    if 0 < bar_id < 1e11:
        bar_id *= 1000
    return bar_id


LOBSTER_EXIT_EFFECTIVE_SLOPE_ATR_MULT = 0.05
LOBSTER_EXIT_EFFECTIVE_SLOPE_PCT = 0.0003
LOBSTER_EMERGENCY_HARD_STOP_PCT = 0.009
LOBSTER_EMERGENCY_HARD_STOP_ATR_MULT = 1.5
LOBSTER_BREAKEVEN_ACTIVATE_PCT = 0.010
LOBSTER_PROFIT_TRAIL_ACTIVATE_PCT = 0.020
LOBSTER_PROFIT_TRAIL_DRAWBACK_RATIO = 0.40


def evaluate_lobster_tick_emergency_exit(
    position: Any,
    frame_1m: Any,
    frame_3m: Any,
    current_price: float,
) -> Optional[Dict[str, Any]]:
    """Layer 1 highest-priority tick-level emergency exit (ignores all hold protections)."""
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

    pnl_pct = (
        (current_price - entry_price) / entry_price if side_u == "LONG"
        else (entry_price - current_price) / entry_price
    )
    peak_pct = max(float(extra.get("peak_unrealized_pct") or 0.0), pnl_pct)
    extra["peak_unrealized_pct"] = peak_pct

    closed_1m = _closed_rows(frame_1m)
    atr_1m = float(closed_1m["atr"].iloc[-1]) if (closed_1m is not None and "atr" in closed_1m.columns) else 0.0
    mid_1m = float(closed_1m["kc_middle"].iloc[-1]) if (closed_1m is not None and "kc_middle" in closed_1m.columns) else 0.0
    upper_1m = float(closed_1m["kc_upper"].iloc[-1]) if (closed_1m is not None and "kc_upper" in closed_1m.columns) else 0.0
    lower_1m = float(closed_1m["kc_lower"].iloc[-1]) if (closed_1m is not None and "kc_lower" in closed_1m.columns) else 0.0

    # 1. 盤中即時硬止損（0.9% 或 1.5x 1M ATR）
    loss_dist = (entry_price - current_price) if side_u == "LONG" else (current_price - entry_price)
    atr_stop_hit = atr_1m > 0 and loss_dist >= LOBSTER_EMERGENCY_HARD_STOP_ATR_MULT * atr_1m
    if pnl_pct <= -LOBSTER_EMERGENCY_HARD_STOP_PCT or atr_stop_hit:
        return {
            "reason": f"EMERGENCY_HARD_STOP_{side_u}",
            "zh_label": "硬止損緊急平多" if side_u == "LONG" else "硬止損緊急平空",
            "reduce_only": True,
            "order_type": "MARKET",
            "pnl_pct": pnl_pct,
        }

    # 1.5 盤中單根大瀑布 / 反向大瀑布即時熔斷（單根反向實體 >= 1.5x 1M ATR 且貫穿 1M KC 中軌，立即市價全平）
    if frame_1m is not None and len(frame_1m) > 0 and atr_1m > 0 and mid_1m > 0:
        try:
            live_open = float(frame_1m["open"].iloc[-1])
        except (KeyError, TypeError, ValueError, IndexError):
            live_open = 0.0
        if math.isfinite(live_open) and live_open > 0:
            if side_u == "LONG" and (live_open - current_price) >= 1.5 * atr_1m and current_price < mid_1m:
                return {
                    "reason": "EMERGENCY_WATERFALL_LONG",
                    "zh_label": "大瀑布即時平多",
                    "reduce_only": True,
                    "order_type": "MARKET",
                    "drop_atr": (live_open - current_price) / atr_1m,
                }
            if side_u == "SHORT" and (current_price - live_open) >= 1.5 * atr_1m and current_price > mid_1m:
                return {
                    "reason": "EMERGENCY_WATERFALL_SHORT",
                    "zh_label": "反向大瀑布即時平空",
                    "reduce_only": True,
                    "order_type": "MARKET",
                    "pump_atr": (current_price - live_open) / atr_1m,
                }

    # 2. 唯一一套五階抗洗盤移動停利（peak_net_roi_pct >= 3.0% 啟動，保證金淨報酬率基準）
    net_roi_pct = compute_position_net_roi_pct(position, current_price)
    if net_roi_pct is not None and math.isfinite(net_roi_pct):
        peak_net_roi_pct = max(float(extra.get("peak_net_roi_pct") or 0.0), net_roi_pct)
        extra["peak_net_roi_pct"] = round(peak_net_roi_pct, 4)
        extra["current_net_roi_pct"] = round(net_roi_pct, 4)
        side_zh = "平多" if side_u == "LONG" else "平空"
        if peak_net_roi_pct >= TIER5_ACTIVATION_NET_ROI_PCT:
            extra["lock_tier"] = 5
            extra["lock_floor_pct"] = round(peak_net_roi_pct * TIER5_STRUCTURE_KEEP_RATIO, 4)
            # (b) 第 5 階防閃崩硬底線（Tick 級，回吐超過 55%）
            if net_roi_pct < peak_net_roi_pct * TIER5_FLASH_CRASH_KEEP_RATIO:
                return {
                    "reason": f"EMERGENCY_TIER5_FLASH_CRASH_{side_u}",
                    "zh_label": f"5階閃崩硬底線{side_zh}",
                    "reduce_only": True,
                    "order_type": "MARKET",
                    "lock_tier": 5,
                    "peak_net_roi_pct": peak_net_roi_pct,
                    "net_roi_pct": net_roi_pct,
                }
            # (a) 第 5 階結構回吐止盈（回吐達 40% 且已收線 1M 收盤破 1M KC 中軌）
            if net_roi_pct < peak_net_roi_pct * TIER5_STRUCTURE_KEEP_RATIO and closed_1m is not None and mid_1m > 0:
                last_close_1m = float(closed_1m["close"].iloc[-1])
                broke_mid_closed = (last_close_1m < mid_1m) if side_u == "LONG" else (last_close_1m > mid_1m)
                if broke_mid_closed:
                    return {
                        "reason": f"EMERGENCY_TIER5_MIDLINE_TRAIL_{side_u}",
                        "zh_label": f"5階破軌回吐40%止盈{side_zh}",
                        "reduce_only": True,
                        "order_type": "MARKET",
                        "lock_tier": 5,
                        "peak_net_roi_pct": peak_net_roi_pct,
                        "net_roi_pct": net_roi_pct,
                    }
        else:
            for tier_idx, low_b, high_b, floor_pct in FIVE_TIER_LOCK_BANDS:
                if low_b <= peak_net_roi_pct < high_b:
                    extra["lock_tier"] = tier_idx
                    extra["lock_floor_pct"] = floor_pct
                    if net_roi_pct < floor_pct:
                        return {
                            "reason": f"EMERGENCY_TIER{tier_idx}_LOCK_{side_u}",
                            "zh_label": f"{tier_idx}階鎖利({int(low_b)}%保{int(floor_pct)}%){side_zh}",
                            "reduce_only": True,
                            "order_type": "MARKET",
                            "lock_tier": tier_idx,
                            "peak_net_roi_pct": peak_net_roi_pct,
                            "net_roi_pct": net_roi_pct,
                        }
                    break

    # 3. 極端反向穿軌熔斷（1M 外軌或 3M 中軌緩衝）
    closed_3m = _closed_rows(frame_3m)
    mid_3m = float(closed_3m["kc_middle"].iloc[-1]) if (closed_3m is not None and "kc_middle" in closed_3m.columns) else 0.0
    buf_3m = 0.001 * mid_3m if mid_3m > 0 else 0.0
    if side_u == "LONG":
        if (lower_1m > 0 and current_price < lower_1m) or (mid_3m > 0 and current_price < mid_3m - buf_3m):
            return {
                "reason": "EMERGENCY_BAND_BREACH_LONG",
                "zh_label": "穿軌熔斷平多",
                "reduce_only": True,
                "order_type": "MARKET",
                "allow_smart_flip": True,
            }
    else:
        if (upper_1m > 0 and current_price > upper_1m) or (mid_3m > 0 and current_price > mid_3m + buf_3m):
            return {
                "reason": "EMERGENCY_BAND_BREACH_SHORT",
                "zh_label": "穿軌熔斷平空",
                "reduce_only": True,
                "order_type": "MARKET",
                "allow_smart_flip": True,
            }

    # 第二層（提早進場專屬保護）：開倉後 3 根 1M K 線內收盤重新跌破/站回 1M KC 中軌 -> 假突破快速撤退
    entry_ts_ms = _extract_entry_ts_ms(position)
    if closed_1m is not None and mid_1m > 0:
        last_close = float(closed_1m["close"].iloc[-1])
        broke_back = (side_u == "LONG" and last_close < mid_1m) or (side_u == "SHORT" and last_close > mid_1m)
        if broke_back:
            if extra.get("is_smart_flip_entry"):
                return {
                    "reason": "EMERGENCY_SMART_FLIP_FAKEOUT_EXIT",
                    "zh_label": "反手假突破撤退",
                    "reduce_only": True,
                    "order_type": "MARKET",
                }
            if entry_ts_ms > 0 and "open_time" in closed_1m.columns:
                bars_since_entry = int((closed_1m["open_time"].astype(float) > entry_ts_ms).sum())
                if 1 <= bars_since_entry <= 3:
                    return {
                        "reason": "EARLY_BREAKOUT_FAKEOUT_EXIT",
                        "zh_label": "假突破快速撤退",
                        "reduce_only": True,
                        "order_type": "MARKET",
                        "bars_since_entry": bars_since_entry,
                    }
    return None
_PEAK_VALLEY_EXEMPT_REASONS = frozenset({
    "KC_OUTER_PEAK_TURN",
    "KC_OUTER_VALLEY_TURN",
    "EXIT_BY_VERIFIED_OUTER_KC_PEAK",
    "EXIT_BY_VERIFIED_OUTER_KC_VALLEY",
    "EXIT_BY_NET_ROE_PROFIT_LOCK",
})


def _closed_rows(frame: Any):
    if frame is None or len(frame) == 0:
        return None
    if hasattr(frame, "columns") and "is_closed" in frame.columns:
        closed = frame[frame["is_closed"] != False]  # noqa: E712
        return closed if len(closed) > 0 else None
    return frame


def lobster_midline_exit_veto_reason(
    frame_1m: Any,
    frame_3m: Any,
    side: str,
    exit_reason: str = "",
) -> Optional[str]:
    """Symmetric LONG/SHORT closed-bar exit protection.

    1. Closed 1M bar confirmation only (no intrabar tick front-running).
    2. Candle color protection: green bar never closes LONG; red bar never closes SHORT.
    3. Effective 1M KC midline slope threshold (2 consecutive bars OR >= effective threshold).
    4. 3M KC midline structure hold protection (exempts verified peak/valley take-profit).
    """
    side_u = str(side or "").upper()
    if side_u not in {"LONG", "SHORT"}:
        return None
    if str(exit_reason or "").upper() in _PEAK_VALLEY_EXEMPT_REASONS:
        return None

    closed_1m = _closed_rows(frame_1m)
    if closed_1m is None or len(closed_1m) < 3:
        return "VETO_EXIT_INSUFFICIENT_CLOSED_1M"

    try:
        c_open = float(closed_1m["open"].iloc[-1])
        c_close = float(closed_1m["close"].iloc[-1])
        m1 = float(closed_1m["kc_middle"].iloc[-1])
        m2 = float(closed_1m["kc_middle"].iloc[-2])
        m3 = float(closed_1m["kc_middle"].iloc[-3])
        atr_1m = float(closed_1m["atr"].iloc[-1]) if "atr" in closed_1m.columns else 0.0
    except (KeyError, TypeError, ValueError, IndexError):
        return "VETO_EXIT_INVALID_CLOSED_1M"

    # 4. K 線顏色平倉防護：收陽線（綠K）不平多，收陰線（紅K）不平空
    if side_u == "LONG" and c_close > c_open:
        return "VETO_EXIT_LONG_BULL_CANDLE"
    if side_u == "SHORT" and c_close < c_open:
        return "VETO_EXIT_SHORT_BEAR_CANDLE"

    # 2. 有效斜率門檻：須連 2 根同向移動，或單根變化幅度大於有效斜率閾值
    min_delta = max(
        LOBSTER_EXIT_EFFECTIVE_SLOPE_ATR_MULT * max(atr_1m, 0.0),
        LOBSTER_EXIT_EFFECTIVE_SLOPE_PCT * abs(m2),
    )
    if side_u == "LONG":
        two_bars_down = (m1 < m2) and (m2 < m3)
        strong_down = (m2 - m1) >= min_delta
        if not (two_bars_down or strong_down):
            return "VETO_EXIT_1M_MIDLINE_NOISE_FLAT"
    else:
        two_bars_up = (m1 > m2) and (m2 > m3)
        strong_up = (m1 - m2) >= min_delta
        if not (two_bars_up or strong_up):
            return "VETO_EXIT_1M_MIDLINE_NOISE_FLAT"

    # 3. 3M 結構底線抱單保護（多空完全鏡像對稱）
    closed_3m = _closed_rows(frame_3m)
    if closed_3m is not None and len(closed_3m) >= 2:
        try:
            mid3_curr = float(closed_3m["kc_middle"].iloc[-1])
            mid3_prev = float(closed_3m["kc_middle"].iloc[-2])
        except (KeyError, TypeError, ValueError, IndexError):
            mid3_curr = mid3_prev = 0.0
        if math.isfinite(mid3_curr) and math.isfinite(mid3_prev) and mid3_curr > 0:
            if side_u == "LONG" and mid3_curr > mid3_prev and c_close >= mid3_curr:
                return "VETO_EXIT_LONG_3M_STRUCTURE_HOLD"
            if side_u == "SHORT" and mid3_curr < mid3_prev and c_close <= mid3_curr:
                return "VETO_EXIT_SHORT_3M_STRUCTURE_HOLD"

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
    """Evaluate the Lobster Net ROE lock and closed 1m KC exits.

    Returns:
        (exit_reason_or_none, close_ratio, details_dict)
    """
    side = str(
        position.get("side") if isinstance(position, dict) else getattr(position.side, "value", position.side)
    ).upper()
    extra = position.get("extra") if isinstance(position, dict) else getattr(position, "extra", None)
    if not isinstance(extra, dict):
        extra = {}

    # 第一層（最高優先級）：盤中即時緊急熔斷（無視一切防護規則，立即市價全平）
    emergency_ev = evaluate_lobster_tick_emergency_exit(
        position, frame_1m, frame_3m, float(current_price or 0.0),
    )
    if emergency_ev is not None:
        return str(emergency_ev["reason"]), 1.0, {
            "stage": -1,
            "exit_reason": emergency_ev["reason"],
            **emergency_ev,
        }

    from core.services.lobster_kc_exit_monitor import evaluate_lobster_intrabar_exit
    live_evidence = evaluate_lobster_intrabar_exit(
        frame_1m, side, position, current_price, now_ms=now_ms,
    )
    if live_evidence is not None:
        return str(live_evidence["reason"]), 1.0, {
            "stage": 0,
            "exit_reason": live_evidence["reason"],
            **live_evidence,
        }

    from core.config import ENABLE_PROFIT_LOCK
    if ENABLE_PROFIT_LOCK:
        lock_position = (
            position if isinstance(position, dict)
            else position.to_dict() if callable(getattr(position, "to_dict", None))
            else vars(position)
        )
        lock_extra = lock_position.get("extra")
        if not isinstance(lock_extra, dict):
            lock_extra = {}
            lock_position["extra"] = lock_extra
        from core.services.exits.net_roe_profit_lock import evaluate_net_roe_profit_lock

        should_exit, reason, lock_details = evaluate_net_roe_profit_lock(
            lock_position, current_price, side,
        )
        if not isinstance(position, dict):
            position_extra = getattr(position, "extra", None)
            if isinstance(position_extra, dict):
                position_extra.update(lock_extra)
            else:
                position.extra = lock_extra
        if should_exit and reason == "EXIT_BY_NET_ROE_PROFIT_LOCK":
            return reason, 1.0, {
                "stage": 1,
                "exit_reason": reason,
                "lock_type": "NET_ROE_5_POINT_STAGES_V2",
                "floor_net_roe_pct": lock_details.get("profit_lock_floor"),
                "current_net_roe_pct": lock_details.get("current_net_roe"),
                **lock_details,
                "bar_id": _bar_ts_ms(frame_1m),
            }
    else:
        for key in ("peak_net_roe", "locked_roi_floor", "net_roi_profit_lock_state"):
            extra.pop(key, None)

    from core.services.lobster_5m_policy import (
        LOBSTER_DUAL_MIDLINE_EXIT_REASON,
        lobster_5m_ema7_1m_midline_exit_evidence,
    )
    evidence = lobster_5m_ema7_1m_midline_exit_evidence(
        frame_1m, side, position,
        frame_3m=frame_3m, frame_5m=frame_5m, frame_15m=frame_15m,
        now_ms=now_ms,
    )
    if evidence is not None:
        reason = str(evidence.get("reason") or LOBSTER_DUAL_MIDLINE_EXIT_REASON)
        veto = lobster_midline_exit_veto_reason(frame_1m, frame_3m, side, reason)
        if veto is not None:
            return None, 0.0, {
                "reason": "HOLD",
                "veto_reason": veto,
                "blocked_exit_reason": reason,
                "profit_lock_enabled": ENABLE_PROFIT_LOCK,
            }
        return reason, 1.0, {
            "stage": 2,
            "exit_reason": reason,
            **evidence,
        }

    return None, 0.0, {
        "reason": "HOLD",
        "profit_lock_enabled": ENABLE_PROFIT_LOCK,
    }
