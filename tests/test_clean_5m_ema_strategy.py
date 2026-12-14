"""Clean unit tests for pure 5M EMA mid entry gate + fast/medium/slow 3-exit (with anti-single-bar whipsaw)."""

import pandas as pd
import pytest

from core.services.entry_firewall import (
    _CONSEC_LOSS_STATE,
    _ENTRY_RATE_TIMESTAMPS,
    evaluate_pure_5m_ema_mid_entry,
    persist_entry_timestamp,
    persist_exit_outcome,
)
from core.services.exits.lobster_three_layer_exit import (
    evaluate_lobster_tick_emergency_exit,
)


def _make_1m(rows):
    df = pd.DataFrame(rows)
    df["is_closed"] = True
    return df


def _make_5m(mids, atr=0.002):
    rows = []
    for i, m in enumerate(mids):
        rows.append({
            "timestamp": 1_700_000_000_000 + i * 300_000,
            "open": m,
            "high": m + atr,
            "low": m - atr,
            "close": m,
            "kc_middle": m,
            "atr": atr,
            "is_closed": True,
        })
    return pd.DataFrame(rows)


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_pure_5m_ema_mid_entry_gate_symmetric(side, tmp_path):
    """5M EMA mid flat / overextended / spread / daily -8% / 180s cooldown / 30m rate limit / valid entry."""
    s = 1.0 if side == "LONG" else -1.0
    sym = f"TEST_CLEAN_{side}"
    state_file = str(tmp_path / f"risk_{side}.json")
    _CONSEC_LOSS_STATE.pop(sym, None)
    _ENTRY_RATE_TIMESTAMPS.pop(sym, None)

    df_5m_ok = _make_5m([1.000, 1.000 + 0.001 * s], atr=0.002)
    df_1m_ok = _make_1m([
        {"timestamp": 1_700_000_000_000, "open": 1.000, "high": 1.002, "low": 0.998, "close": 1.000 + 0.0012 * s, "ema5": 1.000 + 0.0010 * s, "atr": 0.001},
        {"timestamp": 1_700_000_060_000, "open": 1.000 + 0.0012 * s, "high": 1.003, "low": 0.997, "close": 1.000 + 0.0020 * s, "ema5": 1.000 + 0.0016 * s, "atr": 0.001},
    ])

    # 1) Valid entry
    ok, code, _, _ = evaluate_pure_5m_ema_mid_entry(
        side, df_1m_ok, df_5m_ok, 1.000 + 0.0020 * s,
        symbol=sym, now_ts=1000.0, state_path=state_file,
    )
    assert ok is True
    assert code == f"PERMIT_PURE_5M_EMA_{side}"

    # 2) 5M EMA mid flat -> BLOCK_5M_EMA_MID_FLAT
    df_5m_flat = _make_5m([1.000, 1.00001], atr=0.002)
    ok_f, code_f, _, _ = evaluate_pure_5m_ema_mid_entry(
        side, df_1m_ok, df_5m_flat, 1.000 + 0.0020 * s,
        symbol=sym, now_ts=1000.0, state_path=state_file,
    )
    assert ok_f is False and code_f == "BLOCK_5M_EMA_MID_FLAT"

    # 3) Overextended (> 1.8 * 5M ATR) -> BLOCK_5M_EMA_MID_OVEREXTENDED
    df_1m_far = _make_1m([
        {"timestamp": 1_700_000_000_000, "open": 1.000, "high": 1.010, "low": 0.990, "close": 1.000 + 0.004 * s, "ema5": 1.000 + 0.003 * s, "atr": 0.001},
        {"timestamp": 1_700_000_060_000, "open": 1.000 + 0.004 * s, "high": 1.010, "low": 0.990, "close": 1.000 + 0.006 * s, "ema5": 1.000 + 0.005 * s, "atr": 0.001},
    ])
    ok_o, code_o, _, _ = evaluate_pure_5m_ema_mid_entry(
        side, df_1m_far, df_5m_ok, 1.000 + 0.006 * s,
        symbol=sym, now_ts=1000.0, state_path=state_file,
    )
    assert ok_o is False and code_o == "BLOCK_5M_EMA_MID_OVEREXTENDED"

    # 4) Wide spread -> BLOCK_SPREAD_TOO_WIDE
    ok_sp, code_sp, _, _ = evaluate_pure_5m_ema_mid_entry(
        side, df_1m_ok, df_5m_ok, 1.000,
        symbol=sym, now_ts=1000.0, bid_price=0.998, ask_price=1.002, state_path=state_file,
    )
    assert ok_sp is False and code_sp == "BLOCK_SPREAD_TOO_WIDE"

    # 5) Rate limit (2 entries in 30m -> 3rd blocked)
    persist_entry_timestamp(sym, now_ts=900.0, state_path=state_file)
    persist_entry_timestamp(sym, now_ts=950.0, state_path=state_file)
    ok_rl, code_rl, _, _ = evaluate_pure_5m_ema_mid_entry(
        side, df_1m_ok, df_5m_ok, 1.000 + 0.0020 * s,
        symbol=sym, now_ts=1000.0, state_path=state_file,
    )
    assert ok_rl is False and code_rl == "BLOCK_RATE_LIMIT_MAX_TRADES"

    # 6) Post-exit 180s cooldown & 2-loss 600s cooldown & daily -8% max loss
    _ENTRY_RATE_TIMESTAMPS.pop(sym, None)
    persist_exit_outcome(sym, side, 2.0, now_ts=1000.0, state_path=state_file)
    ok_cd1, code_cd1, _, _ = evaluate_pure_5m_ema_mid_entry(
        side, df_1m_ok, df_5m_ok, 1.000 + 0.0020 * s,
        symbol=sym, now_ts=1050.0, state_path=state_file,
    )
    assert ok_cd1 is False and code_cd1 == "COOLDOWN_POST_EXIT_3M"

    persist_exit_outcome(sym, side, -7.0, now_ts=1200.0, state_path=state_file)
    persist_exit_outcome(sym, side, -7.0, now_ts=1400.0, state_path=state_file)
    ok_dl, code_dl, _, _ = evaluate_pure_5m_ema_mid_entry(
        side, df_1m_ok, df_5m_ok, 1.000 + 0.0020 * s,
        symbol=sym, now_ts=1500.0, daily_starting_balance=150.0, state_path=state_file,
    )
    assert ok_dl is False and code_dl == "BLOCK_DAILY_MAX_LOSS"


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_three_exit_fast_medium_slow_and_anti_single_bar_whipsaw(side):
    """Fast/Medium/Slow exits + anti-single-bar 1M mid whipsaw confirmation (100% symmetric)."""
    s = 1.0 if side == "LONG" else -1.0
    df_5m_trend = _make_5m([1.000, 1.000 + 0.001 * s], atr=0.002)

    # 1) Fast exit 1: peak >= 4.0% and intrabar drawdown > 45% (current <= peak * 0.55)
    pos_fast = {
        "side": side,
        "entry_price": 1.000,
        "qty": 100.0,
        "leverage": 5.0,
        "position_uid": f"fast_{side}",
        "extra": {"_peak_roi_pos_key": f"fast_{side}", "peak_net_roi_pct": 6.0},
    }
    df_1m_base = _make_1m([
        {"timestamp": 1_700_000_000_000, "open": 1.000, "high": 1.002, "low": 0.998, "close": 1.000 + 0.005 * s, "kc_middle": 1.000, "ema5": 1.000 + 0.004 * s, "atr": 0.001},
        {"timestamp": 1_700_000_060_000, "open": 1.000 + 0.005 * s, "high": 1.006, "low": 0.994, "close": 1.000 + 0.006 * s, "kc_middle": 1.000, "ema5": 1.000 + 0.005 * s, "atr": 0.001},
    ])
    # current_price gives ~2.5% net ROI (<= 6.0 * 0.55 = 3.3%)
    ev_fast = evaluate_lobster_tick_emergency_exit(
        pos_fast, df_1m_base, None, 1.000 + 0.006 * s, frame_5m=df_5m_trend,
    )
    assert ev_fast is not None and ev_fast["reason"] == "EXIT_PEAK_INTRABAR_TRAIL"

    # 2) Anti-single-bar whipsaw: peak < 2.0%, 5M still trending, ONLY 1 bar crosses 1M KC mid -> HOLD!
    pos_whip = {
        "side": side,
        "entry_price": 1.000,
        "qty": 100.0,
        "leverage": 5.0,
        "position_uid": f"whip_{side}",
        "extra": {"_peak_roi_pos_key": f"whip_{side}", "peak_net_roi_pct": 0.5},
    }
    df_1m_single = _make_1m([
        # bar -2 still on favorable side of 1M mid
        {"timestamp": 1_700_000_000_000, "open": 1.000, "high": 1.003, "low": 0.997, "close": 1.000 + 0.0020 * s, "kc_middle": 1.000 + 0.0015 * s, "ema5": 1.000 + 0.0018 * s, "atr": 0.001},
        # bar -1 crosses 1M mid (still above 5M mid)
        {"timestamp": 1_700_000_060_000, "open": 1.000 + 0.0020 * s, "high": 1.003, "low": 0.997, "close": 1.000 + 0.0012 * s, "kc_middle": 1.000 + 0.0015 * s, "ema5": 1.000 + 0.0014 * s, "atr": 0.001},
    ])
    ev_single = evaluate_lobster_tick_emergency_exit(
        pos_whip, df_1m_single, None, 1.000 + 0.0012 * s, frame_5m=df_5m_trend,
    )
    assert ev_single is None
    assert pos_whip["extra"].get("htf_hold_status") == "HOLD_1M_MID_SINGLE_BAR_WAIT"

    # 3) 2 consecutive bars closed on adverse side of 1M KC mid -> EXIT_1M_MID_CONFIRMED_2BAR_*
    df_1m_two = _make_1m([
        {"timestamp": 1_700_000_000_000, "open": 1.000 + 0.0020 * s, "high": 1.003, "low": 0.997, "close": 1.000 + 0.0012 * s, "kc_middle": 1.000 + 0.0015 * s, "ema5": 1.000 + 0.0014 * s, "atr": 0.001},
        {"timestamp": 1_700_000_060_000, "open": 1.000 + 0.0012 * s, "high": 1.003, "low": 0.997, "close": 1.000 + 0.0011 * s, "kc_middle": 1.000 + 0.0015 * s, "ema5": 1.000 + 0.0013 * s, "atr": 0.001},
    ])
    ev_two = evaluate_lobster_tick_emergency_exit(
        pos_whip, df_1m_two, None, 1.000 + 0.0011 * s, frame_5m=df_5m_trend,
    )
    assert ev_two is not None and ev_two["reason"] == f"EXIT_1M_MID_CONFIRMED_2BAR_{side}"

    # 4) Slow exit: closed 1M breaks 5M EMA mid ± buffer -> EXIT_5M_EMA_MID_BREAK_*
    df_1m_break = _make_1m([
        {"timestamp": 1_700_000_000_000, "open": 1.000, "high": 1.003, "low": 0.997, "close": 1.000 + 0.001 * s, "kc_middle": 1.000, "ema5": 1.000, "atr": 0.001},
        {"timestamp": 1_700_000_060_000, "open": 1.000, "high": 1.003, "low": 0.997, "close": 1.000 - 0.002 * s, "kc_middle": 1.000, "ema5": 1.000 - 0.001 * s, "atr": 0.001},
    ])
    ev_slow = evaluate_lobster_tick_emergency_exit(
        pos_whip, df_1m_break, None, 1.000 - 0.001 * s, frame_5m=df_5m_trend,
    )
    assert ev_slow is not None and ev_slow["reason"] == f"EXIT_5M_EMA_MID_BREAK_{side}"
