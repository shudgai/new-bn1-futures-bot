"""Three-layer exit defense for 龙虾/USDT (Lobster) positions.

All K-line indicator checks use closed bars (t-1 and t-2) and never trigger
on the entry candle itself. All ROE% values are net ROE% after double-sided fees.
"""

from __future__ import annotations

import math
from typing import Any, Dict, Optional, Tuple

from core.services.exits.tick_hard_stop import _compute_net_roe

DEFAULT_MIN_NOTIONAL_USDT = 5.0

LADDER_TIERS: Tuple[Tuple[int, float, float], ...] = (
    (1, 2.5, 0.5),
    (2, 4.0, 1.8),
    (3, 6.0, 3.5),
    (4, 8.5, 5.8),
    (5, 11.5, 8.5),
    (6, 15.0, 12.0),
)


def compute_ladder_lock_state(
    peak_net_roe: float,
    prev_floor: float = 0.0,
    prev_tier: int = 0,
) -> Tuple[int, float]:
    """Return (tier, locked_floor_pct) monotonically (only moves up)."""
    tier = int(prev_tier or 0)
    floor = float(prev_floor or 0.0)

    if peak_net_roe > 15.0:
        tier = max(tier, 7)
        floor = max(floor, 12.0, peak_net_roe - 3.0)
    else:
        for t_idx, threshold, t_floor in LADDER_TIERS:
            if peak_net_roe >= threshold:
                tier = max(tier, t_idx)
                floor = max(floor, t_floor)
    return tier, round(floor, 4)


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


def _closed_bars_past_entry(frame_1m: Any, position: Any) -> Optional[Tuple[Any, Any, int]]:
    """Return (t_minus_2, t_minus_1, bar_id_ms) if >=2 closed bars exist past entry."""
    if frame_1m is None or len(frame_1m) < 3:
        return None
    # Assume last row is forming bar t; t-1 is iloc[-2], t-2 is iloc[-3]
    # Note: if frame_1m only contains closed bars, callers pass closed frame;
    # here we check standard DataFrame where iloc[-2] is t-1 and iloc[-3] is t-2.
    t1 = frame_1m.iloc[-2]
    t2 = frame_1m.iloc[-3]
    ts_val = t1.get("timestamp", t1.get("open_time", 0)) if hasattr(t1, "get") else 0
    try:
        bar_id = int(float(ts_val))
    except (TypeError, ValueError, OverflowError):
        bar_id = 0
    if 0 < bar_id < 1e11:
        bar_id *= 1000
    entry_ts = _extract_entry_ts_ms(position)
    if entry_ts > 0 and bar_id > 0 and bar_id <= entry_ts:
        return None
    return t2, t1, bar_id


def _check_layer1_kc_outer_decay(
    side: str,
    net_roe: float,
    t2: Any,
    t1: Any,
) -> Optional[Dict[str, Any]]:
    if net_roe < 4.0:
        return None
    try:
        o1 = float(t1["open"])
        h1 = float(t1["high"])
        l1 = float(t1["low"])
        c1 = float(t1["close"])
        o2 = float(t2["open"])
        c2 = float(t2["close"])
        ma5_1 = float(t1["ma5"])
        kc_upper_1 = float(t1["kc_upper"])
        kc_lower_1 = float(t1["kc_lower"])
    except (KeyError, TypeError, ValueError):
        return None

    candle_range = h1 - l1
    if candle_range <= 0:
        return None
    t2_mid = (o2 + c2) / 2.0

    if side == "LONG":
        touched_outer = h1 >= kc_upper_1 or c1 >= kc_upper_1
        if not touched_outer:
            return None
        upper_wick = h1 - max(o1, c1)
        long_upper_wick = upper_wick > 0.5 * candle_range
        broke_t2_mid = c1 < t2_mid
        broke_ma5 = c1 < ma5_1
        if long_upper_wick or broke_t2_mid or broke_ma5:
            return {
                "layer": 1,
                "side": side,
                "net_roe": net_roe,
                "long_upper_wick": long_upper_wick,
                "broke_t2_mid": broke_t2_mid,
                "broke_ma5": broke_ma5,
            }
    elif side == "SHORT":
        touched_outer = l1 <= kc_lower_1 or c1 <= kc_lower_1
        if not touched_outer:
            return None
        lower_wick = min(o1, c1) - l1
        long_lower_wick = lower_wick > 0.5 * candle_range
        broke_t2_mid = c1 > t2_mid
        broke_ma5 = c1 > ma5_1
        if long_lower_wick or broke_t2_mid or broke_ma5:
            return {
                "layer": 1,
                "side": side,
                "net_roe": net_roe,
                "long_lower_wick": long_lower_wick,
                "broke_t2_mid": broke_t2_mid,
                "broke_ma5": broke_ma5,
            }
    return None


def evaluate_lobster_three_layer_exit(
    frame_1m: Any,
    position: Any,
    current_price: float,
    *,
    min_notional: float = DEFAULT_MIN_NOTIONAL_USDT,
) -> Tuple[Optional[str], float, Dict[str, Any]]:
    """Evaluate 3-layer exit defense for 龙虾/USDT.

    Returns:
        (exit_reason_or_none, close_ratio, details_dict)
        close_ratio is 0.5 for partial close, 1.0 for full close, 0.0 for hold.
    """
    side = str(
        position.get("side") if isinstance(position, dict) else getattr(position.side, "value", position.side)
    ).upper()
    entry_price = float(
        position.get("entry_price", 0.0) if isinstance(position, dict) else getattr(position, "entry_price", 0.0)
    )
    leverage = float(
        position.get("leverage", 5.0) if isinstance(position, dict) else getattr(position, "leverage", 5.0)
    ) or 5.0
    qty = float(
        position.get("quantity", 0.0) if isinstance(position, dict) else getattr(position, "quantity", 0.0)
    )
    extra = position.get("extra", {}) if isinstance(position, dict) else (position.extra if isinstance(position.extra, dict) else {})

    net_roe = _compute_net_roe(side, entry_price, current_price, leverage)
    prev_peak = float(extra.get("peak_net_roe", 0.0) or 0.0)
    peak_net_roe = max(prev_peak, net_roe)

    lock_state = extra.get("net_roi_profit_lock_state") or {}
    prev_floor = float(lock_state.get("locked_roi_floor", 0.0) or 0.0)
    prev_tier = int(lock_state.get("tier", 0) or 0)
    tier, locked_floor = compute_ladder_lock_state(peak_net_roe, prev_floor, prev_tier)

    # Update monotonic state in extra
    extra["peak_net_roe"] = round(peak_net_roe, 4)
    extra["locked_roi_floor"] = locked_floor
    extra["net_roi_profit_lock_state"] = {
        "rule": "LADDER_7_TIER",
        "tier": tier,
        "peak_net_roe": round(peak_net_roe, 4),
        "locked_roi_floor": locked_floor,
        "current_net_roe": round(net_roe, 4),
        "armed": tier >= 1,
    }

    bars = _closed_bars_past_entry(frame_1m, position)
    if bars is None:
        return None, 0.0, {"reason": "SAME_CANDLE_OR_INSUFFICIENT_BARS", "net_roe": net_roe, "peak_net_roe": peak_net_roe}
    t2, t1, bar_id = bars

    # Layer 1: KC Outer Band Momentum Decay 50% Partial TP (once per position)
    if not bool(extra.get("partial_tp_done", False)):
        l1_ev = _check_layer1_kc_outer_decay(side, net_roe, t2, t1)
        if l1_ev is not None:
            remaining_notional = (qty * 0.5) * current_price
            if qty > 0 and remaining_notional < min_notional:
                return "KC_OUTER_FULL_MIN_NOTIONAL", 1.0, {
                    **l1_ev,
                    "exit_reason": "KC_OUTER_FULL_MIN_NOTIONAL",
                    "remaining_notional": remaining_notional,
                    "min_notional": min_notional,
                    "bar_id": bar_id,
                }
            return "KC_OUTER_PARTIAL_50", 0.5, {
                **l1_ev,
                "exit_reason": "KC_OUTER_PARTIAL_50",
                "remaining_notional": remaining_notional,
                "bar_id": bar_id,
            }

    # Layer 2: 7-Tier Ladder Hard Profit Lock
    if tier >= 1 and net_roe <= locked_floor:
        reason = f"LADDER_LOCK_TIER_{tier}"
        return reason, 1.0, {
            "layer": 2,
            "exit_reason": reason,
            "tier": tier,
            "locked_floor": locked_floor,
            "peak_net_roe": round(peak_net_roe, 4),
            "current_net_roe": round(net_roe, 4),
            "bar_id": bar_id,
        }

    # Layer 3: 1m KC Midline Reversal Full Close
    from core.services.lobster_5m_policy import lobster_htf_midline_exit_evidence

    mid_ev = lobster_htf_midline_exit_evidence(frame_1m, side, position=position)
    if mid_ev is not None:
        return "KC_1M_MIDLINE_REVERSAL", 1.0, {
            "layer": 3,
            "exit_reason": "KC_1M_MIDLINE_REVERSAL",
            "midline_evidence": mid_ev,
            "bar_id": bar_id,
        }

    return None, 0.0, {
        "reason": "HOLD",
        "net_roe": round(net_roe, 4),
        "peak_net_roe": round(peak_net_roe, 4),
        "tier": tier,
        "locked_floor": locked_floor,
    }
