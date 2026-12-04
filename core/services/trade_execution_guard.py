"""Thread-safe execution guard preventing duplicate orders, instant closes, and same-side whipsaw re-entries."""

from __future__ import annotations

import threading
import time
from typing import Any, Optional


class TradeExecutionGuard:
    """Enforces open/close cooldowns and anti-instant-close protection."""

    def __init__(self, cooldown_seconds: float = 90.0):
        self._lock = threading.Lock()
        self.last_open_ts: float = 0.0
        self.last_close_ts: float = 0.0
        self.last_closed_side: Optional[str] = None  # "LONG" or "SHORT"
        self.cooldown_seconds: float = float(cooldown_seconds)  # 強制平倉後冷卻 90 秒

    def can_open(
        self,
        side: str,
        current_pos_amt: float,
        allow_opposite_waterfall_reversal: bool = False,
        allow_opposite_confirmed_reversal: bool = False,
    ) -> tuple[bool, str]:
        """開倉前嚴格檢查：已有持倉、剛開倉、或平倉冷卻期內，一律阻擋"""
        now = time.time()
        norm_side = str(side or "").upper()
        with self._lock:
            if abs(float(current_pos_amt or 0.0)) > 0:
                return False, f"已有持倉 ({current_pos_amt})，禁止重複開倉"
            if self.last_open_ts > 0 and (now - self.last_open_ts < 15.0):
                return False, "距離上次開倉不足 15 秒，防重複下單鎖定中"
            # 依使用者規則1：平倉後冷卻期內禁止任何新開倉（單根極端大瀑布/暴漲平倉進入下一根 K 棒後允許反向解除冷卻）
            opposite_waterfall_bypass = (
                allow_opposite_waterfall_reversal
                and norm_side in ("LONG", "SHORT")
                and self.last_closed_side in ("LONG", "SHORT")
                and norm_side != self.last_closed_side
            )
            opposite_confirmed_reversal_bypass = (
                allow_opposite_confirmed_reversal
                and norm_side in ("LONG", "SHORT")
                and self.last_closed_side in ("LONG", "SHORT")
                and norm_side != self.last_closed_side
            )
            if (
                not (opposite_waterfall_bypass or opposite_confirmed_reversal_bypass)
                and self.last_close_ts > 0
                and (now - self.last_close_ts < self.cooldown_seconds)
            ):
                remain = int(self.cooldown_seconds - (now - self.last_close_ts))
                return False, f"COOLDOWN_LOCK: 距離上次平倉未滿 {int(self.cooldown_seconds)} 秒，禁止開倉 (剩餘 {remain} 秒)"
            return True, "OK"

    def can_close(self, current_pos_amt: float, is_emergency: bool = False) -> tuple[bool, str]:
        """平倉前嚴格檢查：剛開倉 30 秒內禁止普通風控秒平（緊急暴跌除外）"""
        now = time.time()
        with self._lock:
            if abs(float(current_pos_amt or 0.0)) == 0:
                return False, "目前無持倉，無需平倉"
            if not is_emergency and self.last_open_ts > 0 and (now - self.last_open_ts < 30.0):
                return False, "剛開倉未滿 30 秒，啟動防秒平保護鎖"
            return True, "OK"

    def record_open(self, timestamp: Optional[float] = None) -> None:
        """Record an open-position fill timestamp."""
        ts = time.time() if timestamp is None else float(timestamp)
        with self._lock:
            self.last_open_ts = ts

    def record_close(self, side: str, timestamp: Optional[float] = None) -> None:
        """Record a full-close fill side and timestamp."""
        ts = time.time() if timestamp is None else float(timestamp)
        norm_side = str(side or "").upper()
        with self._lock:
            self.last_close_ts = ts
            if norm_side in ("LONG", "SHORT"):
                self.last_closed_side = norm_side

    def reset(self) -> None:
        """Reset guard timestamps and last closed side."""
        with self._lock:
            self.last_open_ts = 0.0
            self.last_close_ts = 0.0
            self.last_closed_side = None


# 全域實例（在主循環中共用同一個 guard）
exec_guard = TradeExecutionGuard(cooldown_seconds=120)


def get_symbol_exec_guard(
    engine: Any,
    symbol: str,
    cooldown_seconds: float = 120.0,
) -> TradeExecutionGuard:
    """Return a per-symbol TradeExecutionGuard stored on engine."""
    if engine is None:
        return exec_guard
    guards = getattr(engine, "_step4_exec_guards", None)
    if guards is None or not isinstance(guards, dict):
        guards = {}
        engine._step4_exec_guards = guards
    if symbol not in guards:
        guards[symbol] = TradeExecutionGuard(cooldown_seconds=cooldown_seconds)
    return guards[symbol]
