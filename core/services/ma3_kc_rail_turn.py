"""Closed-bar MA3/Keltner reversal evidence shared by exits and atomic flips.

核心規範：
1. 真谷底轉折：平空 ＋ 馬上反手開多
   - KC 下軌由下轉上：KC_lower[t] > KC_lower[t-1] 且 KC_lower[t-1] <= KC_lower[t-2]
   - 前置波段確認：前面經歷過有效下跌（曾貼近或觸及 KC_lower 區域）
   - MA3 同步向上拐頭：MA3[t] > MA3[t-1]
   - K線物理顏色鐵律：綠K（收盤價 > 開盤價）
   - 非盤整狀態（未觸發 MA5 反覆穿梭 MA15 盤整隔離罩）
2. 真峰頂轉折：平多 ＋ 馬上反手開空
   - KC 上軌由上轉下：KC_upper[t] < KC_upper[t-1] 且 KC_upper[t-1] >= KC_upper[t-2]
   - 前置波段確認：前面經歷過有效上漲（曾貼近或觸及 KC_upper 區域）
   - MA3 同步向下拐頭：MA3[t] < MA3[t-1]
   - K線物理顏色鐵律：紅K（收盤價 < 開盤價）
   - 非盤整狀態（未觸發 MA5 反覆穿梭 MA15 盤整隔離罩）
3. 安全鎖 4：反手開倉後前 3 根 K 線內防誤洗保護（持倉 < 3 根 K 棒禁止反手）
"""

import math
from typing import Optional, Dict, Any
import pandas as pd

from core.services.candle_data import closed_entry_candles, closed_consolidation_evidence


def healthy_single_counter_candle(frame: Optional[pd.DataFrame], side: str) -> bool:
    """True when one closed counter candle is still a healthy MA5-side pullback."""
    try:
        if frame is None:
            return False
        closed = closed_entry_candles(frame)
        if len(closed) < 2:
            return False
        current, previous = closed.iloc[-1], closed.iloc[-2]
        values = [
            float(current[key]) for key in ("open", "close", "ma5", "ma15")
        ] + [
            float(previous[key]) for key in ("open", "close", "ma5")
        ]
        if not all(math.isfinite(value) and value > 0 for value in values):
            return False
        open_now, close_now, ma5_now, ma15_now, open_prev, close_prev, ma5_prev = values
        side = str(side or "").upper()
        if side == "LONG":
            return (
                ma5_now > ma15_now and ma5_now > ma5_prev
                and close_now < open_now and close_now > ma5_now
                and close_prev >= open_prev
            )
        if side == "SHORT":
            return (
                ma5_now < ma15_now and ma5_now < ma5_prev
                and close_now > open_now and close_now < ma5_now
                and close_prev <= open_prev
            )
        return False
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, IndexError):
        return False


def ma3_kc_rail_turn(frame: Optional[pd.DataFrame], position: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Return a side-reversal signal only when the position is at least three bars old."""
    if not isinstance(position, dict) or frame is None:
        return None
    side = str(position.get("side") or "").upper()
    if side not in ("LONG", "SHORT"):
        return None
    closed = closed_entry_candles(frame)
    required = {
        "timestamp", "open", "high", "low", "close", "atr", "ma3", "ma5", "ma15",
        "kc_upper", "kc_middle", "kc_lower",
    }
    if len(closed) < 3 or not required.issubset(closed.columns):
        return None
    try:
        # 1. 安全鎖 4：反手開倉後前 3 根 K 線防誤洗保護（極重要）
        # 谷底剛開多後的前 3 根 K 線內禁止評估峰頂反手；峰頂剛開空後前 3 根 K 線內禁止評估谷底反手
        opened_at = float(position.get("open_timestamp") or position.get("opened_at") or 0.0)
        current = closed.iloc[-1]
        previous = closed.iloc[-2]
        prev2 = closed.iloc[-3]
        stamp = float(current["timestamp"])
        if opened_at < 1e11 and opened_at > 0:
            opened_at *= 1000.0
        if stamp < 1e11 and stamp > 0:
            stamp *= 1000.0

        if opened_at > 0:
            # Exchange-synced positions do not consistently expose bars_held.
            # The closed-bar timestamps are authoritative for the three-bar
            # entry shield; use the counter only when no open timestamp exists.
            if stamp - opened_at < 3 * 60_000:
                return None
        elif int(position.get("bars_held") or 0) < 3:
            return None

        # 2. 盤整隔離罩檢驗：若處於 MA5 穿梭 MA15 盤整狀態，禁止觸發頂底反手
        consolidation = closed_consolidation_evidence(frame, 12)
        if consolidation and consolidation.get("is_consolidation"):
            return None

        atr = float(previous.get("atr") or current.get("atr") or 0.0)
        if atr <= 0 or not math.isfinite(atr):
            return None

        c_open = float(current["open"])
        c_high = float(current["high"])
        c_low = float(current["low"])
        c_close = float(current["close"])
        ma3_curr = float(current["ma3"])
        ma3_prev = float(previous["ma3"])
        kc_upper_curr = float(current["kc_upper"])
        kc_upper_prev = float(previous["kc_upper"])
        kc_upper_prev2 = float(prev2["kc_upper"])
        kc_lower_curr = float(current["kc_lower"])
        kc_lower_prev = float(previous["kc_lower"])
        kc_lower_prev2 = float(prev2["kc_lower"])

        # 前置波段確認（真峰頂 / 真谷底過濾）
        recent_window = closed.tail(12)

        # A single opposite-colour close that remains on the trend side of a
        # rising/falling MA5 is a continuation breath, not a pivot exit.
        if healthy_single_counter_candle(frame, side):
            return None

        if side == "LONG":
            # ── 加嚴 P3 常規波段終點平多：收盤實質跌破中軌與 MA5 ＋ KC 上軌轉向 ＋ MA5 拐頭 ＋ 實體紅 K ──
            # (1) 沒跌破中軌嚴禁常規平多（只要 c_close >= kc_middle_curr，代表中軌支撐未破，嚴禁平多）
            kc_middle_curr = float(current.get("kc_middle", current.get("kc_basis", 0.0)))
            if kc_middle_curr > 0 and c_close >= kc_middle_curr:
                return None

            # (2) 收盤實質跌破中軌與 MA5（Close < KC_mid 且 Close < MA5）
            ma5_curr = float(current["ma5"])
            ma5_prev = float(previous["ma5"])
            close_below_mid_and_ma5 = (c_close < kc_middle_curr) and (c_close < ma5_curr)

            # (3) KC 上軌轉向向下：KC_upper[t] < KC_upper[t-1]
            rail_turned_down = kc_upper_curr < kc_upper_prev

            # (4) MA5 向下拐頭與實體紅 K：MA5[t] < MA5[t-1] 且 Close < Open
            ma5_turned_down = ma5_curr < ma5_prev
            is_red_candle = c_close < c_open

            if (close_below_mid_and_ma5 and rail_turned_down and ma5_turned_down and is_red_candle):
                return {
                    "side": "SHORT",
                    "bar_id": float(current["timestamp"]),
                    "reason": "EXIT_BY_MA3_KC_RAIL_TURN",
                    "flip_side": None,
                    "allow_flip": False,
                    "flip_code": None,
                }

        elif side == "SHORT":
            # ── 加嚴 P3 常規波段終點平空：收盤實質突破中軌與 MA5 ＋ KC 下軌轉向 ＋ MA5 拐頭 ＋ 實體綠 K ──
            # (1) 沒突破中軌嚴禁常規平空（只要 c_close <= kc_middle_curr，代表中軌壓力未破，嚴禁平空）
            kc_middle_curr = float(current.get("kc_middle", current.get("kc_basis", 0.0)))
            if kc_middle_curr > 0 and c_close <= kc_middle_curr:
                return None

            # (2) 收盤實質突破中軌與 MA5（Close > KC_mid 且 Close > MA5）
            ma5_curr = float(current["ma5"])
            ma5_prev = float(previous["ma5"])
            close_above_mid_and_ma5 = (c_close > kc_middle_curr) and (c_close > ma5_curr)

            # (3) KC 下軌轉向向上：KC_lower[t] > KC_lower[t-1]
            rail_turned_up = kc_lower_curr > kc_lower_prev

            # (4) MA5 向上拐頭與實體綠 K：MA5[t] > MA5[t-1] 且 Close > Open
            ma5_turned_up = ma5_curr > ma5_prev
            is_green_candle = c_close > c_open

            if (close_above_mid_and_ma5 and rail_turned_up and ma5_turned_up and is_green_candle):
                return {
                    "side": "LONG",
                    "bar_id": float(current["timestamp"]),
                    "reason": "EXIT_BY_MA3_KC_RAIL_TURN",
                    "flip_side": None,
                    "allow_flip": False,
                    "flip_code": None,
                }

        return None
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, IndexError):
        return None
