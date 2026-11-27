"""
MacroCandleStructureGate
提供 AI 全域視角，透過通道相對位置、乖離率與 K 棒形態，
在開倉前進行強制結構性審查。
"""

import math
from typing import Optional

from core.gates.breakout_continuation_entry_gate import (
    CONFIRMED_2BAR_BREAKOUT,
    CONTINUATION_OUTSIDE_KC,
    INSTANT_BREAKOUT_INSIDE,
    INSTANT_BREAKOUT_OUTSIDE,
    INITIAL_2BAR_BREAKOUT,
    MA_CROSSOVER,
    INSTANT_BURST_BREAKOUT,
    DIP_SNIPER,
    MID_LINE_BREAKDOWN,
    MID_LINE_BREAKOUT,
    BREAK_STRONG,
    BREAK_CONFIRM,
    BREAK_CONFIRM_OPP,
    BREAK_STRONG_ADD,
    PURE_MATH_ENTRY_CONFIRMATIONS,
)
from core.gates.entry_pattern_permitted_gate import EntryPatternPermittedGate
from core.gates.meme_entry_policy import is_exhausted_wick, uses_relaxed_entry_limits

MTF_KC_DIRECTIONAL_ENTRY = "MTF_KC_DIRECTIONAL_ENTRY"
CORE_THREE_LINE_ENTRY = "CORE_THREE_LINE_ENTRY"


class MacroCandleStructureGate:
    CROSSOVER_BREAKOUT_MAX_BIAS_ATR = 2.8
    MEME_CROSSOVER_BREAKOUT_MAX_BIAS_ATR = 3.8

    def __init__(self, max_bias_atr: float = 1.8):
        self.max_bias_atr = max_bias_atr

    def can_open(
        self,
        side: str,
        closed_bar: dict,
        indicators: dict,
        *,
        symbol: Optional[str] = None,
        entry_pattern: Optional[str] = None,
        entry_signal_mode: Optional[str] = None,
        entry_mode: Optional[str] = None,
        structure_confirmation: Optional[str] = None,
        structure_confirmed: bool = False,
        channel_expanding: bool = False,
        ignore_directional_entry_kc_location: bool = False,
        trend_flip_exempt: bool = False,
    ) -> tuple[bool, str]:
        """
        AI 開倉前置審查接口
        :param side: 'LONG' 或 'SHORT'
        :param closed_bar: 最近一根已確認收盤的 K 棒字典 (open, high, low, close, volume)
        :param indicators: 指標字典 (kc_upper, kc_lower, kc_middle, ma15, atr)
        :param ignore_directional_entry_kc_location: Skip only the legacy KC location
            threshold for the validated MTF directional-entry pattern.
        :return: (is_allowed: bool, reason: str)
        """
        supplied_pattern = (
            entry_pattern
            if entry_pattern is not None
            else entry_signal_mode
            if entry_signal_mode is not None
            else entry_mode
        )
        pattern_allowed, pattern_reason = (
            EntryPatternPermittedGate.check_pattern(supplied_pattern)
        )
        if not pattern_allowed:
            return False, pattern_reason
        if (
            entry_pattern is not None
            and entry_signal_mode is not None
            and EntryPatternPermittedGate.normalize(entry_pattern)
            != EntryPatternPermittedGate.normalize(entry_signal_mode)
        ):
            return False, "REJECT_UNAUTHORIZED_ENTRY_PATTERN"
        mode = EntryPatternPermittedGate.normalize(
            supplied_pattern
        )

        if side not in {"LONG", "SHORT"}:
            return False, "UNKNOWN_SIDE"

        required_bar = ("open", "high", "low", "close")
        required_indicators = ("kc_upper", "kc_lower", "kc_middle", "ma15", "atr")
        if any(field not in closed_bar for field in required_bar) or any(
            field not in indicators for field in required_indicators
        ):
            return False, "VETO_INVALID_STRUCTURE_DATA"
        try:
            close = float(closed_bar['close'])
            open_price = float(closed_bar['open'])
            high = float(closed_bar['high'])
            low = float(closed_bar['low'])
            kc_upper = float(indicators['kc_upper'])
            kc_lower = float(indicators['kc_lower'])
            kc_middle = float(indicators['kc_middle'])
            ma15 = float(indicators['ma15'])
            atr = float(indicators['atr'])
        except (TypeError, ValueError, OverflowError):
            return False, "VETO_INVALID_STRUCTURE_DATA"

        # 1. 計算通道相對位置百分比 (0.0 = 下軌, 1.0 = 上軌)
        kc_range = kc_upper - kc_lower
        kc_pos = (close - kc_lower) / kc_range if kc_range > 0 else 0.5

        # 2. 計算對 MA15 的乖離幅度 (以 ATR 為單位)
        bias_atr = abs(close - ma15) / (atr if atr > 0 else 1e-8)

        # 3. K 棒影線與實體計算
        body = abs(close - open_price)
        upper_wick = high - max(open_price, close)
        lower_wick = min(open_price, close) - low
        candle_range = high - low
        values = (
            close, open_price, high, low, kc_upper, kc_lower,
            kc_middle, ma15, atr,
        )
        if (
            not all(math.isfinite(value) for value in values)
            or kc_range <= 0
            or atr <= 0
            or candle_range <= 0
            or high < max(open_price, close, low)
            or low > min(open_price, close, high)
        ):
            return False, "VETO_INVALID_STRUCTURE_DATA"

        confirmation = str(structure_confirmation or "").upper()
        relaxed = uses_relaxed_entry_limits(symbol)
        relaxed_outer = relaxed and mode in {"BREAKOUT", "CONTINUATION"}
        if (
            mode == "CONTINUATION"
            and confirmation == CORE_THREE_LINE_ENTRY
            and structure_confirmed
        ):
            try:
                middle_previous = float(indicators["kc_middle_previous"])
                ma5_current = float(indicators["ma5_current"])
                ma5_previous = float(indicators["ma5_previous"])
                ma15_current = float(indicators["ma15"])
                ma15_previous = float(indicators["ma15_previous"])
                ma3_current = float(indicators["ma3_current"])
            except (KeyError, TypeError, ValueError, OverflowError):
                return False, "VETO_CORE_THREE_LINE_DIRECTION_DATA_INVALID"
            if not all(math.isfinite(value) for value in (
                middle_previous, ma5_current, ma5_previous, ma15_current,
                ma15_previous, ma3_current,
            )):
                return False, "VETO_CORE_THREE_LINE_DIRECTION_DATA_INVALID"
            if side == "LONG":
                aligned = (
                    kc_middle > middle_previous
                    and ma5_current > ma5_previous
                    and ma15_current > ma15_previous
                    and ma3_current > ma5_current
                    and close > kc_middle
                    and close > ma15_current
                    and close > open_price
                )
                wick_exhausted = upper_wick > body and close < high
            else:
                aligned = (
                    kc_middle < middle_previous
                    and ma5_current < ma5_previous
                    and ma15_current < ma15_previous
                    and ma3_current < ma5_current
                    and close < kc_middle
                    and close < ma15_current
                    and close < open_price
                )
                wick_exhausted = lower_wick > body and close > low
            if not aligned and not trend_flip_exempt:
                return False, f"VETO_CORE_THREE_LINE_CONFIRMATION_{side}"
            effective_bias_limit = 2.50 if trend_flip_exempt else self.max_bias_atr
            if bias_atr > effective_bias_limit:
                return False, (
                    f"VETO_CORE_THREE_LINE_MA15_BIAS: Bias {bias_atr:.2f}x ATR "
                    f"exceeds {effective_bias_limit:.2f}x ATR"
                )
            if wick_exhausted:
                return False, f"VETO_CORE_THREE_LINE_{side}_WICK_EXHAUSTION"
            if trend_flip_exempt:
                return True, f"TREND_FLIP_EXEMPT:PASSED_MACRO_{side}_CORE_THREE_LINE_GATE"
            return True, f"PASSED_MACRO_{side}_CORE_THREE_LINE_GATE"

        if (
            mode == "CONTINUATION"
            and confirmation == MTF_KC_DIRECTIONAL_ENTRY
            and structure_confirmed
        ):
            max_bias = (
                max(self.max_bias_atr, self.MEME_CROSSOVER_BREAKOUT_MAX_BIAS_ATR)
                if relaxed
                else self.max_bias_atr
            )
            if bias_atr > max_bias:
                return False, (
                    f"VETO_MTF_MIDLINE_HOLD: Bias {bias_atr:.2f}x ATR exceeds "
                    f"{max_bias:.2f}x ATR"
                )
            if side == "LONG":
                max_long_kc_pos = 1.45 if relaxed else 0.35
                if (
                    not ignore_directional_entry_kc_location
                    and kc_pos > max_long_kc_pos
                ):
                    return False, (
                        f"VETO_MTF_MIDLINE_HOLD_LONG: KC_Pos {kc_pos:.2f} > {max_long_kc_pos:.2f}"
                    )
                wick_exhausted = (
                    is_exhausted_wick(upper_wick, body, candle_range)
                    if relaxed
                    else (upper_wick > body and close < high)
                )
                if wick_exhausted:
                    # 💡 谷底轉多/中軌翻多保護：若收盤站穩 MA15 且 MA15/KC 中軌向上，影線未超過 75% 且小於 0.6 ATR 時豁免衰竭判定
                    cur_ma15 = float(indicators.get("ma15", 0.0) or 0.0)
                    prev_ma15 = float(indicators.get("ma15_previous", indicators.get("prev_ma15", 0.0)) or 0.0)
                    cur_mid = float(indicators.get("kc_middle", 0.0) or 0.0)
                    prev_mid = float(indicators.get("kc_middle_previous", indicators.get("prev_kc_middle", 0.0)) or 0.0)
                    if relaxed and cur_ma15 > 0 and close >= cur_ma15:
                        if (cur_ma15 >= prev_ma15 or cur_mid >= prev_mid) and (
                            upper_wick <= 0.75 * candle_range or (atr > 0 and upper_wick < 0.60 * atr)
                        ):
                            wick_exhausted = False
                if wick_exhausted:
                    return False, (
                        "VETO_MTF_MIDLINE_HOLD_LONG: upper-wick exhaustion"
                    )
            else:
                min_short_kc_pos = -0.45 if relaxed else 0.65
                if (
                    not ignore_directional_entry_kc_location
                    and kc_pos < min_short_kc_pos
                ):
                    return False, (
                        f"VETO_MTF_MIDLINE_HOLD_SHORT: KC_Pos {kc_pos:.2f} < {min_short_kc_pos:.2f}"
                    )
                wick_exhausted = (
                    is_exhausted_wick(lower_wick, body, candle_range)
                    if relaxed
                    else (lower_wick > body and close > low)
                )
                if wick_exhausted:
                    # 💡 頂部轉空/中軌翻空保護：若收盤壓制 MA15 且 MA15/KC 中軌向下，影線未超過 75% 且小於 0.6 ATR 時豁免衰竭判定
                    cur_ma15 = float(indicators.get("ma15", 0.0) or 0.0)
                    prev_ma15 = float(indicators.get("ma15_previous", indicators.get("prev_ma15", 0.0)) or 0.0)
                    cur_mid = float(indicators.get("kc_middle", 0.0) or 0.0)
                    prev_mid = float(indicators.get("kc_middle_previous", indicators.get("prev_kc_middle", 0.0)) or 0.0)
                    if relaxed and cur_ma15 > 0 and close <= cur_ma15:
                        if (cur_ma15 <= prev_ma15 or cur_mid <= prev_mid) and (
                            lower_wick <= 0.75 * candle_range or (atr > 0 and lower_wick < 0.60 * atr)
                        ):
                            wick_exhausted = False
                if wick_exhausted:
                    return False, (
                        "VETO_MTF_MIDLINE_HOLD_SHORT: lower-wick exhaustion"
                    )
            return True, f"PASSED_MACRO_{side}_GATE"

        # ═════════════════════════════════════════════════════════════════
        # 【進場前置過濾守衛 (Entry Pre-Filter)】
        # 僅對通道內/均線交叉/拉回開倉進行通道收斂與生命線方向過濾。
        # 破軌與延續開倉（突破通道外軌）及反轉極值型態不在此限。
        # ═════════════════════════════════════════════════════════════════
        has_kc_slope = ("kc_middle_previous" in indicators or "prev_kc_middle" in indicators)
        has_ma15_slope = ("ma15_previous" in indicators or "prev_ma15" in indicators)
        is_outer_entry = (
            mode in {"BREAKOUT", "CONTINUATION"}
            or confirmation in PURE_MATH_ENTRY_CONFIRMATIONS
            or (side == "LONG" and close > kc_upper)
            or (side == "SHORT" and close < kc_lower)
        )
        if not is_outer_entry and mode != "REVERSAL" and has_kc_slope and has_ma15_slope:
            from core.gates.entry_prefilter_gate import can_execute_entry
            kc_mid_slope = float(indicators.get("kc_middle_current", kc_middle)) - float(indicators.get("kc_middle_previous", indicators.get("prev_kc_middle", kc_middle)))
            ma15_prev = float(indicators.get("ma15_previous", indicators.get("prev_ma15", ma15)))
            ma15_slope = ma15 - ma15_prev
            ma5_val = float(indicators.get("ma5_current", indicators.get("ma5", close)))

            prefilter_allowed, prefilter_reason = can_execute_entry(
                signal_type=side,
                candle=closed_bar,
                kc={"upper": kc_upper, "lower": kc_lower, "mid": kc_middle},
                ma5=ma5_val,
                ma15=ma15,
                kc_mid_slope=kc_mid_slope,
                ma15_slope=ma15_slope,
                avg_atr=atr,
                entry_pattern=mode,
            )
            if not prefilter_allowed:
                return False, f"VETO_ENTRY_PREFILTER: {prefilter_reason}"
        if confirmation in PURE_MATH_ENTRY_CONFIRMATIONS:
            if relaxed_outer and is_exhausted_wick(
                upper_wick if side == "LONG" else lower_wick, body, candle_range,
            ):
                return False, f"VETO_{side}: K 棒末端長影線結構力竭"
            if side not in {"LONG", "SHORT"}:
                return False, "UNKNOWN_SIDE"
            norm_mode = (
                "BREAKOUT"
                if mode in {
                    "BREAKOUT",
                    BREAK_STRONG,
                    BREAK_CONFIRM,
                    BREAK_CONFIRM_OPP,
                    BREAK_STRONG_ADD,
                    "BREAK_SINGLE",
                }
                else mode
            )
            if confirmation == "MEME_PEAK_HUNTER":
                expected_mode = norm_mode
            else:
                expected_mode = (
                    "BREAKOUT"
                    if confirmation in {
                        INSTANT_BREAKOUT_INSIDE,
                        INSTANT_BREAKOUT_OUTSIDE,
                        CONFIRMED_2BAR_BREAKOUT,
                        INSTANT_BURST_BREAKOUT,
                        MID_LINE_BREAKDOWN,
                        MID_LINE_BREAKOUT,
                        "BREAKOUT",
                        BREAK_STRONG,
                        BREAK_CONFIRM,
                        BREAK_CONFIRM_OPP,
                        BREAK_STRONG_ADD,
                        "BREAK_SINGLE",
                    }
                    else "CROSSOVER"
                    if confirmation in {
                        MA_CROSSOVER,
                        "MA_CROSSOVER_WICK_FOLLOW_THROUGH",
                        "EMA_CROSS",
                    }
                    else "DIP_SNIPER"
                    if confirmation in {"DIP_SNIPER", "PULLBACK"}
                    else "CONTINUATION"
                )
            mode_matches = (
                norm_mode == expected_mode
                or (expected_mode in {"DIP_SNIPER", "CONTINUATION"} and norm_mode in {"DIP_SNIPER", "CONTINUATION"})
            )
            if not structure_confirmed or not mode_matches:
                return False, "VETO_PURE_MATH_ENTRY: 訊號模式與結構確認不一致"
            if confirmation not in {
                CONFIRMED_2BAR_BREAKOUT,
                INSTANT_BREAKOUT_INSIDE,
                INSTANT_BURST_BREAKOUT,
                "BREAKOUT",
                BREAK_STRONG,
                BREAK_CONFIRM,
                BREAK_CONFIRM_OPP,
                BREAK_STRONG_ADD,
                "BREAK_SINGLE",
                "DIP_SNIPER",
                "MEME_PEAK_HUNTER",
                MID_LINE_BREAKDOWN,
                MID_LINE_BREAKOUT,
            }:
                try:
                    ma5_current = float(indicators["ma5_current"])
                    ma5_previous = float(indicators["ma5_previous"])
                except (KeyError, TypeError, ValueError, OverflowError):
                    return False, "VETO_PURE_MATH_ENTRY: MA5 方向資料無效"
                if not math.isfinite(ma5_current) or not math.isfinite(ma5_previous):
                    return False, "VETO_PURE_MATH_ENTRY: MA5 方向資料無效"
                if (
                    (side == "LONG" and ma5_current <= ma5_previous)
                    or (side == "SHORT" and ma5_current >= ma5_previous)
                ):
                    return False, f"VETO_MA5_DIRECTION_{side}: MA5 方向不允許此方向開倉"
            return True, f"PASSED_MACRO_{side}_GATE"

        initial_two_bar_breakout = (
            mode == "BREAKOUT"
            and confirmation in {
                INITIAL_2BAR_BREAKOUT,
                CONFIRMED_2BAR_BREAKOUT,
            }
            and structure_confirmed
        )
        outside_kc_continuation = (
            mode == "CONTINUATION"
            and confirmation == CONTINUATION_OUTSIDE_KC
            and structure_confirmed
        )
        midline_momentum = (
            mode == "CONTINUATION"
            and confirmation == "KC_MIDLINE_MOMENTUM"
            and structure_confirmed
        )
        outer_pivot_ma_cross = (
            structure_confirmed
            and confirmation == "CONFIRMED_KC_OUTER_PIVOT_THEN_MA5_MA15_CROSS"
            and mode in {"CROSSOVER", "REVERSAL"}
        )
        if mode == "BREAKOUT" and not (
            initial_two_bar_breakout
            or channel_expanding
            or confirmation in {"KC_OUTER_BREAKOUT", "BREAKOUT", INSTANT_BURST_BREAKOUT, INSTANT_BREAKOUT_INSIDE, INSTANT_BREAKOUT_OUTSIDE}
            or (side == "LONG" and close > kc_upper)
            or (side == "SHORT" and close < kc_lower)
        ):
            return False, "VETO_BREAKOUT: KC 通道未擴張或缺少有效破軌確認"
        if (
            mode in {"BREAKOUT", "CONTINUATION"}
            and confirmation in {INITIAL_2BAR_BREAKOUT, CONTINUATION_OUTSIDE_KC}
            and not (initial_two_bar_breakout or outside_kc_continuation)
        ):
            return False, "VETO_NUMERIC_KC_ENTRY: 結構確認與入口模式不一致"
        if initial_two_bar_breakout or outside_kc_continuation:
            try:
                ma5_current = float(indicators["ma5_current"])
                ma5_previous = float(indicators["ma5_previous"])
                middle_current = float(indicators["kc_middle_current"])
                middle_previous = float(indicators["kc_middle_previous"])
            except (KeyError, TypeError, ValueError, OverflowError):
                return False, "VETO_NUMERIC_KC_ENTRY: MA5/KC 方向資料無效"
            if not all(math.isfinite(value) for value in (
                ma5_current, ma5_previous, middle_current, middle_previous,
            )):
                return False, "VETO_NUMERIC_KC_ENTRY: MA5/KC 方向資料無效"
            if (
                confirmation != CONFIRMED_2BAR_BREAKOUT
                and side == "LONG"
                and ma5_current <= ma5_previous
            ):
                return False, "VETO_NUMERIC_KC_ENTRY_LONG: MA5 方向未向上"
            if (
                confirmation != CONFIRMED_2BAR_BREAKOUT
                and side == "SHORT"
                and ma5_current >= ma5_previous
            ):
                return False, "VETO_NUMERIC_KC_ENTRY_SHORT: MA5 方向未向下"
            if side == "LONG" and not (
                middle_current > middle_previous
            ):
                return False, "VETO_NUMERIC_KC_ENTRY_LONG: MA5/KC 趨勢未向上"
            if side == "SHORT" and not (
                middle_current < middle_previous
            ):
                return False, "VETO_NUMERIC_KC_ENTRY_SHORT: MA5/KC 趨勢未向下"
            if side == "LONG" and not (
                ma5_current > ma15
            ):
                return False, "VETO_NUMERIC_KC_ENTRY_LONG: MA5 未高於 MA15，非多頭排列"
            if side == "SHORT" and not (
                ma5_current < ma15
            ):
                return False, "VETO_NUMERIC_KC_ENTRY_SHORT: MA5 未低於 MA15，非空頭排列"
        if mode == "BREAKOUT":
            if (
                side == "SHORT"
                and lower_wick / candle_range > 0.65
                and not relaxed_outer
            ):
                return False, (
                    "VETO_BREAKOUT_SHORT: 下影線超過 K 棒區間 65%，"
                    "拒絕極端反彈長針"
                )
            min_body_ratio = 0.15 if confirmation in {"CONFIRMED_2BAR_BREAKOUT", "SLOW_TREND_BREAKOUT"} else 0.35
            if (
                confirmation != CONFIRMED_2BAR_BREAKOUT
                and body / candle_range <= min_body_ratio
            ):
                return False, f"VETO_BREAKOUT: 實體比例未超過 K 棒區間 {int(min_body_ratio * 100)}%"
        if mode == "CROSSOVER" and (
            not structure_confirmed
            or confirmation not in {
                "MA5_MA15_1M_CROSS",
                "MA5_MA15_5M_CONVERGENCE",
                "CONFIRMED_KC_OUTER_PIVOT_THEN_MA5_MA15_CROSS",
                "MA_CROSSOVER",
                "CROSSOVER",
            }
        ):
            return False, "VETO_CROSSOVER: 缺少已確認的 1M 交叉或 5M 均線收斂"
        if mode == "CROSSOVER" and confirmation in {"MA5_MA15_1M_CROSS", "MA_CROSSOVER", "CROSSOVER"}:
            if side == "SHORT" and close >= kc_upper:
                return False, "VETO_CROSSOVER_SHORT: 價格觸及 KC 上軌，禁止逆勢放空"
            if side == "LONG" and close <= kc_lower:
                return False, "VETO_CROSSOVER_LONG: 價格觸及 KC 下軌，禁止逆勢做多"
            try:
                middle_current = float(indicators["kc_middle_current"])
                middle_previous = float(indicators["kc_middle_previous"])
            except (KeyError, TypeError, ValueError, OverflowError):
                return False, f"VETO_CROSSOVER_{side}: KC 中軌方向資料無效"
            if not math.isfinite(middle_current) or not math.isfinite(middle_previous):
                return False, f"VETO_CROSSOVER_{side}: KC 中軌方向資料無效"
            if side == "LONG" and middle_current <= middle_previous:
                return False, "VETO_CROSSOVER_LONG: KC 中軌未向上"
            if side == "SHORT" and middle_current >= middle_previous:
                return False, "VETO_CROSSOVER_SHORT: KC 中軌未向下"
        if mode == "REVERSAL" and (
            not structure_confirmed
            or confirmation not in {
                "CONFIRMED_KC_OUTER_PEAK_VALLEY",
                "CONFIRMED_THREE_BAR_PIVOT_REVERSAL",
                "TOP_BOTTOM_DIVERGENCE",
                "PINBAR_EXHAUSTION_TURN",
                "CONFIRMED_KC_OUTER_PIVOT_THEN_MA5_MA15_CROSS",
                "KC_DUAL_TREND_LOCATION",
                "SWING_PIVOT",
                "MEME_PEAK_HUNTER",
            }
        ):
            # 妖幣放寬：妖幣轉折開倉不因缺少傳統背離而阻斷，只要 MA5 拐頭轉折即可進場！
            from core.symbol_aliases import is_meme_breakout_symbol
            if not is_meme_breakout_symbol(symbol):
                return False, "VETO_REVERSAL: 缺少峰谷背離或長針力竭確認"
        if mode == "CONTINUATION" and confirmation in {
            "PROFIT_LOCK_CONTINUATION",
            CONTINUATION_OUTSIDE_KC,
        }:
            if not structure_confirmed:
                return False, "VETO_CONTINUATION: 缺少鎖利後延續確認"
            required_signal_indicators = (
                "ma5_current", "ma5_previous",
                "kc_middle_current", "kc_middle_previous",
            )
            try:
                signal_indicators = {
                    key: float(indicators[key])
                    for key in required_signal_indicators
                }
            except (KeyError, TypeError, ValueError, OverflowError):
                return False, "VETO_CONTINUATION: 延續指標資料無效"
            if not all(math.isfinite(value) for value in signal_indicators.values()):
                return False, "VETO_CONTINUATION: 延續指標資料無效"
            ma5_current = signal_indicators["ma5_current"]
            ma5_previous = signal_indicators["ma5_previous"]
            middle_current = signal_indicators["kc_middle_current"]
            middle_previous = signal_indicators["kc_middle_previous"]
            if side == "LONG" and not (
                close > kc_upper
                and ma5_current > ma5_previous
            ):
                return False, "VETO_CONTINUATION_LONG: KC 外軌或 MA5 方向未確認"
            if side == "SHORT" and not (
                close < kc_lower
                and ma5_current < ma5_previous
            ):
                return False, "VETO_CONTINUATION_SHORT: KC 外軌或 MA5 方向未確認"
        if (
            mode in {"CROSSOVER", "REVERSAL"}
            and confirmation == "CONFIRMED_KC_OUTER_PIVOT_THEN_MA5_MA15_CROSS"
        ):
            try:
                ma5_current = float(indicators["ma5_current"])
                ma5_previous = float(indicators["ma5_previous"])
            except (KeyError, TypeError, ValueError, OverflowError):
                return False, "VETO_REVERSAL: MA5 交叉資料無效"
            if (
                not math.isfinite(ma5_current)
                or not math.isfinite(ma5_previous)
                or (
                    side == "LONG"
                    and not (ma5_current > ma5_previous and close > ma5_current)
                )
                or (
                    side == "SHORT"
                    and not (ma5_current < ma5_previous and close < ma5_current)
                )
            ):
                return False, "VETO_REVERSAL: MA5 斜率或價格位置逆向"

        # =====================================================================
        # 多單審查（買多）
        # =====================================================================
        if side == 'LONG':
            if mode in {"BREAKOUT", "CONTINUATION"} and close <= open_price:
                return False, "VETO_BREAKOUT_LONG: CANDLE_NOT_BULLISH (破軌/延續必須收陽線，次根收陰非同色)"
            if mode == "BREAKOUT":
                if close <= kc_upper:
                    return False, "VETO_BREAKOUT_LONG: 收盤未有效突破 KC 上軌"
            elif mode == "CONTINUATION":
                if not outside_kc_continuation and not midline_momentum and kc_pos < 0.35:
                    return False, f"VETO_CONTINUATION_LONG: KC_Pos {kc_pos:.2f} 低於回踩區"
            elif mode == "CROSSOVER":
                outer_pivot_cross = (
                    confirmation
                    == "CONFIRMED_KC_OUTER_PIVOT_THEN_MA5_MA15_CROSS"
                )
                from core.symbol_aliases import is_meme_breakout_symbol
                is_meme = is_meme_breakout_symbol(symbol)
                min_pos, max_pos = (0.10, 1.05) if is_meme else (0.20, 0.85)
                if not outer_pivot_cross and not min_pos <= kc_pos <= max_pos:
                    return False, f"VETO_CROSSOVER_LONG: KC_Pos {kc_pos:.2f} 不在中軌區"
            # 規則 2：不可在超買過度延伸時進場
            from core.symbol_aliases import is_meme_breakout_symbol
            is_meme = is_meme_breakout_symbol(symbol)
            base_max_bias = (
                self.MEME_CROSSOVER_BREAKOUT_MAX_BIAS_ATR
                if is_meme
                else self.CROSSOVER_BREAKOUT_MAX_BIAS_ATR
            )
            max_bias_atr = (
                base_max_bias
                if mode in {"BREAKOUT", "CROSSOVER", "REVERSAL"}
                else self.max_bias_atr
            )
            if not relaxed and bias_atr > max_bias_atr:
                return False, f"VETO_LONG: 乖離過大 (Bias: {bias_atr:.2f}x ATR)，嚴禁追多"

            # 規則 3：頂部遇阻上影線不可做多
            pinbar_reversal = (
                mode == "REVERSAL"
                and confirmation == "PINBAR_EXHAUSTION_TURN"
            )
            if pinbar_reversal and not (
                lower_wick > body * 1.5
                or (candle_range > 0 and lower_wick / candle_range > 0.40)
            ):
                return False, "VETO_REVERSAL_LONG: 谷底長下影線未確認"
            long_wick_blocked = (
                not pinbar_reversal
                and not outer_pivot_ma_cross
                and upper_wick > body * 1.5
                and close < high
                and candle_range > 0
                and upper_wick / candle_range > 0.65
            ) or (
                mode in {"CROSSOVER", "REVERSAL"}
                and not pinbar_reversal
                and not outer_pivot_ma_cross
                and candle_range > 0
                and upper_wick / candle_range > 0.65
            )
            if relaxed_outer:
                long_wick_blocked = is_exhausted_wick(upper_wick, body, candle_range)
                if long_wick_blocked:
                    cur_ma15 = float(indicators.get("ma15", 0.0) or 0.0)
                    prev_ma15 = float(indicators.get("ma15_previous", indicators.get("prev_ma15", 0.0)) or 0.0)
                    cur_mid = float(indicators.get("kc_middle", 0.0) or 0.0)
                    prev_mid = float(indicators.get("kc_middle_previous", indicators.get("prev_kc_middle", 0.0)) or 0.0)
                    if cur_ma15 > 0 and close >= cur_ma15:
                        if (cur_ma15 >= prev_ma15 or cur_mid >= prev_mid) and (
                            upper_wick <= 0.75 * candle_range or (atr > 0 and upper_wick < 0.60 * atr)
                        ):
                            long_wick_blocked = False
            if long_wick_blocked:
                return False, "VETO_LONG: K 棒受阻留長上影線，禁止開多"
            if (
                outer_pivot_ma_cross
                and candle_range > 0
                and upper_wick / candle_range > 0.65
            ):
                return False, "VETO_CROSSOVER_LONG: 峰谷交叉上影線超過 K 棒區間 65%"

            return True, "PASSED_MACRO_LONG_GATE"

        # =====================================================================
        # 空單審查（賣空）
        # =====================================================================
        elif side == 'SHORT':
            if mode in {"BREAKOUT", "CONTINUATION"} and close >= open_price:
                return False, "VETO_BREAKOUT_SHORT: CANDLE_NOT_BEARISH (破軌/延續必須收陰線，次根收陽非同色)"
            if mode == "BREAKOUT":
                if close >= kc_lower:
                    return False, "VETO_BREAKOUT_SHORT: 收盤未有效跌破 KC 下軌"
            elif mode == "CONTINUATION":
                if not outside_kc_continuation and not midline_momentum and kc_pos > 0.65:
                    return False, f"VETO_CONTINUATION_SHORT: KC_Pos {kc_pos:.2f} 高於回踩區"
            elif mode == "CROSSOVER":
                outer_pivot_cross = (
                    confirmation
                    == "CONFIRMED_KC_OUTER_PIVOT_THEN_MA5_MA15_CROSS"
                )
                from core.symbol_aliases import is_meme_breakout_symbol
                is_meme = is_meme_breakout_symbol(symbol)
                min_pos, max_pos = (-0.05, 0.90) if is_meme else (0.15, 0.80)
                if not outer_pivot_cross and not min_pos <= kc_pos <= max_pos:
                    return False, f"VETO_CROSSOVER_SHORT: KC_Pos {kc_pos:.2f} 不在中軌區"
            from core.symbol_aliases import is_meme_breakout_symbol
            is_meme = is_meme_breakout_symbol(symbol)
            base_max_bias = (
                self.MEME_CROSSOVER_BREAKOUT_MAX_BIAS_ATR
                if is_meme
                else self.CROSSOVER_BREAKOUT_MAX_BIAS_ATR
            )
            max_bias_atr = (
                base_max_bias
                if mode in {"BREAKOUT", "CROSSOVER", "REVERSAL"}
                else self.max_bias_atr
            )
            if not relaxed and bias_atr > max_bias_atr:
                return False, (
                    f"VETO_SHORT: 乖離過大 (Bias: {bias_atr:.2f}x ATR > "
                    f"{max_bias_atr:.2f}x ATR)，嚴禁追空"
                )

            pinbar_reversal = (
                mode == "REVERSAL"
                and confirmation == "PINBAR_EXHAUSTION_TURN"
            )
            if pinbar_reversal and not (
                upper_wick > body * 1.5
                or (candle_range > 0 and upper_wick / candle_range > 0.40)
            ):
                return False, "VETO_REVERSAL_SHORT: 頂部長上影線未確認"
            if close < open_price and candle_range > 0:
                wick_ratio = lower_wick / candle_range
                if relaxed_outer and is_exhausted_wick(lower_wick, body, candle_range):
                    cur_ma15 = float(indicators.get("ma15", 0.0) or 0.0)
                    prev_ma15 = float(indicators.get("ma15_previous", indicators.get("prev_ma15", 0.0)) or 0.0)
                    cur_mid = float(indicators.get("kc_middle", 0.0) or 0.0)
                    prev_mid = float(indicators.get("kc_middle_previous", indicators.get("prev_kc_middle", 0.0)) or 0.0)
                    exempt = (
                        cur_ma15 > 0 and close <= cur_ma15 and (cur_ma15 <= prev_ma15 or cur_mid <= prev_mid)
                        and (lower_wick <= 0.75 * candle_range or (atr > 0 and lower_wick < 0.60 * atr))
                    )
                    if not exempt:
                        return False, "VETO_SHORT: 陰線下影線結構力竭，禁止追空"
                if outer_pivot_ma_cross and wick_ratio > 0.65:
                    return False, (
                        "VETO_CROSSOVER_SHORT: 峰谷交叉下影線超過 K 棒區間 65%"
                    )
                if not relaxed_outer and not outer_pivot_ma_cross and mode != "BREAKOUT" and (
                    wick_ratio > 0.65
                    or (
                        mode in {"CROSSOVER", "REVERSAL"}
                        and lower_wick > body * 1.5
                        and wick_ratio > 0.50
                    )
                ):
                    return False, "VETO_SHORT: 陰線下影線結構力竭，禁止追空"

            return True, "PASSED_MACRO_SHORT_GATE"

        return False, "UNKNOWN_SIDE"
