"""5-scenario unit tests for the EMA5-in-KC-center agile pre-entry firewall."""

import pandas as pd

from core.services.entry_firewall import evaluate_ema5_kc_center_firewall
from core.services.exits.lobster_three_layer_exit import evaluate_lobster_tick_emergency_exit


def _make_bars(
    n: int,
    *,
    close: float = 1.000,
    open_p: float | None = None,
    ema5: float = 1.000,
    prev_ema5: float | None = None,
    kc_mid: float = 1.000,
    kc_width: float = 0.020,
) -> pd.DataFrame:
    rows = []
    half = kc_width / 2.0
    for i in range(n):
        c = close
        o = close if open_p is None else open_p
        e5 = (prev_ema5 if (prev_ema5 is not None and i < n - 1) else ema5)
        rows.append(
            {
                "open_time": 1_700_000_000_000 + i * 60_000,
                "open": o,
                "high": max(o, c) + 0.001,
                "low": min(o, c) - 0.001,
                "close": c,
                "ema5": e5,
                "kc_middle": kc_mid,
                "kc_upper": kc_mid + half,
                "kc_lower": kc_mid - half,
                "atr": 0.004,
                "is_closed": True,
            }
        )
    return pd.DataFrame(rows)


def test_scenario_a_ema5_in_kc_center_blocks_without_cooldown():
    # abs(1.001 - 1.000) / 0.020 = 0.05 < 0.08 -> BLOCK_EMA5_IN_KC_CENTER, cooldown_applied=False
    df_1m = _make_bars(32, close=1.002, ema5=1.001, prev_ema5=1.0005, kc_mid=1.000, kc_width=0.020)
    df_3m = _make_bars(32, close=1.002, ema5=1.002, kc_mid=1.000, kc_width=0.020)
    ok, code, det = evaluate_ema5_kc_center_firewall("LONG", df_1m, df_3m)
    assert ok is False
    assert code == "BLOCK_EMA5_IN_KC_CENTER"
    assert det["cooldown_applied"] is False


def test_scenario_b_current_bar_escapes_center_allows_doji_immediately():
    # Current bar [-1] escapes >= 8% (abs(1.002 - 1.000)/0.020 = 0.10), doji (open == close), prev_ema5 was inside center
    df_1m = _make_bars(32, close=1.003, open_p=1.003, ema5=1.002, prev_ema5=1.0005, kc_mid=1.000, kc_width=0.020)
    df_3m = _make_bars(32, close=1.003, ema5=1.001, kc_mid=1.000, kc_width=0.020)
    ok, code, det = evaluate_ema5_kc_center_firewall("LONG", df_1m, df_3m)
    assert ok is True
    assert code == "PERMIT_EMA5_OUTSIDE_KC_CENTER"
    assert det["ema5_kc_center_ratio_pct"] == "10.0%"


def test_scenario_c_1m_escapes_but_3m_counter_trend_blocked():
    # 1m LONG escaped center, but 3m ema5 < kc_mid (counter-trend) -> blocked
    df_1m = _make_bars(32, close=1.004, ema5=1.002, prev_ema5=1.001, kc_mid=1.000, kc_width=0.020)
    df_3m = _make_bars(32, close=0.998, ema5=0.998, kc_mid=1.000, kc_width=0.020)
    ok, code, det = evaluate_ema5_kc_center_firewall("LONG", df_1m, df_3m)
    assert ok is False
    assert code == "BLOCK_EMA5_IN_KC_CENTER"
    assert det["sub_reason"] == "3M_COUNTER_TREND_LONG"


def test_scenario_d_dead_fish_narrow_kc_channel_blocked():
    # kc_width / kc_mid = 0.0010 / 1.000 = 0.0010 < 0.0015 -> blocked
    df_1m = _make_bars(32, close=1.0005, ema5=1.0002, prev_ema5=1.0001, kc_mid=1.000, kc_width=0.0010)
    df_3m = _make_bars(32, close=1.0005, ema5=1.0002, kc_mid=1.000, kc_width=0.0010)
    ok, code, det = evaluate_ema5_kc_center_firewall("LONG", df_1m, df_3m)
    assert ok is False
    assert code == "BLOCK_EMA5_IN_KC_CENTER"
    assert det["sub_reason"] == "DEAD_FISH_NARROW_KC"


def test_scenario_e_open_position_exit_unaffected_when_ema5_in_center():
    # Even when EMA5 is right in KC center, emergency exit / trailing TP is completely unaffected
    df_1m_center = _make_bars(32, close=1.000, ema5=1.000, kc_mid=1.000, kc_width=0.020)
    df_3m_center = _make_bars(32, close=1.000, ema5=1.000, kc_mid=1.000, kc_width=0.020)
    pos_long = {
        "side": "LONG",
        "entry_price": 1.000,
        "qty": 100.0,
        "leverage": 5.0,
        "position_uid": "pos-e",
        "extra": {"_peak_roi_pos_key": "pos-e", "peak_net_roi_pct": 9.0},
    }
    ev = evaluate_lobster_tick_emergency_exit(pos_long, df_1m_center, df_3m_center, 1.008)  # ~3.5% < 5% floor
    assert ev is not None
    assert ev["reason"] == "EMERGENCY_HIGH_TIER1_LOCK_LONG"


def test_flat_scenario_a_and_b_blocks_flat_then_instant_unlock_same_bar():
    # Scenario A: 1m EMA5 outside ±8% center, but slope_ratio = 0.0001 / 0.020 = 0.005 < 0.008 -> BLOCK_EMA5_FLAT, no cooldown
    df_1m_flat = _make_bars(32, close=1.005, ema5=1.0021, prev_ema5=1.0020, kc_mid=1.000, kc_width=0.020)
    df_3m = _make_bars(32, close=1.005, ema5=1.002, kc_mid=1.000, kc_width=0.020)
    ok_a, code_a, det_a = evaluate_ema5_kc_center_firewall("LONG", df_1m_flat, df_3m)
    assert ok_a is False
    assert code_a == "BLOCK_EMA5_FLAT"
    assert det_a["cooldown_applied"] is False

    # Scenario B: Immediately after A, current bar pulls EMA5 so slope_ratio = 0.0002 / 0.020 = 0.010 >= 0.008 -> instant unlock!
    df_1m_break = _make_bars(32, close=1.006, ema5=1.0022, prev_ema5=1.0020, kc_mid=1.000, kc_width=0.020)
    ok_b, code_b, det_b = evaluate_ema5_kc_center_firewall("LONG", df_1m_break, df_3m)
    assert ok_b is True
    assert code_b == "PERMIT_EMA5_OUTSIDE_KC_CENTER"


def test_flat_scenario_c_equal_ema5_strictly_blocked():
    # ema5 == prev_ema5 -> strictly blocked even if outside center
    df_1m_eq = _make_bars(32, close=1.005, ema5=1.0020, prev_ema5=1.0020, kc_mid=1.000, kc_width=0.020)
    df_3m = _make_bars(32, close=1.005, ema5=1.002, kc_mid=1.000, kc_width=0.020)
    ok_c, code_c, _ = evaluate_ema5_kc_center_firewall("LONG", df_1m_eq, df_3m)
    assert ok_c is False
    assert code_c == "BLOCK_EMA5_FLAT"


def test_flat_scenario_d_open_position_exit_unaffected_when_ema5_flat():
    df_1m_flat = _make_bars(32, close=1.002, ema5=1.0020, prev_ema5=1.0020, kc_mid=1.000, kc_width=0.020)
    df_3m = _make_bars(32, close=1.002, ema5=1.002, kc_mid=1.000, kc_width=0.020)
    pos_short = {
        "side": "SHORT",
        "entry_price": 1.000,
        "qty": 100.0,
        "leverage": 5.0,
        "position_uid": "pos-d",
        "extra": {"_peak_roi_pos_key": "pos-d", "peak_net_roi_pct": 9.0},
    }
    ev = evaluate_lobster_tick_emergency_exit(pos_short, df_1m_flat, df_3m, 0.992)  # ~3.5% < 5% floor
    assert ev is not None
    assert ev["reason"] == "EMERGENCY_HIGH_TIER1_LOCK_SHORT"
