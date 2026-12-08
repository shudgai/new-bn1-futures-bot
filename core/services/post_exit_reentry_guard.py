"""Persisted post-exit authorization shared by paper and demo accounts."""

import math
from typing import Any, Optional

from core.config import CONFIRM_CLOSE_BARS, MID_SLOPE_LOOKBACK, REENTRY_COOLDOWN_BARS


_NORMAL_FLIP_EXIT_TOKENS = (
    "EXIT_BY_HTF_5M_MIDLINE_REVERSAL", "EXIT_BY_HTF_5M_MIDLINE_2BAR_BREAK",
    "EXIT_BY_VERIFIED_OUTER_KC_PEAK", "EXIT_BY_VERIFIED_OUTER_KC_VALLEY",
    "EXIT_BY_HTF_CYCLE_END", "EXIT_BY_HTF_TWO_STAGE_REVERSAL",
    "NORMAL_TREND_REVERSAL", "TREND_REVERSAL",
    "EXIT_LONG_TREND_REVERSAL", "EXIT_SHORT_TREND_REVERSAL",
)
_RISK_EXIT_TOKENS = (
    "WATERFALL", "CIRCUIT", "HARD_STOP", "STOP_LOSS", "LIQUIDATION",
    "ABNORMAL", "SPIKE", "EXTREME", "BREACH", "EMERGENCY",
    "ENTRY_ENGULF_MIDLINE_STOP",
)


def _normalize_ms(ts: Any) -> float:
    try:
        val = float(ts)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    if not math.isfinite(val) or val <= 0:
        return 0.0
    return val * 1000.0 if val < 1e11 else val


def _is_normal_automated_exit(reason: Any) -> bool:
    normalized = str(reason or "").upper()
    if any(token in normalized for token in (*_RISK_EXIT_TOKENS, "MANUAL", "USER", "FORCE_CLOSE")):
        return False
    from core.services.reverse_entry_cooldown_lock import is_profit_lock_reason

    return (
        any(token in normalized for token in _NORMAL_FLIP_EXIT_TOKENS)
        or is_profit_lock_reason(normalized)
        or any(token in normalized for token in ("TAKE_PROFIT", "TARGET_PROFIT"))
    )


def evaluate_post_short_close_5m_long_gate(
    *,
    closed_side: Any,
    exit_reason: Any,
    exit_timestamp_ms: Any,
    frame_1m: Any,
    frame_5m: Any = None,
    quote: Any,
    exit_5m_bar_ms: Any = None,
) -> tuple[bool, str, dict]:
    """Authorize a fresh 5m-confirmed LONG after a normal automated SHORT close."""
    reason = str(exit_reason or "").upper()
    side = str(getattr(closed_side, "value", closed_side) or "").upper()
    side = {"BUY": "LONG", "SELL": "SHORT"}.get(side, side)
    if side != "SHORT":
        return False, "BLOCKED_POST_SHORT_5M_LONG_WRONG_CLOSED_SIDE", {}
    if not _is_normal_automated_exit(reason):
        return False, "BLOCKED_POST_SHORT_5M_LONG_EXIT_NOT_NORMAL", {}

    exit_ms = _normalize_ms(exit_timestamp_ms)
    if exit_ms <= 0:
        return False, "BLOCKED_POST_SHORT_5M_LONG_EXIT_TIME_INVALID", {}
    exit_bar_ms = _normalize_ms(exit_5m_bar_ms) or (
        math.floor(exit_ms / 300_000.0) * 300_000.0
    )

    try:
        from core.services.exits.htf_two_stage_exit import _resolve_5m_15m_metrics

        attrs = getattr(frame_1m, "attrs", {}) or {}
        resolved_5m = frame_5m if frame_5m is not None else attrs.get("df_5m")
        m5, _ = _resolve_5m_15m_metrics(
            frame_1m, frame_5m=resolved_5m,
        )
        if m5 is None:
            return False, "BLOCKED_POST_SHORT_5M_LONG_DATA_INVALID", {}

        bar_ms = _normalize_ms(m5.get("bar_ts"))
        price = float(quote)
        open_price = float(m5["open"])
        close = float(m5["close"])
        middle = float(m5["mid"])
        ma5 = float(m5["ma5"])
        previous_ma5 = float(m5["prev_ma5"])
        slope = float(m5["slope_curr"])
        values = (bar_ms, price, open_price, close, middle, ma5, previous_ma5, slope)
        if not all(math.isfinite(value) for value in values) or min(values[:-1]) <= 0:
            return False, "BLOCKED_POST_SHORT_5M_LONG_DATA_INVALID", {}
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, IndexError):
        return False, "BLOCKED_POST_SHORT_5M_LONG_DATA_INVALID", {}

    if bar_ms <= exit_bar_ms:
        return False, "BLOCKED_POST_SHORT_5M_LONG_REQUIRES_NEW_5M_BAR", {
            "bar_5m_ms": bar_ms,
            "exit_5m_bar_ms": exit_bar_ms,
        }
    if not (
        close > open_price
        and close > middle
        and ma5 > previous_ma5
        and slope > 0
        and price > middle
    ):
        return False, "BLOCKED_POST_SHORT_5M_LONG_CONFIRMATION_PENDING", {
            "5m_open": open_price,
            "5m_close": close,
            "5m_middle": middle,
            "5m_ma5": ma5,
            "5m_prev_ma5": previous_ma5,
            "5m_slope": slope,
            "quote": price,
        }

    return True, "PERMIT_POST_EXIT_5M_SHORT_TO_LONG", {
        "bar_5m_ms": bar_ms,
        "exit_5m_bar_ms": exit_bar_ms,
        "5m_open": open_price,
        "5m_close": close,
        "5m_middle": middle,
        "5m_ma5": ma5,
        "5m_prev_ma5": previous_ma5,
        "quote": price,
    }


def _lobster_profit_lock_retest_problem(
    frame_1m: Any,
    frame_5m: Any,
    *,
    exit_ts_ms: float,
    side: str,
    quote: float,
) -> Optional[str]:
    """Require at least one post-exit closed 1m bar to retest 5m KC middle after profit lock."""
    from core.services.candle_data import closed_entry_candles

    attrs = getattr(frame_1m, "attrs", {}) or {}
    if frame_5m is None and isinstance(attrs, dict):
        frame_5m = attrs.get("df_5m")
    try:
        closed_1m = closed_entry_candles(frame_1m)
        closed_5m = closed_entry_candles(frame_5m)
        if closed_1m.empty or closed_5m.empty or "timestamp" not in closed_1m.columns:
            return "BLOCKED_LOBSTER_PROFIT_LOCK_REENTRY_5M_DATA_INVALID"
        if "kc_middle" not in closed_5m.columns:
            return "BLOCKED_LOBSTER_PROFIT_LOCK_REENTRY_5M_DATA_INVALID"

        bars_5m = []
        for _, row5 in closed_5m.iterrows():
            ts5 = _normalize_ms(row5.get("timestamp"))
            mid5 = float(row5.get("kc_middle") or 0.0)
            if math.isfinite(mid5) and mid5 > 0:
                bars_5m.append((ts5, mid5))
        if not bars_5m:
            return "BLOCKED_LOBSTER_PROFIT_LOCK_REENTRY_5M_DATA_INVALID"
        latest_mid_5m = bars_5m[-1][1]

        exit_bar_1m = math.floor(exit_ts_ms / 60_000.0) * 60_000.0
        retested = False
        latest_1m_close = 0.0
        for _, row1 in closed_1m.iterrows():
            ts1 = _normalize_ms(row1.get("timestamp"))
            cl1 = float(row1.get("close") or 0.0)
            lo1 = float(row1.get("low") or 0.0)
            hi1 = float(row1.get("high") or 0.0)
            latest_1m_close = cl1
            if ts1 <= exit_bar_1m:
                continue
            bar_mid = latest_mid_5m
            for ts5, mid5 in reversed(bars_5m):
                if ts5 <= 0 or ts5 <= ts1:
                    bar_mid = mid5
                    break
            if side == "LONG" and lo1 <= bar_mid and cl1 > bar_mid:
                retested = True
            elif side == "SHORT" and hi1 >= bar_mid and cl1 < bar_mid:
                retested = True

        market_price = float(quote)
        if not (
            retested
            and math.isfinite(latest_1m_close) and latest_1m_close > 0
            and math.isfinite(market_price) and market_price > 0
            and (
                (latest_1m_close > latest_mid_5m and market_price > latest_mid_5m)
                if side == "LONG" else
                (latest_1m_close < latest_mid_5m and market_price < latest_mid_5m)
            )
        ):
            return "BLOCKED_LOBSTER_PROFIT_LOCK_REENTRY_REQUIRES_5M_RETEST"
        return None
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, IndexError):
        return "BLOCKED_LOBSTER_PROFIT_LOCK_REENTRY_5M_DATA_INVALID"


def _lobster_risk_exit_cooldown_problem(
    frame_1m: Any,
    frame_5m: Any,
    *,
    exit_ts_ms: float,
    side: str,
    quote: Optional[float] = None,
) -> Optional[str]:
    """After LOBSTER SL/risk exit, require 2 closed 1m bars + 5m direction + 1m close side."""
    from core.services.candle_data import closed_entry_candles
    from core.services.lobster_5m_policy import lobster_closed_5m_kc_evidence

    attrs = getattr(frame_1m, "attrs", {}) or {}
    if frame_5m is None and isinstance(attrs, dict):
        frame_5m = attrs.get("df_5m")
    closed_1m = closed_entry_candles(frame_1m)
    if closed_1m.empty or "timestamp" not in closed_1m.columns:
        return "BLOCKED_LOBSTER_RISK_EXIT_REENTRY_COOLDOWN"
    latest_1m_ms = _normalize_ms(closed_1m.iloc[-1].get("timestamp"))
    exit_1m_bar = math.floor(exit_ts_ms / 60_000.0) * 60_000.0
    closed_bars_after_exit = int(max(0.0, (latest_1m_ms - exit_1m_bar) // 60_000.0)) if latest_1m_ms > 0 else 0
    if closed_bars_after_exit < 2:
        return "BLOCKED_LOBSTER_RISK_EXIT_REENTRY_COOLDOWN"

    evidence_5m = lobster_closed_5m_kc_evidence(frame_5m)
    if evidence_5m is None:
        return "BLOCKED_LOBSTER_RISK_EXIT_REENTRY_5M_DATA_INVALID"
    expected_direction = "UP" if side == "LONG" else "DOWN"
    try:
        latest_1m_close = float(closed_1m.iloc[-1]["close"])
        mid_5m = float(evidence_5m["kc_middle"])
    except (KeyError, TypeError, ValueError, OverflowError, IndexError):
        return "BLOCKED_LOBSTER_RISK_EXIT_REENTRY_5M_DATA_INVALID"
    price_ok = (
        latest_1m_close > mid_5m and (quote is None or float(quote) > mid_5m)
        if side == "LONG" else
        latest_1m_close < mid_5m and (quote is None or float(quote) < mid_5m)
    )
    if evidence_5m["direction"] != expected_direction or not price_ok:
        return "BLOCKED_LOBSTER_RISK_EXIT_REENTRY_TREND_UNCONFIRMED"
    return None


def is_fast_flip_window_active(account: Any, symbol: str, side: str, *, now_ms: Optional[int] = None) -> bool:
    """Whether a normal opposite-side exit is still inside its 10 minute window."""
    import time

    side = str(side or "").upper()
    trade = getattr(account, "last_closed_trades", {}).get(symbol)
    if not isinstance(trade, dict):
        trade = next((t for t in reversed(getattr(account, "trades", []))
                      if isinstance(t, dict) and t.get("symbol") == symbol
                      and str(t.get("action") or "").upper().startswith("CLOSE_")), None)
    if not isinstance(trade, dict):
        return False
    closed_side = str(trade.get("side") or "").upper()
    reason = str(trade.get("reason") or "").upper()
    if closed_side not in {"LONG", "SHORT"} or side not in {"LONG", "SHORT"} or closed_side == side:
        return False
    if not any(token in reason for token in _NORMAL_FLIP_EXIT_TOKENS) or any(token in reason for token in _RISK_EXIT_TOKENS):
        return False
    try:
        exit_ms = float(trade.get("timestamp_ms") or trade.get("id") or 0)
        if 0 < exit_ms < 1e11:
            exit_ms *= 1000
        now = int(now_ms or time.time() * 1000)
    except (TypeError, ValueError, OverflowError):
        return False
    return exit_ms > 0 and 0 <= now - exit_ms <= 600_000


def post_exit_reentry_problem(
    account: Any,
    symbol: str,
    side: str,
    frame: Any,
    quote: float,
) -> Optional[str]:
    """Return a veto reason or None; all timing is measured on closed bars."""
    positions = getattr(account, "positions", {})
    def has_open_quantity(position: Any) -> bool:
        if not isinstance(position, dict):
            return False
        try:
            quantity = float(position.get("qty", position.get("amount", 0.0)) or 0.0)
        except (TypeError, ValueError, OverflowError):
            return False
        return math.isfinite(quantity) and quantity > 0

    if isinstance(positions, dict):
        from core.symbol_aliases import to_canonical_display_symbol
        canonical = to_canonical_display_symbol(symbol)
        if any(
            isinstance(position, dict)
            and to_canonical_display_symbol(str(position.get("symbol") or key)) == canonical
            and has_open_quantity(position)
            for key, position in positions.items()
        ):
            return None
    trades = getattr(account, "trades", [])
    last_trade = getattr(account, "last_closed_trades", {}).get(symbol)
    def is_partial_close(trade: Any) -> bool:
        if not isinstance(trade, dict):
            return False
        action = str(trade.get("action") or (trade.get("extra") or {}).get("action") or "").upper()
        return action in {"CLOSE_PARTIAL", "PARTIAL_CLOSE"} or trade.get("partial_tp_done") is True

    if is_partial_close(last_trade):
        return None
    if not isinstance(last_trade, dict):
        last_trade = next((
            trade for trade in reversed(trades)
            if trade.get("symbol") == symbol
            and str(
                trade.get("action") or (trade.get("extra") or {}).get("action") or ""
            ).upper().startswith("CLOSE_")
        ), None)
    if is_partial_close(last_trade):
        return None
    if not isinstance(last_trade, dict):
        return None

    from core.services.candle_data import closed_entry_candles
    closed = closed_entry_candles(frame)
    if closed.empty or "timestamp" not in closed.columns:
        return "POST_EXIT_REENTRY_CLOSED_BARS_UNAVAILABLE"
    timeframe_ms = getattr(frame, "attrs", {}).get("timeframe_ms", 60_000)
    try:
        timeframe_ms = float(timeframe_ms)
        bar_ms = float(closed.iloc[-1]["timestamp"])
        if bar_ms < 1e11:
            bar_ms *= 1000.0
        exit_ts = float(
            last_trade.get("timestamp_ms")
            or last_trade.get("id")
            or getattr(account, "last_closed_at", {}).get(symbol)
            or 0.0
        )
        if 0 < exit_ts < 1e11:
            exit_ts *= 1000.0
    except (TypeError, ValueError, OverflowError):
        return "POST_EXIT_REENTRY_TIMESTAMP_INVALID"
    if not (math.isfinite(timeframe_ms) and timeframe_ms > 0 and math.isfinite(bar_ms) and bar_ms > 0 and math.isfinite(exit_ts) and exit_ts > 0):
        return "POST_EXIT_REENTRY_TIMESTAMP_INVALID"

    exit_bar = math.floor(exit_ts / timeframe_ms) * timeframe_ms
    bars_after_exit = int(max(0.0, (bar_ms - exit_bar) // timeframe_ms))

    from core.services.reverse_entry_cooldown_lock import is_profit_lock_reason
    from core.services.lobster_5m_policy import lobster_5m_policy_enabled
    reason = str(last_trade.get("reason") or "")
    closed_side = str(last_trade.get("side") or "").upper()
    side = str(side or "").upper()
    reason_upper = reason.upper()
    normal_flip_exit = any(token in reason_upper for token in _NORMAL_FLIP_EXIT_TOKENS) and not any(
        token in reason_upper for token in _RISK_EXIT_TOKENS
    )
    abnormal_exit = any(token in reason_upper for token in _RISK_EXIT_TOKENS)
    lobster_policy = lobster_5m_policy_enabled(symbol)
    if (
        closed_side == "SHORT"
        and side == "LONG"
        and not abnormal_exit
        and _is_normal_automated_exit(reason)
    ):
        allowed, confirmation_reason, _ = evaluate_post_short_close_5m_long_gate(
            closed_side=closed_side,
            exit_reason=reason,
            exit_timestamp_ms=exit_ts,
            frame_1m=frame,
            quote=quote,
        )
        return None if allowed else confirmation_reason

    # LOBSTER opposite flip after a normal 5m trend reversal can execute immediately on the same bar.
    lobster_immediate_flip = (
        lobster_policy
        and side in {"LONG", "SHORT"}
        and closed_side in {"LONG", "SHORT"}
        and side != closed_side
        and normal_flip_exit
    )
    if bars_after_exit < 1 and not lobster_immediate_flip:
        return "POST_EXIT_REENTRY_SAME_BAR_BLOCKED"

    # For LOBSTER same-side reentry after profit lock, never auto-expire after 10 bars;
    # require an actual closed 1m retest of the 5m KC midline first.
    if lobster_policy and is_profit_lock_reason(reason) and side == closed_side:
        retest_problem = _lobster_profit_lock_retest_problem(
            frame, None, exit_ts_ms=exit_ts, side=side, quote=float(quote),
        )
        if retest_problem is not None:
            return retest_problem
        return None

    # The post-exit state is transient for ordinary rules. After ten closed 1m bars,
    # let the ordinary entry funnel evaluate a fresh setup instead of carrying stale state.
    confirmation_window = max(10, CONFIRM_CLOSE_BARS, MID_SLOPE_LOOKBACK)
    if bars_after_exit > confirmation_window:
        return None

    if lobster_policy and abnormal_exit:
        risk_problem = _lobster_risk_exit_cooldown_problem(
            frame, None, exit_ts_ms=exit_ts, side=side, quote=float(quote),
        )
        if risk_problem is not None:
            return risk_problem
    if side in {"LONG", "SHORT"} and closed_side in {"LONG", "SHORT"} and side != closed_side and abnormal_exit:
        if bars_after_exit < REENTRY_COOLDOWN_BARS:
            return "BLOCKED_FLIP_FORBIDDEN_AFTER_RISK_EXIT"
    if side in {"LONG", "SHORT"} and closed_side in {"LONG", "SHORT"} and side != closed_side and normal_flip_exit:
        age_ms = bar_ms + timeframe_ms - exit_ts
        if age_ms < 0 or age_ms > 600_000:
            # Expired flip state falls back to the ordinary entry funnel.
            return None
        if timeframe_ms != 60_000:
            return None
        if lobster_policy:
            attrs = getattr(frame, "attrs", {}) or {}
            evidence = attrs.get("lobster_dual_track_entry") if isinstance(attrs, dict) else None
            try:
                closed_bar_id = float(evidence.get("candle_bar_id")) if isinstance(evidence, dict) else 0.0
                if closed_bar_id < 1e11:
                    closed_bar_id *= 1000.0
                current_quote = float(quote)
                kc_mid = float(evidence.get("kc_middle"))
                latest_stamp = float(closed.iloc[-1]["timestamp"])
                if latest_stamp < 1e11:
                    latest_stamp *= 1000.0
                evidence_valid = (
                    isinstance(evidence, dict)
                    and evidence.get("valid") is True
                    and str(evidence.get("side") or "").upper() == side
                    and str(evidence.get("entry_track") or "") in {
                        "BREAKOUT", "MIDLINE_RETEST", "SHRINKING_PULLBACK",
                        "BREAKDOWN", "SHRINKING_BOUNCE",
                    }
                    and int(latest_stamp) == int(closed_bar_id)
                    and current_quote > 0
                    and (current_quote > kc_mid if side == "LONG" else current_quote < kc_mid)
                )
            except (AttributeError, KeyError, TypeError, ValueError, OverflowError, IndexError):
                evidence_valid = False
            if not evidence_valid:
                return "BLOCKED_LOBSTER_FLIP_REQUIRES_DUAL_TRACK_CONFIRMATION"
            return None
        if len(closed) < 2:
            return "BLOCKED_FLIP_CONFIRMATION_DATA_INVALID"
        attrs = getattr(frame, "attrs", {}) or {}
        summary = attrs.get("htf_trend_summary", {}) if isinstance(attrs, dict) else {}
        mid = None
        try:
            m5_frame = attrs.get("df_5m") if isinstance(attrs, dict) else None
            if m5_frame is not None and len(m5_frame):
                mid = float(m5_frame.iloc[-1].get("kc_middle"))
            elif isinstance(summary, dict):
                mid = float(summary.get("5m", {}).get("mid") or summary.get("5m", {}).get("kc_middle"))
        except (TypeError, ValueError, OverflowError, AttributeError):
            mid = None
        if mid is None or not math.isfinite(mid):
            return "BLOCKED_FLIP_CONFIRMATION_DATA_INVALID"
        close = float(closed.iloc[-1]["close"])
        market_price = float(quote)
        if (side == "LONG" and not (close > mid and market_price > mid)) or (side == "SHORT" and not (close < mid and market_price < mid)):
            return "BLOCKED_FLIP_5M_MID_NOT_CROSSED"
        for _, candle in closed.iloc[-2:].iterrows():
            op, cl = float(candle["open"]), float(candle["close"])
            atr = float(candle.get("atr", 0.0) or 0.0)
            if abs(cl - op) < max(atr * 0.05, abs(cl) * 0.00005):
                return "BLOCKED_FLIP_DOJI_OR_SMALL_BODY"
            if (side == "LONG" and cl <= op) or (side == "SHORT" and cl >= op):
                return "BLOCKED_FLIP_1M_MOMENTUM_UNCONFIRMED"
        try:
            m5_frame = attrs.get("df_5m") if isinstance(attrs, dict) else None
            if m5_frame is not None and len(m5_frame):
                rail = "kc_upper" if side == "LONG" else "kc_lower"
                outer = float(m5_frame.iloc[-1][rail])
                if (side == "LONG" and market_price >= outer) or (side == "SHORT" and market_price <= outer):
                    return "BLOCKED_FLIP_CHASE_OUTER_KC"
            m15_frame = attrs.get("df_15m") if isinstance(attrs, dict) else None
            if m15_frame is not None and len(m15_frame):
                mid15 = float(m15_frame.iloc[-1].get("kc_middle"))
                if (side == "LONG" and market_price < mid15) or (side == "SHORT" and market_price > mid15):
                    return "BLOCKED_FLIP_15M_MIDLINE_PRESSURE"
        except (KeyError, TypeError, ValueError, OverflowError, AttributeError, IndexError):
            return "BLOCKED_FLIP_CONFIRMATION_DATA_INVALID"
        # Opposite direction only; same-side cooldown and ordinary gates remain intact.
        return None
    if is_profit_lock_reason(reason) and side == closed_side:
        if lobster_policy:
            retest_problem = _lobster_profit_lock_retest_problem(
                frame, None, exit_ts_ms=exit_ts, side=side, quote=float(quote),
            )
            if retest_problem is not None:
                return retest_problem
            return None
        if bars_after_exit < REENTRY_COOLDOWN_BARS:
            return f"PROFIT_LOCK_REENTRY_COOLDOWN ({bars_after_exit}/{REENTRY_COOLDOWN_BARS})"
        from core.gates.master_gate_funnel import MasterGateFunnel, market_snapshot_from_frame
        try:
            snapshot = market_snapshot_from_frame(frame, symbol, float(quote))
        except (KeyError, TypeError, ValueError, OverflowError, AttributeError, IndexError):
            return "PROFIT_LOCK_REENTRY_STRUCTURE_DATA_INVALID"
        if not MasterGateFunnel.is_profit_lock_reentry(snapshot, side):
            return "PROFIT_LOCK_REENTRY_TREND_OR_PULLBACK_INVALID"
    elif side != closed_side:
        # Stop, manual and trend exits never authorize an unconfirmed reversal.
        from core.gates.master_gate_funnel import MasterGateFunnel, market_snapshot_from_frame
        try:
            snapshot = market_snapshot_from_frame(frame, symbol, float(quote))
        except (KeyError, TypeError, ValueError, OverflowError, AttributeError, IndexError):
            return "REVERSAL_CONFIRMATION_DATA_INVALID"
        if not MasterGateFunnel.is_confirmed_reversal(snapshot, side):
            return "REVERSAL_CONFIRMATION_PENDING"
    return None


def evaluate_post_exit_5m_reentry_gate(
    *,
    state_machine: Any,
    target_side: str,
    symbol: str = "",
    quote: Optional[float] = None,
    frame_1m: Any = None,
    frame_5m: Any = None,
    frame_15m: Any = None,
    current_1m_bar_ms: Optional[int] = None,
    signal_bar_ms: Optional[int] = None,
) -> tuple[bool, str, dict]:
    """平倉後重新開倉的獨立 5M/15M 結構防護閘門（防止使用舊訊號、防止追單與立即反手）。

    強制檢查項目：
    1. 舊訊號失效：訊號來源 K 棒時間戳必須嚴格晚於平倉時所屬 1M K 棒。
    2. 同向接回使用平倉後的新 1M 訊號；反向進場仍須等待新的完整 5M K 棒。
    3. 同向防追單：
       - SHORT 平倉後，若 5M 正在強力反彈，即使 15M 仍偏空也不得追空；須等 5M 回調結束且重新出現空頭結構。
       - LONG 平倉後，若 5M 正在強力下跌，即使 15M 仍偏多也不得追多；須等 5M 下跌結束且重新出現多頭結構。
    4. 反手防立即進場：
       - SHORT 平倉後轉 LONG，須 5M 已收盤確認多頭結構，且 15M 不再強力支持空頭（或已有空頭衰竭/反轉證據）。
       - LONG 平倉後轉 SHORT 完全對稱。
    """
    side = str(target_side or "").upper()
    if side not in ("LONG", "SHORT"):
        return False, "POST_EXIT_5M_INVALID_SIDE", {}

    last_closed_side_raw = getattr(state_machine, "last_closed_side", None)
    last_closed_side = str(getattr(last_closed_side_raw, "value", last_closed_side_raw) or "").upper()
    if last_closed_side not in ("LONG", "SHORT"):
        # 尚未有平倉紀錄，無需受平倉後重開門檻限制
        return True, "NO_PRIOR_CLOSE_RECORD", {}

    last_exit_1m_ms = int(getattr(state_machine, "last_exit_candle_ts", 0) or 0)
    last_exit_ts_ms = int(getattr(state_machine, "last_closed_timestamp_ms", 0) or 0)
    last_exit_5m_ms = int(getattr(state_machine, "last_exit_5m_bar_ms", 0) or 0)
    if last_exit_5m_ms <= 0 and last_exit_ts_ms > 0:
        last_exit_5m_ms = (last_exit_ts_ms // 300_000) * 300_000

    # 1. 檢查舊訊號是否失效（同 1M K 棒或訊號早於平倉時間）
    effective_1m_ms = int(current_1m_bar_ms or 0)
    if effective_1m_ms <= 0 and frame_1m is not None and hasattr(frame_1m, "empty") and not frame_1m.empty:
        try:
            ts_val = float(frame_1m.iloc[-1]["timestamp"])
            effective_1m_ms = int(ts_val * 1000.0 if ts_val < 1e11 else ts_val)
        except Exception:
            effective_1m_ms = 0

    from core.services.lobster_5m_policy import lobster_5m_policy_enabled
    from core.services.reverse_entry_cooldown_lock import is_profit_lock_reason
    lobster = lobster_5m_policy_enabled(symbol)
    last_exit_reason = str(getattr(state_machine, "last_closed_reason", "") or "").upper()
    abnormal_exit = any(token in last_exit_reason for token in _RISK_EXIT_TOKENS)
    normal_flip_exit = (
        any(token in last_exit_reason for token in _NORMAL_FLIP_EXIT_TOKENS)
        and not abnormal_exit
    )
    lobster_immediate_flip = bool(lobster and side != last_closed_side and normal_flip_exit)

    if last_exit_1m_ms > 0 and effective_1m_ms > 0 and effective_1m_ms <= last_exit_1m_ms and not lobster_immediate_flip:
        return False, "BLOCKED_SAME_1M_BAR_POST_EXIT", {
            "effective_1m_ms": effective_1m_ms,
            "last_exit_1m_ms": last_exit_1m_ms,
        }

    if signal_bar_ms is not None and signal_bar_ms > 0:
        sig_ms = int(signal_bar_ms * 1000.0 if signal_bar_ms < 1e11 else signal_bar_ms)
        if last_exit_ts_ms > 0 and sig_ms <= last_exit_ts_ms and not lobster_immediate_flip:
            return False, "BLOCKED_STALE_PRE_EXIT_SIGNAL", {
                "signal_bar_ms": sig_ms,
                "last_exit_timestamp_ms": last_exit_ts_ms,
            }
    else:
        return False, "BLOCKED_POST_EXIT_SIGNAL_TIMESTAMP_MISSING", {}

    exit_bar_ms = last_exit_1m_ms or (last_exit_ts_ms // 60_000) * 60_000
    bars_after_exit = max(0, int((effective_1m_ms - exit_bar_ms) // 60_000)) if exit_bar_ms > 0 else 0

    if lobster and abnormal_exit:
        exit_ts_for_check = float(last_exit_ts_ms or last_exit_1m_ms or 0)
        risk_problem = _lobster_risk_exit_cooldown_problem(
            frame_1m, frame_5m, exit_ts_ms=exit_ts_for_check, side=side, quote=quote,
        )
        if risk_problem is not None:
            return False, risk_problem, {
                "target_side": side,
                "last_exit_reason": last_exit_reason,
                "bars_after_exit": bars_after_exit,
            }
    if lobster and side == last_closed_side:
        if is_profit_lock_reason(last_exit_reason):
            exit_ts_for_check = float(last_exit_ts_ms or last_exit_1m_ms or 0)
            retest_problem = _lobster_profit_lock_retest_problem(
                frame_1m, frame_5m, exit_ts_ms=exit_ts_for_check, side=side,
                quote=float(quote or 0.0),
            )
            if retest_problem is not None:
                return False, retest_problem, {
                    "target_side": side,
                    "last_exit_reason": last_exit_reason,
                    "bars_after_exit": bars_after_exit,
                }
        elif bars_after_exit < REENTRY_COOLDOWN_BARS:
            return False, "BLOCKED_LOBSTER_SAME_SIDE_REENTRY_COOLDOWN", {
                "bars_after_exit": bars_after_exit,
                "required_bars": REENTRY_COOLDOWN_BARS,
                "last_exit_reason": last_exit_reason,
            }
        return True, "PERMIT_POST_EXIT_SAME_SIDE_REENTRY", {
            "bars_after_exit": bars_after_exit,
            "last_exit_reason": last_exit_reason,
            "lobster_entry_intent_prevalidated": True,
            "native_5m_candle_shape_veto_disabled": True,
        }
    if lobster and side != last_closed_side:
        from core.services.lobster_5m_policy import lobster_native_5m_kc_state
        frame_attrs = getattr(frame_1m, "attrs", None)
        if isinstance(frame_attrs, dict) and frame_5m is not None:
            frame_attrs.setdefault("df_5m", frame_5m)
        if isinstance(frame_attrs, dict) and frame_15m is not None:
            frame_attrs.setdefault("df_15m", frame_15m)
        resolved_5m = frame_5m if frame_5m is not None else (frame_attrs.get("df_5m") if isinstance(frame_attrs, dict) else None)
        resolved_15m = frame_15m if frame_15m is not None else (frame_attrs.get("df_15m") if isinstance(frame_attrs, dict) else None)
        state = lobster_native_5m_kc_state(resolved_5m)
        if state is not None:
            try:
                from core.indicators.dual_timeframe_provider import DualTimeframeProvider
                trend_15m = DualTimeframeProvider.get_15m_trend(resolved_15m)
                macro_direction = str(
                    trend_15m.get("15m_big_trend") or ""
                ).upper()
                side_direction = "UP" if side == "LONG" else "DOWN"
                opposite_15m = (
                    side == "LONG" and macro_direction in {"DOWN", "BEARISH"}
                ) or (
                    side == "SHORT" and macro_direction in {"UP", "BULLISH"}
                )
                valid_15m = macro_direction in {
                    "UP", "DOWN", "BULLISH", "BEARISH", "RANGE",
                }
                price = float(quote or 0.0)
                if (
                    state.get("direction") == side_direction
                    and valid_15m and not opposite_15m
                    and math.isfinite(price) and price > 0
                ):
                    return True, "PERMIT_LOBSTER_5M_STATE_FLIP", {
                        "last_exit_reason": last_exit_reason,
                        "lobster_5m_state": state,
                        "immediate_flip": lobster_immediate_flip,
                    }
            except (AttributeError, TypeError, ValueError, OverflowError):
                pass
        return False, "BLOCKED_LOBSTER_WAIT_5M_REVERSAL_SETUP", {
            "last_exit_reason": last_exit_reason,
        }

    # 2. 解析 5M / 15M 已收盤結構（只看平倉後形成的完整 5M K 棒）
    from core.services.exits.htf_two_stage_exit import _resolve_5m_15m_metrics
    m5, m15 = _resolve_5m_15m_metrics(frame_1m, frame_5m=frame_5m, frame_15m=frame_15m)
    if m5 is None:
        return False, "BLOCKED_POST_EXIT_5M_DATA_UNAVAILABLE", {}

    bar_5m_ms = 0
    try:
        raw_5m_ts = m5.get("bar_ts")
        if raw_5m_ts is not None:
            ts_f = float(raw_5m_ts)
            bar_5m_ms = int(ts_f * 1000.0 if ts_f < 1e11 else ts_f)
    except Exception:
        bar_5m_ms = 0

    # 若無法從 5M bar_ts 取得，退一步以 effective_1m_ms // 300_000 * 300_000 推算當前已完成的 5M 週期
    if bar_5m_ms <= 0 and effective_1m_ms > 0:
        # 已完成的上一根 5M K 棒開盤時間 = ((effective_1m_ms // 300_000) - 1) * 300_000
        bar_5m_ms = ((effective_1m_ms // 300_000) - 1) * 300_000

    if last_closed_side == "SHORT" and side == "LONG" and not abnormal_exit:
        eligible_exit = _is_normal_automated_exit(last_exit_reason)
        if eligible_exit:
            allowed, confirmation_reason, confirmation_details = (
                evaluate_post_short_close_5m_long_gate(
                    closed_side=last_closed_side,
                    exit_reason=last_exit_reason,
                    exit_timestamp_ms=last_exit_ts_ms,
                    exit_5m_bar_ms=last_exit_5m_ms,
                    frame_1m=frame_1m,
                    frame_5m=frame_5m,
                    quote=quote,
                )
            )
            if allowed:
                return True, confirmation_reason, confirmation_details
            return False, confirmation_reason, confirmation_details

    # 3. 同方向重新進場：嚴禁在 5M 反向動能尚未結束時追單
    if side == last_closed_side:
        if side == "SHORT":
            # SHORT 平倉後，若 5M 正在強力反彈（綠 K 且收於中軌或 MA5 上方，或連兩根反彈抬高），不得追空
            strong_5m_rebound = (
                (m5["close"] > m5["open"] and m5["close"] > m5["mid"])
                or (m5["close"] > m5["open"] and m5["prev_close"] > m5["prev_open"] and m5["close"] > m5["prev_close"])
                or (m5["ma5"] > m5["prev_ma5"] and m5["close"] > m5["ma5"])
            )
            if strong_5m_rebound:
                return False, "BLOCKED_SHORT_CHASE_DURING_5M_REBOUND", {
                    "5m_close": m5["close"], "5m_mid": m5["mid"], "5m_ma5": m5["ma5"],
                }
            # 必須重新出現有效空頭結構（5M 收盤在中軌或 MA5 之下且收黑陰線，或中軌下行且收盤受壓）
            bear_structure_ok = (m5["close"] < m5["open"]) and (m5["close"] <= m5["mid"] or m5["close"] <= m5["ma5"])
            if not bear_structure_ok:
                return False, "BLOCKED_WAIT_5M_BEAR_REENTRY_STRUCTURE", {
                    "5m_close": m5["close"], "5m_open": m5["open"], "5m_mid": m5["mid"],
                }
        else:
            # LONG 平倉後，若 5M 正在強力下跌，不得追多
            strong_5m_drop = (
                (m5["close"] < m5["open"] and m5["close"] < m5["mid"])
                or (m5["close"] < m5["open"] and m5["prev_close"] < m5["prev_open"] and m5["close"] < m5["prev_close"])
                or (m5["ma5"] < m5["prev_ma5"] and m5["close"] < m5["ma5"])
            )
            if strong_5m_drop:
                return False, "BLOCKED_LONG_CHASE_DURING_5M_DROP", {
                    "5m_close": m5["close"], "5m_mid": m5["mid"], "5m_ma5": m5["ma5"],
                }
            bull_structure_ok = (m5["close"] > m5["open"]) and (m5["close"] >= m5["mid"] or m5["close"] >= m5["ma5"])
            if not bull_structure_ok:
                return False, "BLOCKED_WAIT_5M_BULL_REENTRY_STRUCTURE", {
                    "5m_close": m5["close"], "5m_open": m5["open"], "5m_mid": m5["mid"],
                }
        if m15 is None and not lobster:
            return False, "BLOCKED_POST_EXIT_15M_DATA_UNAVAILABLE", {}
        if lobster:
            return True, "PERMIT_POST_EXIT_SAME_SIDE_REENTRY", {
                "bar_5m_ms": bar_5m_ms,
                "last_exit_5m_ms": last_exit_5m_ms,
                "lobster_15m_veto_disabled": True,
            }
        if side == "LONG":
            m15_supports_side = (
                m15["slope_curr"] > 0
                and m15["ma5"] >= m15["prev_ma5"]
                and m15["ma15"] >= m15["prev_ma15"]
                and m15["close"] > m15["mid"]
                and m15["close"] >= m15["ma5"]
            )
        else:
            m15_supports_side = (
                m15["slope_curr"] < 0
                and m15["ma5"] <= m15["prev_ma5"]
                and m15["ma15"] <= m15["prev_ma15"]
                and m15["close"] < m15["mid"]
                and m15["close"] <= m15["ma5"]
            )
        if not m15_supports_side:
            return False, "BLOCKED_POST_EXIT_15M_DIRECTION_UNSUPPORTED", {
                "15m_slope": m15["slope_curr"],
                "15m_close": m15["close"],
                "15m_mid": m15["mid"],
            }
        return True, "PERMIT_POST_EXIT_SAME_SIDE_REENTRY", {
            "bar_5m_ms": bar_5m_ms,
            "last_exit_5m_ms": last_exit_5m_ms,
        }

    # 4. 反手開立相反方向：須 5M 完整收盤確認新結構，且 15M 不再明確強力支持原持倉方向
    # A normal midline/cycle reversal gets a short, symmetric fast-flip window.
    # Risk exits deliberately never enter this path.
    if side != last_closed_side and abnormal_exit and bars_after_exit < REENTRY_COOLDOWN_BARS:
        return False, "BLOCKED_FLIP_FORBIDDEN_AFTER_RISK_EXIT", {
            "bars_after_exit": bars_after_exit,
            "required_cooldown_bars": REENTRY_COOLDOWN_BARS,
            "last_exit_reason": last_exit_reason,
        }
    if side != last_closed_side:
        normal_exit = any(token in last_exit_reason for token in _NORMAL_FLIP_EXIT_TOKENS) and not any(
            token in last_exit_reason for token in _RISK_EXIT_TOKENS
        )
        # current_1m_bar_ms is an opening timestamp; evaluate its close edge.
        age_ms = (effective_1m_ms + 60_000 - last_exit_ts_ms) if last_exit_ts_ms > 0 else 2**63
        if normal_exit and 0 <= age_ms <= 600_000:
            try:
                from core.services.candle_data import closed_entry_candles
                bars = closed_entry_candles(frame_1m)
                if bars is None or len(bars) < 2:
                    raise ValueError("two closed 1m bars required")
                mid = float(m5["mid"])
                close = float(bars.iloc[-1]["close"])
                price = float(quote if quote is not None else close)
                if (side == "LONG" and not (close > mid and price > mid)) or (
                    side == "SHORT" and not (close < mid and price < mid)
                ):
                    return False, "BLOCKED_FLIP_5M_MID_NOT_CROSSED", {"close": close, "m5_mid": mid}
                # Require two meaningful directional closed bodies; doji and tiny bodies fail closed.
                directional = []
                for _, row in bars.iloc[-2:].iterrows():
                    op, cl = float(row["open"]), float(row["close"])
                    atr = float(row.get("atr", 0.0) or 0.0)
                    body = abs(cl - op)
                    threshold = max(atr * 0.05, abs(cl) * 0.00005)
                    directional.append(cl > op and body >= threshold if side == "LONG" else cl < op and body >= threshold)
                if not all(directional):
                    code = "BLOCKED_FLIP_DOJI_OR_SMALL_BODY" if any(
                        abs(float(r["close"]) - float(r["open"])) <= max(float(r.get("atr", 0.0) or 0.0) * 0.05, abs(float(r["close"])) * 0.00005)
                        for _, r in bars.iloc[-2:].iterrows()
                    ) else "BLOCKED_FLIP_1M_MOMENTUM_UNCONFIRMED"
                    return False, code, {"directional_bodies": directional}
                if frame_5m is not None and len(frame_5m):
                    rail = "kc_upper" if side == "LONG" else "kc_lower"
                    if rail in frame_5m.columns:
                        outer = float(frame_5m.iloc[-1][rail])
                        if (side == "LONG" and price >= outer) or (side == "SHORT" and price <= outer):
                            return False, "BLOCKED_FLIP_CHASE_OUTER_KC", {"price": price, "outer_rail": outer}
                # 15m slope is intentionally not a veto; reject only if price remains
                # on the wrong side of its midline (clear macro resistance/support).
                if m15 is not None and ((side == "LONG" and price < float(m15["mid"])) or (side == "SHORT" and price > float(m15["mid"]))):
                    return False, "BLOCKED_FLIP_15M_MIDLINE_PRESSURE", {"price": price, "15m_mid": m15["mid"]}
            except (KeyError, TypeError, ValueError, OverflowError, AttributeError, IndexError):
                return False, "BLOCKED_FLIP_CONFIRMATION_DATA_INVALID", {}
            return True, "PERMIT_POST_EXIT_FAST_FLIP", {
                "flip_age_ms": age_ms, "flip_ttl_ms": 600_000,
                "15m_slope_veto_disabled": True, "closed_1m_momentum_bars": 2,
            }
        # An expired normal-exit ticket uses the ordinary, full 5m/15m gate below.
    if last_exit_5m_ms > 0 and bar_5m_ms <= last_exit_5m_ms:
        return False, "BLOCKED_WAIT_NEW_5M_CANDLE_AFTER_EXIT", {
            "bar_5m_ms": bar_5m_ms,
            "last_exit_5m_ms": last_exit_5m_ms,
        }
    if side == "LONG":
        m5_bull_confirmed = (m5["close"] > m5["open"]) and (m5["close"] > m5["mid"]) and (m5["ma5"] > m5["prev_ma5"])
        if not m5_bull_confirmed:
            return False, "BLOCKED_FLIP_WAIT_5M_BULL_CONFIRM", {
                "5m_close": m5["close"], "5m_mid": m5["mid"], "5m_ma5": m5["ma5"],
            }
        if m15 is not None:
            p15_strong_bear = (
                m15["slope_curr"] < 0
                and m15["ma5"] <= m15["prev_ma5"]
                and m15["ma15"] <= m15["prev_ma15"]
                and m15["close"] < m15["mid"]
                and m15["close"] <= m15["ma5"]
            )
            if p15_strong_bear:
                return False, "BLOCKED_FLIP_15M_STILL_STRONG_BEAR", {}
    else:
        m5_bear_confirmed = (m5["close"] < m5["open"]) and (m5["close"] < m5["mid"]) and (m5["ma5"] < m5["prev_ma5"])
        if not m5_bear_confirmed:
            return False, "BLOCKED_FLIP_WAIT_5M_BEAR_CONFIRM", {
                "5m_close": m5["close"], "5m_mid": m5["mid"], "5m_ma5": m5["ma5"],
            }
        if m15 is not None:
            p15_strong_bull = (
                m15["slope_curr"] > 0
                and m15["ma5"] >= m15["prev_ma5"]
                and m15["ma15"] >= m15["prev_ma15"]
                and m15["close"] > m15["mid"]
                and m15["close"] >= m15["ma5"]
            )
            if p15_strong_bull:
                return False, "BLOCKED_FLIP_15M_STILL_STRONG_BULL", {}

    return True, "PERMIT_POST_EXIT_OPPOSITE_ENTRY", {"bar_5m_ms": bar_5m_ms}

