"""Unit tests for Side, PositionSnapshot, TradeIntent, and PositionStateMachine."""

import pytest
from core.models.trading_types import (
    Side, PositionStatus, IntentType,
    PositionSnapshot, TradeIntent, PositionStateMachine
)


def test_position_snapshot_roi_and_properties():
    pos = PositionSnapshot(
        symbol="1000PEPE/USDT",
        side=Side.LONG,
        status=PositionStatus.OPEN,
        entry_price=0.010,
        qty=1000.0,
        leverage=5.0,
        margin=2.0,
        mark_price=0.011,
    )
    assert pos.is_active is True
    assert pos.notional_value == 11.0
    # Price moved from 0.010 to 0.011 (+10% gain * 5x leverage = +50.0% ROE)
    assert pytest.approx(pos.roi_pct(), rel=1e-3) == 50.0

    # Short position test
    pos_short = PositionSnapshot(
        symbol="1000PEPE/USDT",
        side=Side.SHORT,
        status=PositionStatus.OPEN,
        entry_price=0.010,
        qty=1000.0,
        leverage=5.0,
        margin=2.0,
        mark_price=0.009,
    )
    # Price dropped from 0.010 to 0.009 (+10% short gain * 5x leverage = +50.0% ROE)
    assert pytest.approx(pos_short.roi_pct(), rel=1e-3) == 50.0


def test_trade_intent_properties():
    open_intent = TradeIntent(
        intent_type=IntentType.OPEN_LONG,
        symbol="龙虾/USDT",
        side=Side.LONG,
        price=0.015,
        amount_usdt=50.0,
    )
    assert open_intent.is_open is True
    assert open_intent.is_close is False

    close_intent = TradeIntent(
        intent_type=IntentType.CLOSE_PARTIAL,
        symbol="龙虾/USDT",
        close_ratio=0.5,
    )
    assert close_intent.is_open is False
    assert close_intent.is_close is True


def test_position_state_machine_lifecycle():
    sm = PositionStateMachine(symbol="龙虾/USDT", cooldown_bars_config=2, max_consecutive_losses=3)

    # 1. Initial State: can open
    allowed, reason = sm.can_open(Side.LONG)
    assert allowed is True
    assert reason == "AUTHORIZED"

    # 2. On entry: transitions to OPEN
    pos = sm.on_entry(Side.LONG, entry_price=0.015, qty=1000.0, leverage=5.0)
    assert sm.status == PositionStatus.OPEN
    assert sm.current_position is not None

    # Cannot open second position while open
    allowed, reason = sm.can_open(Side.LONG)
    assert allowed is False
    assert "POSITION_ALREADY_OPEN" in reason

    # 3. Close initiated: transitions to CLOSING
    sm.on_close_initiated()
    assert sm.status == PositionStatus.CLOSING
    allowed, reason = sm.can_open(Side.SHORT)
    assert allowed is False
    assert "POSITION_CLOSING_IN_PROGRESS" in reason

    # 4. Close completed with profit -> enters COOLDOWN for 2 bars
    sm.on_close_completed(realized_pnl=5.0)
    assert sm.status == PositionStatus.COOLDOWN
    assert sm.cooldown_remaining_bars == 2
    assert sm.consecutive_losses == 0

    allowed, reason = sm.can_open(Side.LONG)
    assert allowed is False
    assert "COOLDOWN_LOCK" in reason

    # 5. Bar 1 closes -> cooldown decreases to 1
    sm.on_bar_closed()
    assert sm.cooldown_remaining_bars == 1
    allowed, _ = sm.can_open(Side.LONG)
    assert allowed is False

    # 6. Bar 2 closes -> cooldown finishes, status becomes NONE
    sm.on_bar_closed()
    assert sm.cooldown_remaining_bars == 0
    assert sm.status == PositionStatus.NONE
    sm.last_close_ts = 0.0
    allowed, reason = sm.can_open(Side.LONG)
    assert allowed is True


def test_position_state_machine_circuit_breaker():
    sm = PositionStateMachine(symbol="龙虾/USDT", cooldown_bars_config=1, max_consecutive_losses=2)

    # Loss 1
    sm.on_entry(Side.LONG, entry_price=0.015, qty=1000.0)
    sm.on_close_completed(realized_pnl=-2.0)
    assert sm.consecutive_losses == 1
    assert sm.status == PositionStatus.COOLDOWN

    sm.on_bar_closed()
    assert sm.cooldown_remaining_bars == 1
    sm.on_bar_closed()
    assert sm.status == PositionStatus.NONE
    sm.last_close_ts = 0.0

    # Loss 2 (Triggers Circuit Breaker)
    sm.on_entry(Side.SHORT, entry_price=0.014, qty=1000.0)
    sm.on_close_completed(realized_pnl=-3.0)
    assert sm.consecutive_losses == 2
    assert sm.status == PositionStatus.CIRCUIT_BREAKER

    allowed, reason = sm.can_open(Side.LONG)
    assert allowed is False
    assert "CIRCUIT_BREAKER_ACTIVE" in reason

    # Manual reset
    sm.reset_circuit_breaker()
    assert sm.status == PositionStatus.NONE
    sm.last_close_ts = 0.0
    allowed, _ = sm.can_open(Side.LONG)
    assert allowed is True


def test_position_entry_timestamp_is_normalized_to_aligned_milliseconds():
    sm = PositionStateMachine(symbol="龙虾/USDT", cooldown_bars_config=0)
    entry_open_seconds = 1_700_000_123
    position = sm.on_entry(
        Side.LONG,
        entry_price=0.015,
        qty=1000.0,
        timestamp_ms=entry_open_seconds * 1000 + 25_000,
        extra={"entry_candle_open_time_ms": entry_open_seconds},
    )
    expected_open_ms = entry_open_seconds * 1000 // 60_000 * 60_000
    assert position.extra["entry_candle_open_time_ms"] == expected_open_ms
    assert sm.last_entry_candle_ts == float(expected_open_ms)


def test_position_state_machine_persistence(tmp_path):
    sm = PositionStateMachine(symbol="龙虾/USDT", cooldown_bars_config=3, max_consecutive_losses=2)
    sm.on_entry(
        Side.LONG,
        entry_price=0.015,
        qty=500.0,
        leverage=5.0,
        stop_loss_price=0.014,
        take_profit_price=0.017,
        extra={"test_note": "dual_trigger"},
    )
    sm.consecutive_losses = 1

    file_path = str(tmp_path / "state_machine_lobster.json")
    sm.save_to_file(file_path)

    # Load from file
    loaded = PositionStateMachine.load_from_file(file_path, symbol="龙虾/USDT")
    assert loaded is not None
    assert loaded.symbol == "龙虾/USDT"
    assert loaded.status == PositionStatus.OPEN
    assert loaded.cooldown_bars_config == 3
    assert loaded.max_consecutive_losses == 2
    assert loaded.consecutive_losses == 1
    assert loaded.current_position is not None
    assert loaded.current_position.side == Side.LONG
    assert loaded.current_position.entry_price == 0.015
    assert loaded.current_position.qty == 500.0
    assert loaded.current_position.stop_loss_price == 0.014
    assert loaded.current_position.take_profit_price == 0.017
    assert loaded.current_position.extra.get("test_note") == "dual_trigger"
