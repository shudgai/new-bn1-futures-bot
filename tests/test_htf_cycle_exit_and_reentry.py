import asyncio
import time
from types import SimpleNamespace

import pandas as pd

from core.gates.htf_trend_lock import (
    classify_htf_discipline_state,
    htf_cycle_ended_evidence,
    htf_cycle_start_evidence,
    htf_direction,
    validate_htf_entry_trend,
)
from core.gates.true_pivot_gate import close_5m_pivot_authority
from core.services.exits.htf_cycle_exit_gate import evaluate_htf_cycle_ended_exit
from core.gates.unified_pipeline_gates import ExitGate
from core.models.paper_account_tracker import PaperAccountTracker
from core.models.trading_types import (
    IntentType,
    PositionStateMachine,
    PositionStatus,
    Side,
    TradeIntent,
)
from core.paper_account import PaperAccount
from core.services import mtf_kc_state_machine as mtf
from core.services.execution_manager import ExecutionManager
from core.services.paper_dual_trend_policy import (
    paper_entry_problem,
    paper_exit_reason,
    update_wave_direction,
)
from core.services.symbol_runner import _run_step4_dry_run_pipeline


def _make_1m_df(count: int = 30, base: float = 100.0, offset_bars: int = 0) -> pd.DataFrame:
    import time
    start_ms = (int(time.time() // 60) - count + offset_bars) * 60_000
    rows = []
    for i in range(count):
        c = base + i * 0.05
        rows.append({
            "timestamp": start_ms + i * 60_000,
            "open": c - 0.02,
            "high": c + 0.03,
            "low": c - 0.03,
            "close": c,
            "volume": 1000.0,
            "kc_middle": c - 0.01,
            "kc_upper": c + 0.5,
            "kc_lower": c - 0.5,
            "ma3": c,
            "ma5": c,
            "ma15": c - 0.05,
            "atr": 0.05,
            "is_closed": i < count - 1,
        })
    df = pd.DataFrame(rows)
    df.attrs["timeframe_ms"] = 60_000
    return df


def _htf_snapshot(direction: str) -> dict:
    if direction == "BULLISH":
        lines = {
            "upper": (100.3, 100.2, 100.3, 100.4),
            "mid": (99.8, 99.7, 99.8, 99.9),
            "lower": (99.3, 99.2, 99.3, 99.4),
            "ma5": (100.1, 100.0, 100.1, 100.2),
            "ma15": (99.9, 99.8, 99.9, 100.0),
        }
    elif direction == "BEARISH":
        lines = {
            "upper": (100.0, 100.1, 100.0, 99.9),
            "mid": (99.5, 99.6, 99.5, 99.4),
            "lower": (99.0, 99.1, 99.0, 98.9),
            "ma5": (100.1, 100.2, 100.1, 100.0),
            "ma15": (100.3, 100.4, 100.3, 100.2),
        }
    elif direction == "TURN_DOWN":
        lines = {
            "upper": (100.0, 100.1, 100.2, 100.1),
            "mid": (99.5, 99.6, 99.7, 99.6),
            "lower": (99.0, 99.1, 99.2, 99.1),
            "ma5": (100.1, 100.2, 100.3, 100.2),
            "ma15": (100.3, 100.4, 100.5, 100.4),
        }
    elif direction == "BULLISH_CONTINUED":
        lines = {
            "upper": (100.0, 100.1, 100.2, 100.3),
            "mid": (99.5, 99.6, 99.7, 99.8),
            "lower": (99.0, 99.1, 99.2, 99.3),
            "ma5": (100.1, 100.2, 100.3, 100.4),
            "ma15": (99.9, 100.0, 100.1, 100.2),
        }
    else:
        lines = {
            "upper": (100.5, 100.5, 100.5, 100.5),
            "mid": (100.0, 100.0, 100.0, 100.0),
            "lower": (99.5, 99.5, 99.5, 99.5),
            "ma5": (100.1, 100.1, 100.1, 100.1),
            "ma15": (99.9, 99.9, 99.9, 99.9),
        }
    result = {
        "prev_close": 99.9,
        "close": 100.1,
        "open": 99.9,
    }
    for key, values in lines.items():
        alias = key
        result[f"prev3_{alias}"] = values[0]
        result[f"prev2_{alias}"] = values[1]
        result[f"prev_{alias}"] = values[2]
        result[alias] = values[3]
    return result


def _make_flat_htf_frame(timeframe_ms: int) -> pd.DataFrame:
    base_timestamp = int(time.time() * 1000 // timeframe_ms) * timeframe_ms
    rows = []
    for index in range(4):
        close = 100.0
        rows.append({
            "timestamp": base_timestamp - (3 - index) * timeframe_ms,
            "open": close,
            "high": close + 1.0,
            "low": close - 1.0,
            "close": close,
            "kc_upper": close + 1.0,
            "kc_middle": close,
            "kc_lower": close - 1.0,
            "ma5": close,
            "ma15": close,
            "ema40": close,
            "atr": 1.0,
            "is_closed": True,
        })
    frame = pd.DataFrame(rows)
    frame.attrs["timeframe_ms"] = timeframe_ms
    return frame


def _set_macro_location(df: pd.DataFrame, side: str) -> pd.DataFrame:
    row_index = df.index[-2]
    values = (
        {
            "open": 99.4, "high": 99.55, "low": 99.35, "close": 99.5,
            "kc_upper": 101.0, "kc_middle": 100.0, "kc_lower": 99.0,
            "ma5": 99.4, "ma15": 99.2, "atr": 1.0,
        }
        if side == "LONG"
        else {
            "open": 100.6, "high": 100.65, "low": 100.45, "close": 100.5,
            "kc_upper": 101.0, "kc_middle": 100.0, "kc_lower": 99.0,
            "ma5": 100.6, "ma15": 100.8, "atr": 1.0,
        }
    )
    for column, value in values.items():
        df.at[row_index, column] = value
    return df


def _make_5m_true_peak_df() -> pd.DataFrame:
    import time

    last_open = int(time.time() // 300) * 300_000 - 300_000
    bars = [
        (99.5, 100.0, 99.0, 99.8),
        (100.0, 102.0, 99.8, 101.0),
        (100.8, 101.5, 100.2, 100.4),
    ]
    rows = []
    for index, (opened, high, low, close) in enumerate(bars):
        rows.append({
            "timestamp": last_open - (len(bars) - 1 - index) * 300_000,
            "open": opened,
            "high": high,
            "low": low,
            "close": close,
            "kc_middle": 100.0,
            "kc_upper": 101.0,
            "kc_lower": 99.0,
            "ma5": 100.5 if index in (2, 3) else 100.0,
            "ma15": 100.0,
            "atr": 0.4,
            "is_closed": True,
        })
    frame = pd.DataFrame(rows)
    frame.attrs["timeframe_ms"] = 300_000
    return frame


def _make_5m_true_valley_df() -> pd.DataFrame:
    frame = _make_5m_true_peak_df()
    original = frame.copy()
    frame["open"] = 200.0 - original["open"]
    frame["close"] = 200.0 - original["close"]
    frame["high"] = 200.0 - original["low"]
    frame["low"] = 200.0 - original["high"]
    frame["kc_middle"] = 200.0 - original["kc_middle"]
    frame["kc_upper"] = 200.0 - original["kc_lower"]
    frame["kc_lower"] = 200.0 - original["kc_upper"]
    frame["ma5"] = 200.0 - original["ma5"]
    frame["ma15"] = 200.0 - original["ma15"]
    return frame


def _make_directional_5m_frame(side: str) -> pd.DataFrame:
    if side == "SHORT":
        rows = [
            {"open": 100.9, "high": 101.0, "low": 100.6, "close": 100.8, "kc_upper": 101.3, "kc_middle": 100.3, "kc_lower": 99.3, "ma5": 100.3, "ma15": 100.9},
            {"open": 100.8, "high": 100.9, "low": 100.5, "close": 100.7, "kc_upper": 101.2, "kc_middle": 100.2, "kc_lower": 99.2, "ma5": 100.2, "ma15": 100.8},
            {"open": 100.65, "high": 100.7, "low": 100.35, "close": 100.45, "kc_upper": 101.1, "kc_middle": 100.1, "kc_lower": 99.1, "ma5": 100.1, "ma15": 100.7},
        ]
    else:
        rows = [
            {"open": 99.2, "high": 99.5, "low": 99.1, "close": 99.4, "kc_upper": 100.8, "kc_middle": 99.8, "kc_lower": 98.8, "ma5": 99.8, "ma15": 99.7},
            {"open": 99.3, "high": 99.6, "low": 99.2, "close": 99.5, "kc_upper": 100.9, "kc_middle": 99.9, "kc_lower": 98.9, "ma5": 99.9, "ma15": 99.8},
            {"open": 99.3, "high": 99.55, "low": 99.25, "close": 99.5, "kc_upper": 101.0, "kc_middle": 100.0, "kc_lower": 99.0, "ma5": 100.0, "ma15": 99.9},
        ]
    base_timestamp = 1_700_000_000_000
    frame = pd.DataFrame([
        {
            **row,
            "timestamp": base_timestamp + index * 300_000,
            "atr": 1.0,
            "volume": 100.0,
            "is_closed": True,
        }
        for index, row in enumerate(rows)
    ])
    frame.attrs["timeframe_ms"] = 300_000
    return frame


def _make_directional_15m_frame(side: str) -> pd.DataFrame:
    if side == "SHORT":
        rows = [
            {"close": 101.1, "kc_upper": 102.0, "kc_middle": 100.6, "kc_lower": 99.2, "ma5": 101.0, "ma15": 100.9, "ema40": 101.5},
            {"close": 100.7, "kc_upper": 101.9, "kc_middle": 100.5, "kc_lower": 99.1, "ma5": 100.7, "ma15": 100.8, "ema40": 101.4},
        ]
    else:
        rows = [
            {"close": 99.8, "kc_upper": 100.8, "kc_middle": 99.8, "kc_lower": 98.8, "ma5": 99.8, "ma15": 99.9, "ema40": 99.0},
            {"close": 100.0, "kc_upper": 100.9, "kc_middle": 99.9, "kc_lower": 98.9, "ma5": 99.9, "ma15": 100.0, "ema40": 99.1},
        ]
    base_timestamp = 1_700_000_000_000
    frame = pd.DataFrame([
        {
            **row,
            "timestamp": base_timestamp + index * 900_000,
            "open": row["close"] + (0.1 if side == "SHORT" else -0.1),
            "high": row["close"] + 0.2,
            "low": row["close"] - 0.2,
            "atr": 1.0,
            "volume": 100.0,
            "is_closed": True,
        }
        for index, row in enumerate(rows)
    ])
    frame.attrs["timeframe_ms"] = 900_000
    return frame


def test_htf_cycle_exit_waits_for_weak_macro_trend_and_post_entry_5m_pivot():
    from core.services.exits.authorized_position_exit import htf_cycle_exit_block_reason
    df = _make_1m_df()
    position = {
        "side": "LONG",
        "entry_price": 100.0,
        "symbol": "龙虾/USDT",
        "open_timestamp_ms": 1_700_000_000_000,
    }

    # An aligned HTF trend holds; a flat state alone is not an exit.
    df.attrs["htf_trend_summary"] = {
        "5m": _htf_snapshot("BULLISH"),
        "15m": _htf_snapshot("BULLISH"),
    }
    assert htf_direction(df) == "UPTREND"
    assert htf_cycle_ended_evidence(df, "LONG") is None
    assert paper_exit_reason(position, df, 101.0) is None

    df.attrs["htf_trend_summary"] = {
        "5m": _htf_snapshot("FLAT"),
        "15m": _htf_snapshot("FLAT"),
    }
    assert htf_direction(df) == "FLAT"
    flat_ev = htf_cycle_ended_evidence(df, "LONG")
    assert flat_ev is not None
    assert flat_ev["htf_state"] == "STATE_B_FLAT_EXIT"
    assert paper_exit_reason(position, df, 101.0) is None
    exit_ok, exit_reason, _ = evaluate_htf_cycle_ended_exit(position, df)
    assert exit_ok is False
    assert exit_reason == "HTF_CYCLE_ENDED_WAITING_5M_TRUE_PIVOT"

    # A five-line reversal without a 5m true peak still holds.
    df.attrs["htf_trend_summary"] = {
        "5m": _htf_snapshot("TURN_DOWN"),
        "15m": _htf_snapshot("TURN_DOWN"),
    }
    assert htf_cycle_ended_evidence(df, "LONG") is not None
    assert paper_exit_reason(position, df, 101.0) is None

    # A 5m pivot alone cannot close while either macro timeframe still supports the position.
    frame_5m = _make_5m_true_peak_df().iloc[:3].copy()
    frame_5m.attrs["timeframe_ms"] = 300_000
    df.attrs["df_5m"] = frame_5m
    df.attrs["htf_trend_summary"] = {
        "5m": _htf_snapshot("BULLISH"),
        "15m": _htf_snapshot("BULLISH"),
    }
    exit_ok, exit_reason, pivot_details = evaluate_htf_cycle_ended_exit(
        position, df, frame_5m=frame_5m,
    )
    assert exit_ok is False
    assert "HTF_CYCLE_ACTIVE_VETO_EXIT_HTF_CYCLE_UNCHANGED" == exit_reason
    assert pivot_details["gate"] == "VETO_EXIT_HTF_CYCLE_UNCHANGED"
    assert paper_exit_reason(position, df, 101.0) is None

    should_exit, exit_gate_reason, _ = ExitGate.evaluate(
        pos=position,
        market_data={"raw_df": df, "current_price": 101.0, "symbol": "龙虾/USDT"},
    )
    assert should_exit is False  # final ExitGate holds while both HTF cycles remain aligned
    assert exit_gate_reason == "VETO_HOLD"

    # Changing 15m close relative to MA15 does not affect the 5m pivot authority.
    df.attrs["htf_trend_summary"]["15m"]["close"] = (
        df.attrs["htf_trend_summary"]["15m"]["ma15"] - 0.01
    )
    long_break_ok, long_break_reason, _ = close_5m_pivot_authority(
        df, "LONG", position=position, frame_5m=frame_5m,
    )
    assert htf_direction(df) == "UPTREND"
    assert long_break_ok is True
    assert long_break_reason == "EXIT_BY_HTF_5M_TRUE_PEAK"

    # The 5m pivot becomes executable only after both 5m and 15m cycles end.
    df.attrs["htf_trend_summary"] = {
        "5m": _htf_snapshot("BULLISH"),
        "15m": _htf_snapshot("TURN_DOWN"),
    }
    exit_ok, exit_reason, pivot_details = evaluate_htf_cycle_ended_exit(
        position, df, frame_5m=frame_5m,
    )
    assert exit_ok is True
    assert exit_reason == "EXIT_BY_HTF_5M_TRUE_PEAK"
    assert pivot_details["timeframe"] == "5m"
    assert paper_exit_reason(position, df, 101.0) == "EXIT_BY_HTF_5M_TRUE_PEAK"

    short_position = {
        **position,
        "side": "SHORT",
        "open_timestamp_ms": position["open_timestamp_ms"],
    }
    valley_ok, valley_reason, valley_details = close_5m_pivot_authority(
        _make_1m_df(),
        "SHORT",
        position=short_position,
        frame_5m=_make_5m_true_valley_df(),
    )
    assert valley_ok is True
    assert valley_reason == "EXIT_BY_HTF_5M_TRUE_VALLEY"
    assert valley_details["timeframe"] == "5m"

    short_frame = _make_1m_df()
    short_frame.attrs["df_5m"] = _make_5m_true_valley_df()
    short_frame.attrs["htf_trend_summary"] = {
        "5m": _htf_snapshot("BEARISH"),
        "15m": _htf_snapshot("BEARISH"),
    }
    short_hold, short_hold_reason, short_hold_details = close_5m_pivot_authority(
        short_frame,
        "SHORT",
        position=short_position,
        frame_5m=short_frame.attrs["df_5m"],
    )
    assert short_hold is True
    assert short_hold_reason == "EXIT_BY_HTF_5M_TRUE_VALLEY"
    assert short_hold_details["timeframe"] == "5m"

    short_frame.attrs["htf_trend_summary"]["15m"] = _htf_snapshot("BEARISH")
    assert htf_cycle_exit_block_reason(short_position, short_frame) == "VETO_EXIT_HTF_CYCLE_UNCHANGED"

    post_pivot_position = {
        **position,
        "open_timestamp_ms": int(frame_5m.iloc[-1]["timestamp"]) + 300_000,
    }
    before_entry_ok, before_entry_reason, _ = close_5m_pivot_authority(
        df, "LONG", position=post_pivot_position, frame_5m=frame_5m,
    )
    assert before_entry_ok is False
    assert before_entry_reason == "NOT_TRUE_PIVOT_5M_BEFORE_POSITION_ENTRY"

    should_exit, reason, _ = ExitGate.evaluate(
        pos=position,
        market_data={"raw_df": df, "current_price": 101.0, "symbol": "龙虾/USDT"},
    )
    assert should_exit is True
    assert reason == "EXIT_BY_HTF_5M_TRUE_PEAK"

    df.attrs["htf_trend_summary"] = {
        "5m": _htf_snapshot("TURN_DOWN"),
        "15m": _htf_snapshot("TURN_DOWN"),
    }
    assert htf_cycle_ended_evidence(df, "SHORT") is None
    df.attrs["htf_trend_summary"] = {
        "5m": _htf_snapshot("BULLISH"),
        "15m": _htf_snapshot("BULLISH"),
    }
    assert htf_cycle_ended_evidence(df, "SHORT") is not None


def test_automated_close_gate_holds_while_either_macro_timeframe_is_unchanged():
    from core.services.exits.authorized_position_exit import (
        automated_position_exit_allowed,
        htf_cycle_exit_block_reason,
    )
    from core.services.math_execution_gate import validate_exit_at_execution

    symbol = "龙虾/USDT"
    frame = _make_1m_df()
    frame.attrs["htf_trend_summary"] = {
        "5m": _htf_snapshot("BULLISH"),
        "15m": _htf_snapshot("BULLISH"),
    }
    position = {
        "symbol": symbol,
        "side": "LONG",
        "entry_price": 100.0,
        "qty": 1.0,
        "open_timestamp": int(frame.iloc[0]["timestamp"]) / 1000,
    }
    account = SimpleNamespace(
        position_meta={symbol: {}},
        _channel_exit_frames={symbol: frame},
    )

    assert htf_cycle_exit_block_reason(position, frame) == "VETO_EXIT_HTF_CYCLE_UNCHANGED"
    allowed, reason, details = validate_exit_at_execution(
        account, symbol, position, 101.0, "ACTIVE_EXIT_TRUE_PIVOT",
    )
    assert not allowed
    assert reason == "VETO_EXIT_HTF_CYCLE_UNCHANGED"
    assert details["gate"] == reason
    assert not automated_position_exit_allowed(
        symbol, position, {}, "ACTIVE_EXIT_TRUE_PIVOT", 101.0, frame=frame,
    )

    frame.attrs["htf_trend_summary"]["15m"] = _htf_snapshot("TURN_DOWN")
    assert htf_cycle_exit_block_reason(position, frame) == "VETO_EXIT_HTF_CYCLE_UNCHANGED"
    frame.attrs["htf_trend_summary"]["5m"] = _htf_snapshot("TURN_DOWN")
    assert htf_cycle_exit_block_reason(position, frame) is None

    # Explicit manual closes and urgent safety exits bypass this ordinary-exit hold.
    assert validate_exit_at_execution(
        account, symbol, position, 101.0, "手動平倉",
    )[0]


def test_confirmed_5m_pivot_cannot_bypass_aligned_macro_cycle():
    from core.services.exits.authorized_position_exit import (
        UltimateExitGatekeeper,
        swing_exit_authorization,
    )
    from core.services.math_execution_gate import validate_exit_at_execution

    symbol = "龙虾/USDT"
    frame = _make_1m_df()
    # Use the left / peak / confirmation trio; the helper's fourth bar is
    # intentionally beyond that pivot and would invalidate its confirmation.
    frame_5m = _make_5m_true_peak_df().iloc[:3].copy()
    frame.attrs["df_5m"] = frame_5m
    frame.attrs["htf_trend_summary"] = {
        "5m": _htf_snapshot("BULLISH"),
        "15m": _htf_snapshot("BULLISH"),
    }
    position = {
        "symbol": symbol,
        "side": "LONG",
        "entry_price": 100.0,
        "qty": 1.0,
        "open_timestamp_ms": 1_700_000_000_000,
    }
    reason = "EXIT_BY_HTF_5M_TRUE_PEAK"
    account = SimpleNamespace(
        position_meta={symbol: {}},
        _channel_exit_frames={symbol: frame},
    )

    pivot_ok, pivot_reason, _ = close_5m_pivot_authority(
        frame, "LONG", position=position, frame_5m=frame_5m,
    )
    assert pivot_ok and pivot_reason == reason
    assert paper_exit_reason(position, frame, 101.0) is None
    assert swing_exit_authorization(
        account, symbol, position, reason, 101.0, frame,
    ) == (False, "VETO_EXIT_HTF_CYCLE_UNCHANGED")
    assert validate_exit_at_execution(
        account, symbol, position, 101.0, reason,
    )[0] is False
    assert UltimateExitGatekeeper.can_execute_exit(
        symbol, position, {}, reason, 101.0, frame=frame,
    ) is False


def test_paper_entry_uses_core_three_lines_while_htf_validator_remains_separate():
    df = _set_macro_location(_make_1m_df(), "LONG")

    # Pure FLAT on both 5m and 15m -> must NOT enter LONG or SHORT
    df.attrs["htf_trend_summary"] = {
        "5m": _htf_snapshot("FLAT"),
        "15m": _htf_snapshot("FLAT"),
    }
    df.attrs["df_5m"] = _make_flat_htf_frame(300_000)
    df.attrs["df_15m"] = _make_flat_htf_frame(900_000)
    ok_long, reason_long, _ = validate_htf_entry_trend(df, "LONG")
    ok_short, reason_short, _ = validate_htf_entry_trend(df, "SHORT")
    assert ok_long is False
    assert ok_short is False
    assert reason_long.startswith("BLOCKED_HTF_REGIME_CHOP:")
    assert reason_short.startswith("BLOCKED_HTF_REGIME_CHOP:")
    assert paper_entry_problem(df, "LONG", quote=101.4).startswith("BLOCKED_CORE_THREE_LINE_")
    assert paper_entry_problem(df, "SHORT", quote=101.4).startswith("BLOCKED_CORE_THREE_LINE_")

    # Confirmed reversal to BEARISH -> SHORT is permitted, LONG is blocked
    df = _set_macro_location(df, "SHORT")
    df.attrs["htf_trend_summary"] = {
        "5m": _htf_snapshot("BEARISH"),
        "15m": _htf_snapshot("BEARISH"),
    }
    df.attrs["df_5m"] = _make_directional_5m_frame("SHORT")
    df.attrs["df_15m"] = _make_directional_15m_frame("SHORT")
    ok_short_rev, _, _ = validate_htf_entry_trend(df, "SHORT")
    ok_long_rev, _, _ = validate_htf_entry_trend(df, "LONG")
    assert ok_short_rev is True
    assert ok_long_rev is False
    assert htf_cycle_start_evidence(df, "SHORT") is not None

    # An aligned HTF state (BULLISH_CONTINUED) is permitted; HTF uses state, LTF uses trigger.
    df = _set_macro_location(df, "LONG")
    df.attrs["htf_trend_summary"] = {
        "5m": _htf_snapshot("BULLISH_CONTINUED"),
        "15m": _htf_snapshot("BULLISH_CONTINUED"),
    }
    df.attrs["df_5m"] = _make_directional_5m_frame("LONG")
    df.attrs["df_15m"] = _make_directional_15m_frame("LONG")
    ok_continued, reason_continued, _ = validate_htf_entry_trend(df, "LONG")
    assert ok_continued is True
    assert reason_continued == "PERMIT_HTF_TREND_OR_TURN"

    # A valid cycle signal still fails the mandatory macro-candle location veto.
    df = _set_macro_location(df, "SHORT")
    bad_location_idx = df.index[-2]
    df.at[bad_location_idx, "open"] = 100.6
    df.at[bad_location_idx, "high"] = 100.65
    df.at[bad_location_idx, "low"] = 100.1
    df.at[bad_location_idx, "close"] = 100.2
    df.attrs["htf_trend_summary"] = {
        "5m": _htf_snapshot("BEARISH"),
        "15m": _htf_snapshot("BEARISH"),
    }
    df.attrs["df_5m"] = _make_directional_5m_frame("SHORT")
    df.attrs["df_15m"] = _make_directional_15m_frame("SHORT")
    df.attrs["df_5m"].loc[df.attrs["df_5m"].index[-1], [
        "open", "high", "low", "close",
    ]] = [99.7, 99.8, 99.4, 99.5]
    ok_bad_location, reason_bad_location, _ = validate_htf_entry_trend(df, "SHORT")
    assert ok_bad_location is False
    assert reason_bad_location.startswith("BLOCKED_MACRO_CANDLE_STRUCTURE:")


def test_step4_holds_on_5m_pivot_until_15m_cycle_ends(monkeypatch, tmp_path):
    monkeypatch.setattr("core.gateway.order_gateway.is_live_trading_allowed", lambda: False)
    monkeypatch.setattr(
        "core.services.symbol_runner._heal_stale_step4_position",
        lambda *_args, **_kwargs: False,
    )

    df = _make_1m_df()
    df.attrs["htf_trend_summary"] = {
        "5m": _htf_snapshot("TURN_DOWN"),
        "15m": _htf_snapshot("TURN_DOWN"),
    }

    entry_ts_ms = 1_700_000_000_000
    sm = PositionStateMachine(symbol="龙虾/USDT", cooldown_bars_config=0)
    sm.wave_trend_direction = "UPTREND"
    sm.wave_trade_count = 2
    sm.on_entry(
        side=Side.LONG,
        entry_price=100.0,
        qty=10.0,
        leverage=5,
        margin=200.0,
        stop_loss_price=98.0,
        timestamp_ms=entry_ts_ms,
    )

    account = object.__new__(PaperAccount)
    account.balance = 1000.0
    account.positions = {}
    account._step4_entry_in_progress = set()
    account._step4_close_in_progress = set()
    account._paper_cross_entry_locks = {}

    engine = SimpleNamespace(
        account=account,
        persist_state=False,
        funding_rates={},
        open_interest_changes={},
        execution_exchange=None,
        _step4_state_machines={"龙虾/USDT": sm},
        _paper_tracker=PaperAccountTracker(
            log_file_path=str(tmp_path / "paper_trades.jsonl"),
            auto_resume=False,
        ),
    )

    # A five-line reversal without a post-entry 5m pivot must hold.
    asyncio.run(_run_step4_dry_run_pipeline(engine, "龙虾/USDT", df, 101.4))
    assert sm.status == PositionStatus.OPEN
    assert sm.current_position is not None

    df_5m_peak = _make_5m_true_peak_df()
    df.attrs["df_5m"] = df_5m_peak
    df.attrs["htf_trend_summary"] = {
        "5m": _htf_snapshot("BULLISH"),
        "15m": _htf_snapshot("BULLISH"),
    }
    # A 5m pivot cannot close while the 15m trend still supports the position.
    asyncio.run(_run_step4_dry_run_pipeline(engine, "龙虾/USDT", df, 101.4))
    assert sm.status == PositionStatus.OPEN
    assert sm.current_position is not None

    df.attrs["htf_trend_summary"]["15m"] = _htf_snapshot("TURN_DOWN")
    asyncio.run(_run_step4_dry_run_pipeline(engine, "龙虾/USDT", df, 101.4))
    assert sm.status == PositionStatus.NONE
    assert sm.current_position is None


def test_mtf_pipeline_waits_for_5m_true_pivot_on_five_line_reversal(monkeypatch):
    symbol = "龙虾/USDT"
    df_1m = _make_1m_df()
    df_1m.attrs["htf_trend_summary"] = {
        "5m": _htf_snapshot("TURN_DOWN"),
        "15m": _htf_snapshot("TURN_DOWN"),
    }
    position = {
        "side": "LONG",
        "entry_price": 100.0,
        "amount": 1.0,
        "open_timestamp": 1_700_000_000_000,
        "entry_method_authority": mtf.MTF_KC_STATE_MACHINE,
    }
    account = SimpleNamespace(
        positions={symbol: position},
        position_meta={symbol: {"mtf_kc_state_machine": True}},
        entry_filter_last={},
        last_closed_at={},
        save_state=lambda **_kw: None,
    )
    closed_calls = []

    async def fake_close(acc, sym, price, reason, meta=None):
        closed_calls.append((sym, price, reason))
        return False

    monkeypatch.setattr(
        "core.services.exits.abnormal_candle_exit.live_adverse_waterfall_evidence",
        lambda *_args: None,
    )
    monkeypatch.setattr(ExecutionManager, "close_position", staticmethod(fake_close))

    result = asyncio.run(
        ExecutionManager._process_mtf_kc_state_machine(
            symbol=symbol,
            account=account,
            engine_or_account=account,
            frame_1m=df_1m,
            frame_5m=None,
            frame_15m=None,
            quote=101.4,
            position=position,
        )
    )
    assert result["status"] == "HOLD"
    assert len(closed_calls) == 1


def test_mtf_no_priority_trigger_continues_to_htf_hold_gate(monkeypatch):
    symbol = "龙虾/USDT"
    position = {
        "side": "LONG",
        "entry_price": 100.0,
        "open_timestamp": 1_700_000_000_000,
        "entry_method_authority": mtf.MTF_KC_STATE_MACHINE,
    }
    account = SimpleNamespace(
        positions={symbol: position},
        position_meta={symbol: {"entry_method_authority": mtf.MTF_KC_STATE_MACHINE}},
    )
    p3_calls = []

    monkeypatch.setattr(
        "core.services.exits.abnormal_candle_exit.live_adverse_waterfall_evidence",
        lambda *_args: None,
    )

    async def no_priority_exit(*_args, **_kwargs):
        return {
            "status": "HOLD",
            "reason": "PRIORITY_EXIT_NO_TRIGGER",
            "priority": None,
            "success": False,
        }

    monkeypatch.setattr(
        "core.services.exits.priority_exit_manager.evaluate_and_execute_exit",
        no_priority_exit,
    )
    monkeypatch.setattr(
        mtf, "evaluate_htf_kc_state",
        lambda _frame: {
            "valid": True,
            "state": "UPTREND",
            "closed_trend": "UPTREND",
            "normalized_slope": 0.02,
            "kc_middle": 100.0,
            "kc_upper": 110.0,
            "kc_lower": 90.0,
            "atr": 1.0,
            "bar_timestamp": 1_700_000_180_000,
        },
    )
    monkeypatch.setattr(
        "core.gates.p3_midline_exit_gate.p3_midline_exit_evidence",
        lambda *_args, **_kwargs: p3_calls.append(True),
    )

    result = asyncio.run(
        ExecutionManager._process_mtf_kc_state_machine(
            symbol=symbol,
            account=account,
            engine_or_account=account,
            frame_1m=_make_1m_df(),
            frame_5m=None,
            frame_15m=pd.DataFrame(),
            quote=101.0,
            position=position,
        )
    )

    assert p3_calls == [True]
    assert result["status"] == "HOLD"
    assert result["reason"] == "VETO_HTF_TREND_LOCK_OR_P3_NOT_CONFIRMED"


def test_execution_manager_blocks_ordinary_close_without_5m_pivot():
    symbol = "BTC/USDT"
    position = {
        "side": "LONG",
        "entry_price": 100.0,
        "open_timestamp_ms": 1_700_000_000_000,
    }
    close_calls = []

    async def fake_close_position(**kwargs):
        close_calls.append(kwargs)
        return True

    account = SimpleNamespace(
        positions={symbol: position},
        position_meta={},
        close_position=fake_close_position,
    )
    closed = asyncio.run(
        ExecutionManager.close_position(
            account,
            symbol,
            101.0,
            "ORDINARY_STRATEGY_EXIT",
            meta={"raw_df": _make_1m_df()},
        )
    )

    assert closed is False
    assert close_calls == []


def test_confirmed_5m_pivot_allows_priority_profit_lock_with_aligned_htf():
    symbol = "BTC/USDT"
    frame = _make_1m_df()
    frame.attrs["df_5m"] = _make_5m_true_peak_df()
    frame.attrs["htf_trend_summary"] = {
        "5m": _htf_snapshot("BULLISH"),
        "15m": _htf_snapshot("BULLISH"),
    }
    position = {
        "side": "LONG",
        "entry_price": 100.0,
        "open_timestamp_ms": 1_700_000_000_000,
    }
    close_calls = []

    async def fake_close_position(**kwargs):
        close_calls.append(kwargs)
        return True

    account = SimpleNamespace(
        positions={symbol: position},
        position_meta={},
        close_position=fake_close_position,
    )

    profit_lock_closed = asyncio.run(
        ExecutionManager.close_position(
            account,
            symbol,
            101.0,
            "PRIORITY_EXIT_P0_PROFIT_LOCK",
            meta={"raw_df": frame},
        )
    )
    assert profit_lock_closed is True
    assert len(close_calls) == 1

    hard_stop_closed = asyncio.run(
        ExecutionManager.close_position(
            account,
            symbol,
            98.0,
            "HARD_STOP_LOSS",
            meta={"raw_df": frame},
        )
    )
    assert hard_stop_closed is True
    assert len(close_calls) == 2


def test_step4_same_entry_bar_blocks_htf_exit_and_initial_stop(monkeypatch, tmp_path):
    monkeypatch.setattr("core.gateway.order_gateway.is_live_trading_allowed", lambda: False)
    monkeypatch.setattr("core.services.exits.hard_stop_service.POSITION_HARD_STOPS_ENABLED", False)
    monkeypatch.setattr(
        "core.services.symbol_runner._heal_stale_step4_position",
        lambda *_args, **_kwargs: False,
    )
    lock_updates = []
    monkeypatch.setattr(
        "core.services.symbol_runner._update_step4_net_lock",
        lambda *_args, **_kwargs: lock_updates.append(True),
    )
    from core.services.wait_entry_authority import WaitEntryAuthority

    df = _make_1m_df()
    entry_bar_ms = int(df.iloc[-1]["timestamp"])
    df.at[df.index[-1], "open"] = 99.5
    df.at[df.index[-1], "close"] = 99.5
    df.at[df.index[-1], "low"] = 99.4
    df.at[df.index[-1], "high"] = 99.6
    df.attrs["htf_trend_summary"] = {
        "5m": _htf_snapshot("TURN_DOWN"),
        "15m": _htf_snapshot("TURN_DOWN"),
    }

    sm = PositionStateMachine(symbol="龙虾/USDT", cooldown_bars_config=0)
    sm.on_entry(
        side=Side.LONG,
        entry_price=100.0,
        qty=1.0,
        leverage=5.0,
        margin=20.0,
        stop_loss_price=99.8,
        timestamp_ms=entry_bar_ms + 10_000,
        extra={"entry_candle_open_time_ms": entry_bar_ms, "position_id": "same-bar-position"},
    )
    account = object.__new__(PaperAccount)
    account.balance = 100.0
    account.logs = []
    account.save_state = lambda: None
    account.positions = {}
    account._step4_entry_in_progress = set()
    account._step4_close_in_progress = set()
    account._paper_cross_entry_locks = {}
    engine = SimpleNamespace(
        account=account,
        persist_state=False,
        funding_rates={},
        open_interest_changes={},
        execution_exchange=None,
        _step4_state_machines={"龙虾/USDT": sm},
        wait_entry_authority=WaitEntryAuthority(
            state_path=tmp_path / "wait_entry_state.json",
        ),
        _paper_tracker=PaperAccountTracker(
            log_file_path=str(tmp_path / "paper_trades.jsonl"),
            auto_resume=False,
        ),
    )

    # Quote is below the initial stop and HTF has reversed, but the live candle
    # is still the entry candle and its own move is not a black-swan event.
    asyncio.run(_run_step4_dry_run_pipeline(engine, "龙虾/USDT", df, 99.75))
    assert sm.status == PositionStatus.OPEN
    assert sm.current_position is not None
    assert sm.current_position.extra["position_id"] == "same-bar-position"
    assert lock_updates == []

    df.at[df.index[-1], "timestamp"] = entry_bar_ms + 60_000
    df.attrs["htf_trend_summary"] = {
        "5m": _htf_snapshot("BULLISH"),
        "15m": _htf_snapshot("BULLISH"),
    }
    monkeypatch.setattr(
        "core.strategies.kc_ma_oi_meme_strategy.KCMaOIStrategy.evaluate",
        lambda self, strategy_input=None, **kw: TradeIntent(
            intent_type=IntentType.CLOSE_ALL,
            symbol="龙虾/USDT",
            side=Side.LONG,
            price=99.75,
            reason="STOP_LOSS_INITIAL_PRICE",
        ),
    )
    asyncio.run(_run_step4_dry_run_pipeline(engine, "龙虾/USDT", df, 99.75))
    assert sm.status == PositionStatus.OPEN
    assert sm.current_position is not None


def test_wave_trade_count_resets_only_when_htf_direction_changes():
    df = _make_1m_df()
    df.attrs["htf_trend_summary"] = {
        "5m": _htf_snapshot("BULLISH"),
        "15m": _htf_snapshot("BULLISH"),
    }
    sm = PositionStateMachine(symbol="龙虾/USDT", cooldown_bars_config=0)
    sm.wave_trade_count = 2
    sm.wave_trend_direction = "UPTREND"

    # 1m values can fluctuate while the completed HTF direction remains up.
    df.loc[df.index[-2], ["ma5", "ma15", "kc_middle"]] = [100.0, 100.2, 99.9]
    assert update_wave_direction(sm, "UPTREND") is False
    assert sm.wave_trade_count == 2

    assert update_wave_direction(sm, "DOWNTREND") is True
    assert sm.wave_trade_count == 0
    assert sm.wave_trend_direction == "DOWNTREND"


def test_four_state_htf_discipline_classifier_and_state_a_hold():
    df = _make_1m_df()

    # State A: holding LONG while HTF is UPTREND -> strictly hold, ignore LTF pullback/staged lock
    df.attrs["htf_trend_summary"] = {
        "5m": _htf_snapshot("BULLISH_CONTINUED"),
        "15m": _htf_snapshot("BULLISH_CONTINUED"),
    }
    state_a = classify_htf_discipline_state(df, position_side="LONG")
    assert state_a["state"] == "STATE_A"
    assert state_a["action"] == "續抱"
    assert paper_exit_reason({"side": "LONG", "entry_price": 100.0, "leverage": 5}, df, 104.0) is None
    should_exit, reason, meta = ExitGate.evaluate(
        pos={"side": "LONG", "entry_price": 100.0, "symbol": "龙虾/USDT"},
        market_data={"raw_df": df, "current_price": 104.0, "symbol": "龙虾/USDT"},
    )
    assert should_exit is False
    assert meta.get("htf_state") == "STATE_A_HOLD"

    # State B: holding LONG while HTF is FLAT -> close to cash
    df.attrs["htf_trend_summary"] = {
        "5m": _htf_snapshot("FLAT"),
        "15m": _htf_snapshot("FLAT"),
    }
    state_b = classify_htf_discipline_state(df, position_side="LONG")
    assert state_b["state"] == "STATE_B"
    assert state_b["action"] == "先平倉轉為空手觀望"

    # State C: holding LONG while HTF reverses to DOWNTREND -> close and reverse
    df.attrs["htf_trend_summary"] = {
        "5m": _htf_snapshot("BEARISH"),
        "15m": _htf_snapshot("BEARISH"),
    }
    state_c = classify_htf_discipline_state(df, position_side="LONG")
    assert state_c["state"] == "STATE_C"
    assert state_c["action"] == "平倉反手"

    # State D: flat + fresh cycle -> new entry; flat + deep continued trend -> stay flat
    state_d_open = classify_htf_discipline_state(df, position_side=None)
    assert state_d_open["state"] == "STATE_D"
    assert state_d_open["action"] == "新開倉"
    assert state_d_open["target_side"] == "SHORT"

    df.attrs["htf_trend_summary"] = {
        "5m": _htf_snapshot("BULLISH_CONTINUED"),
        "15m": _htf_snapshot("BULLISH_CONTINUED"),
    }
    state_d_wait = classify_htf_discipline_state(df, position_side=None)
    assert state_d_wait["state"] == "STATE_D"
    assert state_d_wait["action"] == "空手觀望"
