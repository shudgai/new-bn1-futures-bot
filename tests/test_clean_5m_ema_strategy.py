"""100% symmetric LONG/SHORT tests: any-color trend entry, dual KC mid + 3M EMA3, 1.5x wick, 5-step trailing lock, 3M EMA3 reversal exit."""

import pandas as pd
import pytest

from core.services.entry_firewall import (
    check_midline_peak_trough_turn,
    check_ribbon_bands_and_5m_ema5_flat,
    estimate_cross_price,
    evaluate_cross_3m_ema3_kc_mid_entry,
    evaluate_dual_channel_closed_loop_entry,
    evaluate_fakeout_reversal_engulf_entry,
    final_entry_gate,
)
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

    # 1) Opposite-color candle -> now blocked by anti-knife-catching guard (BLOCKED_LONG_BEARISH_CANDLE / BLOCKED_SHORT_BULLISH_CANDLE)
    df_opp_color = _df([
        {"open": 1.000, "high": 1.004, "low": 0.996, "close": 1.000 + 0.003 * s, "kc_middle": 1.000, "kc_upper": 1.010, "kc_lower": 0.990, "atr": 0.001},
        {"open": 1.000 + 0.003 * s, "high": 1.000 + 0.0032 * s if s > 0 else 1.000 - 0.0018 * s,
         "low": 1.000 + 0.0018 * s if s > 0 else 1.000 - 0.0032 * s,
         "close": 1.000 + 0.002 * s, "kc_middle": 1.000 + 0.0005 * s, "kc_upper": 1.010, "kc_lower": 0.990, "atr": 0.001},
    ])
    ok_opp, code_opp, _, _ = final_entry_gate(side, df_opp_color, 1.000 + 0.002 * s, closed_3m=df_3m_ok)
    assert ok_opp is False and code_opp == ("BLOCKED_LONG_BEARISH_CANDLE" if side == "LONG" else "BLOCKED_SHORT_BULLISH_CANDLE")

    # 1b) Scenario B & D: Same-color candle holding above/below 1M mid & 3M EMA3 with rising/falling 1M mid -> PERMIT!
    df_aligned = _df([
        {"open": 1.000, "high": 1.004, "low": 0.996, "close": 1.000 + 0.0015 * s, "kc_middle": 1.000, "kc_upper": 1.010, "kc_lower": 0.990, "atr": 0.001},
        {"open": 1.000 + 0.0015 * s, "high": 1.000 + 0.0028 * s if s > 0 else 1.000 - 0.0014 * s,
         "low": 1.000 + 0.0014 * s if s > 0 else 1.000 - 0.0028 * s,
         "close": 1.000 + 0.0025 * s, "kc_middle": 1.000 + 0.0005 * s, "kc_upper": 1.010, "kc_lower": 0.990, "atr": 0.001},
    ])
    ok, code, _, _ = final_entry_gate(side, df_aligned, 1.000 + 0.0025 * s, closed_3m=df_3m_ok, last_exit_side=side)
    assert ok is True and code == f"PERMIT_TREND_CONT_{side}"

    # 1c) Scenario A & C: Post-exit knife-catching (new pullback low in LONG / new bounce high in SHORT) -> BLOCKED!
    df_knife = _df([
        {"open": 1.000, "high": 1.004, "low": 0.996, "close": 1.000 + 0.0015 * s, "kc_middle": 1.000, "kc_upper": 1.010, "kc_lower": 0.990, "atr": 0.001},
        {"open": 1.000 + 0.0015 * s,
         "high": 1.003 if s > 0 else 1.006,
         "low": 0.994 if s > 0 else 0.997,
         "close": 1.000 + 0.0025 * s, "kc_middle": 1.000 + 0.0005 * s, "kc_upper": 1.010, "kc_lower": 0.990, "atr": 0.001},
    ])
    ok_kn, code_kn, _, _ = final_entry_gate(side, df_knife, 1.000 + 0.0025 * s, closed_3m=df_3m_ok, last_exit_side=side)
    assert ok_kn is False and code_kn == f"BLOCKED_POST_EXIT_KNIFE_CATCH_{side}"

    # 1d) Swing extreme retrace guard: touched outer band, only 1 bar held and below prev extreme -> BLOCKED!
    df_1bar = _df([
        {"open": 1.000, "high": 1.004, "low": 0.996, "close": 1.000 - 0.0005 * s, "kc_middle": 1.000, "kc_upper": 1.010, "kc_lower": 0.990, "atr": 0.001},
        {"open": 1.000 + 0.0015 * s, "high": 1.000 + 0.0028 * s if s > 0 else 1.000 - 0.0014 * s,
         "low": 1.000 + 0.0014 * s if s > 0 else 1.000 - 0.0028 * s,
         "close": 1.000 + 0.0025 * s, "kc_middle": 1.000 + 0.0005 * s, "kc_upper": 1.010, "kc_lower": 0.990, "atr": 0.001},
    ])
    ok_sw, code_sw, _, _ = final_entry_gate(
        side, df_1bar, 1.000 + 0.0025 * s, closed_3m=df_3m_ok,
        last_exit_side=side, touched_outer_band_before_exit=True, swing_extreme_price=1.000 + 0.008 * s,
    )
    assert ok_sw is False and code_sw == f"BLOCKED_SWING_EXTREME_RETRACE_{side}"

    # 2) Post-profit-lock reentry allowed immediately when 3M EMA3 still aligned & same-color confirmed
    ok_re, code_re, _, _ = final_entry_gate(
        side, df_aligned, 1.000 + 0.0025 * s, closed_3m=df_3m_ok, last_exit_reason="PROFIT_LOCK_EXIT",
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

    # 4) Fee buffer too small (total 1M KC width < 1.0 * round_trip_fee) -> BLOCKED_FEE_BUFFER
    df_tight = _df([
        {"open": 1.000, "high": 1.0004, "low": 0.9996, "close": 1.000 + 0.0002 * s, "kc_middle": 1.000, "kc_upper": 1.0004, "kc_lower": 0.9996, "atr": 0.0003},
        {"open": 1.000 + 0.0002 * s, "high": 1.0004 if s > 0 else 0.9998, "low": 1.0002 if s > 0 else 0.9996,
         "close": 1.000 + 0.00035 * s, "kc_middle": 1.000 + 0.00005 * s, "kc_upper": 1.0004, "kc_lower": 0.9996, "atr": 0.0003},
    ])
    df_3m_tight = _df([
        {"kc_middle": 1.000, "ema3": 1.000, "close": 1.000},
        {"kc_middle": 1.000 + 0.0001 * s, "ema3": 1.000 + 0.0001 * s, "close": 1.000 + 0.0002 * s},
    ])
    ok_f, code_f, _, _ = final_entry_gate(side, df_tight, 1.000 + 0.00035 * s, closed_3m=df_3m_tight)
    assert ok_f is False and code_f == "BLOCKED_FEE_BUFFER"


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_symmetric_trailing_lock_steps_and_3m_ema3_reversal_exit(side):
    s = 1.0 if side == "LONG" else -1.0
    assert compute_step_lock_tier_and_floor(3.5)[2] == 1.0
    assert compute_step_lock_tier_and_floor(5.5)[2] == 2.0
    assert compute_step_lock_tier_and_floor(7.5)[2] == 4.0
    assert compute_step_lock_tier_and_floor(9.0)[2] == 5.0
    assert compute_step_lock_tier_and_floor(15.0)[2] == 10.5  # 10~20%: -30% -> retain 70%
    assert compute_step_lock_tier_and_floor(25.0)[2] == 20.0  # 20~35%: -20% -> retain 80%
    assert compute_step_lock_tier_and_floor(40.0)[2] == 36.0  # 35~50%: -10% -> retain 90%
    assert compute_step_lock_tier_and_floor(60.0)[2] == 57.0  # >=50%: -5% -> retain 95%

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
    assert ev_lk is not None and ev_lk["exit_category"] == "PROFIT_LOCK_EXIT"

    # 3M EMA3 still aligned -> HOLD (even on opposite color 1m candle)
    pos_rev = {
        "side": side, "entry_price": 1.000, "qty": 100.0, "leverage": 5.0,
        "position_uid": f"rv_{side}",
        "extra": {"_peak_roi_pos_key": f"rv_{side}", "peak_net_roi_pct": 1.8},
    }
    df_3m_aligned = _df([{"ema3": 1.000, "close": 1.000}, {"ema3": 1.000 + 0.001 * s, "close": 1.000 + 0.001 * s}])
    assert evaluate_lobster_tick_emergency_exit(pos_rev, df_1m_hold, df_3m_aligned, 1.000 + 0.001 * s) is None

    # 3M EMA3 turns and 1m close breaks 3M EMA3 -> EXIT_3M_EMA3_REVERSAL_*
    df_3m_turn = _df([{"ema3": 1.000, "close": 1.000}, {"ema3": 1.000 - 0.001 * s, "close": 1.000 - 0.001 * s}])
    df_1m_break = _df([
        {"open": 1.000, "high": 1.005, "low": 0.995, "close": 1.000, "kc_middle": 1.000 - 0.005 * s},
        {"open": 1.000, "high": 1.005, "low": 0.995, "close": 1.000 - 0.002 * s, "kc_middle": 1.000 - 0.005 * s},
    ])
    ev_rv = evaluate_lobster_tick_emergency_exit(pos_rev, df_1m_break, df_3m_turn, 1.000 - 0.002 * s)
    assert ev_rv is not None and ev_rv["reason"] in (f"EXIT_{side}_PRE_CROSS_EMA3_TURN", f"EXIT_3M_EMA3_REVERSAL_{side}")

    # EXIT_PEAK_EMA5_REVERSAL: 1.2*1M_ATR wave + adverse candle breaking 1M EMA5 with EMA5 flat/turning
    pos_pk = {
        "side": side, "entry_price": 1.000, "qty": 100.0, "leverage": 2.0,
        "position_uid": f"pk_{side}",
        "extra": {"_peak_roi_pos_key": f"pk_{side}", "high_water_price": 1.000 + 0.0014 * s},
    }
    df_1m_pk = _df([
        {"open": 1.000, "high": 1.002, "low": 0.998, "close": 1.000 + 0.0014 * s, "kc_middle": 1.000, "ema5": 1.000 + 0.0013 * s, "atr": 0.001},
        {"open": 1.000 + 0.0014 * s, "high": 1.002, "low": 0.998, "close": 1.000 + 0.0010 * s, "kc_middle": 1.000, "ema5": 1.000 + 0.0012 * s, "atr": 0.001},
    ])
    ev_pk = evaluate_lobster_tick_emergency_exit(pos_pk, df_1m_pk, df_3m_aligned, 1.000 + 0.0010 * s)
    assert ev_pk is not None and ev_pk["reason"] == "EXIT_PEAK_EMA5_REVERSAL"

    # EXIT_PEAK_INTRABAR_TRAIL: 1.5*1M_ATR wave + >40% intrabar drawdown
    pos_tr = {
        "side": side, "entry_price": 1.000, "qty": 100.0, "leverage": 2.0,
        "position_uid": f"tr_{side}",
        "extra": {"_peak_roi_pos_key": f"tr_{side}", "high_water_price": 1.000 + 0.0020 * s},
    }
    ev_tr = evaluate_lobster_tick_emergency_exit(pos_tr, df_1m_pk, df_3m_aligned, 1.000 + 0.0010 * s)
    assert ev_tr is not None and ev_tr["reason"] == "EXIT_PEAK_INTRABAR_TRAIL"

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


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_ribbon_tangled_kc_bands_flat_5m_ema5_flat_and_breakout_exempt(side):
    s = 1.0 if side == "LONG" else -1.0

    # 1) 5M EMA5 flat -> BLOCK_5M_EMA5_FLAT (never exempted)
    df_5m_flat = _df([
        {"kc_middle": 1.000, "ema5": 1.000, "atr": 0.002, "close": 1.000},
        {"kc_middle": 1.000 + 0.0005 * s, "ema5": 1.000 + 0.00001 * s, "atr": 0.002, "close": 1.000},
    ])
    df_1m_ok = _df([
        {"open": 1.000, "close": 1.000 + 0.001 * s, "kc_middle": 1.000, "kc_upper": 1.005, "kc_lower": 0.995, "atr": 0.001},
        {"open": 1.000, "close": 1.000 + 0.002 * s, "kc_middle": 1.000 + 0.0005 * s, "kc_upper": 1.006, "kc_lower": 0.994, "atr": 0.001},
        {"open": 1.000, "close": 1.000 + 0.003 * s, "kc_middle": 1.000 + 0.001 * s, "kc_upper": 1.007, "kc_lower": 0.993, "atr": 0.001},
        {"open": 1.000, "close": 1.000 + 0.004 * s, "kc_middle": 1.000 + 0.0015 * s, "kc_upper": 1.008, "kc_lower": 0.992, "atr": 0.001},
    ])
    ok1, c1, _, _ = check_ribbon_bands_and_5m_ema5_flat(side, df_1m_ok, df_5m_flat)
    assert ok1 is False and c1 == "BLOCK_5M_EMA5_FLAT"

    # 2) MA ribbon tangled (fallback EMA10 computed when ema10/ema20 absent) -> BLOCK_MA_RIBBON_TANGLED
    df_5m_ok = _df([
        {"kc_middle": 1.000, "ema5": 1.000, "atr": 0.002, "close": 1.000},
        {"kc_middle": 1.000 + 0.001 * s, "ema5": 1.000 + 0.001 * s, "atr": 0.002, "close": 1.000 + 0.001 * s},
    ])
    df_1m_tangled = _df([
        {"open": 1.000, "close": 1.000, "kc_middle": 1.000, "kc_upper": 1.005, "kc_lower": 0.995, "atr": 0.001},
        {"open": 1.000, "close": 1.000, "kc_middle": 1.000, "kc_upper": 1.005, "kc_lower": 0.995, "atr": 0.001},
        {"open": 1.000, "close": 1.000, "kc_middle": 1.000, "kc_upper": 1.005, "kc_lower": 0.995, "atr": 0.001},
        {"open": 1.000, "close": 1.000, "kc_middle": 1.000, "kc_upper": 1.005, "kc_lower": 0.995, "atr": 0.001},
    ])
    ok2, c2, _, _ = check_ribbon_bands_and_5m_ema5_flat(side, df_1m_tangled, df_5m_ok)
    assert ok2 is False and c2 == "BLOCK_MA_RIBBON_TANGLED"

    # 3) KC bands narrowing -> BLOCK_KC_BANDS_FLAT
    df_1m_narrow = _df([
        {"open": 1.000, "close": 1.000 + 0.001 * s, "ema5": 1.000 + 0.001 * s, "ema10": 1.000 + 0.0005 * s, "kc_middle": 1.000, "kc_upper": 1.010, "kc_lower": 0.990, "atr": 0.001},
        {"open": 1.000, "close": 1.000 + 0.002 * s, "ema5": 1.000 + 0.002 * s, "ema10": 1.000 + 0.0010 * s, "kc_middle": 1.000, "kc_upper": 1.009, "kc_lower": 0.991, "atr": 0.001},
        {"open": 1.000, "close": 1.000 + 0.003 * s, "ema5": 1.000 + 0.003 * s, "ema10": 1.000 + 0.0015 * s, "kc_middle": 1.000, "kc_upper": 1.008, "kc_lower": 0.992, "atr": 0.001},
        {"open": 1.000, "close": 1.000 + 0.004 * s, "ema5": 1.000 + 0.004 * s, "ema10": 1.000 + 0.0020 * s, "kc_middle": 1.000, "kc_upper": 1.007, "kc_lower": 0.993, "atr": 0.001},
    ])
    ok3, c3, _, _ = check_ribbon_bands_and_5m_ema5_flat(side, df_1m_narrow, df_5m_ok)
    assert ok3 is False and c3 == "BLOCK_KC_BANDS_FLAT"

    # 4) True breakout exemption: 5M mid + 5M EMA5 aligned & strong body >= 0.85*ATR closes outside KC outer band
    df_1m_breakout = _df([
        {"open": 1.000, "close": 1.000, "kc_middle": 1.000, "kc_upper": 1.005, "kc_lower": 0.995, "atr": 0.001},
        {"open": 1.000, "close": 1.000, "kc_middle": 1.000, "kc_upper": 1.005, "kc_lower": 0.995, "atr": 0.001},
        {"open": 1.000, "close": 1.000, "kc_middle": 1.000, "kc_upper": 1.005, "kc_lower": 0.995, "atr": 0.001},
        {"open": 1.000 + 0.004 * s, "close": 1.000 + 0.006 * s, "kc_middle": 1.000, "kc_upper": 1.005, "kc_lower": 0.995, "atr": 0.001},
    ])
    ok4, c4, _, _ = check_ribbon_bands_and_5m_ema5_flat(side, df_1m_breakout, df_5m_ok)
    assert ok4 is True and c4 == "EXEMPT_TRUE_BREAKOUT"


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_last_exit_sl_lock_structure_reset_unlock_symmetric(side):
    from types import SimpleNamespace
    from core.services.exits.htf_only_exit import evaluate_sl_lock_unlock

    s = 1.0 if side == "LONG" else -1.0
    sm = SimpleNamespace(last_exit_reason="STOP_LOSS", last_close_ts=1000.0)
    df_3m = _df([{"ema3": 1.000, "close": 1.000}, {"ema3": 1.000 + 0.0005 * s, "close": 1.000 + 0.0005 * s}])

    # 1) Before structure reset (opposite color candle / midline flat) -> stays LOCKED
    df_not_reset = _df([
        {"open": 1.000, "close": 1.000 + 0.001 * s, "kc_middle": 1.000},
        {"open": 1.000 + 0.002 * s, "close": 1.000 + 0.001 * s, "kc_middle": 1.000},
    ])
    unlocked1, r1 = evaluate_sl_lock_unlock(sm, df_not_reset, target_side=side, frame_3m=df_3m, now_ms=1010_000)
    assert unlocked1 is False and r1 == "LAST_EXIT_SL_LOCK_WAIT_STRUCTURE_RESET"
    assert sm.last_exit_reason == "STOP_LOSS"

    # 2) Structure reset complete (closed past 1M mid & 3M EMA3, 1M mid strictly sloped, same-color candle) -> UNLOCKED immediately (even 10s after SL!)
    df_reset = _df([
        {"open": 1.000, "close": 1.000 + 0.001 * s, "kc_middle": 1.000},
        {"open": 1.000 + 0.001 * s, "close": 1.000 + 0.002 * s, "kc_middle": 1.000 + 0.0003 * s},
    ])
    unlocked2, r2 = evaluate_sl_lock_unlock(sm, df_reset, target_side=side, frame_3m=df_3m, now_ms=1010_000)
    assert unlocked2 is True and r2 == "SL_LOCK_UNLOCKED_STRUCTURE_RESET"
    assert sm.last_exit_reason == ""


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_cross_3m_ema3_kc_mid_entry_and_precross_leading_exits(side):
    """Tests 1~6: healthy cross entry, pre-cross EMA3 turn & convergence exits, abnormal candle/P_cross/expired/drift blocks, same-bar guard, reverse flip."""
    s = 1.0 if side == "LONG" else -1.0
    opp = "SHORT" if side == "LONG" else "LONG"

    # Healthy cross bar
    df_1m_cross = _df([
        {"timestamp": 1_700_000_000_000, "open": 1.000, "high": 1.002, "low": 0.998, "close": 1.000, "kc_middle": 1.000, "kc_upper": 1.008, "kc_lower": 0.992, "atr": 0.002},
        {"timestamp": 1_700_000_060_000, "open": 1.000 + 0.0002 * s,
         "high": 1.0028 if s > 0 else 1.000,
         "low": 1.000 if s > 0 else 0.9972,
         "close": 1.000 + 0.0022 * s, "kc_middle": 1.000 + 0.0004 * s, "kc_upper": 1.008, "kc_lower": 0.992, "atr": 0.002},
    ])
    df_3m_cross = _df([
        {"ema3": 1.000 - 0.0002 * s, "close": 1.000 - 0.0002 * s},
        {"ema3": 1.000 + 0.0010 * s, "close": 1.000 + 0.0020 * s},
    ])

    # Test 1 & 2: Healthy cross entry + reverse flip exempt
    ok, code, _, meta = evaluate_cross_3m_ema3_kc_mid_entry(
        side, df_1m_cross, df_3m_cross, 1.000 + 0.0022 * s, last_exit_side=opp,
    )
    assert ok is True and code == "ENTRY_CROSS_3M_EMA3_KC_MID"
    assert meta["reverse_flip_exempt"] is True
    assert abs(meta["p_cross"] - estimate_cross_price(1.000 - 0.0002 * s, 1.000)) < 1e-6

    # Test 3a: Abnormal candle range (> 2.5 * ATR) -> BLOCKED_ABNORMAL_CANDLE_RANGE
    df_1m_huge = df_1m_cross.copy()
    df_1m_huge.loc[df_1m_huge.index[-1], "high"] = 1.010
    df_1m_huge.loc[df_1m_huge.index[-1], "low"] = 0.990
    ok_r, c_r, _, _ = evaluate_cross_3m_ema3_kc_mid_entry(side, df_1m_huge, df_3m_cross, 1.000 + 0.0022 * s)
    assert ok_r is False and c_r == "BLOCKED_ABNORMAL_CANDLE_RANGE"

    # Test 3b: Overextended near KC outer band (> 80% half-width, normal candle range) -> BLOCKED_*_OVEREXTENDED_NEAR_*_KC
    df_1m_ext = df_1m_cross.copy()
    df_1m_ext.loc[df_1m_ext.index[-1], "open"] = 1.000 + 0.0055 * s
    df_1m_ext.loc[df_1m_ext.index[-1], "close"] = 1.000 + 0.0072 * s
    df_1m_ext.loc[df_1m_ext.index[-1], "high"] = 1.0074 if s > 0 else 0.9945
    df_1m_ext.loc[df_1m_ext.index[-1], "low"] = 1.0055 if s > 0 else 0.9926
    ok_e, c_e, _, _ = evaluate_cross_3m_ema3_kc_mid_entry(side, df_1m_ext, df_3m_cross, 1.000 + 0.0072 * s)
    assert ok_e is False and "OVEREXTENDED_NEAR_" in c_e

    # Test 4: Expired cross (> 2 bars) & followup drift (> 1.5 * ATR)
    ok_exp, c_exp, _, _ = evaluate_cross_3m_ema3_kc_mid_entry(side, df_1m_cross, df_3m_cross, 1.000 + 0.0022 * s, bars_since_cross=3)
    assert ok_exp is False and c_exp == "BLOCKED_CROSS_SIGNAL_EXPIRED"
    ok_dr, c_dr, _, _ = evaluate_cross_3m_ema3_kc_mid_entry(
        side, df_1m_cross, df_3m_cross, 1.000 + 0.0022 * s, bars_since_cross=1, cross_bar_close=1.000 - 0.005 * s,
    )
    assert ok_dr is False and c_dr == "BLOCKED_CROSS_FOLLOWUP_PRICE_DRIFT"

    # Test 6a: Same-bar guard blocks non-lock exit on entry bar
    pos_same = {
        "side": side, "entry_price": 1.000, "qty": 100.0, "leverage": 5.0,
        "position_uid": f"sb_{side}", "entry_kline_open_time": 1_700_000_060_000, "extra": {},
    }
    df_3m_turn = _df([{"ema3": 1.000 + 0.002 * s, "close": 1.000}, {"ema3": 1.000 + 0.0018 * s, "close": 1.000}])
    df_1m_below = _df([
        {"timestamp": 1_700_000_000_000, "open": 1.000, "close": 1.000 + 0.002 * s, "kc_middle": 1.000},
        {"timestamp": 1_700_000_060_000, "open": 1.000 + 0.002 * s, "close": 1.000 + 0.0012 * s, "kc_middle": 1.000},
    ])
    assert evaluate_lobster_tick_emergency_exit(pos_same, df_1m_below, df_3m_turn, 1.000 + 0.0012 * s) is None

    # Test 1b & 2b: Stage 2 (max_roe >= 1.5%) after entry bar -> Pre-cross 3M EMA3 turn exit (before lines cross!)
    pos_after = {
        "side": side, "entry_price": 1.000, "qty": 100.0, "leverage": 5.0,
        "position_uid": f"af_{side}", "entry_kline_open_time": 1_700_000_000_000,
        "extra": {"_peak_roi_pos_key": f"af_{side}", "peak_net_roi_pct": 1.8},
    }
    ev_turn = evaluate_lobster_tick_emergency_exit(pos_after, df_1m_below, df_3m_turn, 1.000 + 0.0012 * s)
    assert ev_turn is not None and ev_turn["reason"] == f"EXIT_{side}_PRE_CROSS_EMA3_TURN"

    # Test 1c & 2c: Stage 2 (max_roe >= 1.5%) Pre-cross convergence exit (spread <= 30% of max_spread + 3M EMA3 turning toward mid!)
    pos_conv = {
        "side": side, "entry_price": 1.000, "qty": 100.0, "leverage": 5.0,
        "position_uid": f"cv_{side}", "entry_kline_open_time": 1_700_000_000_000,
        "extra": {"_peak_roi_pos_key": f"cv_{side}", "peak_net_roi_pct": 1.8, "max_ema3_kc_spread": 0.005},
    }
    df_3m_conv = _df([{"ema3": 1.000 + 0.0012 * s, "close": 1.000}, {"ema3": 1.000 + 0.0010 * s, "close": 1.000}])
    df_1m_conv = _df([
        {"timestamp": 1_700_000_000_000, "open": 1.000, "close": 1.000 + 0.001 * s, "kc_middle": 1.000},
        {"timestamp": 1_700_000_060_000, "open": 1.000, "close": 1.000 + 0.0010 * s, "kc_middle": 1.000},
    ])
    ev_conv = evaluate_lobster_tick_emergency_exit(pos_conv, df_1m_conv, df_3m_conv, 1.000 + 0.0010 * s)
    assert ev_conv is not None and ev_conv["reason"] == f"EXIT_{side}_PRE_CROSS_CONVERGENCE"


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_channel_b_fakeout_engulf_and_stage1_adaptive_exit(side):
    s = 1.0 if side == "LONG" else -1.0

    # Channel B: previous bar fakeout past 1M mid, current bar engulfs & closes past 1M mid + 3M EMA3
    df_1m_fk = _df([
        {"timestamp": 1_700_000_000_000, "open": 1.000 + 0.001 * s,
         "high": 1.002 if s > 0 else 1.0015,
         "low": 0.9985 if s > 0 else 0.998,
         "close": 1.000 - 0.0005 * s, "kc_middle": 1.000, "kc_upper": 1.008, "kc_lower": 0.992, "atr": 0.002},
        {"timestamp": 1_700_000_060_000, "open": 1.000 - 0.0002 * s,
         "high": 1.0024 if s > 0 else 1.0002,
         "low": 0.9998 if s > 0 else 0.9976,
         "close": 1.000 + 0.0022 * s, "kc_middle": 1.000 + 0.0003 * s, "kc_upper": 1.008, "kc_lower": 0.992, "atr": 0.002},
    ])
    df_3m_fk = _df([{"ema3": 1.000 + 0.0005 * s, "close": 1.000}, {"ema3": 1.000 + 0.0010 * s, "close": 1.000}])
    ok_b, code_b, _, _ = evaluate_fakeout_reversal_engulf_entry(side, df_1m_fk, df_3m_fk, 1.000 + 0.0022 * s)
    assert ok_b is True and code_b == "ENTRY_FAKEOUT_REVERSAL_ENGULF"

    ok_dual, code_dual, _, meta_dual = evaluate_dual_channel_closed_loop_entry(side, df_1m_fk, df_3m_fk, 1.000 + 0.0022 * s)
    assert ok_dual is True and code_dual == "ENTRY_FAKEOUT_REVERSAL_ENGULF" and meta_dual["channel"] == "B"

    # Stage 1 (max_roe < 1.5%): single bar small pullback does NOT wash out (even if 3M EMA3 turns)
    pos_st1 = {
        "side": side, "entry_price": 1.000, "qty": 100.0, "leverage": 5.0,
        "position_uid": f"st1_{side}", "entry_kline_open_time": 1_700_000_000_000,
        "extra": {"_peak_roi_pos_key": f"st1_{side}", "peak_net_roi_pct": 0.5},
    }
    df_1m_wash = _df([
        {"timestamp": 1_700_000_000_000, "open": 1.000, "close": 1.000 + 0.001 * s, "kc_middle": 1.000, "atr": 0.002},
        {"timestamp": 1_700_000_060_000, "open": 1.000 + 0.001 * s, "close": 1.000 - 0.0002 * s, "kc_middle": 1.000 + 0.0001 * s, "atr": 0.002},
    ])
    assert evaluate_lobster_tick_emergency_exit(pos_st1, df_1m_wash, df_3m_fk, 1.000 - 0.0002 * s) is None

    # Stage 1 emergency escape hatch (> 2.5 * ATR adverse body breaking 1M mid)
    df_1m_emg = _df([
        {"timestamp": 1_700_000_000_000, "open": 1.000, "close": 1.000, "kc_middle": 1.000, "atr": 0.002},
        {"timestamp": 1_700_000_060_000, "open": 1.000 + 0.002 * s, "close": 1.000 - 0.004 * s, "kc_middle": 1.000, "atr": 0.002},
    ])
    ev_emg = evaluate_lobster_tick_emergency_exit(pos_st1, df_1m_emg, df_3m_fk, 1.000 - 0.004 * s)
    assert ev_emg is not None and ev_emg["reason"] == (
        "EXIT_LONG_INITIAL_ABNORMAL_DUMP" if side == "LONG" else "EXIT_SHORT_INITIAL_ABNORMAL_SPIKE"
    )

    # Test A (0.00982 anti-washout): 2 consecutive bars past 1M mid BUT 3M EMA3 still aligned/flat -> HOLD!
    df_1m_2b = _df([
        {"timestamp": 1_700_000_000_000, "open": 1.000, "close": 1.000 - 0.0005 * s, "kc_middle": 1.000, "atr": 0.002},
        {"timestamp": 1_700_000_060_000, "open": 1.000 - 0.0005 * s, "close": 1.000 - 0.001 * s, "kc_middle": 1.000, "atr": 0.002},
    ])
    assert evaluate_lobster_tick_emergency_exit(pos_st1, df_1m_2b, df_3m_fk, 1.000 - 0.001 * s) is None

    # Test B: 2 consecutive bars past 1M mid & 3M EMA3 AND 3M EMA3 strictly reversed -> EXIT_*_INITIAL_STRUCTURE_AND_EMA3_REVERSED
    df_3m_rev_st1 = _df([
        {"ema3": 1.000 - 0.0002 * s, "close": 1.000},
        {"ema3": 1.000 - 0.0006 * s, "close": 1.000},
    ])
    ev_2b = evaluate_lobster_tick_emergency_exit(pos_st1, df_1m_2b, df_3m_rev_st1, 1.000 - 0.001 * s)
    assert ev_2b is not None and ev_2b["reason"] == f"EXIT_{side}_INITIAL_STRUCTURE_AND_EMA3_REVERSED"

    # Peak-turned-down (SHORT) / Trough-turned-up (LONG) confirmation guard
    df_new_extreme = _df([
        {"high": 1.002, "low": 0.998, "close": 1.000, "kc_middle": 1.000},
        {"high": 1.003, "low": 0.997, "close": 1.000, "kc_middle": 1.000},
        {"high": 1.004, "low": 0.996, "close": 1.000, "kc_middle": 1.000},
        {"high": 1.005 if side == "SHORT" else 1.002, "low": 0.998 if side == "SHORT" else 0.995, "close": 1.000, "kc_middle": 1.000 + 0.0002 * s},
    ])
    ok_pt, c_pt, _, _ = check_midline_peak_trough_turn(side, df_new_extreme)
    assert ok_pt is False and c_pt == (
        "BLOCKED_LONG_NOT_TROUGH_TURNED_UP" if side == "LONG" else "BLOCKED_SHORT_NOT_PEAK_TURNED_DOWN"
    )
