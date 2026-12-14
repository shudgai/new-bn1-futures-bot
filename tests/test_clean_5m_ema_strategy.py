"""100% symmetric LONG/SHORT unit tests for final_entry_gate() + 7-tier direct trailing TP + 1M mid/outer break."""

import pandas as pd
import pytest

from core.services.entry_firewall import (
    _NORMAL_OPEN_15M_TS,
    final_entry_gate,
    record_normal_open_15m,
)
from core.services.exits.lobster_three_layer_exit import (
    evaluate_lobster_tick_emergency_exit,
    reset_exit_dynamic_state,
)


def _df1m(rows):
    df = pd.DataFrame(rows)
    df["is_closed"] = True
    return df


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_final_entry_gate_early_doji_meme_expanding_reentry_and_flip(side):
    s = 1.0 if side == "LONG" else -1.0
    sym = f"TEST_FINAL_GATE_{side}"
    _NORMAL_OPEN_15M_TS.pop(sym, None)

    # 1) Early 1M entry (expanding band + MA1/MA3 accelerating -> meme expanding exempt!)
    df_expand = _df1m([
        {"open": 1.000, "high": 1.004, "low": 0.996, "close": 1.000 + 0.001 * s, "kc_middle": 1.000, "kc_upper": 1.004, "kc_lower": 0.996, "ma3": 1.000 + 0.0005 * s},
        {"open": 1.000 + 0.001 * s, "high": 1.008, "low": 0.992, "close": 1.000 + 0.006 * s, "kc_middle": 1.000 + 0.0005 * s, "kc_upper": 1.006, "kc_lower": 0.994, "ma3": 1.000 + 0.002 * s},
    ])
    ok, code, _, meta = final_entry_gate(side, df_expand, 1.000 + 0.006 * s, symbol=sym, now_ts=1000.0)
    assert ok is True
    assert code == f"PERMIT_MEME_EXPANDING_{side}"
    assert meta.get("expanding_exempt") is True

    # 2) Doji continuation (Open == Close, prev bar directional entity, still on favorable side of 1M mid)
    df_doji = _df1m([
        {"open": 1.000, "high": 1.005, "low": 0.995, "close": 1.000 + 0.002 * s, "kc_middle": 1.000, "kc_upper": 1.008, "kc_lower": 0.992, "ma3": 1.000 + 0.001 * s},
        {"open": 1.000 + 0.0025 * s, "high": 1.005, "low": 0.995, "close": 1.000 + 0.0025 * s, "kc_middle": 1.000 + 0.0005 * s, "kc_upper": 1.008, "kc_lower": 0.992, "ma3": 1.000 + 0.0015 * s},
    ])
    ok_d, _, _, _ = final_entry_gate(side, df_doji, 1.000 + 0.0025 * s, symbol=sym, now_ts=1000.0)
    assert ok_d is True

    # 3) Dead-fish narrow channel -> BLOCK_DEAD_FISH_NARROW_CHANNEL
    df_narrow = _df1m([
        {"open": 1.000, "high": 1.001, "low": 0.999, "close": 1.000 + 0.0005 * s, "kc_middle": 1.000, "kc_upper": 1.001, "kc_lower": 0.999, "ma3": 1.000},
        {"open": 1.000 + 0.0005 * s, "high": 1.001, "low": 0.999, "close": 1.000 + 0.0008 * s, "kc_middle": 1.000 + 0.0002 * s, "kc_upper": 1.001, "kc_lower": 0.999, "ma3": 1.000 + 0.0004 * s},
    ])
    ok_n, code_n, _, _ = final_entry_gate(side, df_narrow, 1.000 + 0.0008 * s, symbol=sym, now_ts=1000.0)
    assert ok_n is False and code_n == "BLOCK_DEAD_FISH_NARROW_CHANNEL"

    # 4) Isolated open_count_15m: NORMAL blocked at 2, but PROFIT_LOCK_REENTRY & STRUCTURE_BREAK_FLIP exempt!
    record_normal_open_15m(sym, now_ts=900.0)
    record_normal_open_15m(sym, now_ts=950.0)
    ok_lim, code_lim, _, _ = final_entry_gate(side, df_expand, 1.000 + 0.006 * s, symbol=sym, now_ts=1000.0, entry_mode="NORMAL")
    assert ok_lim is False and code_lim == "BLOCK_OPEN_COUNT_15M_LIMIT"

    ok_re, code_re, _, _ = final_entry_gate(
        side, df_expand, 1.000 + 0.006 * s, symbol=sym, now_ts=1000.0,
        entry_mode="PROFIT_LOCK_REENTRY", last_exit_reason="PROFIT_LOCK_EXIT",
        last_exit_price=1.000 + 0.006 * s, bars_since_last_exit=1, re_entry_count_in_wave=1,
    )
    assert ok_re is True and code_re == f"PERMIT_PROFIT_LOCK_REENTRY_{side}"

    ok_fl, code_fl, _, _ = final_entry_gate(
        side, df_expand, 1.000 + 0.006 * s, symbol=sym, now_ts=1000.0,
        entry_mode="STRUCTURE_BREAK_FLIP",
    )
    assert ok_fl is True

    # 5) Whipsaw 4-bar cooldown
    ok_w, code_w, _, _ = final_entry_gate(
        side, df_expand, 1.000 + 0.006 * s, symbol=sym, now_ts=1000.0,
        entry_mode="STRUCTURE_BREAK_FLIP", whipsaw_cooldown_bars_remaining=4,
    )
    assert ok_w is False and code_w == "BLOCK_WHIPSAW_COOLDOWN_4BARS"

    # 6) 3M EMA3 direction filter (adverse blocks, flat or aligned permits)
    df_3m_adverse = _df1m([
        {"close": 1.000, "ema3": 1.000},
        {"close": 1.000 - 0.002 * s, "ema3": 1.000 - 0.001 * s},
    ])
    ok_3a, code_3a, _, _ = final_entry_gate(
        side, df_expand, 1.000 + 0.006 * s, closed_3m=df_3m_adverse,
        symbol=sym, now_ts=1000.0, entry_mode="STRUCTURE_BREAK_FLIP",
    )
    assert ok_3a is False
    assert code_3a == ("BLOCK_3M_EMA3_BEARISH_PRESSURE" if side == "LONG" else "BLOCK_3M_EMA3_BULLISH_SUPPORT")

    df_3m_flat = _df1m([
        {"close": 1.000, "ema3": 1.000},
        {"close": 1.000, "ema3": 1.000},
    ])
    ok_3f, _, _, _ = final_entry_gate(
        side, df_expand, 1.000 + 0.006 * s, closed_3m=df_3m_flat,
        symbol=sym, now_ts=1000.0, entry_mode="STRUCTURE_BREAK_FLIP",
    )
    assert ok_3f is True


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_7tier_direct_exit_and_1m_mid_cross_no_5m_veto(side):
    s = 1.0 if side == "LONG" else -1.0

    # 1) Tier 1 (3% -> 1%): shared current_lock_floor_roi == 1.0, immediate direct market exit below 1.0%
    pos = {
        "side": side, "entry_price": 1.000, "qty": 100.0, "leverage": 5.0,
        "position_uid": f"t1_{side}",
        "extra": {"_peak_roi_pos_key": f"t1_{side}", "peak_net_roi_pct": 3.5},
    }
    df_hold = _df1m([
        {"open": 1.000, "high": 1.005, "low": 0.995, "close": 1.000 + 0.002 * s, "kc_middle": 1.000, "kc_upper": 1.010, "kc_lower": 0.990, "ma3": 1.000},
        {"open": 1.000, "high": 1.005, "low": 0.995, "close": 1.000 + 0.002 * s, "kc_middle": 1.000, "kc_upper": 1.010, "kc_lower": 0.990, "ma3": 1.000},
    ])
    # current_price gives ~0.5% net ROI (< 1.0% floor)
    ev1 = evaluate_lobster_tick_emergency_exit(pos, df_hold, None, 1.000 + 0.002 * s)
    assert ev1 is not None
    assert ev1["reason"] == f"EXIT_7TIER_LOCK_T1_{side}"
    assert ev1["direct_market_exit"] is True
    assert ev1["current_lock_floor_roi"] == 1.0
    assert pos["extra"]["current_lock_floor_roi"] == 1.0

    # Reset zeroes current_lock_floor_roi
    reset_exit_dynamic_state(pos["extra"])
    assert "current_lock_floor_roi" not in pos["extra"]

    # 2) Exit B(a): Closed-bar 1M KC midline cross (0.08% buffer) + MA1/MA3 cross (NO 5M veto!)
    pos_b = {
        "side": side, "entry_price": 1.000, "qty": 100.0, "leverage": 5.0,
        "position_uid": f"mid_{side}", "extra": {},
    }
    df_mid_break = _df1m([
        {"open": 1.000, "high": 1.005, "low": 0.995, "close": 1.000 + 0.001 * s, "kc_middle": 1.000, "kc_upper": 1.010, "kc_lower": 0.990, "ma3": 1.000},
        {"open": 1.000, "high": 1.005, "low": 0.995, "close": 1.000 - 0.0015 * s, "kc_middle": 1.000 - 0.0002 * s, "kc_upper": 1.010, "kc_lower": 0.990, "ma3": 1.000},
    ])
    ev_mid = evaluate_lobster_tick_emergency_exit(pos_b, df_mid_break, None, 1.000 - 0.0015 * s)
    assert ev_mid is not None and ev_mid["reason"] == f"EXIT_1M_MID_CROSS_{side}"

    # 3) Exit B(b): Tick-level opposite 1M outer band collapse
    ev_out = evaluate_lobster_tick_emergency_exit(pos_b, df_hold, None, 1.000 - 0.012 * s)
    assert ev_out is not None and ev_out["reason"] == f"EMERGENCY_1M_OUTER_COLLAPSE_{side}"
