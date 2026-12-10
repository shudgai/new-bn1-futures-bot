import pandas as pd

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


def test_1m_only_reversal_holds_when_3m_not_reversed():
    base = 1_800_000_000_000
    frame_1m = _make_frame([
        {"timestamp": base + 60_000, "kc_middle": 1.002},
        {"timestamp": base + 120_000, "kc_middle": 1.001},  # 1m DOWN
    ])
    frame_3m = _make_frame([
        {"timestamp": base + 60_000, "kc_middle": 1.000},
        {"timestamp": base + 120_000, "kc_middle": 1.002},  # 3m still UP
    ])
    pos = _make_pos(side="LONG", entry_price=1.0, leverage=5.0, entry_ts_ms=base)
    reason, ratio, _ = evaluate_lobster_three_layer_exit(frame_1m, pos, 1.001, frame_3m=frame_3m)
    assert reason is None
    assert ratio == 0.0


def test_1m_reversal_without_closed_5m_unlock_does_not_close():
    base = 1_800_000_000_000
    frame_1m = _make_frame([
        {"timestamp": base + 60_000, "kc_middle": 1.002},
        {"timestamp": base + 120_000, "kc_middle": 1.001},  # 1m DOWN
    ])
    frame_3m = _make_frame([
        {"timestamp": base + 60_000, "kc_middle": 1.003},
        {"timestamp": base + 120_000, "kc_middle": 1.001},  # 3m DOWN
    ])
    pos = _make_pos(side="LONG", entry_price=1.0, leverage=5.0, entry_ts_ms=base)
    reason, ratio, details = evaluate_lobster_three_layer_exit(frame_1m, pos, 1.001, frame_3m=frame_3m)
    assert reason is None
    assert ratio == 0.0
    assert details["reason"] == "HOLD"


def test_7_tier_lock_is_skipped_when_profit_lock_disabled():
    assert compute_ladder_lock_state(2.6) == (1, 0.5)
    assert compute_ladder_lock_state(9.0) == (4, 5.8)
    assert compute_ladder_lock_state(18.0) == (7, 15.0)

    base = 1_800_000_000_000
    frame_1m = _make_frame([
        {"timestamp": base + 60_000, "kc_middle": 1.000},
        {"timestamp": base + 120_000, "kc_middle": 1.001},
    ])
    frame_3m = _make_frame([
        {"timestamp": base + 60_000, "kc_middle": 1.000},
        {"timestamp": base + 120_000, "kc_middle": 1.001},
    ])
    pos = _make_pos(
        side="LONG", entry_price=1.0, leverage=5.0, entry_ts_ms=base,
        extra={"peak_net_roe": 2.6, "net_roi_profit_lock_state": {"tier": 1, "locked_roi_floor": 0.5}},
    )
    reason, ratio, _ = evaluate_lobster_three_layer_exit(frame_1m, pos, 1.0017, frame_3m=frame_3m)
    assert reason is None
    assert ratio == 0.0
    assert "peak_net_roe" not in pos["extra"]
    assert "net_roi_profit_lock_state" not in pos["extra"]


def test_kc_outer_peak_and_valley_turn_exit():
    base = 1_800_000_000_000
    # LONG: t-2 above kc_upper, t-1 turns down (close < open)
    frame_long = _make_frame([
        {"timestamp": base + 60_000, "open": 1.00, "high": 1.02, "low": 1.00, "close": 1.018, "kc_upper": 1.015, "kc_lower": 0.985, "kc_middle": 1.000},
        {"timestamp": base + 120_000, "open": 1.018, "high": 1.019, "low": 1.012, "close": 1.014, "kc_upper": 1.015, "kc_lower": 0.985, "kc_middle": 1.001},
    ])
    pos_long = _make_pos(side="LONG", entry_price=1.0, leverage=5.0, entry_ts_ms=base)
    reason, ratio, _ = evaluate_lobster_three_layer_exit(frame_long, pos_long, 1.014)
    assert reason == "KC_OUTER_PEAK_TURN"
    assert ratio == 1.0

    # SHORT: t-2 below kc_lower, t-1 turns up (close > open)
    frame_short = _make_frame([
        {"timestamp": base + 60_000, "open": 1.00, "high": 1.00, "low": 0.980, "close": 0.982, "kc_upper": 1.015, "kc_lower": 0.985, "kc_middle": 1.000},
        {"timestamp": base + 120_000, "open": 0.982, "high": 0.988, "low": 0.981, "close": 0.986, "kc_upper": 1.015, "kc_lower": 0.985, "kc_middle": 0.999},
    ])
    pos_short = _make_pos(side="SHORT", entry_price=1.0, leverage=5.0, entry_ts_ms=base)
    reason, ratio, _ = evaluate_lobster_three_layer_exit(frame_short, pos_short, 0.986)
    assert reason == "KC_OUTER_VALLEY_TURN"
    assert ratio == 1.0
