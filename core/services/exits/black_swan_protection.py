"""Black Swan physical circuit-breaker layer (highest priority, overrides all VETO locks)."""

from __future__ import annotations

import math
import time
from typing import Any, Dict, Optional, Tuple

import pandas as pd

BLACK_SWAN_COOLDOWN_SECONDS = 300
BLACK_SWAN_SINGLE_MOVE_MIN_PCT = 0.012  # 1.2% single-candle adverse move
BLACK_SWAN_ROE_HARD_STOP = -0.10        # -10% ROE (e.g. -2.0% at 5x leverage)
BLACK_SWAN_ATR_MULTIPLIER = 3.0
BLACK_SWAN_MIN_ATR_PCT = 0.004          # 0.4% floor so 3.0 * 0.4% = 1.2% prevents 2-tick noise


def check_black_swan_protection(
    position_side: str,
    entry_price: float,
    current_price: float,
    df: pd.DataFrame,
    leverage: int = 5,
    single_candle_only: bool = False,
) -> Dict[str, Any]:
    """Evaluate black-swan circuit-breaker conditions (overrides all VETO hold locks).

    Returns:
        {"triggered": bool, "action": str, "cooldown_sec": int, "reason": str}
    """
    side = str(position_side or "").upper()
    if side not in ("LONG", "SHORT") or entry_price <= 0 or current_price <= 0:
        return {"triggered": False, "action": "NONE", "cooldown_sec": 0, "reason": ""}

    if not isinstance(df, pd.DataFrame) or df.empty:
        return {"triggered": False, "action": "NONE", "cooldown_sec": 0, "reason": ""}
    if single_candle_only:
        if "is_closed" not in df.columns:
            return {"triggered": False, "action": "NONE", "cooldown_sec": 0, "reason": ""}
        try:
            if bool(df["is_closed"].iloc[-1]):
                return {"triggered": False, "action": "NONE", "cooldown_sec": 0, "reason": ""}
        except (TypeError, ValueError, IndexError):
            return {"triggered": False, "action": "NONE", "cooldown_sec": 0, "reason": ""}

    try:
        candle_open = float(df["open"].iloc[-1])
        atr_raw = float(df["atr"].iloc[-1]) if "atr" in df.columns else 0.0
        kc_lower = float(df["kc_lower"].iloc[-1]) if "kc_lower" in df.columns else 0.0
        kc_upper = float(df["kc_upper"].iloc[-1]) if "kc_upper" in df.columns else 0.0
    except (KeyError, TypeError, ValueError, IndexError):
        return {"triggered": False, "action": "NONE", "cooldown_sec": 0, "reason": ""}

    if not all(math.isfinite(v) and v > 0 for v in (candle_open, current_price, entry_price)):
        return {"triggered": False, "action": "NONE", "cooldown_sec": 0, "reason": ""}

    lev = max(1.0, float(leverage or 5))
    effective_atr = max(atr_raw if math.isfinite(atr_raw) and atr_raw > 0 else 0.0, candle_open * BLACK_SWAN_MIN_ATR_PCT)

    if side == "LONG":
        price_change_pct = (current_price - entry_price) / entry_price
        roe_pct = price_change_pct * lev
        single_drop = candle_open - current_price
        single_drop_pct = single_drop / candle_open

        if single_drop > BLACK_SWAN_ATR_MULTIPLIER * effective_atr or single_drop_pct >= BLACK_SWAN_SINGLE_MOVE_MIN_PCT:
            return {
                "triggered": True,
                "action": "FORCE_CLOSE_LONG",
                "cooldown_sec": BLACK_SWAN_COOLDOWN_SECONDS,
                "trigger_type": "EXTREME_SINGLE_CANDLE",
                "reason": f"黑天鵝熔斷：單根K線暴跌超過 3x ATR 或 {BLACK_SWAN_SINGLE_MOVE_MIN_PCT:.1%} ({single_drop_pct:.2%})",
            }
        if single_candle_only:
            return {"triggered": False, "action": "NONE", "cooldown_sec": 0, "reason": ""}
        if roe_pct <= BLACK_SWAN_ROE_HARD_STOP:
            return {
                "triggered": True,
                "action": "FORCE_CLOSE_LONG",
                "cooldown_sec": BLACK_SWAN_COOLDOWN_SECONDS,
                "trigger_type": "POSITION_ROE",
                "reason": f"黑天鵝熔斷：多單浮虧達 {roe_pct:.1%}",
            }
        if len(df) >= 3 and "kc_lower" in df.columns and "close" in df.columns:
            try:
                c2, c3 = float(df["close"].iloc[-2]), float(df["close"].iloc[-3])
                l2, l3 = float(df["kc_lower"].iloc[-2]), float(df["kc_lower"].iloc[-3])
                if (
                    all(math.isfinite(v) and v > 0 for v in (c2, c3, l2, l3, kc_lower))
                    and c2 < l2 and c3 < l3 and current_price < kc_lower
                ):
                    return {
                        "triggered": True,
                        "action": "FORCE_CLOSE_LONG",
                        "cooldown_sec": BLACK_SWAN_COOLDOWN_SECONDS,
                        "trigger_type": "CONSECUTIVE_KC_BREACH",
                        "reason": "黑天鵝熔斷：連續 3 根跌破 KC 下軌",
                    }
            except (TypeError, ValueError, IndexError):
                pass

    elif side == "SHORT":
        price_change_pct = (entry_price - current_price) / entry_price
        roe_pct = price_change_pct * lev
        single_surge = current_price - candle_open
        single_surge_pct = single_surge / candle_open

        if single_surge > BLACK_SWAN_ATR_MULTIPLIER * effective_atr or single_surge_pct >= BLACK_SWAN_SINGLE_MOVE_MIN_PCT:
            return {
                "triggered": True,
                "action": "FORCE_CLOSE_SHORT",
                "cooldown_sec": BLACK_SWAN_COOLDOWN_SECONDS,
                "trigger_type": "EXTREME_SINGLE_CANDLE",
                "reason": f"黑天鵝熔斷：單根K線暴漲超過 3x ATR 或 {BLACK_SWAN_SINGLE_MOVE_MIN_PCT:.1%} ({single_surge_pct:.2%})",
            }
        if single_candle_only:
            return {"triggered": False, "action": "NONE", "cooldown_sec": 0, "reason": ""}
        if roe_pct <= BLACK_SWAN_ROE_HARD_STOP:
            return {
                "triggered": True,
                "action": "FORCE_CLOSE_SHORT",
                "cooldown_sec": BLACK_SWAN_COOLDOWN_SECONDS,
                "trigger_type": "POSITION_ROE",
                "reason": f"黑天鵝熔斷：空單浮虧達 {roe_pct:.1%}",
            }
        if len(df) >= 3 and "kc_upper" in df.columns and "close" in df.columns:
            try:
                c2, c3 = float(df["close"].iloc[-2]), float(df["close"].iloc[-3])
                u2, u3 = float(df["kc_upper"].iloc[-2]), float(df["kc_upper"].iloc[-3])
                if (
                    all(math.isfinite(v) and v > 0 for v in (c2, c3, u2, u3, kc_upper))
                    and c2 > u2 and c3 > u3 and current_price > kc_upper
                ):
                    return {
                        "triggered": True,
                        "action": "FORCE_CLOSE_SHORT",
                        "cooldown_sec": BLACK_SWAN_COOLDOWN_SECONDS,
                        "trigger_type": "CONSECUTIVE_KC_BREACH",
                        "reason": "黑天鵝熔斷：連續 3 根突破 KC 上軌",
                    }
            except (TypeError, ValueError, IndexError):
                pass

    return {"triggered": False, "action": "NONE", "cooldown_sec": 0, "reason": ""}


def activate_black_swan_cooldown(
    state_machine: Any,
    account: Any = None,
    symbol: str = "",
    cooldown_sec: int = BLACK_SWAN_COOLDOWN_SECONDS,
    now_ts: Optional[float] = None,
) -> float:
    """Activate a time-based entry freeze after a black-swan circuit breaker."""
    now = time.time() if now_ts is None else float(now_ts)
    until = now + max(1, int(cooldown_sec))
    if state_machine is not None:
        state_machine.black_swan_cooldown_until = until
    if account is not None and symbol:
        cooldowns = getattr(account, "_black_swan_cooldowns", None)
        if not isinstance(cooldowns, dict):
            cooldowns = {}
            account._black_swan_cooldowns = cooldowns
        cooldowns[symbol] = max(float(cooldowns.get(symbol, 0.0) or 0.0), until)
    return until


def is_black_swan_cooldown_active(
    state_machine: Any,
    account: Any = None,
    symbol: str = "",
    now_ts: Optional[float] = None,
) -> Tuple[bool, float]:
    """Return (is_active, remaining_seconds) for black-swan cooldown freeze."""
    now = time.time() if now_ts is None else float(now_ts)
    until = 0.0
    if state_machine is not None:
        until = max(until, float(getattr(state_machine, "black_swan_cooldown_until", 0.0) or 0.0))
    if account is not None and symbol:
        cooldowns = getattr(account, "_black_swan_cooldowns", None)
        if isinstance(cooldowns, dict):
            until = max(until, float(cooldowns.get(symbol, 0.0) or 0.0))
    remaining = until - now
    if remaining > 0:
        return True, remaining
    return False, 0.0
