"""Early Base Breakout (低點起漲 / 高點起跌) 專屬進場審查模組。

在 KC 中軌處於 FLAT 震盪狀態時，只允許短期均線與已收盤 K 線確認脫離底部/頂部的早期趨勢突破進場，
提供對 KC FLAT 的精準豁免，堅決杜絕無方向橫盤與追高追低。
"""

from __future__ import annotations

import logging
import math
from typing import Any, Mapping

import pandas as pd

from core.services.candle_data import closed_entry_candles
from core.gates.master_gate_funnel import is_kc_middle_flat

logger = logging.getLogger(__name__)

EARLY_BASE_LONG = "EARLY_BASE_LONG"
EARLY_BASE_SHORT = "EARLY_BASE_SHORT"


def evaluate_early_base_breakout(
    frame: Any,
    side: str,
    *,
    quote: float | None = None,
    macro_trend: str | None = None,
) -> dict[str, Any]:
    """評估單一方向的 Early Base Breakout 入口條件。

    所有條件必須全部滿足才授權放行：
    1. KC 中軌為 FLAT（非方向性趨勢）
    2. 只使用已收盤 K 線
    3. 當根為實體同向 K 棒且實體 >= 0.20 * ATR (ATR 必須有效且 > 0)
    4. MA5 率先轉向發散且與 MA15 距離正在擴大
    5. 價格有效穿越 KC 中軌 >= 0.05 * ATR
    6. 距目標外軌空間 >= 45% 通道寬度 (起步區放行，嚴禁貼軌追單)
    7. 當前實體大於前 5 根已收盤 K 棒平均實體 (排除死魚糾纏)
    8. 宏觀趨勢不得逆向
    """
    side_upper = str(side or "").upper()
    if side_upper not in ("LONG", "SHORT"):
        return {
            "authorized": False,
            "trigger": None,
            "reason": "VETO_INVALID_ENTRY_SIDE",
            "details": {},
        }

    trigger_name = EARLY_BASE_LONG if side_upper == "LONG" else EARLY_BASE_SHORT

    if not isinstance(frame, pd.DataFrame) or frame.empty:
        return {
            "authorized": False,
            "trigger": trigger_name,
            "reason": "WAIT_FRAME_EMPTY_OR_INVALID",
            "details": {},
        }

    closed = closed_entry_candles(frame)
    if len(closed) < 6:
        return {
            "authorized": False,
            "trigger": trigger_name,
            "reason": "WAIT_INSUFFICIENT_CLOSED_BARS",
            "details": {"closed_bars_count": len(closed)},
        }

    curr = closed.iloc[-1]
    prev = closed.iloc[-2]

    try:
        c_open = float(curr["open"])
        c_high = float(curr["high"])
        c_low = float(curr["low"])
        c_close = float(curr["close"])
        c_atr = float(curr["atr"])
        c_ma5 = float(curr["ma5"])
        p_ma5 = float(prev["ma5"])
        c_ma15 = float(curr["ma15"])
        p_ma15 = float(prev["ma15"])
        c_kc_mid = float(curr["kc_middle"])
        p_kc_mid = float(prev["kc_middle"])
        c_kc_upper = float(curr["kc_upper"])
        c_kc_lower = float(curr["kc_lower"])
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        return {
            "authorized": False,
            "trigger": trigger_name,
            "reason": "VETO_INVALID_INDICATOR_DATA",
            "details": {"error": str(exc)},
        }

    values_to_check = (
        c_open, c_high, c_low, c_close, c_atr,
        c_ma5, p_ma5, c_ma15, p_ma15,
        c_kc_mid, p_kc_mid, c_kc_upper, c_kc_lower,
    )
    if not all(math.isfinite(v) and v > 0 for v in values_to_check):
        return {
            "authorized": False,
            "trigger": trigger_name,
            "reason": "VETO_INDICATORS_NOT_FINITE_OR_POSITIVE",
            "details": {},
        }

    # 通道基本有效性驗證
    if not (c_kc_upper > c_kc_mid > c_kc_lower):
        return {
            "authorized": False,
            "trigger": trigger_name,
            "reason": "VETO_INVALID_KC_CHANNEL_STRUCTURE",
            "details": {
                "kc_upper": c_kc_upper,
                "kc_middle": c_kc_mid,
                "kc_lower": c_kc_lower,
            },
        }

    channel_width = c_kc_upper - c_kc_lower
    if channel_width <= 0:
        return {
            "authorized": False,
            "trigger": trigger_name,
            "reason": "VETO_INVALID_KC_CHANNEL_WIDTH",
            "details": {"channel_width": channel_width},
        }

    # 宏觀趨勢判定
    detected_macro = (
        str(macro_trend).upper()
        if macro_trend is not None
        else str(frame.attrs.get("macro_trend") or curr.get("macro_trend") or "").upper()
    )
    if side_upper == "LONG" and detected_macro == "BEARISH":
        return {
            "authorized": False,
            "trigger": trigger_name,
            "reason": "BLOCKED_LONG_MACRO_TREND_CONFLICT",
            "details": {"macro_trend": detected_macro},
        }
    if side_upper == "SHORT" and detected_macro == "BULLISH":
        return {
            "authorized": False,
            "trigger": trigger_name,
            "reason": "BLOCKED_SHORT_MACRO_TREND_CONFLICT",
            "details": {"macro_trend": detected_macro},
        }

    # 條件 1：KC 中軌狀態 (必須為 FLAT，且非相反明確大趨勢)
    kc_flat = is_kc_middle_flat(c_kc_mid, p_kc_mid, c_atr)
    if not kc_flat:
        if side_upper == "LONG":
            if c_kc_mid < p_kc_mid:
                return {
                    "authorized": False,
                    "trigger": trigger_name,
                    "reason": "VETO_LONG_ON_DOWNTREND",
                    "details": {"kc_mid": c_kc_mid, "p_kc_mid": p_kc_mid},
                }
            return {
                "authorized": False,
                "trigger": trigger_name,
                "reason": "NORMAL_UPTREND_USE_STANDARD_ENTRY",
                "details": {"kc_mid": c_kc_mid, "p_kc_mid": p_kc_mid},
            }
        else:
            if c_kc_mid > p_kc_mid:
                return {
                    "authorized": False,
                    "trigger": trigger_name,
                    "reason": "VETO_SHORT_ON_UPTREND",
                    "details": {"kc_mid": c_kc_mid, "p_kc_mid": p_kc_mid},
                }
            return {
                "authorized": False,
                "trigger": trigger_name,
                "reason": "NORMAL_DOWNTREND_USE_STANDARD_ENTRY",
                "details": {"kc_mid": c_kc_mid, "p_kc_mid": p_kc_mid},
            }

    # 條件 3：實體同向 K 棒且實體 >= 0.20 * ATR
    if side_upper == "LONG":
        if c_close <= c_open:
            return {
                "authorized": False,
                "trigger": trigger_name,
                "reason": "VETO_LONG_NOT_BULLISH_CANDLE",
                "details": {"close": c_close, "open": c_open},
            }
        body_size = c_close - c_open
        if body_size < 0.20 * c_atr:
            return {
                "authorized": False,
                "trigger": trigger_name,
                "reason": "VETO_LONG_CANDLE_BODY_INSUFFICIENT",
                "details": {"body": body_size, "min_body": 0.20 * c_atr},
            }
    else:
        if c_close >= c_open:
            return {
                "authorized": False,
                "trigger": trigger_name,
                "reason": "VETO_SHORT_NOT_BEARISH_CANDLE",
                "details": {"close": c_close, "open": c_open},
            }
        body_size = c_open - c_close
        if body_size < 0.20 * c_atr:
            return {
                "authorized": False,
                "trigger": trigger_name,
                "reason": "VETO_SHORT_CANDLE_BODY_INSUFFICIENT",
                "details": {"body": body_size, "min_body": 0.20 * c_atr},
            }

    # 條件 4：MA5 率先轉向發散且與 MA15 距離正在擴大
    if side_upper == "LONG":
        if c_ma5 <= c_ma15:
            return {
                "authorized": False,
                "trigger": trigger_name,
                "reason": "VETO_LONG_MA5_NOT_ABOVE_MA15",
                "details": {"ma5": c_ma5, "ma15": c_ma15},
            }
        if c_ma5 <= p_ma5:
            return {
                "authorized": False,
                "trigger": trigger_name,
                "reason": "VETO_LONG_MA5_SLOPE_NOT_UP",
                "details": {"ma5_curr": c_ma5, "ma5_prev": p_ma5},
            }
        curr_spread = c_ma5 - c_ma15
        prev_spread = p_ma5 - p_ma15
        if curr_spread <= prev_spread:
            return {
                "authorized": False,
                "trigger": trigger_name,
                "reason": "VETO_LONG_MA5_MA15_SPREAD_NOT_EXPANDING",
                "details": {"curr_spread": curr_spread, "prev_spread": prev_spread},
            }
    else:
        if c_ma5 >= c_ma15:
            return {
                "authorized": False,
                "trigger": trigger_name,
                "reason": "VETO_SHORT_MA5_NOT_BELOW_MA15",
                "details": {"ma5": c_ma5, "ma15": c_ma15},
            }
        if c_ma5 >= p_ma5:
            return {
                "authorized": False,
                "trigger": trigger_name,
                "reason": "VETO_SHORT_MA5_SLOPE_NOT_DOWN",
                "details": {"ma5_curr": c_ma5, "ma5_prev": p_ma5},
            }
        curr_spread = c_ma15 - c_ma5
        prev_spread = p_ma15 - p_ma5
        if curr_spread <= prev_spread:
            return {
                "authorized": False,
                "trigger": trigger_name,
                "reason": "VETO_SHORT_MA5_MA15_SPREAD_NOT_EXPANDING",
                "details": {"curr_spread": curr_spread, "prev_spread": prev_spread},
            }

    # 條件 5：價格有效站上 / 跌破 KC 中軌 >= 0.05 * ATR
    if side_upper == "LONG":
        if c_close <= c_kc_mid:
            return {
                "authorized": False,
                "trigger": trigger_name,
                "reason": "VETO_LONG_CLOSE_NOT_ABOVE_KC_MIDDLE",
                "details": {"close": c_close, "kc_middle": c_kc_mid},
            }
        mid_distance = c_close - c_kc_mid
        if mid_distance < 0.05 * c_atr:
            return {
                "authorized": False,
                "trigger": trigger_name,
                "reason": "VETO_LONG_CLOSE_NOT_ABOVE_KC_MIDDLE_005_ATR",
                "details": {"mid_distance": mid_distance, "min_distance": 0.05 * c_atr},
            }
    else:
        if c_close >= c_kc_mid:
            return {
                "authorized": False,
                "trigger": trigger_name,
                "reason": "VETO_SHORT_CLOSE_NOT_BELOW_KC_MIDDLE",
                "details": {"close": c_close, "kc_middle": c_kc_mid},
            }
        mid_distance = c_kc_mid - c_close
        if mid_distance < 0.05 * c_atr:
            return {
                "authorized": False,
                "trigger": trigger_name,
                "reason": "VETO_SHORT_CLOSE_NOT_BELOW_KC_MIDDLE_005_ATR",
                "details": {"mid_distance": mid_distance, "min_distance": 0.05 * c_atr},
            }

    # 條件 6：低點起漲 / 高點起跌空間過濾 (硬性限制 >= 45% 通道寬度)
    if side_upper == "LONG":
        remaining_room = c_kc_upper - c_close
        min_room = 0.45 * channel_width
        if remaining_room < min_room:
            return {
                "authorized": False,
                "trigger": trigger_name,
                "reason": "BLOCKED_LONG_INSUFFICIENT_ROOM_TO_KC_UPPER",
                "details": {
                    "remaining_room": remaining_room,
                    "min_room": min_room,
                    "channel_width": channel_width,
                    "room_pct": remaining_room / channel_width,
                },
            }
    else:
        remaining_room = c_close - c_kc_lower
        min_room = 0.45 * channel_width
        if remaining_room < min_room:
            return {
                "authorized": False,
                "trigger": trigger_name,
                "reason": "BLOCKED_SHORT_INSUFFICIENT_ROOM_TO_KC_LOWER",
                "details": {
                    "remaining_room": remaining_room,
                    "min_room": min_room,
                    "channel_width": channel_width,
                    "room_pct": remaining_room / channel_width,
                },
            }

    # 條件 7：排除極窄通道死魚行情 (當前實體大於前 5 根已收盤 K 棒平均實體)
    prior_5 = closed.iloc[-6:-1]
    prior_bodies = [
        abs(float(row["close"]) - float(row["open"]))
        for _, row in prior_5.iterrows()
    ]
    avg_prior_body = sum(prior_bodies) / len(prior_bodies) if prior_bodies else 0.0
    if body_size <= avg_prior_body:
        return {
            "authorized": False,
            "trigger": trigger_name,
            "reason": "VETO_CANDLE_BODY_NOT_LARGER_THAN_PREV_5_AVG",
            "details": {
                "body_size": body_size,
                "avg_prior_body": avg_prior_body,
                "prior_bodies": prior_bodies,
            },
        }

    # 若傳入即時報價 quote，進行基本安全一致性比對（不允許報價嚴重脫節）
    if quote is not None:
        try:
            live_price = float(quote)
            if math.isfinite(live_price) and live_price > 0:
                if abs(live_price - c_close) > 1.5 * c_atr:
                    return {
                        "authorized": False,
                        "trigger": trigger_name,
                        "reason": "VETO_QUOTE_DEVIATION_TOO_LARGE",
                        "details": {"quote": live_price, "close": c_close, "atr": c_atr},
                    }
        except (TypeError, ValueError, OverflowError):
            pass

    # 全部條件通過
    room_pct = (c_kc_upper - c_close) / channel_width if side_upper == "LONG" else (c_close - c_kc_lower) / channel_width
    details = {
        "side": side_upper,
        "trigger": trigger_name,
        "close": c_close,
        "open": c_open,
        "body_size": body_size,
        "avg_prior_body": avg_prior_body,
        "atr": c_atr,
        "ma5_curr": c_ma5,
        "ma5_prev": p_ma5,
        "ma15_curr": c_ma15,
        "ma15_prev": p_ma15,
        "kc_middle": c_kc_mid,
        "kc_upper": c_kc_upper,
        "kc_lower": c_kc_lower,
        "channel_width": channel_width,
        "room_pct": room_pct,
        "macro_trend": detected_macro,
    }
    return {
        "authorized": True,
        "trigger": trigger_name,
        "reason": f"AUTHORIZED_{trigger_name}",
        "details": details,
    }
