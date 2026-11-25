"""Shared closed-candle rules for paper-trading entries and exits."""

from __future__ import annotations

import math
from typing import Any, Optional

import pandas as pd
import numpy as np


def _closed_frame(frame: Any) -> pd.DataFrame:
    from core.services.candle_data import closed_entry_candles

    if not isinstance(frame, pd.DataFrame) or frame.empty:
        return pd.DataFrame()
    closed = closed_entry_candles(frame).copy()
    if closed.empty or "close" not in closed:
        return pd.DataFrame()
    for name, window in (("ma3", 3), ("ma5", 5), ("ma15", 15)):
        if name not in closed:
            closed[name] = pd.to_numeric(closed["close"], errors="coerce").rolling(
                window, min_periods=window,
            ).mean()
        else:
            closed[name] = pd.to_numeric(closed[name], errors="coerce")
    return closed


def paper_entry_problem(frame: Any, side: Any) -> Optional[str]:
    """Require aligned KC/MA15/MA5 direction and a confirmed support/resistance retest."""
    side = str(getattr(side, "value", side) or "").upper()
    if side not in {"LONG", "SHORT"}:
        return "PAPER_TREND_ENTRY_INVALID_SIDE"
    closed = _closed_frame(frame)
    required = {
        "open", "high", "low", "close", "ma5", "ma15",
        "kc_middle", "kc_upper", "kc_lower", "atr",
    }
    if len(closed) < 3 or not required.issubset(closed.columns):
        return "PAPER_TREND_ENTRY_DATA_INSUFFICIENT"
    try:
        rows = closed.tail(3)
        vals = rows[list(required)].apply(pd.to_numeric, errors="coerce")
        if vals.isna().any().any():
            return "PAPER_TREND_ENTRY_DATA_INVALID"
        a, b, c = [row for _, row in vals.iterrows()]
        values = [float(v) for v in vals.to_numpy().ravel()]
        if not all(math.isfinite(v) and v > 0 for v in values):
            return "PAPER_TREND_ENTRY_DATA_INVALID"
        prev2, prev, curr = a, b, c
        for bar in (prev2, prev, curr):
            if (
                float(bar.high) < max(float(bar.open), float(bar.close), float(bar.low))
                or float(bar.low) > min(float(bar.open), float(bar.close), float(bar.high))
                or float(bar.high) <= float(bar.low)
            ):
                return "PAPER_TREND_ENTRY_OHLC_INVALID"
        if 1.5 * float(curr.atr) >= float(curr.close):
            return "PAPER_TREND_ENTRY_ATR_STOP_INVALID"
        kc_delta = curr.kc_middle - prev.kc_middle
        prior_kc_delta = prev.kc_middle - prev2.kc_middle
        atr = float(curr.atr)
        channel_width = float(curr.kc_upper) - float(curr.kc_lower)
        if channel_width <= 0:
            return "PAPER_TREND_ENTRY_CHANNEL_INVALID"
        # Require an established midline direction. A flat or one-bar twitch
        # is not enough to open a new trend position.
        slope_floor = 0.02 * atr
        body = abs(curr.close - curr.open)
        if body <= 0:
            return "PAPER_TREND_ENTRY_DOJI"
        # MA5 slope is the highest-priority directional veto. Keep this as
        # its own check so a future relaxation of MA ordering cannot bypass it.
        ma15_delta = curr.ma15 - prev.ma15
        if side == "LONG" and not (curr.ma5 > prev.ma5):
            return "PAPER_TREND_LONG_MA5_SLOPE_NOT_UP"
        if side == "SHORT" and not (curr.ma5 < prev.ma5):
            return "PAPER_TREND_SHORT_MA5_SLOPE_NOT_DOWN"
        if side == "LONG":
            if not (curr.close > curr.kc_middle and curr.close > curr.ma5):
                return "PAPER_TREND_LONG_CLOSE_BELOW_DEFENSE_LINES"
            if not (
                prior_kc_delta > 0 and kc_delta >= slope_floor
                and ma15_delta > 0
            ):
                return "PAPER_TREND_LONG_KC_DIRECTION_NOT_CONFIRMED"
            if curr.close - curr.kc_middle > atr:
                return "PAPER_TREND_LONG_TOO_FAR_ABOVE_MIDLINE"
            if (curr.kc_upper - curr.close) / channel_width < 0.20:
                return "PAPER_TREND_LONG_TOO_CLOSE_TO_UPPER_BAND"
            pullback_tolerance = 0.35 * atr
            valid_pullback = min(
                abs(float(curr.low) - float(curr.kc_middle)),
                abs(float(curr.low) - float(curr.ma15)),
            ) <= pullback_tolerance
            if not valid_pullback:
                return "PAPER_TREND_LONG_NO_VALID_MA15_OR_MIDLINE_RETEST"
            upper_wick = curr.high - max(curr.open, curr.close)
            if curr.close <= curr.open:
                return "PAPER_TREND_LONG_CANDLE_NOT_BULLISH"
            if upper_wick > 1.5 * body:
                return "PAPER_TREND_LONG_UPPER_WICK_TOO_LONG"
        else:
            if not (curr.close < curr.kc_middle and curr.close < curr.ma5):
                return "PAPER_TREND_SHORT_CLOSE_ABOVE_DEFENSE_LINES"
            if not (
                prior_kc_delta < 0 and kc_delta <= -slope_floor
                and ma15_delta < 0
            ):
                return "PAPER_TREND_SHORT_KC_DIRECTION_NOT_CONFIRMED"
            if curr.kc_middle - curr.close > atr:
                return "PAPER_TREND_SHORT_TOO_FAR_BELOW_MIDLINE"
            if (curr.close - curr.kc_lower) / channel_width < 0.20:
                return "PAPER_TREND_SHORT_TOO_CLOSE_TO_LOWER_BAND"
            pullback_tolerance = 0.35 * atr
            valid_pullback = min(
                abs(float(curr.high) - float(curr.kc_middle)),
                abs(float(curr.high) - float(curr.ma15)),
            ) <= pullback_tolerance
            if not valid_pullback:
                return "PAPER_TREND_SHORT_NO_VALID_MA15_OR_MIDLINE_RETEST"
            lower_wick = min(curr.open, curr.close) - curr.low
            if curr.close >= curr.open:
                return "PAPER_TREND_SHORT_CANDLE_NOT_BEARISH"
            if lower_wick > 1.5 * body:
                return "PAPER_TREND_SHORT_LOWER_WICK_TOO_LONG"
        return None
    except (AttributeError, TypeError, ValueError, KeyError, IndexError, OverflowError):
        return "PAPER_TREND_ENTRY_DATA_INVALID"


def paper_exit_reason(position: dict, frame: Any, quote: Any) -> Optional[str]:
    """Return an authorized exit using completed candle closes only."""
    side = str((position or {}).get("side") or "").upper()
    if side not in {"LONG", "SHORT"}:
        return None
    try:
        live_quote = float(quote)
        entry = float(position.get("entry_price") or 0.0)
        extra = position.get("extra") if isinstance(position.get("extra"), dict) else {}
        entry_atr = float(
            position.get("entry_atr")
            or position.get("signal_atr")
            or extra.get("entry_atr")
            or 0.0
        )
        if not all(math.isfinite(v) and v > 0 for v in (live_quote, entry)):
            return None
        closed = _closed_frame(frame)
        if closed.empty or "close" not in closed:
            return None
        decision_close = float(closed.iloc[-1].close)
        if not math.isfinite(decision_close) or decision_close <= 0:
            return None
        frozen_stop = float(
            position.get("initial_sl") or extra.get("initial_sl") or 0.0
        )
        if frozen_stop <= 0 and math.isfinite(entry_atr) and entry_atr > 0:
            frozen_stop = (
                entry - 1.5 * entry_atr
                if side == "LONG" else entry + 1.5 * entry_atr
            )
        if (
            frozen_stop > 0
            and (side == "LONG" and decision_close <= frozen_stop
                 or side == "SHORT" and decision_close >= frozen_stop)
        ):
            return "EXIT_BY_FROZEN_1_5_ATR_HARD_STOP"

        staged_lock_reason = paper_staged_profit_lock(position, frame)
        if staged_lock_reason:
            return staged_lock_reason

        if not math.isfinite(entry_atr) or entry_atr <= 0:
            return None

        required = {"open", "close", "high", "low", "ma5", "ma15", "kc_middle", "atr"}
        if len(closed) < 3 or not required.issubset(closed.columns):
            return None

        opened_at = float(
            position.get("open_timestamp_ms")
            or position.get("open_timestamp")
            or position.get("timestamp")
            or 0.0
        )
        if opened_at > 0 and "timestamp" in closed:
            opened_at_ms = opened_at * 1000.0 if opened_at < 1e11 else opened_at
            timeframe_ms = float(getattr(frame, "attrs", {}).get("timeframe_ms", 60_000) or 60_000)
            entry_bar_floor = math.floor(opened_at_ms / timeframe_ms) * timeframe_ms
            post_entry = closed[pd.to_numeric(closed["timestamp"], errors="coerce") > entry_bar_floor]
        else:
            post_entry = closed
        if len(post_entry) < 4:
            return None
        bars = post_entry.tail(4)
        required_values = bars[
            ["open", "high", "low", "close", "ma5", "ma15", "kc_middle", "atr"]
        ].apply(pd.to_numeric, errors="coerce")
        if required_values.isna().any().any():
            return None
        numeric_values = required_values.to_numpy(dtype=float)
        if not np.isfinite(numeric_values).all() or (numeric_values <= 0).any():
            return None
        for _, candle in bars.iterrows():
            if (
                float(candle.high) < max(float(candle.open), float(candle.close), float(candle.low))
                or float(candle.low) > min(float(candle.open), float(candle.close), float(candle.high))
                or float(candle.high) <= float(candle.low)
            ):
                return None
        current = bars.iloc[-1]
        prior = bars.iloc[-2]
        middle_deltas = bars.kc_middle.diff().iloc[1:].astype(float).tolist()
        ma15_deltas = bars.ma15.diff().iloc[1:].astype(float).tolist()
        slope_floor = 0.02 * float(current.atr)
        # Capture the established trend from the two closed intervals before
        # the latest candle, so the first flat/turning candle does not erase
        # the lock before the two-close reversal rule can be evaluated.
        uptrend_context = (
            all(delta > slope_floor for delta in middle_deltas[-3:-1])
            and all(delta > 0 for delta in ma15_deltas[-3:-1])
        )
        downtrend_context = (
            all(delta < -slope_floor for delta in middle_deltas[-3:-1])
            and all(delta < 0 for delta in ma15_deltas[-3:-1])
        )
        last_two = bars.tail(2)
        if side == "LONG":
            if uptrend_context:
                kc_turning_or_flat = float(current.kc_middle) - float(prior.kc_middle) <= slope_floor
                if kc_turning_or_flat and bool((last_two.close < last_two.kc_middle).all()):
                    return "EXIT_BY_DUAL_TREND_REVERSAL"
            elif bool(
                (last_two.close < last_two.ma5).all()
                and (last_two.close < last_two.ma15).all()
                and float(current.ma5) < float(prior.ma5)
            ):
                return "EXIT_BY_NEUTRAL_TREND_REVERSAL"
        else:
            if downtrend_context:
                kc_turning_or_flat = float(current.kc_middle) - float(prior.kc_middle) >= -slope_floor
                if kc_turning_or_flat and bool((last_two.close > last_two.kc_middle).all()):
                    return "EXIT_BY_DUAL_TREND_REVERSAL"
            elif bool(
                (last_two.close > last_two.ma5).all()
                and (last_two.close > last_two.ma15).all()
                and float(current.ma5) > float(prior.ma5)
            ):
                return "EXIT_BY_NEUTRAL_TREND_REVERSAL"
    except (TypeError, ValueError, KeyError, IndexError, OverflowError):
        return None
    return None


def paper_staged_profit_lock(position: dict, frame: Any) -> Optional[str]:
    """Evaluate the existing independent gross-profit floor at the latest closed price."""
    try:
        if not isinstance(position, dict):
            return None
        closed = _closed_frame(frame)
        if closed.empty or "close" not in closed:
            return None
        close_price = float(closed.iloc[-1].close)
        if not math.isfinite(close_price) or close_price <= 0:
            return None
        extra = position.get("extra") if isinstance(position.get("extra"), dict) else {}
        payload = dict(extra)
        payload.update({key: value for key, value in position.items() if key != "extra"})
        from core.services.exits.staged_profit_lock import evaluate_staged_profit_lock

        hit, reason, _meta = evaluate_staged_profit_lock(
            payload, close_price, side=str(payload.get("side") or "").upper(),
        )
        if not hit:
            # Persist the peak/floor watermark so the independent lock survives
            # the next evaluation and service restart in either paper ledger.
            state_keys = (
                "account_balance", "equity_at_entry", "peak_gross_pnl",
                "current_gross_pnl", "locked_gross_pnl", "profit_lock_step",
                "peak_trailing_state", "gross_profit_lock_state",
                "profit_lock_display_label",
            )
            for key in state_keys:
                if key in payload:
                    if key in position:
                        position[key] = payload[key]
                    if isinstance(extra, dict):
                        extra[key] = payload[key]
        return str(reason or "EXIT_BY_GROSS_STAGED_PROFIT_LOCK") if hit else None
    except (TypeError, ValueError, KeyError, OverflowError):
        return None
