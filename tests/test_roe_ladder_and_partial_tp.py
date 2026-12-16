"""Isolated smoke tests for Group A partial TP fix + Group C 5% ROE ladder & dual-layer guard."""

import pandas as pd
from core.services.exits.lobster_three_layer_exit import (
    compute_step_lock_tier_and_floor,
    evaluate_lobster_three_layer_exit,
)


def _make_df(closes, highs=None, lows=None, start_ts=1797380000):
    n = len(closes)
    highs = highs if highs is not None else [c * 1.001 for c in closes]
    lows = lows if lows is not None else [c * 0.999 for c in closes]
    return pd.DataFrame({
        "timestamp": [start_ts + i * 60 for i in range(n)],
        "open": closes,
        "high": highs,
        "low": lows,
        "close": closes,
        "volume": [1000.0] * n,
    })


def test_1_roe_ladder_tiers_and_atr_guard():
    # < 4% -> unarmed
    assert compute_step_lock_tier_and_floor(3.99, atr_roe=1.0) == (0, 0.0, 0.0)
    # 4~5.99% -> +1.2%
    assert compute_step_lock_tier_and_floor(4.0, atr_roe=1.0) == (1, 4.0, 1.2)
    assert compute_step_lock_tier_and_floor(5.99, atr_roe=1.0) == (1, 4.0, 1.2)
    # 6~6.99% -> +2.0%, 7~7.99% -> +3.0%, 8~8.99% -> +4.0%, 9~9.99% -> +5.0%, 10~13.99% -> +6.0%
    assert compute_step_lock_tier_and_floor(6.0, atr_roe=1.0) == (2, 6.0, 2.0)
    assert compute_step_lock_tier_and_floor(7.0, atr_roe=1.0) == (3, 7.0, 3.0)
    assert compute_step_lock_tier_and_floor(8.0, atr_roe=1.0) == (4, 8.0, 4.0)
    assert compute_step_lock_tier_and_floor(9.0, atr_roe=1.0) == (5, 9.0, 5.0)
    assert compute_step_lock_tier_and_floor(10.0, atr_roe=1.0) == (6, 10.0, 6.0)
    # 14~18.99% -> +10.0%
    assert compute_step_lock_tier_and_floor(14.0, atr_roe=1.0) == (7, 14.0, 10.0)
    # >= 19% -> MFE - max(3.0, 1.2 * atr_roe)
    assert compute_step_lock_tier_and_floor(20.0, atr_roe=1.0) == (8, 19.0, 17.0)
    assert compute_step_lock_tier_and_floor(20.0, atr_roe=4.0) == (8, 19.0, 15.2)
    # Safety guard: negative / NaN atr_roe falls back to 3.0%
    assert compute_step_lock_tier_and_floor(20.0, atr_roe=-5.0) == (8, 19.0, 17.0)
    assert compute_step_lock_tier_and_floor(20.0, atr_roe=float("nan")) == (8, 19.0, 17.0)


def test_2_dual_layer_anti_wick_and_crash_guard():
    # Entry 0.0100, 5x leverage. Peak +6.0% -> lock floor +1.2%.
    # Intraday wick dips to +0.5% ROE (below +1.2% floor, but NOT -1.5% crash),
    # while closed 1M bar is still at +2.0% ROE -> MUST HOLD (anti-wick!).
    df1 = _make_df([0.01005] * 25)  # closed 1M close = +2.0% net ROE
    df3 = _make_df([0.01005] * 25)
    df5 = _make_df([0.01005] * 25)
    pos = {
        "position_uid": "pos_wick_1",
        "side": "LONG",
        "entry_price": 0.0100,
        "qty": 10000.0,
        "leverage": 5.0,
        "extra": {
            "_peak_roi_pos_key": "pos_wick_1",
            "peak_net_roi_pct": 5.0,
            "highest_lock_floor_roe": 1.2,
        },
    }
    # Current live price = 0.01002 -> net ROE = (+0.2% - 0.1%) * 5 = +0.5% (< 1.2% floor, > -0.3% crash)
    reason_hold, ratio_hold, _ = evaluate_lobster_three_layer_exit(df1, pos, 0.01002, frame_3m=df3, frame_5m=df5)
    assert reason_hold is None

    # Now intraday crashes to -0.5% ROE (<= 1.2% - 1.5% = -0.3%) -> MUST EXIT IMMEDIATELY
    reason_crash, ratio_crash, details_crash = evaluate_lobster_three_layer_exit(df1, pos, 0.01000, frame_3m=df3, frame_5m=df5)
    assert reason_crash == "EXIT_TRAILING_PROFIT_LOCK_CRASH"
    assert ratio_crash == 1.0
    assert details_crash["reduceOnly"] is True
    assert pos["extra"]["exit_in_flight"] is True


def test_3_state_reset_on_new_position_and_hard_sl_priority():
    df1 = _make_df([0.0100] * 25)
    df3 = _make_df([0.0100] * 25)
    df5 = _make_df([0.0100] * 25)
    pos = {
        "position_uid": "pos_new_2",
        "side": "LONG",
        "entry_price": 0.0100,
        "qty": 10000.0,
        "leverage": 5.0,
        "extra": {
            "_peak_roi_pos_key": "pos_old_1",
            "peak_net_roi_pct": 18.0,
            "highest_lock_floor_roe": 10.0,
            "stage_b_locked": True,
        },
    }
    # New position at flat price -> old state must be wiped to 0.0
    reason, _, _ = evaluate_lobster_three_layer_exit(df1, pos, 0.01002, frame_3m=df3, frame_5m=df5)
    assert reason is None
    assert pos["extra"]["_peak_roi_pos_key"] == "pos_new_2"
    assert pos["extra"]["highest_lock_floor_roe"] == 0.0
    assert pos["extra"]["stage_b_locked"] is False

    # Hard SL (-8.0% ROE) must fire immediately even with intact 1M/3M/5M frames
    reason_sl, ratio_sl, details_sl = evaluate_lobster_three_layer_exit(df1, pos, 0.00980, frame_3m=df3, frame_5m=df5)
    assert reason_sl == "EXIT_HARD_SL_ROE_8PCT"
    assert ratio_sl == 1.0
    assert details_sl["reduceOnly"] is True
    assert pos["extra"]["exit_in_flight"] is True
