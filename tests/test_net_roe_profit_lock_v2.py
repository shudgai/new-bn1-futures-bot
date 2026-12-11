"""Tests for the 5-point staged Net ROE floor policy."""

import time
import pytest

from core.services.exits.net_roe_profit_lock import (
    evaluate_net_roe_profit_lock,
    calculate_net_roe_pct,
)
from core.services.exits.htf_only_exit import (
    POSITION_EXIT_POLICY_CONFIG,
    evaluate_htf_only_ordinary_exit,
    evaluate_sl_lock_unlock,
)


def _make_pos(side="LONG", entry=100.0, qty=10.0, leverage=10.0, uid="uid_1", funding_fee=0.0):
    return {
        "symbol": "BTC/USDT",
        "side": side,
        "entry_price": entry,
        "qty": qty,
        "leverage": leverage,
        "position_uid": uid,
        "funding_fee": funding_fee,
    }


def test_net_roe_below_10_does_not_arm():
    pos = _make_pos(side="LONG", entry=100.0, qty=10.0, leverage=10.0, uid="u1")
    # +0.3% price -> ~3% gross ROE (< 10% net ROE)
    should_exit, reason, meta = evaluate_net_roe_profit_lock(pos, 100.3)
    assert should_exit is False
    assert reason is None
    assert meta["profit_lock_active"] is False
    assert meta["profit_lock_floor"] is None


def test_net_roe_stage1_10pct_arms_floor_5():
    pos = _make_pos(side="LONG", entry=100.0, qty=10.0, leverage=10.0, uid="u2")
    # +1.5% price -> ~15% gross ROE -> crosses the +10% net threshold.
    should_exit, _, meta = evaluate_net_roe_profit_lock(pos, 101.5)
    assert should_exit is False
    assert meta["profit_lock_active"] is True
    assert meta["profit_lock_stage"] == 1
    assert meta["profit_lock_floor"] == pytest.approx(
        5.0,
    )
    peak_before = meta["peak_net_roe"]

    # Pullback remains above the locked floor; peak must not decrease.
    should_exit2, _, meta2 = evaluate_net_roe_profit_lock(pos, 101.2)
    assert should_exit2 is False
    assert meta2["peak_net_roe"] == peak_before

    # Pullback below the locked floor triggers the policy helper.
    should_exit3, reason3, meta3 = evaluate_net_roe_profit_lock(pos, 100.5)
    assert should_exit3 is True
    assert reason3 == "EXIT_BY_NET_ROE_PROFIT_LOCK"
    assert meta3["peak_net_roe"] == peak_before


@pytest.mark.parametrize(
    "peak_target,expected_floor",
    [
        (10.0, 5.0),
        (13.0, 5.0),
        (15.0, 10.0),
        (20.0, 15.0),
        (25.0, 20.0),
    ],
)
def test_net_roe_stage2_trailing_floors(peak_target, expected_floor):
    pos = _make_pos(side="LONG", entry=100.0, qty=10.0, leverage=10.0, uid=f"u_{peak_target}")
    pos["net_roe_profit_lock_state"] = {
        "position_uid": pos["position_uid"],
        "profit_lock_active": True,
        "peak_net_roe": peak_target,
        "profit_lock_floor": expected_floor,
        "profit_lock_stage": 1 if peak_target < 20 else 2,
        "profit_lock_version": "NET_ROE_5_POINT_STAGES_V2",
    }
    # Current price gives ~peak_target - 1% (above floor) -> hold
    should_exit, _, meta = evaluate_net_roe_profit_lock(pos, 100.0 + (peak_target - 1.0) / 10.0)
    assert meta["profit_lock_stage"] == max(1, int((peak_target - 10.0) // 5.0) + 1)
    assert pytest.approx(meta["profit_lock_floor"], abs=1e-6) == expected_floor
    assert should_exit is False


def test_new_position_uid_resets_lock_state():
    pos = _make_pos(side="LONG", entry=100.0, qty=10.0, leverage=10.0, uid="old_uid")
    evaluate_net_roe_profit_lock(pos, 101.5)
    assert pos["profit_lock_active"] is True
    assert pos["peak_net_roe"] > 10.0

    # New position_uid must not inherit old peak
    pos["position_uid"] = "new_uid"
    should_exit, _, meta = evaluate_net_roe_profit_lock(pos, 100.2)
    assert should_exit is False
    assert meta["profit_lock_active"] is False
    assert meta["peak_net_roe"] < 5.0


def test_funding_fee_included_in_net_roe():
    pos_no_fund = _make_pos(side="SHORT", entry=100.0, qty=10.0, leverage=10.0, uid="s1", funding_fee=0.0)
    pos_with_fund = _make_pos(side="SHORT", entry=100.0, qty=10.0, leverage=10.0, uid="s2", funding_fee=5.0)
    roe1 = calculate_net_roe_pct(pos_no_fund, 99.0)
    roe2 = calculate_net_roe_pct(pos_with_fund, 99.0)
    assert roe1 is not None and roe2 is not None
    assert pytest.approx(roe1 - roe2, abs=1e-6) == 5.0


def test_net_roe_uses_initial_margin_after_fees_and_funding():
    pos = _make_pos(side="LONG", entry=100.0, qty=10.0, leverage=10.0, uid="costs")
    pos.update({
        "initial_margin": 40.0,
        "margin": 100.0,
        "entry_fee": 1.0,
        "fee_rate": 0.001,
        "slippage_pct": 0.0005,
        "accumulated_funding_fee": 0.5,
    })

    net_roe = calculate_net_roe_pct(pos, 100.6)
    assert net_roe == pytest.approx(7.4775)
    should_exit, _, below_threshold = evaluate_net_roe_profit_lock(pos, 100.6)
    assert should_exit is False
    assert below_threshold["profit_lock_active"] is False

    should_exit, _, above_threshold = evaluate_net_roe_profit_lock(pos, 100.8)
    assert should_exit is False
    assert above_threshold["profit_lock_active"] is True
    assert above_threshold["profit_lock_floor"] == pytest.approx(5.0)


def test_startup_policy_config_values():
    cfg = POSITION_EXIT_POLICY_CONFIG
    assert cfg["policy"] == "1M_MIDLINE_REVERSAL_OR_HTF_STRUCTURE_OR_NET_ROE_LOCK"
    assert cfg["ordinary_exit_1m_enabled"] is True
    assert cfg["profit_lock_start_net_roe"] == 10
    assert cfg["profit_lock_initial_floor_net_roe"] == 5
    assert cfg["profit_lock_stage_interval_net_roe"] == 5
    assert cfg["profit_lock_floor_increment_net_roe"] == 5
    assert cfg["profit_lock_fixed_giveback_percentage_points"] == 5
    assert cfg["profit_lock_evaluation"] == "5M_CLOSED_BAR_AND_LIVE_QUOTE"
