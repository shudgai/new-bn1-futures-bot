import pytest

from core.services.exits.staged_profit_lock import (
    calculate_staged_net_pnl_and_roe,
    evaluate_net_roi_staged_profit_lock,
)


def _net_position_for_roi(side):
    return {
        "side": side,
        "entry_price": 100.0,
        "qty": 10.0,
        "leverage": 5.0,
        "initial_margin": 200.0,
        "entry_fee": 1.0,
        "fee_rate": 0.001,
        "slippage_pct": 0.0,
        "peak_net_roi": 0.0,
        "locked_roi_floor": 0.0,
    }


def _price_for_net_roi(side, net_roi_pct):
    target_net_pnl = 200.0 * net_roi_pct / 100.0
    entry_fee = 1.0
    qty = 10.0
    fee_rate = 0.001
    if side == "LONG":
        return (target_net_pnl + 100.0 * qty + entry_fee) / (qty * (1.0 - fee_rate))
    return (100.0 * qty - entry_fee - target_net_pnl) / (qty * (1.0 + fee_rate))


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_net_roi_lock_uses_single_position_margin_and_trails_from_peak(side):
    position = _net_position_for_roi(side)
    net_pnl, net_roi, _, total_costs = calculate_staged_net_pnl_and_roe(
        position, _price_for_net_roi(side, 5.0), side,
    )
    assert net_pnl == pytest.approx(10.0)
    assert net_roi == pytest.approx(5.0)
    assert total_costs > 1.0

    hit, _, base_state = evaluate_net_roi_staged_profit_lock(
        position, _price_for_net_roi(side, 5.0), side,
    )
    assert hit is False
    assert base_state["peak_net_roi"] == pytest.approx(5.0)
    assert base_state["locked_roi_floor"] == pytest.approx(2.0)

    peak_hit, _, peak_state = evaluate_net_roi_staged_profit_lock(
        position, _price_for_net_roi(side, 13.0), side,
    )
    assert peak_hit is False
    assert peak_state["peak_net_roi"] == pytest.approx(13.0)
    assert peak_state["locked_roi_floor"] == pytest.approx(10.0)

    exit_hit, reason, exit_state = evaluate_net_roi_staged_profit_lock(
        position, _price_for_net_roi(side, 10.0), side,
    )
    assert exit_hit is True
    assert reason == "EXIT_BY_NET_ROI_STAGED_PROFIT_LOCK"
    assert exit_state["peak_net_roi"] == pytest.approx(13.0)
    assert exit_state["locked_roi_floor"] == pytest.approx(10.0)


def test_step4_net_roi_watermark_survives_state_machine_restart(tmp_path):
    import pandas as pd

    from core.models.trading_types import PositionStateMachine, Side
    from core.services.paper_dual_trend_policy import paper_staged_profit_lock
    from core.services.symbol_runner import _update_step4_net_lock

    state_path = tmp_path / "step4-position.json"
    sm = PositionStateMachine(symbol="龙虾/USDT", cooldown_bars_config=0)
    sm.on_entry(
        side=Side.LONG,
        entry_price=100.0,
        qty=10.0,
        leverage=5.0,
        margin=200.0,
        extra={
            "initial_margin": 200.0,
            "entry_fee": 1.0,
            "position_id": "roi-restart-position",
            "fee_rate": 0.001,
            "slippage_pct": 0.0,
        },
    )
    sm._state_filepath = str(state_path)

    _update_step4_net_lock(
        sm, sm.current_position, pd.DataFrame(),
        _price_for_net_roi("LONG", 13.0), persist=True,
    )
    restored = PositionStateMachine.load_from_file(str(state_path), symbol="龙虾/USDT")
    assert restored is not None
    assert restored.current_position.extra["peak_net_roi"] == pytest.approx(13.0)
    assert restored.current_position.extra["locked_roi_floor"] == pytest.approx(10.0)
    assert restored.current_position.extra["initial_margin"] == pytest.approx(200.0)
    assert paper_staged_profit_lock(
        restored.current_position.to_dict(),
        pd.DataFrame(),
        current_price=_price_for_net_roi("LONG", 10.0),
    ) == "EXIT_BY_NET_ROI_STAGED_PROFIT_LOCK"

    hit, _, state = evaluate_net_roi_staged_profit_lock(
        restored.current_position.to_dict(), _price_for_net_roi("LONG", 10.0), "LONG",
    )
    assert hit is True
    assert state["peak_net_roi"] == pytest.approx(13.0)


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_paper_net_roi_lock_uses_live_quotes_without_closed_candles(side):
    from core.services.paper_dual_trend_policy import paper_staged_profit_lock

    position = _net_position_for_roi(side)

    # No candle frame is available here: the live peak still arms the lock.
    assert paper_staged_profit_lock(
        position, None, _price_for_net_roi(side, 9.0),
    ) is None
    assert position["peak_net_roi"] == pytest.approx(9.0)
    assert position["locked_roi_floor"] == pytest.approx(6.0)

    # A quote above the floor holds; crossing the floor closes immediately.
    assert paper_staged_profit_lock(
        position, None, _price_for_net_roi(side, 6.1),
    ) is None
    assert paper_staged_profit_lock(
        position, None, _price_for_net_roi(side, 5.99),
    ) == "EXIT_BY_NET_ROI_STAGED_PROFIT_LOCK"
