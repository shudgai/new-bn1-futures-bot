import pandas as pd

from core.services.paper_dual_trend_policy import (
    paper_core_three_line_direction,
    paper_core_three_line_signal,
    paper_entry_problem,
)
from core.services.paper_entry_guard import paper_entry_precondition


def _core_frame(side: str) -> pd.DataFrame:
    rows = []
    for index in range(17):
        long_side = side == "LONG"
        close = 100.0 + index * 0.1 if long_side else 100.0 - index * 0.1
        middle = close - 0.01 if long_side else close + 0.01
        rows.append({
            "timestamp": 1_700_000_000_000 + index * 60_000,
            "open": close - 0.02 if long_side else close + 0.02,
            "high": close + 0.01 if long_side else close + 0.04,
            "low": close - 0.04 if long_side else close - 0.01,
            "close": close,
            "ma3": close + 0.04 if long_side else close - 0.04,
            "ma5": close + 0.01 if long_side else close - 0.01,
            "ma15": close - 0.04 if long_side else close + 0.04,
            "kc_middle": middle,
            "kc_upper": 102.5 if long_side else 101.5,
            "kc_lower": 98.5 if long_side else 97.5,
            "atr": 0.4,
            "is_closed": index < 16,
        })
    frame = pd.DataFrame(rows)
    frame.attrs["timeframe_ms"] = 60_000
    return frame


def test_paper_core_three_line_entry_is_closed_bar_and_does_not_require_outer_band_turn():
    for side, expected_direction in (("LONG", "UPTREND"), ("SHORT", "DOWNTREND")):
        frame = _core_frame(side)
        frame.attrs["htf_trend_summary"] = {"5m": {"direction": "OPPOSITE"}}

        signal = paper_core_three_line_signal(frame)
        assert signal["target_side"] == side
        assert signal["direction"] == expected_direction
        assert signal["closed_bar"]["timestamp"] == frame.iloc[-2]["timestamp"]
        assert paper_core_three_line_direction(frame) == expected_direction
        assert paper_entry_problem(frame, side, quote=signal["closed_bar"]["close"]) is None

        allowed, reason = paper_entry_precondition(frame)
        assert allowed is True
        assert reason == "AUTHORIZED_NON_CONSOLIDATING_MARKET"

        frame.at[frame.index[-1], "close"] = (
            1.0 if side == "LONG" else 200.0
        )
        assert paper_core_three_line_signal(frame)["target_side"] == side


def test_paper_core_three_line_entry_rejects_flat_middle_and_excessive_deviation():
    flat = _core_frame("LONG")
    flat.loc[flat.index[-7:-1], "kc_middle"] = 101.0
    signal = paper_core_three_line_signal(flat)
    assert signal["reason"] == "BLOCKED_CORE_THREE_LINE_KC_MIDLINE_FLAT"
    assert paper_entry_precondition(flat)[0] is False

    extended = _core_frame("LONG")
    closed_index = extended.index[-2]
    close = float(extended.at[closed_index, "close"])
    extended.at[closed_index - 1, "kc_middle"] = 100.1
    extended.at[closed_index, "kc_middle"] = close / 1.013
    assert paper_core_three_line_signal(extended)["reason"] == (
        "BLOCKED_CORE_THREE_LINE_MIDLINE_DEVIATION"
    )


def test_paper_core_three_line_entry_rejects_extreme_candle_and_live_quote_drift():
    frame = _core_frame("SHORT")
    frame.at[frame.index[-2], "high"] = 101.0
    assert paper_core_three_line_signal(frame)["reason"] == (
        "BLOCKED_CORE_THREE_LINE_EXTREME_CANDLE_RANGE"
    )

    frame = _core_frame("SHORT")
    signal = paper_core_three_line_signal(frame)
    assert signal["target_side"] == "SHORT"
    assert paper_entry_problem(frame, "SHORT", quote=signal["closed_bar"]["kc_middle"]) == (
        "BLOCKED_CORE_THREE_LINE_LIVE_RESISTANCE_LOST"
    )


def test_paper_core_three_line_entry_keeps_macro_bias_and_wick_vetoes():
    within_relaxed_bias = _core_frame("SHORT")
    previous_index = within_relaxed_bias.index[-3]
    closed_index = within_relaxed_bias.index[-2]
    within_relaxed_bias.at[previous_index, "ma15"] = 99.2
    within_relaxed_bias.at[closed_index, "ma15"] = 99.1
    # 1.50x ATR is now within the relaxed 1.80x ATR normal threshold
    assert paper_entry_problem(within_relaxed_bias, "SHORT") is None

    extended = _core_frame("SHORT")
    previous_index = extended.index[-3]
    closed_index = extended.index[-2]
    extended.at[previous_index, "ma15"] = 99.38
    extended.at[closed_index, "ma15"] = 99.30
    assert paper_entry_problem(extended, "SHORT") == (
        "BLOCKED_MACRO_CANDLE_STRUCTURE:VETO_CORE_THREE_LINE_MA15_BIAS: "
        "Bias 2.00x ATR exceeds 1.80x ATR"
    )

    exhausted = _core_frame("SHORT")
    exhausted.at[exhausted.index[-2], "low"] = (
        exhausted.at[exhausted.index[-2], "close"] - 0.05
    )
    assert paper_entry_problem(exhausted, "SHORT") == (
        "BLOCKED_MACRO_CANDLE_STRUCTURE:VETO_CORE_THREE_LINE_SHORT_WICK_EXHAUSTION"
    )
