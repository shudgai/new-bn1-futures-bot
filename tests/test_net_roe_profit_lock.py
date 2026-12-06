import copy
import pytest
from core.services.exits.peak_trailing_exit import evaluate_peak_trailing, STATE_KEY, migrate_peak_state
from core.services.exits.net_roe_profit_lock import should_arm_breakeven_lock
from core.services.exits.net_roe_profit_lock import (
    calculate_net_roe_pct,
    evaluate_net_roe_profit_lock,
)


def position(side):
    return dict(side=side, symbol='SUI/USDT', entry_price=100., qty=1.,
                margin=10., leverage=10., open_timestamp=60., entry_mode='CHANNEL_SWING')


def price_for(side, roe, fee=.0005, slip=.0001):
    sign = 1 if side == 'LONG' else -1
    return (roe * 10 + sign * 100 + 100 * fee) / (sign - fee - slip)


def tick(p, roe, stamp, fee=.0005, slip=.0001):
    return evaluate_peak_trailing(p, price_for(p['side'], roe, fee, slip),
                                  {'quote_ms': stamp}, fee=fee, slippage=slip)


@pytest.mark.parametrize(
    ('peak_net_roe', 'favorable_atr', 'expected'),
    [
        (5.99, 0.6, False),
        (6.0, 0.49, False),
        (6.0, 0.5, False),
        (float('nan'), 0.5, False),
        (6.0, float('inf'), False),
    ],
)
def test_legacy_breakeven_lock_remains_disabled(peak_net_roe, favorable_atr, expected):
    assert should_arm_breakeven_lock(peak_net_roe, favorable_atr) is expected


@pytest.mark.parametrize('side', ['LONG', 'SHORT'])
@pytest.mark.parametrize('roe', [5.0, 9.0, 13.0, 21.0])
def test_live_net_roe_profit_lock_uses_peak_minus_seven(side, roe):
    p = position(side)
    tick(p, roe / 100, 61000)
    if roe >= 5:
        assert p['net_roi_profit_lock_state']['locked_roi_floor'] == pytest.approx(roe - 7)
        assert p['net_roi_profit_lock_state']['peak_net_roi'] == pytest.approx(roe)
    assert tick(p, (roe - 8.) / 100, 62000) == 'EXIT_BY_NET_ROI_STAGED_PROFIT_LOCK'


@pytest.mark.parametrize('side', ['LONG', 'SHORT'])
def test_unarmed_pullback_and_stale_quote_cannot_close(side):
    p = position(side)
    assert tick(p, .049, 62000) is None
    assert tick(p, .03, 63000) is None
    assert tick(p, .07, 62000) is None
    assert not p[STATE_KEY].get('net_roe_lock_armed')


@pytest.mark.parametrize('side', ['LONG', 'SHORT'])
def test_legacy_armed_state_is_cleared_on_restart(side):
    p = position(side)
    p[STATE_KEY] = dict(identity=['LONG', 60., 100., 1.], pending='EXIT_REALTIME_PEAK_TRAILING',
                        trigger='NET_ROE_STAGED_GIVEBACK', net_roe_peak_pct=9.,
                        net_roe_lock_armed=True, net_roe_lock_floor_pct=7.5)
    meta = {STATE_KEY: copy.deepcopy(p[STATE_KEY])}
    migrate_peak_state(p, meta)
    restored = copy.deepcopy(p)
    assert tick(restored, .075, 63000) is None
    assert not restored[STATE_KEY].get('pending')
    assert not meta[STATE_KEY].get('net_roe_lock_armed')


@pytest.mark.parametrize('margin', [0., None, float('nan')])
def test_missing_ui_margin_does_not_invent_a_percentage(margin):
    p = position('LONG')
    p['margin'] = margin
    assert tick(p, .07, 62000) is None
    assert tick(p, .05, 63000) is None


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
@pytest.mark.parametrize("qty", [None, 0.0, -0.0, float("nan"), float("inf")])
def test_invalid_position_quantity_cannot_arm_profit_lock(side, qty):
    """Bad/missing size must not invent a one-contract profit and alter lock state."""
    p = position(side)
    if qty is None:
        p.pop("qty")
    else:
        p["qty"] = qty

    assert calculate_net_roe_pct(p, 101.0) is None
    should_exit, reason, meta = evaluate_net_roe_profit_lock(p, 101.0)
    assert (should_exit, reason, meta) == (False, None, {})
    assert "three_tier_net_roe_lock_state" not in p
    assert "profit_lock_armed" not in p


@pytest.mark.parametrize("price", [None, 0.0, -1.0, float("nan"), float("inf")])
def test_invalid_market_price_cannot_arm_profit_lock(price):
    """Invalid quotes must fail closed without changing persisted peak state."""
    p = position("LONG")
    before = copy.deepcopy(p)

    assert calculate_net_roe_pct(p, price) is None
    should_exit, reason, meta = evaluate_net_roe_profit_lock(p, price)
    assert (should_exit, reason, meta) == (False, None, {})
    assert p == before


def test_overflowing_position_value_cannot_create_nonfinite_net_roe():
    """Extreme size/price math must not leak NaN/Infinity into lock thresholds."""
    p = position("LONG")
    p["qty"] = 1e308

    assert calculate_net_roe_pct(p, 101.0) is None
    should_exit, reason, meta = evaluate_net_roe_profit_lock(p, 101.0)
    assert (should_exit, reason, meta) == (False, None, {})
    assert "three_tier_net_roe_lock_state" not in p
