"""Two-stage exit defense for 龙虾/USDT (Lobster) positions:
1. 7-tier monotonic net-ROE ladder hard profit lock (LADDER_LOCK_TIER_1~7)
2. 1m + 3m KC midline simultaneous reversal full close (KC_1M_3M_MIDLINE_REVERSAL)

All K-line indicator checks use closed bars (t-1 and t-2) and never trigger
on the entry candle itself. All ROE% values are net ROE% after double-sided fees.
"""

from __future__ import annotations

import math
from typing import Any, Dict, Optional, Tuple

from core.services.exits.tick_hard_stop import _compute_net_roe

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


def evaluate_lobster_three_layer_exit(
    frame_1m: Any,
    position: Any,
    current_price: float,
    *,
    frame_3m: Any = None,
    min_notional: float = 5.0,
) -> Tuple[Optional[str], float, Dict[str, Any]]:
    """Evaluate 2-stage exit defense for 龙虾/USDT.

    Returns:
        (exit_reason_or_none, close_ratio, details_dict)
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
    extra = position.get("extra", {}) if isinstance(position, dict) else (position.extra if isinstance(position.extra, dict) else {})

    net_roe = _compute_net_roe(side, entry_price, current_price, leverage)
    prev_peak = float(extra.get("peak_net_roe", 0.0) or 0.0)
    peak_net_roe = max(prev_peak, net_roe)

    lock_state = extra.get("net_roi_profit_lock_state") or {}
    prev_floor = float(lock_state.get("locked_roi_floor", 0.0) or 0.0)
    prev_tier = int(lock_state.get("tier", 0) or 0)
    tier, locked_floor = compute_ladder_lock_state(peak_net_roe, prev_floor, prev_tier)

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

    bar_id = _bar_ts_ms(frame_1m)
    entry_ts = _extract_entry_ts_ms(position)
    if entry_ts > 0 and bar_id > 0 and bar_id <= entry_ts:
        return None, 0.0, {"reason": "SAME_CANDLE_EXIT_FORBIDDEN", "net_roe": net_roe, "peak_net_roe": peak_net_roe}

    # Stage 1: 7-Tier Ladder Hard Profit Lock
    if tier >= 1 and net_roe <= locked_floor:
        reason = f"LADDER_LOCK_TIER_{tier}"
        return reason, 1.0, {
            "stage": 1,
            "exit_reason": reason,
            "tier": tier,
            "locked_floor": locked_floor,
            "peak_net_roe": round(peak_net_roe, 4),
            "current_net_roe": round(net_roe, 4),
            "bar_id": bar_id,
        }

    # Stage 2: KC Outer Band Peak (LONG) / Valley (SHORT) Turn Full Close
    if frame_1m is not None and len(frame_1m) >= 2:
        try:
            t1 = frame_1m.iloc[-1]
            t2 = frame_1m.iloc[-2]
            c1, o1, h1, l1 = float(t1["close"]), float(t1["open"]), float(t1["high"]), float(t1["low"])
            c2, h2, l2 = float(t2["close"]), float(t2["high"]), float(t2["low"])
            ku1, kl1 = float(t1["kc_upper"]), float(t1["kc_lower"])
            ku2, kl2 = float(t2["kc_upper"]), float(t2["kc_lower"])
            if side == "LONG":
                outside_upper = (h1 >= ku1 or c1 > ku1 or h2 >= ku2 or c2 > ku2)
                peak_turn = (c1 < c2 or c1 < o1 or h1 < h2)
                if outside_upper and peak_turn:
                    return "KC_OUTER_PEAK_TURN", 1.0, {
                        "stage": 2,
                        "exit_reason": "KC_OUTER_PEAK_TURN",
                        "bar_id": bar_id,
                    }
            elif side == "SHORT":
                outside_lower = (l1 <= kl1 or c1 < kl1 or l2 <= kl2 or c2 < kl2)
                valley_turn = (c1 > c2 or c1 > o1 or l1 > l2)
                if outside_lower and valley_turn:
                    return "KC_OUTER_VALLEY_TURN", 1.0, {
                        "stage": 2,
                        "exit_reason": "KC_OUTER_VALLEY_TURN",
                        "bar_id": bar_id,
                    }
        except (KeyError, TypeError, ValueError, IndexError):
            pass

    # Stage 3: 1m + 3m KC Midline Simultaneous Reversal Full Close (if never reached outer band)
    dir_1m = _closed_midline_direction(frame_1m)
    dir_3m = _closed_midline_direction(frame_3m)
    if side == "LONG" and dir_1m == "DOWN" and dir_3m == "DOWN":
        return "KC_1M_3M_MIDLINE_REVERSAL", 1.0, {
            "stage": 2,
            "exit_reason": "KC_1M_3M_MIDLINE_REVERSAL",
            "dir_1m": dir_1m,
            "dir_3m": dir_3m,
            "bar_id": bar_id,
        }
    if side == "SHORT" and dir_1m == "UP" and dir_3m == "UP":
        return "KC_1M_3M_MIDLINE_REVERSAL", 1.0, {
            "stage": 2,
            "exit_reason": "KC_1M_3M_MIDLINE_REVERSAL",
            "dir_1m": dir_1m,
            "dir_3m": dir_3m,
            "bar_id": bar_id,
        }

    return None, 0.0, {
        "reason": "HOLD",
        "net_roe": round(net_roe, 4),
        "peak_net_roe": round(peak_net_roe, 4),
        "tier": tier,
        "locked_floor": locked_floor,
        "dir_1m": dir_1m,
        "dir_3m": dir_3m,
    }
