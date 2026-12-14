"""100% symmetric LONG/SHORT tests: any-color trend entry, dual KC mid + 3M EMA3, 1.5x wick, 5-step trailing lock, 3M EMA3 reversal exit."""

import pandas as pd
import pytest

from core.services.entry_firewall import (
    check_midline_peak_trough_turn,
    check_ribbon_bands_and_5m_ema5_flat,
    check_same_side_reentry_cooldown_3m,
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
    assert compute_step_lock_tier_and_floor(9.9)[2] == 0.0    # <10%: no profit lock
    assert compute_step_lock_tier_and_floor(10.0)[2] == 6.0   # 10% step: -40% -> 6.0%
    assert compute_step_lock_tier_and_floor(15.0)[2] == 9.0   # 15% step: -40% -> 9.0%
    assert compute_step_lock_tier_and_floor(20.0)[2] == 14.0  # 20% step: -30% -> 14.0%
    assert compute_step_lock_tier_and_floor(35.0)[2] == 24.5  # 35% step: -30% -> 24.5%
    assert compute_step_lock_tier_and_floor(40.0)[2] == 32.0  # 40% step: -20% -> 32.0%
    assert compute_step_lock_tier_and_floor(50.0)[2] == 45.0  # 50% step: -10% -> 45.0%
    assert compute_step_lock_tier_and_floor(60.0)[2] == 54.0  # 60% step: -10% -> 54.0%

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

    # <10% profit: no profit lock triggered (e.g. peak 8%, current 2% stays governed by structure)
    pos_under10 = {
        "side": side, "entry_price": 1.000, "qty": 100.0, "leverage": 5.0,
        "position_uid": f"u10_{side}",
        "extra": {"_peak_roi_pos_key": f"u10_{side}", "peak_net_roi_pct": 8.0},
    }
    assert evaluate_lobster_tick_emergency_exit(pos_under10, df_1m_hold, df_3m_aligned, 1.000 + 0.005 * s) is None

    # Before 3M EMA3 turns (even if 1M breaks 1M mid) -> HOLD! Only profit lock or 3M EMA3 reversal can exit.
    df_1m_cond_a = _df([
        {"open": 1.000, "high": 1.005, "low": 0.995, "close": 1.000 - 0.001 * s, "kc_middle": 1.000, "ema5": 1.000 - 0.0005 * s},
        {"open": 1.000 - 0.001 * s, "high": 1.005, "low": 0.995, "close": 1.000 - 0.0015 * s, "kc_middle": 1.000, "ema5": 1.000 - 0.001 * s},
    ])
    assert evaluate_lobster_tick_emergency_exit(pos_rev, df_1m_cond_a, df_3m_aligned, 1.000 + 0.002 * s) is None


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

    # Test 1b & 2b: After entry bar -> 3M EMA3 turns past deadzone and 1M closes past 3M EMA3 -> EXIT_3M_EMA3_REVERSAL_*
    df_3m_turn_dz = _df([{"ema3": 1.000 + 0.002 * s, "close": 1.000}, {"ema3": 1.000 + 0.0012 * s, "close": 1.000}])
    df_1m_below_dz = _df([
        {"timestamp": 1_700_000_000_000, "open": 1.000, "close": 1.000 + 0.002 * s, "kc_middle": 1.000},
        {"timestamp": 1_700_000_060_000, "open": 1.000 + 0.002 * s, "close": 1.000 + 0.0008 * s, "kc_middle": 1.000},
    ])
    pos_after = {
        "side": side, "entry_price": 1.000, "qty": 100.0, "leverage": 5.0,
        "position_uid": f"af_{side}", "entry_kline_open_time": 1_700_000_000_000,
        "extra": {"_peak_roi_pos_key": f"af_{side}", "peak_net_roi_pct": 1.8},
    }
    ev_turn = evaluate_lobster_tick_emergency_exit(pos_after, df_1m_below_dz, df_3m_turn_dz, 1.000 + 0.0008 * s)
    assert ev_turn is not None and ev_turn["reason"] == f"EXIT_3M_EMA3_REVERSAL_{side}"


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

    # Before 3M EMA3 turns (even on big 1M bar or 2 bars past 1M mid) -> HOLD!
    df_1m_2b = _df([
        {"timestamp": 1_700_000_000_000, "open": 1.000, "close": 1.000 - 0.0005 * s, "kc_middle": 1.000, "atr": 0.002},
        {"timestamp": 1_700_000_060_000, "open": 1.000 - 0.0005 * s, "close": 1.000 - 0.001 * s, "kc_middle": 1.000, "atr": 0.002},
    ])
    assert evaluate_lobster_tick_emergency_exit(pos_st1, df_1m_2b, df_3m_fk, 1.000 - 0.001 * s) is None

    # Once 3M EMA3 turns past deadzone (>= 0.05%) and 1M closes past 3M EMA3 -> EXIT_3M_EMA3_REVERSAL_*
    df_3m_rev_st1 = _df([
        {"ema3": 1.000, "close": 1.000},
        {"ema3": 1.000 - 0.0008 * s, "close": 1.000},
    ])
    ev_2b = evaluate_lobster_tick_emergency_exit(pos_st1, df_1m_2b, df_3m_rev_st1, 1.000 - 0.001 * s)
    assert ev_2b is not None and ev_2b["reason"] == f"EXIT_3M_EMA3_REVERSAL_{side}"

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


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_4_guards_structure_invalidated_deadzone_engulf_breakeven_and_3m_cooldown(side):
    s = 1.0 if side == "LONG" else -1.0
    opp = "SHORT" if side == "LONG" else "LONG"
    df_3m_flat = _df([{"ema3": 1.000, "atr": 0.002, "close": 1.000}, {"ema3": 1.000 - 0.0001 * s, "atr": 0.002, "close": 1.000}])

    # 1a) Rule 1: Even 3 bars past 1M mid does NOT exit if swing extreme ± 0.5*3M_ATR is intact -> HOLD!
    pos_r1 = {
        "side": side, "entry_price": 1.000, "qty": 100.0, "leverage": 5.0, "position_uid": f"r1_{side}",
        "extra": {"entry_ref_swing_low": 0.996, "entry_ref_swing_high": 1.004},
    }
    df_1m_mid_only = _df([
        {"timestamp": 1_700_000_000_000, "open": 1.000, "close": 1.000 - 0.0004 * s, "kc_middle": 1.000, "atr": 0.001},
        {"timestamp": 1_700_000_060_000, "open": 1.000, "close": 1.000 - 0.0007 * s, "kc_middle": 1.000 - 0.0001 * s, "atr": 0.001},
        {"timestamp": 1_700_000_120_000, "open": 1.000, "close": 1.000 - 0.0010 * s, "kc_middle": 1.000 - 0.0003 * s, "atr": 0.001},
    ])
    assert evaluate_lobster_tick_emergency_exit(pos_r1, df_1m_mid_only, df_3m_flat, 1.000 - 0.0010 * s) is None

    # 1b) Rule 1: Close breaks swing extreme ± 0.5*3M_ATR (0.996 - 0.001 = 0.995 / 1.004 + 0.001 = 1.005) -> EXIT_STRUCTURE_INVALIDATED
    df_1m_r1 = _df([
        {"timestamp": 1_700_000_000_000, "open": 1.000, "close": 1.000 - 0.004 * s, "kc_middle": 1.000, "atr": 0.001},
        {"timestamp": 1_700_000_060_000, "open": 1.000 - 0.004 * s, "close": 1.000 - 0.0055 * s, "kc_middle": 1.000, "atr": 0.001},
    ])
    ev_r1 = evaluate_lobster_tick_emergency_exit(pos_r1, df_1m_r1, df_3m_flat, 1.000 - 0.0055 * s)
    assert ev_r1 is not None and ev_r1["reason"] == "EXIT_STRUCTURE_INVALIDATED" and ev_r1["skip_sl_lock"] is True

    # 2) Rule 2(1): 3M EMA3 micro-wiggle < deadzone -> HOLD!
    df_1m_wiggle = _df([
        {"timestamp": 1_700_000_000_000, "open": 1.000, "close": 1.000 + 0.001 * s, "kc_middle": 1.000, "atr": 0.001},
        {"timestamp": 1_700_000_060_000, "open": 1.000, "close": 1.000 - 0.0002 * s, "kc_middle": 1.000, "atr": 0.001},
    ])
    assert evaluate_lobster_tick_emergency_exit(pos_r1, df_1m_wiggle, df_3m_flat, 1.000 - 0.0002 * s) is None

    # 3) Rule 2(2): 1M extreme engulf (> 1.8 * ATR) crossing 3M EMA3 -> EXIT_1M_EXTREME_ENGULF
    df_1m_eng = _df([
        {"timestamp": 1_700_000_000_000, "open": 1.000, "close": 1.000 + 0.001 * s, "kc_middle": 1.000, "atr": 0.001},
        {"timestamp": 1_700_000_060_000, "open": 1.000 + 0.001 * s, "close": 1.000 - 0.0012 * s, "kc_middle": 1.000, "atr": 0.001},
    ])
    ev_eng = evaluate_lobster_tick_emergency_exit(pos_r1, df_1m_eng, df_3m_flat, 1.000 - 0.0012 * s)
    assert ev_eng is not None and ev_eng["reason"] == "EXIT_1M_EXTREME_ENGULF"

    # 4) Rule 3: Peak 6.0% (5~9.9%) drops to <= 1.5% -> EXIT_BREAKEVEN_GUARD_1_5PCT
    pos_be = {
        "side": side, "entry_price": 1.000, "qty": 100.0, "leverage": 5.0,
        "position_uid": f"be_{side}",
        "extra": {"_peak_roi_pos_key": f"be_{side}", "peak_net_roi_pct": 6.0},
    }
    ev_be = evaluate_lobster_tick_emergency_exit(pos_be, df_1m_wiggle, df_3m_flat, 1.000 + 0.003 * s)
    assert ev_be is not None and ev_be["reason"] == "EXIT_BREAKEVEN_GUARD_1_5PCT"

    # 5) Rule 4: Same-side reentry blocked on same 3M bar (0 completed 3M bars), reverse side allowed
    df_3m_up = _df([{"ema3": 1.000, "atr": 0.001, "close": 1.000}, {"ema3": 1.000 + 0.001 * s, "atr": 0.001, "close": 1.000}])
    ok_cd, c_cd, _, _ = check_same_side_reentry_cooldown_3m(
        side, df_1m_wiggle, df_3m_up,
        last_exit_side=side, last_exit_reason="EXIT_STRUCTURE_INVALIDATED", completed_3m_bars_since_exit=0,
    )
    assert ok_cd is False and c_cd == "BLOCKED_SAME_SIDE_3M_COOLDOWN"

    ok_rev, _, _, _ = check_same_side_reentry_cooldown_3m(
        opp, df_1m_wiggle, df_3m_up,
        last_exit_side=side, last_exit_reason="EXIT_STRUCTURE_INVALIDATED", completed_3m_bars_since_exit=0,
    )
    assert ok_rev is True
