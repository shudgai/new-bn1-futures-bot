"""Service and symbol scope for the Lobster 5m exit policy."""

import os
import math


LOBSTER_KC_SLOPE_THRESHOLD_ATR = 0.005
LOBSTER_ENTRY_MIN_BODY_ATR = 0.35
LOBSTER_ENTRY_MIN_BODY_RATIO = 0.25


def lobster_5m_policy_enabled(symbol: str) -> bool:
    """Enable by default only for Lobster on the binance-8006 service."""
    from core.symbol_aliases import is_lobster_symbol

    if not is_lobster_symbol(symbol):
        return False
    from core.config import PORT
    if int(PORT) != 8006:
        return False
    configured = os.getenv("LOBSTER_5M_POLICY_ENABLED")
    if configured is not None:
        return configured.strip().lower() in {"1", "true", "yes", "on"}
    return True


def lobster_closed_5m_kc_evidence(frame_5m):
    """Return closed 5m KC direction and turn evidence using the active KC formula."""
    try:
        from core.services.candle_data import closed_entry_candles

        closed = closed_entry_candles(frame_5m)
        required = {"timestamp", "kc_middle", "atr"}
        if len(closed) < 3 or not required.issubset(closed.columns):
            return None
        previous, current = closed.iloc[-2], closed.iloc[-1]
        older = closed.iloc[-3]
        values = [
            float(row[key]) for row in (older, previous, current)
            for key in ("timestamp", "kc_middle", "atr")
        ]
        if not all(math.isfinite(value) and value > 0 for value in values):
            return None
        previous_slope = (
            float(previous["kc_middle"]) - float(older["kc_middle"])
        ) / float(previous["atr"])
        current_slope = (
            float(current["kc_middle"]) - float(previous["kc_middle"])
        ) / float(current["atr"])
        threshold = LOBSTER_KC_SLOPE_THRESHOLD_ATR
        previous_direction = (
            "UP" if previous_slope > threshold else
            "DOWN" if previous_slope < -threshold else "FLAT"
        )
        direction = (
            "UP" if current_slope > threshold else
            "DOWN" if current_slope < -threshold else "FLAT"
        )
        stamp = float(current["timestamp"])
        if stamp < 1e11:
            stamp *= 1000.0
        trend_start_ms = int(stamp)
        if direction in ("UP", "DOWN"):
            desired = 1.0 if direction == "UP" else -1.0
            for index in range(len(closed) - 1, 0, -1):
                row = closed.iloc[index]
                prior_row = closed.iloc[index - 1]
                segment = (
                    float(row["kc_middle"]) - float(prior_row["kc_middle"])
                ) / float(row["atr"])
                if desired * segment <= threshold:
                    break
                start_stamp = float(row["timestamp"])
                trend_start_ms = int(start_stamp * (1000.0 if start_stamp < 1e11 else 1.0))
        return {
            "bar_id": int(stamp),
            "trend_start_bar_id": trend_start_ms,
            "previous_slope_atr": previous_slope,
            "slope_atr": current_slope,
            "previous_direction": previous_direction,
            "direction": direction,
            "kc_middle": float(current["kc_middle"]),
            "kc_upper": float(current["kc_upper"]),
            "kc_lower": float(current["kc_lower"]),
            "atr": float(current["atr"]),
            "turn_up": previous_direction in ("DOWN", "FLAT") and direction == "UP",
            "turn_down": previous_direction in ("UP", "FLAT") and direction == "DOWN",
        }
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, IndexError):
        return None


def evaluate_lobster_5m_dual_track_entry(
    frame_1m, frame_5m, frame_15m, quote, *, quote_timestamp=None,
    reentry_count=0, current_trend_id="",
):
    """Evaluate the symmetric closed-1m / closed-5m Track A and Track B entry."""
    try:
        import pandas as pd
        from core.services.candle_data import closed_entry_candles

        if not isinstance(frame_1m, pd.DataFrame) or frame_1m.empty:
            return None, "BLOCKED_LOBSTER_1M_DATA_UNAVAILABLE", {}
        if not isinstance(frame_5m, pd.DataFrame) or frame_5m.empty:
            return None, "BLOCKED_LOBSTER_5M_DATA_UNAVAILABLE", {}
        if not isinstance(frame_15m, pd.DataFrame) or frame_15m.empty:
            return None, "BLOCKED_LOBSTER_15M_RISK_DATA_UNAVAILABLE", {}
        from core.gates.htf_regime_gate import _lobster_quote_freshness_problem
        quote_problem = _lobster_quote_freshness_problem(quote_timestamp)
        if quote_problem:
            return None, quote_problem, {}
        closed_1m = closed_entry_candles(frame_1m)
        closed_5m = closed_entry_candles(frame_5m)
        if closed_1m.empty or closed_5m.empty:
            return None, "BLOCKED_LOBSTER_CLOSED_CANDLE_DATA_UNAVAILABLE", {}
        candle = closed_1m.iloc[-1]
        evidence_5m = lobster_closed_5m_kc_evidence(frame_5m)
        if evidence_5m is None:
            return None, "BLOCKED_LOBSTER_5M_KC_SLOPE_DATA_INVALID", {}
        required_1m = ("open", "high", "low", "close", "atr", "timestamp")
        values = [float(candle[key]) for key in required_1m]
        if not all(math.isfinite(value) and value > 0 for value in values):
            return None, "BLOCKED_LOBSTER_1M_CANDLE_INVALID", evidence_5m
        opening, high, low, close, atr, bar_id = values
        if low > min(opening, close) or high < max(opening, close) or high <= low:
            return None, "BLOCKED_LOBSTER_1M_CANDLE_INVALID", evidence_5m
        side = "LONG" if close > opening else "SHORT" if close < opening else None
        if side is None:
            midline_direction = evidence_5m["direction"]
            reason = (
                "BLOCKED_LONG_ON_RED_OR_DOJI_CANDLE" if midline_direction == "UP"
                else "BLOCKED_SHORT_ON_GREEN_OR_DOJI_CANDLE" if midline_direction == "DOWN"
                else "BLOCKED_LOBSTER_DOJI_NO_DIRECTION"
            )
            return None, reason, {**evidence_5m, "candle": {
                "open": opening, "close": close, "bar_id": int(bar_id),
            }}
        body = abs(close - opening)
        body_ratio = body / (high - low)
        body_atr = body / atr
        if body_ratio + 1e-12 < LOBSTER_ENTRY_MIN_BODY_RATIO or body_atr + 1e-12 < LOBSTER_ENTRY_MIN_BODY_ATR:
            return None, "BLOCKED_LOBSTER_ENTRY_BODY_TOO_SMALL", {
                **evidence_5m, "candle_bar_id": int(bar_id),
                "body_ratio": body_ratio, "body_atr": body_atr,
                "min_body_ratio": LOBSTER_ENTRY_MIN_BODY_RATIO,
                "min_body_atr": LOBSTER_ENTRY_MIN_BODY_ATR,
            }
        price = float(quote)
        if not math.isfinite(price) or price <= 0:
            return None, "BLOCKED_LOBSTER_EXECUTION_QUOTE_INVALID", evidence_5m
        if (side == "LONG" and price <= opening) or (side == "SHORT" and price >= opening):
            return None, "BLOCKED_LOBSTER_LIVE_PRICE_DIRECTION_MISMATCH", evidence_5m

        try:
            from core.indicators.dual_timeframe_provider import DualTimeframeProvider
            macro = DualTimeframeProvider.get_15m_trend(frame_15m)
            macro_direction = str(macro.get("15m_big_trend") or "RANGE").upper()
        except Exception:
            return None, "BLOCKED_LOBSTER_15M_MACRO_DATA_INVALID", evidence_5m
        if macro_direction == "UNKNOWN":
            return None, "BLOCKED_LOBSTER_15M_MACRO_DATA_INVALID", evidence_5m
        if (side == "LONG" and macro_direction == "DOWN") or (
            side == "SHORT" and macro_direction == "UP"
        ):
            return None, "BLOCKED_LOBSTER_15M_MACRO_RISK_OPPOSES_ENTRY", {
                **evidence_5m, "macro_direction": macro_direction,
            }

        mid = float(evidence_5m["kc_middle"])
        upper = float(evidence_5m["kc_upper"])
        lower = float(evidence_5m["kc_lower"])
        if not (math.isfinite(mid) and lower < mid < upper):
            return None, "BLOCKED_LOBSTER_5M_KC_CHANNEL_INVALID", evidence_5m
        direction = evidence_5m["direction"]
        trend_id = f"LOBSTER_5M_{direction}_{evidence_5m['trend_start_bar_id']}"
        reentries = (
            max(0, int(reentry_count or 0))
            if str(current_trend_id or "") == trend_id else 0
        )
        if side == "LONG":
            if close <= mid or price <= mid:
                return None, "BLOCKED_LOBSTER_LONG_NOT_ABOVE_5M_MID", evidence_5m
            track_a = evidence_5m["turn_up"] and price < upper
            safe_upper = mid + 0.5 * (upper - mid)
            track_b = direction == "UP" and mid <= price <= safe_upper
        else:
            if close >= mid or price >= mid:
                return None, "BLOCKED_LOBSTER_SHORT_NOT_BELOW_5M_MID", evidence_5m
            track_a = evidence_5m["turn_down"] and price > lower
            safe_lower = mid - 0.5 * (mid - lower)
            track_b = direction == "DOWN" and safe_lower <= price <= mid
        if track_a:
            track = "A_TURN"
        elif track_b and reentries < 2:
            track = "B_PULLBACK"
        elif track_b:
            return None, "BLOCKED_TREND_REENTRY_LIMIT", {
                **evidence_5m, "reentry_count": reentries, "macro_direction": macro_direction,
            }
        else:
            return None, "BLOCKED_LOBSTER_NO_DUAL_TRACK_SETUP", evidence_5m
        result = {
            **evidence_5m,
            "side": side,
            "entry_track": track,
            "trend_id": trend_id,
            "signal_id": f"LOBSTER:{trend_id}:{int(bar_id)}:{side}:{track}",
            "candle_bar_id": int(bar_id),
            "candle_open": opening,
            "candle_close": close,
            "candle_color": "GREEN" if side == "LONG" else "RED",
            "body_ratio": body_ratio,
            "body_atr": body_atr,
            "macro_direction": macro_direction,
            "reentry_count": reentries,
        }
        return side, f"LOBSTER_TRACK_{track}_{side}", result
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, IndexError):
        return None, "BLOCKED_LOBSTER_ENTRY_DATA_INVALID", {}


def lobster_close_authority_problem(
    symbol: str, side: str, reason: str, frame_1m, frame_5m=None,
    position=None, current_price=None,
) -> str | None:
    """Final close boundary for closed-5m turns, approved V2 lock, or hard stop."""
    if not lobster_5m_policy_enabled(symbol):
        return None
    reason_upper = str(reason or "").upper()
    if "MANUAL" in reason_upper or "手動" in str(reason or ""):
        return None
    if any(token in reason_upper for token in ("HARD_STOP", "INITIAL_STOP", "STOP_LOSS")):
        return None
    if reason_upper in {
        "EXIT_BY_NET_ROE_PROFIT_LOCK",
        "EXIT_BY_LOBSTER_2ATR_CIRCUIT_BREAKER",
        "EXIT_BY_LOBSTER_3ATR_BLACK_SWAN_CIRCUIT_BREAKER",
    }:
        try:
            position_data = dict(position) if isinstance(position, dict) else vars(position)
            if reason_upper == "EXIT_BY_NET_ROE_PROFIT_LOCK":
                from core.services.exits.net_roe_profit_lock import evaluate_net_roe_profit_lock
                allowed, authorized_reason, _evidence = evaluate_net_roe_profit_lock(
                    position_data, float(current_price), side,
                )
            else:
                authorized_reason, data_problem, _evidence = evaluate_lobster_independent_exit_risk(
                    position, frame_1m, frame_5m, float(current_price),
                )
                allowed = data_problem is None
            if allowed and authorized_reason == reason:
                # Preserve the monotonic V2 lock state for persistence by callers.
                if isinstance(position, dict):
                    position.update(position_data)
                else:
                    for key in ("net_roe_profit_lock_state", "profit_lock_active",
                                "peak_net_roe", "profit_lock_floor", "profit_lock_stage",
                                "last_profit_lock_update"):
                        if key in position_data:
                            setattr(position, key, position_data[key])
                return None
            return "BLOCKED_LOBSTER_NET_ROE_LOCK_NOT_AUTHORIZED"
        except (TypeError, ValueError, OverflowError, AttributeError):
            return "BLOCKED_LOBSTER_NET_ROE_LOCK_DATA_INVALID"
    from core.services.exits.hard_stop_service import (
        is_account_or_market_circuit_breaker_reason,
    )
    if is_account_or_market_circuit_breaker_reason(reason_upper):
        return None
    if any(token in reason_upper for token in (
        "HARD_STOP", "HARD_SL", "INITIAL_STOP", "STOP_LOSS",
    )):
        return "BLOCKED_POSITION_HARD_STOP_DISABLED"
    if reason_upper not in LOBSTER_TREND_EXIT_REASONS:
        return "BLOCKED_LOBSTER_CLOSE_REQUIRES_5M_MIDLINE_REVERSAL"
    side = str(side or "").upper()
    if side not in {"LONG", "SHORT"} or frame_1m is None or getattr(frame_1m, "empty", True):
        return "BLOCKED_LOBSTER_MIDLINE_EXIT_DATA_UNAVAILABLE"
    attrs = getattr(frame_1m, "attrs", {}) or {}
    if frame_5m is None and isinstance(attrs, dict):
        frame_5m = attrs.get("df_5m")
    evidence = lobster_closed_5m_kc_evidence(frame_5m)
    if evidence is None:
        return "BLOCKED_LOBSTER_MIDLINE_EXIT_DATA_UNAVAILABLE"
    if isinstance(position, dict):
        opened = position.get("open_timestamp_ms") or position.get("open_timestamp") or 0
    else:
        opened = getattr(position, "open_timestamp_ms", 0) or getattr(position, "open_timestamp", 0)
    try:
        opened = float(opened)
        opened = opened * 1000 if 0 < opened < 1e11 else opened
    except (TypeError, ValueError, OverflowError):
        opened = 0
    if opened <= 0 or evidence["bar_id"] < (int(opened // 300_000) * 300_000) + 300_000:
        return "BLOCKED_LOBSTER_MIDLINE_EXIT_BEFORE_POST_ENTRY_CLOSE"
    reversed_for_position = evidence["turn_down"] if side == "LONG" else evidence["turn_up"]
    return None if reversed_for_position else (
        "BLOCKED_LOBSTER_M5_MIDLINE_DIRECTION_UNCHANGED"
    )


def evaluate_lobster_independent_exit_risk(
    position, frame_1m, frame_5m, executable_price: float,
):
    """Return independently authorized LOBSTER exits and updated Net ROE V2 state."""
    try:
        from core.services.candle_data import closed_entry_candles

        data = position.to_dict() if callable(getattr(position, "to_dict", None)) else dict(position)
        extra = data.get("extra") if isinstance(data.get("extra"), dict) else {}
        side = str(data.get("side") or "").upper()
        entry = float(data.get("entry_price") or 0.0)
        qty = float(data.get("qty", data.get("quantity", 0.0)) or 0.0)
        price = float(executable_price)
        entry_atr = float(extra.get("entry_atr") or data.get("entry_atr") or 0.0)
        if (
            side not in {"LONG", "SHORT"}
            or not all(math.isfinite(value) and value > 0 for value in (entry, qty, price, entry_atr))
        ):
            return None, "BLOCKED_LOBSTER_RISK_DATA_INVALID", {}

        adverse = entry - price if side == "LONG" else price - entry
        if adverse >= 2.0 * entry_atr:
            return "EXIT_BY_LOBSTER_2ATR_CIRCUIT_BREAKER", None, {
                "entry_reference": entry, "executable_price": price,
                "adverse_move": adverse, "entry_atr": entry_atr,
                "threshold_atr": 2.0,
            }

        closed_1m = closed_entry_candles(frame_1m)
        closed_5m = closed_entry_candles(frame_5m)
        if not closed_1m.empty and not closed_5m.empty:
            one, five = closed_1m.iloc[-1], closed_5m.iloc[-1]
            op, close = float(one["open"]), float(one["close"])
            atr = float(one["atr"])
            upper, lower = float(five["kc_upper"]), float(five["kc_lower"])
            valid = all(math.isfinite(v) and v > 0 for v in (op, close, atr, upper, lower))
            if valid:
                black_swan = (
                    side == "LONG" and close < op and op - close >= 3.0 * atr
                    and close < lower and price < lower
                ) or (
                    side == "SHORT" and close > op and close - op >= 3.0 * atr
                    and close > upper and price > upper
                )
                if black_swan:
                    return "EXIT_BY_LOBSTER_3ATR_BLACK_SWAN_CIRCUIT_BREAKER", None, {
                        "candle_body": abs(close - op), "atr": atr,
                        "close": close, "kc_upper": upper, "kc_lower": lower,
                    }

        from core.services.exits.net_roe_profit_lock import evaluate_net_roe_profit_lock

        should_exit, reason, lock = evaluate_net_roe_profit_lock(data, price, side)
        state_keys = (
            "net_roe_profit_lock_state", "profit_lock_active", "peak_net_roe",
            "profit_lock_floor", "profit_lock_stage", "last_profit_lock_update",
        )
        state = {key: data[key] for key in state_keys if key in data}
        if isinstance(data.get("extra"), dict):
            state["net_roe_profit_lock_state"] = data["extra"].get(
                "net_roe_profit_lock_state", state.get("net_roe_profit_lock_state"),
            )
        return (reason if should_exit else None), None, {
            "lock": lock, "state": state,
        }
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, IndexError):
        return None, "BLOCKED_LOBSTER_RISK_DATA_INVALID", {}
        entry_color = str(extra.get("lobster_entry_candle_color") or "").upper()
        entry_high = float(extra.get("lobster_entry_candle_high") or 0.0)
        entry_low = float(extra.get("lobster_entry_candle_low") or 0.0)
        inverse_entry = (side == "LONG" and entry_color == "RED") or (
            side == "SHORT" and entry_color == "GREEN"
        )
        from core.services.exits.hard_stop_service import POSITION_HARD_STOPS_ENABLED
        if POSITION_HARD_STOPS_ENABLED and inverse_entry and (
            (side == "LONG" and entry_low > 0 and price < entry_low)
            or (side == "SHORT" and entry_high > 0 and price > entry_high)
        ):
            return "EXIT_BY_LOBSTER_ENTRY_CANDLE_HARD_STOP", None, {
                "entry_candle_color": entry_color,
                "entry_candle_high": entry_high,
                "entry_candle_low": entry_low,
                "executable_price": price,
            }

        stored_body = 0.0
        mid = float("nan")
        stored_open = stored_close = 0.0
