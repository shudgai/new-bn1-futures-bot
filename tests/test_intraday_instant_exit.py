import asyncio
import copy
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pandas as pd
import pytest

from core.engine import TradingEngine
from core.services.strategies.pure_trend_v2 import PureTrendStrategyV2
from core.services.exits.dual_track_exit_service import DualTrackExitStrategy
from core.services.exits.profit_exit_telemetry import ProfitExitTelemetry


@pytest.fixture(autouse=True)
def disable_exit_telemetry(monkeypatch):
    monkeypatch.setattr(ProfitExitTelemetry, 'ENABLED', False)


def pos(side='SHORT'):
    return dict(side=side, entry_price=100., qty=1., open_timestamp=60.,
                entry_mode='CHANNEL_SWING', margin=100., leverage=1.,
                entry_atr=100., sl=250. if side == 'SHORT' else 1.)


def observe(p, price, stamp=61000, mid=0., atr=0.):
    return PureTrendStrategyV2().check_intraday_instant_exit(
        p, price, dict(quote_ms=stamp, kc_middle=mid, low=1., high=1000.), atr)


@pytest.mark.parametrize('side', ['LONG', 'SHORT'])
def test_missing_exit_snapshot_does_not_authorize_peak_giveback_close(side):
    p=pos(side); sign=1 if side=='LONG' else -1
    assert observe(p,100+sign*7.9) is None
    assert observe(p,100+sign*6.5,62000) is None
    assert observe(p,100+sign*6.,63000) is None
    assert DualTrackExitStrategy().evaluate_exit(p,current_price=100) is None


@pytest.mark.parametrize('side', ['LONG','SHORT'])
def test_mid_touch_without_closed_candle(side):
    p=pos(side)
    assert observe(p,100.,62000,mid=100.) is None
    assert observe(p,100.01 if side=='SHORT' else 99.99,63000,mid=100.) is None


@pytest.mark.parametrize('side', ['LONG','SHORT'])
def test_spike_post_entry_ticks_exact_boundary_and_bar_reset(side):
    p=pos(side); sign=1 if side=='LONG' else -1
    assert observe(p,100.,atr=1.) is None  # ignore pre-entry/full-candle wicks
    assert observe(p,100.-sign*.79,62000,atr=1.) is None
    assert observe(p,100.-sign*.8,63000,atr=1.) is None
    p=pos(side)
    assert observe(p,100.,atr=1.) is None
    assert observe(p,100.-sign*.8,120000,atr=1.) is None


def test_invalid_stale_and_position_identity():
    p=pos()
    assert observe(p,float('nan')) is None
    assert observe(p,86.,59000) is None
    assert observe(p,86.,65000) is None
    assert observe(p,99.,64000) is None
    assert p['peak_pnl_usd']==14
    p['open_timestamp']=66.
    assert observe(p,99.,67000) is None
    assert p['peak_pnl_usd']==1


def test_restart_preserves_peak_and_pending():
    p=pos()
    observe(p,86.)
    restarted=copy.deepcopy(p)
    assert observe(restarted,89.51,62000) is None
    assert observe(copy.deepcopy(restarted),80.,63000) is None


def test_fast_path_with_incomplete_frame_does_not_fabricate_exit():
    async def run():
        now=time.time(); bar=int(now//60)*60000
        p=pos();p['open_timestamp']=now-120;p['entry_atr']=.5
        account=SimpleNamespace(positions={'X':p},position_meta={},save_state=Mock(),
                                close_position=AsyncMock(return_value=False), log=Mock())
        engine=object.__new__(TradingEngine)
        engine.account=account;engine.is_running=True
        engine.fetch_klines=AsyncMock(side_effect=AssertionError('No REST in fast path'))
        lock=asyncio.Lock();await lock.acquire()
        engine._channel_symbol_locks={'X':lock}
        engine._channel_exit_frames={'X':pd.DataFrame([dict(
            timestamp=bar-60000,is_closed=True,kc_middle=100.,atr=1.)])}
        assert not await engine._instant_quote_exit('X',99.,now*1000)
        assert not await engine._instant_quote_exit('X',99.3,now*1000)
        assert account.close_position.await_count==0
        # An incomplete cached candle cannot create a pending close authority.
        engine._channel_exit_frames={}
        assert not await engine._instant_quote_exit('X',99.,now*1000)
        assert account.close_position.await_count==0
        engine.fetch_klines.assert_not_called()
        lock.release()
    asyncio.run(run())


def test_trade_stream_deduplicates_cache_and_observes_each_trade():
    async def run():
        engine=object.__new__(TradingEngine);engine.is_running=True
        engine.account=SimpleNamespace(positions={'X':pos()},log=Mock())
        batch=[dict(symbol='X',timestamp=61000,id=str(i),price=100-i) for i in range(3)]
        async def watch(*args,**kwargs):
            if engine.ws_exchange.watch_trades_for_symbols.await_count==2:
                engine.is_running=False
            return batch
        engine.ws_exchange=SimpleNamespace(watch_trades_for_symbols=AsyncMock(side_effect=watch))
        engine._instant_quote_exit=AsyncMock()
        await engine._instant_exit_trade_loop()
        assert engine._instant_quote_exit.await_count==3
    asyncio.run(run())


def test_trade_stream_maps_lobster_exchange_alias_to_position_symbol():
    async def run():
        engine = object.__new__(TradingEngine)
        engine.is_running = True
        engine.account = SimpleNamespace(
            positions={"LOBSTER/USDT": pos()},
            log=Mock(),
        )
        trades = [{
            "symbol": "龙虾/USDT:USDT",
            "timestamp": 61_000,
            "id": "lobster-trade",
            "price": 99.0,
        }]

        async def watch(symbols, **_kwargs):
            assert symbols == ["龙虾/USDT:USDT"]
            if engine.ws_exchange.watch_trades_for_symbols.await_count == 2:
                engine.is_running = False
            return trades

        engine.ws_exchange = SimpleNamespace(
            watch_trades_for_symbols=AsyncMock(side_effect=watch),
        )
        engine._instant_quote_exit = AsyncMock()
        await engine._instant_exit_trade_loop()

        engine._instant_quote_exit.assert_awaited_with(
            "LOBSTER/USDT", 99.0, 61_000,
        )

    asyncio.run(run())


def test_instant_quote_exit_triggers_extreme_waterfall(monkeypatch):
    import math
    monkeypatch.setattr(
        "core.services.exits.ws_spike_circuit_breaker.spike_circuit_evidence",
        lambda *args: None,
    )

    async def run():
        symbol = "龙虾/USDT"
        now = math.floor(time.time() / 60) * 60
        frame = pd.DataFrame([
            dict(timestamp=(now - 60) * 1000, open=100.0, high=101.0, low=99.0, close=100.0,
                 atr=2.0, kc_middle=100.0, kc_upper=110.0, kc_lower=90.0, is_closed=True),
            dict(timestamp=now * 1000, open=100.0, high=100.5, low=99.5, close=100.0,
                 atr=2.0, kc_middle=100.0, kc_upper=110.0, kc_lower=90.0, is_closed=False),
        ])
        frame.attrs.update(timeframe_ms=60_000, snapshot_ms=(now + 10) * 1000)

        position = {
            "symbol": symbol,
            "side": "SHORT",
            "entry_price": 100.0,
            "qty": 1.0,
            "margin": 20.0,
            "leverage": 5,
            "open_timestamp": now + 1,
        }
        account = SimpleNamespace(
            positions={symbol: position},
            position_meta={},
            entry_filter_last={},
            last_closed_at={},
            save_state=Mock(),
            close_position=AsyncMock(return_value=True),
            log=Mock(),
        )

        engine = object.__new__(TradingEngine)
        engine.account = account
        engine.is_running = True
        engine.enable_instant_tick_waterfall = True
        engine._channel_exit_frames = {symbol: frame}

        # Price explodes upward to 104.0 (body = 4.0 >= 1.5 * atr(2.0)=3.0 and price > kc_middle(100.0))
        closed = await engine._instant_quote_exit(symbol, 104.0, (now + 15) * 1000)
        assert closed is True
        assert account.close_position.await_count == 1
        args, kwargs = account.close_position.call_args
        assert kwargs.get("close_reason") == "EXIT_BY_EXTREME_WATERFALL" or args[3] == "EXIT_BY_EXTREME_WATERFALL"

    asyncio.run(run())


def test_step4_live_waterfall_closes_through_gateway_and_syncs_ledgers(tmp_path):
    from core.models.paper_account_tracker import PaperAccountTracker
    from core.models.trading_types import PositionStateMachine, PositionStatus, Side
    from core.paper_account import PaperAccount

    async def run():
        symbol = "龙虾/USDT"
        bar_ms = int(time.time() // 60) * 60_000
        quote_ms = bar_ms + 15_000
        frame = pd.DataFrame([
            dict(timestamp=bar_ms - 60_000, open=100.0, high=101.0, low=99.0, close=100.0,
                 atr=2.0, kc_middle=100.0, kc_upper=110.0, kc_lower=90.0, is_closed=True),
            dict(timestamp=bar_ms, open=100.0, high=100.5, low=99.5, close=100.0,
                 atr=2.0, kc_middle=100.0, kc_upper=110.0, kc_lower=90.0, is_closed=False),
        ])
        frame.attrs.update(timeframe_ms=60_000, snapshot_ms=quote_ms)

        sm = PositionStateMachine(symbol=symbol, cooldown_bars_config=0)
        sm.on_entry(
            side=Side.LONG,
            entry_price=100.0,
            qty=1.0,
            leverage=5.0,
            timestamp_ms=bar_ms + 1_000,
            extra={"position_id": "step4-waterfall-1"},
        )
        account = object.__new__(PaperAccount)
        account.balance = 900.0
        account.available_balance = 900.0
        account.realized_pnl = 0.0
        account.positions = {
            symbol: {
                "symbol": symbol,
                "side": "LONG",
                "qty": 1.0,
                "entry_price": 100.0,
                "margin": 20.0,
                "position_id": "step4-waterfall-1",
            },
        }
        account.position_meta = {
            symbol: {"position_id": "step4-waterfall-1"},
        }
        account.last_closed_at = {}
        account.last_closed_side = {}
        account.save_state = Mock()

        tracker = PaperAccountTracker(
            log_file_path=str(tmp_path / "step4-waterfall.jsonl"),
            initial_balance=1_000.0,
            auto_resume=False,
        )
        gateway = SimpleNamespace(
            execute_intent=AsyncMock(
                return_value=SimpleNamespace(success=True, message="", price=96.9),
            ),
        )
        engine = SimpleNamespace(
            account=account,
            persist_state=False,
            _channel_exit_frames={symbol: frame},
            _step4_state_machines={symbol: sm},
            _step4_order_gateway=gateway,
            _paper_tracker=tracker,
        )

        assert await engine_exit(engine, symbol, 98.0, quote_ms) is False
        assert gateway.execute_intent.await_count == 0
        assert sm.status == PositionStatus.OPEN

        assert await engine_exit(engine, symbol, 96.9, quote_ms) is True
        gateway.execute_intent.assert_awaited_once()
        intent = gateway.execute_intent.await_args.args[0]
        assert intent.reason == "EXIT_BY_EXTREME_WATERFALL"
        assert sm.status != PositionStatus.OPEN
        assert sm.current_position is None
        assert account.positions == {}
        assert account.position_meta == {}
        assert tracker.get_open_position_records(symbol) == []
        assert tracker.get_closed_position_record("step4-waterfall-1") is not None
        account.save_state.assert_not_called()

    async def engine_exit(engine, symbol, price, quote_ms):
        return await TradingEngine._instant_quote_exit(engine, symbol, price, quote_ms)

    asyncio.run(run())

