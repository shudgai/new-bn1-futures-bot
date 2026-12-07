import pandas as pd
import pytest

from core.services.exits.staged_profit_lock import (
    evaluate_net_roi_staged_profit_lock,
    last_closed_5m_lock_reference,
)


def _position(side="LONG"):
    return {
        "symbol": "LOBSTER/USDT",
        "side": side,
        "entry_price": 100.0,
        "qty": 1.0,
        "leverage": 5.0,
        "initial_margin": 20.0,
        "fee_rate": 0.0,
        "slippage_pct": 0.0,
        "position_uid": f"{side}-position",
    }


def _closed_5m(price, atr=1.0):
    frame = pd.DataFrame([{
        "timestamp": 1_800_000_000_000,
        "open": price,
        "high": price + atr * 0.2,
        "low": price - atr * 0.2,
        "close": price,
        "atr": atr,
        "is_closed": True,
    }])
    frame.attrs.update(timeframe_ms=300_000, is_closed_only=True)
    return frame


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_profit_lock_needs_both_closed_5m_bar_and_live_quote(side):
    position = _position(side)
    peak = 106.0 if side == "LONG" else 94.0  # +30% net ROE
    trigger = 104.0 if side == "LONG" else 96.0  # +20% net ROE
    recovered = 105.2 if side == "LONG" else 94.8

    _, _, armed = evaluate_net_roi_staged_profit_lock(
        position, peak, side,
        confirmation_price=peak,
        atr_5m=1.0,
    )
    assert armed["peak_net_roi"] == pytest.approx(30.0)
    assert armed["trailing_giveback_roe_pct"] == pytest.approx(5.0)
    assert armed["locked_roi_floor"] == pytest.approx(25.0)

    hit, _, state = evaluate_net_roi_staged_profit_lock(
        position, trigger, side,
        confirmation_price=recovered,
    )
    assert hit is False  # quote is through the floor, but closed 5m candle recovered
    assert state["locked_roi_floor"] == pytest.approx(25.0)

    hit, reason, state = evaluate_net_roi_staged_profit_lock(
        position, trigger, side,
        confirmation_price=trigger,
    )
    assert hit is True
    assert reason == "EXIT_BY_NET_ROI_STAGED_PROFIT_LOCK"
    assert state["confirmation_net_roi"] == pytest.approx(20.0)


@pytest.mark.parametrize(
    ("peak_roe", "expected_floor"),
    [(9.99, 0.0), (10.0, 5.0), (14.99, 5.0), (15.0, 10.0), (20.0, 15.0), (25.0, 20.0)],
)
def test_floor_schedule_meets_milestones_and_never_arms_early(peak_roe, expected_floor):
    position = _position()
    quote = 100.0 + peak_roe * 0.2
    _, _, state = evaluate_net_roi_staged_profit_lock(
        position, quote, "LONG", confirmation_price=quote,
    )
    assert state["peak_net_roi"] == pytest.approx(peak_roe)
    assert state["locked_roi_floor"] == pytest.approx(expected_floor)


def test_floor_does_not_trigger_when_live_quote_recovers_above_it():
    position = _position()
    evaluate_net_roi_staged_profit_lock(
        position, 106.0, "LONG", confirmation_price=106.0, atr_5m=1.0,
    )

    hit, _, state = evaluate_net_roi_staged_profit_lock(
        position, 105.2, "LONG", confirmation_price=105.0,
    )
    assert hit is False
    assert state["locked_roi_floor"] == pytest.approx(25.0)


def test_5m_reference_requires_verified_close_and_atr():
    frame = _closed_5m(101.0, atr=0.5)
    ref = last_closed_5m_lock_reference(frame)
    assert ref == {"close": 101.0, "atr": 0.5}

    frame.loc[0, "is_closed"] = False
    assert last_closed_5m_lock_reference(frame) is None


def test_fixed_five_point_giveback_and_floor_only_rises():
    position = _position()
    _, _, state = evaluate_net_roi_staged_profit_lock(
        position, 106.0, "LONG", confirmation_price=106.0, atr_5m=1.0,
    )
    assert state["locked_roi_floor"] == pytest.approx(25.0)

    _, _, state = evaluate_net_roi_staged_profit_lock(
        position, 108.0, "LONG", confirmation_price=108.0, atr_5m=2.0,
    )
    assert state["trailing_giveback_roe_pct"] == pytest.approx(5.0)
    assert state["locked_roi_floor"] == pytest.approx(35.0)


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_rule_upgrade_recovers_peak_from_position_favorable_price(side):
    position = _position(side)
    position["peak_net_roi"] = 9.0
    position["peak_price" if side == "LONG" else "trough_price"] = (
        103.2 if side == "LONG" else 96.8
    )
    position["net_roi_profit_lock_state"] = {
        "rule": "NET_ROE_10_20_4_12_V1",
        "position_uid": position["position_uid"],
        "peak_net_roi": 9.0,
        "locked_roi_floor": 0.0,
    }
    current = 101.8 if side == "LONG" else 98.2

    _, _, state = evaluate_net_roi_staged_profit_lock(
        position, current, side, confirmation_price=current,
    )

    assert state["peak_net_roi"] > 15.0
    assert state["locked_roi_floor"] == pytest.approx(10.0)
