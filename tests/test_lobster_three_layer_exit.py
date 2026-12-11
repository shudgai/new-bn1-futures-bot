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


def test_legacy_7_tier_lock_is_skipped_when_profit_lock_disabled(monkeypatch):
    import core.config

    monkeypatch.setattr(core.config, "ENABLE_PROFIT_LOCK", False)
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


@pytest.mark.parametrize("as_snapshot", [False, True])
def test_enabled_net_roe_lock_uses_v2_floor_and_persists_position_state(
    as_snapshot, monkeypatch,
):
    import core.config
    from core.models.trading_types import PositionSnapshot, Side
    from core.services.lobster_5m_policy import lobster_close_authority_problem

    monkeypatch.setattr(core.config, "PORT", 8006)
    monkeypatch.setattr(core.config, "ENABLE_PROFIT_LOCK", True)
    if as_snapshot:
        position = PositionSnapshot(
            symbol="LOBSTER/USDT",
            side=Side.LONG,
            entry_price=100.0,
            qty=10.0,
            leverage=10.0,
            margin=100.0,
        )
    else:
        position = _make_pos(
            side="LONG", entry_price=100.0, leverage=10.0, quantity=10.0,
        )
        position.update({"symbol": "LOBSTER/USDT", "margin": 100.0})

    frame = _make_frame([])
    reason, ratio, _ = evaluate_lobster_three_layer_exit(
        frame, position, 100.7,
    )
    assert reason is None
    assert ratio == 0.0
    extra = position.extra if as_snapshot else position["extra"]
    assert extra["net_roe_profit_lock_state"]["profit_lock_active"] is False

    reason, ratio, _ = evaluate_lobster_three_layer_exit(
        frame, position, 101.5,
    )
    assert reason is None
    assert ratio == 0.0
    lock_state = extra["net_roe_profit_lock_state"]
    assert lock_state["profit_lock_active"] is True
    assert lock_state["profit_lock_floor"] == 5.0

    reason, ratio, details = evaluate_lobster_three_layer_exit(
        frame, position, 100.5,
    )
    assert reason == "EXIT_BY_NET_ROE_PROFIT_LOCK"
    assert ratio == 1.0
    assert details["lock_type"] == "NET_ROE_5_POINT_STAGES_V2"
    assert details["current_net_roe_pct"] < details["floor_net_roe_pct"]
    assert lobster_close_authority_problem(
        "LOBSTER/USDT", "LONG", reason, frame,
        position=position, current_price=100.5,
    ) is None


def test_kc_outer_turn_does_not_close_without_confirmed_htf_reversal():
    base = 1_800_000_000_000
    # LONG: t-2 above kc_upper, t-1 turns down (close < open)
    frame_long = _make_frame([
        {"timestamp": base + 60_000, "open": 1.00, "high": 1.02, "low": 1.00, "close": 1.018, "kc_upper": 1.015, "kc_lower": 0.985, "kc_middle": 1.000},
        {"timestamp": base + 120_000, "open": 1.018, "high": 1.019, "low": 1.012, "close": 1.014, "kc_upper": 1.015, "kc_lower": 0.985, "kc_middle": 1.001},
    ])
    pos_long = _make_pos(side="LONG", entry_price=1.0, leverage=5.0, entry_ts_ms=base)
    reason, ratio, _ = evaluate_lobster_three_layer_exit(frame_long, pos_long, 1.014)
    assert reason is None
    assert ratio == 0.0

    # SHORT: t-2 below kc_lower, t-1 turns up (close > open)
    frame_short = _make_frame([
        {"timestamp": base + 60_000, "open": 1.00, "high": 1.00, "low": 0.980, "close": 0.982, "kc_upper": 1.015, "kc_lower": 0.985, "kc_middle": 1.000},
        {"timestamp": base + 120_000, "open": 0.982, "high": 0.988, "low": 0.981, "close": 0.986, "kc_upper": 1.015, "kc_lower": 0.985, "kc_middle": 0.999},
    ])
    pos_short = _make_pos(side="SHORT", entry_price=1.0, leverage=5.0, entry_ts_ms=base)
    reason, ratio, _ = evaluate_lobster_three_layer_exit(frame_short, pos_short, 0.986)
    assert reason is None
    assert ratio == 0.0
