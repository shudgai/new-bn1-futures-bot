"""Fail-closed completed-bar MA5/MA15 crossover entry authorization."""

import math
from typing import Any, Dict, Tuple, Optional

import pandas as pd

from core.services.candle_data import closed_entry_candles
from core.gates.kc_room_policy import minimum_kc_half_channel_room_ratio

REVERSAL_LOOKBACK_BARS = 10
MAX_CROSS_AGE_BARS = 3
MIN_KC_HALF_CHANNEL_ROOM_RATIO = 0.25
CONFLUENT_KC_HALF_CHANNEL_ROOM_RATIO = 0.12
PENDING_RETEST_MIN_ROOM_RATIO = 0.15
PENDING_RETEST_EXPANSION_ROOM_RATIO = 0.08
PENDING_RETEST_WINDOW_BARS = 7


def _turning_point_confirmation(
    closed: pd.DataFrame, side: str, cross_index: int, quote: float,
    min_room_ratio: float,
):
    """Require an outer-rail swing extreme before the MA5/MA15 cross."""
    if cross_index <= 0 or len(closed) < 3:
        return False, "BLOCKED_OUTER_TURN_DATA_INSUFFICIENT", {}
    start = max(0, cross_index - REVERSAL_LOOKBACK_BARS)
    prior = closed.iloc[start:cross_index]
    current = closed.iloc[-1]
    previous = closed.iloc[-2]
    if prior.empty:
        return False, "BLOCKED_OUTER_TURN_NOT_BEFORE_CROSS", {}

    try:
        atr = float(current["atr"])
        middle = float(current["kc_middle"])
        ma5 = float(current.get("ma5", current.get("_wild_ma5")))
        ma15 = float(current.get("ma15", current.get("_wild_ma15")))
        prev_ma5 = float(previous.get("ma5", previous.get("_wild_ma5")))
        opening = float(current["open"])
        close = float(current["close"])
        prev_middle = float(previous["kc_middle"])
        if not all(math.isfinite(v) and v > 0 for v in (atr, middle, ma5, ma15, prev_ma5, opening, close, prev_middle)):
            raise ValueError("invalid turning-point indicators")

        if side == "SHORT":
            pivot_idx = prior["high"].astype(float).idxmax()
            pivot = prior.loc[pivot_idx]
            pivot_high = float(pivot["high"])
            pivot_close = float(pivot["close"])
            pivot_upper = float(pivot["kc_upper"])
            upper = float(current["kc_upper"])
            prev_upper = float(previous["kc_upper"])
            lower = float(current["kc_lower"])
            remaining_room = min(
                (close - lower) / (middle - lower) if middle > lower else -1.0,
                (quote - lower) / (middle - lower) if middle > lower else -1.0,
            )
            structure_valid = (
                pivot_high >= pivot_upper
                and float(current["high"]) < pivot_high
                and close < pivot_close
                and upper <= prev_upper
                and ma5 < ma15 and ma5 < prev_ma5
                and close < opening
            )
            reason = "BLOCKED_SHORT_OUTER_TOP_TURN_NOT_CONFIRMED"
        else:
            pivot_idx = prior["low"].astype(float).idxmin()
            pivot = prior.loc[pivot_idx]
            pivot_low = float(pivot["low"])
            pivot_close = float(pivot["close"])
            pivot_lower = float(pivot["kc_lower"])
            lower = float(current["kc_lower"])
            prev_lower = float(previous["kc_lower"])
            upper = float(current["kc_upper"])
            remaining_room = min(
                (upper - close) / (upper - middle) if upper > middle else -1.0,
                (upper - quote) / (upper - middle) if upper > middle else -1.0,
            )
            structure_valid = (
                pivot_low <= pivot_lower
                and float(current["low"]) > pivot_low
                and close > pivot_close
                and lower >= prev_lower
                and ma5 > ma15 and ma5 > prev_ma5
                and close > opening
            )
            reason = "BLOCKED_LONG_OUTER_BOTTOM_TURN_NOT_CONFIRMED"

        details = {
            "turning_point_index": int(closed.index.get_loc(pivot_idx)),
            "turning_point_price": pivot_high if side == "SHORT" else pivot_low,
            "kc_outer_current": upper if side == "SHORT" else lower,
            "remaining_channel_room_ratio": remaining_room,
            "ma_gap_atr": abs(ma5 - ma15) / atr,
            "kc_mid_slope_atr": abs(middle - prev_middle) / atr,
            "lookback_bars": REVERSAL_LOOKBACK_BARS,
            "structural_turn_confirmed": structure_valid,
            "required_room_ratio": min_room_ratio,
        }
        if details["ma_gap_atr"] < 0.15 and details["kc_mid_slope_atr"] < 0.05:
            return False, "BLOCKED_MA_CROSS_AND_KC_MIDLINE_CHOP", details
        if structure_valid and remaining_room < min_room_ratio:
            details["pending_retest_eligible"] = (
                remaining_room >= 0.0
                and remaining_room < CONFLUENT_KC_HALF_CHANNEL_ROOM_RATIO
            )
            return False, (
                f"BLOCKED_{side}_KC_ROOM_PENDING_RETEST"
                if details["pending_retest_eligible"]
                else f"BLOCKED_{side}_KC_ROOM_INSUFFICIENT"
            ), details
        return structure_valid, "PERMIT_OUTER_TURN_MA_CROSS" if structure_valid else reason, details
    except (KeyError, TypeError, ValueError, IndexError, OverflowError):
        return False, "BLOCKED_OUTER_TURN_DATA_INVALID", {}


def _kc_direction(row: pd.Series) -> str:
    value = str(row.get("kc_trend") or row.get("channel_state") or "").strip().upper()
    if value in {"UP", "KC向上", "KC_TREND_UP", "UPTREND", "BULLISH", "LONG"}:
        return "UP"
    if value in {"DOWN", "KC向下", "KC_TREND_DOWN", "DOWNTREND", "BEARISH", "SHORT"}:
        return "DOWN"
    return "RANGE"


def ma_cross_gate_exempt_for_entry(
    entry_type: Any = None,
    entry_phase: Any = None,
    strategy_type: Any = None,
    entry_pattern: Any = None,
    structure_confirmation: Any = None,
) -> bool:
    """Identify independently confirmed breakout and continuation authorities."""
    from core.gates.pipeline import FLAT_LINE_BREAKOUT_TYPES, entry_strategy_type

    normalized_type = str(entry_type or "").upper()
    normalized_phase = str(entry_phase or "").upper()
    normalized_strategy = str(strategy_type or "").upper()
    normalized_pattern = str(entry_pattern or "").upper()
    normalized_confirmation = str(structure_confirmation or "").upper()
    cross_types = {
        "KC_GOLDEN_CROSS_FAST_LONG",
        "KC_DEATH_CROSS_FAST_SHORT",
        "TRIGGER_B_MA_CROSS",
    }
    if normalized_type in {
        "AUTHORIZED_BY_PEAK_REVERSAL_FLIP_SHORT",
        "AUTHORIZED_BY_VALLEY_REVERSAL_FLIP_LONG",
    }:
        return True
    if normalized_type in cross_types:
        return False
    if (
        normalized_strategy in {"BREAKOUT", "TREND_CONTINUATION"}
        or entry_strategy_type(normalized_phase, normalized_strategy) is not None
        or normalized_type in FLAT_LINE_BREAKOUT_TYPES
        or normalized_type in {
            "BEARISH_INSTANT_BREAKOUT",
            "BULLISH_INSTANT_BREAKOUT",
            "KC_LIVE_OUTER_LONG",
            "KC_LIVE_OUTER_SHORT",
            "KC_MIDDLE_TREND_LONG",
            "KC_MIDDLE_TREND_SHORT",
            "KC_OUTSIDE_LONG",
            "KC_OUTSIDE_SHORT",
            "KC_TREND_LONG",
            "KC_TREND_SHORT",
        }
        or normalized_phase in {
            "KC_2BAR_BREAKOUT",
            "KC_2BAR_CLOSED_CONFIRM",
            "KC_LIVE_OUTER_BREAKOUT",
            "KC_LIVE_PATTERN_BREAKOUT",
            "KC_THREE_BAR_BREAKOUT",
            "POST_CLOSE_CONTINUATION_ENTRY",
            "REALTIME_RAIL_BREACH",
        }
        or normalized_pattern in {
            "BREAKOUT",
            "CONFIRMED_2BAR_BREAKOUT",
            "CONTINUATION",
            "CONTINUATION_OUTSIDE_KC",
            "DIP_SNIPER",
            "MID_LINE_BREAKDOWN",
            "MID_LINE_BREAKOUT",
            "MA_CROSSOVER",
            "MEME_PEAK_HUNTER",
            "INSTANT_BREAKOUT_INSIDE",
            "INSTANT_BURST_BREAKOUT",
        }
        or normalized_confirmation in {
            "BREAKOUT",
            "CONFIRMED_2BAR_BREAKOUT",
            "CONTINUATION",
            "CONTINUATION_OUTSIDE_KC",
            "DIP_SNIPER",
            "MID_LINE_BREAKDOWN",
            "MID_LINE_BREAKOUT",
            "MA_CROSSOVER",
            "MEME_PEAK_HUNTER",
            "INSTANT_BREAKOUT_INSIDE",
            "INSTANT_BURST_BREAKOUT",
        }
    ):
        return True
    return False


def store_pending_retest_ticket(
    account: Any, symbol: str, side: str, frame: Any, details: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """Persist an otherwise valid fresh cross that failed only the <12% room gate."""
    if not details.get("pending_retest_eligible"):
        return None
    try:
        closed = closed_entry_candles(frame)
        if closed.empty or "timestamp" not in closed.columns:
            return None
        cross_bar_id = int(float(details.get("confirmation_bar_id") or closed.iloc[-1]["timestamp"]))
        bar_ids = pd.to_numeric(closed["timestamp"], errors="coerce")
        if not (bar_ids == cross_bar_id).any():
            return None
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    root = getattr(account, "entry_filter_last", None)
    if not isinstance(root, dict):
        root = {}
        account.entry_filter_last = root
    pending = root.setdefault("pending_retest_entries", {})
    if not isinstance(pending, dict):
        return None
    existing = pending.get(symbol)
    if (isinstance(existing, dict)
            and existing.get("side") == str(side).upper()
            and int(existing.get("origin_cross_bar_id", -1)) == cross_bar_id):
        return existing
    ticket = {
        "state": "PENDING_RETEST",
        "side": str(side).upper(),
        "origin_cross_bar_id": cross_bar_id,
        "created_bar_id": int(float(closed.iloc[-1]["timestamp"])),
        "last_seen_bar_id": int(float(closed.iloc[-1]["timestamp"])),
        "window_bars": PENDING_RETEST_WINDOW_BARS,
        "created_at": __import__("time").time(),
    }
    pending[symbol] = ticket
    save = getattr(account, "save_state", None)
    if callable(save):
        try:
            save()
        except Exception:
            pending.pop(symbol, None)
            return None
    return ticket


def evaluate_pending_retest_entry(
    frame: Any, side: str, price: Any, ticket: Dict[str, Any],
) -> Tuple[bool, str, Dict[str, Any]]:
    """Validate pullback recovery or two-bar outer-rail acceleration in a pending window."""
    side = str(side or "").upper()
    if side not in {"LONG", "SHORT"} or not isinstance(ticket, dict):
        return False, "BLOCKED_PENDING_RETEST_STATE_INVALID", {"invalidate": True}
    closed = closed_entry_candles(frame)
    required = {
        "timestamp", "open", "high", "low", "close", "ma5", "ma15",
        "atr", "kc_middle", "kc_upper", "kc_lower",
    }
    if len(closed) < 3 or not required.issubset(closed.columns):
        return False, "BLOCKED_PENDING_RETEST_DATA_INVALID", {}
    try:
        bar_ids = pd.to_numeric(closed["timestamp"], errors="coerce")
        matches = bar_ids[bar_ids == int(ticket["origin_cross_bar_id"])].index
        if len(matches) != 1:
            return False, "BLOCKED_PENDING_RETEST_ORIGIN_MISSING", {"invalidate": True}
        origin_pos = int(closed.index.get_loc(matches[0]))
        bars_elapsed = len(closed) - 1 - origin_pos
        limit = min(PENDING_RETEST_WINDOW_BARS, int(ticket.get("window_bars", PENDING_RETEST_WINDOW_BARS)))
        if bars_elapsed < 1:
            return False, "WAIT_PENDING_RETEST_NEXT_CLOSED_BAR", {"bars_elapsed": bars_elapsed}
        if bars_elapsed > limit:
            return False, "EXPIRED_PENDING_RETEST_WINDOW", {"bars_elapsed": bars_elapsed, "invalidate": True}
        prev, current = closed.iloc[-2], closed.iloc[-1]
        close, opening = float(current["close"]), float(current["open"])
        high, low = float(current["high"]), float(current["low"])
        ma5, ma15 = float(current["ma5"]), float(current["ma15"])
        prev_ma5 = float(prev["ma5"])
        atr = float(current["atr"])
        middle, prev_middle = float(current["kc_middle"]), float(prev["kc_middle"])
        upper, prev_upper = float(current["kc_upper"]), float(prev["kc_upper"])
        lower, prev_lower = float(current["kc_lower"]), float(prev["kc_lower"])
        quote = float(price)
        vals = (close, opening, high, low, ma5, ma15, prev_ma5, atr,
                middle, prev_middle, upper, prev_upper, lower, prev_lower, quote)
        if not all(math.isfinite(v) and v > 0 for v in vals) or atr <= 0:
            raise ValueError("non-finite pending retest data")
        ma_side_ok = ma5 < ma15 if side == "SHORT" else ma5 > ma15
        mid_slope_ok = middle <= prev_middle if side == "SHORT" else middle >= prev_middle
        structure_ok = (
            close < middle and ma_side_ok and mid_slope_ok
            if side == "SHORT" else
            close > middle and ma_side_ok and mid_slope_ok
        )
        if not structure_ok:
            return False, "CANCEL_PENDING_RETEST_STRUCTURE_BROKEN", {
                "bars_elapsed": bars_elapsed, "invalidate": True,
            }

        from core.gates.htf_trend_lock import validate_htf_entry_trend
        htf_ok, htf_reason, htf_details = validate_htf_entry_trend(frame, side)
        htf_confluent = bool(
            htf_ok and all(
                isinstance(htf_details.get(tf), dict)
                and htf_details[tf].get("supports_entry") is True
                for tf in ("5m", "15m")
            )
        )
        if not htf_ok:
            return False, htf_reason, {
                "bars_elapsed": bars_elapsed,
                "htf": htf_details,
                "invalidate": not htf_ok,
            }

        room = min(
            (close - lower) / (middle - lower) if middle > lower else -1.0,
            (quote - lower) / (middle - lower) if middle > lower else -1.0,
        ) if side == "SHORT" else min(
            (upper - close) / (upper - middle) if upper > middle else -1.0,
            (upper - quote) / (upper - middle) if upper > middle else -1.0,
        )
        if side == "SHORT":
            candle_ok = close < opening and close < ma5 and ma5 < prev_ma5
            retest = high >= ma5 or abs(middle - high) <= 0.15 * atr
            delta_prev = float(prev["kc_lower"]) - float(closed.iloc[-3]["kc_lower"])
            delta_now = lower - float(prev["kc_lower"])
            accelerating = delta_prev < 0 and delta_now < delta_prev and abs(delta_now - delta_prev) >= 0.05 * atr
        else:
            candle_ok = close > opening and close > ma5 and ma5 > prev_ma5
            retest = low <= ma5 or abs(low - middle) <= 0.15 * atr
            delta_prev = float(prev["kc_upper"]) - float(closed.iloc[-3]["kc_upper"])
            delta_now = upper - float(prev["kc_upper"])
            accelerating = delta_prev > 0 and delta_now > delta_prev and abs(delta_now - delta_prev) >= 0.05 * atr

        details = {
            "bars_elapsed": bars_elapsed,
            "remaining_channel_room_ratio": room,
            "htf_confluent": htf_confluent,
            "retest_confirmed": bool(retest),
            "outer_rail_accelerating": bool(accelerating),
            "kc_outer_delta_prev": delta_prev,
            "kc_outer_delta_now": delta_now,
            "confirmation_bar_id": int(float(current["timestamp"])),
        }
        pullback_ready = room >= PENDING_RETEST_MIN_ROOM_RATIO and retest and candle_ok
        expansion_ready = (
            htf_confluent
            and room >= PENDING_RETEST_EXPANSION_ROOM_RATIO
            and accelerating and candle_ok
        )
        if pullback_ready or expansion_ready:
            details["entry_path"] = "PENDING_RETEST_PULLBACK" if pullback_ready else "PENDING_RETEST_RAIL_ACCELERATION"
            details["entry_reason"] = "PENDING_RETEST_CONFIRMED"
            return True, "PERMIT_PENDING_RETEST_ENTRY", details
        return False, "WAIT_PENDING_RETEST_CONFIRMATION", details
    except (KeyError, TypeError, ValueError, IndexError, OverflowError):
        return False, "BLOCKED_PENDING_RETEST_DATA_INVALID", {"invalidate": True}


def validate_ma5_ma15_cross_entry(
    frame: Any,
    side: str,
    price: Any = None,
    *,
    allow_ma3_cross: bool = False,
    symbol: Optional[str] = None,
) -> Tuple[bool, str, Dict[str, Any]]:
    """Validate fresh, symmetric MA crosses and veto late, extended entries."""
    side = str(side).upper()
    if side not in {"LONG", "SHORT"}:
        return False, "BLOCKED_INVALID_SIDE", {}
    if not isinstance(frame, pd.DataFrame) or frame.empty:
        return False, "BLOCKED_MA_CROSS_MARKET_DATA_INVALID", {}

    try:
        closed = closed_entry_candles(frame)
    except (AttributeError, KeyError, TypeError, ValueError):
        return False, "BLOCKED_MA_CROSS_MARKET_DATA_INVALID", {}
    if len(closed) < 3:
        return False, "BLOCKED_MA_CROSS_INSUFFICIENT_CLOSED_BARS", {}
    previous, current = closed.iloc[-2], closed.iloc[-1]
    try:
        ma5_prev = float(previous.get("ma5", previous.get("_wild_ma5")))
        ma15_prev = float(previous["ma15"])
        ma5_curr = float(current.get("ma5", current.get("_wild_ma5")))
        ma15_curr = float(current["ma15"])
        opening = float(current["open"])
        close = float(current["close"])
        values = (ma5_prev, ma15_prev, ma5_curr, ma15_curr, opening, close)
    except (KeyError, TypeError, ValueError, OverflowError):
        return False, "BLOCKED_MA_CROSS_MARKET_DATA_INVALID", {}
    if not all(math.isfinite(value) and value > 0 for value in values):
        return False, "BLOCKED_MA_CROSS_MARKET_DATA_INVALID", {}

    try:
        observed = frame.iloc[-1]
        quote = float(price if price is not None else observed["close"])
    except (KeyError, TypeError, ValueError, OverflowError, IndexError):
        return False, "BLOCKED_MA_CROSS_MARKET_DATA_INVALID", {}
    if not math.isfinite(quote) or quote <= 0:
        return False, "BLOCKED_MA_CROSS_MARKET_DATA_INVALID", {}

    from core.symbol_aliases import is_lobster_symbol
    if is_lobster_symbol(symbol or frame.attrs.get("symbol")):
        pairs = []
        try:
            pairs = [
                (
                    float(row.get("ma5", row.get("_wild_ma5"))),
                    float(row["ma15"]),
                )
                for _, row in closed.iterrows()
            ]
        except (KeyError, TypeError, ValueError, OverflowError):
            return False, "BLOCKED_MA_CROSS_MARKET_DATA_INVALID", {}
        cross_index = None
        for index in range(1, len(pairs)):
            before = pairs[index - 1][0] - pairs[index - 1][1]
            after = pairs[index][0] - pairs[index][1]
            if ((side == "LONG" and before <= 0 < after)
                    or (side == "SHORT" and before >= 0 > after)):
                cross_index = index
        age = len(pairs) - 1 - cross_index if cross_index is not None else None
        current_ma5, current_ma15 = pairs[-1]
        aligned = current_ma5 > current_ma15 if side == "LONG" else current_ma5 < current_ma15
        price_aligned = quote >= current_ma5 if side == "LONG" else quote <= current_ma5
        cross_details = {
            "side": side,
            "cross_age_bars": age,
            "current_ma5": current_ma5,
            "current_ma15": current_ma15,
            "quote": quote,
            "entry_trigger": "NON_CHOP_MA5_MA15_CROSS",
        }
        if cross_index is None or age not in range(4) or not aligned or not price_aligned:
            return False, "BLOCKED_MA5_MA15_CROSS_NOT_CONFIRMED", cross_details
        from core.gates.pipeline import ma5_ma15_cross_chop_problem
        chop_problem = ma5_ma15_cross_chop_problem(
            frame, quote, symbol=symbol or "", log_result=True, side=side,
        )
        if chop_problem:
            return False, chop_problem, cross_details
        return True, "PERMIT_NON_CHOP_MA5_MA15_CROSS", cross_details

    from core.gates.htf_trend_lock import validate_htf_entry_trend
    htf_allowed, htf_reason, htf_details = validate_htf_entry_trend(
        frame, side,
    )
    if not htf_allowed:
        return False, htf_reason, {"side": side, "htf": htf_details}
    htf_confluent = bool(
        isinstance(htf_details, dict)
        and all(
            isinstance(htf_details.get(tf), dict)
            and htf_details[tf].get("supports_entry") is True
            for tf in ("5m", "15m")
        )
    )
    frame_symbol = symbol or frame.attrs.get("symbol")
    required_room_ratio = minimum_kc_half_channel_room_ratio(
        frame_symbol, htf_confluent=htf_confluent,
    )

    direction = _kc_direction(current)
    explicit_direction = str(
        current.get("kc_trend") or current.get("channel_state") or ""
    ).strip()
    try:
        previous_middle = float(previous["kc_middle"])
        current_middle = float(current["kc_middle"])
        middle_direction = (
            "UP" if current_middle > previous_middle
            else "DOWN" if current_middle < previous_middle
            else "RANGE"
        )
        if explicit_direction:
            if direction != middle_direction:
                return False, "BLOCKED_KC_TREND_DATA_CONFLICT", {}
        else:
            direction = middle_direction
    except (KeyError, TypeError, ValueError, OverflowError):
        if not explicit_direction:
            direction = "RANGE"
    details = {
        "side": side,
        "previous_ma5": ma5_prev,
        "previous_ma15": ma15_prev,
        "current_ma5": ma5_curr,
        "current_ma15": ma15_curr,
        "kc_trend": direction,
        "open": opening,
        "close": close,
        "confirmation_bar_id": current.get("timestamp"),
        "quote": quote,
        "htf": htf_details,
        "htf_confluent": htf_confluent,
        "required_room_ratio": required_room_ratio,
    }

    # Enter on the first fully closed outer-rail reversal candle when price,
    # MA5 slope and the higher-timeframe filter already confirm the turn. Do
    # not additionally wait for the slower MA5/MA15 cross.
    from core.gates.swing_origin_entry_gate import outer_pivot_evidence
    turn_evidence = outer_pivot_evidence(frame, quote, side)
    if turn_evidence is not None:
        try:
            lower = float(current["kc_lower"])
            upper = float(current["kc_upper"])
            middle = float(current["kc_middle"])
            room = (
                (upper - quote) / (upper - middle)
                if side == "LONG" and upper > middle else
                (quote - lower) / (middle - lower)
                if side == "SHORT" and middle > lower else -1.0
            )
            if not all(math.isfinite(value) and value > 0 for value in
                       (lower, middle, upper, quote)) or not lower < quote < upper:
                return False, "BLOCKED_OUTER_TURN_QUOTE_OUTSIDE_KC", details
            details.update({
                "entry_trigger": "CONFIRMED_OUTER_TURN_BEFORE_MA_CROSS",
                "outer_turn_evidence": turn_evidence,
                "remaining_room_ratio": room,
            })
            if room >= required_room_ratio:
                return True, "PERMIT_CONFIRMED_OUTER_TURN_EARLY_ENTRY", details
            return False, "BLOCKED_OUTER_TURN_ROOM_INSUFFICIENT", details
        except (KeyError, TypeError, ValueError, OverflowError):
            return False, "BLOCKED_OUTER_TURN_DATA_INVALID", details

    if side == "LONG":
        cross_events = []
        try:
            ma_pairs = [
                (
                    float(row.get("ma5", row.get("_wild_ma5"))),
                    float(row["ma15"]),
                )
                for _, row in closed.iterrows()
            ]
        except (KeyError, TypeError, ValueError, OverflowError):
            return False, "BLOCKED_MA_CROSS_MARKET_DATA_INVALID", details
        if not all(
            math.isfinite(ma5) and ma5 > 0
            and math.isfinite(ma15) and ma15 > 0
            for ma5, ma15 in ma_pairs
        ):
            return False, "BLOCKED_MA_CROSS_MARKET_DATA_INVALID", details
        for index in range(1, len(ma_pairs)):
            prior_spread = ma_pairs[index - 1][0] - ma_pairs[index - 1][1]
            spread = ma_pairs[index][0] - ma_pairs[index][1]
            if prior_spread <= 0 < spread:
                cross_events.append((index, "LONG"))
            elif prior_spread >= 0 > spread:
                cross_events.append((index, "SHORT"))
        last_cross = cross_events[-1] if cross_events else None
        cross_age = (
            len(ma_pairs) - 1 - last_cross[0]
            if last_cross is not None else None
        )
        details["cross_age_bars"] = cross_age
        cross = (
            last_cross is not None
            and last_cross[1] == "LONG"
            and cross_age in range(MAX_CROSS_AGE_BARS + 1)
        )
        if not cross:
            return False, (
                "BLOCKED_MA5_MA15_CROSS_TOO_OLD"
                if last_cross is not None and last_cross[1] == "LONG"
                else "BLOCKED_MA5_MA15_GOLDEN_CROSS_REQUIRED"
            ), details
        try:
            kc_upper = float(observed["kc_upper"])
            current_ma15 = float(
                observed.get("ma15", observed.get("_wild_ma15"))
            )
            reference_atr = float(current["atr"])
            observed_close = float(observed["close"])
            observed_is_closed = observed.get("is_closed", False)
            if not (
                observed_is_closed is True
                or (
                    type(observed_is_closed).__name__ == "bool_"
                    and bool(observed_is_closed)
                )
            ):
                current_ma15 += (quote - observed_close) / 15.0
            if not all(math.isfinite(value) and value > 0 for value in (
                kc_upper, current_ma15, reference_atr,
            )):
                raise ValueError("invalid anti-FOMO indicator")
        except (KeyError, TypeError, ValueError, OverflowError):
            return False, "BLOCKED_ANTI_FOMO_MARKET_DATA_INVALID", details
        long_bias_atr = abs(quote - current_ma15) / reference_atr
        details.update({
            "kc_upper": kc_upper,
            "current_ma15": current_ma15,
            "reference_atr": reference_atr,
            "ma15_bias_atr": long_bias_atr,
        })
        if quote > kc_upper:
            return False, "BLOCKED_LONG_ABOVE_KC_UPPER", details
        if long_bias_atr > 0.5:
            return False, "BLOCKED_LONG_MA15_BIAS", details
        turn_ok, turn_reason, turn_details = _turning_point_confirmation(
            closed, side, last_cross[0], quote, required_room_ratio,
        )
        details.update(turn_details)
        valid = (
            cross and (direction == "UP" or current_middle >= previous_middle)
            and close > opening and ma5_curr > ma15_curr
            and ma5_curr > ma5_prev and turn_ok
        )
        failure_reason = turn_reason if not turn_ok else "BLOCKED_MA5_MA15_GOLDEN_CROSS_REQUIRED"
    else:
        try:
            kc_lower = float(observed["kc_lower"])
            current_ma15 = float(
                observed.get("ma15", observed.get("_wild_ma15"))
            )
            reference_atr = float(current["atr"])
            observed_close = float(observed["close"])
            observed_is_closed = observed.get("is_closed", False)
            if not (
                observed_is_closed is True
                or (
                    type(observed_is_closed).__name__ == "bool_"
                    and bool(observed_is_closed)
                )
            ):
                current_ma15 += (quote - observed_close) / 15.0
            if not all(math.isfinite(value) and value > 0 for value in (
                kc_lower, current_ma15, reference_atr,
            )):
                raise ValueError("invalid anti-FOMO indicator")
        except (KeyError, TypeError, ValueError, OverflowError):
            return False, "BLOCKED_ANTI_FOMO_MARKET_DATA_INVALID", details
        short_bias_atr = abs(quote - current_ma15) / reference_atr
        details.update({
            "kc_lower": kc_lower,
            "current_ma15": current_ma15,
            "reference_atr": reference_atr,
            "ma15_bias_atr": short_bias_atr,
        })
        if quote < kc_lower:
            return False, "BLOCKED_SHORT_BELOW_KC_LOWER", details
        if short_bias_atr > 0.5:
            return False, "BLOCKED_SHORT_MA15_BIAS", details
        cross_events = []
        try:
            ma_pairs = [
                (
                    float(row.get("ma5", row.get("_wild_ma5"))),
                    float(row["ma15"]),
                )
                for _, row in closed.iterrows()
            ]
        except (KeyError, TypeError, ValueError, OverflowError):
            return False, "BLOCKED_MA_CROSS_MARKET_DATA_INVALID", details
        if not all(
            math.isfinite(ma5) and ma5 > 0
            and math.isfinite(ma15) and ma15 > 0
            for ma5, ma15 in ma_pairs
        ):
            return False, "BLOCKED_MA_CROSS_MARKET_DATA_INVALID", details
        for index in range(1, len(ma_pairs)):
            prior_spread = ma_pairs[index - 1][0] - ma_pairs[index - 1][1]
            spread = ma_pairs[index][0] - ma_pairs[index][1]
            if prior_spread <= 0 < spread:
                cross_events.append((index, "LONG"))
            elif prior_spread >= 0 > spread:
                cross_events.append((index, "SHORT"))
        last_cross = cross_events[-1] if cross_events else None
        cross_age = (
            len(ma_pairs) - 1 - last_cross[0]
            if last_cross is not None else None
        )
        details["cross_age_bars"] = cross_age
        cross = (
            last_cross is not None
            and last_cross[1] == "SHORT"
            and cross_age in range(MAX_CROSS_AGE_BARS + 1)
        )
        if not cross:
            return False, (
                "BLOCKED_MA5_MA15_CROSS_TOO_OLD"
                if last_cross is not None and last_cross[1] == "SHORT"
                else "BLOCKED_MA5_MA15_DEATH_CROSS_REQUIRED"
            ), details
        turn_ok, turn_reason, turn_details = _turning_point_confirmation(
            closed, side, last_cross[0], quote, required_room_ratio,
        )
        details.update(turn_details)
        valid = (
            cross and ma5_curr < ma15_curr and ma5_curr < ma5_prev
            and (direction == "DOWN" or current_middle <= previous_middle) and close < opening
            and turn_ok
        )
        failure_reason = turn_reason if not turn_ok else "BLOCKED_MA5_MA15_DEATH_CROSS_REQUIRED"
    if not valid:
        return False, failure_reason, details

    try:
        from core.gates.macro_candle_structure_gate import MacroCandleStructureGate

        row = current
        previous_middle = float(previous["kc_middle"])
        current_middle = float(current["kc_middle"])
        indicators = {
            "kc_upper": float(row["kc_upper"]),
            "kc_lower": float(row["kc_lower"]),
            "kc_middle": current_middle,
            "ma15": ma15_curr,
            "atr": float(row["atr"]),
            "ma5_current": ma5_curr,
            "ma5_previous": ma5_prev,
            "kc_middle_current": current_middle,
            "kc_middle_previous": previous_middle,
        }
        macro_allowed, macro_reason = MacroCandleStructureGate(
            max_bias_atr=1.2,
        ).can_open(
            side,
            {
                name: float(row[name])
                for name in ("open", "high", "low", "close")
            },
            indicators,
            symbol="LOBSTER/USDT",
            entry_pattern="CROSSOVER",
            structure_confirmation="MA5_MA15_1M_CROSS",
            structure_confirmed=True,
        )
        kc_upper = indicators["kc_upper"]
        kc_lower = indicators["kc_lower"]
        atr = indicators["atr"]
        close_price = float(row["close"])
        body = abs(close_price - float(row["open"]))
        upper_wick = float(row["high"]) - max(float(row["open"]), close_price)
        lower_wick = min(float(row["open"]), close_price) - float(row["low"])
        channel_width = kc_upper - kc_lower
        if (
            not macro_allowed
            or channel_width <= 0
            or atr <= 0
        ):
            return False, macro_reason, details
        kc_position = (close_price - kc_lower) / channel_width
        bias_atr = abs(close_price - ma15_curr) / atr
        if side == "LONG" and kc_position > 0.98:
            return False, "VETO_MACRO_KC_POSITION_LONG", details
        if side == "SHORT" and kc_position < 0.02:
            return False, "VETO_MACRO_KC_POSITION_SHORT", details
        if bias_atr > 2.0:
            return False, "VETO_MACRO_MA15_BIAS", details
        if side == "LONG" and upper_wick > body * 2.5 and upper_wick > 0.7 * atr and close_price < float(row["high"]):
            return False, "VETO_MACRO_LONG_UPPER_WICK_EXHAUSTION", details
        if side == "SHORT" and lower_wick > body * 2.5 and lower_wick > 0.7 * atr and close_price > float(row["low"]):
            return False, "VETO_MACRO_SHORT_LOWER_WICK_EXHAUSTION", details
    except (KeyError, TypeError, ValueError, OverflowError):
        return False, "BLOCKED_MACRO_STRUCTURE_DATA_INVALID", details

    if side == "LONG":
        if quote > kc_upper:
            return False, "BLOCKED_LONG_ABOVE_KC_UPPER", details
        if long_bias_atr > 0.5:
            return False, "BLOCKED_LONG_MA15_BIAS", details
        if ma5_curr <= ma5_prev:
            return False, "BLOCKED_LONG_MA5_NOT_RISING", details

    return (
        True,
        "PERMIT_MA5_MA15_GOLDEN_CROSS"
        if side == "LONG" else "PERMIT_MA5_MA15_DEATH_CROSS",
        details,
    )
