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


def test_1m_and_3m_simultaneous_reversal_closes_all():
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
    assert reason == "KC_1M_3M_MIDLINE_REVERSAL"
    assert ratio == 1.0
    assert details["exit_reason"] == "KC_1M_3M_MIDLINE_REVERSAL"


def test_7_tier_ladder_lock():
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
    assert reason == "LADDER_LOCK_TIER_1"
    assert ratio == 1.0
