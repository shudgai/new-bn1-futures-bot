"""Unit tests for Step 4 symbol_runner dry-run integration."""

import asyncio
import pandas as pd
import pytest
from core.models.trading_types import PositionStatus, Side
from core.services.symbol_runner import _run_step4_dry_run_pipeline


class FakeEngine:
    def __init__(self):
        self.funding_rates = {}
        self.open_interest_changes = {}
        self.execution_exchange = None
        self.persist_state = False


def _make_bullish_frame(n: int = 50) -> pd.DataFrame:
    rows = []
    base_price = 100.0
    for i in range(n):
        if i < n - 3:
            c = base_price + (i % 3) * 0.05
            o = c - 0.02
            h = c + 0.05
            l = c - 0.05
        else:
            step = (i - (n - 3)) * 0.12
            o = base_price - 0.02 + step
            c = o + 0.10
            h = c + 0.02
            l = o - 0.02
        rows.append({
            "timestamp": 1700000000000 + i * 60000,
            "open": o,
            "high": h,
            "low": l,
            "close": c,
            "volume": 1000.0,
            "is_closed": True,
        })
    df = pd.DataFrame(rows)
    # Step4 evaluates closed candles for the signal and requires a distinct
    # forming candle for live-quote MA revalidation at submission time.
    df.loc[df.index[-1], "is_closed"] = False
    df.attrs["entry_finality_verified"] = True
    df.attrs["timeframe_ms"] = 60000
    return df


def test_step4_pipeline_open_dry_run(monkeypatch):
    # Ensure DRY_RUN is active
    monkeypatch.setattr("core.gateway.order_gateway.is_live_trading_allowed", lambda: False)

    engine = FakeEngine()
    frame = _make_bullish_frame(50)
    symbol = "龙虾/USDT"
    quote = float(frame.iloc[-1]["close"])

    # Run step 4 pipeline
    asyncio.run(_run_step4_dry_run_pipeline(engine, symbol, frame, quote))

    # Verify StateMachine was created and transitioned to OPEN
    assert hasattr(engine, "_step4_state_machines")
    sm = engine._step4_state_machines[symbol]
    assert sm.status == PositionStatus.OPEN
    assert sm.current_position is not None
    assert sm.current_position.side == Side.LONG
    assert sm.current_position.entry_price == quote
    assert sm.current_position.extra.get("stop_loss_order_id") is not None
    assert sm.current_position.extra["stop_loss_order_id"].startswith("dry_run_")


def test_concurrent_step4_open_intents_create_only_one_position(monkeypatch):
    monkeypatch.setattr("core.gateway.order_gateway.is_live_trading_allowed", lambda: False)

    engine = FakeEngine()
    frame = _make_bullish_frame(50)
    symbol = "龙虾/USDT"
    quote = float(frame.iloc[-1]["close"])

    async def run_concurrently():
        await asyncio.gather(
            _run_step4_dry_run_pipeline(engine, symbol, frame, quote),
            _run_step4_dry_run_pipeline(engine, symbol, frame, quote),
        )

    asyncio.run(run_concurrently())

    opened = [
        record for record in engine._paper_tracker.trade_history
        if record.record_type == "OPEN"
    ]
    assert len(opened) == 1
    assert engine._step4_state_machines[symbol].is_active


def test_step5_pipeline_stop_market_lifecycle(monkeypatch):
    monkeypatch.setattr("core.gateway.order_gateway.is_live_trading_allowed", lambda: False)

    engine = FakeEngine()
    symbol = "龙虾/USDT"
    frame = _make_bullish_frame(50)
    quote = float(frame.iloc[-1]["close"])

    # 1. Open long
    asyncio.run(_run_step4_dry_run_pipeline(engine, symbol, frame, quote))
    gateway = engine._step4_order_gateway
    sm = engine._step4_state_machines[symbol]

    sl_order_id = gateway.get_active_stop_loss(symbol)
    assert sl_order_id is not None
    assert sl_order_id.startswith("dry_run_")
    assert sm.current_position.extra["stop_loss_order_id"] == sl_order_id

    # 2. Cancel on close all
    asyncio.run(gateway.cancel_active_stop_loss(symbol))
    assert gateway.get_active_stop_loss(symbol) is None


def test_step4_pipeline_funding_rate_not_blocking_entry(monkeypatch):
    """Verify that funding rate overheat does NOT block entry under streamlined rules."""
    monkeypatch.setattr("core.gateway.order_gateway.is_live_trading_allowed", lambda: False)

    engine = FakeEngine()
    # High funding rate
    engine.funding_rates["龙虾/USDT"] = {"fundingRate": 0.0010}

    frame = _make_bullish_frame(50)
    symbol = "龙虾/USDT"
    quote = float(frame.iloc[-1]["close"])

    asyncio.run(_run_step4_dry_run_pipeline(engine, symbol, frame, quote))

    sm = engine._step4_state_machines[symbol]
    # Under streamlined rules, funding rate does NOT block entry
    assert sm.status == PositionStatus.OPEN
    assert sm.current_position is not None


def test_step4_pipeline_advances_bar_with_zero_cooldown(monkeypatch):
    monkeypatch.setattr("core.gateway.order_gateway.is_live_trading_allowed", lambda: False)

    engine = FakeEngine()
    symbol = "龙虾/USDT"
    frame = _make_bullish_frame(50)
    quote = float(frame.iloc[-1]["close"])

    # 1. Open position
    asyncio.run(_run_step4_dry_run_pipeline(engine, symbol, frame, quote))
    sm = engine._step4_state_machines[symbol]
    assert sm.status == PositionStatus.OPEN

    # 2. Simulate close all. Current Step4 policy uses zero routine cooldown.
    sm.on_close_completed(realized_pnl=5.0)
    assert sm.status == PositionStatus.NONE
    assert sm.cooldown_remaining_bars == 0

    # 3. The next completed candle advances without a cooldown countdown.
    new_frame = _make_bullish_frame(51)
    new_quote = float(new_frame.iloc[-1]["close"])
    asyncio.run(_run_step4_dry_run_pipeline(engine, symbol, new_frame, new_quote))
    assert sm.cooldown_remaining_bars == 0
    assert sm._last_seen_bar_id == float(new_frame.iloc[-2]["timestamp"])
