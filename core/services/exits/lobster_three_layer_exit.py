"""Exit defense for 龙虾/USDT positions using closed HTF structure and optional profit lock."""

from __future__ import annotations

import math
from typing import Any, Dict, Optional, Tuple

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
    """Legacy 7-tier helper; the active exit path uses Net ROE V2."""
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
        return reason, 1.0, {
            "stage": 2,
            "exit_reason": reason,
            **evidence,
        }

    return None, 0.0, {
        "reason": "HOLD",
        "profit_lock_enabled": ENABLE_PROFIT_LOCK,
    }
