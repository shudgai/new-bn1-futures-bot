"""Concurrency and input evidence tests without live state/network."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from test_v2_execution_boundary import candles
from core.engine import TradingEngine
from core.paper_account import PaperAccount
from core.services.strategies.pure_trend_v2 import evaluate_v2_frame


def engine_fixture(monkeypatch):
    monkeypatch.setattr(PaperAccount,'load_state',lambda self:None)
    monkeypatch.setattr(PaperAccount,'save_state',lambda self:None)
    account=PaperAccount();account.balance=100.
    engine=object.__new__(TradingEngine);engine.account=account
    f=candles()
    # Current automatic-entry allowlist is CAP and LOBSTER; PEPE is excluded.
    engine.tickers={'CAP/USDT':101.8,'龙虾/USDT':101.8}
    engine.fetch_klines=AsyncMock(return_value=f)
    engine.strategy=SimpleNamespace(compute_indicators=lambda f:f)
    engine.symbol_rotation=SimpleNamespace(get_dynamic_leverage=lambda *args:2)
    engine._execution_price_is_safe=AsyncMock(return_value=True)
    return engine,f


@pytest.mark.parametrize('parallel',[2,50,200])
def test_stale_short_frame_is_rejected_before_submit(monkeypatch,parallel):
    engine,f=engine_fixture(monkeypatch)
    async def run():
        return await asyncio.gather(*(engine._execute_confirmed_channel_break(
            'CAP/USDT',f,101.8,'LONG',candidate_bar_id=float(f.iloc[-1].timestamp),v8_reason=evaluate_v2_frame(f)['type']) for _ in range(parallel)))
    assert sum(asyncio.run(run()))==0
    assert not engine.account.trades
    assert not hasattr(engine, '_account_entry_submit_lock')


def test_two_symbols_with_stale_short_frame_never_reach_slot_submit(monkeypatch):
    import core.engine as module
    monkeypatch.setattr(module,'MAX_SLOTS',1)
    engine,f=engine_fixture(monkeypatch)
    async def run():
        return await asyncio.gather(*(engine._execute_confirmed_channel_break(
            symbol,f,101.8,'LONG',candidate_bar_id=float(f.iloc[-1].timestamp),v8_reason=evaluate_v2_frame(f)['type'])
            for symbol in engine.tickers))
    assert sum(asyncio.run(run()))==0
    assert not engine.account.positions


def test_snapshot_evidence_excludes_forming_candle():
    import json
    import pandas as pd
    from core.services.candle_data import entry_frame_evidence
    f=candles()
    expected=entry_frame_evidence(f)
    live=f.iloc[-1].copy();live['timestamp']+=60000;live['is_closed']=False;live['close']=9999.
    f=pd.concat([f,pd.DataFrame([live])],ignore_index=True)
    assert entry_frame_evidence(f)==expected
    assert len(expected['candles'])==5
    assert json.loads(json.dumps(expected))==expected


def test_stale_frame_does_not_touch_account_submit_lock(monkeypatch):
    engine,f=engine_fixture(monkeypatch)
    async def run():
        code=evaluate_v2_frame(f)['type']
        results=await asyncio.gather(*(engine._execute_confirmed_channel_break(symbol,f,101.8,'LONG',candidate_bar_id=float(f.iloc[-1].timestamp),v8_reason=code)
                                      for symbol in engine.tickers))
        return results
    assert asyncio.run(run())==[False,False]
    assert not hasattr(engine, '_account_entry_submit_lock')
