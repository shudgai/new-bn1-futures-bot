"""100% symmetric LONG/SHORT tests: any-color trend entry, dual KC mid + 3M EMA3, 1.5x wick, 5-step trailing lock, 3M EMA3 reversal exit."""

import pandas as pd
import pytest

from core.services.entry_firewall import final_entry_gate
from core.services.exits.lobster_three_layer_exit import (
    compute_step_lock_tier_and_floor,
    evaluate_lobster_tick_emergency_exit,
)


def _df(rows):
    d = pd.DataFrame(rows)
    d["is_closed"] = True
    return d


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_symmetric_any_color_entry_wick_fee_and_reentry(side):
    s = 1.0 if side == "LONG" else -1.0
    df_3m_ok = _df([
        {"kc_middle": 1.000, "ema3": 1.000, "close": 1.000},
        {"kc_middle": 1.000 + 0.001 * s, "ema3": 1.000 + 0.001 * s, "close": 1.000 + 0.002 * s},
    ])

    # 1) Opposite-color candle (red pullback in LONG / green bounce in SHORT) holding above/below 1M mid & 3M EMA3 -> PERMIT!
    df_opp_color = _df([
        {"open": 1.000, "high": 1.004, "low": 0.996, "close": 1.000 + 0.003 * s, "kc_middle": 1.000, "kc_upper": 1.010, "kc_lower": 0.990, "atr": 0.001},
        {"open": 1.000 + 0.003 * s, "high": 1.000 + 0.0032 * s if s > 0 else 1.000 - 0.0018 * s,
         "low": 1.000 + 0.0018 * s if s > 0 else 1.000 - 0.0032 * s,
         "close": 1.000 + 0.002 * s, "kc_middle": 1.000 + 0.0005 * s, "kc_upper": 1.010, "kc_lower": 0.990, "atr": 0.001},
    ])
    ok, code, _, _ = final_entry_gate(side, df_opp_color, 1.000 + 0.002 * s, closed_3m=df_3m_ok)
    assert ok is True and code == f"PERMIT_TREND_CONT_{side}"

    # 2) Post-profit-lock reentry allowed immediately when 3M EMA3 still aligned
    ok_re, code_re, _, _ = final_entry_gate(
        side, df_opp_color, 1.000 + 0.002 * s, closed_3m=df_3m_ok, last_exit_reason="PROFIT_LOCK_EXIT",
    )
    assert ok_re is True and code_re == f"PERMIT_TREND_REENTRY_{side}"

    # 3) 1.5x reversal wick -> BLOCKED_REVERSAL_WICK
    df_wick = _df([
        {"open": 1.000, "high": 1.004, "low": 0.996, "close": 1.000 + 0.002 * s, "kc_middle": 1.000, "kc_upper": 1.010, "kc_lower": 0.990, "atr": 0.001},
        {"open": 1.000 + 0.0015 * s,
         "high": 1.008 if s > 0 else 1.000 - 0.0015 * s,
         "low": 1.000 + 0.0015 * s if s > 0 else 0.992,
         "close": 1.000 + 0.0020 * s, "kc_middle": 1.000 + 0.0005 * s, "kc_upper": 1.010, "kc_lower": 0.990, "atr": 0.001},
    ])
    ok_w, code_w, _, _ = final_entry_gate(side, df_wick, 1.000 + 0.002 * s, closed_3m=df_3m_ok)
    assert ok_w is False and code_w == "BLOCKED_REVERSAL_WICK"

    # 4) Fee buffer too small -> BLOCKED_FEE_BUFFER
    df_tight = _df([
        {"open": 1.000, "high": 1.003, "low": 0.997, "close": 1.000 + 0.002 * s, "kc_middle": 1.000, "kc_upper": 1.0025, "kc_lower": 0.9975, "atr": 0.001},
        {"open": 1.000 + 0.0015 * s, "high": 1.0022 if s > 0 else 0.9985, "low": 1.0015 if s > 0 else 0.9978,
         "close": 1.000 + 0.002 * s, "kc_middle": 1.000 + 0.0005 * s, "kc_upper": 1.0025, "kc_lower": 0.9975, "atr": 0.001},
    ])
    ok_f, code_f, _, _ = final_entry_gate(side, df_tight, 1.000 + 0.002 * s, closed_3m=df_3m_ok)
    assert ok_f is False and code_f == "BLOCKED_FEE_BUFFER"


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_symmetric_trailing_lock_steps_and_3m_ema3_reversal_exit(side):
    s = 1.0 if side == "LONG" else -1.0
    assert compute_step_lock_tier_and_floor(3.5)[2] == 1.0
    assert compute_step_lock_tier_and_floor(5.5)[2] == 2.0
    assert compute_step_lock_tier_and_floor(7.5)[2] == 4.0
    assert compute_step_lock_tier_and_floor(9.0)[2] == 5.0
    assert compute_step_lock_tier_and_floor(15.0)[2] == 9.0  # 40% drawdown -> 60% retained

    # >10% trailing lock (peak 15% -> floor 9%): current ~8.5% triggers immediate exit
    pos_lock = {
        "side": side, "entry_price": 1.000, "qty": 100.0, "leverage": 5.0,
        "position_uid": f"lk_{side}",
        "extra": {"_peak_roi_pos_key": f"lk_{side}", "peak_net_roi_pct": 15.0},
    }
    df_1m_hold = _df([
        {"open": 1.000, "high": 1.020, "low": 0.980, "close": 1.000 + 0.018 * s, "kc_middle": 1.000},
        {"open": 1.000, "high": 1.020, "low": 0.980, "close": 1.000 + 0.018 * s, "kc_middle": 1.000},
    ])
    ev_lk = evaluate_lobster_tick_emergency_exit(pos_lock, df_1m_hold, None, 1.000 + 0.018 * s)
    assert ev_lk is not None and ev_lk["reason"] == f"EXIT_7TIER_LOCK_T5_{side}" and ev_lk["current_lock_floor_roi"] == 9.0

    # 3M EMA3 still aligned -> HOLD (even on opposite color 1m candle)
    pos_rev = {"side": side, "entry_price": 1.000, "qty": 100.0, "leverage": 5.0, "position_uid": f"rv_{side}", "extra": {}}
    df_3m_aligned = _df([{"ema3": 1.000, "close": 1.000}, {"ema3": 1.000 + 0.001 * s, "close": 1.000 + 0.001 * s}])
    assert evaluate_lobster_tick_emergency_exit(pos_rev, df_1m_hold, df_3m_aligned, 1.000 + 0.001 * s) is None

    # 3M EMA3 turns and 1m close breaks 3M EMA3 -> EXIT_3M_EMA3_REVERSAL_*
    df_3m_turn = _df([{"ema3": 1.000, "close": 1.000}, {"ema3": 1.000 - 0.001 * s, "close": 1.000 - 0.001 * s}])
    df_1m_break = _df([
        {"open": 1.000, "high": 1.005, "low": 0.995, "close": 1.000, "kc_middle": 1.000 - 0.005 * s},
        {"open": 1.000, "high": 1.005, "low": 0.995, "close": 1.000 - 0.002 * s, "kc_middle": 1.000 - 0.005 * s},
    ])
    ev_rv = evaluate_lobster_tick_emergency_exit(pos_rev, df_1m_break, df_3m_turn, 1.000 - 0.002 * s)
    assert ev_rv is not None and ev_rv["reason"] == f"EXIT_3M_EMA3_REVERSAL_{side}"

    # EXIT_1M_TREND_REVERSAL Cond A: 2 consecutive bars closed past 1M KC mid + 1M EMA5 on adverse side (even with 3M aligned!)
    df_1m_cond_a = _df([
        {"open": 1.000, "high": 1.005, "low": 0.995, "close": 1.000 - 0.001 * s, "kc_middle": 1.000, "ema5": 1.000 - 0.0005 * s},
        {"open": 1.000 - 0.001 * s, "high": 1.005, "low": 0.995, "close": 1.000 - 0.0015 * s, "kc_middle": 1.000, "ema5": 1.000 - 0.001 * s},
    ])
    ev_a = evaluate_lobster_tick_emergency_exit(pos_rev, df_1m_cond_a, df_3m_aligned, 1.000 + 0.002 * s)
    assert ev_a is not None and ev_a["reason"] == "EXIT_1M_TREND_REVERSAL" and ev_a["trigger_cond"] == "COND_A_2BAR_MID"

    # EXIT_1M_TREND_REVERSAL Cond B: single adverse body breaks 1M KC mid & 1M EMA5 with net_roe <= +0.5% (even with 3M aligned!)
    df_1m_cond_b = _df([
        {"open": 1.000, "high": 1.005, "low": 0.995, "close": 1.000 + 0.002 * s, "kc_middle": 1.000, "ema5": 1.000 + 0.001 * s},
        {"open": 1.000 + 0.002 * s, "high": 1.005, "low": 0.995, "close": 1.000 - 0.001 * s, "kc_middle": 1.000, "ema5": 1.000 + 0.0005 * s},
    ])
    ev_b = evaluate_lobster_tick_emergency_exit(pos_rev, df_1m_cond_b, df_3m_aligned, 1.000 - 0.0005 * s)
    assert ev_b is not None and ev_b["reason"] == "EXIT_1M_TREND_REVERSAL" and ev_b["trigger_cond"] == "COND_B_BODY_MID_EMA5"
