import pandas as pd
import pytest

from core.services.exits.lobster_three_layer_exit import (
    compute_ladder_lock_state,
    evaluate_lobster_three_layer_exit,
)


def _make_frame(rows):
    df = pd.DataFrame(rows)
    if "open_time" not in df.columns and "timestamp" in df.columns:
        df["open_time"] = df["timestamp"]
    return df


def _make_pos(side="LONG", entry_price=1.0, leverage=5.0, quantity=100.0, entry_ts_ms=1000, extra=None):
    return {
        "side": side,
        "entry_price": entry_price,
        "leverage": leverage,
        "quantity": quantity,
        "entry_kline_open_time": entry_ts_ms,
        "extra": extra if extra is not None else {},
    }


def test_layer1_long_partial_50_and_preserves_peak_and_ladder():
    # Entry at 1.0, 5x leverage. Current price 1.01 -> raw +1.0% - 0.1% fee = +0.9% * 5 = +4.5% net ROE
    frame = _make_frame([
        {"timestamp": 2000, "open": 1.00, "high": 1.01, "low": 0.99, "close": 1.005, "ma5": 1.002, "kc_upper": 1.015, "kc_lower": 0.985, "kc_middle": 1.000},
        # t-1: touches kc_upper (1.015), long upper wick: range=0.02, upper_wick=1.02-1.005=0.015 (>0.01)
        {"timestamp": 3000, "open": 1.002, "high": 1.020, "low": 1.000, "close": 1.005, "ma5": 1.004, "kc_upper": 1.015, "kc_lower": 0.985, "kc_middle": 1.001},
        # t (forming, ignored)
        {"timestamp": 4000, "open": 1.005, "high": 1.010, "low": 1.000, "close": 1.010, "ma5": 1.005, "kc_upper": 1.015, "kc_lower": 0.985, "kc_middle": 1.002},
    ])
    pos = _make_pos(side="LONG", entry_price=1.0, leverage=5.0, quantity=100.0, entry_ts_ms=1000)
    reason, ratio, details = evaluate_lobster_three_layer_exit(frame, pos, 1.01, min_notional=5.0)
    assert reason == "KC_OUTER_PARTIAL_50"
    assert ratio == 0.5
    assert pos["extra"]["peak_net_roe"] == pytest.approx(4.6, abs=0.01)
    assert pos["extra"]["net_roi_profit_lock_state"]["tier"] == 2
    assert pos["extra"]["net_roi_profit_lock_state"]["locked_roi_floor"] == pytest.approx(1.8, abs=0.01)


def test_layer1_min_notional_forces_full_close():
    frame = _make_frame([
        {"timestamp": 2000, "open": 1.00, "high": 1.01, "low": 0.99, "close": 1.005, "ma5": 1.002, "kc_upper": 1.015, "kc_lower": 0.985, "kc_middle": 1.000},
        {"timestamp": 3000, "open": 1.002, "high": 1.020, "low": 1.000, "close": 1.005, "ma5": 1.004, "kc_upper": 1.015, "kc_lower": 0.985, "kc_middle": 1.001},
        {"timestamp": 4000, "open": 1.005, "high": 1.010, "low": 1.000, "close": 1.010, "ma5": 1.005, "kc_upper": 1.015, "kc_lower": 0.985, "kc_middle": 1.002},
    ])
    # quantity=8 -> 50% remaining = 4 * 1.01 = 4.04 < 5.0 min_notional -> 100% full close
    pos = _make_pos(side="LONG", entry_price=1.0, leverage=5.0, quantity=8.0, entry_ts_ms=1000)
    reason, ratio, details = evaluate_lobster_three_layer_exit(frame, pos, 1.01, min_notional=5.0)
    assert reason == "KC_OUTER_FULL_MIN_NOTIONAL"
    assert ratio == 1.0


def test_layer2_7_tier_ladder_lock():
    # Tier 1: peak 2.6% -> floor 0.5%
    t1, f1 = compute_ladder_lock_state(2.6)
    assert (t1, f1) == (1, 0.5)
    # Tier 4: peak 9.0% -> floor 5.8%
    t4, f4 = compute_ladder_lock_state(9.0)
    assert (t4, f4) == (4, 5.8)
    # Tier 7: peak 18.0% -> floor 15.0%
    t7, f7 = compute_ladder_lock_state(18.0)
    assert (t7, f7) == (7, 15.0)

    # Simulate pullback to +0.5% after peak +2.6%
    frame = _make_frame([
        {"timestamp": 2000, "open": 1.00, "high": 1.00, "low": 1.00, "close": 1.00, "ma5": 1.00, "kc_upper": 1.05, "kc_lower": 0.95, "kc_middle": 1.00},
        {"timestamp": 3000, "open": 1.00, "high": 1.00, "low": 1.00, "close": 1.00, "ma5": 1.00, "kc_upper": 1.05, "kc_lower": 0.95, "kc_middle": 1.001},
        {"timestamp": 4000, "open": 1.00, "high": 1.00, "low": 1.00, "close": 1.00, "ma5": 1.00, "kc_upper": 1.05, "kc_lower": 0.95, "kc_middle": 1.002},
    ])
    pos = _make_pos(
        side="LONG", entry_price=1.0, leverage=5.0, quantity=100.0, entry_ts_ms=1000,
        extra={"peak_net_roe": 2.6, "net_roi_profit_lock_state": {"tier": 1, "locked_roi_floor": 0.5}},
    )
    # price 1.0017 -> strictly <= 0.5% floor
    reason, ratio, _ = evaluate_lobster_three_layer_exit(frame, pos, 1.0017)
    assert reason == "LADDER_LOCK_TIER_1"
    assert ratio == 1.0


def test_layer3_1m_kc_midline_reversal_full_close(monkeypatch):
    import core.services.lobster_5m_policy as l5p

    monkeypatch.setattr(
        l5p,
        "lobster_htf_midline_exit_evidence",
        lambda frame, side, position=None: {"side": side, "reason": "KC_1M_MIDLINE_REVERSAL"},
    )
    base = 1_800_000_000_000
    frame = _make_frame([
        {"timestamp": base + 60_000, "open": 1.00, "high": 1.00, "low": 1.00, "close": 1.00, "ma5": 1.00, "kc_upper": 1.05, "kc_lower": 0.95, "kc_middle": 1.000},
        {"timestamp": base + 120_000, "open": 1.00, "high": 1.00, "low": 1.00, "close": 1.00, "ma5": 1.00, "kc_upper": 1.05, "kc_lower": 0.95, "kc_middle": 1.002},
        {"timestamp": base + 180_000, "open": 1.00, "high": 1.00, "low": 1.00, "close": 1.00, "ma5": 1.00, "kc_upper": 1.05, "kc_lower": 0.95, "kc_middle": 1.001},
    ])
    pos = _make_pos(side="LONG", entry_price=1.0, leverage=5.0, quantity=100.0, entry_ts_ms=base)
    reason, ratio, details = evaluate_lobster_three_layer_exit(frame, pos, 1.001)
    assert reason == "KC_1M_MIDLINE_REVERSAL"
    assert ratio == 1.0
    assert details["exit_reason"] == "KC_1M_MIDLINE_REVERSAL"
