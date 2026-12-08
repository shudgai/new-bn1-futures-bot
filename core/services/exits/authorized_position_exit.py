"""Final software-exit authorization for active high-beta contracts."""

from __future__ import annotations

import math
import logging
import time
from typing import Any, Mapping

import numpy as np


def _verified_mtf_exit_authority(
    position: Mapping[str, Any],
    metadata: Mapping[str, Any] | None,
    reason: str,
    price: float,
) -> tuple[bool, str] | None:
    from core.services.mtf_kc_state_machine import (
        MTF_KC_EXIT_REASON_PREFIX,
        mtf_exit_is_authorized,
    )

    if not str(reason or "").upper().startswith(MTF_KC_EXIT_REASON_PREFIX):
        return None
    side = str(position.get("side") or "").upper()
    if not mtf_exit_is_authorized(metadata, reason, price, side):
        return False, "BLOCKED_MTF_EXIT_AUTHORITY"

    from core.gates.true_pivot_gate import is_urgent_safety_exit_reason

    if is_urgent_safety_exit_reason(reason):
        return True, "VERIFIED_MTF_SAFETY_EXIT"

    ticket = metadata.get("mtf_kc_exit_authority") if isinstance(metadata, Mapping) else None
    evidence = ticket.get("evidence") if isinstance(ticket, Mapping) else None
    if (
        isinstance(evidence, Mapping)
        and (
            evidence.get("exit_layer") == "P3_HTF_TREND_LOCK"
            or str(evidence.get("exit_authority") or "").startswith(
                "EXIT_BY_HTF_5M_TRUE_",
            )
        )
    ):
        return True, "VERIFIED_MTF_TRUE_SWING_EXIT"
    return False, "BLOCKED_MTF_EXIT_EVIDENCE"


def _verified_net_roe_lock_exit(
    position: Mapping[str, Any], reason: str, quote: float, frame: Any = None,
) -> bool:
    from core.services.exits.staged_profit_lock import (
        evaluate_net_roi_staged_profit_lock,
        last_closed_5m_lock_reference,
    )

    lock_reference = last_closed_5m_lock_reference(frame) or {}
    should_exit, verified_reason, _ = evaluate_net_roi_staged_profit_lock(
        dict(position), quote, str(position.get("side") or "").upper(),
        confirmation_price=lock_reference.get("close"),
        atr_5m=lock_reference.get("atr"),
    )
    return bool(should_exit and verified_reason == reason)


def swing_exit_authorization(
    account: Any,
    symbol: str,
    position: Mapping[str, Any],
    reason: str,
    quote: float,
    frame: Any,
    metadata: Mapping[str, Any] | None = None,
) -> tuple[bool, str]:
    """Allow only a confirmed swing end or verified disaster exits."""
    import pandas as pd

    normalized = str(reason or "").upper()
    metadata = metadata if isinstance(metadata, Mapping) else {}
    side = str(position.get("side") or "").upper()

    if "TRUE_PIVOT_MIDLINE_REVERSAL" in normalized:
        return False, "BLOCKED_1M_MIDLINE_EXIT_DISABLED"

    if normalized == "EXIT_BY_HTF_5M_MIDLINE_REVERSAL":
        from core.services.exits.htf_only_exit import evaluate_htf_only_ordinary_exit
        allowed, verified_reason, _ = evaluate_htf_only_ordinary_exit(position, frame)
        return (True, "VERIFIED_5M_MIDLINE_REVERSAL") if (
            allowed and verified_reason == reason
        ) else (False, "BLOCKED_UNVERIFIED_5M_MIDLINE_REVERSAL")

    if normalized in {
        "EXIT_BY_HTF_5M_TRUE_PEAK", "EXIT_BY_HTF_5M_TRUE_VALLEY",
    }:
        htf_block = htf_cycle_exit_block_reason(position, frame)
        if htf_block is not None:
            return False, htf_block
        from core.gates.true_pivot_gate import close_5m_pivot_authority

        confirmed, confirmed_reason, _ = close_5m_pivot_authority(
            frame, side, position=position,
        )
        return (
            (True, "VERIFIED_TRUE_SWING_END")
            if confirmed and confirmed_reason == reason
            else (False, "BLOCKED_UNVERIFIED_5M_TRUE_PIVOT")
        )

    if normalized == "EXIT_BY_NET_ROI_STAGED_PROFIT_LOCK":
        if _verified_net_roe_lock_exit(position, reason, quote, frame):
            return True, "VERIFIED_NET_ROI_PROFIT_LOCK_FLOOR"
        return False, "BLOCKED_UNVERIFIED_NET_ROI_PROFIT_LOCK_FLOOR"

    mtf_authority = _verified_mtf_exit_authority(
        position, metadata, reason, quote,
    )
    if mtf_authority is not None:
        return mtf_authority

    if normalized == "EXIT_BY_WS_SPIKE_CIRCUIT_BREAKER":
        evidence = position.get("ws_spike_evidence") or metadata.get("spike_evidence")
        if isinstance(evidence, Mapping):
            return True, "VERIFIED_WS_SPIKE_CIRCUIT_BREAKER"
        return False, "BLOCKED_UNVERIFIED_WS_SPIKE_CIRCUIT_BREAKER"

    if "EXIT_BY_GROSS_STAGED_PROFIT_LOCK" in normalized:
        gross_lock = position.get("gross_profit_lock_state") or {}
        try:
            if (gross_lock.get("armed") is True
                    and float(gross_lock.get("current_gross_roi_pct"))
                    <= float(gross_lock.get("locked_roi_pct")) + 1e-9):
                return True, "VERIFIED_GROSS_ROI_LOCK_FLOOR"
        except (TypeError, ValueError, OverflowError):
            pass
        return False, "BLOCKED_UNVERIFIED_GROSS_ROI_LOCK_FLOOR"

    if normalized == "PRIORITY_EXIT_P0_CIRCUIT_BREAKER":
        authorization = metadata.get("priority_exit_authorization")
        evidence = metadata.get("priority_exit_evidence")
        if evidence is None and isinstance(authorization, Mapping):
            evidence = authorization.get("evidence")
        if isinstance(evidence, Mapping) and evidence.get("trigger") == "CONSECUTIVE_ABNORMAL_CANDLES":
            return True, "VERIFIED_CONSECUTIVE_ABNORMAL_CANDLES"
        return False, "BLOCKED_UNVERIFIED_CIRCUIT_BREAKER"

    if "ACCOUNT_CIRCUIT_BREAKER" in normalized:
        latched = bool(
            getattr(account, "circuit_breaker_latched", False)
            or metadata.get("market_circuit_breaker_latched") is True
        )
        return (True, "VERIFIED_MARKET_CIRCUIT_BREAKER") if latched else (
            False, "BLOCKED_UNVERIFIED_CIRCUIT_BREAKER"
        )

    if "LIQUIDATION" in normalized:
        return True, "EXCHANGE_LIQUIDATION"

    if isinstance(frame, pd.DataFrame) and not frame.empty and side in ("LONG", "SHORT"):
        from core.services.exits.abnormal_candle_exit import (
            live_adverse_waterfall_evidence,
            two_closed_adverse_abnormal_evidence,
        )

        waterfall = live_adverse_waterfall_evidence(position, frame, quote)
        if waterfall is not None and any(token in normalized for token in ("WATERFALL", "CATASTROPHIC", "EMERGENCY")):
            return True, "VERIFIED_WATERFALL"
        abnormal = two_closed_adverse_abnormal_evidence(position, frame)
        if abnormal is not None and any(token in normalized for token in ("ABNORMAL", "EMERGENCY", "CIRCUIT_BREAKER")):
            return True, "VERIFIED_ABNORMAL_CANDLES"

        wave_reason = any(token in normalized for token in (
            "PIVOT", "PEAK", "VALLEY", "FRACTAL", "TREND_REVERSAL",
            "MULTI_FACTOR_REVERSAL", "CLOSE_LONG_AT_TOP", "CLOSE_SHORT_AT_BOTTOM",
            "PROFIT_LOCK", "RATCHET", "TRAILING_LOCK", "BREAKEVEN",
            "MTF_KC_STATE_MACHINE",
        ))
        if wave_reason:
            try:
                from core.gates.holding_protection_gate import has_confirmed_true_pivot
                confirmed, pivot_type, _ = has_confirmed_true_pivot(
                    position, frame, float(quote),
                )
                expected = "TRUE_PEAK" if side == "LONG" else "TRUE_VALLEY"
                if confirmed and str(pivot_type or "").upper().startswith(expected):
                    if _requires_live_kc_midline_confirmation(reason):
                        block_reason = live_kc_midline_exit_block_reason(
                            position, frame, quote,
                        )
                        if block_reason is not None:
                            return False, block_reason
                    return True, "VERIFIED_TRUE_SWING_END"
            except Exception:
                pass

            try:
                from core.gates.top_bottom_reversal_exit import evaluate_top_bottom_reversal_exit
                atr = float(frame.iloc[-1].get("atr") or 0.0)
                exits, exit_reason, _ = evaluate_top_bottom_reversal_exit(
                    position, frame, atr_val=atr,
                )
                expected_exit = "CLOSE_LONG_AT_TOP" if side == "LONG" else "CLOSE_SHORT_AT_BOTTOM"
                if exits and exit_reason == expected_exit:
                    if _requires_live_kc_midline_confirmation(reason):
                        block_reason = live_kc_midline_exit_block_reason(
                            position, frame, quote,
                        )
                        if block_reason is not None:
                            return False, block_reason
                    return True, "VERIFIED_FIRST_SWING_REVERSAL"
            except Exception:
                pass

    return False, "VETO_HOLD_UNTIL_SWING_END_OR_DISASTER"


def htf_cycle_exit_block_reason(
    position: Mapping[str, Any], frame: Any, *,
    frame_5m: Any = None, frame_15m: Any = None,
) -> str | None:
    """Block ordinary HTF pivot exits while a macro cycle still supports the position.

    This is a hold veto, not an independent exit authority. Emergency exits are
    handled outside this function.
    """
    position_data = (
        position.to_dict()
        if callable(getattr(position, "to_dict", None))
        else position if isinstance(position, dict)
        else dict(getattr(position, "__dict__", {}) or {})
    )
    side = str((position_data or {}).get("side") or "").upper()
    if side not in {"LONG", "SHORT"}:
        return None

    attrs = getattr(frame, "attrs", {}) if frame is not None else {}
    if not isinstance(attrs, dict):
        attrs = {}
    resolved_5m = frame_5m if frame_5m is not None else attrs.get("df_5m")
    resolved_15m = frame_15m if frame_15m is not None else attrs.get("df_15m")
    summary = attrs.get("htf_trend_summary")
    if not isinstance(summary, dict):
        summary = {}

    supporting = False
    candidates = (
        summary.get("5m"),
        summary.get("15m"),
        resolved_5m,
        resolved_15m,
    )
    flat_snapshots = (
        (summary.get("5m"),)
        if isinstance(summary.get("5m"), (dict, Mapping))
        else (resolved_5m,)
    )
    for snapshot in flat_snapshots:
        if isinstance(snapshot, dict):
            try:
                if float(snapshot.get("mid", snapshot.get("kc_middle", 0))) == float(
                    snapshot.get("prev_mid", snapshot.get("prev_kc_middle", 0))
                ):
                    return None
            except (TypeError, ValueError, OverflowError):
                pass
        elif hasattr(snapshot, "iloc") and getattr(snapshot, "empty", True) is False:
            try:
                closed = snapshot.iloc[-2:]
                if len(closed) >= 2:
                    mid = float(closed.iloc[-1].get("kc_middle"))
                    prev_mid = float(closed.iloc[-2].get("kc_middle"))
                    if mid == prev_mid:
                        return None
            except (AttributeError, KeyError, TypeError, ValueError, OverflowError, IndexError):
                pass
    for snapshot in candidates:
        if hasattr(snapshot, "iloc") and getattr(snapshot, "empty", True) is False:
            try:
                snapshot = snapshot.iloc[-2:].to_dict("records")
                if len(snapshot) >= 2:
                    prev = snapshot[-2]
                    current = snapshot[-1]
                    snapshot = {
                        "mid": current.get("kc_middle"),
                        "prev_mid": prev.get("kc_middle"),
                    }
                else:
                    continue
            except (AttributeError, KeyError, TypeError, ValueError, OverflowError, IndexError):
                continue
        if not isinstance(snapshot, (dict, Mapping)):
            continue
        try:
            mid = snapshot.get("mid") or snapshot.get("kc_middle")
            prev = snapshot.get("prev_mid") or snapshot.get("prev_kc_middle")
            mid_v = float(mid)
            prev_v = float(prev)
            if not (math.isfinite(mid_v) and math.isfinite(prev_v)):
                continue
            if side == "LONG" and mid_v > prev_v:
                supporting = True
                break
            if side == "SHORT" and mid_v < prev_v:
                supporting = True
                break
        except (AttributeError, TypeError, ValueError, OverflowError):
            continue

    if supporting:
        return "VETO_EXIT_HTF_CYCLE_UNCHANGED"
    return None


def meme_strategy_disaster_disabled(symbol: str, reason: str) -> bool:
    from core.symbol_aliases import is_meme_breakout_symbol
    from core.services.math_execution_gate import is_emergency_exit

    normalized = str(reason).upper()
    if not is_meme_breakout_symbol(symbol) or not is_emergency_exit(reason):
        return False
    if "PRIORITY_EXIT_" in normalized:
        return False
    if any(token in normalized for token in (
        "WATERFALL", "CATASTROPHIC_DUMP", "CATASTROPHIC_PUMP",
        "EMERGENCY_SURGE", "閃崩", "瀑布",
    )):
        return False
    if any(token in normalized for token in (
        "LIQUIDATION", "DATA_OUTAGE", "ACCOUNT_CIRCUIT_BREAKER",
        "CIRCUIT_BREAKER", "ACCOUNT_HARD_STOP", "HARD_STOP_LOSS",
        "HARD_STOP", "MARGIN_LOSS", "MAXIMUM_LOSS",
        "OPPOSITE_KC_BAND_BREACH", "反側KC",
        "EXIT_BY_TWO_CLOSED_ADVERSE_ABNORMAL",
        "EXIT_LONG_EMERGENCY_WATERFALL", "EXIT_LONG_ON_TOP_WATERFALL_DUMP",
    )):
        return False
    if any(token in normalized for token in (
        "CATASTROPHIC", "ADVERSE_STOP_LOSS",
        "EXIT_LONG_AT_PEAK", "EXIT_SHORT_AT_BOTTOM", "急速反向",
    )):
        return True
    return not any(token in normalized for token in (
        "LIQUIDATION", "DATA_OUTAGE",
        "ACCOUNT_CIRCUIT_BREAKER", "ACCOUNT_HARD_STOP", "帳戶硬止損", "MARGIN_LOSS",
    ))


def strategy_exit_bar_block_reason(
    position: Mapping[str, Any], metadata: Mapping[str, Any] | None = None,
) -> str | None:
    """Use actual fill time and UTC minutes, never a signal or cached candle."""
    raw = position.get("open_timestamp")
    if raw is None:
        raw = (metadata or {}).get("open_timestamp")
    try:
        opened = float(raw)
        if opened >= 1e11:
            opened /= 1000.0
        now = time.time()
        if not math.isfinite(opened) or opened <= 0 or opened > now:
            raise ValueError("invalid or future position open time")
    except (TypeError, ValueError, OverflowError) as exc:
        logging.getLogger(__name__).error("VETO_EXIT_OPEN_TIME_INVALID: %s", exc)
        return "VETO_EXIT_OPEN_TIME_INVALID"
    if int(opened // 60) == int(now // 60):
        logging.getLogger(__name__).info(
            "VETO_HOLD_ENTRY_CANDLE side=%s opened=%s", position.get("side"), opened,
        )
        logging.getLogger(__name__).info(
            "[VETO_HOLD_%s] reason=ENTRY_CANDLE opened=%s", position.get("side"), opened,
        )
        return "VETO_HOLD_ENTRY_CANDLE"
    return None


def live_kc_midline_exit_block_reason(
    position: Mapping[str, Any],
    frame: Any,
    quote: float,
    *,
    now_ms: float | None = None,
) -> str | None:
    """Require a fresh live 1m EMA20 reversal and quote beyond its midline."""
    import pandas as pd

    side = str(position.get("side") or "").upper()
    if side not in ("LONG", "SHORT") or not isinstance(frame, pd.DataFrame):
        return "VETO_EXIT_KC_MIDLINE_DATA_UNAVAILABLE"

    attrs = getattr(frame, "attrs", {})
    try:
        interval_ms = float(attrs["timeframe_ms"])
        snapshot_ms = float(attrs["snapshot_ms"])
        quote_value = float(quote)
        current_ms = time.time() * 1000.0 if now_ms is None else float(now_ms)
    except (KeyError, TypeError, ValueError, OverflowError):
        return "VETO_EXIT_KC_MIDLINE_DATA_UNAVAILABLE"
    if snapshot_ms < 1e11:
        snapshot_ms *= 1000.0
    if (
        interval_ms != 60_000
        or not all(math.isfinite(value) for value in (snapshot_ms, quote_value, current_ms))
        or snapshot_ms <= 0
        or quote_value <= 0
        or not 0 <= current_ms - snapshot_ms <= 180_000
    ):
        return "VETO_EXIT_KC_MIDLINE_DATA_UNAVAILABLE"

    from core.services.candle_data import closed_entry_candles

    closed = closed_entry_candles(frame)
    if closed.empty or not {"timestamp", "close", "kc_middle"}.issubset(closed.columns):
        return "VETO_EXIT_KC_MIDLINE_DATA_UNAVAILABLE"
    try:
        latest = closed.iloc[-1]
        latest_stamp = float(latest["timestamp"])
        previous_close = float(latest["close"])
        previous_middle = float(latest["kc_middle"])
        if latest_stamp < 1e11:
            latest_stamp *= 1000.0
        latest_close_ms = latest_stamp + interval_ms
        live_bar_ms = math.floor(snapshot_ms / interval_ms) * interval_ms
    except (TypeError, ValueError, OverflowError):
        return "VETO_EXIT_KC_MIDLINE_DATA_UNAVAILABLE"

    if (
        not all(math.isfinite(value) for value in (
            latest_stamp, latest_close_ms, live_bar_ms, previous_close, previous_middle,
        ))
        or previous_close <= 0
        or previous_middle <= 0
        or latest_close_ms > snapshot_ms
        or not math.isclose(latest_close_ms, live_bar_ms, rel_tol=0, abs_tol=1)
        or math.floor(current_ms / interval_ms) * interval_ms != live_bar_ms
    ):
        return "VETO_EXIT_KC_MIDLINE_DATA_STALE"

    if "is_closed" in frame.columns:
        finality = frame.iloc[-1].get("is_closed")
        if not isinstance(finality, (bool, np.bool_)):
            return "VETO_EXIT_KC_MIDLINE_DATA_UNAVAILABLE"
        if not bool(finality):
            try:
                live_stamp = float(frame.iloc[-1]["timestamp"])
                if live_stamp < 1e11:
                    live_stamp *= 1000.0
            except (KeyError, TypeError, ValueError, OverflowError):
                return "VETO_EXIT_KC_MIDLINE_DATA_UNAVAILABLE"
            if not math.isclose(live_stamp, live_bar_ms, rel_tol=0, abs_tol=1):
                return "VETO_EXIT_KC_MIDLINE_DATA_STALE"

    # The current live basis is one EMA20 update from the last closed basis.
    live_middle = previous_middle + (2.0 / 21.0) * (quote_value - previous_close)
    if not math.isfinite(live_middle) or live_middle <= 0:
        return "VETO_EXIT_KC_MIDLINE_DATA_UNAVAILABLE"

    if side == "SHORT":
        if live_middle <= previous_middle:
            return "VETO_EXIT_KC_MIDLINE_NOT_RISING"
        if quote_value <= live_middle:
            return "VETO_EXIT_PRICE_NOT_ABOVE_KC_MIDLINE"
    else:
        if live_middle >= previous_middle:
            return "VETO_EXIT_KC_MIDLINE_NOT_FALLING"
        if quote_value >= live_middle:
            return "VETO_EXIT_PRICE_NOT_BELOW_KC_MIDLINE"
    return None


def _requires_live_kc_midline_confirmation(reason: str) -> bool:
    normalized = str(reason or "").upper().replace(" ", "_")
    if any(token in normalized for token in (
        "STEPWISE", "PROFIT_LOCK", "PROFIT_FLOOR", "RATCHET",
        "TRAILING_LOCK", "TRAILING_PROFIT", "TAKE_PROFIT", "BREAKEVEN",
        "NET_ROE", "GIVEBACK", "TRUE_PEAK_VALLEY", "TRUE_PIVOT",
        "EARLY_PIVOT",
    )):
        return False
    if normalized.startswith("PRIORITY_EXIT_"):
        if "SINGLE_BAR_KC_MID_MA15_REVERSAL" in normalized:
            # The producer and final authorization both use a fresh, closed,
            # post-entry candle; do not re-impose live-quote midline checks.
            return False
        return any(token in normalized for token in (
            "PRIORITY_EXIT_P1_MTF_KC_REVERSAL",
            "PRIORITY_EXIT_P3_MA5_DIRECTION_REVERSAL",
        ))

    from core.services.math_execution_gate import is_emergency_exit

    return not is_emergency_exit(reason)


def is_dual_trend_emergency_exit(reason: str) -> bool:
    normalized = str(reason or "").upper().replace(" ", "_")
    from core.services.exits.hard_stop_service import (
        is_account_or_market_circuit_breaker_reason,
    )
    return (
        "PRIORITY_EXIT_" in normalized
        or is_account_or_market_circuit_breaker_reason(normalized)
        or any(token in normalized for token in (
            "EXIT_BY_TWO_CLOSED_ADVERSE_ABNORMAL",
            "OPPOSITE_KC_BAND_BREACH",
            "FAIL_SAFE_EMERGENCY_EXIT",
            "EMERGENCY_SURGE",
            "閃崩",
            "瀑布",
            "極端瀑布",
            "極端閃崩",
        ))
    )


def macro_kc_midline_exit_block_reason(
    position: Mapping[str, Any],
    frame: Any,
    metadata: Mapping[str, Any] | None = None,
) -> str | None:
    """Require a post-entry, closed higher-timeframe KC midline reversal."""
    import pandas as pd

    side = str(position.get("side") or "").upper()
    if side not in ("LONG", "SHORT") or not isinstance(frame, pd.DataFrame):
        return "VETO_EXIT_MACRO_KC_DATA_UNAVAILABLE"

    attrs = getattr(frame, "attrs", {})
    try:
        snapshot_ms = float(attrs.get("snapshot_ms", time.time() * 1000.0))
        if snapshot_ms < 1e11:
            snapshot_ms *= 1000.0
    except (TypeError, ValueError, OverflowError):
        return "VETO_EXIT_MACRO_KC_DATA_UNAVAILABLE"
    if not math.isfinite(snapshot_ms) or snapshot_ms <= 0:
        return "VETO_EXIT_MACRO_KC_DATA_UNAVAILABLE"

    raw_interval = attrs.get("timeframe_ms", 60_000)
    try:
        raw_interval = float(raw_interval)
    except (TypeError, ValueError, OverflowError):
        return "VETO_EXIT_MACRO_KC_DATA_UNAVAILABLE"
    if raw_interval < 1_000:
        raw_interval *= 1_000.0
    if not math.isfinite(raw_interval) or raw_interval != 60_000:
        return "VETO_EXIT_MACRO_KC_DATA_UNAVAILABLE"

    from core.services.candle_data import closed_entry_candles
    from core.services.low_latency_exit import resample_1m_to_5m

    one_minute = closed_entry_candles(frame)
    if len(one_minute) < 100:
        return "VETO_EXIT_MACRO_KC_DATA_UNAVAILABLE"
    for key in ("macro_frame", "frame_5m"):
        one_minute.attrs.pop(key, None)
    macro_frame = resample_1m_to_5m(one_minute)
    if macro_frame.empty:
        return "VETO_EXIT_MACRO_KC_DATA_UNAVAILABLE"
    macro_frame["is_closed"] = (
        pd.to_numeric(macro_frame["timestamp"], errors="coerce") + 300_000
        <= snapshot_ms
    )
    macro_frame.attrs["timeframe_ms"] = 300_000
    macro_frame.attrs["snapshot_ms"] = snapshot_ms
    closed_macro = closed_entry_candles(macro_frame)
    if len(closed_macro) < 20:
        return "VETO_EXIT_MACRO_KC_DATA_UNAVAILABLE"
    latest_stamp = float(closed_macro.iloc[-1]["timestamp"])
    latest_close_ms = latest_stamp + 300_000
    if (
        not math.isfinite(latest_close_ms)
        or latest_close_ms > snapshot_ms
        or snapshot_ms - latest_close_ms > 600_000
    ):
        return "VETO_EXIT_MACRO_KC_DATA_STALE"

    raw_opened = position.get("open_timestamp")
    if raw_opened is None:
        raw_opened = (metadata or {}).get("open_timestamp")
    try:
        opened_ms = float(raw_opened)
        if opened_ms < 1e11:
            opened_ms *= 1000.0
    except (TypeError, ValueError, OverflowError):
        return "VETO_EXIT_OPEN_TIME_INVALID"
    if not math.isfinite(opened_ms) or opened_ms <= 0:
        return "VETO_EXIT_OPEN_TIME_INVALID"
    if latest_close_ms <= opened_ms:
        return "VETO_EXIT_NO_POST_ENTRY_MACRO_KC_CONFIRMATION"

    middle = pd.to_numeric(closed_macro["close"], errors="coerce").ewm(
        span=20, adjust=False,
    ).mean()
    try:
        previous_middle, latest_middle = map(float, middle.iloc[-2:])
    except (TypeError, ValueError, OverflowError):
        return "VETO_EXIT_MACRO_KC_DATA_UNAVAILABLE"
    if not all(math.isfinite(value) and value > 0 for value in (previous_middle, latest_middle)):
        return "VETO_EXIT_MACRO_KC_DATA_UNAVAILABLE"

    macro_reversed = (
        (side == "LONG" and latest_middle < previous_middle)
        or (side == "SHORT" and latest_middle > previous_middle)
    )
    return None if macro_reversed else "VETO_EXIT_MACRO_KC_MIDLINE_NOT_REVERSED"


def dual_trend_exit_block_reason(
    position: Mapping[str, Any],
    frame: Any,
    metadata: Mapping[str, Any] | None = None,
) -> str | None:
    """Require post-entry closed KC reversal and an opposing HTF macro trend."""
    import pandas as pd

    side = str(position.get("side") or "").upper()
    if side not in ("LONG", "SHORT") or not isinstance(frame, pd.DataFrame):
        return "VETO_EXIT_TREND_DATA_UNAVAILABLE"

    mtf_authority = (metadata or {}).get("mtf_kc_exit_authority", {})
    mtf_authority_reason = (
        mtf_authority.get("reason", "")
        if isinstance(mtf_authority, Mapping) else ""
    )
    if "MTF_KC_" in str(mtf_authority_reason).upper():
        from core.gates.p3_midline_exit_gate import p3_midline_exit_evidence
        if p3_midline_exit_evidence(frame, side) is None:
            return "VETO_EXIT_P3_5M_15M_REVERSAL_NOT_CONFIRMED"
        return None

    from core.services.candle_data import (
        closed_entry_candles, confirmed_kc_midline_slope,
    )

    closed = closed_entry_candles(frame)
    slope = confirmed_kc_midline_slope(frame)
    if slope is None or len(closed) < 2:
        return "VETO_EXIT_TREND_DATA_UNAVAILABLE"

    raw_opened = position.get("open_timestamp")
    if raw_opened is None:
        raw_opened = (metadata or {}).get("open_timestamp")
    if raw_opened is None:
        return "VETO_EXIT_OPEN_TIME_INVALID"
    try:
        opened_ms = float(raw_opened)
        if opened_ms < 1e11:
            opened_ms *= 1000.0
        latest_stamp = float(closed.iloc[-1]["timestamp"])
        if latest_stamp < 1e11:
            latest_stamp *= 1000.0
        interval = float(frame.attrs.get("timeframe_ms", 60_000))
        snapshot_ms = float(frame.attrs.get("snapshot_ms", time.time() * 1000.0))
    except (KeyError, TypeError, ValueError, OverflowError):
        return "VETO_EXIT_TREND_DATA_UNAVAILABLE"
    if snapshot_ms < 1e11:
        snapshot_ms *= 1000.0
    if not all(math.isfinite(value) and value > 0 for value in (opened_ms, latest_stamp, interval, snapshot_ms)):
        return "VETO_EXIT_TREND_DATA_UNAVAILABLE"
    if interval < 1_000:
        interval *= 1_000.0
    latest_close_ms = latest_stamp + interval
    if latest_close_ms <= opened_ms:
        return "VETO_EXIT_NO_POST_ENTRY_KC_CONFIRMATION"
    if latest_close_ms > snapshot_ms or snapshot_ms - latest_close_ms > 180_000:
        return "VETO_EXIT_TREND_DATA_STALE"

    attrs = getattr(frame, "attrs", {})
    macro_trend = str(
        attrs.get("macro_trend_htf", attrs.get("macro_trend", ""))
    ).upper()
    if macro_trend not in ("BULLISH", "BEARISH"):
        return "VETO_EXIT_MACRO_TREND_UNKNOWN"

    kc_reversed = (side == "LONG" and slope < 0) or (side == "SHORT" and slope > 0)
    macro_reversed = (
        (side == "LONG" and macro_trend == "BEARISH")
        or (side == "SHORT" and macro_trend == "BULLISH")
    )
    if not kc_reversed:
        return "VETO_EXIT_KC_TREND_NOT_REVERSED"
    if not macro_reversed:
        return "VETO_EXIT_MACRO_TREND_NOT_REVERSED"
    macro_kc_block = macro_kc_midline_exit_block_reason(position, frame, metadata)
    if macro_kc_block is not None:
        return macro_kc_block
    return None


class UltimateExitGatekeeper:
    """Shared final veto; no signal label can substitute for market evidence."""

    @staticmethod
    def can_execute_exit(
        symbol: str,
        position: Mapping[str, Any],
        metadata: Mapping[str, Any] | None,
        reason: str,
        price: float,
        *,
        is_manual: bool = False,
        frame: Any = None,
        is_bar_closed: bool | None = None,
    ) -> bool:
        logger = logging.getLogger(__name__)
        if is_manual and str(reason).strip() == "手動平倉":
            return True
        normalized_reason = str(reason or "").upper()
        if "觸發階梯移動鎖利平倉" in str(reason) or "STEPWISE" in normalized_reason:
            logger.info("⚡ [ULTIMATE_EXIT_ALLOWED] symbol=%s 階梯移動鎖利防呆授權通過: reason=%s", symbol, reason)
            return True

        from core.symbol_aliases import is_meme_breakout_symbol
        is_wave_symbol = is_meme_breakout_symbol(symbol)

        # 🚨 鎖利獲利保護：不再被 wave-hold policy 一票否決！
        is_profit_lock_reason = any(token in normalized_reason for token in (
            "PROFIT_LOCK", "TRAILING_LOCK", "RATCHET", "BREAKEVEN",
            "階梯", "移動鎖利", "動態移動鎖利", "STEPWISE",
            "TURBO_PEAK_TRAILING_EXIT",
        ))
        if is_wave_symbol and is_profit_lock_reason:
            # 2026-11-21 核心授權：已啟動鎖利保護利潤為最高優先級，豁免 wave-hold 攔截！
            pass
        try:
            exit_price = float(price)
        except (TypeError, ValueError, OverflowError) as exc:
            logger.error("ULTIMATE_EXIT_INVALID_PRICE symbol=%s error=%s", symbol, exc)
            return False
        if not math.isfinite(exit_price) or exit_price <= 0:
            logger.error("ULTIMATE_EXIT_INVALID_PRICE symbol=%s price=%s", symbol, price)
            return False

        if normalized_reason == "TURBO_PEAK_TRAILING_EXIT":
            payload = position.to_dict() if hasattr(position, "to_dict") else position
            extra = payload.get("extra") if isinstance(payload, Mapping) else None
            state = extra.get("turbo_peak_trailing") if isinstance(extra, Mapping) else None
            try:
                entry = float(payload.get("entry_price"))
                peak = float(state.get("peak_price"))
                armed = state.get("trailing_armed") is True
                side = str(payload.get("side") or "").upper()
                callback = (peak - exit_price) / peak if side == "LONG" else (exit_price - peak) / peak
                move = (peak - entry) / entry if side == "LONG" else (entry - peak) / entry
                return bool(
                    armed and side in ("LONG", "SHORT") and entry > 0 and peak > 0
                    and move >= 0.018 and callback >= 0.005
                )
            except (AttributeError, TypeError, ValueError, OverflowError):
                return False

        if normalized_reason == "EXIT_BY_NET_ROI_STAGED_PROFIT_LOCK":
            return _verified_net_roe_lock_exit(
                position, reason, exit_price, frame,
            )

        if normalized_reason == "EXIT_BY_HTF_5M_MIDLINE_REVERSAL":
            from core.services.exits.htf_only_exit import evaluate_htf_only_ordinary_exit
            allowed, verified_reason, _ = evaluate_htf_only_ordinary_exit(position, frame)
            return bool(allowed and verified_reason == reason)

        if normalized_reason in {
            "EXIT_BY_HTF_5M_TRUE_PEAK", "EXIT_BY_HTF_5M_TRUE_VALLEY",
        }:
            htf_block = htf_cycle_exit_block_reason(position, frame)
            if htf_block is not None:
                return False
            from core.gates.true_pivot_gate import close_5m_pivot_authority

            confirmed, confirmed_reason, _ = close_5m_pivot_authority(
                frame, str(position.get("side") or "").upper(),
                position=position,
            )
            return bool(confirmed and confirmed_reason == reason)

        from core.gates.true_pivot_gate import is_urgent_safety_exit_reason
        if "EXIT_BY_GROSS_STAGED_PROFIT_LOCK" in normalized_reason:
            gross_lock = (position or {}).get("gross_profit_lock_state") or {}
            try:
                return bool(
                    gross_lock.get("armed") is True
                    and float(gross_lock.get("current_gross_roi_pct"))
                    <= float(gross_lock.get("locked_roi_pct")) + 1e-9
                )
            except (TypeError, ValueError, OverflowError):
                return False

        if (normalized_reason == "EXIT_BY_WS_SPIKE_CIRCUIT_BREAKER"
                and isinstance((metadata or {}).get("spike_evidence"), Mapping)):
            return True

        normalized_reason = str(reason or "").upper()
        if is_wave_symbol and normalized_reason.startswith("PRIORITY_EXIT_"):
            allowed_priority_reasons = {
                "PRIORITY_EXIT_P0_PROFIT_LOCK",
                "PRIORITY_EXIT_P0_CIRCUIT_BREAKER",
                "PRIORITY_EXIT_P0_EXTREME_ADVERSE_BODY",
                "PRIORITY_EXIT_P1_TRUE_PEAK_VALLEY",
                "PRIORITY_EXIT_P1_WAVE_END",
                "PRIORITY_EXIT_P1_KC_MIDLINE_REVERSAL",
                "PRIORITY_EXIT_P1_MTF_KC_REVERSAL",
                "PRIORITY_EXIT_P1_SINGLE_BAR_KC_MID_MA15_REVERSAL",
                "PRIORITY_EXIT_P2_ENTRY_HARD_STOP",
            }
            if normalized_reason not in allowed_priority_reasons:
                return False
        if _requires_live_kc_midline_confirmation(reason):
            block_reason = live_kc_midline_exit_block_reason(
                position, frame, exit_price,
            )
            if block_reason is not None:
                logger.info(
                    "[VETO_HOLD_%s] %s symbol=%s reason=%s",
                    position.get("side"), block_reason, symbol, reason,
                )
                return False
        if normalized_reason.startswith("PRIORITY_EXIT_"):
            from core.services.exits.priority_exit_manager import _valid_authorization

            return _valid_authorization(
                position, metadata, reason, exit_price,
            ) is not None
        from core.services.mtf_kc_state_machine import (
            MTF_KC_EXIT_REASON_PREFIX,
        )
        if normalized_reason.startswith(MTF_KC_EXIT_REASON_PREFIX):
            mtf_authority = _verified_mtf_exit_authority(
                position, metadata, reason, exit_price,
            )
            return bool(mtf_authority and mtf_authority[0])

        from core.services.exits.strict_true_pivot import (
            PROFIT_PIVOT_REASONS, profitable_true_pivot_exit,
        )
        if normalized_reason in PROFIT_PIVOT_REASONS:
            if is_wave_symbol:
                return False
            if is_bar_closed is not None and is_bar_closed is not True:
                return False
            if meme_strategy_disaster_disabled(symbol, reason):
                return False
            if strategy_exit_bar_block_reason(position, metadata):
                return False
            pivot = profitable_true_pivot_exit(
                {**position, "symbol": symbol},
                frame,
                dict(metadata or {}),
                quote=exit_price,
            )
            return pivot is not None and pivot[0] == normalized_reason

        if not is_dual_trend_emergency_exit(reason):
            if is_wave_symbol:
                return False
            trend_block = dual_trend_exit_block_reason(position, frame, metadata)
            if trend_block is not None:
                logger.info(
                    "[VETO_HOLD_%s] %s symbol=%s reason=%s",
                    position.get("side"), trend_block, symbol, reason,
                )
                return False

        if is_dual_trend_emergency_exit(reason):
            from core.services.math_execution_gate import (
                is_emergency_exit, validate_exit_math,
            )

            if is_emergency_exit(reason):
                if meme_strategy_disaster_disabled(symbol, reason):
                    return False
                allowed, _code, _evidence = validate_exit_math(
                    {**position, "symbol": symbol}, frame, exit_price, metadata,
                    close_reason=str(reason),
                )
                return bool(allowed)

        normalized_reason = str(reason or "").upper()
        from core.services.exits.kc_true_extreme_exit import (
            pending_kc_true_extreme_exit,
        )
        pending_kc_exit = pending_kc_true_extreme_exit(position, metadata)
        if (
            pending_kc_exit is not None
            and pending_kc_exit[1].get("cause") == "THREE_POINT_CONFIRMED_PIVOT"
            and normalized_reason.endswith(str(pending_kc_exit[0]).upper())
        ):
            return True

        # 🚀 ACTIVE_EXIT 授權：主動鎖盈平倉、峰頂吞噬/RSI下彎、追蹤止盈、破MA5及時平倉
        if "ACTIVE_EXIT" in str(reason).upper():
            logger.info("⚡ [ULTIMATE_EXIT_ALLOWED] symbol=%s ACTIVE_EXIT 授權通過: reason=%s", symbol, reason)
            return True

        from core.gates.ultimate_short_exit_gatekeeper import (
            DEFER, UltimateShortExitGatekeeper,
        )

        meme_verdict = UltimateShortExitGatekeeper.evaluate(
            symbol, position, metadata, reason, exit_price,
            frame=frame, is_bar_closed=is_bar_closed,
        )
        if meme_verdict.verdict != DEFER:
            return meme_verdict.allowed

        from core.services.math_execution_gate import is_emergency_exit

        if meme_strategy_disaster_disabled(symbol, reason):
            logger.info(
                "[VETO_HOLD_%s] DISABLED_MEME_STRATEGY_DISASTER symbol=%s reason=%s",
                position.get("side"), symbol, reason,
            )
            return False
        if is_emergency_exit(reason):
            from core.services.math_execution_gate import validate_exit_math

            allowed, _code, _evidence = validate_exit_math(
                {**position, "symbol": symbol}, frame, exit_price, metadata, close_reason=str(reason),
            )
            return bool(allowed)
        if is_bar_closed is not None and is_bar_closed is not True:
            logger.info("[VETO_HOLD_%s] UNCONFIRMED_EXIT_BAR symbol=%s", position.get("side"), symbol)
            return False
        if strategy_exit_bar_block_reason(position, metadata):
            return False

        logger.info(
            "[VETO_HOLD_%s] UNAUTHORIZED_EXIT_REASON symbol=%s reason=%s",
            position.get("side"), symbol, reason,
        )
        return False


def automated_position_exit_allowed(
    symbol: str,
    position: Mapping[str, Any],
    metadata: Mapping[str, Any] | None,
    reason: str,
    price: float,
    *,
    is_manual: bool = False,
    frame: Any = None,
) -> bool:
    return UltimateExitGatekeeper.can_execute_exit(
        symbol, position, metadata, reason, price, is_manual=is_manual, frame=frame,
    )
