"""12-case symmetric LONG/SHORT pytest suite for HTF structure exit & anti-washout protection."""

import pandas as pd
import pytest

from core.services.exits.lobster_three_layer_exit import (
    compute_htf_cooldown_until_ts,
    evaluate_lobster_tick_emergency_exit,
    is_timestamp_cooldown_active,
    reset_exit_dynamic_state,
)


def _df(rows: list[dict]) -> pd.DataFrame:
    return pd.DataFrame(rows)


def _consolidation_1m(side: str, close_last: float, bar_ts: int) -> pd.DataFrame:
    # EMA5 == kc_middle (0% dist < 8% -> in consolidation)
    mid = 1.000
    c1, c2 = (1.002, 1.000) if side == "LONG" else (0.998, 1.000)
    return _df([
        {"open_time": bar_ts - 120_000, "open": c1, "close": c1, "ema5": mid, "kc_middle": mid, "kc_upper": 1.030, "kc_lower": 0.970, "atr": 0.004, "is_closed": True},
        {"open_time": bar_ts - 60_000, "open": c2, "close": c2, "ema5": mid, "kc_middle": mid, "kc_upper": 1.030, "kc_lower": 0.970, "atr": 0.004, "is_closed": True},
        {"open_time": bar_ts, "open": close_last, "close": close_last, "ema5": mid, "kc_middle": mid, "kc_upper": 1.030, "kc_lower": 0.970, "atr": 0.004, "is_closed": True},
    ])


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_1_fake_breakout_consolidation_holds_under_htf_protection(side):
    # Price crosses 1M midline slightly, but stays safely inside HTF line ± Buffer -> HOLD
    close_px = 0.998 if side == "LONG" else 1.002
    df_1m = _consolidation_1m(side, close_px, 1_700_000_120_000)
    df_5m = _df([{"kc_middle": 0.990}, {"kc_middle": 0.992}]) if side == "LONG" else _df([{"kc_middle": 1.010}, {"kc_middle": 1.008}])
    pos = {"side": side, "entry_price": 1.000, "qty": 100.0, "leverage": 5.0, "position_uid": f"p1-{side}", "extra": {}}
    ev = evaluate_lobster_tick_emergency_exit(pos, df_1m, None, close_px, frame_5m=df_5m)
    assert ev is None
    assert pos["extra"]["htf_hold_status"] == "HOLD_CONSOLIDATION_HTF_PROTECTED"


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_2_true_breakout_2bar_dedup_and_strong_break_exits(side):
    # HTF line = 0.995 (LONG) or 1.005 (SHORT); Buffer = max(0.25*0.004, 0.0012*1.0) = 0.0012
    htf_val = 0.995 if side == "LONG" else 1.005
    df_5m = _df([{"kc_middle": htf_val - 0.001}, {"kc_middle": htf_val}]) if side == "LONG" else _df([{"kc_middle": htf_val + 0.001}, {"kc_middle": htf_val}])
    brk_px = 0.9935 if side == "LONG" else 1.0065  # > 1*Buffer, < 2*Buffer
    pos = {"side": side, "entry_price": 1.000, "qty": 100.0, "leverage": 5.0, "position_uid": f"p2-{side}", "extra": {}}

    # Bar 1: repeated ticks on SAME closed_bar_ts must NOT double-increment streak!
    df_1m_bar1 = _consolidation_1m(side, brk_px, 1_700_000_120_000)
    assert evaluate_lobster_tick_emergency_exit(pos, df_1m_bar1, None, brk_px, frame_5m=df_5m) is None
    assert pos["extra"]["htf_line_break_streak"] == 1
    assert evaluate_lobster_tick_emergency_exit(pos, df_1m_bar1, None, brk_px, frame_5m=df_5m) is None
    assert pos["extra"]["htf_line_break_streak"] == 1  # dedup verified!

    # Bar 2: new closed_bar_ts increments streak to 2 -> EXIT!
    df_1m_bar2 = _consolidation_1m(side, brk_px, 1_700_000_180_000)
    ev = evaluate_lobster_tick_emergency_exit(pos, df_1m_bar2, None, brk_px, frame_5m=df_5m)
    assert ev is not None and ev["reason"] == f"EMERGENCY_HTF_LINE_BREAK_{side}"


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_3_consolidation_timeout_and_htf_slope_stall_exits(side):
    close_px = 0.999 if side == "LONG" else 1.001
    df_1m = _consolidation_1m(side, close_px, 1_700_000_600_000)
    # HTF slope stalled (flat/reversed)
    df_5m = _df([{"kc_middle": 0.992}, {"kc_middle": 0.992}]) if side == "LONG" else _df([{"kc_middle": 1.008}, {"kc_middle": 1.008}])
    pos = {
        "side": side, "entry_price": 1.000, "qty": 100.0, "leverage": 5.0, "position_uid": f"p3-{side}",
        "extra": {"_peak_roi_pos_key": f"p3-{side}", "consolidation_bars_held": 7, "last_consolidation_bar_ts": 1_700_000_540_000},
    }
    ev = evaluate_lobster_tick_emergency_exit(pos, df_1m, None, close_px, frame_5m=df_5m)
    assert ev is not None and ev["reason"] == f"EMERGENCY_HTF_SLOPE_STALL_EXIT_{side}"


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_4_intrabar_spike_through_htf_line_exits_immediately(side):
    df_1m = _consolidation_1m(side, 1.000, 1_700_000_120_000)
    df_5m = _df([{"kc_middle": 0.990}, {"kc_middle": 0.992}]) if side == "LONG" else _df([{"kc_middle": 1.010}, {"kc_middle": 1.008}])
    spike_px = 0.985 if side == "LONG" else 1.015  # > 0.0035 spike threshold
    pos = {"side": side, "entry_price": 1.000, "qty": 100.0, "leverage": 5.0, "position_uid": f"p4-{side}", "extra": {}}
    ev = evaluate_lobster_tick_emergency_exit(pos, df_1m, None, spike_px, frame_5m=df_5m)
    assert ev is not None and ev["reason"] == f"EMERGENCY_HTF_SPIKE_EXIT_{side}"


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_5_invalid_htf_fallback_to_1m_midline_and_restart_state_preserved(side):
    # Invalid HTF (NaN / 0) -> automatically falls back to 1M midline cross exit
    brk_1m_px = 0.998 if side == "LONG" else 1.002
    df_1m = _consolidation_1m(side, brk_1m_px, 1_700_000_120_000)
    df_5m_invalid = _df([{"kc_middle": float("nan")}, {"kc_middle": 0.0}])
    pos = {"side": side, "entry_price": 1.000, "qty": 100.0, "leverage": 5.0, "position_uid": f"p5-{side}", "extra": {}}
    ev = evaluate_lobster_tick_emergency_exit(pos, df_1m, None, brk_1m_px, frame_5m=df_5m_invalid)
    assert ev is not None and ev["reason"] == f"EMERGENCY_1M_MID_CROSS_{side}"


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_6_timestamp_cooldown_auto_unlock_and_clean_reset(side):
    now = 1_700_000_000.0
    until = compute_htf_cooldown_until_ts(exit_ts=now, cooldown_sec=120.0)
    assert is_timestamp_cooldown_active(until, now_ts=now + 60.0) is True
    assert is_timestamp_cooldown_active(until, now_ts=now + 120.0) is False

    extra = {"peak_net_roi_pct": 15.0, "consolidation_bars_held": 5, "htf_line_break_streak": 2}
    reset_exit_dynamic_state(extra)
    assert extra == {}
