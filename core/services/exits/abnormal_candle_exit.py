"""Shared evidence checks for confirmed adverse candles after entry."""

from __future__ import annotations

import math
import logging
import time

import numpy as np
import pandas as pd


def live_adverse_waterfall_evidence(position, frame, quote, *, now_ms=None, max_staleness_ms=180_000):
    """Authorize an intrabar adverse body using the preceding closed ATR.

    This is an immediate disaster exit: it has no entry grace period and does
    not wait for the current 1m candle to close. The 5m/15m trend must be
    confirmed opposite the position before this strategy exit is allowed;
    account hard stops remain independent.
    """
    logger = logging.getLogger(__name__)
    try:
        from core.services.candle_data import closed_entry_candles

        if not isinstance(frame, pd.DataFrame) or len(frame) < 2:
            raise ValueError("current and preceding candles required")
        side = str(position.get("side") or "").upper()
        if side not in ("LONG", "SHORT"):
            raise ValueError("invalid position side")
        from core.services.exits.authorized_position_exit import htf_cycle_exit_block_reason

        htf_block = htf_cycle_exit_block_reason(position, frame)
        from core.gates.htf_trend_lock import htf_frame_direction

        opposite_direction = "DOWNTREND" if side == "LONG" else "UPTREND"
        direction_5m = htf_frame_direction(frame, "5m")
        direction_15m = htf_frame_direction(frame, "15m")
        macro_reversed = (
            direction_5m == opposite_direction
            and direction_15m == opposite_direction
        )
        if htf_block == "VETO_EXIT_HTF_CYCLE_UNCHANGED" or (
            htf_block is None and not macro_reversed
        ):
            logger.info(
                "WATERFALL_EXIT_VETO_HTF_NOT_REVERSED symbol=%s side=%s "
                "gate=%s direction_5m=%s direction_15m=%s",
                position.get("symbol"), side, htf_block or "NONE",
                direction_5m, direction_15m,
            )
            return None
        now = time.time() * 1000 if now_ms is None else float(now_ms)
        snapshot = float(frame.attrs["snapshot_ms"])
        interval = float(frame.attrs["timeframe_ms"])
        if interval != 60_000 or not math.isfinite(now):
            raise ValueError("invalid instant-exit timeframe or quote timestamp")
        if not math.isfinite(snapshot) or not 0 <= now - snapshot <= max_staleness_ms:
            raise ValueError(
                f"stale or invalid snapshot now_ms={now} snapshot_ms={snapshot}"
            )
        closed = closed_entry_candles(frame)
        if closed.empty:
            raise ValueError("preceding completed candle required")
        current, previous = frame.iloc[-1], frame.iloc[-2]
        stamp, prior_stamp = float(current["timestamp"]), float(previous["timestamp"])
        chronology_errors = []
        if not all(math.isfinite(v) and v >= 1e11 for v in (stamp, prior_stamp)):
            chronology_errors.append("timestamp_unit_or_value")
        if stamp - prior_stamp != interval:
            chronology_errors.append("non_adjacent_bars")
        if prior_stamp not in closed["timestamp"].values:
            chronology_errors.append("previous_bar_not_closed")
        if prior_stamp + interval > snapshot:
            chronology_errors.append("snapshot_before_previous_close")
        if stamp > snapshot:
            chronology_errors.append("snapshot_before_current_open")
        if stamp != math.floor(now / interval) * interval:
            chronology_errors.append("current_bar_does_not_match_quote_minute")
        if chronology_errors:
            raise ValueError(
                "invalid candle chronology: " + ",".join(chronology_errors)
                + f" (current={stamp}, previous={prior_stamp}, snapshot={snapshot}, quote={now})"
            )
        if (not isinstance(current.get("is_closed"), (bool, np.bool_))
                or bool(current["is_closed"])):
            raise ValueError("current live candle finality required")
        opened_at = (
            position.get("open_timestamp_ms")
            or position.get("open_timestamp")
            or position.get("entry_timestamp")
            or position.get("created_at")
            or position.get("entry_time")
        )
        opened = float(opened_at)
        opened_ms = opened * 1000 if opened < 1e11 else opened
        if (not math.isfinite(opened_ms) or opened_ms <= 0 or opened_ms > now
                or stamp < math.floor(opened_ms / interval) * interval):
            raise ValueError("waterfall predates position")
        middle_value = current.get("kc_middle")
        if "live_kc_middle" in frame.attrs:
            if float(frame.attrs["live_kc_middle_bar_timestamp"]) != stamp:
                raise ValueError("snapshot middle candle identity mismatch")
            middle_value = frame.attrs["live_kc_middle"]
        opening, middle, atr, price = (
            float(current["open"]), float(middle_value),
            float(previous["atr"]), float(quote),
        )
        for candle in (previous, current):
            o, h, l, c = (float(candle[key]) for key in ("open", "high", "low", "close"))
            if (not all(math.isfinite(v) and v > 0 for v in (o, h, l, c))
                    or h < max(o, c) or l > min(o, c) or h < l):
                raise ValueError("invalid OHLC")
        if not all(math.isfinite(v) and v > 0 for v in (opening, middle, atr, price)):
            raise ValueError("invalid price or preceding ATR")
        sign = 1 if side == "LONG" else -1
        body = sign * (opening - price)
        # 低波動盤整時 1m ATR 可能縮至 0.08% (1-2 ticks)，必須套用最小波動地板
        # (預設 0.4% ATR 地板)，避免低波動盤整的小跳動誤觸大瀑布平倉。
        from core.config import CHANNEL_WATERFALL_BODY_ATR
        effective_atr = max(atr, opening * 0.004)
        threshold = CHANNEL_WATERFALL_BODY_ATR * effective_atr
        if body < threshold and not math.isclose(body, threshold, rel_tol=1e-12, abs_tol=0):
            return None
        # 🚨 大瀑布核心鐵律（嚴格遵循 AGENTS.md 與防洗盤協議）：
        # 單根反向巨型大瀑布必須實體貫穿 KC 中軌 (sign * (price - middle) < 0)！
        # 絕不可單憑破 MA5 就平倉，只要未貫穿中軌且中軌未轉向，死抱續抱，嚴禁被 MA5 抖動洗出場！
        crossed_mid = sign * (price - middle) < 0
        if not crossed_mid:
            return None
        return {
            "exit_type": "ABNORMAL_CANDLE", "trigger": "LIVE_ADVERSE_WATERFALL",
            "side": side, "body": body, "atr": atr, "threshold": threshold,
            "kc_middle": middle, "quote": price, "candle_open": opening,
            "bar_timestamp": stamp, "reference_bar_timestamp": prior_stamp,
            "htf_cycle_gate": htf_block or "HTF_CYCLE_ENDED_OR_UNAVAILABLE",
        }
    except (AttributeError, KeyError, TypeError, ValueError, IndexError, OverflowError) as exc:
        symbol = position.get("symbol") if isinstance(position, dict) else None
        message = str(exc)
        if message.startswith("invalid candle chronology:") and "current_bar_does_not_match_quote_minute" in message:
            # Minute-boundary fetch latency is expected: this candle snapshot
            # cannot authorize a live-candle exit yet, but is not malformed.
            logger.debug("WATERFALL_EVIDENCE_WAITING_FOR_CURRENT_BAR symbol=%s error=%s", symbol, message)
        else:
            logger.warning("WATERFALL_EVIDENCE_INVALID symbol=%s error=%s", symbol, exc)
        return None


def two_closed_adverse_abnormal_evidence(position, frame):
    """Require two adjacent, post-entry closed adverse bodies of at least 0.5 ATR each."""
    try:
        from core.config import RAPID_PIVOT_IMMEDIATE_REVERSE_BODY_ATR
        from core.services.candle_data import closed_entry_candles

        side = str((position or {}).get("side") or "").upper()
        if side not in ("LONG", "SHORT") or not isinstance(frame, pd.DataFrame):
            return None
        timeframe_ms = float(frame.attrs.get("timeframe_ms", 60_000) or 60_000)
        if not math.isfinite(timeframe_ms) or timeframe_ms != 60_000:
            return None
        closed = closed_entry_candles(frame)
        if len(closed) < 3:
            return None

        opened_at = float(
            (position or {}).get("open_timestamp")
            or (position or {}).get("entry_timestamp")
            or 0.0
        )
        if not math.isfinite(opened_at) or opened_at <= 0:
            return None
        opened_ms = opened_at * 1000.0 if opened_at < 1e11 else opened_at
        entry_bar = math.floor(opened_ms / timeframe_ms) * timeframe_ms

        before, first, second = (closed.iloc[-3], closed.iloc[-2], closed.iloc[-1])
        stamps = [float(row.get("timestamp") or 0.0) for row in (before, first, second)]
        if any(not math.isfinite(stamp) or stamp <= 0 for stamp in stamps):
            return None
        if stamps[1] - stamps[0] != timeframe_ms or stamps[2] - stamps[1] != timeframe_ms:
            return None
        if stamps[1] <= entry_bar or stamps[2] <= entry_bar:
            return None

        sign = 1.0 if side == "LONG" else -1.0
        bodies = []
        for prior, candle in ((before, first), (first, second)):
            opening = float(candle["open"])
            closing = float(candle["close"])
            atr = float(prior["atr"])
            if not all(math.isfinite(value) and value > 0 for value in (opening, closing, atr)):
                return None
            adverse_body = -sign * (closing - opening)
            threshold = float(RAPID_PIVOT_IMMEDIATE_REVERSE_BODY_ATR) * atr
            if not math.isfinite(threshold) or threshold <= 0 or adverse_body < threshold:
                return None
            bodies.append({"body": adverse_body, "atr": atr, "threshold": threshold})

        return {
            "trigger": "TWO_CLOSED_ADVERSE_ABNORMAL",
            "side": side,
            "first_bar_ms": stamps[1],
            "second_bar_ms": stamps[2],
            "first_body": bodies[0]["body"],
            "first_atr": bodies[0]["atr"],
            "first_threshold": bodies[0]["threshold"],
            "second_body": bodies[1]["body"],
            "second_atr": bodies[1]["atr"],
            "second_threshold": bodies[1]["threshold"],
            "body_atr_multiple": float(RAPID_PIVOT_IMMEDIATE_REVERSE_BODY_ATR),
        }
    except (AttributeError, KeyError, TypeError, ValueError, IndexError, OverflowError):
        return None
