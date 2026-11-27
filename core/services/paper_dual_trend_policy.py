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


def paper_entry_problem(frame: Any, side: Any, quote: Optional[float] = None) -> Optional[str]:
    """Authorize a closed-bar KC extreme pivot, a confirmed midline turn, or a live breakout."""
    side = str(getattr(side, "value", side) or "").upper()
    if side not in {"LONG", "SHORT"}:
        return "PAPER_TREND_ENTRY_INVALID_SIDE"
    from core.gates.htf_trend_lock import validate_htf_entry_trend
    htf_ok, htf_reason, _ = validate_htf_entry_trend(frame, side)
    if not htf_ok:
        return htf_reason
    signal = paper_swing_signal(frame)
    if signal.get("target_side") == side and signal.get("market_regime") != "RANGING":
        return None
    if signal.get("reason") in {
        "PAPER_SWING_TIMEFRAME_INVALID",
        "PAPER_SWING_DATA_INSUFFICIENT",
        "PAPER_SWING_DATA_INVALID",
    }:
        return str(signal.get("reason"))

    # Allow confirmed KC midline + MA15 turn entries even without a 4-bar outer-band touch,
    # provided the market is not in tangled/narrow consolidation.
    closed = _closed_frame(frame)
    if len(closed) >= 4:
        curr = closed.iloc[-1]
        prev = closed.iloc[-2]
        try:
            c_close = float(curr["close"])
            c_open = float(curr["open"])
            c_kc = float(curr["kc_middle"])
            p_kc = float(prev["kc_middle"])
            c_ma5 = float(curr["ma5"])
            p_ma5 = float(prev["ma5"])
            c_ma15 = float(curr["ma15"])
            c_upper = float(curr["kc_upper"])
            c_lower = float(curr["kc_lower"])
            is_not_dead_chop = not bool(signal.get("tangled_flat") or signal.get("narrow_flat"))
            if is_not_dead_chop and all(
                math.isfinite(v) and v > 0
                for v in (c_close, c_open, c_kc, p_kc, c_ma5, p_ma5, c_ma15, c_upper, c_lower)
            ):
                if side == "SHORT":
                    if (
                        c_kc < p_kc
                        and c_close < c_kc
                        and c_close < c_ma15
                        and c_close < c_open
                        and c_ma5 < c_ma15
                        and c_ma5 < p_ma5
                        and c_close < c_ma5
                        and c_close > c_lower
                    ):
                        return None
                else:
                    if (
                        c_kc > p_kc
                        and c_close > c_kc
                        and c_close > c_ma15
                        and c_close > c_open
                        and c_ma5 > c_ma15
                        and c_ma5 > p_ma5
                        and c_close > c_ma5
                        and c_close < c_upper
                    ):
                        return None
        except (KeyError, TypeError, ValueError, OverflowError):
            pass

    # Timely live-bar entry: when the forming 1m candle clearly breaks out with
    # momentum across KC middle & MA15 in a non-chop market, authorize immediately
    # instead of waiting up to 60 seconds for the candle to close.
    if (
        quote is not None
        and math.isfinite(float(quote))
        and float(quote) > 0
        and isinstance(frame, pd.DataFrame)
        and len(frame) >= 2
        and not bool(signal.get("tangled_flat") or signal.get("narrow_flat"))
    ):
        try:
            live = frame.iloc[-1]
            prev = closed.iloc[-1] if not closed.empty else frame.iloc[-2]
            if not bool(live.get("is_closed", True)):
                q = float(quote)
                l_open = float(live["open"])
                l_kc = float(live.get("kc_middle") or prev["kc_middle"])
                l_upper = float(live.get("kc_upper") or prev["kc_upper"])
                l_lower = float(live.get("kc_lower") or prev["kc_lower"])
                l_atr = float(prev.get("atr") or live.get("atr") or 0.0)
                p_ma5 = float(prev["ma5"])
                p_ma15 = float(prev["ma15"])
                l_ma15 = float(live.get("ma15") or p_ma15)
                closing_4 = [float(v) for v in closed["close"].tail(4)] if len(closed) >= 4 else []
                l_ma5 = (sum(closing_4) + q) / 5.0 if len(closing_4) == 4 else float(live.get("ma5") or p_ma5)
                if all(math.isfinite(v) and v > 0 for v in (q, l_open, l_kc, l_upper, l_lower, p_ma5, l_ma5, l_ma15)):
                    from core.gates.htf_trend_lock import has_htf_trend_data, validate_htf_entry_trend

                    htf_ok = True
                    if has_htf_trend_data(frame):
                        htf_ok, _, _ = validate_htf_entry_trend(frame, side)
                    body_ok = (l_atr <= 0) or (abs(q - l_open) >= 0.20 * l_atr)
                    if htf_ok and body_ok:
                        if side == "LONG" and q > l_open and q > l_kc and q > l_ma15 and l_ma5 > p_ma5 and q < l_upper:
                            return None
                        if side == "SHORT" and q < l_open and q < l_kc and q < l_ma15 and l_ma5 < p_ma5 and q > l_lower:
                            return None
        except (KeyError, TypeError, ValueError, OverflowError):
            pass

    if signal.get("market_regime") == "RANGING":
        return str(signal.get("reason") or "PAPER_SWING_RANGING_LOCK")
    if signal.get("target_side") != side:
        return str(signal.get("reason") or "PAPER_SWING_PIVOT_NOT_CONFIRMED")
    return None


def paper_swing_signal(frame: Any) -> dict:
    """Pure-math swing classifier; only completed candles can authorize a pivot."""
    try:
        timeframe_ms = float(getattr(frame, "attrs", {}).get("timeframe_ms", 60_000) or 0.0)
    except (TypeError, ValueError, OverflowError):
        timeframe_ms = 0.0
    if not math.isfinite(timeframe_ms) or timeframe_ms != 60_000:
        return {"market_regime": "RANGING", "pattern": "RANGING_NO_TRADE",
                "target_side": None, "reason": "PAPER_SWING_TIMEFRAME_INVALID"}
    closed = _closed_frame(frame)
    required = {
        "timestamp", "open", "high", "low", "close", "ma3", "ma5", "ma15",
        "kc_middle", "kc_upper", "kc_lower", "atr",
    }
    if len(closed) < 12 or not required.issubset(closed.columns):
        return {"market_regime": "RANGING", "pattern": "RANGING_NO_TRADE",
                "target_side": None, "reason": "PAPER_SWING_DATA_INSUFFICIENT"}
    try:
        bars = closed.tail(12).copy()
        vals = bars[list(required)].apply(pd.to_numeric, errors="coerce")
        if vals.isna().any().any():
            raise ValueError("missing values")
        arr = vals.to_numpy(dtype=float)
        if not np.isfinite(arr).all() or (arr <= 0).any():
            raise ValueError("invalid values")
        timestamps = vals["timestamp"].to_numpy(dtype=float)
        if not np.all(np.diff(timestamps) == 60_000.0):
            raise ValueError("non-contiguous one-minute bars")
        bars.loc[:, list(required)] = vals
        for _, bar in bars.iterrows():
            if (bar.high < bar.low or bar.low > min(bar.open, bar.close)
                    or bar.high < max(bar.open, bar.close)):
                raise ValueError("invalid OHLC")

        current = bars.iloc[-1]
        prior = bars.iloc[-2]
        atr = float(current.atr)
        channel_width = float(current.kc_upper - current.kc_lower)
        if channel_width <= 0:
            raise ValueError("invalid channel")

        ma15_base = float(bars.iloc[-4].ma15)
        kc_base = float(bars.iloc[-4].kc_middle)
        ma15_slope = abs(float(current.ma15) - ma15_base) / ma15_base
        kc_slope = abs(float(current.kc_middle) - kc_base) / kc_base
        kc_width_ratio = channel_width / atr
        cross_count = 0
        for fast, slow in (("ma3", "ma5"), ("ma3", "ma15"), ("ma5", "ma15")):
            spread = bars[fast] - bars[slow]
            cross_count += int(((spread * spread.shift(1)) < 0).sum())
        ma_spread = float(bars.iloc[-1][["ma3", "ma5", "ma15"]].max()
                          - bars.iloc[-1][["ma3", "ma5", "ma15"]].min())
        tangled_flat = (
            ma15_slope < 0.0005 and kc_slope < 0.0005
            and ma_spread <= 0.25 * atr and cross_count >= 2
        )
        narrow_flat = kc_width_ratio < 2.2 and ma15_slope < 0.0005
        recent = closed.tail(12)
        touches_band = bool(
            ((pd.to_numeric(recent["high"], errors="coerce") >= pd.to_numeric(recent["kc_upper"], errors="coerce"))
             | (pd.to_numeric(recent["low"], errors="coerce") <= pd.to_numeric(recent["kc_lower"], errors="coerce"))).any()
        )
        no_recent_extreme = not touches_band
        is_ranging = tangled_flat or narrow_flat or no_recent_extreme
        base = {
            "market_regime": "RANGING" if is_ranging else "SWING_TREND",
            "pattern": "RANGING_NO_TRADE" if is_ranging else "IN_SWING_HOLD",
            "target_side": None,
            "tangled_flat": tangled_flat,
            "narrow_flat": narrow_flat,
            "kc_width_atr": kc_width_ratio,
            "ma15_slope_pct": ma15_slope,
            "ma_cross_count": cross_count,
            "recent_band_touch": touches_band,
            "reason": "PAPER_SWING_RANGING_LOCK" if is_ranging else "PAPER_SWING_NO_CONFIRMED_PIVOT",
        }
        if len(closed) < 4:
            return {**base, "market_regime": "RANGING", "pattern": "RANGING_NO_TRADE",
                    "reason": "PAPER_SWING_PIVOT_HISTORY_INSUFFICIENT"}

        # Keep a verified extreme alive for up to four closed bars. The MA
        # crossover and the MA5 bend can lag the first reversal candle by one
        # or two minutes; requiring every event on the immediately next bar
        # made the pivot slide out of the old three-row window.
        peak_signal = None
        valley_signal = None
        for pivot_idx in range(len(bars) - 2, max(0, len(bars) - 5) - 1, -1):
            pivot = bars.iloc[pivot_idx]
            left = bars.iloc[pivot_idx - 1]
            post_pivot = bars.iloc[pivot_idx + 1:]
            if post_pivot.empty:
                continue
            post_diff = post_pivot.ma3 - post_pivot.ma5
            prior_diff = float(pivot.ma3 - pivot.ma5)
            crossed_down = prior_diff >= 0 and any(
                float(post_diff.iloc[j - 1]) >= 0 and float(post_diff.iloc[j]) < 0
                for j in range(1, len(post_diff))
            )
            crossed_up = prior_diff <= 0 and any(
                float(post_diff.iloc[j - 1]) <= 0 and float(post_diff.iloc[j]) > 0
                for j in range(1, len(post_diff))
            )
            bearish_seen = bool((post_pivot.close < post_pivot.open).any())
            bullish_seen = bool((post_pivot.close > post_pivot.open).any())
            peak = bool(
                float(pivot.high) >= float(pivot.kc_upper)
                and float(pivot.high) > float(left.high)
                and bool((post_pivot.high < float(pivot.high)).all())
                and bearish_seen and crossed_down
                and float(current.ma3) < float(current.ma5)
                and float(current.ma5) < float(prior.ma5)
            )
            valley = bool(
                float(pivot.low) <= float(pivot.kc_lower)
                and float(pivot.low) < float(left.low)
                and bool((post_pivot.low > float(pivot.low)).all())
                and bullish_seen and crossed_up
                and float(current.ma3) > float(current.ma5)
                and float(current.ma5) > float(prior.ma5)
            )
            if peak:
                peak_signal = pivot
                break
            if valley:
                valley_signal = pivot
                break
        if peak_signal is not None and valley_signal is not None:
            return {**base, "market_regime": "RANGING", "pattern": "RANGING_NO_TRADE",
                    "reason": "PAPER_SWING_CONFLICTING_PIVOTS"}
        if peak_signal is not None:
            return {**base, "pattern": "PEAK_TURN_DOWN", "target_side": "SHORT",
                    "reason": "PAPER_SWING_PEAK_REVERSED_CONFIRMED",
                    "pivot_timestamp": peak_signal.get("timestamp"),
                    "confirm_timestamp": current.get("timestamp")}
        if valley_signal is not None:
            return {**base, "pattern": "VALLEY_TURN_UP", "target_side": "LONG",
                    "reason": "PAPER_SWING_VALLEY_REVERSED_CONFIRMED",
                    "pivot_timestamp": valley_signal.get("timestamp"),
                    "confirm_timestamp": current.get("timestamp")}
        return base
    except (AttributeError, TypeError, ValueError, KeyError, IndexError, OverflowError):
        return {"market_regime": "RANGING", "pattern": "RANGING_NO_TRADE",
                "target_side": None, "reason": "PAPER_SWING_DATA_INVALID"}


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
        from core.services.exits.hard_stop_service import POSITION_HARD_STOPS_ENABLED
        if POSITION_HARD_STOPS_ENABLED:
            frozen_stop = float(
                position.get("initial_sl") or extra.get("initial_sl") or 0.0
            )
            if frozen_stop <= 0 and math.isfinite(entry_atr) and entry_atr > 0:
                hard_stop_dist = max(3.0 * entry_atr, entry * 0.015)
                hard_stop_dist = min(hard_stop_dist, entry * 0.02)
                frozen_stop = (
                    entry - hard_stop_dist
                    if side == "LONG" else entry + hard_stop_dist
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

        from core.gates.htf_trend_lock import has_htf_trend_data, htf_cycle_ended_evidence
        if has_htf_trend_data(frame) and htf_cycle_ended_evidence(frame, side) is not None:
            return "EXIT_BY_HTF_CYCLE_END"

        signal = paper_swing_signal(frame)
        reverse_side = "SHORT" if side == "LONG" else "LONG"
        if signal.get("target_side") != reverse_side:
            return None
        opened_at = float(
            position.get("open_timestamp_ms")
            or position.get("open_timestamp")
            or position.get("timestamp") or 0.0
        )
        pivot_ts = float(signal.get("pivot_timestamp") or 0.0)
        if opened_at > 0 and pivot_ts > 0:
            opened_at_ms = opened_at * 1000.0 if opened_at < 1e11 else opened_at
            pivot_ts_ms = pivot_ts * 1000.0 if pivot_ts < 1e11 else pivot_ts
            if pivot_ts_ms <= opened_at_ms:
                return None
        # In ranging conditions a confirmed opposite extreme closes the held
        # position, but paper_entry_problem keeps the reverse entry locked.
        return (
            "EXIT_BY_RANGING_SWING_TURN_NO_REVERSE"
            if signal.get("market_regime") == "RANGING"
            else "EXIT_BY_CONFIRMED_SWING_REVERSAL"
        )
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
