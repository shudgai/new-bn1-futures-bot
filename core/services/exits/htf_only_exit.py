"""HTF structure exits, confirmed 1m midline reversals, and finite STOP_LOSS unlock.

Rules enforced:
- Explicit 1m midline reversals require the KC midline and MA3/MA5 cross confirmation.
- Confirmed 5M/15M structure exits remain available, but cannot veto an authorized exit.
- Missing/stale/unclosed HTF data is Fail-Closed only for HTF structure exits.
- Net ROE Profit Lock and Disaster/Emergency exits remain independent and unblocked.
"""

from __future__ import annotations

import logging
import math
import time
from typing import Any, Dict, Optional, Tuple

logger = logging.getLogger("uvicorn.error")

POSITION_EXIT_POLICY_CONFIG: Dict[str, Any] = {
    "policy": "1M_MIDLINE_REVERSAL_OR_HTF_STRUCTURE_OR_NET_ROE_LOCK",
    "ordinary_kc_reversal": "1M_KC_MIDLINE_WITH_MA3_MA5_CROSS",
    "exit_decision_timeframe": "1M,5M,15M",
    "exit_confirmation": "1M_CLOSED_MIDLINE_CROSS_AND_HTF_COMPLETED_CANDLES",
    "ordinary_exit_1m_enabled": True,
    "meme_holding_timeframe": "5M",
    "meme_holding_buffer_atr": 0.0,
    "min_completed_held_bars_timeframe": "5M",
    "min_completed_held_bars": 0,
    "htf_lock": "FAIL_CLOSED_ON_MISSING_DATA",
    "disaster_exits": "ENABLED",
    "single_position_hard_stops": "DISABLED",
    "account_hard_stops": "ENABLED",
    "net_roe_profit_lock": "ENABLED",
    "profit_lock_start_net_roe": 10,
    "profit_lock_initial_floor_net_roe": 5,
    "profit_lock_stage_interval_net_roe": 5,
    "profit_lock_floor_increment_net_roe": 5,
    "profit_lock_fixed_giveback_percentage_points": 5,
    "profit_lock_evaluation": "5M_CLOSED_BAR_AND_LIVE_QUOTE",
}


def log_position_exit_policy_startup() -> None:
    """Emit startup log reflecting actual HTF-ONLY exit configuration."""
    from core.services.lobster_5m_policy import lobster_5m_policy_enabled
    if lobster_5m_policy_enabled("龙虾/USDT"):
        logger.info(
            "POSITION_EXIT_POLICY_GENERIC scope=OTHER_SYMBOLS "
            "lobster_8006_override=SEE_LOBSTER_1M_POLICY_LOG"
        )
        return
    cfg = POSITION_EXIT_POLICY_CONFIG
    logger.info(
        "POSITION_EXIT_POLICY=%s exit_decision_timeframe=%s exit_confirmation=%s "
        "ordinary_exit_1m_enabled=%s meme_holding_timeframe=%s "
        "min_completed_held_bars_timeframe=%s htf_lock=%s disaster_exits=%s "
        "single_position_hard_stops=%s account_hard_stops=%s "
        "net_roe_profit_lock=%s profit_lock_start_net_roe=%s "
        "profit_lock_initial_floor_net_roe=%s profit_lock_stage_interval_net_roe=%s "
        "profit_lock_floor_increment_net_roe=%s profit_lock_fixed_giveback_percentage_points=%s "
        "profit_lock_evaluation=%s",
        cfg["policy"],
        cfg["exit_decision_timeframe"],
        cfg["exit_confirmation"],
        str(cfg["ordinary_exit_1m_enabled"]).lower(),
        cfg["meme_holding_timeframe"],
        cfg["min_completed_held_bars_timeframe"],
        cfg["htf_lock"],
        cfg["disaster_exits"],
        cfg["single_position_hard_stops"],
        cfg["account_hard_stops"],
        cfg["net_roe_profit_lock"],
        cfg["profit_lock_start_net_roe"],
        cfg["profit_lock_initial_floor_net_roe"],
        cfg["profit_lock_stage_interval_net_roe"],
        cfg["profit_lock_floor_increment_net_roe"],
        cfg["profit_lock_fixed_giveback_percentage_points"],
        cfg["profit_lock_evaluation"],
    )


def _is_valid_htf_snapshot(snap: Any) -> bool:
    if not isinstance(snap, dict):
        return False
    req = ("mid", "prev_mid", "ma5", "prev_ma5", "ma15", "prev_ma15", "close")
    for k in req:
        try:
            v = float(snap[k])
        except (KeyError, TypeError, ValueError, OverflowError):
            return False
        if not math.isfinite(v) or v <= 0.0:
            return False
    return True


def evaluate_htf_only_ordinary_exit(
    position: Dict[str, Any],
    frame: Any,
    *,
    frame_5m: Any = None,
    frame_15m: Any = None,
    now_ms: Optional[int] = None,
    max_htf_stale_ms: int = 1_200_000,
) -> Tuple[bool, str, Dict[str, Any]]:
    """Evaluate ordinary structural exit strictly from completed 5M/15M HTF candles.

    Never uses 1M candles, 1M MA5/MA15, or 1M KC_MID.
    A confirmed 5M reversal is sufficient; 15M is context and cannot postpone it.
    """
    side = str((position or {}).get("side") or "").upper()
    if side not in ("LONG", "SHORT"):
        return False, "HTF_EXIT_BLOCKED_INVALID_SIDE", {}

    from core.gates.htf_trend_lock import _resolve_pairs

    pairs = _resolve_pairs(frame, frame_5m, frame_15m)
    p5 = pairs.get("5m")
    p15 = pairs.get("15m")

    if not _is_valid_htf_snapshot(p5):
        return False, "HTF_DATA_INVALID", {"has_5m": False, "has_15m": p15 is not None}
    if not _is_valid_htf_snapshot(p15):
        p15 = None

    # Check explicit unclosed/stale HTF attributes if provided
    attrs = getattr(frame, "attrs", {}) if frame is not None else {}
    if isinstance(attrs, dict):
        if attrs.get("htf_unclosed") is True:
            return False, "HTF_EXIT_BLOCKED_UNCLOSED_CANDLE", {}
        htf_ts = attrs.get("htf_snapshot_ms")
        if htf_ts is not None and now_ms is not None:
            try:
                if (int(now_ms) - int(htf_ts)) > max_htf_stale_ms:
                    return False, "HTF_DATA_STALE", {"age_ms": int(now_ms) - int(htf_ts)}
            except (TypeError, ValueError):
                return False, "HTF_DATA_INVALID", {}

    # 5M is the primary confirmed exit timeframe. Keep 15M metrics for
    # diagnostics, but do not wait for a full 15M reversal after 5M has
    # confirmed the opposite structure.
    if side == "LONG":
        p15_supports = bool(p15) and (
            float(p15["mid"]) > float(p15["prev_mid"])
            and float(p15["ma5"]) > float(p15["prev_ma5"])
            and float(p15["ma15"]) > float(p15["prev_ma15"])
        )
        p5_reversed = (
            float(p5["mid"]) < float(p5["prev_mid"])
            and float(p5["close"]) < float(p5["mid"])
        )
    else:
        p15_supports = bool(p15) and (
            float(p15["mid"]) < float(p15["prev_mid"])
            and float(p15["ma5"]) < float(p15["prev_ma5"])
            and float(p15["ma15"]) < float(p15["prev_ma15"])
        )
        p5_reversed = (
            float(p5["mid"]) > float(p5["prev_mid"])
            and float(p5["close"]) > float(p5["mid"])
        )

    if not p5_reversed:
        return False, "HTF_EXIT_BLOCKED_5M_NOT_REVERSED", {"p15_supports": p15_supports, "p5_reversed": False}

    # Only a completed 5m candle after the actual fill can end this position.
    opened = (
        (position or {}).get("open_timestamp_ms")
        or (position or {}).get("open_timestamp")
        or (position or {}).get("entry_timestamp")
    )
    if opened is not None and p5.get("timestamp") is not None:
        try:
            opened_ms = float(opened)
            if opened_ms < 1e11:
                opened_ms *= 1000.0
            entry_5m_bar_ms = math.floor(opened_ms / 300_000.0) * 300_000.0
            bar_ms = float(p5["timestamp"])
            if bar_ms < 1e11:
                bar_ms *= 1000.0
            if bar_ms < entry_5m_bar_ms:
                return False, "HTF_EXIT_BLOCKED_PRE_ENTRY_CANDLE", {
                    "5m_bar_timestamp": bar_ms, "open_timestamp_ms": opened_ms,
                }
        except (TypeError, ValueError, OverflowError):
            return False, "HTF_EXIT_BLOCKED_INVALID_ENTRY_TIME", {}

    return True, "EXIT_BY_HTF_5M_MIDLINE_REVERSAL", {
        "policy": POSITION_EXIT_POLICY_CONFIG["policy"],
        "p15_supports": p15_supports,
        "p5_reversed": True,
    }


def evaluate_sl_lock_unlock(
    state_machine: Any,
    frame: Any,
    *,
    now_ms: Optional[int] = None,
    cooldown_sec: float = 300.0,
    required_5m_bars: int = 1,
    persist: bool = False,
    target_side: str = "",
    frame_3m: Any = None,
) -> Tuple[bool, str]:
    """Structure-reset priority unlock for LAST_EXIT_SL_LOCK (100% symmetric LONG/SHORT):
    - LONG unlock: closed 1M close > 1M KC mid & > 3M EMA3, 1M KC mid strictly rising, bullish candle (close > open).
    - SHORT unlock: closed 1M close < 1M KC mid & < 3M EMA3, 1M KC mid strictly falling, bearish candle (close < open).
    """
    if getattr(state_machine, "last_exit_reason", "") != "STOP_LOSS":
        return True, "NO_SL_LOCK"

    side_u = str(target_side or "").upper()
    closed_1m = frame
    if frame is not None and hasattr(frame, "columns") and "is_closed" in frame.columns:
        closed_1m = frame[frame["is_closed"] != False]  # noqa: E712

    if closed_1m is None or len(closed_1m) < 2 or "kc_middle" not in getattr(closed_1m, "columns", ()):
        return False, "LAST_EXIT_SL_LOCK_WAIT_STRUCTURE_RESET"

    try:
        c1 = float(closed_1m["close"].iloc[-1])
        o1 = float(closed_1m["open"].iloc[-1]) if "open" in closed_1m.columns else c1
        mid_1m = float(closed_1m["kc_middle"].iloc[-1])
        mid_1m_prev = float(closed_1m["kc_middle"].iloc[-2])
    except (KeyError, TypeError, ValueError, IndexError):
        return False, "LAST_EXIT_SL_LOCK_WAIT_STRUCTURE_RESET"

    if not all(math.isfinite(v) and v > 0 for v in (c1, o1, mid_1m, mid_1m_prev)):
        return False, "LAST_EXIT_SL_LOCK_WAIT_STRUCTURE_RESET"

    # 取得 3M EMA3（優先使用傳入 frame_3m，其次 frame.attrs["df_3m"]）
    ema3_3m = None
    f3 = frame_3m
    if f3 is None and frame is not None:
        attrs = getattr(frame, "attrs", {}) or {}
        if isinstance(attrs, dict):
            f3 = attrs.get("df_3m")
    if f3 is not None and len(f3) >= 2:
        try:
            c3 = f3[f3["is_closed"] != False] if "is_closed" in f3.columns else f3  # noqa: E712
            if len(c3) >= 1:
                e3_s = (
                    c3["ema3"].astype(float)
                    if "ema3" in c3.columns
                    else c3["close"].astype(float).ewm(span=3, adjust=False).mean()
                )
                v3 = float(e3_s.iloc[-1])
                if math.isfinite(v3) and v3 > 0:
                    ema3_3m = v3
        except (KeyError, TypeError, ValueError, IndexError):
            pass

    long_reset = (
        c1 > mid_1m
        and (ema3_3m is None or c1 > ema3_3m)
        and mid_1m > mid_1m_prev
        and c1 > o1
    )
    short_reset = (
        c1 < mid_1m
        and (ema3_3m is None or c1 < ema3_3m)
        and mid_1m < mid_1m_prev
        and c1 < o1
    )

    if side_u == "LONG":
        unlocked = long_reset
    elif side_u == "SHORT":
        unlocked = short_reset
    else:
        unlocked = long_reset or short_reset

    if not unlocked:
        return False, "LAST_EXIT_SL_LOCK_WAIT_STRUCTURE_RESET"

    # 結構重置完成：立即清除 LAST_EXIT_SL_LOCK 並持久化
    state_machine.last_exit_reason = ""
    if persist and hasattr(state_machine, "save"):
        try:
            state_machine.save()
        except Exception:
            pass
    return True, "SL_LOCK_UNLOCKED_STRUCTURE_RESET"
