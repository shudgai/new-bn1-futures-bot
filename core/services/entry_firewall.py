"""Fail-closed shared entry verification immediately before opening exposure."""
import asyncio
import math
import os
import time
import logging
import hashlib

import numpy as np

from core.gates.breakout_continuation_entry_gate import (
    CONFIRMED_2BAR_BREAKOUT,
    CONTINUATION_OUTSIDE_KC,
    INSTANT_BURST_BREAKOUT,
    INSTANT_BREAKOUT_INSIDE,
    INSTANT_BREAKOUT_OUTSIDE,
    BREAK_STRONG,
    BREAK_CONFIRM,
    BREAK_CONFIRM_OPP,
    BREAK_STRONG_ADD,
    PURE_MATH_ENTRY_CONFIRMATIONS,
)
from core.gates.meme_coin_gate import MEME_ENTRY_CODES
from core.services.entry_contract import (
    ENTRY_CODES, ENTRY_EVIDENCE_KEYS, KC_PENDING_CODES,
    entry_consolidation_problem,
    ma5_ma15_kc_midline_entry_problem,
    evaluate_entry_contract,
)
from core.services.wait_entry_authority import WaitEntryAuthority

logger = logging.getLogger("uvicorn.error")

MA_PARALLEL_GAP_ATR = 0.10
MA_PARALLEL_GAP_PRICE_PCT = 0.0005
MA_PARALLEL_FLAT_SLOPE_ATR = 0.10
MA_PARALLEL_RELEASE_BODY_ATR = 0.50
MA_PARALLEL_RELEASE_VOLUME_MULTIPLIER = 1.20
MA_PARALLEL_RELEASE_VOLUME_BARS = 3


class EntryFirewall:
    @classmethod
    def verify_can_open(cls, frame, side, code, symbol=None):
        """Only a supported, freshly validated contract authorizes automatic entry."""
        from core.symbol_aliases import is_auto_entry_symbol
        if not is_auto_entry_symbol(symbol):
            raise ValueError(
                "[FORBIDDEN_ENTRY] AUTOMATIC_ENTRY_SYMBOL_DISABLED: "
                + str(symbol)
            )
        from core.symbol_aliases import is_chop_filter_symbol
        if is_chop_filter_symbol(symbol):
            consolidation_problem = entry_consolidation_problem(
                frame, None, side=side,
            )
            if consolidation_problem:
                raise ValueError(
                    "[FORBIDDEN_ENTRY] " + consolidation_problem
                )
        require_final_trend_alignment(
            frame,
            side,
            symbol,
            entry_confirmation=(
                "CONFIRMED_2BAR_BREAKOUT" if code in KC_PENDING_CODES else None
            ),
        )
        if code not in ENTRY_CODES:
            raise ValueError('[FORBIDDEN_ENTRY] 已停用的自動入口訊號')
        decision = evaluate_entry_contract(frame, code=code, symbol=symbol)
        if decision is None or decision['side'] != side:
            raise ValueError('[FORBIDDEN_ENTRY] 最新行情不符合入口訊號')
        return decision


def validate_entry_frame(frame, side, code, symbol=None):
    return EntryFirewall.verify_can_open(frame, side, code, symbol=symbol)


def ma_parallel_chop_problem(frame, side, quote=None):
    """Lock automatic entries on compressed/flat MAs until directional expansion."""
    from core.services.candle_data import closed_entry_candles

    side = str(side or "").upper()
    if side not in ("LONG", "SHORT"):
        return "BLOCKED_MA_PARALLEL_SIDE_INVALID"
    try:
        closed = closed_entry_candles(frame)
        if len(closed) < 2 or not {
            "ma5", "ma15", "atr", "close", "open",
        }.issubset(closed.columns):
            return "BLOCKED_MA_PARALLEL_DATA_INVALID"

        previous, current = closed.iloc[-2], closed.iloc[-1]
        live = frame.iloc[-1]
        live_is_closed = live.get("is_closed", False)
        has_live = not (
            live_is_closed is True
            or (type(live_is_closed).__name__ == "bool_" and bool(live_is_closed))
        )
        quote_value = float(
            quote if quote is not None
            else live.get("close") if has_live
            else current.get("close")
        )
        current_close = float(current["close"])
        current_ma5 = float(current["ma5"])
        current_ma15 = float(current["ma15"])
        current_atr = float(current["atr"])
        previous_ma5 = float(previous["ma5"])
        previous_ma15 = float(previous["ma15"])
        previous_atr = float(previous["atr"])
        previous_close = float(previous["close"])
        values = (
            quote_value, current_close, current_ma5, current_ma15,
            current_atr, previous_ma5, previous_ma15, previous_atr,
            previous_close,
        )
        if (
            not all(math.isfinite(value) and value > 0 for value in values)
            or current_atr <= 0
            or previous_atr <= 0
        ):
            return "BLOCKED_MA_PARALLEL_DATA_INVALID"

        if has_live:
            live_close = float(live.get("close"))
            live_open = float(live.get("open"))
            if not all(
                math.isfinite(value) and value > 0
                for value in (live_close, live_open)
            ):
                return "BLOCKED_MA_PARALLEL_DATA_INVALID"
            current_ma5 += (quote_value - current_close) / 5.0
            current_ma15 += (quote_value - current_close) / 15.0
            entry_open = live_open
            entry_close = quote_value
            release_volume = live.get("volume")
            release_volume_history = closed["volume"].tail(
                MA_PARALLEL_RELEASE_VOLUME_BARS,
            ) if "volume" in closed else ()
            atr = current_atr
        else:
            entry_open = float(current["open"])
            entry_close = quote_value
            release_volume = current.get("volume")
            release_volume_history = closed["volume"].iloc[
                -(MA_PARALLEL_RELEASE_VOLUME_BARS + 1):-1
            ] if "volume" in closed else ()
            atr = current_atr

        if not all(
            math.isfinite(value) and value > 0
            for value in (current_ma5, current_ma15, entry_open, entry_close)
        ):
            return "BLOCKED_MA_PARALLEL_DATA_INVALID"

        gap = abs(current_ma5 - current_ma15)
        previous_gap = abs(previous_ma5 - previous_ma15)
        gap_threshold = max(
            MA_PARALLEL_GAP_ATR * atr,
            MA_PARALLEL_GAP_PRICE_PCT * quote_value,
        )
        ma5_slope = current_ma5 - previous_ma5
        ma15_slope = current_ma15 - previous_ma15

        def locked_status():
            logger.info(
                "MA_PARALLEL_GATE status=CHOP / PARALLEL_LOCKED side=%s "
                "gap_atr=%.4f gap_pct=%.4f ma5_slope_atr=%.4f "
                "ma15_slope_atr=%.4f",
                side,
                gap / atr,
                gap / quote_value,
                ma5_slope / atr,
                ma15_slope / atr,
            )
            return "BLOCKED_MA_PARALLEL_CHOP"

        def compressed(row_gap, row_threshold, slope5, slope15, row_atr):
            return (
                row_gap < row_threshold
                or (
                    abs(slope5) < MA_PARALLEL_FLAT_SLOPE_ATR * row_atr
                    and abs(slope15) < MA_PARALLEL_FLAT_SLOPE_ATR * row_atr
                )
            )

        def directional_release(
            row_open, row_close, row_atr, row_gap, prior_gap,
            slope5, row_volume, volume_history,
        ):
            try:
                volume_values = [float(value) for value in volume_history]
                row_volume = float(row_volume)
            except (TypeError, ValueError, OverflowError):
                return False
            if (
                len(volume_values) != MA_PARALLEL_RELEASE_VOLUME_BARS
                or not all(math.isfinite(value) and value > 0 for value in volume_values)
                or not math.isfinite(row_volume)
                or row_volume <= 0
            ):
                return False
            volume_average = sum(volume_values) / len(volume_values)
            directional_body = (
                row_close - row_open
                if side == "LONG"
                else row_open - row_close
            )
            ma5_aligned = slope5 > 0 if side == "LONG" else slope5 < 0
            return (
                row_gap > prior_gap
                and ma5_aligned
                and directional_body >= MA_PARALLEL_RELEASE_BODY_ATR * row_atr
                and row_volume
                >= MA_PARALLEL_RELEASE_VOLUME_MULTIPLIER * volume_average
            )

        locked = False
        history_stop = len(closed) if has_live else len(closed) - 1
        for index in range(1, history_stop):
            row = closed.iloc[index]
            row_ma5 = float(row["ma5"])
            row_ma15 = float(row["ma15"])
            row_atr = float(row["atr"])
            row_close = float(row["close"])
            row_gap = abs(row_ma5 - row_ma15)
            row_threshold = max(
                MA_PARALLEL_GAP_ATR * row_atr,
                MA_PARALLEL_GAP_PRICE_PCT * row_close,
            )
            prior_gap = row_gap
            slope5 = slope15 = 0.0
            if index:
                prior = closed.iloc[index - 1]
                prior_ma5 = float(prior["ma5"])
                prior_ma15 = float(prior["ma15"])
                prior_gap = abs(prior_ma5 - prior_ma15)
                slope5 = row_ma5 - prior_ma5
                slope15 = row_ma15 - prior_ma15
            row_locked = compressed(
                row_gap, row_threshold, slope5, slope15, row_atr,
            )
            if row_locked:
                locked = True
            elif locked and index >= MA_PARALLEL_RELEASE_VOLUME_BARS:
                volume_history = (
                    closed["volume"].iloc[
                        index - MA_PARALLEL_RELEASE_VOLUME_BARS:index
                    ] if "volume" in closed else ()
                )
                if directional_release(
                    float(row["open"]), row_close, row_atr, row_gap,
                    prior_gap, slope5, row.get("volume"), volume_history,
                ):
                    locked = False

        if compressed(gap, gap_threshold, ma5_slope, ma15_slope, atr):
            locked = True
        elif locked and directional_release(
            entry_open, entry_close, atr, gap, previous_gap,
            ma5_slope, release_volume, release_volume_history,
        ):
            locked = False
        if locked:
            return locked_status()

        return None
    except (AttributeError, KeyError, TypeError, ValueError, IndexError, OverflowError):
        return "BLOCKED_MA_PARALLEL_DATA_INVALID"


def _is_pv_entry_verified(frame, side, *, quote=None, symbol=None):
    """複驗峰谷轉向或條件反手授權（共用 helpers，避免重複判斷與漏傳 symbol）。"""
    attrs = getattr(frame, "attrs", None)
    if not isinstance(attrs, dict) or not (attrs.get("is_peak_valley_inflection") or attrs.get("is_pv_flip")):
        return False, False
    from core.services.low_latency_entry import evaluate_peak_valley_inflection_entry

    pv_eval = evaluate_peak_valley_inflection_entry(
        frame, live_price=quote, symbol=symbol, require_directional_candle=True,
    )
    pv_verified = (
        pv_eval.get("action") == f"OPEN_{side}"
        and not pv_eval.get("is_consolidation")
    )
    pv_flip_verified = False
    if not pv_verified and attrs.get("is_pv_flip"):
        from core.services.low_latency_exit import verify_pv_flip_entry_authority

        fallback_price = quote
        if fallback_price is None and hasattr(frame, "iloc") and len(frame) > 0:
            fallback_price = frame.iloc[-1].get("close")
        pv_flip_verified = verify_pv_flip_entry_authority(
            frame,
            side=side,
            live_price=float(fallback_price or 0.0),
            context=attrs,
            symbol=symbol,
        )
        if pv_flip_verified:
            pv_verified = True
    return pv_verified, pv_flip_verified


def ma5_ma15_entry_gate_problem(
    frame, side, quote=None, *, entry_confirmation=None,
    is_continuation_entry=False, is_instant_breakout=False,
    is_manual=False, symbol=None,
):
    normalized_side = str(side or "").upper()
    if normalized_side not in ("LONG", "SHORT"):
        return "BLOCKED_FINAL_ENTRY_SIDE_INVALID"
    is_relaxed_ma = str(entry_confirmation or "").upper() in {
        "MID_LINE_BREAKDOWN", "MID_LINE_BREAKOUT", "DIP_SNIPER",
        "MA_CROSSOVER", "MA_CROSSOVER_WICK_FOLLOW_THROUGH",
        "MEME_PEAK_HUNTER", "BREAKOUT", "CONTINUATION",
    }
    is_confirmed_outer_entry = is_relaxed_ma or has_valid_wild_outer_confirmation(
        frame, normalized_side, entry_confirmation, quote=quote, symbol=symbol,
    )
    structure_problem = market_structure_gate_problem(
        frame,
        normalized_side,
        quote=quote,
        enforce_ma_direction=not is_manual and not is_instant_breakout and not is_relaxed_ma,
        is_confirmed_outer_entry=is_confirmed_outer_entry,
        is_continuation_entry=(
            is_continuation_entry
            or str(entry_confirmation or "").upper() in {
                "CONTINUATION_OUTSIDE_KC", "CONFIRMED_2BAR_CONTINUATION",
                "CONTINUATION", "KC_CONTINUATION_ENTRY",
                "TRIGGER_C_CONTINUATION", "POST_CLOSE_CONTINUATION_ENTRY",
            }
        ),
        is_instant_breakout=is_instant_breakout,
        is_manual=is_manual,
        symbol=symbol,
        is_relaxed_ma_entry=is_relaxed_ma,
    )
    if structure_problem:
        return structure_problem
    pv_verified, _ = _is_pv_entry_verified(
        frame, normalized_side, quote=quote, symbol=symbol,
    )
    if is_confirmed_outer_entry or is_manual or pv_verified:
        return None
    return ma_parallel_chop_problem(frame, normalized_side, quote=quote)


def has_valid_wild_outer_confirmation(frame, side, confirmation, quote=None, *, symbol=None):
    from core.gates.breakout_continuation_entry_gate import (
        BreakoutContinuationEntryGate,
    )
    from core.services.candle_data import closed_entry_candles

    try:
        closed = closed_entry_candles(frame)
        live = None
        tick_price = float(quote or 0.0)
        if frame is not None and not frame.empty:
            last = frame.iloc[-1]
            if not bool(last.get("is_closed", True)):
                live = last.to_dict()
                if tick_price <= 0:
                    tick_price = float(live.get("close") or 0.0)
            elif tick_price > 0:
                # Match trend_riding_strategy: the latest quote is a synthetic
                # in-progress candle after the most recent closed candle.
                live = last.to_dict()
                live["close"] = tick_price
                live["high"] = max(float(live.get("high", tick_price)), tick_price)
                live["low"] = min(float(live.get("low", tick_price)), tick_price)
                live["is_closed"] = False
                tf_ms = float(frame.attrs.get("timeframe_ms", 60000.0) or 60000.0)
                live["timestamp"] = float(live.get("timestamp", 0.0)) + tf_ms
        if tick_price <= 0:
            tick_price = None
        return (
            BreakoutContinuationEntryGate.validate_closed_outer_entry(
                closed.to_dict("records"), side, confirmation,
                tick_price=tick_price,
                live_candle=live,
                symbol=symbol,
            )
            is not None
        )
    except (
        AttributeError, IndexError, KeyError, TypeError, ValueError, OverflowError,
    ):
        return False


def market_structure_gate_problem(
    frame, side, quote=None, *, enforce_ma_direction=True,
    is_confirmed_outer_entry=False, is_continuation_entry=False,
    is_instant_breakout=False, is_manual=False, symbol=None,
    is_relaxed_ma_entry=False,
):
    from core.services.candle_data import closed_entry_candles

    normalized_side = str(side or "").upper()
    if normalized_side not in ("LONG", "SHORT"):
        return "BLOCKED_FINAL_ENTRY_SIDE_INVALID"
    diagnostics = {
        "slopes": "unavailable",
        "gap": "unavailable",
        "min_gap": "unavailable",
        "atr": "unavailable",
        "price": "unavailable",
    }

    def veto(reason):
        logger.warning(
            "MARKET_STRUCTURE_GATE status=VETO reason=%s side=%s "
            "slopes=%s ma_gap=%s min_gap=%s atr=%s price=%s",
            reason,
            normalized_side,
            diagnostics["slopes"],
            diagnostics["gap"],
            diagnostics["min_gap"],
            diagnostics["atr"],
            diagnostics["price"],
        )
        return reason

    try:
        closed = closed_entry_candles(frame)
        required = {
            "close", "ma5", "ma15", "kc_upper", "kc_middle", "kc_lower", "atr",
        }
        minimum_bars = 3 if is_confirmed_outer_entry else 15
        if len(closed) < minimum_bars:
            return veto("BLOCKED_INSUFFICIENT_DATA")
        if not required.issubset(closed.columns):
            return veto("BLOCKED_MARKET_STRUCTURE_DATA_INVALID")

        recent = closed.tail(15)
        values = {
            name: recent[name].to_numpy(dtype=float)
            for name in required
        }
        if any(not np.isfinite(series).all() or (series <= 0).any()
               for series in values.values()):
            return veto("BLOCKED_MARKET_STRUCTURE_DATA_INVALID")
        current_atr = float(values["atr"][-1])
        current_price = float(
            quote if quote is not None else values["close"][-1]
        )
        diagnostics.update(atr=f"{current_atr:.8f}", price=f"{current_price:.8f}")
        if not math.isfinite(current_price) or current_price <= 0:
            return veto("BLOCKED_MARKET_STRUCTURE_DATA_INVALID")
        if not (
            values["kc_lower"][-1] < values["kc_middle"][-1]
            < values["kc_upper"][-1]
        ):
            return veto("BLOCKED_MARKET_STRUCTURE_DATA_INVALID")
        alignment_problem = ma5_ma15_kc_midline_entry_problem(
            normalized_side,
            values["ma5"][-1],
            values["ma15"][-1],
            values["kc_middle"][-1],
            current_atr,
            values["kc_middle"][-2],
        )
        if alignment_problem:
            return veto(alignment_problem)

        def normalized_slope(series):
            window = series[-3:]
            x = np.arange(3, dtype=float)
            slope = float(np.polyfit(x, window, 1)[0])
            return slope / current_price

        slopes = {
            "MA5": normalized_slope(values["ma5"]),
            "MA15": normalized_slope(values["ma15"]),
            "KC_UPPER": normalized_slope(values["kc_upper"]),
            "KC_MIDDLE": normalized_slope(values["kc_middle"]),
            "KC_LOWER": normalized_slope(values["kc_lower"]),
        }
        gap = abs(float(values["ma5"][-1] - values["ma15"][-1]))
        relaxed_continuation = bool(is_continuation_entry)
        from core.symbol_aliases import is_meme_breakout_symbol
        is_meme = is_meme_breakout_symbol(symbol)
        gap_atr = (
            (0.03 if relaxed_continuation else 0.04)
            if is_meme
            else (0.10 if relaxed_continuation else 0.15)
        )
        gap_price_pct = 0.0001 if is_meme else MA_PARALLEL_GAP_PRICE_PCT
        min_mult = 0.5 if is_relaxed_ma_entry else 1.0
        min_gap = (
            max(gap_atr * current_atr, gap_price_pct * current_price)
            if current_atr > 0
            else gap_price_pct * current_price
        ) * min_mult
        diagnostics.update(
            slopes=",".join(f"{key}:{value:.8f}" for key, value in slopes.items()),
            gap=f"{gap:.8f}",
            min_gap=f"{min_gap:.8f}",
        )

        pv_verified, pv_flip_verified = _is_pv_entry_verified(
            frame,
            normalized_side,
            quote=float(quote or current_price),
            symbol=symbol,
        )

        if not is_manual and not pv_verified and not is_confirmed_outer_entry and not is_relaxed_ma_entry and enforce_ma_direction:
            # 破軌加速與中軌放行：若價格已破下軌且在 MA5 之下，或突破上軌且在 MA5 之上，絕不因滯後的 MA15 斜率阻斷！
            is_breakout_action = (
                (normalized_side == "SHORT" and current_price <= values["kc_lower"][-1] and current_price <= values["ma5"][-1])
                or (normalized_side == "LONG" and current_price >= values["kc_upper"][-1] and current_price >= values["ma5"][-1])
            )
            if not is_breakout_action:
                if normalized_side == "LONG" and slopes["MA15"] < 0:
                    return veto("VETO_BLOCKED_LONG_ON_FALLING_MA15")
                if normalized_side == "SHORT" and slopes["MA15"] > 0:
                    return veto("VETO_BLOCKED_SHORT_ON_RISING_MA15")

        if not is_manual and not pv_verified:
            if relaxed_continuation and not is_confirmed_outer_entry:
                continuation_rail = float(
                    values["kc_upper" if normalized_side == "LONG" else "kc_lower"][-1]
                )
                if normalized_side == "LONG" and current_price <= continuation_rail:
                    return veto("VETO_CONTINUATION_NOT_OUTSIDE_KC_UPPER")
                if normalized_side == "SHORT" and current_price >= continuation_rail:
                    return veto("VETO_CONTINUATION_NOT_OUTSIDE_KC_LOWER")
                ma5_slope = slopes["MA5"]
                if normalized_side == "LONG" and ma5_slope <= 0:
                    return veto("VETO_CONTINUATION_MA5_NOT_RISING_LONG")
                if normalized_side == "SHORT" and ma5_slope >= 0:
                    return veto("VETO_CONTINUATION_MA5_NOT_FALLING_SHORT")
            elif is_confirmed_outer_entry or is_relaxed_ma_entry:
                # Outer band breakout and relaxed MA entries allow slow slope expansion
                pass
            else:
                for name, slope in slopes.items():
                    if abs(slope) < 0.00015:
                        return veto(f"VETO_LINE_PARALLEL_OR_FLAT_{name}")

        if not is_manual and not pv_verified and not is_relaxed_ma_entry and gap < min_gap:
            return veto(
                f"VETO_MA_TOO_CLOSE (dist: {gap:.8f} < min: {min_gap:.8f})"
            )

        if not is_confirmed_outer_entry and not is_relaxed_ma_entry and not is_manual and not pv_verified:
            window = 10
            ma_diff = values["ma5"][-window:] - values["ma15"][-window:]
            crosses = np.flatnonzero(np.diff(np.sign(ma_diff)))
            if len(crosses) > 1:
                return veto(
                    f"VETO_FREQUENT_MA_CROSSES (count: {len(crosses)} in {window} bars)"
                )
            if len(crosses):
                bars_since_last_cross = (window - 1) - int(crosses[-1])
                if bars_since_last_cross < 4 and gap < current_atr * 0.25:
                    return veto(
                        "VETO_CHOP_AFTER_CROSS "
                        f"(bars_since_cross: {bars_since_last_cross})"
                    )

        if not is_confirmed_outer_entry and not is_relaxed_ma_entry and not is_manual and not pv_verified:
            ma5_diffs = np.diff(values["ma5"][-12:])
            direction_turns = np.flatnonzero(np.diff(np.sign(ma5_diffs)))
            if len(direction_turns) >= 3:
                return veto(
                    "VETO_REGULAR_WAVE_OSCILLATION "
                    f"(turns: {len(direction_turns)} in 12 bars)"
                )

        ma5_rising = slopes["MA5"] > 0
        ma5_falling = slopes["MA5"] < 0
        ma5 = float(values["ma5"][-1])
        ma15 = float(values["ma15"][-1])
        previous_ma5 = float(values["ma5"][-2])
        if enforce_ma_direction and normalized_side == "LONG":
            long_ma_aligned = (
                (ma5 > ma15 and ma5_rising and ma5 > previous_ma5)
                or (is_relaxed_ma_entry and current_price >= values["kc_middle"][-1] and ma5 >= ma15)
                or (is_continuation_entry and current_price > values["kc_middle"][-1] and current_price >= ma5)
                or (pv_verified and ma5 > previous_ma5)
                or pv_flip_verified
            )
            if not long_ma_aligned:
                return veto("VETO_LONG_MA_CONDITION_NOT_MET")
        if enforce_ma_direction and normalized_side == "SHORT":
            short_ma_aligned = (
                (ma5 < ma15 and ma5_falling and ma5 < previous_ma5)
                or (is_relaxed_ma_entry and current_price <= values["kc_middle"][-1] and ma5 <= ma15)
                or (is_continuation_entry and current_price < values["kc_middle"][-1] and current_price <= ma5)
                or (pv_verified and ma5 < previous_ma5)
                or pv_flip_verified
            )
            if not short_ma_aligned:
                return veto("VETO_SHORT_MA_CONDITION_NOT_MET")
        return None
    except (AttributeError, IndexError, KeyError, TypeError, ValueError, OverflowError):
        return veto("BLOCKED_MARKET_STRUCTURE_DATA_INVALID")


def require_ma5_ma15_entry_gates(frame, side, quote=None, *, is_manual=False):
    problem = ma5_ma15_entry_gate_problem(frame, side, quote=quote, is_manual=is_manual)
    if problem:
        raise ValueError("[FORBIDDEN_ENTRY] " + problem)


def final_trend_alignment_problem(
    frame, side, quote=None, *, entry_confirmation=None,
    symbol=None,
):
    """Fail closed unless completed KC and MA5/MA15 agree with the order side."""
    from core.gates.strict_entry_and_immunity_gate import resolve_kc_trend
    from core.services.candle_data import closed_entry_candles

    normalized_side = str(side or "").upper()
    if normalized_side not in ("LONG", "SHORT"):
        return "BLOCKED_FINAL_ENTRY_SIDE_INVALID"
    try:
        closed = closed_entry_candles(frame)
        if len(closed) < 2:
            return "BLOCKED_FINAL_TREND_DATA_INSUFFICIENT"
        current, previous = closed.iloc[-1], closed.iloc[-2]
        ma5 = float(current["ma5"])
        ma15 = float(current["ma15"])
        kc_middle = float(current["kc_middle"])
        previous_middle = float(previous["kc_middle"])
        values = (ma5, ma15, kc_middle, previous_middle)
        if not all(math.isfinite(value) and value > 0 for value in values):
            return "BLOCKED_FINAL_TREND_DATA_INVALID"

        is_relaxed_ma_entry = entry_confirmation in {
            "MID_LINE_BREAKDOWN", "MID_LINE_BREAKOUT", "DIP_SNIPER", "MEME_PEAK_HUNTER",
            "MA_CROSSOVER", "MA_CROSSOVER_WICK_FOLLOW_THROUGH",
            "BREAKOUT", "CONTINUATION",
        }
        is_confirmed_outer_entry = is_relaxed_ma_entry or entry_confirmation in {
            INSTANT_BREAKOUT_INSIDE,
            "CONFIRMED_2BAR_BREAKOUT",
            "CONTINUATION_OUTSIDE_KC",
            "INSTANT_BURST_BREAKOUT",
        }
        is_continuation_entry = entry_confirmation in {
            "CONTINUATION_OUTSIDE_KC", "CONFIRMED_2BAR_CONTINUATION",
            "CONTINUATION", "KC_CONTINUATION_ENTRY",
            "TRIGGER_C_CONTINUATION", "POST_CLOSE_CONTINUATION_ENTRY",
        }
        is_live_big_trigger = entry_confirmation == "WAIT_LIVE_BIG_TRIGGER"
        if is_confirmed_outer_entry and not is_relaxed_ma_entry and not has_valid_wild_outer_confirmation(
            frame, normalized_side, entry_confirmation, quote=quote, symbol=symbol,
        ):
            return "BLOCKED_WILD_OUTER_ENTRY_CONFIRMATION_INVALID"
        if is_confirmed_outer_entry or is_relaxed_ma_entry or len(closed) >= 15:
            ma_gate_problem = ma5_ma15_entry_gate_problem(
                frame,
                normalized_side,
                quote=quote,
                entry_confirmation=(
                    entry_confirmation if (is_confirmed_outer_entry or is_relaxed_ma_entry) else None
                ),
                is_continuation_entry=(
                    is_continuation_entry
                    or (
                        is_relaxed_ma_entry
                        and entry_confirmation != "MA_CROSSOVER_WICK_FOLLOW_THROUGH"
                    )
                ),
                is_instant_breakout=(
                    entry_confirmation in (INSTANT_BREAKOUT_INSIDE, "INSTANT_BURST_BREAKOUT", "MID_LINE_BREAKDOWN", "MID_LINE_BREAKOUT")
                ),
                symbol=symbol,
            )
            if ma_gate_problem:
                return ma_gate_problem

        if is_confirmed_outer_entry and not is_relaxed_ma_entry:
            latest_row = frame.iloc[-1]
            try:
                latest_price = float(
                    quote if quote is not None
                    else latest_row.get("close", current["close"])
                )
                latest_upper = float(latest_row["kc_upper"])
                latest_lower = float(latest_row["kc_lower"])
            except (KeyError, TypeError, ValueError, OverflowError):
                return "BLOCKED_WILD_OUTER_QUOTE_INVALID"
            if not all(
                math.isfinite(value) and value > 0
                for value in (latest_price, latest_upper, latest_lower)
            ) or latest_upper <= latest_lower:
                return "BLOCKED_WILD_OUTER_QUOTE_INVALID"
            if (
                normalized_side == "LONG" and latest_price <= latest_upper
            ) or (
                normalized_side == "SHORT" and latest_price >= latest_lower
            ):
                return "BLOCKED_WILD_OUTER_QUOTE_RETURNED_INSIDE_KC"
            return None

        trend = resolve_kc_trend(frame)
        if normalized_side == "LONG":
            previous_ma5 = float(previous["ma5"])
            previous_ma15 = float(previous["ma15"])
            if not all(
                math.isfinite(value) and value > 0
                for value in (previous_ma5, previous_ma15)
            ):
                return "BLOCKED_FINAL_TREND_DATA_INVALID"
            if trend != "UP":
                if not (is_relaxed_ma_entry or is_confirmed_outer_entry) or trend == "DOWN":
                    return "BLOCKED_LONG_KC_NOT_UP"
            if (
                entry_confirmation == "MA_CROSSOVER"
                and previous_ma5 > previous_ma15
                and entry_confirmation != "MA_CROSSOVER_WICK_FOLLOW_THROUGH"
                and not is_live_big_trigger
                and not is_continuation_entry
            ):
                return "BLOCKED_LONG_MA5_GOLDEN_CROSS_NOT_FRESH"
            current_row = frame.iloc[-1]
            current_middle = float(current_row.get("kc_middle", kc_middle))
            current_price = float(
                quote if quote is not None else current_row.get("close", 0.0)
            )
            if (not math.isfinite(current_middle) or current_middle <= 0
                    or not math.isfinite(current_price) or current_price <= 0):
                return "BLOCKED_LONG_KC_PRICE_DATA_INVALID"
            if current_price < current_middle:
                return "BLOCKED_LONG_PRICE_BELOW_KC_MIDDLE"
        else:
            if trend != "DOWN":
                if not (is_relaxed_ma_entry or is_confirmed_outer_entry) or trend == "UP":
                    return "BLOCKED_SHORT_KC_NOT_DOWN"

            latest_row = frame.iloc[-1]
            live_bar = (
                "is_closed" in frame
                and not bool(latest_row.get("is_closed", True))
            )
            try:
                atr = float(current["atr"])
                candle_open = float(
                    latest_row["open"] if live_bar else current["open"]
                )
                candle_price = float(
                    quote if live_bar and quote is not None
                    else latest_row.get("close", current["close"])
                    if live_bar
                    else current["close"]
                )
            except (KeyError, TypeError, ValueError, OverflowError):
                return "BLOCKED_SHORT_REVERSAL_DATA_INVALID"
            if not all(
                math.isfinite(value) and value > 0
                for value in (atr, candle_open, candle_price)
            ):
                return "BLOCKED_SHORT_REVERSAL_DATA_INVALID"

            from core.config import PIVOT_STRONG_BODY_ATR_MULT

            if (
                candle_price > candle_open
                and candle_price - candle_open
                >= PIVOT_STRONG_BODY_ATR_MULT * atr
            ):
                return "BLOCKED_SHORT_BULLISH_IMPULSE"

            live_ma5 = latest_row.get("ma5", latest_row.get("_wild_ma5"))
            if live_bar and live_ma5 is not None:
                try:
                    live_ma5 = float(live_ma5)
                except (TypeError, ValueError, OverflowError):
                    return "BLOCKED_SHORT_REVERSAL_DATA_INVALID"
                if math.isnan(live_ma5):
                    live_ma5 = None
                elif not math.isfinite(live_ma5) or live_ma5 <= 0:
                    return "BLOCKED_SHORT_REVERSAL_DATA_INVALID"
                if live_ma5 is not None and live_ma5 > ma5:
                    return "BLOCKED_SHORT_LIVE_MA5_TURNING_UP"

            prior_close = float(previous["close"])
            live_open = float(latest_row.get("open", current["open"]))
            current_price = float(
                quote if quote is not None else latest_row.get("close", current["close"])
            )
            if not all(
                math.isfinite(value) and value > 0
                for value in (prior_close, live_open, current_price)
            ):
                return "BLOCKED_SHORT_REVERSAL_DATA_INVALID"
            for average in (ma5, ma15):
                crossed_up_from_below = (
                    prior_close <= average < current_price
                    or (live_bar and live_open <= average < current_price)
                )
                if crossed_up_from_below:
                    return "BLOCKED_SHORT_PRICE_CROSSED_UP_MA"
        return None
    except (AttributeError, IndexError, KeyError, TypeError, ValueError, OverflowError):
        return "BLOCKED_FINAL_TREND_DATA_INVALID"


def require_final_trend_alignment(
    frame, side, symbol, quote=None, *, entry_confirmation=None,
):
    from core.symbol_aliases import is_auto_entry_symbol

    if not is_auto_entry_symbol(symbol):
        return
    problem = final_trend_alignment_problem(
        frame,
        side,
        quote=quote,
        entry_confirmation=entry_confirmation,
        symbol=symbol,
    )
    if problem:
        raise ValueError("[FORBIDDEN_ENTRY] " + problem)


def require_long_entry_gate(frame, side, symbol, quote=None):
    if str(side or "").upper() != "LONG":
        return
    from core.symbol_aliases import is_auto_entry_symbol

    if not is_auto_entry_symbol(symbol):
        return
    problem = final_trend_alignment_problem(frame, "LONG", quote=quote)
    if problem:
        raise ValueError("[FORBIDDEN_ENTRY] " + problem)


def require_macro_candle_structure(
    frame,
    side,
    quote,
    symbol,
    *,
    entry_pattern,
    structure_confirmation=None,
    structure_confirmed=False,
    channel_expanding=False,
    ignore_directional_entry_kc_location=False,
    strict=False,
):
    from core.gates.macro_candle_structure_gate import MacroCandleStructureGate
    from core.services.candle_data import closed_entry_candles

    try:
        closed = closed_entry_candles(frame)
        current = frame.iloc[-1] if not bool(frame.iloc[-1].get("is_closed", True)) else closed.iloc[-1]
        bar = {
            "open": float(current["open"]),
            "high": max(float(current["high"]), float(quote)),
            "low": min(float(current["low"]), float(quote)),
            "close": float(quote),
        }
        indicators = {
            "kc_upper": float(current["kc_upper"]),
            "kc_lower": float(current["kc_lower"]),
            "kc_middle": float(current["kc_middle"]),
            "ma15": float(current["ma15"]),
            "atr": float(current["atr"]),
        }
        allowed, reason = MacroCandleStructureGate(max_bias_atr=1.2).can_open(
            side,
            bar,
            indicators,
            symbol=None if strict else symbol,
            entry_pattern=entry_pattern,
            structure_confirmation=structure_confirmation,
            structure_confirmed=structure_confirmed,
            channel_expanding=channel_expanding,
            ignore_directional_entry_kc_location=ignore_directional_entry_kc_location,
        )
    except (AttributeError, IndexError, KeyError, TypeError, ValueError, OverflowError) as exc:
        raise ValueError(
            "[FORBIDDEN_ENTRY] MACRO_CANDLE_STRUCTURE_DATA_INVALID"
        ) from exc
    if not allowed:
        raise ValueError("[FORBIDDEN_ENTRY] MACRO_CANDLE_STRUCTURE_GATE: " + reason)


async def validate_account_entry(account, symbol, side, context):
    context = context if isinstance(context, dict) else {}
    source_name = str(context.get("source") or "").upper()
    initial_meta = context.get("meta")
    initial_meta = initial_meta if isinstance(initial_meta, dict) else {}
    lobster_entry_authority_hint = str(
        context.get("entry_authority")
        or initial_meta.get("entry_authority")
        or ""
    ).upper()
    if lobster_entry_authority_hint == "WAIT":
        from core.services.post_exit_reentry_guard import (
            same_1m_exit_lock_problem,
        )
        wait_frame = None
        for key in ("raw_df", "entry_gate_frame", "frame"):
            wait_frame = context.get(key)
            if wait_frame is None:
                wait_frame = initial_meta.get(key)
            if wait_frame is not None:
                break
        if wait_frame is None:
            wait_frame = getattr(account, "_channel_exit_frames", {}).get(symbol)
        wait_quote_timestamp = (
            context.get("quote_timestamp")
            or context.get("quote_timestamp_ms")
            or initial_meta.get("quote_timestamp")
            or initial_meta.get("quote_timestamp_ms")
        )
        wait_lock_problem = same_1m_exit_lock_problem(
            account, symbol, wait_frame, now_ms=wait_quote_timestamp,
        )
        if wait_lock_problem:
            raise ValueError("[FORBIDDEN_ENTRY] " + wait_lock_problem)
    manual_entry_hint = (
        context.get("manual_entry") in (True, "true", "TRUE")
        or context.get("is_manual") in (True, "true", "TRUE")
        or initial_meta.get("manual_entry") in (True, "true", "TRUE")
        or initial_meta.get("is_manual") in (True, "true", "TRUE")
        or source_name == "MANUAL"
        or str(initial_meta.get("source") or "").upper() == "MANUAL"
        or lobster_entry_authority_hint == "MANUAL"
    )
    from core.services.lobster_5m_policy import lobster_5m_policy_enabled
    if (
        lobster_5m_policy_enabled(symbol)
        and lobster_entry_authority_hint != "WAIT"
        and not manual_entry_hint
    ):
        frame_1m = None
        for key in ("raw_df", "entry_gate_frame", "frame"):
            frame_1m = context.get(key)
            if frame_1m is None:
                frame_1m = initial_meta.get(key)
            if frame_1m is not None:
                break
        if frame_1m is None:
            frame_1m = getattr(account, "_channel_exit_frames", {}).get(symbol)
        frame_attrs = getattr(frame_1m, "attrs", {}) or {}
        frame_5m = context.get("frame_5m")
        if frame_5m is None:
            frame_5m = initial_meta.get("frame_5m")
        if frame_5m is None and isinstance(frame_attrs, dict):
            frame_5m = frame_attrs.get("df_5m")
        quote_timestamp = (
            context.get("quote_timestamp")
            or context.get("quote_timestamp_ms")
            or initial_meta.get("quote_timestamp")
            or initial_meta.get("quote_timestamp_ms")
        )
        from core.services.post_exit_reentry_guard import (
            lobster_auto_entry_reentry_problem,
        )
        reentry_problem = lobster_auto_entry_reentry_problem(
            account,
            symbol,
            str(getattr(side, "value", side) or "").upper(),
            frame_1m,
            frame_5m,
            now_ms=quote_timestamp,
        )
        if reentry_problem:
            raise ValueError("[FORBIDDEN_ENTRY] " + reentry_problem)
    if (
        not context.get("entry_method_authority")
        and source_name in {"", "TEST", "NORMAL", "MANUAL", "PAPER", "PAPER_ACCOUNT"}
        and lobster_entry_authority_hint != "LOBSTER_5M_EMA7_3M1M_KC_MIDLINE"
    ):
        entry_gate_quote = context.get("entry_gate_quote")
        return {
            "type": "DIRECT_ACCOUNT_SIMULATION",
            "side": side,
            "entry_mode": "DIRECT",
            "entry_phase": "DIRECT_ACCOUNT_SIMULATION",
            "price": float(entry_gate_quote) if entry_gate_quote is not None else 0.0,
        }
    from core.symbol_aliases import is_auto_entry_symbol
    if not is_auto_entry_symbol(symbol):
        raise ValueError(
            "[FORBIDDEN_ENTRY] AUTOMATIC_ENTRY_SYMBOL_DISABLED: "
            + str(symbol)
        )
    from core.services.entry_methods import (
        ENTRY_METHODS,
        KC_BEARISH_PULLBACK_RESUMPTION,
        KC_DUAL_TREND_LOCATION,
        KC_OUTER_PIVOT_REVERSAL,
        THREE_BAR_PIVOT_REVERSAL,
        KC_TWO_BAR_BREAKOUT,
        KC_EARLY_MIDLINE_BREAK,
        MEME_GATE_ENTRY,
        MA5_MA15_CROSS,
        MTF_KC_STATE_MACHINE,
        POST_CLOSE_KC_REENTRY,
        revalidate_entry_method,
    )
    method = context.get("entry_method_authority")
    dual_trend_flip = (
        method == KC_DUAL_TREND_LOCATION
        and context.get("entry_method_allow_same_bar_after_close") is True
        and context.get("is_flip") is True
        and context.get("trigger") == "TRIGGER_DUAL_TREND_REVERSAL"
    )
    if dual_trend_flip:
        entry_state = getattr(account, "entry_filter_last", None)
        tickets = (
            entry_state.get("dual_trend_reversal_pending")
            if isinstance(entry_state, dict) else None
        )
        ticket = tickets.get(symbol) if isinstance(tickets, dict) else None
        source_position = ticket.get("source_position") if isinstance(ticket, dict) else None
        source_side = (
            str(source_position.get("side") or "").upper()
            if isinstance(source_position, dict) else ""
        )
        exit_reason = str(ticket.get("exit_reason") or "") if isinstance(ticket, dict) else ""
        actual_close = getattr(account, "last_closed_at", {}).get(symbol)
        from core.services.exits.authorized_position_exit import is_dual_trend_emergency_exit
        if (
            not isinstance(ticket, dict)
            or not exit_reason
            or is_dual_trend_emergency_exit(exit_reason)
            or source_side not in ("LONG", "SHORT")
            or source_side == str(side).upper()
            or actual_close is None
        ):
            raise ValueError("[FORBIDDEN_ENTRY] DUAL_TREND_FLIP_TICKET_INVALID")
    from core.config import is_entry_disabled
    if is_entry_disabled(symbol):
        raise ValueError("[FORBIDDEN_ENTRY] ENTRY_DISABLED_SYMBOL: " + symbol)
    context = context if isinstance(context, dict) else {}
    context_meta = context.get("meta")
    lobster_context = context_meta if isinstance(context_meta, dict) else context
    from core.services.lobster_5m_policy import (
        lobster_5m_policy_enabled,
        lobster_last_entry_5m_bar_ms,
        lobster_quote_timestamp_is_fresh,
        lobster_5m_state_entry_authorized,
    )
    lobster_entry_authority = str(
        lobster_context.get("entry_authority")
        or context.get("entry_authority")
        or "",
    ).upper()
    if (
        lobster_5m_policy_enabled(symbol)
        and lobster_entry_authority == "LOBSTER_5M_EMA7_3M1M_KC_MIDLINE"
    ):
        normalized_side = str(getattr(side, "value", side) or "").upper()
        if normalized_side not in ("LONG", "SHORT"):
            raise ValueError("[FORBIDDEN_ENTRY] LOBSTER_5M_INVALID_SIDE")
        if (
            symbol in getattr(account, "positions", {})
            or symbol in getattr(account, "closing_lock", set())
            or symbol in getattr(account, "pending_limit_orders", {})
        ):
            raise ValueError("[FORBIDDEN_ENTRY] LOBSTER_5M_ACCOUNT_STATE_BLOCK")
        if (
            getattr(account, "system_emergency_halt", False)
            or getattr(account, "is_halted", False)
            or getattr(account, "manual_review", False)
            or getattr(account, "reconciliation_required", False)
        ):
            raise ValueError("[FORBIDDEN_ENTRY] LOBSTER_5M_ACCOUNT_HALTED")
        frame_1m = None
        for key in ("raw_df", "entry_gate_frame", "frame"):
            candidate = lobster_context.get(key)
            if candidate is not None:
                frame_1m = candidate
                break
        if frame_1m is None:
            frame_1m = getattr(account, "_channel_exit_frames", {}).get(symbol)
        frame_3m = lobster_context.get("frame_3m")
        if frame_3m is None:
            cached_3m = getattr(account, "_macro_trend_frame_3m", {})
            frame_3m = cached_3m.get(symbol) if isinstance(cached_3m, dict) else None
        frame_5m = lobster_context.get("frame_5m")
        if frame_5m is None:
            frame_5m = context.get("frame_5m")
        if frame_5m is None:
            frame_attrs = getattr(frame_1m, "attrs", {}) or {}
            frame_5m = frame_attrs.get("df_5m") if isinstance(frame_attrs, dict) else None
        supplied = (
            lobster_context.get("lobster_3m1m_state_entry")
            or lobster_context.get("lobster_5m_state_entry")
            or context.get("lobster_3m1m_state_entry")
            or context.get("lobster_5m_state_entry")
        )
        try:
            price = float(
                context.get("entry_gate_quote")
                or lobster_context.get("entry_gate_quote")
                or context.get("quote_price")
                or lobster_context.get("quote_price")
                or 0.0
            )
        except (TypeError, ValueError, OverflowError):
            price = 0.0
        quote_timestamp = (
            lobster_context.get("quote_timestamp")
            or context.get("quote_timestamp")
            or lobster_context.get("quote_timestamp_ms")
            or context.get("quote_timestamp_ms")
        )
        if (
            not isinstance(supplied, dict)
            or not math.isfinite(price)
            or price <= 0
            or not lobster_quote_timestamp_is_fresh(quote_timestamp)
            or not lobster_5m_state_entry_authorized(
                supplied,
                normalized_side,
                frame_1m=frame_1m,
                frame_3m=frame_3m,
                frame_5m=frame_5m,
                quote=price,
                quote_timestamp=quote_timestamp,
                last_entry_5m_bar_ms=lobster_last_entry_5m_bar_ms(
                    account, symbol,
                ),
                symbol=symbol,
            )
        ):
            raise ValueError("[FORBIDDEN_ENTRY] LOBSTER_5M_FINAL_REVALIDATION_FAILED")
        logger.info(
            "LOBSTER_5M_ENTRY_FIREWALL_PASS symbol=%s side=%s bar=%s",
            symbol, side, supplied.get("candle_bar_id"),
        )
        return {
            "type": lobster_entry_authority,
            "side": normalized_side,
            "entry_mode": "CHANNEL_SWING",
            "entry_phase": lobster_entry_authority,
            "confirmation_bar_id": supplied.get("candle_bar_id"),
            "entry_atr": supplied.get("atr"),
            "price": price,
        }
    from core.symbol_aliases import is_meme_breakout_symbol
    fresh_meme_frame = None
    if is_meme_breakout_symbol(symbol) and context.get("entry_authority") != "WAIT":
        from core.gates.master_gate_funnel import evaluate_meme_entry_frame
        provider = getattr(account, "entry_frame_provider", None)
        if not callable(provider):
            raise ValueError("[FORBIDDEN_ENTRY] MEME_GATE_FRESH_DATA_REQUIRED")
        fresh_meme_frame = provider(symbol)
        if hasattr(fresh_meme_frame, "__await__"):
            fresh_meme_frame = await fresh_meme_frame
        import pandas as pd
        if not isinstance(fresh_meme_frame, pd.DataFrame) or fresh_meme_frame.empty:
            # Thin meme books can stall the WS/REST settlement re-read. Reuse the
            # scan's settlement-verified frame; the gate still enforces its age.
            scanned = context.get("entry_gate_frame")
            current_minute_ms = math.floor(time.time() / 60) * 60_000
            try:
                from core.services.candle_data import closed_entry_candles
                scanned_closed = (
                    closed_entry_candles(scanned)
                    if isinstance(scanned, pd.DataFrame) and not scanned.empty else None
                )
                same_bar = (
                    scanned_closed is not None and not scanned_closed.empty
                    and float(scanned_closed.iloc[-1]["timestamp"]) == current_minute_ms - 60_000
                )
            except (KeyError, TypeError, ValueError):
                same_bar = False
            if same_bar and scanned.attrs.get("entry_finality_verified") is True:
                logger.warning(
                    "MEME_GATE_FRESH_FRAME_FALLBACK symbol=%s side=%s", symbol, side,
                )
                fresh_meme_frame = scanned
            else:
                raise ValueError("[FORBIDDEN_ENTRY] MEME_GATE_FRESH_FRAME_UNAVAILABLE")
        pv_bypass_meme_kc_lock = False
        if context.get("is_peak_valley_inflection") or context.get("is_pv_flip"):
            from core.services.low_latency_entry import evaluate_peak_valley_inflection_entry
            pv_res = evaluate_peak_valley_inflection_entry(
                fresh_meme_frame,
                live_price=context.get("entry_gate_quote"),
                symbol=symbol,
                require_directional_candle=True,
            )
            pv_bypass_meme_kc_lock = (pv_res.get("action") == f"OPEN_{side}" and not pv_res.get("is_consolidation"))
            if not pv_bypass_meme_kc_lock and context.get("is_pv_flip"):
                from core.services.low_latency_exit import verify_pv_flip_entry_authority
                pv_bypass_meme_kc_lock = verify_pv_flip_entry_authority(
                    fresh_meme_frame,
                    side=side,
                    live_price=float(context.get("entry_gate_quote") or 0.0),
                    context=context,
                    symbol=symbol,
                )
        if not pv_bypass_meme_kc_lock and method != MTF_KC_STATE_MACHINE:
            meme_gate = evaluate_meme_entry_frame(
                fresh_meme_frame, symbol, side, context.get("entry_gate_quote"),
                last_closed_at=(
                    None if dual_trend_flip
                    else getattr(account, "last_closed_at", {}).get(symbol)
                ),
                macro_trend=context.get("macro_trend"),
                allow_kc_location_override=method == KC_DUAL_TREND_LOCATION,
                allow_bearish_pullback_override=(
                    method == KC_BEARISH_PULLBACK_RESUMPTION
                ),
            )
            if not meme_gate.can_execute:
                raise ValueError("[FORBIDDEN_ENTRY] " + meme_gate.reason)
    if method in ENTRY_METHODS and context.get("entry_authority") != "WAIT":
        firewall_authority = (
            "KC_OUTER_PIVOT" if method in (KC_OUTER_PIVOT_REVERSAL, THREE_BAR_PIVOT_REVERSAL) else method
        )
        if (
            side not in ("LONG", "SHORT")
            or symbol in getattr(account, "positions", {})
            or symbol in getattr(account, "closing_lock", set())
            or symbol in getattr(account, "pending_limit_orders", {})
        ):
            raise ValueError(f"[FORBIDDEN_ENTRY] {firewall_authority}_ACCOUNT_STATE_BLOCK")
        provider = getattr(account, "entry_frame_provider", None)
        if not callable(provider):
            raise ValueError(f"[FORBIDDEN_ENTRY] {firewall_authority}_FRESH_DATA_REQUIRED")
        actual_close = getattr(account, "last_closed_at", {}).get(symbol)
        if actual_close is not None:
            try:
                claimed_close = float(context.get("entry_method_last_exit_timestamp"))
                actual_close = float(actual_close)
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError(f"[FORBIDDEN_ENTRY] {firewall_authority}_CLOSE_IDENTITY_INVALID") from exc
            if not (
                math.isfinite(actual_close) and math.isfinite(claimed_close)
                and actual_close > 0 and claimed_close >= actual_close
            ):
                raise ValueError(f"[FORBIDDEN_ENTRY] {firewall_authority}_PREVIOUS_CLOSE_CHANGED")
        fresh_frame = fresh_meme_frame if fresh_meme_frame is not None else provider(symbol)
        if hasattr(fresh_frame, "__await__"):
            fresh_frame = await fresh_frame
        if str(context.get("entry_authority") or "").upper() != "WAIT":
            import pandas as pd

            def cached_htf_frame(context_key, cache_name):
                supplied = context.get(context_key)
                if isinstance(supplied, pd.DataFrame) and not supplied.empty:
                    return supplied
                cache = getattr(account, cache_name, None)
                cached = cache.get(symbol) if isinstance(cache, dict) else None
                return cached if isinstance(cached, pd.DataFrame) and not cached.empty else None

            frame_5m = cached_htf_frame("frame_5m", "_macro_trend_frame_5m")
            frame_15m = cached_htf_frame("frame_15m", "_macro_trend_frame_15m")
            from core.gates.htf_trend_lock import validate_htf_entry_trend

            htf_allowed, htf_reason, _ = validate_htf_entry_trend(
                fresh_frame,
                side,
                frame_5m=frame_5m,
                frame_15m=frame_15m,
            )
            if not htf_allowed:
                raise ValueError(
                    "[FORBIDDEN_ENTRY] HTF_CYCLE_START_REVALIDATION: "
                    + htf_reason
                )
        method_quote = context.get("entry_gate_quote")
        if method in (KC_TWO_BAR_BREAKOUT, MTF_KC_STATE_MACHINE):
            quote_provider = getattr(account, "wait_quote_provider", None)
            if not callable(quote_provider):
                raise ValueError(
                    f"[FORBIDDEN_ENTRY] {firewall_authority}_LIVE_QUOTE_PROVIDER_REQUIRED"
                )
            try:
                quote_snapshot = quote_provider(symbol)
                method_quote = float(quote_snapshot["price"])
                observed_at = float(quote_snapshot["observed_at"])
                from core.config import WATCHDOG_MAX_TIMEOUT_SECONDS
                quote_fresh = (
                    math.isfinite(method_quote)
                    and method_quote > 0
                    and math.isfinite(observed_at)
                    and 0 <= time.monotonic() - observed_at
                    <= WATCHDOG_MAX_TIMEOUT_SECONDS
                )
            except (KeyError, TypeError, ValueError, OverflowError) as exc:
                raise ValueError(
                    f"[FORBIDDEN_ENTRY] {firewall_authority}_LIVE_QUOTE_INVALID"
                ) from exc
            if not quote_fresh:
                raise ValueError(
                    f"[FORBIDDEN_ENTRY] {firewall_authority}_LIVE_QUOTE_STALE"
                )
            context["entry_gate_quote"] = method_quote
        if method == MTF_KC_STATE_MACHINE:
            if (
                not isinstance(fresh_frame, pd.DataFrame)
                or fresh_frame.empty
                or fresh_frame.attrs.get("entry_finality_verified") is not True
                or fresh_frame.attrs.get("timeframe_ms") != 60_000
            ):
                raise ValueError("[FORBIDDEN_ENTRY] MTF_KC_FRESH_FRAME_UNVERIFIED")
            from core.services.mtf_kc_state_machine import (
                close_in_current_live_1m_bar,
                mtf_cycle_reverse_reentry_ticket_valid,
            )

            same_bar_close = close_in_current_live_1m_bar(fresh_frame, actual_close)
            if same_bar_close is None:
                raise ValueError("[FORBIDDEN_ENTRY] MTF_KC_CLOSE_BAR_ID_INVALID")
            same_bar_reverse = (
                context.get("entry_method_allow_same_bar_after_close") is True
                and context.get("mtf_cycle_reverse_after_close") is True
                and mtf_cycle_reverse_reentry_ticket_valid(
                    account, symbol, side, fresh_frame,
                )
            )
            if same_bar_close and not same_bar_reverse:
                raise ValueError(
                    "[FORBIDDEN_ENTRY] MTF_KC_REENTRY_AFTER_CLOSE_SAME_1M_BAR"
                )
            context["entry_gate_frame"] = fresh_frame
        allowed, reason = revalidate_entry_method(
            fresh_frame, symbol=symbol, side=side,
            quote=method_quote, context=context,
            final_submission=True,
        )
        if not allowed:
            raise ValueError(f"[FORBIDDEN_ENTRY] {firewall_authority}_REVALIDATION: " + reason)
        if method == KC_TWO_BAR_BREAKOUT:
            signal_code = str(context.get("entry_signal_code") or "")
            if signal_code != f"KC_2BAR_CONFIRM_{side}":
                raise ValueError(
                    "[FORBIDDEN_ENTRY] KC_TWO_BAR_BREAKOUT_SIGNAL_SIDE_MISMATCH"
                )
            final_decision = evaluate_entry_contract(
                fresh_frame,
                price=method_quote,
                code=signal_code,
                account=account,
                symbol=symbol,
            )
            if final_decision is None or final_decision.get("side") != side:
                raise ValueError(
                    "[FORBIDDEN_ENTRY] KC_TWO_BAR_BREAKOUT_LATEST_MARKET_REVALIDATION_FAILED"
                )
        if method == MTF_KC_STATE_MACHINE:
            from core.services.mtf_kc_state_machine import evaluate_mtf_entry

            final_evaluation = evaluate_mtf_entry(
                fresh_frame,
                context.get("frame_15m"),
                quote=method_quote,
                side=side,
                pending_candidate=context.get("mtf_pending_candidate"),
            )
            if not final_evaluation.get("allowed"):
                raise ValueError(
                    "[FORBIDDEN_ENTRY] MTF_KC_FINAL_REVALIDATION: "
                    + str(final_evaluation.get("reason"))
                )
            breakout_entry = (
                final_evaluation.get("reason") == "MTF_KC_BREAKOUT_ENTRY"
            )
            from core.gates.macro_candle_structure_gate import (
                MTF_KC_DIRECTIONAL_ENTRY,
            )
            require_macro_candle_structure(
                fresh_frame,
                side,
                method_quote,
                symbol,
                entry_pattern="BREAKOUT" if breakout_entry else "CONTINUATION",
                structure_confirmation=(
                    "KC_OUTER_BREAKOUT" if breakout_entry
                    else MTF_KC_DIRECTIONAL_ENTRY
                ),
                structure_confirmed=True,
                channel_expanding=breakout_entry,
                strict=True,
            )
            logger.info(
                "MTF_KC_PREORDER_PASS symbol=%s side=%s price=%s open=%s",
                symbol, side, method_quote, final_evaluation["open"],
            )
            return {
                "type": method,
                "side": side,
                "entry_mode": "WILD_SWING",
                "entry_phase": method,
                "confirmation_bar_id": context["entry_method_bar_id"],
                "price": float(method_quote),
                "entry_atr": float(final_evaluation["ltf_atr"]),
                "mtf_evaluation": final_evaluation,
            }
        logger.info(
            "%s_FIREWALL_PASS symbol=%s side=%s event=%s",
            firewall_authority, symbol, side, context.get("entry_method_event_id"),
        )
        return {
            "type": method, "side": side,
            "entry_mode": "WILD_SWING", "entry_phase": method,
            "confirmation_bar_id": context["entry_method_bar_id"],
            "price": float(method_quote),
            **(
                {"pending_signal_id": final_decision["pending_signal_id"]}
                if method == KC_TWO_BAR_BREAKOUT
                else {}
            ),
        }

    def finite_bar_id(value):
        try:
            parsed = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        return parsed if math.isfinite(parsed) else None

    if context.get("entry_authority") == "KC2BAR":
        if (
            str(context.get("entry_mode") or "").upper() != "CHANNEL_SWING"
            or context.get("source") != "KC2BAR_1M"
            or side not in ("LONG", "SHORT")
        ):
            raise ValueError("[FORBIDDEN_ENTRY] KC2BAR_AUTHORITY_CONTEXT_INVALID")
        signal = context.get("kc2bar_signal")
        claim_id = str(context.get("entry_authority_claim_id") or "")
        client_order_id = str(context.get("entry_client_order_id") or "")
        if (
            not isinstance(signal, dict)
            or signal.get("side") != side
            or signal.get("type") != f"KC_2BAR_CONFIRM_{side}"
            or signal.get("entry_phase") != "KC_2BAR_CLOSED_CONFIRM"
            or not claim_id
            or not client_order_id
            or context.get("kc2bar_signal_id") != claim_id
            or client_order_id != "KC2BAR" + claim_id[:30]
            or context.get("position_uuid")
            != WaitEntryAuthority.position_uuid_for_trigger(claim_id)
        ):
            raise ValueError("[FORBIDDEN_ENTRY] KC2BAR_SIGNAL_IDENTITY_INVALID")
        expected_signal_id = hashlib.sha256(
            (
                f"KC2BAR|{WaitEntryAuthority.canonical_symbol(symbol)}|{side}|"
                f"{signal.get('breakout_bar_id')}|"
                f"{signal.get('pair_confirmation_bar_id')}|"
                f"{signal.get('confirmation_bar_id')}"
            ).encode("utf-8"),
        ).hexdigest()
        if expected_signal_id != claim_id:
            raise ValueError("[FORBIDDEN_ENTRY] KC2BAR_SIGNAL_IDENTITY_INVALID")
        if (
            symbol in getattr(account, "positions", {})
            or symbol in getattr(account, "closing_lock", set())
            or symbol in getattr(account, "pending_limit_orders", {})
        ):
            raise ValueError("[FORBIDDEN_ENTRY] KC2BAR_ACCOUNT_STATE_BLOCK")
        authority = getattr(account, "wait_entry_authority", None)
        provider = getattr(account, "entry_frame_provider", None)
        quote_provider = getattr(account, "wait_quote_provider", None)
        if (
            authority is None
            or not callable(provider)
            or not callable(quote_provider)
        ):
            raise ValueError("[FORBIDDEN_ENTRY] KC2BAR_REVALIDATION_PROVIDER_MISSING")
        if hasattr(account, "last_sync_at"):
            try:
                await account.refresh(force=True)
            except Exception as exc:
                raise ValueError(
                    "[FORBIDDEN_ENTRY] KC2BAR_POSITION_RECONCILIATION_FAILED"
                ) from exc
            if (
                symbol in getattr(account, "positions", {})
                or symbol in getattr(account, "closing_lock", set())
                or symbol in getattr(account, "pending_limit_orders", {})
            ):
                raise ValueError("[FORBIDDEN_ENTRY] KC2BAR_ACCOUNT_STATE_BLOCK")
        try:
            fresh_frame = await provider(symbol)
        except Exception as exc:
            raise ValueError(
                "[FORBIDDEN_ENTRY] KC2BAR_MARKET_DATA_REFRESH_FAILED"
            ) from exc
        if (
            fresh_frame is None
            or fresh_frame.empty
            or not fresh_frame.attrs.get("entry_finality_verified")
            or fresh_frame.attrs.get("timeframe_ms") != 60_000
        ):
            raise ValueError("[FORBIDDEN_ENTRY] KC2BAR_UNVERIFIED_MARKET_DATA")
        try:
            quote_snapshot = quote_provider(symbol)
            quote = float(quote_snapshot["price"])
            observed_at = float(quote_snapshot["observed_at"])
            from core.config import WATCHDOG_MAX_TIMEOUT_SECONDS
            quote_fresh = (
                math.isfinite(quote)
                and quote > 0
                and math.isfinite(observed_at)
                and 0 <= time.monotonic() - observed_at
                <= WATCHDOG_MAX_TIMEOUT_SECONDS
            )
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            raise ValueError("[FORBIDDEN_ENTRY] KC2BAR_QUOTE_INVALID") from exc
        if not quote_fresh:
            raise ValueError("[FORBIDDEN_ENTRY] KC2BAR_QUOTE_STALE")
        require_final_trend_alignment(
            fresh_frame,
            side,
            symbol,
            quote=quote,
            entry_confirmation="CONFIRMED_2BAR_BREAKOUT",
        )

        code = f"KC_2BAR_CONFIRM_{side}"
        decision = evaluate_entry_contract(
            fresh_frame,
            price=quote,
            code=code,
            account=account,
            symbol=symbol,
        )
        try:
            breakout_bar_id = int(float(decision["breakout_bar_id"]))
            confirmation_bar_id = int(float(decision["pair_confirmation_bar_id"]))
            live_bar_id = int(float(decision["confirmation_bar_id"]))
            signal_id = hashlib.sha256(
                (
                    f"KC2BAR|{WaitEntryAuthority.canonical_symbol(symbol)}|{side}|{breakout_bar_id}|"
                    f"{confirmation_bar_id}|{live_bar_id}"
                ).encode("utf-8"),
            ).hexdigest()
        except (KeyError, TypeError, ValueError, OverflowError):
            raise ValueError("[FORBIDDEN_ENTRY] KC2BAR_SIGNAL_STALE_OR_INVALID")
        position_verified = isinstance(getattr(account, "positions", None), dict)
        if hasattr(account, "last_sync_at"):
            position_verified = (
                position_verified
                and time.time() - float(account.last_sync_at) <= 5.0
            )
        if (
            not isinstance(decision, dict)
            or decision.get("action") != "ENTER"
            or decision.get("side") != side
            or decision.get("type") != code
            or decision.get("entry_phase") != "KC_2BAR_CLOSED_CONFIRM"
            or signal_id != claim_id
            or breakout_bar_id != int(signal["breakout_bar_id"])
            or confirmation_bar_id != int(signal["pair_confirmation_bar_id"])
            or live_bar_id != int(signal["confirmation_bar_id"])
            or not authority.is_external_claim_valid(
                claim_id,
                symbol,
                side,
                live_bar_id,
                breakout_bar_id,
                client_order_id,
            )
            or authority.has_unknown_claims(except_trigger_id=claim_id)
            or not position_verified
        ):
            raise ValueError("[FORBIDDEN_ENTRY] KC2BAR_SIGNAL_STALE_OR_INVALID")
        require_macro_candle_structure(
            fresh_frame,
            side,
            quote,
            symbol,
            entry_pattern="BREAKOUT",
            structure_confirmation="KC_OUTER_BREAKOUT",
            channel_expanding=True,
        )
        logger.info(
            "KC2BAR_ENTRY_FIREWALL_PASS symbol=%s side=%s trigger=%s",
            symbol, side, claim_id,
        )
        return {
            **decision,
            "side": side,
            "entry_mode": "CHANNEL_SWING",
            "price": quote,
            "entry_atr": float(decision["entry_atr"]),
        }

    if context.get("entry_authority") == "WAIT":
        if (
            str(context.get("entry_mode") or "").upper() != "CHANNEL_SWING"
            or context.get("source") != "WAIT_1M"
            or side not in ("LONG", "SHORT")
        ):
            raise ValueError("[FORBIDDEN_ENTRY] WAIT_AUTHORITY_CONTEXT_INVALID")
        trigger = context.get("wait_trigger")
        trigger_id = str(context.get("wait_trigger_id") or "")
        authority = getattr(account, "wait_entry_authority", None)
        if authority is None:
            raise ValueError("[FORBIDDEN_ENTRY] WAIT_REVALIDATION_PROVIDER_MISSING")
        if (
            not isinstance(trigger, dict)
            or trigger.get("trigger_id") != trigger_id
            or trigger.get("symbol") != symbol
            or trigger.get("side") != side
            or not trigger_id
            or context.get("wait_client_order_id") != "WAIT" + trigger_id[:32]
            or context.get("entry_authority_claim_id") != trigger_id
            or context.get("entry_client_order_id")
            != context.get("wait_client_order_id")
            or trigger.get("position_uuid")
            != authority.position_uuid_for_trigger(trigger_id)
            or context.get("position_uuid")
            != authority.position_uuid_for_trigger(trigger_id)
        ):
            raise ValueError("[FORBIDDEN_ENTRY] WAIT_TRIGGER_IDENTITY_INVALID")
        if (
            symbol in getattr(account, "positions", {})
            or symbol in getattr(account, "closing_lock", set())
            or symbol in getattr(account, "pending_limit_orders", {})
        ):
            raise ValueError("[FORBIDDEN_ENTRY] WAIT_ACCOUNT_STATE_BLOCK")
        provider = getattr(account, "entry_frame_provider", None)
        quote_provider = getattr(account, "wait_quote_provider", None)
        if authority is None or not callable(provider) or not callable(quote_provider):
            raise ValueError("[FORBIDDEN_ENTRY] WAIT_REVALIDATION_PROVIDER_MISSING")
        if hasattr(account, "last_sync_at"):
            try:
                await account.refresh(force=True)
            except Exception as exc:
                raise ValueError(
                    "[FORBIDDEN_ENTRY] WAIT_POSITION_RECONCILIATION_FAILED"
                ) from exc
            if (
                symbol in getattr(account, "positions", {})
                or symbol in getattr(account, "closing_lock", set())
                or symbol in getattr(account, "pending_limit_orders", {})
            ):
                raise ValueError("[FORBIDDEN_ENTRY] WAIT_ACCOUNT_STATE_BLOCK")
        try:
            fresh_frame = await provider(symbol)
        except Exception as exc:
            raise ValueError("[FORBIDDEN_ENTRY] WAIT_MARKET_DATA_REFRESH_FAILED") from exc
        if (
            fresh_frame is None
            or fresh_frame.empty
            or not fresh_frame.attrs.get("entry_finality_verified")
            or fresh_frame.attrs.get("timeframe_ms") != 60_000
        ):
            raise ValueError("[FORBIDDEN_ENTRY] WAIT_UNVERIFIED_MARKET_DATA")
        from core.services.candle_data import closed_entry_candles

        closed = closed_entry_candles(fresh_frame)
        if closed.empty or len(closed) < 2 or "is_closed" not in fresh_frame:
            raise ValueError("[FORBIDDEN_ENTRY] WAIT_CLOSED_CANDLES_INVALID")
        live_row = fresh_frame.iloc[-1]
        if bool(live_row.get("is_closed", True)):
            raise ValueError("[FORBIDDEN_ENTRY] WAIT_LIVE_CANDLE_MISSING")
        required = ("timestamp", "open", "high", "low", "close", "atr")
        if any(field not in closed or field not in fresh_frame for field in required):
            raise ValueError("[FORBIDDEN_ENTRY] WAIT_MARKET_FIELDS_MISSING")
        closed_rows = closed.tail(2).to_dict("records")
        for row in closed_rows:
            row["is_closed"] = True
        live_candle = live_row.to_dict()
        live_candle["is_closed"] = False
        live_candle["atr"] = float(closed.iloc[-1]["atr"])
        quote_snapshot = quote_provider(symbol)
        if not isinstance(quote_snapshot, dict):
            raise ValueError("[FORBIDDEN_ENTRY] WAIT_QUOTE_MISSING")
        try:
            quote = float(quote_snapshot["price"])
            observed_at = float(quote_snapshot["observed_at"])
            from core.config import WATCHDOG_MAX_TIMEOUT_SECONDS
            quote_fresh = (
                math.isfinite(quote)
                and quote > 0
                and math.isfinite(observed_at)
                and 0 <= time.monotonic() - observed_at
                <= WATCHDOG_MAX_TIMEOUT_SECONDS
            )
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            raise ValueError("[FORBIDDEN_ENTRY] WAIT_QUOTE_INVALID") from exc
        if not quote_fresh:
            raise ValueError("[FORBIDDEN_ENTRY] WAIT_QUOTE_STALE")
        from core.services.post_exit_reentry_guard import (
            same_1m_exit_lock_problem,
        )
        same_bar_problem = same_1m_exit_lock_problem(
            account,
            symbol,
            fresh_frame,
            current_bar_open_ms=live_candle.get("timestamp"),
        )
        if same_bar_problem:
            raise ValueError("[FORBIDDEN_ENTRY] " + same_bar_problem)
        live_candle["high"] = max(float(live_candle["high"]), quote)
        live_candle["low"] = min(float(live_candle["low"]), quote)
        position_verified = isinstance(getattr(account, "positions", None), dict)
        if hasattr(account, "last_sync_at"):
            position_verified = (
                position_verified
                and time.time() - float(account.last_sync_at) <= 5.0
            )
        if (
            authority.has_unknown_claims(except_trigger_id=trigger_id)
            or not authority.is_order_identity_bound(
                trigger_id,
                str(context.get("wait_client_order_id") or ""),
            )
            or not authority.revalidate_claim(
            trigger,
            closed_rows,
            live_candle,
            quote,
            quote_fresh=quote_fresh,
            position_open=symbol in getattr(account, "positions", {}),
            authoritative_position_state=position_verified,
            )
        ):
            raise ValueError("[FORBIDDEN_ENTRY] WAIT_TRIGGER_STALE_OR_INVALID")
        latest_atr = finite_bar_id(closed.iloc[-1]["atr"])
        if latest_atr is None or latest_atr <= 0:
            raise ValueError("[FORBIDDEN_ENTRY] WAIT_ATR_INVALID")
        # 核心趨勢紅綠燈（5M EMA 中軌一票否決紅線 + 3M/1M KC 中軌同向）：徹底封死逆勢抄底/摸頂後門
        from core.services.lobster_5m_policy import lobster_5m_policy_enabled
        if lobster_5m_policy_enabled(symbol) and side in {"LONG", "SHORT"}:
            _f5 = context.get("frame_5m") or initial_meta.get("frame_5m")
            if _f5 is None and isinstance(getattr(fresh_frame, "attrs", None), dict):
                _f5 = fresh_frame.attrs.get("df_5m")
            if _f5 is None:
                _c5 = getattr(account, "_macro_trend_frame_5m", {})
                if isinstance(_c5, dict):
                    _f5 = _c5.get(symbol)
            _f3 = context.get("frame_3m") or initial_meta.get("frame_3m")
            if _f3 is None and isinstance(getattr(fresh_frame, "attrs", None), dict):
                _f3 = fresh_frame.attrs.get("df_3m")
            if _f3 is None:
                _c3 = getattr(account, "_macro_trend_frame_3m", {})
                if isinstance(_c3, dict):
                    _f3 = _c3.get(symbol)
            _c1_close = float(closed.iloc[-1]["close"])
            if _f5 is not None and len(_f5) >= 2:
                _col5 = "kc_middle" if "kc_middle" in _f5.columns else ("ema7" if "ema7" in _f5.columns else "close")
                _e5_curr = float(_f5[_col5].iloc[-1])
                _e5_prev = float(_f5[_col5].iloc[-2])
                if side == "LONG" and (_c1_close <= _e5_curr or _e5_curr < _e5_prev):
                    raise ValueError("[FORBIDDEN_ENTRY] BLOCKED_LONG_BELOW_5M_EMA")
                if side == "SHORT" and (_c1_close >= _e5_curr or _e5_curr > _e5_prev):
                    raise ValueError("[FORBIDDEN_ENTRY] BLOCKED_SHORT_ABOVE_5M_EMA")
            if _f3 is not None and len(_f3) >= 2 and "kc_middle" in _f3.columns:
                _m3_curr = float(_f3["kc_middle"].iloc[-1])
                _m3_prev = float(_f3["kc_middle"].iloc[-2])
                if side == "LONG" and _m3_curr < _m3_prev:
                    raise ValueError("[FORBIDDEN_ENTRY] BLOCKED_LONG_3M_KC_DOWN")
                if side == "SHORT" and _m3_curr > _m3_prev:
                    raise ValueError("[FORBIDDEN_ENTRY] BLOCKED_SHORT_3M_KC_UP")
            # 第一道數值防火牆：EMA5 位於 KC 正中央 ±8% 盤整區間禁止開新倉（暫緩不冷卻）
            _ec_ok, _ec_code, _ec_det = evaluate_ema5_kc_center_firewall(side, closed, _f3)
            if not _ec_ok:
                logger.info(
                    "🚫 [EMA5_KC_CENTER_BLOCK] symbol=%s side=%s code=%s ratio=%s",
                    symbol, side, _ec_code, _ec_det.get("ema5_kc_center_ratio_pct", "--"),
                )
                raise ValueError(f"[FORBIDDEN_ENTRY] {_ec_code}")
        logger.info(
            "WAIT_ENTRY_FIREWALL_PASS symbol=%s side=%s trigger=%s",
            symbol, side, trigger_id,
        )
        return {
            "type": "WAIT_LIVE_BIG_TRIGGER",
            "side": side,
            "entry_mode": "CHANNEL_SWING",
            "entry_phase": "WAIT_LIVE_BIG_TRIGGER",
            "confirmation_bar_id": int(trigger["live_bar_id"]),
            "entry_atr": latest_atr,
            "price": quote,
        }

    if str(context.get("entry_mode") or "").upper() == "WILD_SWING":
        if context.get("source") not in ("WILD_SWING_1M", "UNIFIED_PIPELINE"):
            raise ValueError("[FORBIDDEN_ENTRY] WILD_SWING_SOURCE_INVALID")
        if side not in ("LONG", "SHORT"):
            raise ValueError("[FORBIDDEN_ENTRY] WILD_SWING_INVALID_SIDE")
        if (
            symbol in getattr(account, "positions", {})
            or symbol in getattr(account, "closing_lock", set())
            or symbol in getattr(account, "pending_limit_orders", {})
        ):
            raise ValueError("[FORBIDDEN_ENTRY] WILD_SWING_ACCOUNT_STATE_BLOCK")
        provider = getattr(account, "entry_frame_provider", None)
        if not callable(provider):
            raise ValueError("[FORBIDDEN_ENTRY] WILD_SWING_MISSING_FRESH_MARKET_DATA")
        fresh_frame = context.get("entry_gate_frame")
        if fresh_frame is None:
            timeframe_ms = int(context.get("entry_timeframe_ms") or 60_000)
            try:
                fresh_frame = await provider(symbol, timeframe_ms=timeframe_ms)
            except TypeError:
                fresh_frame = await provider(symbol)
        if (
            fresh_frame is None
            or fresh_frame.empty
            or not fresh_frame.attrs.get("entry_finality_verified")
            or fresh_frame.attrs.get("timeframe_ms")
            != int(context.get("entry_timeframe_ms") or 60_000)
        ):
            raise ValueError("[FORBIDDEN_ENTRY] WILD_SWING_UNVERIFIED_CLOSED_CANDLES")

        from core.services.strategies.wild_swing_strategy import WildSwingStrategy
        live_row = fresh_frame.iloc[-1]
        tick_price = None
        if "is_closed" in fresh_frame and not bool(live_row["is_closed"]):
            try:
                tick_price = float(live_row["close"])
            except (KeyError, TypeError, ValueError, OverflowError) as exc:
                raise ValueError(
                    "[FORBIDDEN_ENTRY] WILD_SWING_LIVE_QUOTE_INVALID"
                ) from exc
            if not math.isfinite(tick_price) or tick_price <= 0:
                raise ValueError(
                    "[FORBIDDEN_ENTRY] WILD_SWING_LIVE_QUOTE_INVALID"
                )
        signal = WildSwingStrategy().evaluate_entry(
            symbol,
            fresh_frame,
            side,
            tick_price=tick_price,
            expected_wick_bar_id=context.get("wick_trigger_bar_id"),
        )
        allowed_confirmations = set(PURE_MATH_ENTRY_CONFIRMATIONS) | {
            "KC_OUTER_BREAKOUT",
            "OUTSIDE_CHANNEL_CONTINUATION",
            "PROFIT_LOCK_CONTINUATION",
            "MA5_MA15_1M_CROSS",
            "MID_LINE_BREAKDOWN",
            "MID_LINE_BREAKOUT",
            "DIP_SNIPER",
            "MEME_PEAK_HUNTER",
            "MA_CROSSOVER",
            "BREAKOUT",
            "CONTINUATION",
            "INSTANT_BREAKOUT_INSIDE",
            "CONFIRMED_2BAR_BREAKOUT",
            "CONTINUATION_OUTSIDE_KC",
            "INSTANT_BURST_BREAKOUT",
            "SCALPING_1M_BREAKOUT",
        }
        if signal is None:
            confirmation = str(context.get("structure_confirmation") or context.get("entry_pattern") or "").upper()
            if confirmation in allowed_confirmations or confirmation in {
                "MID_LINE_BREAKDOWN", "MID_LINE_BREAKOUT", "DIP_SNIPER",
                "MEME_PEAK_HUNTER", "BREAKOUT", "CONFIRMED_2BAR_BREAKOUT",
                "CONTINUATION_OUTSIDE_KC", "INSTANT_BREAKOUT_INSIDE",
                "INSTANT_BURST_BREAKOUT", "MA_CROSSOVER", "MA5_MA15_1M_CROSS",
                "CONTINUATION", "SCALPING_1M_BREAKOUT",
            }:
                bar_id_val = (
                    context.get("channel_confirmation_bar_id")
                    or (context.get("dual_tf_meta", {}).get("bar_id") if isinstance(context.get("dual_tf_meta"), dict) else None)
                    or context.get("candidate_bar_id")
                )
                from core.services.candle_data import closed_entry_candles

                closed_signal_bars = closed_entry_candles(fresh_frame)
                if len(closed_signal_bars) < 2:
                    raise ValueError(
                        "[FORBIDDEN_ENTRY] WILD_SWING_SIGNAL_DATA_INSUFFICIENT"
                    )
                current_closed = closed_signal_bars.iloc[-1]
                previous_closed = closed_signal_bars.iloc[-2]
                try:
                    ma5_current = float(current_closed["ma5"])
                    ma5_previous = float(previous_closed["ma5"])
                    kc_middle_current = float(current_closed["kc_middle"])
                    kc_middle_previous = float(previous_closed["kc_middle"])
                    current_width = float(current_closed["kc_upper"]) - float(current_closed["kc_lower"])
                    previous_width = float(previous_closed["kc_upper"]) - float(previous_closed["kc_lower"])
                except (KeyError, TypeError, ValueError, OverflowError) as exc:
                    raise ValueError(
                        "[FORBIDDEN_ENTRY] WILD_SWING_SIGNAL_DATA_INVALID"
                    ) from exc
                if not all(math.isfinite(value) for value in (
                    ma5_current, ma5_previous, kc_middle_current,
                    kc_middle_previous, current_width, previous_width,
                )):
                    raise ValueError(
                        "[FORBIDDEN_ENTRY] WILD_SWING_SIGNAL_DATA_INVALID"
                    )
                signal = {
                    "side": side,
                    "structure_confirmation": confirmation,
                    "structure_confirmed": True,
                    "channel_expanding": current_width > previous_width,
                    "entry_pattern": context.get("entry_pattern", confirmation),
                    "reason": context.get("entry_signal_code", confirmation),
                    "is_intrabar": context.get("is_intrabar") is True,
                    "bar_id": bar_id_val,
                    "wick_trigger_bar_id": context.get("wick_trigger_bar_id"),
                    "close": float(fresh_frame.iloc[-1]["close"]),
                    "ma5_current": ma5_current,
                    "ma5_previous": ma5_previous,
                    "kc_middle_current": kc_middle_current,
                    "kc_middle_previous": kc_middle_previous,
                }
            else:
                raise ValueError("[FORBIDDEN_ENTRY] WILD_SWING_SIGNAL_STALE_OR_INVALID")
        if signal.get("structure_confirmation") not in allowed_confirmations:
            raise ValueError(
                "[FORBIDDEN_ENTRY] WILD_SWING_TWO_BAR_KC_GATE_REQUIRED"
            )
        from core.gates.entry_pattern_permitted_gate import EntryPatternPermittedGate

        pattern_allowed, pattern_reason = EntryPatternPermittedGate.check_signal(signal)
        if not pattern_allowed:
            raise ValueError(
                "[FORBIDDEN_ENTRY] " + pattern_reason
            )
        signal_pattern = EntryPatternPermittedGate.normalize(
            signal.get("entry_pattern") or signal.get("entry_signal_mode")
        )
        if signal_pattern is None:
            raise ValueError(
                "[FORBIDDEN_ENTRY] REJECT_UNAUTHORIZED_ENTRY_PATTERN"
            )
        expected = context.get("dual_tf_meta")
        expected_bar = expected.get("bar_id") if isinstance(expected, dict) else None
        expected_pattern = EntryPatternPermittedGate.normalize(
            context.get("entry_pattern")
        )
        signal_bar_id = finite_bar_id(signal.get("bar_id"))
        expected_bar_id = finite_bar_id(expected_bar)
        confirmation_bar_id = finite_bar_id(
            context.get("channel_confirmation_bar_id")
        )
        expected_wick_bar_id = finite_bar_id(
            context.get("wick_trigger_bar_id")
        )
        signal_wick_bar_id = finite_bar_id(
            signal.get("wick_trigger_bar_id")
        )
        signal_code_confirmation = {
            "WILD_SWING_INSTANT_BREAKOUT_INSIDE_ENTRY": {INSTANT_BREAKOUT_INSIDE},
            "WILD_SWING_CONFIRMED_2BAR_BREAKOUT_ENTRY": {CONFIRMED_2BAR_BREAKOUT},
            "WILD_SWING_TREND_CONTINUATION": {
                "CONTINUATION", CONTINUATION_OUTSIDE_KC,
                "OUTSIDE_CHANNEL_CONTINUATION",
            },
            "WILD_SWING_MA_CROSSOVER_ENTRY": {"MA_CROSSOVER"},
            "WILD_SWING_MA_CROSSOVER_WICK_FOLLOW_THROUGH_ENTRY": {"MA_CROSSOVER"},
        }
        expected_confirmations = signal_code_confirmation.get(
            str(context.get("entry_signal_code") or "").upper()
        )
        stale_fields = []
        if signal.get("side") != side:
            stale_fields.append("side")
        if signal_pattern is None or signal_pattern != expected_pattern:
            stale_fields.append("pattern")
        if (
            context.get("entry_signal_mode") is not None
            and EntryPatternPermittedGate.normalize(
                context.get("entry_signal_mode")
            ) != signal_pattern
        ):
            stale_fields.append("signal_mode")
        if signal_bar_id is None:
            stale_fields.append("signal_bar_missing")
        if expected_bar_id != signal_bar_id:
            stale_fields.append("dual_tf_bar")
        if confirmation_bar_id != signal_bar_id:
            stale_fields.append("confirmation_bar")
        if expected_wick_bar_id != signal_wick_bar_id:
            stale_fields.append("wick_bar")
        if (
            expected_confirmations is not None
            and signal.get("structure_confirmation") not in expected_confirmations
        ):
            stale_fields.append("signal_code")
        if stale_fields:
            logger.warning(
                "WILD_SWING_SIGNAL_STALE symbol=%s side=%s fields=%s "
                "signal_pattern=%s expected_pattern=%s confirmation=%s "
                "signal_bar=%s metadata_bar=%s confirmation_bar=%s",
                symbol, side, ",".join(stale_fields), signal_pattern,
                expected_pattern, signal.get("structure_confirmation"),
                signal_bar_id, expected_bar_id, confirmation_bar_id,
            )
            raise ValueError("[FORBIDDEN_ENTRY] WILD_SWING_SIGNAL_STALE_OR_INVALID")

        require_final_trend_alignment(
            fresh_frame,
            side,
            symbol,
            quote=tick_price,
            entry_confirmation=(
                "MA_CROSSOVER_WICK_FOLLOW_THROUGH"
                if context.get("wick_trigger_bar_id") is not None
                else signal.get("structure_confirmation")
            ),
        )

        from core.gates.macro_candle_structure_gate import MacroCandleStructureGate
        from core.services.candle_data import closed_entry_candles

        closed = closed_entry_candles(fresh_frame)
        if closed.empty:
            raise ValueError("[FORBIDDEN_ENTRY] WILD_SWING_NO_CLOSED_MARKET_DATA")
        if signal.get("is_intrabar") is True:
            current = fresh_frame.iloc[-1]
            if (
                bool(current.get("is_closed", True))
                or finite_bar_id(current.get("timestamp")) != signal_bar_id
            ):
                raise ValueError(
                    "[FORBIDDEN_ENTRY] WILD_SWING_LIVE_CANDLE_IDENTITY_CHANGED"
                )
        else:
            current = closed.iloc[-1]
        required = (
            "open", "high", "low", "close", "kc_upper", "kc_lower",
            "kc_middle", "ma15", "atr",
        )
        if any(field not in current for field in required):
            raise ValueError("[FORBIDDEN_ENTRY] WILD_SWING_MACRO_DATA_MISSING")
        confirmation = str(signal.get("structure_confirmation") or "").upper()
        if confirmation in {
            INSTANT_BREAKOUT_INSIDE,
            CONFIRMED_2BAR_BREAKOUT,
            CONTINUATION_OUTSIDE_KC,
        }:
            try:
                entry_open = float(current["open"])
                entry_price = float(
                    tick_price if signal.get("is_intrabar") is True
                    else current["close"]
                )
                entry_upper = float(current["kc_upper"])
                entry_lower = float(current["kc_lower"])
                prior_atr = float(
                    closed.iloc[-1]["atr"]
                    if signal.get("is_intrabar") is True
                    else closed.iloc[-2]["atr"]
                )
            except (IndexError, KeyError, TypeError, ValueError, OverflowError) as exc:
                raise ValueError(
                    "[FORBIDDEN_ENTRY] WILD_SWING_BREAKOUT_QUALITY_DATA_INVALID"
                ) from exc
            if (
                not all(math.isfinite(value) and value > 0 for value in (
                    entry_open, entry_price, entry_upper, entry_lower, prior_atr,
                ))
                or entry_upper <= entry_lower
                or prior_atr <= 0
            ):
                raise ValueError(
                    "[FORBIDDEN_ENTRY] WILD_SWING_BREAKOUT_QUALITY_DATA_INVALID"
                )
            direction_body = (
                entry_price - entry_open
                if side == "LONG" else entry_open - entry_price
            )
            same_side_rail = entry_upper if side == "LONG" else entry_lower
            opposite_side_open = (
                entry_open < entry_lower
                if side == "LONG" else entry_open > entry_upper
            )
            rail_distance = (
                entry_price - same_side_rail
                if side == "LONG" else same_side_rail - entry_price
            )
            if opposite_side_open:
                raise ValueError(
                    "[FORBIDDEN_ENTRY] WILD_SWING_OPPOSITE_RAIL_OPEN_BLOCK"
                )
            # 【極速破軌與兩根流優化】：
            # 1. 兩根流確認 (CONFIRMED_2BAR_BREAKOUT)：首根已破軌，次根同色延續 (direction_body > 0) 即授權進場
            # 2. 即時破軌 (INSTANT_BREAKOUT_INSIDE / INSTANT_BURST_BREAKOUT)：剛穿出軌道達 0.25 ATR 即可先發開倉，防止追高
            min_required_body = (
                0.0 if confirmation == CONFIRMED_2BAR_BREAKOUT
                else 0.25 * prior_atr
            )
            if direction_body <= min_required_body:
                raise ValueError(
                    "[FORBIDDEN_ENTRY] WILD_SWING_BREAKOUT_BODY_BELOW_0_5_ATR"
                )
            if rail_distance < 0 or rail_distance > 3.0 * prior_atr:
                raise ValueError(
                    "[FORBIDDEN_ENTRY] WILD_SWING_BREAKOUT_OUTSIDE_3_ATR_LIMIT"
                )
        try:
            macro_bar = {
                field: float(current[field])
                for field in ("open", "high", "low", "close")
            }
            macro_indicators = {
                field: float(current[field])
                for field in ("kc_upper", "kc_lower", "kc_middle", "ma15", "atr")
            }
            for field in (
                "ma5_current", "ma5_previous",
                "kc_middle_current", "kc_middle_previous",
            ):
                if field in signal:
                    macro_indicators[field] = float(signal[field])
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(
                "[FORBIDDEN_ENTRY] WILD_SWING_MACRO_DATA_INVALID"
            ) from exc
        macro_values = tuple(macro_bar.values()) + tuple(macro_indicators.values())
        if (
            not all(math.isfinite(value) for value in macro_values)
            or macro_indicators["kc_upper"] <= macro_indicators["kc_lower"]
            or macro_indicators["atr"] <= 0
        ):
            raise ValueError("[FORBIDDEN_ENTRY] WILD_SWING_MACRO_DATA_INVALID")
        macro_entry_pattern = (
            "BREAKOUT"
            if confirmation in {
                INSTANT_BREAKOUT_INSIDE,
                INSTANT_BREAKOUT_OUTSIDE,
                CONFIRMED_2BAR_BREAKOUT,
                INSTANT_BURST_BREAKOUT,
                "MID_LINE_BREAKDOWN",
                "MID_LINE_BREAKOUT",
                "BREAKOUT",
                BREAK_STRONG,
                BREAK_CONFIRM,
                BREAK_CONFIRM_OPP,
                BREAK_STRONG_ADD,
                "BREAK_SINGLE",
            }
            else "CROSSOVER"
            if confirmation in {
                "MA_CROSSOVER", "MA_CROSSOVER_WICK_FOLLOW_THROUGH",
                "EMA_CROSS",
            }
            else "DIP_SNIPER"
            if confirmation in {"DIP_SNIPER", "PULLBACK"}
            else "CONTINUATION"
            if confirmation in {"CONTINUATION", "FIVE_LINE_CONTINUATION", "CONTINUATION_OUTSIDE_KC"}
            else signal_pattern
        )
        macro_allowed, macro_reason = MacroCandleStructureGate().can_open(
            side,
            macro_bar,
            macro_indicators,
            # The actual, freshly revalidated structural confirmation is the
            # source of truth if a legacy candidate label uses an alias.
            entry_pattern=macro_entry_pattern,
            structure_confirmation=signal.get("structure_confirmation"),
            structure_confirmed=signal.get("structure_confirmed") is True,
            channel_expanding=signal.get("channel_expanding") is True,
        )
        if not macro_allowed:
            raise ValueError(
                "[FORBIDDEN_ENTRY] WILD_SWING_MACRO_GATE: " + macro_reason
            )
        vision_mode = {
            INSTANT_BREAKOUT_INSIDE: "INSTANT_BREAK",
            CONFIRMED_2BAR_BREAKOUT: "NORMAL_BREAK",
            CONTINUATION_OUTSIDE_KC: "CONTINUATION",
            "MA_CROSSOVER": "MA_CROSS",
            "FIVE_LINE_CONTINUATION": "CONTINUATION",
            "MA5_MA15_1M_CROSS": "MA_CROSS",
            "INSTANT_BURST_BREAKOUT": "INSTANT_BREAK",
        }.get(confirmation, "CONTINUATION")
        if vision_mode is None:
            raise ValueError(
                "[FORBIDDEN_ENTRY] WILD_SWING_VISION_MODE_UNSUPPORTED"
            )
        enable_guard = (
            os.getenv("ENABLE_VISION_GUARD", "false").strip().lower()
            in ("true", "1", "yes")
        )
        if not enable_guard:
            logger.info(
                "WILD_SWING_PURE_MATH_FAST_PASS symbol=%s side=%s mode=%s (純量化毫秒級極速開倉)",
                symbol, side, vision_mode,
            )
        else:
            from core.vision.chart_guard import evaluate_breakout_vision

            vision_allowed, vision_reason = await evaluate_breakout_vision(
                fresh_frame, side, mode=vision_mode,
            )
            logger.info(
                "WILD_SWING_GEMINI_VISION symbol=%s side=%s mode=%s allowed=%s reason=%s",
                symbol, side, vision_mode, vision_allowed, vision_reason,
            )
            if not vision_allowed:
                raise ValueError(
                    "[FORBIDDEN_ENTRY] WILD_SWING_GEMINI_VETO: "
                    + str(vision_reason)
                )
        logger.info(
            "【GATE 通過: %s】symbol=%s side=%s bar=%s stage=final_firewall",
            signal_pattern, symbol, side, signal_bar_id,
        )
        logger.info(
            "WILD_SWING_PURE_MATH_FIREWALL_PASS symbol=%s side=%s confirmation=%s bar=%s",
            symbol, side, signal["structure_confirmation"], signal_bar_id,
        )
        return {
            "type": context.get("entry_signal_code"),
            "side": side,
            "entry_mode": "WILD_SWING",
            "entry_pattern": signal_pattern,
            "entry_signal_mode": signal_pattern,
            "entry_phase": "WILD_SWING_1M",
            "confirmation_bar_id": signal_bar_id,
            "close_price": float(signal.get("close") or fresh_frame.iloc[-1]["close"]),
            "price": float(signal.get("close") or fresh_frame.iloc[-1]["close"]),
        }

    code = context.get('entry_signal_code')
    is_pv_route = bool(context.get("is_pv_flip") or context.get("is_peak_valley_inflection"))
    if not is_pv_route and code not in ENTRY_CODES:
        from core.gates.pipeline import pipeline
        regime_problem = pipeline.market_regime_problem(symbol)
        if regime_problem:
            raise ValueError("[FORBIDDEN_ENTRY] " + regime_problem)
        raise ValueError('[FORBIDDEN_ENTRY] 缺少合法入口白名單訊號，禁止送單')
        
    # Retain identity checks, but a forming candle must be revalidated.
    snapshot = context.get('entry_snapshot')
    if snapshot:
        # Check snapshot identity
        if snapshot.get('symbol') != symbol:
            raise ValueError('[FORBIDDEN_ENTRY] ENTRY_FIREWALL_REJECT: wrong symbol')
        if snapshot.get('side') != side:
            raise ValueError('[FORBIDDEN_ENTRY] ENTRY_FIREWALL_REJECT: wrong side')
        if snapshot.get('signal_code') != code:
            raise ValueError('[FORBIDDEN_ENTRY] ENTRY_FIREWALL_REJECT: wrong signal_code')
        if snapshot.get('signal_id') != context.get('signal_id'):
            raise ValueError('[FORBIDDEN_ENTRY] ENTRY_FIREWALL_REJECT: wrong signal_id')
        if snapshot.get('candidate_bar_id') != context.get('candidate_bar_id'):
            raise ValueError('[FORBIDDEN_ENTRY] ENTRY_FIREWALL_REJECT: wrong candidate_bar_id')
        if snapshot.get('closed_bar') != context.get('channel_confirmation_bar_id'):
            raise ValueError('[FORBIDDEN_ENTRY] ENTRY_FIREWALL_REJECT: wrong closed_bar_id')
            
        # Continue through fresh market validation; cached color is not permission.
        
    provider = getattr(account, 'entry_frame_provider', None)
    if not callable(provider):
        raise ValueError('[FORBIDDEN_ENTRY] 缺少可重驗的行情來源')
    try:
        frame = await provider(symbol)
    except Exception as exc:
        raise ValueError("[FORBIDDEN_ENTRY] 無法取得最新行情") from exc
        
    if frame is None or not frame.attrs.get('entry_finality_verified'):
        raise ValueError('[FORBIDDEN_ENTRY] 收線資料尚未通過獨立取樣確認')
    quote = float(frame.iloc[-1]['close'])
    if context.get("is_pv_flip"):
        from core.services.low_latency_exit import verify_pv_flip_entry_authority

        flip_quote = float(context.get("entry_gate_quote") or quote)
        if not verify_pv_flip_entry_authority(
            frame, side=side, live_price=flip_quote, context=context, symbol=symbol,
        ):
            raise ValueError("[FORBIDDEN_ENTRY] BLOCKED_PV_CONDITIONAL_FLIP_REVALIDATION")
        return {
            "type": str(context.get("entry_type") or f"PEAK_VALLEY_FLIP_{side}"),
            "side": side,
            "entry_mode": "WILD_SWING",
            "entry_phase": "PV_CONDITIONAL_FLIP",
            "price": flip_quote,
        }
    if context.get("is_peak_valley_inflection"):
        from core.services.low_latency_entry import evaluate_peak_valley_inflection_entry
        from core.services.low_latency_exit import unwrap_frame_ref
        from core.services.entry_contract import (
            opposite_side_close_cooldown_problem,
            same_bar_close_entry_problem,
            same_side_anti_churn_problem,
        )

        pv_quote = float(context.get("entry_gate_quote") or quote)
        frame_5m_raw = context.get("frame_5m")
        if frame_5m_raw is None and isinstance(getattr(frame, "attrs", None), dict):
            frame_5m_raw = frame.attrs.get("frame_5m")
        pv_5m = unwrap_frame_ref(frame_5m_raw)
        pv_reval = evaluate_peak_valley_inflection_entry(
            frame, live_price=pv_quote, symbol=symbol, df_5m=pv_5m, require_directional_candle=True,
        )
        if pv_reval.get("action") != f"OPEN_{side}" or pv_reval.get("is_consolidation"):
            raise ValueError(
                "[FORBIDDEN_ENTRY] BLOCKED_PEAK_VALLEY_REVALIDATION:"
                + str(pv_reval.get("consolidation_reason") or pv_reval.get("reason") or "HOLD")
            )
        churn_problem = same_side_anti_churn_problem(account, symbol, frame, side, pv_quote)
        if churn_problem:
            raise ValueError('[FORBIDDEN_ENTRY] ' + churn_problem)
        same_bar_problem = same_bar_close_entry_problem(account, symbol, frame, side)
        if same_bar_problem:
            raise ValueError('[FORBIDDEN_ENTRY] ' + same_bar_problem)
        opposite_cooldown_problem = opposite_side_close_cooldown_problem(account, symbol, frame, side)
        if opposite_cooldown_problem:
            raise ValueError('[FORBIDDEN_ENTRY] ' + opposite_cooldown_problem)
        return {
            "type": str(context.get("entry_type") or f"PEAK_VALLEY_INFLECTION_{side}"),
            "side": side,
            "entry_mode": "WILD_SWING",
            "entry_phase": "PEAK_VALLEY_INFLECTION",
            "price": pv_quote,
        }
    is_peak_flip = code == 'AUTHORIZED_BY_PEAK_FLIP_SHORT' and side == 'SHORT'
    if is_peak_flip:
        # Rebuild the matched close plus fresh bearish-body authority at the
        # final order boundary. A valid reversal does not wait for KC/MA15 to
        # finish turning after price has already collapsed.
        from core.gates.pipeline import pipeline
        if pipeline.detect_peak_flip_short(frame, quote, account, symbol) is None:
            raise ValueError('[FORBIDDEN_ENTRY] BLOCKED_PEAK_FLIP_REVALIDATION')
    else:
        require_final_trend_alignment(
            frame,
            side,
            symbol,
            quote=quote,
            entry_confirmation=(
                "CONFIRMED_2BAR_BREAKOUT" if code in KC_PENDING_CODES else None
            ),
        )
    from core.services.entry_contract import (
        evaluate_death_cross_fast_lane,
        evaluate_golden_cross_fast_lane,
    )
    verified_fast_cross = (
        evaluate_golden_cross_fast_lane(frame, quote, symbol)
        if code == 'KC_GOLDEN_CROSS_FAST_LONG' and side == 'LONG'
        else evaluate_death_cross_fast_lane(frame, quote, symbol)
        if code == 'KC_DEATH_CROSS_FAST_SHORT' and side == 'SHORT'
        else None
    )
    from core.gates.pipeline import (
        DEATH_CROSS_FAST_SHORT_CODE, GOLDEN_CROSS_FAST_LONG_CODE,
        MOMENTUM_BURST_CODES, entry_strategy_type,
        fast_cross_evidence, fast_cross_ma15_slope_problem,
        is_meme_breakout_symbol, ma5_ma15_cross_chop_problem,
        strict_kc_entry_problem,
    )
    if code in (GOLDEN_CROSS_FAST_LONG_CODE, DEATH_CROSS_FAST_SHORT_CODE):
        slope_problem = fast_cross_ma15_slope_problem(
            frame, quote, side, symbol=symbol,
        )
        if slope_problem:
            raise ValueError('[FORBIDDEN_ENTRY] ' + slope_problem)
        if fast_cross_evidence(frame, quote, side, symbol=symbol) is None:
            raise ValueError(
                '[FORBIDDEN_ENTRY] BLOCKED_FAST_CROSS_MA15_SLOPE_OR_EVIDENCE'
            )
    meme_golden_cross = (
        code == GOLDEN_CROSS_FAST_LONG_CODE and side == 'LONG'
        and is_meme_breakout_symbol(symbol)
    )
    cross_chop_problem = (
        None if meme_golden_cross or code in KC_PENDING_CODES
        or code in MEME_ENTRY_CODES
        or code in (
            'BEARISH_INSTANT_BREAKOUT', 'BULLISH_INSTANT_BREAKOUT',
            'KC_LIVE_BODY_BREAKOUT_LONG', 'KC_LIVE_BODY_BREAKOUT_SHORT',
            'KC_LIVE_PATTERN_BREAKOUT_LONG', 'KC_LIVE_PATTERN_BREAKOUT_SHORT',
            'KC_REALTIME_RAIL_BREACH_SHORT',
        ) else
        ma5_ma15_cross_chop_problem(
            frame, quote, symbol=symbol, log_result=True,
            side=side,
            allow_flat_ma15=code in (
                GOLDEN_CROSS_FAST_LONG_CODE,
                DEATH_CROSS_FAST_SHORT_CODE,
            ),
        )
    )
    if cross_chop_problem:
        raise ValueError('[FORBIDDEN_ENTRY] ' + cross_chop_problem)
    breakout_codes = KC_PENDING_CODES | MEME_ENTRY_CODES | {
        'TRIGGER_A_KC_BREAKOUT', 'TRIGGER_C_CONTINUATION',
        'RE_ENTRY_LONG', 'RE_ENTRY_SHORT',
        'KC_LIVE_BODY_BREAKOUT_LONG', 'KC_LIVE_BODY_BREAKOUT_SHORT',
        'KC_LIVE_PATTERN_BREAKOUT_LONG', 'KC_LIVE_PATTERN_BREAKOUT_SHORT',
        'KC_REALTIME_RAIL_BREACH_SHORT',
    }
    kc_problem = strict_kc_entry_problem(
        frame, quote, side,
        strategy_type=(
            'BREAKOUT' if code in breakout_codes or is_peak_flip
            else entry_strategy_type(context.get('entry_phase'))
        ),
    )
    if kc_problem:
        raise ValueError('[FORBIDDEN_ENTRY] ' + kc_problem)
    from core.services.entry_contract import (
        opposite_side_close_cooldown_problem, same_bar_close_entry_problem,
        same_side_anti_churn_problem,
    )
    meme_priority_channel = None
    from core.symbol_aliases import is_meme_breakout_symbol
    if is_meme_breakout_symbol(symbol):
        from core.gates.master_gate_funnel import MasterGateFunnel, market_snapshot_from_frame
        try:
            meme_priority_channel = MasterGateFunnel.priority_channel(
                market_snapshot_from_frame(frame, symbol, quote), side,
            )
        except (KeyError, TypeError, ValueError, OverflowError, AttributeError, IndexError):
            meme_priority_channel = None
    # Meme death-cross/breakdown (and long mirrors) start a new wave: post-exit cooldowns are lifted.
    churn_problem = None if meme_priority_channel else same_side_anti_churn_problem(
        account, symbol, frame, side, quote,
    )
    if churn_problem:
        raise ValueError('[FORBIDDEN_ENTRY] ' + churn_problem)
    same_bar_problem = (
        None if is_peak_flip
        else same_bar_close_entry_problem(account, symbol, frame, side)
    )
    if same_bar_problem:
        raise ValueError('[FORBIDDEN_ENTRY] ' + same_bar_problem)
    opposite_cooldown_problem = (
        None if code in ('BEARISH_INSTANT_BREAKOUT', 'BULLISH_INSTANT_BREAKOUT') or is_peak_flip
        or meme_priority_channel
        else opposite_side_close_cooldown_problem(
            account, symbol, frame, side,
        )
    )
    if opposite_cooldown_problem:
        raise ValueError('[FORBIDDEN_ENTRY] ' + opposite_cooldown_problem)
    from core.gates.pipeline import long_large_bearish_candle_problem
    if side == 'LONG':
        bearish_candle_problem = long_large_bearish_candle_problem(frame, quote)
        if bearish_candle_problem:
            raise ValueError('[FORBIDDEN_ENTRY] ' + bearish_candle_problem)
    if (side == 'SHORT' and not is_peak_flip
            and code in (
                'AUTHORIZED_BY_PEAK_FLIP_SHORT',
                'AUTHORIZED_BY_PEAK_REVERSAL_FLIP_SHORT',
                'AUTHORIZED_BY_TOP_WATERFALL_FLIP_SHORT',
                'TOP_WATERFALL_FLIP',
                'AUTHORIZED_TOP_REVERSAL_SHORT',
                'CLIMAX_REVERSAL_FLIP',
            )
            and str(getattr(account, 'last_closed_side', {}).get(symbol, '')).upper() == 'LONG'):
        from core.services.strategies.outer_strategy import kc_bearish_midline_turn
        if not kc_bearish_midline_turn(frame, quote):
            raise ValueError(
                '[FORBIDDEN_ENTRY] BLOCKED_SHORT_FLIP_WITHOUT_BEARISH_KC_TURN'
            )
    from core.gates.pipeline import FLAT_LINE_BREAKOUT_TYPES, PIPELINE_ENTRY_TYPES, pipeline
    is_outer_rail_breakout = (
        code in FLAT_LINE_BREAKOUT_TYPES
        or pipeline.detect_realtime_breakout(frame, quote, side=side) is not None
    )
    midline_detector = (
        pipeline.detect_momentum_burst
        if code in MOMENTUM_BURST_CODES
        else pipeline.detect_midline_break_long if side == 'LONG'
        else pipeline.detect_midline_break_short
    )
    verified_midline_entry = midline_detector(
        frame, quote, side=side,
    )
    verified_midline_entry = bool(
        verified_midline_entry
        and verified_midline_entry.get('type') == code
        and verified_midline_entry.get('side') == side
    )
    is_flip_or_shadow = (
        code in ('AUTHORIZED_BY_TOP_WATERFALL_FLIP_SHORT', 'TOP_WATERFALL_FLIP',
                 'CLIMAX_REVERSAL_FLIP', 'AUTHORIZED_SHADOW_RETEST_ENTRY',
                 'SHADOW_RETEST_ENTRY',
                 'AUTHORIZED_BY_VALLEY_REVERSAL_FLIP_LONG',
                 'AUTHORIZED_BY_PEAK_FLIP_SHORT',
                 'AUTHORIZED_BY_PEAK_REVERSAL_FLIP_SHORT',
                 'AUTHORIZED_TOP_REVERSAL_SHORT')
        or code in (
            'BEARISH_INSTANT_BREAKOUT', 'BULLISH_INSTANT_BREAKOUT',
            'KC_LIVE_BODY_BREAKOUT_LONG', 'KC_LIVE_BODY_BREAKOUT_SHORT',
            'KC_REALTIME_RAIL_BREACH_SHORT',
        )
    )
    is_verified_live_breakout = (
        pipeline.has_strong_bullish_breakout(frame, quote) if side == 'LONG'
        else pipeline.has_strong_bearish_breakout(frame, quote)
    )
    is_exempt_from_regime = bool(
        code in KC_PENDING_CODES or is_flip_or_shadow
        or is_verified_live_breakout or verified_midline_entry
        or verified_fast_cross is not None
        or code in MEME_ENTRY_CODES
    )
    regime_problem = pipeline.market_regime_problem(symbol, frame, quote)
    if regime_problem and not is_exempt_from_regime:
        raise ValueError("[FORBIDDEN_ENTRY] " + regime_problem)
    if (code not in KC_PENDING_CODES and not is_flip_or_shadow and not verified_midline_entry
            and verified_fast_cross is None and code not in MEME_ENTRY_CODES):
        try:
            chop_problem = pipeline.chop_lockout_problem(
                frame, quote, allow_flat_lines=is_outer_rail_breakout,
                signal_code=code,
                allow_ma_tangle=verified_fast_cross is not None,
            )
        except TypeError:
            chop_problem = pipeline.chop_lockout_problem(frame, quote)
        if chop_problem:
            raise ValueError('[FORBIDDEN_ENTRY] ' + chop_problem)
    grace = context.get('pipeline_ttl_grace')
    # The two remaining entry authorities are always recomputed from the fresh
    # frame. A cached pipeline TTL decision must never bypass their contract.
    if grace is not None and code not in ENTRY_CODES:
        from core.gates.pipeline import PIPELINE_ENTRY_TYPES
        try:
            elapsed = time.monotonic() - float(grace['authorized_at_monotonic'])
            authorized_price = float(grace['authorized_price'])
            atr = float(grace['entry_atr'])
            quote_timestamp = float(grace['quote_timestamp'])
            quote = float(frame.iloc[-1]['close'])
            current_bar = float(frame.iloc[-1]['timestamp'])
            authorized_decision = grace['decision']
            stamp = float(authorized_decision['confirmation_bar_id'])
            adverse_move = (
                max(0.0, authorized_price - quote)
                if side == 'LONG'
                else max(0.0, quote - authorized_price)
            )
            quote_age = time.time() - quote_timestamp
            if (
                elapsed > 3
                and code in PIPELINE_ENTRY_TYPES
                and isinstance(authorized_decision, dict)
                and authorized_decision.get('_is_authorized')
                and authorized_decision.get('type') == code
                and authorized_decision.get('side') == side
                and authorized_decision.get('pending_signal_id') == grace.get('pending_signal_id')
                and grace.get('pending_signal_id') == context.get('signal_id')
                and current_bar == stamp
                and all(math.isfinite(value) for value in (
                    authorized_price, atr, quote, current_bar, stamp,
                    quote_age, adverse_move,
                ))
                and authorized_price > 0
                and atr > 0
                and quote > 0
                and 0 <= quote_age <= 30
                and adverse_move / atr <= 0.8
            ):
                from core.gates.pipeline import pipeline
                refreshed_at = time.monotonic()
                refreshed = pipeline.authorize(
                    authorized_decision, frame, quote, symbol=symbol,
                    requested_side=side,
                )
                if (
                    refreshed is not None
                    and refreshed.get('_is_authorized')
                    and refreshed.get('type') == code
                    and refreshed.get('side') == side
                    and refreshed.get('pending_signal_id') == grace.get('pending_signal_id')
                    and refreshed.get('confirmation_bar_id') == stamp
                ):
                    authorized_decision = refreshed
                    authorized_price = quote
                    atr = float(refreshed['entry_atr'])
                    stamp = float(refreshed['confirmation_bar_id'])
                    elapsed = time.monotonic() - refreshed_at
                    adverse_move = 0.0
                    import logging
                    logging.getLogger('uvicorn.error').info(
                        '[ENTRY_FIREWALL] Refreshed same-bar pipeline authorization '
                        f'for {symbol} {side}: {code}'
                    )
        except (AttributeError, KeyError, TypeError, ValueError, IndexError, OverflowError):
            raise ValueError('[FORBIDDEN_ENTRY] TTL grace evidence is invalid')
        failures = []
        if code not in PIPELINE_ENTRY_TYPES:
            failures.append('UNSUPPORTED_ENTRY_TYPE')
        if (
            not isinstance(authorized_decision, dict)
            or not authorized_decision.get('_is_authorized')
            or authorized_decision.get('type') != code
            or authorized_decision.get('side') != side
        ):
            failures.append('AUTHORIZATION_MISMATCH')
        if (
            not isinstance(authorized_decision, dict)
            or authorized_decision.get('pending_signal_id') != grace.get('pending_signal_id')
            or grace.get('pending_signal_id') != context.get('signal_id')
        ):
            failures.append('SIGNAL_ID_MISMATCH')
        values = (
            elapsed, authorized_price, atr, quote_timestamp, quote,
            current_bar, stamp, quote_age, adverse_move,
        )
        if not all(math.isfinite(value) for value in values):
            failures.append('NONFINITE_EVIDENCE')
        if not math.isfinite(elapsed) or not 0 <= elapsed <= 3:
            failures.append('AUTHORIZATION_TTL_EXPIRED')
        if not math.isfinite(authorized_price) or authorized_price <= 0:
            failures.append('INVALID_AUTHORIZED_PRICE')
        if not math.isfinite(atr) or atr <= 0:
            failures.append('INVALID_ATR')
        if not math.isfinite(quote) or quote <= 0:
            failures.append('INVALID_QUOTE')
        if not math.isfinite(current_bar) or current_bar <= 0:
            failures.append('INVALID_CURRENT_BAR')
        if not math.isfinite(quote_age) or not 0 <= quote_age <= 30:
            failures.append('STALE_QUOTE')
        adverse_atr = adverse_move / atr if math.isfinite(atr) and atr > 0 else math.inf
        if not math.isfinite(adverse_atr) or adverse_atr > 0.8:
            failures.append('ADVERSE_SLIPPAGE_LIMIT')
        if failures:
            metrics = (
                f'elapsed_seconds={elapsed:.3f} quote_age_seconds={quote_age:.3f} '
                f'adverse_slippage_atr={adverse_atr:.3f} current_bar={current_bar} '
                f'authorized_bar={stamp}'
            )
            raise ValueError(
                '[FORBIDDEN_ENTRY] TTL grace rejected: '
                + ','.join(dict.fromkeys(failures))
                + f'; {metrics}'
            )
        decision = dict(authorized_decision)
        decision['price'] = quote
        decision['close_price'] = quote
    else:
        diagnostics = {}
        decision = evaluate_entry_contract(frame, code=code, account=account, symbol=symbol, diagnostics=diagnostics)
        if decision is None or decision['side'] != side:
            raise ValueError('[FORBIDDEN_ENTRY] 冷卻或最新入口行情不符: ' + diagnostics['reason'])
    from core.gates.pipeline import (
        STRATEGY_TYPE_BREAKOUT,
        entry_strategy_type,
    )
    is_breakout = (
        entry_strategy_type(decision.get("entry_phase"))
        == STRATEGY_TYPE_BREAKOUT
    )
    require_macro_candle_structure(
        frame,
        side,
        float(decision.get("price", frame.iloc[-1]["close"])),
        symbol,
        entry_pattern="BREAKOUT" if is_breakout else "CONTINUATION",
        structure_confirmation="KC_OUTER_BREAKOUT" if is_breakout else None,
        channel_expanding=is_breakout,
    )
    from core.gates.pipeline import entry_market_structure_problem
    market_structure_problem = entry_market_structure_problem(
        frame, float(frame.iloc[-1]['close']), side,
        entry_phase=decision.get('entry_phase'), symbol=symbol,
    )
    if market_structure_problem:
        raise ValueError('[FORBIDDEN_ENTRY] ' + market_structure_problem)
    expected_id = snapshot.get('pending_signal_id') if snapshot else None
    if expected_id is not None and expected_id != decision.get('pending_signal_id'):
        raise ValueError('[FORBIDDEN_ENTRY] 原始突破訊號已改變')
    stamp = float(decision['confirmation_bar_id'])
    if grace is None:
        age = time.time() * 1000 - (stamp if decision.get('intrabar') else stamp + 60000)
        if not math.isfinite(age) or not 0 <= age <= (60000 if decision.get('intrabar') else 90000):
            raise ValueError('[FORBIDDEN_ENTRY] 已收線訊號過期或來自未來')
    else:
        decision['intrabar'] = True
    if context.get('channel_confirmation_bar_id') != stamp:
        raise ValueError('[FORBIDDEN_ENTRY] 下單確認 K 已改變')
    from core.services.candle_data import entry_frame_evidence
    if snapshot:
        snapshot.update(signal_code=decision['type'], closed_bar=stamp,
                        quote_price=decision['price'],
                        closed_price=decision['close_price'],
                        entry_phase=decision['entry_phase'],
                        breakout_bar_id=decision['breakout_bar_id'],
                        pair_confirmation_bar_id=decision['pair_confirmation_bar_id'],
                        finality_server_ms=frame.attrs.get('entry_finality_server_ms'),
                        evidence=entry_frame_evidence(frame))
        snapshot.update({key: decision[key] for key in ENTRY_EVIDENCE_KEYS if key in decision})
    return decision


# ===========================================================================
# 第一道前置數值防火牆：EMA5 位於 KC 正中央盤整區間禁止開新倉（妖幣敏捷版）
# 僅適用於開新倉；暫緩不寫入冷卻鎖定；絕不影響任何平倉與止盈止損邏輯
# ===========================================================================
EMA5_KC_CENTER_RATIO_MIN = 0.08
EMA5_KC_MIN_WIDTH_RATIO = 0.0015
EMA5_KC_MIN_WARMUP_BARS = 30
MIN_EMA5_SLOPE_RATIO = 0.008


def _compute_ema5_series(frame):
    if frame is None or len(frame) < 2:
        return None
    if "ema5" in frame.columns:
        return frame["ema5"].astype(float)
    if "close" in frame.columns:
        return frame["close"].astype(float).ewm(span=5, adjust=False).mean()
    return None


def evaluate_ema5_kc_center_firewall(
    side: str,
    frame_1m,
    frame_3m,
    *,
    center_ratio_min: float = EMA5_KC_CENTER_RATIO_MIN,
    min_kc_width_ratio: float = EMA5_KC_MIN_WIDTH_RATIO,
    min_warmup_bars: int = EMA5_KC_MIN_WARMUP_BARS,
    min_ema5_slope_ratio: float = MIN_EMA5_SLOPE_RATIO,
) -> tuple[bool, str, dict]:
    """Agile pre-entry numeric firewall blocking new entries when 1m EMA5 sits in KC center or is flat.

    - Requires >= 30 valid bars on 1m & 3m (otherwise BLOCK_DATA_NOT_READY -> WAIT_ENTRY).
    - Blocks extreme dead-fish squeeze (kc_width / kc_mid < min_kc_width_ratio).
    - Blocks 1m EMA5 inside ±8% KC center (abs(ema5 - kc_mid) / kc_width < center_ratio_min).
    - Blocks flat 1m EMA5 (abs(ema5 - prev_ema5) / kc_width < min_ema5_slope_ratio -> BLOCK_EMA5_FLAT).
    - Current bar [-1] only; allows doji; requires strict slope (> for LONG, < for SHORT); stateless (no cooldown).
    """
    side_u = str(side or "").upper()
    if side_u not in {"LONG", "SHORT"}:
        return False, "BLOCK_DATA_NOT_READY", {"ema5_kc_center_ratio_pct": "--", "ema5_slope_ratio_pct": "--"}

    if frame_1m is None or frame_3m is None or len(frame_1m) < min_warmup_bars or len(frame_3m) < min_warmup_bars:
        return False, "BLOCK_DATA_NOT_READY", {"ema5_kc_center_ratio_pct": "--", "ema5_slope_ratio_pct": "--", "reason": "WARMUP_BARS_INSUFFICIENT"}

    ema5_1m_s = _compute_ema5_series(frame_1m)
    ema5_3m_s = _compute_ema5_series(frame_3m)
    if ema5_1m_s is None or ema5_3m_s is None:
        return False, "BLOCK_DATA_NOT_READY", {"ema5_kc_center_ratio_pct": "--", "ema5_slope_ratio_pct": "--", "reason": "EMA5_MISSING"}

    try:
        close_1m = float(frame_1m["close"].iloc[-1])
        ema5_1m = float(ema5_1m_s.iloc[-1])
        prev_ema5_1m = float(ema5_1m_s.iloc[-2])
        kc_upper_1m = float(frame_1m["kc_upper"].iloc[-1])
        kc_mid_1m = float(frame_1m["kc_middle"].iloc[-1])
        kc_lower_1m = float(frame_1m["kc_lower"].iloc[-1])
        ema5_3m = float(ema5_3m_s.iloc[-1])
        kc_mid_3m = float(frame_3m["kc_middle"].iloc[-1])
    except (KeyError, TypeError, ValueError, IndexError):
        return False, "BLOCK_DATA_NOT_READY", {"ema5_kc_center_ratio_pct": "--", "ema5_slope_ratio_pct": "--", "reason": "COLUMNS_INVALID"}

    vals = (close_1m, ema5_1m, prev_ema5_1m, kc_upper_1m, kc_mid_1m, kc_lower_1m, ema5_3m, kc_mid_3m)
    kc_width = kc_upper_1m - kc_lower_1m
    if not all(math.isfinite(v) for v in vals) or kc_mid_1m <= 0 or kc_width <= 0:
        return False, "BLOCK_DATA_NOT_READY", {"ema5_kc_center_ratio_pct": "--", "ema5_slope_ratio_pct": "--", "reason": "NAN_OR_NONPOSITIVE"}

    ema5_mid_dist = abs(ema5_1m - kc_mid_1m)
    center_ratio = ema5_mid_dist / kc_width
    kc_width_ratio = kc_width / kc_mid_1m
    ema5_slope_ratio = abs(ema5_1m - prev_ema5_1m) / kc_width
    details = {
        "ema5_kc_center_ratio": round(center_ratio, 4),
        "ema5_kc_center_ratio_pct": f"{center_ratio * 100.0:.1f}%",
        "ema5_slope_ratio": round(ema5_slope_ratio, 5),
        "ema5_slope_ratio_pct": f"{ema5_slope_ratio * 100.0:.2f}%",
        "kc_width_ratio": round(kc_width_ratio, 6),
        "cooldown_applied": False,
    }

    # 1. 極窄死魚盤過濾
    if kc_width_ratio < min_kc_width_ratio:
        return False, "BLOCK_EMA5_IN_KC_CENTER", {**details, "sub_reason": "DEAD_FISH_NARROW_KC"}

    # 2. 正中央 ±8% 貼合區攔截（暫緩不冷卻）
    if center_ratio < center_ratio_min:
        return False, "BLOCK_EMA5_IN_KC_CENTER", {**details, "sub_reason": "EMA5_IN_CENTER_BAND"}

    # 2.5 橫盤走平攔截（單根變化小於 KC 寬度 0.8% 或完全走平，暫緩不冷卻、當根秒解鎖）
    if ema5_slope_ratio < min_ema5_slope_ratio or ema5_1m == prev_ema5_1m:
        return False, "BLOCK_EMA5_FLAT", {**details, "sub_reason": "EMA5_SLOPE_FLAT"}

    # 3. 多空放行必要條件（允許十字星，方向嚴格向上/向下，3m 方向不逆勢）
    if side_u == "LONG":
        if not (close_1m > ema5_1m > kc_mid_1m and ema5_1m > prev_ema5_1m):
            return False, "BLOCK_EMA5_IN_KC_CENTER", {**details, "sub_reason": "1M_LONG_ALIGNMENT_FAIL"}
        if not (ema5_3m >= kc_mid_3m):
            return False, "BLOCK_EMA5_IN_KC_CENTER", {**details, "sub_reason": "3M_COUNTER_TREND_LONG"}
        return True, "PERMIT_EMA5_OUTSIDE_KC_CENTER", details
    else:
        if not (close_1m < ema5_1m < kc_mid_1m and ema5_1m < prev_ema5_1m):
            return False, "BLOCK_EMA5_IN_KC_CENTER", {**details, "sub_reason": "1M_SHORT_ALIGNMENT_FAIL"}
        if not (ema5_3m <= kc_mid_3m):
            return False, "BLOCK_EMA5_IN_KC_CENTER", {**details, "sub_reason": "3M_COUNTER_TREND_SHORT"}
        return True, "PERMIT_EMA5_OUTSIDE_KC_CENTER", details


# ===========================================================================
# 鎖利後趨勢延續接回（TTL=3 根 1M、單波段上限 2 次）＆ 飽滿突破豁免 1.8 倍空間
# ===========================================================================
PROFIT_LOCK_REENTRY_TTL_BARS = 3
PROFIT_LOCK_REENTRY_MAX_PER_WAVE = 2
DEAD_FISH_TOTAL_WIDTH_FEE_MULT = 3.5


def is_full_body_breakout_bar(row, side: str) -> bool:
    """Return True if closed 1M bar is a full-body breakout (body > 35% kc_width & wick < 0.8 * body)."""
    side_u = str(side or "").upper()
    try:
        o = float(row["open"])
        c = float(row["close"])
        h = float(row["high"])
        l = float(row["low"])
        kc_w = float(row["kc_upper"]) - float(row["kc_lower"])
    except (KeyError, TypeError, ValueError):
        return False
    if kc_w <= 0:
        return False
    body = abs(c - o)
    if body <= 0.35 * kc_w:
        return False
    if side_u == "LONG":
        return (c > o) and ((h - c) < 0.8 * body)
    if side_u == "SHORT":
        return (c < o) and ((c - l) < 0.8 * body)
    return False


def evaluate_profit_lock_reentry(
    side: str,
    closed_1m,
    closed_5m,
    quote_val: float,
    *,
    last_exit_reason: str,
    last_exit_price: float,
    bars_since_last_exit: int,
    re_entry_count_in_wave: int,
    fee_rate: float = 0.0005,
) -> tuple[bool, str, str, dict]:
    """Symmetric profit-lock trend continuation re-entry (exempts 1.8x room limit, keeps 3.5x dead-fish width)."""
    side_u = str(side or "").upper()
    if side_u not in {"LONG", "SHORT"}:
        return False, "BLOCKED_INVALID_SIDE", "無效方向", {}
    if str(last_exit_reason or "").upper() != "PROFIT_LOCK_EXIT":
        return False, "BLOCKED_REENTRY_NOT_PROFIT_LOCK", "非鎖利平倉禁接回", {}
    if bars_since_last_exit < 1 or bars_since_last_exit > PROFIT_LOCK_REENTRY_TTL_BARS:
        return False, "BLOCKED_REENTRY_TTL_EXPIRED", "延續接回視窗已過期", {"bars_since_exit": bars_since_last_exit}
    if re_entry_count_in_wave >= PROFIT_LOCK_REENTRY_MAX_PER_WAVE:
        return False, "BLOCKED_REENTRY_WAVE_LIMIT", "單波段延續接回已達2次上限", {"re_entry_count_in_wave": re_entry_count_in_wave}
    if closed_1m is None or len(closed_1m) < 4:
        return False, "BLOCK_DATA_NOT_READY", "暖機資料未就緒", {}

    row = closed_1m.iloc[-1]
    prev = closed_1m.iloc[-2]
    o, c, h, l = float(row["open"]), float(row["close"]), float(row["high"]), float(row["low"])
    mid, upper, lower = float(row["kc_middle"]), float(row["kc_upper"]), float(row["kc_lower"])
    prev_mid = float(prev["kc_middle"])
    round_trip_fee = quote_val * (2.0 * max(float(fee_rate), 0.0002))

    # 保留 3.5 倍死魚窄通道總寬度底線
    if (upper - lower) <= DEAD_FISH_TOTAL_WIDTH_FEE_MULT * round_trip_fee:
        return False, "BLOCKED_DEAD_FISH_NARROW_CHANNEL", "死魚窄通道禁開", {}

    # 防追價價格紀律：±0.5 倍雙邊手續費
    if last_exit_price > 0:
        if side_u == "LONG" and quote_val > last_exit_price + 0.5 * round_trip_fee:
            return False, "BLOCKED_REENTRY_PRICE_CHASE", "延續接回價偏離過遠等待", {}
        if side_u == "SHORT" and quote_val < last_exit_price - 0.5 * round_trip_fee:
            return False, "BLOCKED_REENTRY_PRICE_CHASE", "延續接回價偏離過遠等待", {}

    # 趨勢與均線同向（MA1/MA3 雙線同向站上/跌破 1M KC 中軌 + 順向實體影線 <= 1.2x）
    closes = closed_1m["close"].astype(float)
    ma1, ma1_p = float(closes.iloc[-1]), float(closes.iloc[-2])
    ma3_s = closes.rolling(3).mean()
    ma3, ma3_p = float(ma3_s.iloc[-1]), float(ma3_s.iloc[-2])
    body = abs(c - o)
    if side_u == "LONG":
        if not (mid > prev_mid and ma1 > ma3 and ma1 > ma1_p and ma3 > ma3_p and ma1 > mid and ma3 > mid and c > o and (h - c) <= 2.0 * max(body, 1e-12)):
            return False, "BLOCKED_REENTRY_TREND_NOT_ALIGNED", "延續接回趨勢未對齊", {}
    else:
        if not (mid < prev_mid and ma1 < ma3 and ma1 < ma1_p and ma3 < ma3_p and ma1 < mid and ma3 < mid and c < o and (c - l) <= 2.0 * max(body, 1e-12)):
            return False, "BLOCKED_REENTRY_TREND_NOT_ALIGNED", "延續接回趨勢未對齊", {}

    if closed_5m is not None and len(closed_5m) >= 2:
        col5 = "ema7" if "ema7" in closed_5m.columns else ("kc_middle" if "kc_middle" in closed_5m.columns else "close")
        e5_c, e5_p = float(closed_5m[col5].iloc[-1]), float(closed_5m[col5].iloc[-2])
        if side_u == "LONG" and e5_c < e5_p:
            return False, "BLOCKED_LOBSTER_5M_EMA_STEEP_DOWN_LONG", "5M中軌仍向下壓制禁多", {}
        if side_u == "SHORT" and e5_c > e5_p:
            return False, "BLOCKED_LOBSTER_5M_EMA_STEEP_UP_SHORT", "5M中軌仍向上支撐禁空", {}

    return True, f"PERMIT_PROFIT_LOCK_REENTRY_{side_u}", "允許鎖利延續接回", {
        "exempt_1_8x_room": True,
        "next_re_entry_count_in_wave": re_entry_count_in_wave + 1,
    }


def evaluate_early_1m_breakout_entry(
    side: str,
    closed_1m,
    quote_val: float,
    *,
    tick_size: float = 1e-5,
    fee_rate: float = 0.0005,
) -> tuple[bool, str, str, dict]:
    """Agile 1M fast-line (MA1) breakout entry (with doji continuation tolerance & full-body 1.8x exemption)."""
    side_u = str(side or "").upper()
    if side_u not in {"LONG", "SHORT"} or closed_1m is None or len(closed_1m) < 4:
        return False, "BLOCK_DATA_NOT_READY", "暖機資料未就緒", {}

    row = closed_1m.iloc[-1]
    prev = closed_1m.iloc[-2]
    o, c, h, l = float(row["open"]), float(row["close"]), float(row["high"]), float(row["low"])
    po, pc = float(prev["open"]), float(prev["close"])
    mid, upper, lower = float(row["kc_middle"]), float(row["kc_upper"]), float(row["kc_lower"])
    prev_mid = float(prev["kc_middle"])
    curr_width = max(upper - lower, 1e-12)
    prev_width = max(float(prev["kc_upper"]) - float(prev["kc_lower"]), 1e-12)
    kc_expanding = curr_width > prev_width
    kc_contracting = curr_width < prev_width
    round_trip_fee = quote_val * (2.0 * max(float(fee_rate), 0.0002))

    # 死魚橫盤總寬度底線：3.5 倍手續費
    if curr_width <= DEAD_FISH_TOTAL_WIDTH_FEE_MULT * round_trip_fee:
        return False, "BLOCKED_DEAD_FISH_NARROW_CHANNEL", "死魚窄通道禁開", {}

    closes = closed_1m["close"].astype(float)
    ma1, ma1_p = float(closes.iloc[-1]), float(closes.iloc[-2])
    ma3_s = closes.rolling(3).mean()
    ma3, ma3_p = float(ma3_s.iloc[-1]), float(ma3_s.iloc[-2])
    body = abs(c - o)
    is_doji = body <= max(tick_size, 1e-9)

    if side_u == "LONG":
        if not (mid > prev_mid and ma1 > ma3 and ma1 > ma1_p and ma1 > mid):
            return False, "BLOCKED_EARLY_1M_LONG_NOT_ALIGNED", "1M快線未站上中軌禁多", {}
        if is_doji:
            if not (pc > po and c > mid):
                return False, "BLOCKED_LOBSTER_LONG_NO_BULL_CANDLE", "未收止跌陽線", {}
            confirm_tag = "十字星延續確認"
        else:
            if not (c > o and (h - c) <= 2.5 * body):
                return False, "BLOCKED_LOBSTER_LONG_NO_BULL_CANDLE", "未收止跌陽線", {}
            confirm_tag = "實體陽線確認"
        # 縮口極端乖離防接刀底線
        if kc_contracting and (quote_val - upper) > 0.8 * curr_width:
            return False, "BLOCKED_CONTRACTING_EXTREME_LONG", "縮口極端乖離防追多", {}
        # 妖幣通道開口噴發完全豁免外軌空間限制
        if kc_expanding and ma3 > ma3_p:
            return True, "PERMIT_MEME_EXPANSION_LONG", "妖幣開口破軌追多", {"doji_confirmed": is_doji, "kc_expanding": True}
        if not is_full_body_breakout_bar(row, "LONG") and (upper - quote_val) <= 0.6 * round_trip_fee:
            return False, "BLOCKED_LOBSTER_KC_ROOM_BELOW_FEE_0_6X", "通道空間不足0.6倍手續費", {}
        return True, "PERMIT_EARLY_1M_LONG", confirm_tag, {"doji_confirmed": is_doji}
    else:
        if not (mid < prev_mid and ma1 < ma3 and ma1 < ma1_p and ma1 < mid):
            return False, "BLOCKED_EARLY_1M_SHORT_NOT_ALIGNED", "1M快線未跌破中軌禁空", {}
        if is_doji:
            if not (pc < po and c < mid):
                return False, "BLOCKED_LOBSTER_SHORT_NO_BEAR_CANDLE", "未收轉弱陰線", {}
            confirm_tag = "十字星延續確認"
        else:
            if not (c < o and (c - l) <= 2.5 * body):
                return False, "BLOCKED_LOBSTER_SHORT_NO_BEAR_CANDLE", "未收轉弱陰線", {}
            confirm_tag = "實體陰線確認"
        # 縮口極端乖離防接刀底線
        if kc_contracting and (lower - quote_val) > 0.8 * curr_width:
            return False, "BLOCKED_CONTRACTING_EXTREME_SHORT", "縮口極端乖離防追空", {}
        # 妖幣通道開口噴發完全豁免外軌空間限制
        if kc_expanding and ma3 < ma3_p:
            return True, "PERMIT_MEME_EXPANSION_SHORT", "妖幣開口破軌追空", {"doji_confirmed": is_doji, "kc_expanding": True}
        if not is_full_body_breakout_bar(row, "SHORT") and (quote_val - lower) <= 0.6 * round_trip_fee:
            return False, "BLOCKED_LOBSTER_KC_ROOM_BELOW_FEE_0_6X", "通道空間不足0.6倍手續費", {}
        return True, "PERMIT_EARLY_1M_SHORT", confirm_tag, {"doji_confirmed": is_doji}


def evaluate_structure_break_flip(
    target_side: str,
    closed_1m,
    quote_val: float,
    *,
    whipsaw_cooldown_bars: int = 0,
    fee_rate: float = 0.0005,
) -> tuple[bool, str, str, dict]:
    """Symmetric trend-following flip after STRUCTURE_BREAK_EXIT (1.5x fee room, exempt from 15m open_count)."""
    side_u = str(target_side or "").upper()
    if whipsaw_cooldown_bars > 0:
        return False, "BLOCKED_WHIPSAW_COOLDOWN_4BARS", "震盪雙巴冷卻4根", {"remaining": whipsaw_cooldown_bars}
    if side_u not in {"LONG", "SHORT"} or closed_1m is None or len(closed_1m) < 3:
        return False, "BLOCK_DATA_NOT_READY", "暖機資料未就緒", {}

    row = closed_1m.iloc[-1]
    prev = closed_1m.iloc[-2]
    mid, upper, lower = float(row["kc_middle"]), float(row["kc_upper"]), float(row["kc_lower"])
    prev_mid = float(prev["kc_middle"])
    closes = closed_1m["close"].astype(float)
    ma1 = float(closes.iloc[-1])
    ma3 = float(closes.rolling(3).mean().iloc[-1])
    round_trip_fee = quote_val * (2.0 * max(float(fee_rate), 0.0002))

    if side_u == "LONG":
        if not (ma1 > ma3 and mid >= prev_mid):
            return False, "BLOCKED_FLIP_NOT_ALIGNED", "反手方向未對齊", {}
        if (upper - quote_val) <= 1.5 * round_trip_fee:
            return False, "BLOCKED_FLIP_ROOM_BELOW_1_5X", "反手空間不足1.5倍手續費", {}
        return True, "PERMIT_STRUCTURE_BREAK_FLIP_LONG", "破軌反手開多", {"count_in_15m_limit": False}
    else:
        if not (ma1 < ma3 and mid <= prev_mid):
            return False, "BLOCKED_FLIP_NOT_ALIGNED", "反手方向未對齊", {}
        if (quote_val - lower) <= 1.5 * round_trip_fee:
            return False, "BLOCKED_FLIP_ROOM_BELOW_1_5X", "反手空間不足1.5倍手續費", {}
        return True, "PERMIT_STRUCTURE_BREAK_FLIP_SHORT", "破軌反手開空", {"count_in_15m_limit": False}


# ===========================================================================
# 多空嚴格對稱「雙通道早進場」（通道 A 早期點火 + 通道 B 強勢突破棕色線兜底）
# ===========================================================================
DUAL_CH_EMA5_CENTER_MIN = 0.08
DUAL_CH_B_BREAK_ATR_MULT = 0.15
DUAL_CH_B_BREAK_PCT = 0.0008
CONSECUTIVE_LOSS_COOLDOWN_SEC = 600.0
POST_EXIT_COOLDOWN_SEC = 180.0
SINGLE_LOSS_COOLDOWN_SEC = 180.0
CONSECUTIVE_LOSS_LIMIT = 2
MAX_ENTRIES_30M = 2
MAX_ENTRIES_60M = 3

_CONSEC_LOSS_STATE: dict[str, dict] = {}
_ENTRY_RATE_TIMESTAMPS: dict[str, list[float]] = {}


def record_trade_entry_timestamp(symbol: str, *, now_ts: float | None = None) -> list[float]:
    """記錄開倉時間戳，供 30m(最多2筆) / 60m(最多3筆) 滑動時間窗頻率上限檢查。"""
    sym = str(symbol or "DEFAULT").upper()
    now_v = float(now_ts if now_ts is not None else time.time())
    ts_list = [t for t in _ENTRY_RATE_TIMESTAMPS.get(sym, []) if (now_v - t) <= 3600.0]
    ts_list.append(now_v)
    _ENTRY_RATE_TIMESTAMPS[sym] = ts_list
    return list(ts_list)


def clear_entry_rate_history(symbol: str) -> None:
    sym = str(symbol or "DEFAULT").upper()
    _ENTRY_RATE_TIMESTAMPS.pop(sym, None)


def check_entry_rate_limit(symbol: str, *, now_ts: float | None = None) -> tuple[bool, str, dict]:
    """滑動時間窗開倉頻率總閘門：30 分鐘內最多 2 筆、60 分鐘內最多 3 筆。"""
    sym = str(symbol or "DEFAULT").upper()
    now_v = float(now_ts if now_ts is not None else time.time())
    ts_list = [t for t in _ENTRY_RATE_TIMESTAMPS.get(sym, []) if (now_v - t) <= 3600.0]
    _ENTRY_RATE_TIMESTAMPS[sym] = ts_list
    cnt_30m = sum(1 for t in ts_list if (now_v - t) <= 1800.0)
    cnt_60m = len(ts_list)
    if cnt_30m >= MAX_ENTRIES_30M or cnt_60m >= MAX_ENTRIES_60M:
        return False, "BLOCK_RATE_LIMIT_MAX_TRADES", {
            "entries_30m": cnt_30m,
            "max_30m": MAX_ENTRIES_30M,
            "entries_60m": cnt_60m,
            "max_60m": MAX_ENTRIES_60M,
        }
    return True, "OK", {"entries_30m": cnt_30m, "entries_60m": cnt_60m}


def record_trade_exit_outcome(
    symbol: str,
    side: str,
    net_pnl: float,
    *,
    now_ts: float | None = None,
) -> dict:
    """平倉後一律強制 180 秒冷卻（不可提前解鎖）；連續 2 筆虧損強制 600 秒冷卻。"""
    sym = str(symbol or "DEFAULT").upper()
    side_u = str(side or "").upper()
    now_v = float(now_ts if now_ts is not None else time.time())
    st = _CONSEC_LOSS_STATE.setdefault(sym, {
        "consecutive_losses": 0,
        "last_loss_side": "",
        "last_loss_ts": 0.0,
        "cooldown_until_ts": 0.0,
        "cooldown_reason": "",
    })
    if float(net_pnl) > 0.0:
        st["consecutive_losses"] = 0
        st["last_loss_side"] = ""
        st["last_loss_ts"] = 0.0
        st["cooldown_until_ts"] = max(float(st.get("cooldown_until_ts") or 0.0), now_v + 180.0)
        st["cooldown_reason"] = "COOLDOWN_POST_EXIT_3M"
        return dict(st)
    if float(net_pnl) < 0.0:
        st["consecutive_losses"] = int(st.get("consecutive_losses") or 0) + 1
        st["last_loss_side"] = side_u
        st["last_loss_ts"] = now_v
        if st["consecutive_losses"] >= CONSECUTIVE_LOSS_LIMIT:
            st["cooldown_until_ts"] = max(float(st.get("cooldown_until_ts") or 0.0), now_v + 600.0)
            st["cooldown_reason"] = "COOLDOWN_CONSECUTIVE_LOSS_10M"
        else:
            st["cooldown_until_ts"] = max(float(st.get("cooldown_until_ts") or 0.0), now_v + 180.0)
            st["cooldown_reason"] = "COOLDOWN_POST_EXIT_3M"
        return dict(st)
    st["cooldown_until_ts"] = max(float(st.get("cooldown_until_ts") or 0.0), now_v + 180.0)
    st["cooldown_reason"] = "COOLDOWN_POST_EXIT_3M"
    return dict(st)


def get_last_loss_side(symbol: str) -> str:
    sym = str(symbol or "DEFAULT").upper()
    st = _CONSEC_LOSS_STATE.get(sym) or {}
    return str(st.get("last_loss_side") or "").upper()


def clear_loss_cooldown(symbol: str) -> None:
    sym = str(symbol or "DEFAULT").upper()
    st = _CONSEC_LOSS_STATE.get(sym)
    if isinstance(st, dict):
        st["consecutive_losses"] = 0
        st["last_loss_side"] = ""
        st["last_loss_ts"] = 0.0
        st["cooldown_until_ts"] = 0.0
        st["cooldown_reason"] = ""


def check_loss_cooldown_reason(
    symbol: str,
    *,
    now_ts: float | None = None,
) -> tuple[bool, float, str]:
    """回傳 (is_cooling_down, remaining_seconds, reason_code)。"""
    sym = str(symbol or "DEFAULT").upper()
    now_v = float(now_ts if now_ts is not None else time.time())
    st = _CONSEC_LOSS_STATE.get(sym) or {}
    until_ts = float(st.get("cooldown_until_ts") or 0.0)
    if until_ts > now_v:
        return True, round(until_ts - now_v, 1), str(st.get("cooldown_reason") or "COOLDOWN_CONSECUTIVE_LOSS")
    return False, 0.0, ""


def check_consecutive_loss_cooldown(
    symbol: str,
    *,
    now_ts: float | None = None,
) -> tuple[bool, float]:
    """回傳 (is_cooling_down, remaining_seconds)。"""
    active, rem, _ = check_loss_cooldown_reason(symbol, now_ts=now_ts)
    return active, rem


def evaluate_symmetric_dual_channel_early_entry(
    side: str,
    closed_1m,
    closed_5m,
    quote_val: float,
    *,
    current_bar_ts: int = 0,
    last_exit_bar_ts: int = 0,
    cooldown_until_ts: float = 0.0,
    now_ts: float | None = None,
    fee_rate: float = 0.0005,
    position_amt: float = 0.0,
    has_pending_exit: bool = False,
    closed_15m=None,
    consecutive_loss_cooldown_until_ts: float = 0.0,
    symbol: str = "",
    last_loss_side: str = "",
) -> tuple[bool, str, str, dict]:
    """Symmetric LONG/SHORT dual-channel early entry (Channel A early ignition OR Channel B HTF breakout)."""
    side_u = str(side or "").upper()
    if side_u not in {"LONG", "SHORT"}:
        return False, "BLOCK_DATA_NOT_READY", "無效方向", {}

    # 0. 淨空倉前置硬鎖（防狀態衝突與 STEP4_MANUAL_REVIEW_HALT）
    if abs(float(position_amt or 0.0)) > 1e-12 or bool(has_pending_exit):
        return False, "BLOCKED_NON_FLAT_POSITION_LOCK", "仍有持倉或未結算平倉單禁開新倉", {
            "position_amt": float(position_amt or 0.0),
            "has_pending_exit": bool(has_pending_exit),
        }

    # 1. 同根 K 棒禁重開 ＋ 時間戳冷卻（嚴禁布林旗標）
    if current_bar_ts > 0 and last_exit_bar_ts == current_bar_ts:
        return False, "BLOCKED_SAME_BAR_REENTRY", "同根K棒平倉後禁重開", {}
    now_val = float(now_ts if now_ts is not None else time.time())
    # 硬性開倉頻率總閘門：滑動時間窗（30m<=2、60m<=3）＋ 無條件冷卻（取消提前解鎖後門）
    if symbol:
        _rl_ok, _rl_code, _rl_det = check_entry_rate_limit(symbol, now_ts=now_val)
        if not _rl_ok:
            return False, _rl_code, "觸及開倉頻率上限，強制空手觀望", _rl_det
    if float(consecutive_loss_cooldown_until_ts or 0.0) > now_val:
        return False, "COOLDOWN_CONSECUTIVE_LOSS_10M", "冷卻時間未滿禁止開倉", {
            "cooldown_remaining_sec": round(float(consecutive_loss_cooldown_until_ts) - now_val, 1),
        }
    if symbol:
        _sym_cd, _sym_rem, _sym_code = check_loss_cooldown_reason(symbol, now_ts=now_val)
        if _sym_cd:
            return False, _sym_code, "冷卻時間未滿禁止開倉", {
                "cooldown_remaining_sec": _sym_rem,
            }
    if float(cooldown_until_ts or 0.0) > now_val:
        return False, "BLOCKED_COOLDOWN_UNTIL_TS", "冷卻時間未到暫緩反手", {"cooldown_remaining_sec": round(float(cooldown_until_ts) - now_val, 1)}

    if closed_1m is None or len(closed_1m) < 3 or quote_val <= 0:
        return False, "BLOCK_DATA_NOT_READY", "暖機資料未就緒", {}

    closes_1m = closed_1m["close"].astype(float)
    c1 = float(closes_1m.iloc[-1])
    mid1 = float(closed_1m["kc_middle"].iloc[-1])
    mid1_prev = float(closed_1m["kc_middle"].iloc[-2])
    u1 = float(closed_1m["kc_upper"].iloc[-1])
    l1 = float(closed_1m["kc_lower"].iloc[-1])
    kc_w = u1 - l1
    atr1 = float(closed_1m["atr"].iloc[-1]) if "atr" in closed_1m.columns else 0.0
    if not math.isfinite(atr1) or atr1 < 0:
        atr1 = 0.0
    ema5_raw = closed_1m["ema5"].iloc[-1] if "ema5" in closed_1m.columns else None
    try:
        ema5_f = float(ema5_raw) if ema5_raw is not None else float("nan")
    except (TypeError, ValueError):
        ema5_f = float("nan")
    ema5_valid = math.isfinite(ema5_f) and ema5_f > 0.0
    ema5_s = closed_1m["ema5"].astype(float) if "ema5" in closed_1m.columns else closes_1m.ewm(span=5, adjust=False).mean()
    try:
        ema5 = float(ema5_s.iloc[-1])
    except (TypeError, ValueError):
        ema5 = float("nan")
    try:
        ema5_prev = float(ema5_s.iloc[-2])
    except (TypeError, ValueError):
        ema5_prev = float("nan")
    if "ema5" not in closed_1m.columns and math.isfinite(ema5) and ema5 > 0.0:
        ema5_valid = True

    if not all(math.isfinite(v) for v in (c1, mid1, mid1_prev, u1, l1)) or kc_w <= 0:
        return False, "BLOCK_DATA_NOT_READY", "暖機資料未就緒", {}

    # 2. 極端低波動成本底線調高至 2.5 × 雙邊手續費（通道 A 與通道 B 皆須滿足，窄幅震盪直接空手）
    round_trip_fee = quote_val * (2.0 * max(float(fee_rate), 0.0002))
    if kc_w < 2.5 * round_trip_fee:
        return False, "BLOCKED_EXTREME_LOW_VOL_COST_FLOOR", "1M通道寬度不足覆蓋2.5倍雙邊手續費", {
            "kc_width": kc_w,
            "min_cost_width": 2.5 * round_trip_fee,
        }

    # 取得大週期結構線（棕色線 frame_5m["kc_middle"]），無效時自動降級 Fallback
    htf_valid = False
    htf_curr = htf_prev = htf_prev2 = 0.0
    if closed_5m is not None and len(closed_5m) >= 3:
        col_htf = "kc_middle" if "kc_middle" in closed_5m.columns else ("ema20" if "ema20" in closed_5m.columns else "")
        if col_htf:
            try:
                _c, _p, _p2 = float(closed_5m[col_htf].iloc[-1]), float(closed_5m[col_htf].iloc[-2]), float(closed_5m[col_htf].iloc[-3])
                if all(math.isfinite(v) and v > 0 for v in (_c, _p, _p2)):
                    htf_curr, htf_prev, htf_prev2 = _c, _p, _p2
                    htf_valid = True
            except (KeyError, TypeError, ValueError, IndexError):
                htf_valid = False

    # 3. 多空嚴格對稱 EMA5 位置硬性確認（關閉盤中未收線搶進，一律以已收線收盤價 ＋ 即時報價微緩衝 tick_tol 判定）
    intrabar_htf_break_long = False
    intrabar_htf_break_short = False
    if ema5_valid:
        tick_tol = max(0.10 * atr1, 0.0005 * ema5)
        if side_u == "LONG" and not (c1 > ema5 and quote_val >= (ema5 - tick_tol)):
            return False, "BLOCK_LONG_PRICE_BELOW_EMA5", "收盤或即時價位於EMA5下方禁多", {
                "close_1m": c1, "ema5_1m": ema5, "quote": quote_val, "tick_tol": tick_tol,
            }
        if side_u == "SHORT" and not (c1 < ema5 and quote_val <= (ema5 + tick_tol)):
            return False, "BLOCK_SHORT_PRICE_ABOVE_EMA5", "收盤或即時價位於EMA5上方禁空", {
                "close_1m": c1, "ema5_1m": ema5, "quote": quote_val, "tick_tol": tick_tol,
            }

    # 3b. 多空嚴格對稱：1M KC 中軌同側位置 ＋ 陰陽線方向確認（明確不限制 1M KC 中軌斜率，避免延誤 V 轉）
    o1 = float(closed_1m["open"].iloc[-1]) if "open" in closed_1m.columns else c1
    if side_u == "LONG":
        if not (c1 > mid1 and ((not ema5_valid) or ema5 > mid1)):
            return False, "BLOCK_LONG_BELOW_1M_KC_MID", "價格或EMA5未站穩1M KC中軌上方禁多", {
                "close_1m": c1, "ema5_1m": ema5, "kc_mid_1m": mid1,
            }
        if not (c1 > o1):
            return False, "BLOCK_LONG_BEARISH_CANDLE", "已收線為陰線或十字線，禁止開多", {
                "open_1m": o1, "close_1m": c1,
            }
    else:
        if not (c1 < mid1 and ((not ema5_valid) or ema5 < mid1)):
            return False, "BLOCK_SHORT_ABOVE_1M_KC_MID", "價格或EMA5未跌破1M KC中軌下方禁空", {
                "close_1m": c1, "ema5_1m": ema5, "kc_mid_1m": mid1,
            }
        if not (c1 < o1):
            return False, "BLOCK_SHORT_BULLISH_CANDLE", "已收線為陽線或十字線，禁止開空", {
                "open_1m": o1, "close_1m": c1,
            }

    # 1M 核心動能斜率（即時相鄰差值 val[-1] - val[-2]）與輕量 EMA5 最小有效斜率門檻 ＋ 轉向第一根強力動能豁免
    m1_up = (mid1 - mid1_prev) > 0.0
    m1_dn = (mid1 - mid1_prev) < 0.0
    ema5_slope_valid = ema5_valid and math.isfinite(ema5_prev)
    ema5_delta = (ema5 - ema5_prev) if ema5_slope_valid else 0.0
    base_min_ema5_slope = (
        max(0.025 * atr1, 0.00012 * ema5)
        if (ema5_slope_valid and atr1 > 0.0)
        else 0.0
    )
    min_slope_a = base_min_ema5_slope
    min_slope_b = 0.6 * base_min_ema5_slope
    strong_body_long = bool(atr1 > 0.0 and (c1 - o1) > 0.7 * atr1 and ema5_delta > 0.0)
    strong_body_short = bool(atr1 > 0.0 and (o1 - c1) > 0.7 * atr1 and ema5_delta < 0.0)
    e5_up = (not ema5_slope_valid) or (ema5_delta > min_slope_a) or strong_body_long
    e5_dn = (not ema5_slope_valid) or (ema5_delta < -min_slope_a) or strong_body_short
    e5_up_b = (not ema5_slope_valid) or (ema5_delta > min_slope_b) or strong_body_long
    e5_dn_b = (not ema5_slope_valid) or (ema5_delta < -min_slope_b) or strong_body_short
    ema5_center_ratio = (abs(ema5 - mid1) / kc_w) if ema5_valid else 1.0

    # 15M KC 中軌逆勢判定（供通道 B 標記 counter_15m_trend，縮短橫盤超時至 4 根）
    counter_15m_trend = False
    if closed_15m is not None and len(closed_15m) >= 2 and "kc_middle" in closed_15m.columns:
        try:
            _m15_c = float(closed_15m["kc_middle"].iloc[-1])
            _m15_p = float(closed_15m["kc_middle"].iloc[-2])
            if math.isfinite(_m15_c) and math.isfinite(_m15_p):
                if side_u == "LONG" and (_m15_c - _m15_p) < 0.0:
                    counter_15m_trend = True
                elif side_u == "SHORT" and (_m15_c - _m15_p) > 0.0:
                    counter_15m_trend = True
        except (KeyError, TypeError, ValueError, IndexError):
            counter_15m_trend = False

    ch_b_buf = max(DUAL_CH_B_BREAK_ATR_MULT * atr1, DUAL_CH_B_BREAK_PCT * htf_curr) if htf_valid else 0.0

    # ── 通道 B（強勢突破大週期結構線接力開倉，多空嚴格對稱，含防毛刺緩衝與極端天地針過濾）──
    # 允許 1M KC 中軌剛轉平（LONG: >= 0 / SHORT: <= 0）且豁免貼近/微幅超出 1M 外軌之夾殺
    m1_ge_flat = (mid1 - mid1_prev) >= 0.0
    m1_le_flat = (mid1 - mid1_prev) <= 0.0
    o1 = float(closed_1m["open"].iloc[-1]) if "open" in closed_1m.columns else c1
    h1 = float(closed_1m["high"].iloc[-1]) if "high" in closed_1m.columns else max(o1, c1)
    lo1 = float(closed_1m["low"].iloc[-1]) if "low" in closed_1m.columns else min(o1, c1)
    body1 = abs(c1 - o1)
    upper_wick1 = max(0.0, h1 - max(o1, c1))
    lower_wick1 = max(0.0, min(o1, c1) - lo1)
    extreme_blowoff_long = (
        atr1 > 0.0
        and (body1 > 3.0 * atr1 or (upper_wick1 > 2.5 * max(body1, 0.2 * atr1) and upper_wick1 > 1.2 * atr1))
    )
    extreme_blowoff_short = (
        atr1 > 0.0
        and (body1 > 3.0 * atr1 or (lower_wick1 > 2.5 * max(body1, 0.2 * atr1) and lower_wick1 > 1.2 * atr1))
    )
    if htf_valid:
        # 通道 B 新鮮度限制：僅限剛突破／剛跌破大週期棕色線後 1～2 根已收線 K 棒內觸發，超過 2 根不追高追低
        c_prev1 = float(closes_1m.iloc[-2]) if len(closes_1m) >= 2 else c1
        c_prev2 = float(closes_1m.iloc[-3]) if len(closes_1m) >= 3 else c1
        within_2_bars_long = (c_prev2 <= htf_curr) or (c_prev1 <= htf_curr) or (intrabar_htf_break_long and c1 <= htf_curr)
        within_2_bars_short = (c_prev2 >= htf_curr) or (c_prev1 >= htf_curr) or (intrabar_htf_break_short and c1 >= htf_curr)
        fresh_break_long = ((c1 > (htf_curr + ch_b_buf)) or intrabar_htf_break_long) and within_2_bars_long
        fresh_break_short = ((c1 < (htf_curr - ch_b_buf)) or intrabar_htf_break_short) and within_2_bars_short
        _ch_b_meta = {
            "channel": "B",
            "ch_b_buf": ch_b_buf,
            "relay_exempt_1m_band": True,
            "counter_15m_trend": counter_15m_trend,
            "stagnant_bar_limit": 4 if counter_15m_trend else 8,
            "intrabar_break": intrabar_htf_break_long if side_u == "LONG" else intrabar_htf_break_short,
        }
        # 通道 B：同步要求 5M 棕色線有方向（當 5M ATR 有效時），禁止在 5M 水平橫盤時來回穿線開單
        _ch_b_atr_5m = 0.0
        if closed_5m is not None and "atr" in closed_5m.columns:
            try:
                _a5_b = float(closed_5m["atr"].iloc[-1])
                if math.isfinite(_a5_b) and _a5_b > 0.0:
                    _ch_b_atr_5m = _a5_b
            except (KeyError, TypeError, ValueError, IndexError):
                _ch_b_atr_5m = 0.0
        _ch_b_htf_dir_ok = True
        if _ch_b_atr_5m > 0.0:
            _ch_b_htf_slope = htf_curr - htf_prev
            _ch_b_htf_dir_ok = (_ch_b_htf_slope > 0.012 * _ch_b_atr_5m) if side_u == "LONG" else (_ch_b_htf_slope < -0.012 * _ch_b_atr_5m)

        if side_u == "LONG" and fresh_break_long and _ch_b_htf_dir_ok and not extreme_blowoff_long:
            if atr1 > 0.0 and c1 > (u1 + 0.35 * atr1):
                return False, "BLOCK_CHANNEL_B_AT_EXTREME_BAND", "通道B已衝出1M上軌0.35ATR禁追多", {
                    "close_1m": c1, "kc_upper": u1, "atr_1m": atr1,
                }
            if e5_up_b or intrabar_htf_break_long:
                return True, "PERMIT_EARLY_CHANNEL_B_LONG", "通道B極速突破棕色線開多", _ch_b_meta
            return False, "BLOCK_LONG_EMA5_FLAT", "1M EMA5走平禁開多", {
                "ema5_delta": ema5_delta, "min_ema5_slope": min_slope_b, "channel": "B",
            }
        if side_u == "SHORT" and fresh_break_short and _ch_b_htf_dir_ok and not extreme_blowoff_short:
            if atr1 > 0.0 and c1 < (l1 - 0.35 * atr1):
                return False, "BLOCK_CHANNEL_B_AT_EXTREME_BAND", "通道B已跌破1M下軌0.35ATR禁追空", {
                    "close_1m": c1, "kc_lower": l1, "atr_1m": atr1,
                }
            if e5_dn_b or intrabar_htf_break_short:
                return True, "PERMIT_EARLY_CHANNEL_B_SHORT", "通道B極速跌破棕色線開空", _ch_b_meta
            return False, "BLOCK_SHORT_EMA5_FLAT", "1M EMA5走平禁開空", {
                "ema5_delta": ema5_delta, "min_ema5_slope": min_slope_b, "channel": "B",
            }

    # ── 通道 A（早期趨勢點火：±8% 盤整過濾 ＋ 大週期未劇烈反向加速即放行）──
    if ema5_center_ratio < DUAL_CH_EMA5_CENTER_MIN:
        return False, "BLOCK_EMA5_IN_KC_CENTER_8PCT", "EMA5貼中軌±8%盤整禁開", {"center_ratio": round(ema5_center_ratio, 4)}

    htf_ok = True
    if htf_valid:
        s_curr = htf_curr - htf_prev
        s_prev = htf_prev - htf_prev2
        atr_5m_val = 0.0
        if closed_5m is not None and "atr" in closed_5m.columns:
            try:
                _a5 = float(closed_5m["atr"].iloc[-1])
                if math.isfinite(_a5) and _a5 > 0.0:
                    atr_5m_val = _a5
            except (KeyError, TypeError, ValueError, IndexError):
                atr_5m_val = 0.0
        if atr_5m_val > 0.0:
            # 通道 A 嚴格要求大週期棕色線本身達最小有效斜率（擋掉橫盤走平偷跑開單）
            if side_u == "LONG":
                htf_ok = s_curr > 0.012 * atr_5m_val
            else:
                htf_ok = s_curr < -0.012 * atr_5m_val
        else:
            if side_u == "LONG":
                htf_ok = not (s_curr < 0.0 and s_prev < 0.0 and abs(s_curr) > 1.5 * abs(s_prev))
            else:
                htf_ok = not (s_curr > 0.0 and s_prev > 0.0 and abs(s_curr) > 1.5 * abs(s_prev))
    if not htf_ok:
        code = "BLOCKED_HTF_STRONG_OPPOSING_LONG" if side_u == "LONG" else "BLOCKED_HTF_STRONG_OPPOSING_SHORT"
        return False, code, "大週期強勢逆向禁開", {}

    if side_u == "LONG":
        if not e5_up:
            return False, "BLOCK_LONG_EMA5_FLAT", "1M EMA5走平禁開多", {
                "ema5_delta": ema5_delta, "min_ema5_slope": min_slope_a, "channel": "A",
            }
        if not (((not ema5_valid) or ema5 > mid1) and c1 > mid1):
            return False, "BLOCK_LONG_BELOW_1M_KC_MID", "價格或EMA5未站穩1M KC中軌上方禁多", {}
        if htf_valid and c1 < htf_curr and (htf_curr - quote_val) <= 1.5 * round_trip_fee:
            return False, "BLOCKED_CHANNEL_A_HTF_ROOM_LONG", "距棕色線空間不足禁多", {}
        return True, "PERMIT_EARLY_CHANNEL_A_LONG", "通道A早期點火開多", {"channel": "A", "htf_fallback": not htf_valid}
    else:
        if not e5_dn:
            return False, "BLOCK_SHORT_EMA5_FLAT", "1M EMA5走平禁開空", {
                "ema5_delta": ema5_delta, "min_ema5_slope": min_slope_a, "channel": "A",
            }
        if not (((not ema5_valid) or ema5 < mid1) and c1 < mid1):
            return False, "BLOCK_SHORT_ABOVE_1M_KC_MID", "價格或EMA5未跌破1M KC中軌下方禁空", {}
        if htf_valid and c1 > htf_curr and (quote_val - htf_curr) <= 1.5 * round_trip_fee:
            return False, "BLOCKED_CHANNEL_A_HTF_ROOM_SHORT", "距棕色線空間不足禁空", {}
        return True, "PERMIT_EARLY_CHANNEL_A_SHORT", "通道A早期點火開空", {"channel": "A", "htf_fallback": not htf_valid}


# ===========================================================================
# 多空嚴格對稱「有條件即時反手開倉」（Conditional Symmetric Flip）
# ===========================================================================
_STRUCTURAL_REVERSAL_EXIT_KEYWORDS = (
    "EMERGENCY_HTF_LINE_BREAK",
    "STRUCTURE_BREAK_EXIT",
    "EMERGENCY_1M_MID_CROSS",
    "REVERSAL",
)
_NON_REVERSAL_EXIT_KEYWORDS = (
    "PROFIT_LOCK",
    "STEP_LOCK",
    "TRAILING",
    "TAKE_PROFIT",
    "HARD_SL",
    "SPIKE_EXIT",
    "OUTER_COLLAPSE",
    "CIRCUIT_BREAKER",
    "SLOPE_STALL",
    "TIMEOUT",
    "MANUAL",
)


def is_structural_reversal_exit(exit_reason: str) -> bool:
    """僅限結構反轉平倉回傳 True；純移動鎖利或緊急風控止損回傳 False。"""
    r = str(exit_reason or "").upper()
    if not r:
        return False
    if any(k in r for k in _NON_REVERSAL_EXIT_KEYWORDS):
        return False
    return any(k in r for k in _STRUCTURAL_REVERSAL_EXIT_KEYWORDS)


def evaluate_conditional_symmetric_flip(
    exited_side: str,
    exit_reason: str,
    closed_1m,
    closed_5m,
    quote_val: float,
    *,
    symbol: str = "龙虾/USDT",
    now_ts: float | None = None,
    fee_rate: float = 0.0005,
    consecutive_loss_cooldown_until_ts: float = 0.0,
    closed_15m=None,
    position_amt: float = 0.0,
    local_ledger_cleared: bool = True,
    current_bar_ts: int = 0,
    last_flip_bar_ts: int = 0,
    available_balance: float | None = None,
    leverage: float = 5.0,
    safety_buffer_ratio: float = 0.92,
) -> tuple[bool, str, str, dict]:
    """多空嚴格對稱同根 K 線有條件即時反手評估（含歸零檢查、單根限1次、餘額重算與峰值歸零）。"""
    exited_u = str(exited_side or "").upper()
    if exited_u not in {"LONG", "SHORT"}:
        return False, "BLOCK_DATA_NOT_READY", "無效原持倉方向", {}
    target_side = "LONG" if exited_u == "SHORT" else "SHORT"
    side_zh = "多" if target_side == "LONG" else "空"

    # 0a. 前置安全確認：原持倉必須完全平倉歸零且本地帳本已清空
    if abs(float(position_amt or 0.0)) > 1e-12 or not bool(local_ledger_cleared):
        return (
            False,
            f"FLIP_{target_side}_BLOCKED_UNCLOSED_POS",
            "原持倉尚未完全平倉歸零，攔截反手",
            {"position_amt": float(position_amt or 0.0), "local_ledger_cleared": bool(local_ledger_cleared)},
        )

    # 0b. 單根 K 線最多反手 1 次
    if current_bar_ts > 0 and last_flip_bar_ts == current_bar_ts:
        return (
            False,
            f"FLIP_{target_side}_BLOCKED_SAME_BAR_LIMIT",
            "單根K線已反手一次，攔截同根重複反手",
            {"current_bar_ts": current_bar_ts},
        )

    # ① 平倉性質必須為「結構反轉平倉」
    if not is_structural_reversal_exit(exit_reason):
        return (
            False,
            f"FLIP_{target_side}_BLOCKED_NON_REVERSAL",
            "非結構反轉平倉，僅止盈不反手",
            {"exit_reason": str(exit_reason or ""), "target_side": target_side},
        )

    if closed_1m is None or len(closed_1m) < 3 or closed_5m is None or len(closed_5m) < 2 or quote_val <= 0:
        return False, f"FLIP_{target_side}_BLOCKED_FIREWALL", "暖機資料未就緒，禁止反手", {}

    # ② 5M 大週期趨勢與方向確認（防逆勢接刀／摸頂）
    col_htf = "kc_middle" if "kc_middle" in closed_5m.columns else ("ema20" if "ema20" in closed_5m.columns else "")
    if not col_htf:
        return False, f"FLIP_{target_side}_BLOCKED_FIREWALL", "缺少5M中軌資料，禁止反手", {}
    try:
        htf_curr = float(closed_5m[col_htf].iloc[-1])
        htf_prev = float(closed_5m[col_htf].iloc[-2])
        c1 = float(closed_1m["close"].iloc[-1])
        atr1 = float(closed_1m["atr"].iloc[-1]) if "atr" in closed_1m.columns else 0.0
    except (KeyError, TypeError, ValueError, IndexError):
        return False, f"FLIP_{target_side}_BLOCKED_FIREWALL", "5M中軌數值無效，禁止反手", {}
    if not all(math.isfinite(v) and v > 0 for v in (htf_curr, htf_prev, c1)):
        return False, f"FLIP_{target_side}_BLOCKED_FIREWALL", "5M中軌數值無效，禁止反手", {}
    if not math.isfinite(atr1) or atr1 < 0:
        atr1 = 0.0

    htf_buf = max(DUAL_CH_B_BREAK_ATR_MULT * atr1, DUAL_CH_B_BREAK_PCT * htf_curr)
    htf_slope = htf_curr - htf_prev
    if target_side == "LONG":
        if not (htf_slope >= 0.0 and c1 > (htf_curr + htf_buf)):
            return (
                False,
                "FLIP_LONG_BLOCKED_HTF_BEARISH",
                "5M中軌趨勢未轉向，攔截逆勢反手開多",
                {"htf_slope": htf_slope, "close_1m": c1, "htf_threshold": htf_curr + htf_buf},
            )
    else:
        if not (htf_slope <= 0.0 and c1 < (htf_curr - htf_buf)):
            return (
                False,
                "FLIP_SHORT_BLOCKED_HTF_BULLISH",
                "5M中軌趨勢未轉向，攔截逆勢反手開空",
                {"htf_slope": htf_slope, "close_1m": c1, "htf_threshold": htf_curr - htf_buf},
            )

    # ③ 完整通過 entry_firewall 雙向濾網（連虧冷卻 ＋ ±8% 中心區 ＋ 2.0x 手續費 ＋ EMA5 發散）
    now_v = float(now_ts if now_ts is not None else time.time())
    cl_active, cl_rem = check_consecutive_loss_cooldown(symbol, now_ts=now_v)
    if cl_active or float(consecutive_loss_cooldown_until_ts or 0.0) > now_v:
        return (
            False,
            f"FLIP_{target_side}_BLOCKED_FIREWALL",
            "未通過防火牆濾網或冷卻中",
            {"sub_reason": "COOLDOWN_CONSECUTIVE_LOSS", "cooldown_remaining_sec": cl_rem},
        )

    # 檢查 ±8% 盤整中心區（反手必檢）
    try:
        mid1 = float(closed_1m["kc_middle"].iloc[-1])
        u1 = float(closed_1m["kc_upper"].iloc[-1])
        l1 = float(closed_1m["kc_lower"].iloc[-1])
        kc_w = u1 - l1
        ema5_val = float(closed_1m["ema5"].iloc[-1]) if "ema5" in closed_1m.columns else float(closed_1m["close"].astype(float).ewm(span=5, adjust=False).mean().iloc[-1])
    except (KeyError, TypeError, ValueError, IndexError):
        return False, f"FLIP_{target_side}_BLOCKED_FIREWALL", "1M指標無效，禁止反手", {}
    if kc_w <= 0 or (abs(ema5_val - mid1) / kc_w) < DUAL_CH_EMA5_CENTER_MIN:
        return (
            False,
            f"FLIP_{target_side}_BLOCKED_FIREWALL",
            "未通過防火牆濾網或冷卻中",
            {"sub_reason": "BLOCK_EMA5_IN_KC_CENTER_8PCT"},
        )

    # 呼叫主防火牆（同根 K 棒反手豁免 same_bar_reentry，其餘 2.0x 手續費、EMA5 位置/斜率嚴格檢查）
    fw_ok, fw_code, _, fw_meta = evaluate_symmetric_dual_channel_early_entry(
        target_side,
        closed_1m,
        closed_5m,
        quote_val,
        current_bar_ts=0,
        last_exit_bar_ts=0,
        now_ts=now_v,
        fee_rate=fee_rate,
        consecutive_loss_cooldown_until_ts=consecutive_loss_cooldown_until_ts,
        closed_15m=closed_15m,
    )
    if not fw_ok:
        return (
            False,
            f"FLIP_{target_side}_BLOCKED_FIREWALL",
            "未通過防火牆濾網或冷卻中",
            {"sub_reason": fw_code, **(fw_meta or {})},
        )

    recomputed_notional = None
    if available_balance is not None and math.isfinite(float(available_balance)) and float(available_balance) > 0:
        recomputed_notional = round(float(available_balance) * float(safety_buffer_ratio) * float(leverage), 4)

    return (
        True,
        f"PERMIT_SYMMETRIC_FLIP_{target_side}",
        f"結構反轉即時反手開{side_zh}",
        {
            "flip_side": target_side,
            "chart_label": "反手買多" if target_side == "LONG" else "反手賣空",
            "exit_reason": str(exit_reason or ""),
            "htf_buf": htf_buf,
            "firewall_code": fw_code,
            "reset_profit_lock_state": True,
            "reset_peak_roi": 0.0,
            "recomputed_notional": recomputed_notional,
            **(fw_meta or {}),
        },
    )


# ===========================================================================
# 純淨 5M EMA 中軌開倉總閘門 ＋ 持久化冷卻/頻率/單日熔斷（多空嚴格對稱）
# ===========================================================================
_RISK_STATE_PATH = "data/lobster_risk_state.json"
DAILY_MAX_LOSS_PCT = 0.08  # 當日（UTC+8）累計淨虧損達 -8.0% 啟動熔斷


def _utc8_date_str(now_v: float) -> str:
    import datetime as _dt
    return _dt.datetime.fromtimestamp(now_v, _dt.timezone(_dt.timedelta(hours=8))).strftime("%Y-%m-%d")


def _load_persisted_risk_state(path: str = _RISK_STATE_PATH) -> dict:
    import json as _json
    import os as _os
    try:
        if _os.path.exists(path):
            with open(path, encoding="utf-8") as _f:
                d = _json.load(_f)
                if isinstance(d, dict):
                    return d
    except Exception:
        pass
    return {"entries": {}, "cooldowns": {}, "daily_pnl": {}}


def _save_persisted_risk_state(state: dict, path: str = _RISK_STATE_PATH) -> None:
    import json as _json
    import os as _os
    try:
        _os.makedirs(_os.path.dirname(path) or ".", exist_ok=True)
        tmp = f"{path}.tmp"
        with open(tmp, "w", encoding="utf-8") as _f:
            _json.dump(state, _f, ensure_ascii=False, indent=2)
        _os.replace(tmp, path)
    except Exception:
        pass


def persist_entry_timestamp(symbol: str, *, now_ts: float | None = None, state_path: str = _RISK_STATE_PATH) -> list[float]:
    now_v = float(now_ts if now_ts is not None else time.time())
    sym = str(symbol or "DEFAULT").upper()
    ts_list = record_trade_entry_timestamp(sym, now_ts=now_v)
    st = _load_persisted_risk_state(state_path)
    st.setdefault("entries", {})[sym] = ts_list
    _save_persisted_risk_state(st, state_path)
    return ts_list


def persist_exit_outcome(
    symbol: str,
    side: str,
    net_pnl: float,
    *,
    now_ts: float | None = None,
    state_path: str = _RISK_STATE_PATH,
) -> dict:
    now_v = float(now_ts if now_ts is not None else time.time())
    sym = str(symbol or "DEFAULT").upper()
    cd = record_trade_exit_outcome(sym, side, net_pnl, now_ts=now_v)
    st = _load_persisted_risk_state(state_path)
    st.setdefault("cooldowns", {})[sym] = cd
    day_key = _utc8_date_str(now_v)
    dp = st.setdefault("daily_pnl", {}).setdefault(sym, {})
    if dp.get("date") != day_key:
        dp["date"] = day_key
        dp["realized_pnl"] = 0.0
    dp["realized_pnl"] = round(float(dp.get("realized_pnl") or 0.0) + float(net_pnl), 6)
    _save_persisted_risk_state(st, state_path)
    return cd


def hydrate_risk_state_from_disk(symbol: str, *, now_ts: float | None = None, state_path: str = _RISK_STATE_PATH) -> dict:
    """重啟時從持久化檔案恢復冷卻、30/60m 開倉次數與當日（UTC+8）損益。"""
    now_v = float(now_ts if now_ts is not None else time.time())
    sym = str(symbol or "DEFAULT").upper()
    st = _load_persisted_risk_state(state_path)
    entries = [float(t) for t in (st.get("entries", {}).get(sym) or []) if (now_v - float(t)) <= 3600.0]
    if entries and sym not in _ENTRY_RATE_TIMESTAMPS:
        _ENTRY_RATE_TIMESTAMPS[sym] = entries
    cd = st.get("cooldowns", {}).get(sym)
    if isinstance(cd, dict) and sym not in _CONSEC_LOSS_STATE:
        _CONSEC_LOSS_STATE[sym] = dict(cd)
    return st


def check_daily_max_loss(
    symbol: str,
    *,
    starting_balance: float = 150.0,
    now_ts: float | None = None,
    state_path: str = _RISK_STATE_PATH,
) -> tuple[bool, float]:
    """回傳 (is_halted, daily_loss_pct)。當日 UTC+8 累計淨虧損達 -8.0% 啟動熔斷。"""
    now_v = float(now_ts if now_ts is not None else time.time())
    sym = str(symbol or "DEFAULT").upper()
    st = _load_persisted_risk_state(state_path)
    dp = (st.get("daily_pnl") or {}).get(sym) or {}
    if dp.get("date") != _utc8_date_str(now_v):
        return False, 0.0
    realized = float(dp.get("realized_pnl") or 0.0)
    base = max(float(starting_balance or 150.0), 1.0)
    loss_pct = realized / base
    return (loss_pct <= -DAILY_MAX_LOSS_PCT), round(loss_pct * 100.0, 2)


# ===========================================================================
# 單一不可繞過總閘門 final_entry_gate()（多空 100% 鏡像對稱・1M 提早進場・妖幣貼軌放寬・鎖利接回・破軌反手）
# ===========================================================================
_NORMAL_OPEN_15M_TS: dict[str, list[float]] = {}
NORMAL_OPEN_15M_MAX = 2


def record_normal_open_15m(symbol: str, *, now_ts: float | None = None) -> int:
    """僅「一般開倉」計入 open_count_15m；鎖利延續接回與破軌反手嚴禁呼叫此計數器。"""
    sym = str(symbol or "DEFAULT").upper()
    now_v = float(now_ts if now_ts is not None else time.time())
    ts_list = [t for t in _NORMAL_OPEN_15M_TS.get(sym, []) if (now_v - t) <= 900.0]
    ts_list.append(now_v)
    _NORMAL_OPEN_15M_TS[sym] = ts_list
    return len(ts_list)


def check_normal_open_15m_limit(symbol: str, *, now_ts: float | None = None) -> tuple[bool, int]:
    sym = str(symbol or "DEFAULT").upper()
    now_v = float(now_ts if now_ts is not None else time.time())
    ts_list = [t for t in _NORMAL_OPEN_15M_TS.get(sym, []) if (now_v - t) <= 900.0]
    _NORMAL_OPEN_15M_TS[sym] = ts_list
    return (len(ts_list) < NORMAL_OPEN_15M_MAX), len(ts_list)


def check_ribbon_bands_and_5m_ema5_flat(
    side_u: str,
    closed_1m,
    closed_5m,
) -> tuple[bool, str, str, dict]:
    """檢查 5M EMA5 走平、1M 均線糾結走平、KC 上下軌平行/收口（含大實體真突破豁免，多空 100% 鏡像對稱）。"""
    try:
        close_1m = closed_1m["close"].astype(float)
        open_1m = closed_1m["open"].astype(float) if "open" in closed_1m.columns else close_1m
        c1, o1 = float(close_1m.iloc[-1]), float(open_1m.iloc[-1])
        atr_1m = float(closed_1m["atr"].iloc[-1]) if "atr" in closed_1m.columns else 0.0
        if not math.isfinite(atr_1m) or atr_1m < 0:
            atr_1m = 0.0
        u_s = closed_1m["kc_upper"].astype(float) if "kc_upper" in closed_1m.columns else None
        l_s = closed_1m["kc_lower"].astype(float) if "kc_lower" in closed_1m.columns else None
        m_s = closed_1m["kc_middle"].astype(float) if "kc_middle" in closed_1m.columns else None
    except (KeyError, TypeError, ValueError, IndexError):
        return True, "OK", "", {}

    # 3. 大週期 5M EMA5 走平鈍化禁開（絕不豁免）
    htf_both_aligned = False
    if closed_5m is not None and len(closed_5m) >= 2:
        try:
            e5_5m_s = (
                closed_5m["ema5"].astype(float)
                if "ema5" in closed_5m.columns
                else closed_5m["close"].astype(float).ewm(span=5, adjust=False).mean()
            )
            e5_5m_c, e5_5m_p = float(e5_5m_s.iloc[-1]), float(e5_5m_s.iloc[-2])
            atr_5m = float(closed_5m["atr"].iloc[-1]) if "atr" in closed_5m.columns else 0.0
            if not math.isfinite(atr_5m) or atr_5m < 0:
                atr_5m = 0.0
            if math.isfinite(e5_5m_c) and math.isfinite(e5_5m_p) and e5_5m_c > 0:
                slope_5m_ema5 = e5_5m_c - e5_5m_p
                min_5m_ema5_slope = max(0.015 * atr_5m, 0.00012 * e5_5m_c)
                if side_u == "LONG" and slope_5m_ema5 <= min_5m_ema5_slope:
                    return False, "BLOCK_5M_EMA5_FLAT", "5M EMA5走平或向下禁止開多", {
                        "slope_5m_ema5": slope_5m_ema5, "min_5m_ema5_slope": min_5m_ema5_slope,
                    }
                if side_u == "SHORT" and slope_5m_ema5 >= -min_5m_ema5_slope:
                    return False, "BLOCK_5M_EMA5_FLAT", "5M EMA5走平或向上禁止開空", {
                        "slope_5m_ema5": slope_5m_ema5, "min_5m_ema5_slope": min_5m_ema5_slope,
                    }
                # 檢查 5M KC 中軌是否同步同向傾斜（供真突破豁免判斷）
                col_5m = "kc_middle" if "kc_middle" in closed_5m.columns else ("ema20" if "ema20" in closed_5m.columns else "")
                if col_5m:
                    m5_c, m5_p = float(closed_5m[col_5m].iloc[-1]), float(closed_5m[col_5m].iloc[-2])
                    if math.isfinite(m5_c) and math.isfinite(m5_p):
                        htf_both_aligned = (m5_c > m5_p) if side_u == "LONG" else (m5_c < m5_p)
        except (KeyError, TypeError, ValueError, IndexError):
            pass

    # 4. 真突破起漲／起跌防過度過濾豁免（5M 中軌與 5M EMA5 皆明確同向 + 1M 大實體 >= 0.85*ATR 破外軌）
    body_1m = abs(c1 - o1)
    true_breakout_exempt = False
    if htf_both_aligned and atr_1m > 0 and u_s is not None and l_s is not None:
        u1, l1 = float(u_s.iloc[-1]), float(l_s.iloc[-1])
        if side_u == "LONG" and c1 > o1 and body_1m >= 0.85 * atr_1m and c1 > u1:
            true_breakout_exempt = True
        elif side_u == "SHORT" and c1 < o1 and body_1m >= 0.85 * atr_1m and c1 < l1:
            true_breakout_exempt = True

    if true_breakout_exempt:
        return True, "EXEMPT_TRUE_BREAKOUT", "真突破大實體豁免糾結與通道走平", {"true_breakout_exempt": True}

    # 1. 短中期均線走平與糾結過濾（BLOCK_MA_RIBBON_TANGLED）
    if len(closed_1m) >= 3 and m_s is not None:
        try:
            ema5_s = (
                closed_1m["ema5"].astype(float)
                if "ema5" in closed_1m.columns
                else close_1m.ewm(span=5, adjust=False).mean()
            )
            if "ema10" in closed_1m.columns:
                slow_s = closed_1m["ema10"].astype(float)
            elif "ema20" in closed_1m.columns:
                slow_s = closed_1m["ema20"].astype(float)
            else:
                slow_s = close_1m.ewm(span=10, adjust=False).mean()
            e5_c = float(ema5_s.iloc[-1])
            sl_c, sl_3 = float(slow_s.iloc[-1]), float(slow_s.iloc[-3])
            mid_c = float(m_s.iloc[-1])
            if all(math.isfinite(v) and v > 0 for v in (e5_c, sl_c, sl_3, mid_c)):
                min_slow_move = max(0.015 * atr_1m, 0.0001 * sl_c)
                if abs(sl_c - sl_3) <= min_slow_move:
                    return False, "BLOCK_MA_RIBBON_TANGLED", "1M慢線走平禁止開倉", {"slow_move": abs(sl_c - sl_3)}
                if side_u == "LONG":
                    if not (e5_c > sl_c >= mid_c and (e5_c - mid_c) > 0.15 * atr_1m):
                        return False, "BLOCK_MA_RIBBON_TANGLED", "1M均線糾結粘合未多頭發散禁多", {}
                else:
                    if not (e5_c < sl_c <= mid_c and (mid_c - e5_c) > 0.15 * atr_1m):
                        return False, "BLOCK_MA_RIBBON_TANGLED", "1M均線糾結粘合未空頭發散禁空", {}
        except (KeyError, TypeError, ValueError, IndexError):
            pass

    # 2. KC 上下軌平行走廊與收口禁開（BLOCK_KC_BANDS_FLAT）
    if len(closed_1m) >= 4 and u_s is not None and l_s is not None:
        try:
            u_c, u_4 = float(u_s.iloc[-1]), float(u_s.iloc[-4])
            l_c, l_4 = float(l_s.iloc[-1]), float(l_s.iloc[-4])
            w1 = float(u_s.iloc[-1] - l_s.iloc[-1])
            w2 = float(u_s.iloc[-2] - l_s.iloc[-2])
            w3 = float(u_s.iloc[-3] - l_s.iloc[-3])
            if all(math.isfinite(v) for v in (u_c, u_4, l_c, l_4, w1, w2, w3)):
                bands_parallel = (atr_1m > 0 and abs(u_c - u_4) < 0.04 * atr_1m and abs(l_c - l_4) < 0.04 * atr_1m)
                bands_narrowing = (w1 < w2 < w3)
                if bands_parallel or bands_narrowing:
                    return False, "BLOCK_KC_BANDS_FLAT", "1M KC上下軌平行走平或持續收口禁開", {
                        "bands_parallel": bands_parallel, "bands_narrowing": bands_narrowing,
                    }
        except (KeyError, TypeError, ValueError, IndexError):
            pass

    return True, "OK", "", {}


_EMERGENCY_SL_COOLDOWN: dict[str, dict] = {}
EMERGENCY_SL_COOLDOWN_SEC = 600.0  # 10 分鐘同向強制冷卻鎖


def record_emergency_sl_cooldown(symbol: str, side: str, *, now_ts: float | None = None) -> dict:
    """凡因大瀑布或 -8% 硬止損虧損平倉，啟動同方向 10 分鐘冷卻鎖（回測 1M KC 中軌可解除）。"""
    sym = str(symbol or "DEFAULT").upper()
    now_v = float(now_ts if now_ts is not None else time.time())
    st = {
        "side": str(side or "").upper(),
        "until_ts": now_v + EMERGENCY_SL_COOLDOWN_SEC,
        "retested_mid": False,
    }
    _EMERGENCY_SL_COOLDOWN[sym] = st
    return dict(st)


def check_emergency_sl_cooldown(
    symbol: str,
    side: str,
    *,
    current_price: float = 0.0,
    mid_1m: float = 0.0,
    now_ts: float | None = None,
) -> tuple[bool, str, dict]:
    """回傳 (blocked, reason_code, meta)。同向冷卻中禁止原地重開，滿 10 分鐘或價格回測 1M KC 中軌即解除。"""
    sym = str(symbol or "DEFAULT").upper()
    side_u = str(side or "").upper()
    st = _EMERGENCY_SL_COOLDOWN.get(sym)
    if not isinstance(st, dict) or st.get("side") != side_u:
        return False, "OK", {}
    now_v = float(now_ts if now_ts is not None else time.time())
    until_ts = float(st.get("until_ts") or 0.0)
    if now_v >= until_ts:
        _EMERGENCY_SL_COOLDOWN.pop(sym, None)
        return False, "OK", {}
    # 若價格已重新回測 1M KC 中軌，解除冷卻鎖
    if current_price > 0 and mid_1m > 0:
        if (side_u == "LONG" and current_price <= mid_1m) or (side_u == "SHORT" and current_price >= mid_1m):
            _EMERGENCY_SL_COOLDOWN.pop(sym, None)
            return False, "OK", {}
    return True, "BLOCKED_EMERGENCY_SL_COOLDOWN_10M", {"remaining_sec": round(until_ts - now_v, 1)}


# ── 總開關與分項獨立開關（安全整合，隨時可單獨啟停）──
ENABLE_3M_EMA3_DYNAMIC_RULES = True       # 總開關：啟用 3M EMA3 動態進出場風控規則
ENABLE_NARROW_KC_WIDTH_FILTER = True      # 分項 1：窄幅箱體震盪過濾
ENABLE_3M_EMA3_SWEET_SPOT_FILTER = False  # 分項 2：妖幣放寬，不卡貼軌禁追與 3M EMA3 擴張門檻
ENABLE_3M_KC_DIRECTION_FILTER = True      # 分項 3：3M KC 中軌方向防逆勢
ENABLE_PULLBACK_CONFIRM_FILTER = True     # 分項 4：急跌/急漲回踩反抽確認
ENABLE_5M_EMA10_ABOVE_MID_NO_LONG = True  # 作法 B：5M EMA10 位於通道中軌上方時預設不開多單
ENABLE_EMA_FORBID_ENTRY_RULES = True      # EMA 禁開倉規則總開關（過熱乖離 / 均線壓制 / 剛交叉 / 糾纏盤整）
MAX_EMA_EXTENDED_ATR = 2.5                # 妖幣放寬：價格距 3M EMA7 / 5M EMA7 / 5M EMA10 最大允許乖離（2.5 ATR）
MIN_EMA_BUNDLE_SPREAD_PCT = 0.0005        # 3M EMA7 / 5M EMA7 / 5M EMA10 糾纏貼近門檻（0.05%）


def check_ema_forbid_entry_rules(
    side_u: str,
    quote_val: float,
    closed_3m,
    closed_5m,
    atr_1m: float = 0.0,
) -> tuple[bool, str, str, dict]:
    """EMA 禁開倉規則（多空 100% 鏡像對稱，符合任一禁止條件一律不開倉）：
    1. 均線與中軌過度貼近／糾纏盤整 -> BLOCKED_EMA_NEAR_KC_MID
    2. 均線跑高／壓低乖離過大 -> LONG_BLOCKED_EMA_EXTENDED_UP / SHORT_BLOCKED_EMA_EXTENDED_DOWN
    3. 均線空頭壓制／多頭支撐 -> LONG_BLOCKED_EMA_BEARISH_PRESSURE / SHORT_BLOCKED_EMA_BULLISH_SUPPORT
    4. 短線均線剛交叉轉弱／轉強 -> LONG_BLOCKED_EMA_CROSS_DOWN / SHORT_BLOCKED_EMA_CROSS_UP
    """
    if not ENABLE_EMA_FORBID_ENTRY_RULES or side_u not in {"LONG", "SHORT"}:
        return True, "OK", "", {}
    if closed_3m is None or len(closed_3m) < 2 or closed_5m is None or len(closed_5m) < 2:
        return True, "OK", "", {}
    if not (math.isfinite(quote_val) and quote_val > 0):
        return True, "OK", "", {}
    try:
        e7_3m_s = (
            closed_3m["ema7"].astype(float)
            if "ema7" in closed_3m.columns
            else closed_3m["close"].astype(float).ewm(span=7, adjust=False).mean()
        )
        e7_5m_s = (
            closed_5m["ema7"].astype(float)
            if "ema7" in closed_5m.columns
            else closed_5m["close"].astype(float).ewm(span=7, adjust=False).mean()
        )
        e10_5m_s = (
            closed_5m["ema10"].astype(float)
            if "ema10" in closed_5m.columns
            else closed_5m["close"].astype(float).ewm(span=10, adjust=False).mean()
        )
        e7_3_c, e7_3_p = float(e7_3m_s.iloc[-1]), float(e7_3m_s.iloc[-2])
        e7_5_c, e7_5_p = float(e7_5m_s.iloc[-1]), float(e7_5m_s.iloc[-2])
        e10_5_c, e10_5_p = float(e10_5m_s.iloc[-1]), float(e10_5m_s.iloc[-2])
        mid_3m = float(closed_3m["kc_middle"].iloc[-1]) if "kc_middle" in closed_3m.columns else 0.0
    except (KeyError, TypeError, ValueError, IndexError):
        return True, "OK", "", {}

    if not all(math.isfinite(v) and v > 0 for v in (e7_3_c, e7_3_p, e7_5_c, e7_5_p, e10_5_c, e10_5_p)):
        return True, "OK", "", {}

    meta = {
        "ema7_3m": round(e7_3_c, 8),
        "ema7_5m": round(e7_5_c, 8),
        "ema10_5m": round(e10_5_c, 8),
        "mid_3m": round(mid_3m, 8),
        "quote": round(quote_val, 8),
    }

    # 規則 3：均線與中軌過度貼近／糾纏盤整（多空皆禁）
    bundle_spread_pct = (max(e7_3_c, e7_5_c, e10_5_c) - min(e7_3_c, e7_5_c, e10_5_c)) / e10_5_c
    if mid_3m > 0 and bundle_spread_pct < MIN_EMA_BUNDLE_SPREAD_PCT and (abs(e7_3_c - mid_3m) / mid_3m) < 0.0008:
        return False, "BLOCKED_EMA_NEAR_KC_MID", (
            f"{side_u} / 3M/5M EMA糾纏貼近3M中軌(spread={bundle_spread_pct*100:.3f}%)，震盪模糊區禁開"
        ), meta

    # 規則 1：價格與快線 3M EMA7 乖離過大（避免拿慢線 5M EMA10 誤殺強趨勢順勢單）
    atr_ok = math.isfinite(atr_1m) and atr_1m > 0
    max_ext = MAX_EMA_EXTENDED_ATR * atr_1m if atr_ok else quote_val * 0.005
    if side_u == "LONG":
        if (quote_val - e7_3_c) > max_ext:
            return False, "LONG_BLOCKED_EMA_EXTENDED_UP", "LONG / 價格與3M EMA7向上乖離過大，禁止追高開多", meta
        # 規則 2：均線呈空頭或走弱壓制
        if (e7_3_c < e10_5_c and e7_3_c <= e7_3_p and e10_5_c <= e10_5_p) or (quote_val < e7_3_c and quote_val < e10_5_c):
            return False, "LONG_BLOCKED_EMA_BEARISH_PRESSURE", "LONG / 3M EMA7與5M EMA10空頭壓制，禁止開多", meta
        # 規則 3b：短線均線剛向下交叉轉弱
        if (e7_3_p >= e7_5_p and e7_3_c < e7_5_c) or (e7_3_p >= e10_5_p and e7_3_c < e10_5_c):
            return False, "LONG_BLOCKED_EMA_CROSS_DOWN", "LONG / 3M EMA7剛下穿5M均線動能轉弱，禁止開多", meta
    else:
        if (e7_3_c - quote_val) > max_ext:
            return False, "SHORT_BLOCKED_EMA_EXTENDED_DOWN", "SHORT / 價格與3M EMA7向下乖離過大，禁止追空", meta
        # 規則 2：均線呈多頭或走強支撐
        if (e7_3_c > e10_5_c and e7_3_c >= e7_3_p and e10_5_c >= e10_5_p) or (quote_val > e7_3_c and quote_val > e10_5_c):
            return False, "SHORT_BLOCKED_EMA_BULLISH_SUPPORT", "SHORT / 3M EMA7與5M EMA10多頭支撐，禁止開空", meta
        # 規則 3b：短線均線剛向上交叉轉強
        if (e7_3_p <= e7_5_p and e7_3_c > e7_5_c) or (e7_3_p <= e10_5_p and e7_3_c > e10_5_c):
            return False, "SHORT_BLOCKED_EMA_CROSS_UP", "SHORT / 3M EMA7剛上穿5M均線動能轉強，禁止開空", meta

    return True, "OK", "", meta

# ── 可調整之進場通道防呆參數（寬鬆起手，多空 100% 對稱）──
MAX_KC_HALF_WIDTH_RATIO = 1.05            # 妖幣防追末端：偏離 1M KC 中軌不得超過通道半寬 105%（允許強勢貼軌，僅擋極端衝出外軌）
MIN_KC_WIDTH_PCT = 0.0055                 # 窄幅箱體震盪硬過濾：1M KC 通道寬度 (Upper - Lower) / Mid 最低門檻（0.55%）
MIN_3M_EMA3_MID_DIST_RATIO = 0.15         # 防黏著：3M EMA3 距 3M KC 中軌最小乖離門檻（起手 15% 半寬）
MIN_3M_EMA3_EXPAND_DELTA_RATIO = 0.0      # 往外擴張最小增量（起手 0.0，不卡嚴格增量，只需 dist_now > dist_prev）
KC_3M_FLAT_TOLERANCE_RATIO = 0.0002       # 3M KC 中軌走平容忍區間（0.02%，避免微幅波動誤判反向）
MAX_PULLBACK_WAIT_BARS = 4                # 回踩/反抽最長等待 K 線數（TTL = 4 根）


def check_pullback_confirm(
    side_u: str,
    closed_1m,
    closed_3m,
    *,
    max_wait_bars: int = MAX_PULLBACK_WAIT_BARS,
) -> tuple[bool, str, str, dict]:
    """僅在急跌回測/急漲反抽時觸發的回踩確認（一般順勢起漲/起跌不阻擋，TTL 超時自動解除）。"""
    if not (ENABLE_3M_EMA3_DYNAMIC_RULES and ENABLE_PULLBACK_CONFIRM_FILTER):
        return True, "OK", "", {}
    if side_u not in {"LONG", "SHORT"} or closed_1m is None or len(closed_1m) < 3:
        return True, "OK", "", {}
    try:
        c1 = float(closed_1m["close"].iloc[-1])
        o1 = float(closed_1m["open"].iloc[-1])
        atr_1m = float(closed_1m["atr"].iloc[-1]) if "atr" in closed_1m.columns else 0.0
    except (KeyError, TypeError, ValueError, IndexError):
        return True, "OK", "", {}
    if not (math.isfinite(atr_1m) and atr_1m > 0):
        return True, "OK", "", {}

    # 若已收盤 K 線已有效跌破/突破 3M KC 中軌，立即重置等待狀態（不卡在回踩）
    if closed_3m is not None and len(closed_3m) >= 1 and "kc_middle" in closed_3m.columns:
        try:
            m3 = float(closed_3m["kc_middle"].iloc[-1])
            if math.isfinite(m3) and m3 > 0:
                if (side_u == "LONG" and c1 < m3) or (side_u == "SHORT" and c1 > m3):
                    return True, "OK", "", {}
        except (KeyError, TypeError, ValueError, IndexError):
            pass

    # 僅在最近 max_wait_bars 根內出現急跌/急漲反向實體 (>= 1.0 * ATR) 時才要求轉折確認 K 線
    window = closed_1m.iloc[-(max_wait_bars + 1):-1]
    sharp_pullback = False
    for _, r in window.iterrows():
        ro, rc = float(r.get("open", 0.0) or 0.0), float(r.get("close", 0.0) or 0.0)
        if side_u == "LONG" and (ro - rc) >= 1.0 * atr_1m:
            sharp_pullback = True
            break
        if side_u == "SHORT" and (rc - ro) >= 1.0 * atr_1m:
            sharp_pullback = True
            break
    if not sharp_pullback:
        return True, "OK", "", {}

    # 觸及支撐/阻力不破且出現轉折 K 線（收綠做多 / 收紅做空）即放行
    if (side_u == "LONG" and c1 <= o1) or (side_u == "SHORT" and c1 >= o1):
        return False, "BLOCK_WAIT_PULLBACK_CONFIRM", (
            f"{side_u} / 急回測待轉折確認(TTL={max_wait_bars})"
        ), {"max_wait_bars": max_wait_bars}
    return True, "OK", "", {}


def check_3m_ema3_mid_expansion(
    side_u: str,
    closed_3m,
    *,
    min_dist_ratio: float = MIN_3M_EMA3_MID_DIST_RATIO,
    min_expand_ratio: float = MIN_3M_EMA3_EXPAND_DELTA_RATIO,
) -> tuple[bool, str, str, dict]:
    """3M EMA3 離 3M KC 中軌最小乖離與往外擴張動能確認（寬鬆起手，多空 100% 對稱）。"""
    if not (ENABLE_3M_EMA3_DYNAMIC_RULES and ENABLE_3M_EMA3_SWEET_SPOT_FILTER):
        return True, "OK", "", {}
    if side_u not in {"LONG", "SHORT"} or closed_3m is None or len(closed_3m) < 2:
        return True, "OK", "", {}
    if "kc_middle" not in closed_3m.columns:
        return True, "OK", "", {}
    try:
        mid_c = float(closed_3m["kc_middle"].iloc[-1])
        mid_p = float(closed_3m["kc_middle"].iloc[-2])
        e3_s = (
            closed_3m["ema3"].astype(float)
            if "ema3" in closed_3m.columns
            else closed_3m["close"].astype(float).ewm(span=3, adjust=False).mean()
        )
        e3_c, e3_p = float(e3_s.iloc[-1]), float(e3_s.iloc[-2])
        if "kc_upper" in closed_3m.columns:
            half_w = float(closed_3m["kc_upper"].iloc[-1]) - mid_c
        elif "atr" in closed_3m.columns:
            half_w = float(closed_3m["atr"].iloc[-1])
        else:
            half_w = 0.0
    except (KeyError, TypeError, ValueError, IndexError):
        return True, "OK", "", {}

    if not all(math.isfinite(v) and v > 0 for v in (mid_c, mid_p, e3_c, e3_p)):
        return True, "OK", "", {}
    if not (math.isfinite(half_w) and half_w > 0):
        return True, "OK", "", {}

    dist_now = abs(e3_c - mid_c)
    dist_prev = abs(e3_p - mid_p)
    dist_ratio = dist_now / half_w
    min_dist = float(min_dist_ratio) * half_w
    min_expand = float(min_expand_ratio) * half_w
    meta = {
        "dist_now": round(dist_now, 8),
        "dist_prev": round(dist_prev, 8),
        "half_width_3m": round(half_w, 8),
        "dist_ratio": round(dist_ratio, 3),
        "min_dist_ratio": float(min_dist_ratio),
    }

    # A. 防黏著（距離太近不開）
    if dist_now < min_dist:
        return False, "BLOCK_3M_EMA3_TOO_CLOSE_TO_MID", (
            f"{side_u} / dist {dist_ratio:.2f}<{min_dist_ratio:.2f}（3M EMA3貼近中軌）"
        ), meta

    # B. 方向一致性與持續往外擴張確認
    same_side = (e3_c > mid_c) if side_u == "LONG" else (e3_c < mid_c)
    expanding = dist_now > (dist_prev + min_expand)
    if not (same_side and expanding):
        return False, "BLOCK_3M_EMA3_NOT_EXPANDING", (
            f"{side_u} / dist {dist_now:.6f}<={dist_prev:.6f}（3M EMA3未往外擴張）"
        ), meta

    return True, "OK", "", meta


def check_narrow_kc_width(
    u1: float,
    l1: float,
    mid_1m: float,
    min_kc_width_pct: float = MIN_KC_WIDTH_PCT,
) -> tuple[bool, str, str, dict]:
    """窄幅箱體震盪過濾：(Upper - Lower) / Mid < min_kc_width_pct 時判定為死魚盤禁開。"""
    if not (ENABLE_3M_EMA3_DYNAMIC_RULES and ENABLE_NARROW_KC_WIDTH_FILTER):
        return True, "OK", "", {}
    if not all(math.isfinite(v) and v > 0 for v in (u1, l1, mid_1m)) or u1 <= l1:
        return True, "OK", "", {}
    kc_width_pct = (u1 - l1) / mid_1m
    if kc_width_pct < float(min_kc_width_pct):
        return False, "BLOCK_NARROW_KC_WIDTH", (
            f"KC_W {kc_width_pct:.4f}<{min_kc_width_pct:.4f}（窄幅死魚盤禁開）"
        ), {"kc_width_pct": round(kc_width_pct, 6), "min_kc_width_pct": float(min_kc_width_pct)}
    return True, "OK", "", {"kc_width_pct": round(kc_width_pct, 6)}


def check_fakeout_spike_and_kc_outer_guard(
    side_u: str,
    closed_1m,
    quote_val: float,
) -> tuple[bool, str, str, dict]:
    """開倉防假突破追單濾網（多空 100% 對稱）：
    1. 前 1~2 根出現 >= 1.4*1M_ATR 單根暴衝，且當根收反向 K 棒 -> 阻擋假突破誘多/誘空追單。
    2. 現價距 1M KC 中軌 >= 0.80 * kc_half_width（貼近外軌）-> 阻擋追高/殺低。
    """
    if closed_1m is None or len(closed_1m) < 2 or not (math.isfinite(quote_val) and quote_val > 0):
        return True, "OK", "", {}
    try:
        c1 = float(closed_1m["close"].iloc[-1])
        o1 = float(closed_1m["open"].iloc[-1]) if "open" in closed_1m.columns else c1
        mid_1m = float(closed_1m["kc_middle"].iloc[-1]) if "kc_middle" in closed_1m.columns else 0.0
        u1 = float(closed_1m["kc_upper"].iloc[-1]) if "kc_upper" in closed_1m.columns else 0.0
        atr_1m = float(closed_1m["atr"].iloc[-1]) if "atr" in closed_1m.columns else 0.0
    except (KeyError, TypeError, ValueError, IndexError):
        return True, "OK", "", {}

    # 1. 單根暴衝後反向回踩第一根攔截
    if math.isfinite(atr_1m) and atr_1m > 0:
        lookback = closed_1m.iloc[-3:-1] if len(closed_1m) >= 3 else closed_1m.iloc[-2:-1]
        if side_u == "LONG" and c1 < o1:
            for _, r in lookback.iterrows():
                ro, rc = float(r.get("open", 0.0) or 0.0), float(r.get("close", 0.0) or 0.0)
                if (rc - ro) >= 1.4 * atr_1m:
                    return False, "BLOCKED_FAKEOUT_SPIKE_PULLBACK_LONG", "暴衝陽線後首根陰線防假突破誘多禁開", {
                        "spike_body": rc - ro, "atr_1m": atr_1m,
                    }
        elif side_u == "SHORT" and c1 > o1:
            for _, r in lookback.iterrows():
                ro, rc = float(r.get("open", 0.0) or 0.0), float(r.get("close", 0.0) or 0.0)
                if (ro - rc) >= 1.4 * atr_1m:
                    return False, "BLOCKED_FAKEOUT_SPIKE_PULLBACK_SHORT", "暴衝陰線後首根陽線防假跌破誘空禁開", {
                        "spike_body": ro - rc, "atr_1m": atr_1m,
                    }

    # 1.5. 避雷針長影線遇阻攔截（前 1~2 根上/下影線 >= 1.2 * 1M_ATR 且未突破影線極值）
    if math.isfinite(atr_1m) and atr_1m > 0 and "high" in closed_1m.columns and "low" in closed_1m.columns:
        lookback_w = closed_1m.iloc[-3:-1] if len(closed_1m) >= 3 else closed_1m.iloc[-2:-1]
        for _, r in lookback_w.iterrows():
            ro = float(r.get("open", 0.0) or 0.0)
            rc = float(r.get("close", 0.0) or 0.0)
            rh = float(r.get("high", 0.0) or 0.0)
            rl = float(r.get("low", 0.0) or 0.0)
            if side_u == "LONG":
                upper_wick = rh - max(ro, rc)
                if upper_wick >= 1.2 * atr_1m and c1 <= rh:
                    return False, "BLOCKED_UPPER_WICK_REJECTION_LONG", "前K棒出現長上影線遇阻且未突破高點禁追多", {
                        "upper_wick": round(upper_wick, 8), "wick_high": round(rh, 8), "atr_1m": atr_1m,
                    }
            elif side_u == "SHORT":
                lower_wick = min(ro, rc) - rl
                if lower_wick >= 1.2 * atr_1m and c1 >= rl:
                    return False, "BLOCKED_LOWER_WICK_REJECTION_SHORT", "前K棒出現長下影線承接且未跌破低點禁追空", {
                        "lower_wick": round(lower_wick, 8), "wick_low": round(rl, 8), "atr_1m": atr_1m,
                    }

    # 2. 禁止追在 1M KC 通道末端（>= 0.78 * kc_half_width，寬鬆起手）
    kc_half_width = u1 - mid_1m
    if math.isfinite(kc_half_width) and kc_half_width > 0 and mid_1m > 0:
        if side_u == "LONG" and quote_val >= (mid_1m + MAX_KC_HALF_WIDTH_RATIO * kc_half_width):
            ratio_l = (quote_val - mid_1m) / kc_half_width
            return False, "BLOCK_CHASE_KC_EDGE", f"LONG / ratio {ratio_l:.2f}>={MAX_KC_HALF_WIDTH_RATIO:.2f}（貼近上軌禁追）", {
                "ratio": round(ratio_l, 3),
                "max_ratio": MAX_KC_HALF_WIDTH_RATIO,
            }
        if side_u == "SHORT" and quote_val <= (mid_1m - MAX_KC_HALF_WIDTH_RATIO * kc_half_width):
            ratio_s = (mid_1m - quote_val) / kc_half_width
            return False, "BLOCK_CHASE_KC_EDGE", f"SHORT / ratio {ratio_s:.2f}>={MAX_KC_HALF_WIDTH_RATIO:.2f}（貼近下軌禁追）", {
                "ratio": round(ratio_s, 3),
                "max_ratio": MAX_KC_HALF_WIDTH_RATIO,
            }

    return True, "OK", "", {}


def check_overextended_from_mid(
    side_u: str,
    quote_val: float,
    mid_1m: float,
    atr_1m: float,
) -> tuple[bool, str, str, dict]:
    """開倉源頭過濾：距 1M KC 中軌乖離超過 2.5 * 1M_ATR 阻擋追單（妖幣放寬版，多空 100% 對稱）。"""
    if not (math.isfinite(quote_val) and quote_val > 0 and math.isfinite(mid_1m) and mid_1m > 0 and math.isfinite(atr_1m) and atr_1m > 0):
        return True, "OK", "", {}
    if side_u == "LONG" and (quote_val - mid_1m) > 2.5 * atr_1m:
        return False, "BLOCKED_OVEREXTENDED_FROM_MID_LONG", "距1M中軌向上乖離超過2.5倍ATR禁追多", {
            "dist_atr": round((quote_val - mid_1m) / atr_1m, 3),
        }
    if side_u == "SHORT" and (mid_1m - quote_val) > 2.5 * atr_1m:
        return False, "BLOCKED_OVEREXTENDED_FROM_MID_SHORT", "距1M中軌向下乖離超過2.5倍ATR禁追空", {
            "dist_atr": round((mid_1m - quote_val) / atr_1m, 3),
        }
    return True, "OK", "", {}


def check_same_side_reentry_cooldown_3m(
    side_u: str,
    closed_1m,
    closed_3m,
    *,
    last_exit_side: str = "",
    last_exit_reason: str = "",
    completed_3m_bars_since_exit: int = 999,
) -> tuple[bool, str, str, dict]:
    """規則 4：平倉後同向二次追單冷卻（反向不受限；同向須走完至少 1 根完整已收線 3M K 棒 + 站穩 1M 中軌 + 3M EMA3 斜率過死區）。"""
    guarded_exits = (
        "EXIT_3M_EMA3_REVERSAL",
        "EXIT_STRUCTURE_INVALIDATED",
        "EXIT_BREAKEVEN_GUARD_1_5PCT",
        "EXIT_1M_EXTREME_ENGULF",
    )
    reason_u = str(last_exit_reason or "").upper()
    if str(last_exit_side or "").upper() != side_u or not any(reason_u.startswith(g) for g in guarded_exits):
        return True, "OK", "", {}

    if int(completed_3m_bars_since_exit or 0) < 1:
        return False, "BLOCKED_SAME_SIDE_3M_COOLDOWN", "同向平倉後須完整走完至少1根3M K棒才可再追單", {
            "completed_3m_bars_since_exit": int(completed_3m_bars_since_exit or 0),
        }

    try:
        c1 = float(closed_1m["close"].iloc[-1])
        mid_1m = float(closed_1m["kc_middle"].iloc[-1])
        e3_s = (
            closed_3m["ema3"].astype(float)
            if "ema3" in closed_3m.columns
            else closed_3m["close"].astype(float).ewm(span=3, adjust=False).mean()
        )
        e3_c, e3_p = float(e3_s.iloc[-1]), float(e3_s.iloc[-2])
        atr_3m = float(closed_3m["atr"].iloc[-1]) if "atr" in closed_3m.columns else 0.0
        if not math.isfinite(atr_3m) or atr_3m < 0:
            atr_3m = 0.0
    except (AttributeError, KeyError, TypeError, ValueError, IndexError):
        return False, "BLOCKED_SAME_SIDE_3M_COOLDOWN", "同向冷卻檢查資料不足", {}

    deadzone = max(0.15 * atr_3m, c1 * 0.0005)
    if side_u == "LONG":
        if not (c1 > mid_1m and (e3_c - e3_p) >= deadzone):
            return False, "BLOCKED_SAME_SIDE_3M_COOLDOWN", "同向追多未站穩1M中軌或3M EMA3斜率未過死區", {}
    else:
        if not (c1 < mid_1m and (e3_p - e3_c) >= deadzone):
            return False, "BLOCKED_SAME_SIDE_3M_COOLDOWN", "同向追空未壓在1M中軌下或3M EMA3斜率未過死區", {}
    return True, "OK", "", {}


def check_midline_peak_trough_turn(side_u: str, closed_1m) -> tuple[bool, str, str, dict]:
    """中軌「峰頂轉下開空 / 谷底轉上開多」拐點確認（100% 多空對稱）。"""
    try:
        mid_s = closed_1m["kc_middle"].astype(float)
        high_s = closed_1m["high"].astype(float) if "high" in closed_1m.columns else closed_1m["close"].astype(float)
        low_s = closed_1m["low"].astype(float) if "low" in closed_1m.columns else closed_1m["close"].astype(float)
        m_c, m_p = float(mid_s.iloc[-1]), float(mid_s.iloc[-2])
        h_c, l_c = float(high_s.iloc[-1]), float(low_s.iloc[-1])
    except (KeyError, TypeError, ValueError, IndexError):
        return False, (
            "BLOCKED_LONG_NOT_TROUGH_TURNED_UP" if side_u == "LONG" else "BLOCKED_SHORT_NOT_PEAK_TURNED_DOWN"
        ), "1M中軌資料不足無法確認拐點", {}

    if side_u == "SHORT":
        if m_c >= m_p:
            return False, "BLOCKED_SHORT_NOT_PEAK_TURNED_DOWN", "1M中軌未完成峰頂轉下禁空", {"mid_1m": m_c, "mid_1m_prev": m_p}
        if len(closed_1m) >= 4:
            recent_max_h = float(high_s.iloc[-4:-1].max())
            if h_c >= recent_max_h:
                return False, "BLOCKED_SHORT_NOT_PEAK_TURNED_DOWN", "當根仍創近期新高未確認峰頂壓力禁空", {
                    "high": h_c, "recent_max_high": recent_max_h,
                }
    else:
        if m_c <= m_p:
            return False, "BLOCKED_LONG_NOT_TROUGH_TURNED_UP", "1M中軌未完成谷底轉上禁多", {"mid_1m": m_c, "mid_1m_prev": m_p}
        if len(closed_1m) >= 4:
            recent_min_l = float(low_s.iloc[-4:-1].min())
            if l_c <= recent_min_l:
                return False, "BLOCKED_LONG_NOT_TROUGH_TURNED_UP", "當根仍創近期新低未確認谷底支撐禁多", {
                    "low": l_c, "recent_min_low": recent_min_l,
                }
    return True, "OK", "", {}


def estimate_cross_price(
    ema3_3m_prev: float,
    mid_1m_prev: float,
    kc_period: int = 20,
) -> float:
    """數學反推 3M EMA3 (alpha=0.5) 與 1M KC 中軌 (EMA, beta=2/(N+1)) 預估交叉價 P_cross。
    僅作風控健康區間校驗與診斷日誌記錄，嚴禁未收線提前掛單偷跑。
    """
    alpha = 0.5
    beta = 2.0 / (max(int(kc_period or 20), 2) + 1.0)
    denom = alpha - beta
    if abs(denom) < 1e-12:
        return float("nan")
    return ((1.0 - beta) * float(mid_1m_prev) - alpha * float(ema3_3m_prev)) / denom


def evaluate_cross_3m_ema3_kc_mid_entry(
    side: str,
    closed_1m,
    closed_3m,
    quote_val: float,
    *,
    kc_period: int = 20,
    bars_since_cross: int = 0,
    cross_bar_close: float = 0.0,
    last_exit_side: str = "",
    touched_outer_band_before_exit: bool = False,
    swing_extreme_price: float = 0.0,
    has_open_position: bool = False,
    open_orders_count: int = 0,
    **_kwargs,
) -> tuple[bool, str, str, dict]:
    """高優先順勢進場通道：3M EMA3 × 1M KC 中軌交叉共振（ENTRY_CROSS_3M_EMA3_KC_MID，100% 多空對稱）。"""
    side_u = str(side or "").upper()
    if side_u not in {"LONG", "SHORT"}:
        return False, "BLOCKED_TREND_MISMATCH", "無效方向", {}
    if has_open_position or int(open_orders_count or 0) > 0:
        return False, "BLOCK_EXISTING_POSITION_OR_ORDER", "已有持倉或未成交掛單禁開", {}

    # 1. 交叉有效時效窗口（0~2 根已收線 K 棒內）
    if int(bars_since_cross or 0) > 2:
        return False, "BLOCKED_CROSS_SIGNAL_EXPIRED", "交叉訊號超過2根時效窗口已失效", {
            "bars_since_cross": int(bars_since_cross),
        }

    if closed_1m is None or len(closed_1m) < 2 or closed_3m is None or len(closed_3m) < 2:
        return False, "BLOCKED_PRICE_STRUCTURE", "1M或3M已收線資料不足", {}

    try:
        c1 = float(closed_1m["close"].iloc[-1])
        c2 = float(closed_1m["close"].iloc[-2])
        o1 = float(closed_1m["open"].iloc[-1]) if "open" in closed_1m.columns else c1
        h1 = float(closed_1m["high"].iloc[-1]) if "high" in closed_1m.columns else max(o1, c1)
        lo1 = float(closed_1m["low"].iloc[-1]) if "low" in closed_1m.columns else min(o1, c1)
        mid_1m = float(closed_1m["kc_middle"].iloc[-1])
        mid_1m_prev = float(closed_1m["kc_middle"].iloc[-2])
        u1 = float(closed_1m["kc_upper"].iloc[-1])
        l1 = float(closed_1m["kc_lower"].iloc[-1])
        atr_1m = float(closed_1m["atr"].iloc[-1]) if "atr" in closed_1m.columns else 0.0
        e3_s = (
            closed_3m["ema3"].astype(float)
            if "ema3" in closed_3m.columns
            else closed_3m["close"].astype(float).ewm(span=3, adjust=False).mean()
        )
        ema3_c, ema3_p = float(e3_s.iloc[-1]), float(e3_s.iloc[-2])
    except (KeyError, TypeError, ValueError, IndexError):
        return False, "BLOCKED_PRICE_STRUCTURE", "1M/3M指標讀取異常", {}

    if not all(math.isfinite(v) and v > 0 for v in (c1, c2, o1, h1, lo1, mid_1m, mid_1m_prev, u1, l1, ema3_c, ema3_p)):
        return False, "BLOCKED_PRICE_STRUCTURE", "1M/3M指標含NaN", {}
    if not math.isfinite(atr_1m) or atr_1m < 0:
        atr_1m = 0.0

    # 2. 補票價格偏離上限（第 1~2 根補票不可偏離交叉確認收盤價超過 1.5 * 1M_ATR）
    if int(bars_since_cross or 0) >= 1 and cross_bar_close > 0 and atr_1m > 0:
        if abs(c1 - float(cross_bar_close)) > 1.5 * atr_1m:
            return False, "BLOCKED_CROSS_FOLLOWUP_PRICE_DRIFT", "補票價格偏離交叉點超過1.5倍ATR", {
                "drift": abs(c1 - float(cross_bar_close)), "max_drift": 1.5 * atr_1m,
            }

    # 3. 預估交叉價 P_cross 健康區間校驗（偏離 <= 2.5 * ATR 且在 1M KC 上下軌內）
    p_cross = estimate_cross_price(ema3_p, mid_1m_prev, kc_period=kc_period)
    if not math.isfinite(p_cross) or p_cross <= 0:
        return False, "BLOCKED_CROSS_ESTIMATE_OUT_OF_RANGE", "預估交叉價無效", {}
    if (atr_1m > 0 and min(abs(p_cross - c1), abs(p_cross - c2)) > 2.5 * atr_1m) or p_cross > u1 or p_cross < l1:
        return False, "BLOCKED_CROSS_ESTIMATE_OUT_OF_RANGE", "預估交叉價超出2.5倍ATR或KC外軌", {
            "p_cross": p_cross, "kc_upper": u1, "kc_lower": l1,
        }

    # 4. 黃金交叉 / 死亡交叉 ＋ 陽陰線站穩雙線 ＋ 1M 中軌峰頂轉下／谷底轉上拐點確認
    pt_ok, pt_code, pt_zh, pt_meta = check_midline_peak_trough_turn(side_u, closed_1m)
    if not pt_ok:
        return False, pt_code, pt_zh, {**pt_meta, "p_cross": p_cross}
    if side_u == "LONG":
        if int(bars_since_cross or 0) == 0 and not (ema3_p <= mid_1m_prev and ema3_c > mid_1m):
            return False, "BLOCKED_TREND_MISMATCH", "3M EMA3未完成上穿1M KC中軌黃金交叉", {"p_cross": p_cross}
        if not (c1 > o1 and c1 > ema3_c and c1 > mid_1m):
            return False, "BLOCKED_PRICE_STRUCTURE", "未收陽線同時站穩雙線上方禁多", {"p_cross": p_cross}
    else:
        if int(bars_since_cross or 0) == 0 and not (ema3_p >= mid_1m_prev and ema3_c < mid_1m):
            return False, "BLOCKED_TREND_MISMATCH", "3M EMA3未完成下穿1M KC中軌死亡交叉", {"p_cross": p_cross}
        if not (c1 < o1 and c1 < ema3_c and c1 < mid_1m):
            return False, "BLOCKED_PRICE_STRUCTURE", "未收陰線同時跌破雙線下方禁空", {"p_cross": p_cross}

    # 5. 異常 K 棒防追高殺低護欄（振幅 <= 2.5 ATR、KC 外軌乖離 <= 80% 半寬、反向影線 <= 實體）
    if atr_1m > 0 and (h1 - lo1) > 2.5 * atr_1m:
        return False, "BLOCKED_ABNORMAL_CANDLE_RANGE", "單根K棒振幅超過2.5倍ATR禁止追價", {
            "range": h1 - lo1, "max_range": 2.5 * atr_1m, "p_cross": p_cross,
        }
    half_width = max((u1 - l1) * 0.5, 1e-12)
    body = abs(c1 - o1)
    if side_u == "LONG":
        if c1 >= u1 or (c1 - mid_1m) > 0.80 * half_width:
            return False, "BLOCKED_LONG_OVEREXTENDED_NEAR_UPPER_KC", "收盤已貼近或衝破1M KC上軌禁追多", {"p_cross": p_cross}
        if (h1 - c1) > body:
            return False, "BLOCKED_REVERSAL_WICK", "上影線大於實體長度防插針禁多", {"p_cross": p_cross}
    else:
        if c1 <= l1 or (mid_1m - c1) > 0.80 * half_width:
            return False, "BLOCKED_SHORT_OVEREXTENDED_NEAR_LOWER_KC", "收盤已貼近或跌破1M KC下軌禁追空", {"p_cross": p_cross}
        if (c1 - lo1) > body:
            return False, "BLOCKED_REVERSAL_WICK", "下影線大於實體長度防插針禁空", {"p_cross": p_cross}

    # 6. 同向防接刀（反向反手自動豁免）
    kc_ok, kc_code, kc_zh, kc_meta = check_anti_knife_catching_guards(
        side_u, closed_1m, ema3_c,
        last_exit_side=last_exit_side,
        touched_outer_band_before_exit=touched_outer_band_before_exit,
        swing_extreme_price=swing_extreme_price,
    )
    if not kc_ok:
        return False, kc_code, kc_zh, {**kc_meta, "p_cross": p_cross}

    side_zh = "多" if side_u == "LONG" else "空"
    return True, "ENTRY_CROSS_3M_EMA3_KC_MID", f"3M_EMA3×1M中軌交叉共振開{side_zh}", {
        "p_cross": round(p_cross, 8),
        "ema3_3m": ema3_c,
        "mid_1m": mid_1m,
        "bars_since_cross": int(bars_since_cross or 0),
        "reverse_flip_exempt": bool(last_exit_side and str(last_exit_side).upper() != side_u),
    }


def evaluate_fakeout_reversal_engulf_entry(
    side: str,
    closed_1m,
    closed_3m,
    quote_val: float,
    *,
    last_exit_side: str = "",
    touched_outer_band_before_exit: bool = False,
    swing_extreme_price: float = 0.0,
    has_open_position: bool = False,
    open_orders_count: int = 0,
    **_kwargs,
) -> tuple[bool, str, str, dict]:
    """進場通道 B：假突破（誘多／誘空）反轉吞沒開倉（ENTRY_FAKEOUT_REVERSAL_ENGULF，100% 多空對稱）。"""
    side_u = str(side or "").upper()
    if side_u not in {"LONG", "SHORT"}:
        return False, "BLOCKED_TREND_MISMATCH", "無效方向", {}
    if has_open_position or int(open_orders_count or 0) > 0:
        return False, "BLOCK_EXISTING_POSITION_OR_ORDER", "已有持倉或未成交掛單禁開", {}
    if closed_1m is None or len(closed_1m) < 2 or closed_3m is None or len(closed_3m) < 1:
        return False, "BLOCKED_PRICE_STRUCTURE", "1M或3M已收線資料不足", {}

    try:
        c1, c2 = float(closed_1m["close"].iloc[-1]), float(closed_1m["close"].iloc[-2])
        o1, o2 = float(closed_1m["open"].iloc[-1]), float(closed_1m["open"].iloc[-2])
        h1, h2 = float(closed_1m["high"].iloc[-1]), float(closed_1m["high"].iloc[-2])
        lo1, lo2 = float(closed_1m["low"].iloc[-1]), float(closed_1m["low"].iloc[-2])
        mid_1m = float(closed_1m["kc_middle"].iloc[-1])
        mid_1m_prev = float(closed_1m["kc_middle"].iloc[-2])
        u1 = float(closed_1m["kc_upper"].iloc[-1])
        l1 = float(closed_1m["kc_lower"].iloc[-1])
        atr_1m = float(closed_1m["atr"].iloc[-1]) if "atr" in closed_1m.columns else 0.0
        e3_s = (
            closed_3m["ema3"].astype(float)
            if "ema3" in closed_3m.columns
            else closed_3m["close"].astype(float).ewm(span=3, adjust=False).mean()
        )
        ema3_c = float(e3_s.iloc[-1])
    except (KeyError, TypeError, ValueError, IndexError):
        return False, "BLOCKED_PRICE_STRUCTURE", "1M/3M指標讀取異常", {}

    if not all(math.isfinite(v) and v > 0 for v in (c1, c2, o1, o2, h1, h2, lo1, lo2, mid_1m, mid_1m_prev, u1, l1, ema3_c)):
        return False, "BLOCKED_PRICE_STRUCTURE", "1M/3M指標含NaN", {}
    if not math.isfinite(atr_1m) or atr_1m < 0:
        atr_1m = 0.0

    # 1. 假突破反轉吞沒結構 ＋ 1M 中軌峰頂轉下／谷底轉上拐點確認
    pt_ok, pt_code, pt_zh, pt_meta = check_midline_peak_trough_turn(side_u, closed_1m)
    if not pt_ok:
        return False, pt_code, pt_zh, pt_meta
    prev_mid_body = 0.5 * (o2 + c2)
    if side_u == "SHORT":
        prev_fakeout_up = (c2 > o2) and (h2 > mid_1m_prev)
        engulf_down = (c1 < o1) and (c1 < mid_1m) and (c1 < ema3_c) and (c1 <= prev_mid_body or c1 <= o2)
        if not (prev_fakeout_up and engulf_down):
            return False, "BLOCKED_PRICE_STRUCTURE", "未構成誘多失敗反轉吞沒陰線禁空", {}
    else:
        prev_fakeout_down = (c2 < o2) and (lo2 < mid_1m_prev)
        engulf_up = (c1 > o1) and (c1 > mid_1m) and (c1 > ema3_c) and (c1 >= prev_mid_body or c1 >= o2)
        if not (prev_fakeout_down and engulf_up):
            return False, "BLOCKED_PRICE_STRUCTURE", "未構成誘空失敗反轉吞沒陽線禁多", {}

    # 2. 全鏈路異常 K 棒防追高殺低護欄（與通道 A 完全一致）
    if atr_1m > 0 and (h1 - lo1) > 2.5 * atr_1m:
        return False, "BLOCKED_ABNORMAL_CANDLE_RANGE", "單根K棒振幅超過2.5倍ATR禁止追價", {}
    half_width = max((u1 - l1) * 0.5, 1e-12)
    body = abs(c1 - o1)
    if side_u == "LONG":
        if c1 >= u1 or (c1 - mid_1m) > 0.80 * half_width:
            return False, "BLOCKED_LONG_OVEREXTENDED_NEAR_UPPER_KC", "收盤已貼近或衝破1M KC上軌禁追多", {}
        if (h1 - c1) > body:
            return False, "BLOCKED_REVERSAL_WICK", "上影線大於實體長度防插針禁多", {}
    else:
        if c1 <= l1 or (mid_1m - c1) > 0.80 * half_width:
            return False, "BLOCKED_SHORT_OVEREXTENDED_NEAR_LOWER_KC", "收盤已貼近或跌破1M KC下軌禁追空", {}
        if (c1 - lo1) > body:
            return False, "BLOCKED_REVERSAL_WICK", "下影線大於實體長度防插針禁空", {}

    # 3. 同向防接刀（反向反手自動豁免）
    kc_ok, kc_code, kc_zh, kc_meta = check_anti_knife_catching_guards(
        side_u, closed_1m, ema3_c,
        last_exit_side=last_exit_side,
        touched_outer_band_before_exit=touched_outer_band_before_exit,
        swing_extreme_price=swing_extreme_price,
    )
    if not kc_ok:
        return False, kc_code, kc_zh, kc_meta

    side_zh = "多" if side_u == "LONG" else "空"
    return True, "ENTRY_FAKEOUT_REVERSAL_ENGULF", f"假突破反轉吞沒開{side_zh}", {
        "ema3_3m": ema3_c,
        "mid_1m": mid_1m,
        "reverse_flip_exempt": bool(last_exit_side and str(last_exit_side).upper() != side_u),
    }


def evaluate_dual_channel_closed_loop_entry(
    side: str,
    closed_1m,
    closed_3m,
    quote_val: float,
    **kwargs,
) -> tuple[bool, str, str, dict]:
    """雙通道互斥入口：優先評估通道 A（交叉共振），未命中再評估通道 B（假突破吞沒）。"""
    ok_a, code_a, zh_a, meta_a = evaluate_cross_3m_ema3_kc_mid_entry(
        side, closed_1m, closed_3m, quote_val, **kwargs,
    )
    if ok_a:
        return True, code_a, zh_a, {**meta_a, "channel": "A"}
    ok_b, code_b, zh_b, meta_b = evaluate_fakeout_reversal_engulf_entry(
        side, closed_1m, closed_3m, quote_val, **kwargs,
    )
    if ok_b:
        return True, code_b, zh_b, {**meta_b, "channel": "B"}
    return False, code_a, zh_a, meta_a


def check_anti_knife_catching_guards(
    side_u: str,
    closed_1m,
    ema3_3m: float | None,
    *,
    last_exit_side: str = "",
    touched_outer_band_before_exit: bool = False,
    swing_extreme_price: float = 0.0,
) -> tuple[bool, str, str, dict]:
    """三道防過早開倉／防接刀進場護欄（100% 多空對稱）：
    1. 禁止逆色 K 棒收線當下直接開倉（多禁陰線、空禁陽線）
    2. 禁止平倉後同向回檔接刀（須重新站穩/跌破中軌+3M EMA3、止跌收陽/止漲收陰且不再創回檔新低/反彈新高）
    3. 波段極值回落冷卻（觸及外軌平倉後，須突破前高/跌破前低，或連 2 根收穩於中軌+3M EMA3 同側）
    """
    try:
        close_s = closed_1m["close"].astype(float)
        open_s = closed_1m["open"].astype(float) if "open" in closed_1m.columns else close_s
        high_s = closed_1m["high"].astype(float) if "high" in closed_1m.columns else close_s
        low_s = closed_1m["low"].astype(float) if "low" in closed_1m.columns else close_s
        c1, c2 = float(close_s.iloc[-1]), float(close_s.iloc[-2])
        o1 = float(open_s.iloc[-1])
        h1, h2 = float(high_s.iloc[-1]), float(high_s.iloc[-2])
        lo1, lo2 = float(low_s.iloc[-1]), float(low_s.iloc[-2])
        mid_1m = float(closed_1m["kc_middle"].iloc[-1])
        mid_1m_prev = float(closed_1m["kc_middle"].iloc[-2])
    except (KeyError, TypeError, ValueError, IndexError):
        return False, "BLOCKED_PRICE_STRUCTURE", "1M已收線K棒資料不足", {}

    # 護欄 2(3)：禁止在逆色 K 棒收線當下直接開倉（多禁陰線、空禁陽線）
    if side_u == "LONG" and c1 <= o1:
        return False, "BLOCKED_LONG_BEARISH_CANDLE", "禁止在陰線收線當下直接開多", {"close": c1, "open": o1}
    if side_u == "SHORT" and c1 >= o1:
        return False, "BLOCKED_SHORT_BULLISH_CANDLE", "禁止在陽線收線當下直接開空", {"close": c1, "open": o1}

    same_side_post_exit = str(last_exit_side or "").upper() == side_u
    if same_side_post_exit:
        # 護欄 1：禁止平倉後同向回檔接刀（低點不得再創回檔新低 / 高點不得再創反彈新高）
        if side_u == "LONG":
            if lo1 < lo2:
                return False, "BLOCKED_POST_EXIT_KNIFE_CATCH_LONG", "平多後回檔仍創低點禁止接刀開多", {
                    "low_1": lo1, "low_2": lo2,
                }
        else:
            if h1 > h2:
                return False, "BLOCKED_POST_EXIT_KNIFE_CATCH_SHORT", "平空後反彈仍創高點禁止接刀開空", {
                    "high_1": h1, "high_2": h2,
                }

        # 護欄 3：波段極值回落冷卻（觸及外軌平倉後，須突破前高/前低或連 2 根收穩同側）
        if touched_outer_band_before_exit:
            if side_u == "LONG":
                broke_prev_high = (swing_extreme_price > 0 and c1 > swing_extreme_price)
                held_2bars = (c1 > mid_1m and c2 > mid_1m_prev and (ema3_3m is None or (c1 > ema3_3m and c2 > ema3_3m)))
                if not (broke_prev_high or held_2bars):
                    return False, "BLOCKED_SWING_EXTREME_RETRACE_LONG", "觸及上軌平多回落未破前高且未連2根站穩禁多", {}
            else:
                broke_prev_low = (swing_extreme_price > 0 and c1 < swing_extreme_price)
                held_2bars = (c1 < mid_1m and c2 < mid_1m_prev and (ema3_3m is None or (c1 < ema3_3m and c2 < ema3_3m)))
                if not (broke_prev_low or held_2bars):
                    return False, "BLOCKED_SWING_EXTREME_RETRACE_SHORT", "觸及下軌平空反彈未破前低且未連2根壓穩禁空", {}

    return True, "OK", "", {}


def check_dual_ema_resonance(
    side: str,
    quote_val: float,
    closed_3m,
    closed_5m,
    atr_1m: float = 0.0,
) -> tuple[bool, str, str, dict]:
    """雙線互補開倉共振濾網（5M EMA5 定方向 + 3M EMA3 抓時機，多空 100% 對稱）。"""
    side_u = str(side or "").upper()
    if side_u not in {"LONG", "SHORT"} or not (math.isfinite(quote_val) and quote_val > 0):
        return True, "", "", {}
    if closed_3m is None or len(closed_3m) < 2 or closed_5m is None or len(closed_5m) < 2:
        return True, "", "", {}
    try:
        e3_s = (
            closed_3m["ema3"].astype(float)
            if "ema3" in closed_3m.columns
            else closed_3m["close"].astype(float).ewm(span=3, adjust=False).mean()
        )
        e5_s = (
            closed_5m["ema7"].astype(float)
            if "ema7" in closed_5m.columns
            else closed_5m["close"].astype(float).ewm(span=7, adjust=False).mean()
        )
        ema3_curr, ema3_prev = float(e3_s.iloc[-1]), float(e3_s.iloc[-2])
        ema5_curr, ema5_prev = float(e5_s.iloc[-1]), float(e5_s.iloc[-2])
    except (KeyError, TypeError, ValueError, IndexError):
        return True, "", "", {}

    if not all(math.isfinite(v) and v > 0 for v in (ema3_curr, ema3_prev, ema5_curr, ema5_prev)):
        return True, "", "", {}

    atr_ok = math.isfinite(atr_1m) and atr_1m > 0
    deadzone_5m = 0.02 * atr_1m if atr_ok else quote_val * 0.0001
    if abs(ema5_curr - ema5_prev) <= deadzone_5m:
        return False, "BLOCK_5M_EMA10_FLAT_DEADZONE", (
            f"{side_u} / 5M EMA10斜率處於橫盤死區，不新開倉"
        ), {"ema10_slope": round(ema5_curr - ema5_prev, 8), "deadzone": round(deadzone_5m, 8)}
    tol_slope = 0.05 * atr_1m if atr_ok else quote_val * 0.0002
    tol_mode_a = 0.10 * atr_1m if atr_ok else quote_val * 0.0004
    tol_mode_b = 0.20 * atr_1m if atr_ok else quote_val * 0.0008
    max_fishtail = 6.0 * atr_1m if atr_ok else quote_val * 0.030
    meta = {
        "ema3_3m_curr": round(ema3_curr, 8),
        "ema3_3m_prev": round(ema3_prev, 8),
        "ema10_5m_curr": round(ema5_curr, 8),
        "ema10_5m_prev": round(ema5_prev, 8),
        "quote": round(quote_val, 8),
        "atr_1m": round(atr_1m, 8) if atr_ok else 0.0,
    }

    if side_u == "LONG":
        fast_ok = (
            ema3_curr > ema3_prev
            and quote_val > ema3_curr
            and (ema3_curr - ema5_curr) <= max_fishtail
        )
        mode_a = (ema5_curr >= ema5_prev - tol_slope) and (quote_val >= ema5_curr + tol_mode_a)
        mode_b = (quote_val >= ema5_curr + tol_mode_b) and (ema3_curr > ema5_curr)
        if not (fast_ok and (mode_a or mode_b)):
            return False, "BLOCKED_SLOW_EMA10_RESISTANCE_OR_MISMATCH_LONG", "5M EMA10 壓制或雙線未共鳴/魚尾過遠禁開多", meta
    else:
        fast_ok = (
            ema3_curr < ema3_prev
            and quote_val < ema3_curr
            and (ema5_curr - ema3_curr) <= max_fishtail
        )
        mode_a = (ema5_curr <= ema5_prev + tol_slope) and (quote_val <= ema5_curr - tol_mode_a)
        mode_b = (quote_val <= ema5_curr - tol_mode_b) and (ema3_curr < ema5_curr)
        if not (fast_ok and (mode_a or mode_b)):
            return False, "BLOCKED_SLOW_EMA10_SUPPORT_OR_MISMATCH_SHORT", "5M EMA10 托底或雙線未共鳴/魚尾過遠禁開空", meta

    return True, "", "", meta


def check_short_anti_chasing(df_1m, ind_1m, ind_3m, ind_5m):
    """防止空單追殺低位：只檔空單，不影響多單。"""
    if df_1m is None or len(df_1m) < 15:
        return False, "BLOCK_SHORT_ANTI_CHASE_DATA_MISSING"
    try:
        close_1m = float(df_1m["close"].iloc[-1])
        open_1m = float(df_1m["open"].iloc[-1])
        low_1m = float(df_1m["low"].iloc[-1])
        kc_mid_slope_3m = float(ind_3m["kc_mid_slope"])
        kc_mid_1m = float(ind_1m["kc_mid"])
        kc_mid_slope_1m = float(ind_1m["kc_mid_slope"])
        kc_upper = float(ind_1m["kc_upper"])
        kc_lower = float(ind_1m["kc_lower"])
        ema7_3m = ind_3m.get("ema7")
        ema10_5m = ind_5m.get("ema10")
        ema7_3m = float(ema7_3m) if ema7_3m is not None else math.nan
        ema10_5m = float(ema10_5m) if ema10_5m is not None else math.nan
    except (KeyError, TypeError, ValueError, OverflowError, IndexError):
        return False, "BLOCK_SHORT_ANTI_CHASE_DATA_MISSING"
    values = (
        close_1m,
        open_1m,
        low_1m,
        kc_mid_slope_3m,
        kc_mid_1m,
        kc_mid_slope_1m,
        kc_upper,
        kc_lower,
        ema7_3m,
        ema10_5m,
    )
    if not all(math.isfinite(value) for value in values):
        return False, "BLOCK_SHORT_ANTI_CHASE_DATA_MISSING"

    if kc_mid_slope_3m >= 0:
        return False, "BLOCK_3M_KC_NOT_DOWN"
    if kc_mid_slope_1m > 0 or close_1m >= kc_mid_1m:
        return False, "BLOCK_1M_REBOUND"
    if close_1m >= ema7_3m or close_1m >= ema10_5m:
        return False, "BLOCK_ABOVE_EMA"

    try:
        lows_values = df_1m["low"].astype(float).tail(12).tolist()
    except (KeyError, TypeError, ValueError, OverflowError):
        return False, "BLOCK_SHORT_ANTI_CHASE_DATA_MISSING"
    if len(lows_values) < 12 or not all(math.isfinite(value) for value in lows_values):
        return False, "BLOCK_SHORT_ANTI_CHASE_DATA_MISSING"
    recent_min = float(min(lows_values[:-3]))
    last_3_lows = [float(value) for value in lows_values[-3:]]
    is_higher_lows = (
        last_3_lows[2] > last_3_lows[1]
        and last_3_lows[1] > last_3_lows[0]
    )
    not_breaking_bottom = last_3_lows[2] > recent_min
    if is_higher_lows and not_breaking_bottom:
        return False, "BLOCK_HIGHER_LOWS"

    kc_width = kc_upper - kc_lower
    if kc_width > 0:
        pos_in_kc = (close_1m - kc_lower) / kc_width
        if pos_in_kc < 0.15:
            return False, "BLOCK_OVERSOLD_KC"

    body = abs(close_1m - open_1m)
    lower_wick = min(close_1m, open_1m) - low_1m
    if lower_wick > body * 1.5 and close_1m >= open_1m:
        return False, "BLOCK_LOWER_WICK"

    return True, "PASS"


def final_entry_gate(
    side: str,
    closed_1m,
    quote_val: float,
    *,
    closed_3m=None,
    closed_5m=None,
    symbol: str = "",
    now_ts: float | None = None,
    fee_rate: float = 0.0005,
    entry_mode: str = "NORMAL",
    last_exit_reason: str = "",
    has_open_position: bool = False,
    open_orders_count: int = 0,
    **_kwargs,
) -> tuple[bool, str, str, dict]:
    """完整多空對稱趨勢延續進場總閘門（允許逆色 K 棒順勢開倉、雙 KC 中軌 + 3M EMA3 結構 + 1.5x 影線保護 + 手續費空間保護）。"""
    side_u = str(side or "").upper()
    if side_u not in {"LONG", "SHORT"}:
        return False, "BLOCKED_TREND_MISMATCH", "無效開倉方向", {}
    if has_open_position or int(open_orders_count or 0) > 0:
        return False, "BLOCK_EXISTING_POSITION_OR_ORDER", "已有持倉或未成交掛單禁開", {}

    if closed_1m is None or len(closed_1m) < 2 or not (math.isfinite(quote_val) and quote_val > 0):
        return False, "BLOCKED_PRICE_STRUCTURE", "1M已收線資料未就緒", {}

    try:
        close_s = closed_1m["close"].astype(float)
        open_s = closed_1m["open"].astype(float) if "open" in closed_1m.columns else close_s
        high_s = closed_1m["high"].astype(float) if "high" in closed_1m.columns else close_s
        low_s = closed_1m["low"].astype(float) if "low" in closed_1m.columns else close_s
        c1 = float(close_s.iloc[-1])
        o1 = float(open_s.iloc[-1])
        h1 = float(high_s.iloc[-1])
        lo1 = float(low_s.iloc[-1])
        mid_1m = float(closed_1m["kc_middle"].iloc[-1]) if "kc_middle" in closed_1m.columns else 0.0
        mid_1m_prev = float(closed_1m["kc_middle"].iloc[-2]) if "kc_middle" in closed_1m.columns else 0.0
        u1 = float(closed_1m["kc_upper"].iloc[-1]) if "kc_upper" in closed_1m.columns else 0.0
        l1 = float(closed_1m["kc_lower"].iloc[-1]) if "kc_lower" in closed_1m.columns else 0.0
        atr_1m = float(closed_1m["atr"].iloc[-1]) if "atr" in closed_1m.columns else 0.0
    except (KeyError, TypeError, ValueError, IndexError):
        return False, "BLOCKED_PRICE_STRUCTURE", "1M指標讀取異常", {}

    if not all(math.isfinite(v) and v > 0 for v in (c1, o1, mid_1m, mid_1m_prev, u1, l1)):
        return False, "BLOCKED_PRICE_STRUCTURE", "1M指標數值含NaN", {}
    if not math.isfinite(atr_1m) or atr_1m < 0:
        atr_1m = 0.0

    # 取得 3M KC 中軌與 3M EMA3（深粉紅線）
    mid_3m = None
    mid_3m_prev = None
    ema3_3m = None
    ema3_3m_prev = None
    if closed_3m is not None and len(closed_3m) >= 2:
        try:
            if "kc_middle" in closed_3m.columns:
                _m3c, _m3p = float(closed_3m["kc_middle"].iloc[-1]), float(closed_3m["kc_middle"].iloc[-2])
                if math.isfinite(_m3c) and math.isfinite(_m3p) and _m3c > 0 and _m3p > 0:
                    mid_3m, mid_3m_prev = _m3c, _m3p
            _e3_s = (
                closed_3m["ema3"].astype(float)
                if "ema3" in closed_3m.columns
                else closed_3m["close"].astype(float).ewm(span=3, adjust=False).mean()
            )
            _e3c, _e3p = float(_e3_s.iloc[-1]), float(_e3_s.iloc[-2])
            if math.isfinite(_e3c) and math.isfinite(_e3p) and _e3c > 0 and _e3p > 0:
                ema3_3m, ema3_3m_prev = _e3c, _e3p
        except (KeyError, TypeError, ValueError, IndexError):
            pass

    side_zh = "多" if side_u == "LONG" else "空"
    round_trip_fee = 2.0 * float(fee_rate) * quote_val

    # 0.5. 緊急止損後 10 分鐘同向冷卻鎖 ＋ 距 1M 中軌 1.8 ATR 追單攔截（疊加 AND，多空對稱）
    if symbol:
        emg_blocked, emg_code, emg_meta = check_emergency_sl_cooldown(
            symbol, side_u, current_price=quote_val, mid_1m=mid_1m, now_ts=now_ts,
        )
        if emg_blocked:
            return False, emg_code, "緊急止損後同向冷卻鎖生效，禁止原地重開", emg_meta

    if (
        side_u == "SHORT"
        and closed_3m is not None
        and len(closed_3m) >= 2
        and closed_5m is not None
        and len(closed_5m) >= 1
        and mid_3m is not None
    ):
        ind_3m = {
            "kc_mid_slope": (
                mid_3m - mid_3m_prev
                if mid_3m is not None and mid_3m_prev is not None
                else 0.0
            ),
            "ema7": (
                float(closed_3m["ema7"].iloc[-1])
                if closed_3m is not None and "ema7" in closed_3m.columns and len(closed_3m) >= 1
                else ema3_3m
            ),
        }
        ind_5m = {"ema10": None}
        if closed_5m is not None and len(closed_5m) >= 1:
            ema10_s = (
                closed_5m["ema10"].astype(float)
                if "ema10" in closed_5m.columns
                else closed_5m["close"].astype(float).ewm(span=10, adjust=False).mean()
            )
            ind_5m["ema10"] = float(ema10_s.iloc[-1])
        ind_1m = {
            "kc_mid_slope": mid_1m - mid_1m_prev,
            "kc_mid": mid_1m,
            "kc_upper": u1,
            "kc_lower": l1,
        }
        anti_allowed, anti_reason = check_short_anti_chasing(
            closed_1m,
            ind_1m,
            ind_3m,
            ind_5m,
        )
        if not anti_allowed:
            return False, anti_reason, "空單防追底濾網阻擋", {
                "close_1m": c1,
                "ind_1m": ind_1m,
                "ind_3m": ind_3m,
                "ind_5m": ind_5m,
            }
    oe_ok, oe_code, oe_zh, oe_meta = check_overextended_from_mid(side_u, quote_val, mid_1m, atr_1m)
    if not oe_ok:
        return False, oe_code, oe_zh, oe_meta
    nw_ok, nw_code, nw_zh, nw_meta = check_narrow_kc_width(
        u1, l1, mid_1m, min_kc_width_pct=float(_kwargs.get("min_kc_width_pct", MIN_KC_WIDTH_PCT))
    )
    if not nw_ok:
        return False, nw_code, nw_zh, nw_meta
    fk_ok, fk_code, fk_zh, fk_meta = check_fakeout_spike_and_kc_outer_guard(side_u, closed_1m, quote_val)
    if not fk_ok:
        return False, fk_code, fk_zh, fk_meta
    de_ok, de_code, de_zh, de_meta = check_dual_ema_resonance(side_u, quote_val, closed_3m, closed_5m, atr_1m)
    if not de_ok:
        return False, de_code, de_zh, de_meta
    ef_ok, ef_code, ef_zh, ef_meta = check_ema_forbid_entry_rules(side_u, quote_val, closed_3m, closed_5m, atr_1m)
    if not ef_ok:
        return False, ef_code, ef_zh, ef_meta
    ex_ok, ex_code, ex_zh, ex_meta = check_3m_ema3_mid_expansion(
        side_u,
        closed_3m,
        min_dist_ratio=float(_kwargs.get("min_3m_ema3_mid_dist_ratio", MIN_3M_EMA3_MID_DIST_RATIO)),
        min_expand_ratio=float(_kwargs.get("min_3m_ema3_expand_delta_ratio", MIN_3M_EMA3_EXPAND_DELTA_RATIO)),
    )
    if not ex_ok:
        return False, ex_code, ex_zh, ex_meta
    pb_ok, pb_code, pb_zh, pb_meta = check_pullback_confirm(side_u, closed_1m, closed_3m)
    if not pb_ok:
        return False, pb_code, pb_zh, pb_meta

    # 作法 B：當 5M EMA10 位於 1M KC 中軌上方時，預設不開多單（防反彈/震盪拉鋸區追高）
    if ENABLE_5M_EMA10_ABOVE_MID_NO_LONG and side_u == "LONG" and closed_5m is not None and len(closed_5m) >= 1:
        try:
            _e10_s = (
                closed_5m["ema10"].astype(float)
                if "ema10" in closed_5m.columns
                else closed_5m["close"].astype(float).ewm(span=10, adjust=False).mean()
            )
            _e10_val = float(_e10_s.iloc[-1])
            if math.isfinite(_e10_val) and _e10_val > mid_1m:
                # 僅在結構未偏空且價格有效站穩 5M EMA10 上方超過 0.1% 時才例外放行
                if not (mid_1m >= mid_1m_prev and quote_val > _e10_val * 1.001):
                    return False, "BLOCK_LONG_5M_EMA10_ABOVE_MID", (
                        f"LONG / 5M EMA10({_e10_val:.6f})>中軌({mid_1m:.6f})，預設不開多"
                    ), {"ema10_5m": round(_e10_val, 8), "mid_1m": round(mid_1m, 8)}
        except (KeyError, TypeError, ValueError, IndexError):
            pass

    # 1. 雙中軌趨勢確認：1M KC 中軌斜率嚴格同向 ＋ 強制順應 3M KC 中軌方向（含走平容忍區間）
    if side_u == "LONG":
        if (
            ENABLE_3M_EMA3_DYNAMIC_RULES
            and ENABLE_3M_KC_DIRECTION_FILTER
            and mid_3m is not None
            and mid_3m_prev is not None
            and mid_3m < mid_3m_prev * (1.0 - KC_3M_FLAT_TOLERANCE_RATIO)
        ):
            return False, "BLOCK_LONG_3M_KC_DOWN", "LONG / 3M KC中軌向下禁多", {
                "mid_3m": mid_3m, "mid_3m_prev": mid_3m_prev,
            }
        if mid_1m <= mid_1m_prev:
            return False, "BLOCKED_LONG_MIDLINE_NOT_RISING", "1M KC中軌未嚴格向上禁止開多", {
                "mid_1m": mid_1m, "mid_1m_prev": mid_1m_prev,
            }
    else:
        if (
            ENABLE_3M_EMA3_DYNAMIC_RULES
            and ENABLE_3M_KC_DIRECTION_FILTER
            and mid_3m is not None
            and mid_3m_prev is not None
            and mid_3m > mid_3m_prev * (1.0 + KC_3M_FLAT_TOLERANCE_RATIO)
        ):
            return False, "BLOCK_SHORT_3M_KC_UP", "SHORT / 3M KC中軌向上禁空", {
                "mid_3m": mid_3m, "mid_3m_prev": mid_3m_prev,
            }
        if mid_1m >= mid_1m_prev:
            return False, "BLOCKED_SHORT_MIDLINE_NOT_FALLING", "1M KC中軌未嚴格向下禁止開空", {
                "mid_1m": mid_1m, "mid_1m_prev": mid_1m_prev,
            }

    # 2. 均線結構支撐/壓制（允許逆色 K 棒順勢開倉：只要收盤守住 1M KC 中軌與 3M EMA3 同側即可）
    if side_u == "LONG":
        if not (c1 > mid_1m and (ema3_3m is None or c1 > ema3_3m)):
            return False, "BLOCKED_PRICE_STRUCTURE", "收盤價未同時站穩1M KC中軌與3M EMA3上方禁多", {
                "close_1m": c1, "mid_1m": mid_1m, "ema3_3m": ema3_3m,
            }
    else:
        if not (c1 < mid_1m and (ema3_3m is None or c1 < ema3_3m)):
            return False, "BLOCKED_PRICE_STRUCTURE", "收盤價未同時位於1M KC中軌與3M EMA3下方禁空", {
                "close_1m": c1, "mid_1m": mid_1m, "ema3_3m": ema3_3m,
            }

    # 2.5. 防過早開倉／防接刀三道護欄（禁逆色開倉 ＋ 平倉後防接刀 ＋ 波段極值回落冷卻）
    kc_ok, kc_code, kc_zh, kc_meta = check_anti_knife_catching_guards(
        side_u,
        closed_1m,
        ema3_3m,
        last_exit_side=str(_kwargs.get("last_exit_side") or ""),
        touched_outer_band_before_exit=bool(_kwargs.get("touched_outer_band_before_exit", False)),
        swing_extreme_price=float(_kwargs.get("swing_extreme_price") or 0.0),
    )
    if not kc_ok:
        return False, kc_code, kc_zh, kc_meta

    # 3. 防追高/防殺低反轉影線濾網（反向長影線 > 實體 1.5 倍禁開）
    body = abs(c1 - o1)
    body_ref = max(body, 0.1 * atr_1m, 1e-12)
    upper_wick = max(0.0, h1 - max(o1, c1))
    lower_wick = max(0.0, min(o1, c1) - lo1)
    if side_u == "LONG" and upper_wick > 1.5 * body_ref:
        return False, "BLOCKED_REVERSAL_WICK", "出現超長上影線(>實體1.5倍)防追高禁多", {
            "upper_wick": upper_wick, "body": body,
        }
    if side_u == "SHORT" and lower_wick > 1.5 * body_ref:
        return False, "BLOCKED_REVERSAL_WICK", "出現超長下影線(>實體1.5倍)防殺低禁空", {
            "lower_wick": lower_wick, "body": body,
        }

    # 4. 手續費空間保護（改以整條 1M KC 通道總寬度檢核，避免順勢貼軌突破被誤殺，多空對稱）
    kc_total_width = u1 - l1
    if kc_total_width < 1.0 * round_trip_fee:
        return False, "BLOCKED_FEE_BUFFER", f"1M通道總寬度不足手續費覆蓋禁{side_zh}", {
            "kc_total_width": kc_total_width, "min_width": 1.0 * round_trip_fee,
        }

    # 4.5. 均線糾結走平、KC 上下軌平行/收口、5M EMA5 走平禁開（含大實體真突破豁免）
    rb_ok, rb_code, rb_zh, rb_meta = check_ribbon_bands_and_5m_ema5_flat(side_u, closed_1m, closed_5m)
    if not rb_ok:
        return False, rb_code, rb_zh, rb_meta

    # 鎖利平倉後若 3M EMA3 趨勢未反轉，不受冷卻鎖死直接允許順勢再進場
    is_reentry = str(last_exit_reason or "").upper() == "PROFIT_LOCK_EXIT"
    code = f"PERMIT_TREND_REENTRY_{side_u}" if is_reentry else f"PERMIT_TREND_CONT_{side_u}"
    zh = f"鎖利後順勢接回開{side_zh}" if is_reentry else f"雙中軌+3M_EMA3順勢開{side_zh}"
    return True, code, zh, {
        "mid_1m": mid_1m, "mid_3m": mid_3m, "ema3_3m": ema3_3m, "is_reentry": is_reentry,
    }


def evaluate_pure_5m_ema_mid_entry(
    side: str,
    closed_1m,
    closed_5m,
    quote_val: float,
    *,
    closed_3m=None,
    symbol: str = "",
    now_ts: float | None = None,
    bid_price: float | None = None,
    ask_price: float | None = None,
    daily_starting_balance: float = 150.0,
    state_path: str = _RISK_STATE_PATH,
    **kwargs,
) -> tuple[bool, str, str, dict]:
    """統一導向單一不可繞過總閘門 final_entry_gate()（保留舊呼叫介面相容性）。"""
    return final_entry_gate(
        side,
        closed_1m,
        quote_val,
        closed_3m=closed_3m,
        closed_5m=closed_5m,
        symbol=symbol,
        now_ts=now_ts,
        **kwargs,
    )
