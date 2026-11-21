import copy
import asyncio
import pytest
from types import SimpleNamespace
from core.services.exits.peak_trailing_exit import (
    STATE_KEY, evaluate_peak_trailing, migrate_peak_state,
)
from core.services.swing_pivot_rules import is_pivot_cycle_position
from test_kc_outer_pivot_strategy import position,snapshot


@pytest.mark.parametrize('side',['LONG','SHORT'])
@pytest.mark.parametrize('symbol',['SUI/USDT','龙虾/USDT','DOGE/USDT'])
def test_confirmed_post_entry_pivot_does_not_close_on_pullback(side,symbol):
    p=position(side,symbol)
    p['margin']=100.
    result=evaluate_peak_trailing(p,101. if side=='LONG' else 99.,snapshot(side),fee=0.,slippage=0.)
    assert result is None
    assert evaluate_peak_trailing(p,100.,{'quote_ms':360000.},fee=0.,slippage=0.) is None


@pytest.mark.parametrize('side',['LONG','SHORT'])
def test_net_roe_lock_and_saved_pending_are_cleared(side):
    p=position(side,'龙虾/USDT')
    p['margin']=10.
    migrate_peak_state(p)
    p[STATE_KEY].update(net_roe_peak_pct=6.,net_roe_lock_armed=True,
                        net_roe_lock_floor_pct=4.,pending='EXIT_REALTIME_PEAK_TRAILING',
                        trigger='NET_ROE_STAGED_GIVEBACK')
    meta={STATE_KEY:copy.deepcopy(p[STATE_KEY])}
    migrate_peak_state(p,meta)
    assert not p[STATE_KEY].get('pending')
    assert not meta[STATE_KEY].get('net_roe_lock_armed')
    sign=1 if side=='LONG' else -1
    result=evaluate_peak_trailing(p,100+sign*.3,{'quote_ms':300000.},fee=0.,slippage=0.)
    assert result is None


@pytest.mark.parametrize('side',['LONG','SHORT'])
def test_entry_candle_pivot_is_still_rejected(side):
    p=position(side,'龙虾/USDT')
    p['open_timestamp']=195.
    assert evaluate_peak_trailing(p,101.,snapshot(side,quote_ms=330000.),fee=0.,slippage=0.) is None


def test_swing_pivot_cycle_suppresses_peak_trailing_candidates(monkeypatch):
    import core.services.exits.peak_trailing_exit as peak_trailing

    p = position('LONG', 'SUI/USDT')
    p['entry_type'] = 'SWING_PIVOT'
    monkeypatch.setattr(
        peak_trailing,
        'channel_momentum_stall_exit',
        lambda *_args, **_kwargs: {'trigger': peak_trailing.CHANNEL_MOMENTUM_STALL_TRIGGER},
    )

    result = evaluate_peak_trailing(
        p, 101., snapshot('LONG'), fee=0., slippage=0.,
    )

    assert result is None


@pytest.mark.parametrize(
    'entry_type',
    ['PIVOT_FLIP_LONG', 'PEAK_VALLEY_FLIP_SHORT'],
)
def test_pivot_cycle_reversal_remains_pivot_managed(entry_type):
    assert is_pivot_cycle_position({'entry_type': entry_type})


def test_confirmed_pivot_reversal_marks_new_position_as_pivot_cycle(monkeypatch):
    from unittest.mock import AsyncMock
    from core.services.execution_manager import ExecutionManager

    account = SimpleNamespace(
        positions={},
        position_meta={},
        daily_loss_limit_hit=lambda: False,
        save_state=lambda: None,
    )
    engine = SimpleNamespace()

    async def open_short(symbol, _frame, _quote, side, **_kwargs):
        account.positions[symbol] = {'side': side, 'entry_type': 'KC_BREAKOUT'}
        return True

    engine._execute_confirmed_channel_break = AsyncMock(side_effect=open_short)
    monkeypatch.setattr(
        'core.services.entry_contract.evaluate_entry_contract',
        lambda *_args, **_kwargs: {'side': 'SHORT', 'type': 'KC_BREAKOUT'},
    )

    result = asyncio.run(ExecutionManager._attempt_priority_exit_reversal(
        symbol='龙虾/USDT',
        account=account,
        engine_or_account=engine,
        frame_1m=None,
        quote=100.,
        position={'side': 'LONG', 'entry_type': 'SWING_PIVOT'},
        exit_result={'reason': 'PRIORITY_EXIT_P1_TRUE_PEAK_VALLEY', 'priority': 1},
    ))

    assert result == {'status': 'REVERSED', 'side': 'SHORT'}
    assert is_pivot_cycle_position(account.positions['龙虾/USDT'])
    assert account.position_meta['龙虾/USDT']['pivot_cycle'] is True
