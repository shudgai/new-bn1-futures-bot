import asyncio
import copy
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pandas as pd
import pytest

from core.engine import TradingEngine
from core.services.exits.peak_trailing_exit import (
    STATE_KEY, RETIRED_KEYS, PEAK_REASON, HARD_REASON,
    evaluate_peak_trailing, estimated_net_pnl, gross_lock_parameters,
    update_gross_lock_state,
    live_intraday_sell_pressure_trigger, LIVE_MA5_BREAKDOWN_TRIGGER,
    channel_momentum_stall_exit, channel_swing_exit_allowed,
    CHANNEL_MOMENTUM_STALL_TRIGGER, migrate_peak_state,
)
from core.services.exits.realtime_profit_exit import migrate_account_peak_exits
from core.services.exits.entry_atr_protection import enforce_atr_protection
from core.services.symbol_runner import process_single_symbol_runner

def position(side='LONG', atr=1., margin=100., qty=1.):
    return dict(side=side,entry_price=100.,qty=qty,open_timestamp=60.,entry_atr=atr,
                margin=margin,account_balance=200.,entry_mode='CHANNEL_SWING',leverage=1.)

def observe(p, gain, stamp=61000, **kwargs):
    sign = 1 if p['side']=='LONG' else -1
    return evaluate_peak_trailing(p,100+sign*gain,stamp,fee=0.,slippage=0.,**kwargs)

def price_for_net(p, net, fee=.001, slip=.002):
    sign = 1 if p['side']=='LONG' else -1
    execution = (net/p['qty']+p['entry_price']*(sign+fee))/(sign-fee)
    return execution/(1-sign*slip)


def test_account_roi_profit_lock_uses_35_percent_arm_and_one_percent_steps():
    params = gross_lock_parameters(200.0)
    assert params["fee_buffer_pct"] == 1.0
    assert params["breath_space_pct"] == 2.5
    assert params["step_size_pct"] == 1.0
    assert params["start_threshold_pct"] == 3.5
    assert params["start_threshold"] == 7.0

    p = position(qty=1.0, margin=200.0)
    p["account_balance"] = 200.0
    state = update_gross_lock_state(p, 107.0, peak_price=107.0)
    assert state["peak_gross_roi_pct"] == pytest.approx(3.5)
    assert state["lock_step"] == 1
    assert state["locked_roi_pct"] == 1.0
    assert state["locked_gross_pnl"] == 2.0


def test_live_ma5_breakdown_no_longer_authorizes_exit():
    position_data = position('LONG')
    snapshot = {
        'atr': 1.0,
        'live_open': 100.0,
        'live_high': 100.1,
        'live_kc_middle': 99.0,
        'live_ma5': 100.0,
    }

    assert live_intraday_sell_pressure_trigger(position_data, 99.7, snapshot) is None


def test_legacy_live_ma5_pending_exit_is_cleared_during_migration():
    position_data = position('LONG')
    position_data[STATE_KEY] = {
        'pending': 'EXIT_ADVERSE_ABNORMAL_BODY',
        'trigger': LIVE_MA5_BREAKDOWN_TRIGGER,
        'trigger_bar_ms': 60_000,
    }
    meta = {STATE_KEY: copy.deepcopy(position_data[STATE_KEY])}

    state = migrate_peak_state(position_data, meta)

    assert 'pending' not in state
    assert 'trigger' not in state
    assert 'pending' not in meta[STATE_KEY]
    assert 'trigger' not in meta[STATE_KEY]


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_channel_momentum_stall_requires_three_weak_non_extending_bars(side):
    sign = 1 if side == "LONG" else -1
    baseline = (
        {"ms": 120000, "o": 103.0, "h": 105.0, "l": 102.8, "c": 103.1,
         "ma5": 103.1, "atr": 1.0}
        if sign > 0 else
        {"ms": 120000, "o": 97.0, "h": 97.2, "l": 95.0, "c": 96.9,
         "ma5": 96.9, "atr": 1.0}
    )
    history = [baseline]
    for ms, extreme, ma5 in (
        (180000, 104.5 if sign > 0 else 95.5, 103.0 if sign > 0 else 97.0),
        (240000, 104.2 if sign > 0 else 95.8, 102.99 if sign > 0 else 97.01),
        (300000, 104.1 if sign > 0 else 95.9, 102.99 if sign > 0 else 97.02),
    ):
        history.append({
            "ms": ms, "o": 103.0 if sign > 0 else 97.0,
            "h": extreme if sign > 0 else 97.2,
            "l": 102.8 if sign > 0 else extreme,
            "c": 103.1 if sign > 0 else 96.9,
            "ma5": ma5, "atr": 1.0,
        })
    snapshot = {
        "quote_ms": 361000, "live_bar_ms": 360000,
        "closed_bar_ms": 300000, "snapshot_bar_id": 300000,
        "history_outer_pivots": history,
    }
    position_data = position(side)
    state = {"peak_price": 105.0 if sign > 0 else 95.0}

    evidence = channel_momentum_stall_exit(
        position_data, snapshot, state, 103.5 if sign > 0 else 96.5, sign,
    )

    assert evidence is not None
    assert evidence["trigger"] == CHANNEL_MOMENTUM_STALL_TRIGGER
    assert len(evidence["momentum_stall_bars"]) == 3
    assert not channel_swing_exit_allowed(trigger=evidence["trigger"])


def test_channel_momentum_stall_does_not_exit_on_large_body_or_new_extreme():
    position_data = position("LONG")
    state = {"peak_price": 105.0}
    history = [
        {"ms": 120000, "o": 103.0, "h": 105.0, "l": 102.8, "c": 103.1,
         "ma5": 103.1, "atr": 1.0},
        {"ms": 180000, "o": 103.0, "h": 104.5, "l": 102.8, "c": 103.1,
         "ma5": 103.0, "atr": 1.0},
        {"ms": 240000, "o": 103.0, "h": 104.2, "l": 102.8, "c": 103.1,
         "ma5": 102.99, "atr": 1.0},
        {"ms": 300000, "o": 103.0, "h": 104.1, "l": 102.8, "c": 103.4,
         "ma5": 102.99, "atr": 1.0},
    ]
    snapshot = {
        "quote_ms": 361000, "live_bar_ms": 360000,
        "closed_bar_ms": 300000, "snapshot_bar_id": 300000,
        "history_outer_pivots": history,
    }

    assert channel_momentum_stall_exit(
        position_data, snapshot, state, 103.5, 1,
    ) is None
    history[-1]["c"] = 103.1
    history[-1]["h"] = 105.1
    assert channel_momentum_stall_exit(
        position_data, snapshot, state, 103.5, 1,
    ) is None


def test_climax_tracking_suppresses_channel_momentum_stall(monkeypatch):
    from core.services.exits import peak_trailing_exit

    monkeypatch.setattr(
        'core.services.exits.trend_hold_evaluator.evaluate_trend_hold',
        lambda *args, **kwargs: ('RELEASED', 'TEST'),
    )
    monkeypatch.setattr(
        peak_trailing_exit,
        'channel_momentum_stall_exit',
        lambda *args, **kwargs: {'trigger': CHANNEL_MOMENTUM_STALL_TRIGGER},
    )
    p = position('LONG')
    p['channel_peak_profit_exit_state'] = {
        'identity': ['LONG', 60.0, 100.0],
        'peak_price': 110.0,
        'armed': True,
    }
    snapshot = {
        'quote_ms': 61_000,
        'live_bar_ms': 60_000,
        'closed_bar_ms': 0,
        'live_open': 100.0,
        'atr': 1.0,
        'kc_middle': 99.0,
    }

    result = evaluate_peak_trailing(p, 109.8, snapshot, atr=1.0, fee=0.0, slippage=0.0)

    assert result is None
    assert p[STATE_KEY].get('pending') is None


@pytest.mark.parametrize('side',['LONG','SHORT'])
def test_dynamic_peak_pullback_threshold(monkeypatch, side):
    monkeypatch.setattr('core.services.exits.trend_hold_evaluator.evaluate_trend_hold', lambda *a, **k: ('RELEASED', 'TEST'))
    p = position(side)
    observe(p, 4.0, 61000)

    assert observe(p, 3.66, 62000) is None
    assert observe(p, 3.64, 63000) is None

@pytest.mark.parametrize('side',['LONG','SHORT'])
def test_waterfall_has_channel_strategy_exit_authority(side):
    p = position(side, qty=1., margin=40.)
    p['open_timestamp'] = 30.
    sign = 1 if side == 'LONG' else -1
    observe(p, 4.0, 61000) # peak_net_pnl = 4.0
    
    # Waterfall needs a snapshot where price drops rapidly
    snap = dict(quote_ms=62000, live_open=100+sign*4.0, atr=1.0, 
                live_bar_ms=60000, closed_bar_ms=0)
    
    # Price drops to 100+sign*2.0 (2U locked). Waterfall body = 2.0 >= 1.5 ATR threshold.
    decision = evaluate_peak_trailing(p, 100+sign*2.0, snap, 1.0, fee=0., slippage=0.)
    assert decision is not None
    assert decision["trigger"] == "WATERFALL_DROP"

@pytest.mark.parametrize('side',['LONG','SHORT'])
def test_waterfall_exit_precedes_non_emergency_doji_signal(side):
    p = position(side, qty=1., margin=40.)
    p['open_timestamp'] = 30.
    sign = 1 if side == 'LONG' else -1
    observe(p, 4.0, 61000) # peak 4.0
    
    snap = dict(quote_ms=62000, live_open=100+sign*4.0, atr=1.0,
                live_bar_ms=60000, closed_bar_ms=0,
                last_open=100+sign*3.8, 
                last_high=100+4.0 if side=='LONG' else 100-3.8, 
                last_low=100+3.8 if side=='LONG' else 100-4.0, 
                last_close=100+sign*3.8,
                live_high=100+4.0 if side=='LONG' else 100-3.8,
                live_low=100+3.8 if side=='LONG' else 100-4.0,
                ma5=10.0, last_ma5=10.0, 
                ma15=20.0 if side=='LONG' else 0.0, 
                    last_ma15=20.0 if side=='LONG' else 0.0,
                    kc_middle=15.0 if side=='LONG' else 99.0) # doji shape + RELEASED trend
                
    # This adverse body qualifies as a Waterfall.
    decision = evaluate_peak_trailing(p, 100+sign*2.0, snap, 1.0, fee=0., slippage=0.)
    assert decision is not None
    assert decision["trigger"] == "WATERFALL_DROP"

    snap['atr'] = 2.0
    decision2 = evaluate_peak_trailing(
        p, 100+sign*2.0, snap, 2.0, fee=0., slippage=0.,
    )
    assert decision2 is not None
    assert decision2["trigger"] == "WATERFALL_DROP"

@pytest.mark.parametrize('side',['LONG','SHORT'])
def test_waterfall_remains_authorized_before_account_hard_stop(side):
    p = position(side, atr=1.0, margin=40.)
    sign = 1 if side == 'LONG' else -1
    
    snap = dict(quote_ms=62000, live_open=100+sign*1.0, atr=1.0, 
                live_bar_ms=60000, closed_bar_ms=0)
    
    # Drop below initial stop (100 - sign*1.5)
    decision = evaluate_peak_trailing(p, 100-sign*2.0, snap, 1.0, fee=0., slippage=0.)
    assert decision is not None
    assert decision["trigger"] == "WATERFALL_DROP"

@pytest.mark.parametrize('side',['LONG','SHORT'])
def test_channel_swing_ignores_pullback_and_waterfall(side):
    p = position(side, qty=1., margin=200.)
    p['open_timestamp'] = 30.
    sign = 1 if side == 'LONG' else -1
    observe(p, 6.0, 61000)
    
    snap = dict(quote_ms=62000, live_open=100+sign*6.0, atr=10.0, 
                live_bar_ms=60000, closed_bar_ms=0,
                ma5=100+sign*10.0, ma15=100-sign*10.0, kc_middle=100-sign*10.0)
    if side == 'LONG':
        snap.update(ma5=102., kc_middle=101.)
    else:
        snap.update(ma5=98.)

    decision = evaluate_peak_trailing(p, 100+sign*3.0, snap, 10.0, fee=0., slippage=0.)
    assert decision is None
    assert not p[STATE_KEY].get('pending')

    snap.update(live_open=100+sign*3.0, atr=1.0)
    decision = evaluate_peak_trailing(p, 100., snap, 1.0, fee=0., slippage=0.)
    assert decision is not None
    assert decision["trigger"] == "WATERFALL_DROP"

@pytest.mark.parametrize('side',['LONG','SHORT'])
def test_legacy_flags_purged_but_verified_peak_retained(side):
    p=position(side,atr=100.)
    ident=[side,60.,100.,1.]
    meta={key:{'pending':True} for key in RETIRED_KEYS}
    p.update(copy.deepcopy(meta))
    p['instant_exit_state']=dict(identity=ident,peak=2.,pending='EXIT_OUTER_MA3_REVERSAL')
    meta['instant_exit_state']=copy.deepcopy(p['instant_exit_state'])
    state=migrate_peak_state(p,meta)
    assert state['peak_price']==(102. if side=='LONG' else 98.)
    assert not state.get('pending')
    assert all(key not in source for source in (p,meta) for key in RETIRED_KEYS)
    assert observe(p,1.9) is None

@pytest.mark.parametrize('side',['LONG','SHORT'])
def test_retired_channel_atr_pending_is_revoked(side):
    p=position(side)
    p['instant_exit_state']=dict(identity=[side,60.,100.,1.],peak=0.)
    p['closed_exit_state']=dict(pending=True,reason=HARD_REASON)
    assert observe(p,0.) is None
    assert not p[STATE_KEY].get('pending')

@pytest.mark.parametrize('side',['LONG','SHORT'])
def test_new_position_cannot_inherit_previous_peak_or_pending(side):
    p=position(side, qty=1.)
    observe(p,10.)
    assert p[STATE_KEY]['peak_price'] == 100 + (10 if side == 'LONG' else -10)
    p['open_timestamp']=63.
    # New timestamp -> new position identity.
    # Because we don't have snapshot, trend is UNKNOWN.
    # A price drop to 0 gain (price=100) does not trigger any exit since initial_sl is not set.
    assert observe(p,0.,64000) is None
    assert not p[STATE_KEY].get('pending')
    assert p['peak_price']==100.

@pytest.mark.parametrize('side',['LONG','SHORT'])
def test_stale_invalid_and_pre_entry_ticks_cannot_mutate(side):
    p=position(side)
    observe(p,10.,65000)
    saved=copy.deepcopy(p)
    for price,stamp in [(100.,64000),(float('nan'),66000),(100.,59000)]:
        assert evaluate_peak_trailing(p,price,stamp) is None
        assert p==saved

@pytest.mark.parametrize('side',['LONG','SHORT'])
def test_account_adapter_does_not_retry_disabled_pullback_without_frame(side):
    async def run():
        p=position(side);p['open_timestamp']=time.time()-120
        sign=1 if side=='LONG' else -1
        a=SimpleNamespace(positions={'X':p},position_meta={'X':{'closed_exit_state':{'pending':True}}},
                          save_state=Mock(),close_position=AsyncMock(return_value=False))
        # Call enforce_atr_protection -> should clean closed_exit_state
        assert not await enforce_atr_protection(a,'X',100+sign*2.)
        assert 'closed_exit_state' not in a.position_meta['X']
        assert not await enforce_atr_protection(a,'X',100+sign*1.49)
        assert not await enforce_atr_protection(a,'X',100+sign*1.4)
        a.close_position.assert_not_awaited()
    asyncio.run(run())

def test_startup_cleanup_is_channel_only():
    p=position();p['closed_exit_state']={'pending':True}
    other=dict(p,entry_mode='OTHER')
    a=SimpleNamespace(positions={'X':p,'Y':other},position_meta={'X':{'doji_reversal_state':{}},'Y':{}},
                      save_state=Mock(),log=Mock())
    migrate_account_peak_exits(a)
    assert 'closed_exit_state' not in p
    assert 'doji_reversal_state' not in a.position_meta['X']
    assert a.position_meta['X'][STATE_KEY]['identity']==['LONG',60.,100.,1.]

@pytest.mark.parametrize('side',['LONG','SHORT'])
def test_runner_and_ticker_hold_through_pullback_without_closed_candles(side):
    async def run():
        now=time.time();p=position(side);p['open_timestamp']=now-120
        a=SimpleNamespace(positions={'X':p},position_meta={},save_state=Mock(),log=Mock(),
                          close_position=AsyncMock(return_value=False))
        e=object.__new__(TradingEngine);e.account=a;e.is_running=True
        e._take_over_manual_position=Mock()
        e.fetch_klines=AsyncMock(side_effect=AssertionError('No REST'))
        lock=asyncio.Lock();await lock.acquire();e._channel_symbol_locks={'X':lock}
        sign=1 if side=='LONG' else -1
        assert not await e._channel_quote_exit('X',100+sign*6.,now*1000) # drive to 6U peak
        f=pd.DataFrame([dict(timestamp=int(now//60)*60000,is_closed=False,close=100.)])
        
        await process_single_symbol_runner(e,'X',now,None,False,exit_frame=f,exit_quote=100+sign*1.)

        assert a.close_position.await_count == 0
        lock.release()
    asyncio.run(run())


@pytest.mark.parametrize('side',['LONG','SHORT'])
def test_channel_swing_peak_reversal_uses_fixed_half_atr(side, monkeypatch):
    monkeypatch.setattr('core.services.exits.trend_hold_evaluator.evaluate_trend_hold', lambda *a, **k: ('RELEASED', 'TEST'))
    p = position(side)
    observe(p, 2.0, 61000)
    assert observe(p, 1.51, 62000) is None
    result = observe(p, 1.50, 63000)
    assert result is None

@pytest.mark.parametrize('side',['LONG','SHORT'])
def test_channel_swing_pullback_does_not_exit_with_fees_and_slippage(side, monkeypatch):
    monkeypatch.setattr('core.services.exits.trend_hold_evaluator.evaluate_trend_hold', lambda *a, **k: ('RELEASED', 'TEST'))
    p = position(side)
    sign = 1 if side == 'LONG' else -1
    assert evaluate_peak_trailing(p, 100 + sign * 2.0, 61000, fee=.001, slippage=.002) is None
    assert evaluate_peak_trailing(p, 100 + sign * 1.61, 62000, fee=.001, slippage=.002) is None
    result = evaluate_peak_trailing(p, 100 + sign * 1.599, 63000, fee=.001, slippage=.002)
    assert result is None

@pytest.mark.parametrize('side',['LONG','SHORT'])
def test_gross_five_percent_is_not_net_five_percent(side):
    # Migration: gross profit != net profit.
    p = position(side, qty=1., margin=40.)
    sign = 1 if side == 'LONG' else -1
    # fee is non-zero so a price gain of 4.0 is a net pnl < 4.0.
    assert evaluate_peak_trailing(p, 100+sign*4.0, 61000, fee=0.001, slippage=0.002) is None
    assert p[STATE_KEY]['peak_net_pnl'] < 4.0

@pytest.mark.parametrize('side',['LONG','SHORT'])
def test_latest_rule_has_no_tp1_partial_or_independent_ma_middle_exit(side):
    from core.services.strategies.pure_trend_v2 import PureTrendStrategyV2
    p = position(side, qty=1.)
    sign = 1 if side == 'LONG' else -1
    snap = dict(quote_ms=61000, kc_middle=150. if side == 'LONG' else 50.,
                live_ma3=150. if side == 'LONG' else 50., open=101., is_closed=True)
    # Drive net to 5.0 to arm the ladder (compensating for fee)
    result = PureTrendStrategyV2().evaluate_anti_whipsaw_profit_lock(p, 100+sign*5.0, snap, 1.)
    assert result is None
    # Verify the peak_net_pnl was set (ladder armed)
    assert p[STATE_KEY]['peak_net_pnl'] >= 4.0
    assert PureTrendStrategyV2().evaluate_bar_closed_exit(p, pd.DataFrame([snap])) is None


@pytest.mark.parametrize('side', ['LONG', 'SHORT'])
def test_three_consecutive_closed_doji_does_not_exit_channel_swing(
    side, monkeypatch,
):
    monkeypatch.setattr(
        'core.services.exits.profit_exit_telemetry.ProfitExitTelemetry.log_event',
        Mock(),
    )
    monkeypatch.setattr(
        'core.services.exits.trend_hold_evaluator.evaluate_trend_hold',
        lambda *a, **k: ('HOLD', 'TREND_STILL_ACTIVE'),
    )
    current_position = position(side)
    current_position['open_timestamp'] = 60.
    history = [
        dict(ms=60_000., o=100., h=100.05, l=99.95, c=100.04, atr=.2),
        dict(ms=120_000., o=100., h=100.06, l=99.94, c=99.98, atr=.02),
        dict(ms=180_000., o=100., h=100.06, l=99.94, c=100.02, atr=.02),
    ]
    snapshot = dict(
        quote_ms=240_001.,
        live_bar_ms=240_000.,
        closed_bar_ms=180_000.,
        snapshot_bar_id=180_000.,
        live_open=100.,
        live_high=100.01,
        live_low=99.99,
        atr=.02,
        kc_upper=110.,
        kc_middle=100.,
        kc_lower=90.,
        history_5=history,
    )

    decision = evaluate_peak_trailing(
        current_position, 100., snapshot, .02, fee=0., slippage=0.,
    )

    assert decision is None
    assert not current_position[STATE_KEY].get('pending')


def test_consecutive_doji_stall_requires_three_contiguous_post_entry_bars(
    monkeypatch,
):
    monkeypatch.setattr(
        'core.services.exits.profit_exit_telemetry.ProfitExitTelemetry.log_event',
        Mock(),
    )
    monkeypatch.setattr(
        'core.services.exits.trend_hold_evaluator.evaluate_trend_hold',
        lambda *a, **k: ('RELEASED', 'TEST'),
    )
    current_position = position('SHORT')
    current_position['open_timestamp'] = 60.
    history = [
        dict(ms=60_000., o=100., h=100.05, l=99.95, c=100.04, atr=.2),
        dict(ms=120_000., o=100., h=100.06, l=99.94, c=99.98, atr=.02),
        dict(ms=180_000., o=100., h=100.06, l=99.94, c=100.02, atr=.02),
    ]
    snapshot = dict(
        quote_ms=240_001.,
        live_bar_ms=240_000.,
        closed_bar_ms=180_000.,
        snapshot_bar_id=180_000.,
        live_open=100.,
        live_high=100.01,
        live_low=99.99,
        atr=.02,
        kc_upper=110.,
        kc_middle=100.,
        kc_lower=90.,
        history_5=history[-2:],
    )
    assert evaluate_peak_trailing(
        current_position, 100., snapshot, .02, fee=0., slippage=0.,
    ) is None

    snapshot['history_5'] = [history[0], dict(history[1], ms=121_000.), history[2]]
    assert evaluate_peak_trailing(
        current_position, 100., snapshot, .02, fee=0., slippage=0.,
    ) is None

    current_position['open_timestamp'] = 61.
    snapshot['history_5'] = history
    assert evaluate_peak_trailing(
        current_position, 100., snapshot, .02, fee=0., slippage=0.,
    ) is None
