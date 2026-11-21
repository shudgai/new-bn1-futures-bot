"""
Tests for isolating instant tick waterfall exit from the new architecture.
Verifies that:
1. Default configuration disables INSTANT_TICK_WATERFALL_EXIT to prevent wick stop-outs.
2. OrderGateway and PositionStateMachine govern exits via STOP_MARKET and closed bars.
3. Explicit opt-in preserves backward compatibility without side effects on new state machines.
"""

import math
import time
import pytest
import pandas as pd
from unittest.mock import Mock, AsyncMock
from types import SimpleNamespace
from core.engine import TradingEngine
from core.models.trading_types import PositionStateMachine, PositionStatus, Side
from core.gateway.order_gateway import OrderGateway
from core.models.paper_account_tracker import PaperAccountTracker


def test_instant_tick_waterfall_disabled_by_default(monkeypatch):
    import asyncio

    async def _run():
        symbol = "龙虾/USDT"
        now = math.floor(time.time() / 60) * 60
        frame = pd.DataFrame([
            dict(timestamp=(now - 60) * 1000, open=0.0146, high=0.0147, low=0.0145, close=0.0146,
                 atr=0.00004, kc_middle=0.0146, kc_upper=0.0148, kc_lower=0.0144, is_closed=True),
            dict(timestamp=now * 1000, open=0.01466, high=0.01475, low=0.01465, close=0.01474,
                 atr=0.00004, kc_middle=0.01465, kc_upper=0.0148, kc_lower=0.0144, is_closed=False),
        ])
        frame.attrs.update(timeframe_ms=60_000, snapshot_ms=(now + 10) * 1000)

        position = {
            "symbol": symbol,
            "side": "SHORT",
            "entry_price": 0.01466,
            "qty": 1000.0,
            "open_timestamp": now - 30,
        }
        account = SimpleNamespace(
            positions={symbol: position},
            close_position=AsyncMock(return_value=True),
            log=Mock(),
        )

        engine = object.__new__(TradingEngine)
        engine.account = account
        engine.is_running = True
        engine._channel_exit_frames = {symbol: frame}

        # 向上插針到 0.01474 (振幅 > 1.5 ATR 且穿過中軌)
        # 在預設 ENABLE_INSTANT_TICK_WATERFALL_EXIT=False 下，必須被開關攔截，不觸發平倉
        closed = await engine._instant_quote_exit(symbol, 0.01474, (now + 20) * 1000)
        assert closed is False
        assert account.close_position.await_count == 0

    asyncio.run(_run())


def test_instant_tick_waterfall_can_be_enabled_explicitly(monkeypatch):
    import asyncio

    async def _run():
        symbol = "BTC/USDT"
        now = math.floor(time.time() / 60) * 60
        frame = pd.DataFrame([
            dict(timestamp=(now - 60) * 1000, open=100.0, high=101.0, low=99.0, close=100.0,
                 atr=2.0, kc_middle=100.0, kc_upper=110.0, kc_lower=90.0, is_closed=True),
            dict(timestamp=now * 1000, open=100.0, high=105.0, low=99.5, close=104.0,
                 atr=2.0, kc_middle=100.0, kc_upper=110.0, kc_lower=90.0, is_closed=False),
        ])
        frame.attrs.update(timeframe_ms=60_000, snapshot_ms=(now + 10) * 1000)

        position = {
            "symbol": symbol,
            "side": "SHORT",
            "entry_price": 100.0,
            "qty": 1.0,
            "open_timestamp": now - 30,
        }
        account = SimpleNamespace(
            positions={symbol: position},
            close_position=AsyncMock(return_value=True),
            log=Mock(),
        )

        engine = object.__new__(TradingEngine)
        engine.account = account
        engine.is_running = True
        engine._channel_exit_frames = {symbol: frame}
        engine.enable_instant_tick_waterfall = True  # 明確開啟

        # 向上暴拉到 104.0 (body = 4.0 >= 1.5 * 2.0 = 3.0)
        closed = await engine._instant_quote_exit(symbol, 104.0, (now + 20) * 1000)
        assert closed is True
        assert account.close_position.await_count == 1

    asyncio.run(_run())


def test_order_gateway_governs_sl_and_preserves_paper_tracker():
    import asyncio
    import tempfile

    async def _run():
        with tempfile.TemporaryDirectory() as tmpdir:
            test_log = f"{tmpdir}/test_paper_trades.jsonl"
            tracker = PaperAccountTracker(initial_balance=150.0, log_file_path=test_log)
            sm = PositionStateMachine(symbol="龙虾/USDT")
            gateway = OrderGateway()

        sm.on_entry(
            side=Side.SHORT,
            entry_price=0.01466,
            qty=1000.0,
            leverage=5.0,
            stop_loss_price=0.01485,
        )
        gateway._active_stop_losses["龙虾/USDT"] = "sl_mock_001"

        # 向上插針到 0.01474 (未觸及 STOP_MARKET 0.01485)
        rec_res = await gateway.reconcile_position(symbol="龙虾/USDT", state_machine=sm, current_quote=0.01474)
        assert rec_res["reconciled"] is False
        assert sm.status == PositionStatus.OPEN
        assert tracker.current_balance == 150.0

        # 當價格真正突破止損價 0.01486 (觸及 STOP_MARKET)
        rec_res2 = await gateway.reconcile_position(symbol="龙虾/USDT", state_machine=sm, current_quote=0.01486)
        assert rec_res2["reconciled"] is True
        assert rec_res2["event"] == "STOP_LOSS_TRIGGERED"
        assert sm.status == PositionStatus.COOLDOWN

        tracker.on_realized_pnl(
            symbol="龙虾/USDT",
            side=rec_res2["side"],
            entry_price=rec_res2["entry_price"],
            exit_price=rec_res2["exit_price"],
            qty=rec_res2["qty"],
            realized_pnl=rec_res2["realized_pnl"],
            reason=rec_res2["event"],
        )
        assert tracker.current_balance < 150.0
        assert tracker.losing_trades == 1

    asyncio.run(_run())
