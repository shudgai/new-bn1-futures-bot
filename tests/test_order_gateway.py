"""Unit tests for OrderGateway dry run, kill-switch, margin setup, slippage, and STOP_MARKET stop loss."""

import asyncio
import time
import pytest
from core.gateway.order_gateway import OrderGateway, OrderResult
from core.models.trading_types import (
    IntentType, PositionSnapshot, PositionStateMachine, PositionStatus, Side, TradeIntent,
)


class MockExchange:
    def __init__(self):
        self.orders = []
        self.canceled = []
        self.leverage_set = {}
        self.margin_type_set = {}
        self.mock_positions = []
        self.mock_orders_dict = {}

    async def fetch_positions(self, symbols=None):
        return list(self.mock_positions)

    async def fetch_order(self, order_id, symbol=None):
        return self.mock_orders_dict.get(order_id)

    async def set_leverage(self, leverage, symbol):
        self.leverage_set[symbol] = leverage

    async def set_margin_type(self, margin_type, symbol):
        self.margin_type_set[symbol] = margin_type

    async def create_order(self, symbol, order_type, side, amount, price=None, params=None):
        order = {
            "id": f"live_order_{len(self.orders) + 1}",
            "symbol": symbol,
            "type": order_type,
            "side": side,
            "amount": amount,
            "price": price,
            "status": "closed",
            "params": params or {},
        }
        if order_type.upper() == "MARKET" and getattr(self, "report_market_fill", True):
            order["filled"] = amount
            order["average"] = price or 100.0
        self.orders.append(order)
        return order

    async def cancel_order(self, order_id, symbol):
        self.canceled.append((order_id, symbol))
        return True


def test_order_gateway_dry_run_interception(monkeypatch):
    # Ensure DRY_RUN is active
    monkeypatch.setattr("core.gateway.order_gateway.is_live_trading_allowed", lambda: False)
    monkeypatch.setattr("core.services.exits.hard_stop_service.POSITION_HARD_STOPS_ENABLED", True)
    mock_ex = MockExchange()
    gateway = OrderGateway(exchange=mock_ex, max_order_usdt=100.0)

    intent = TradeIntent(
        intent_type=IntentType.OPEN_LONG,
        symbol="龙虾/USDT",
        side=Side.LONG,
        price=0.015,
        amount_usdt=30.0,
        suggested_sl_price=0.014,
        reason="Test breakout",
    )

    result = asyncio.run(gateway.execute_intent(intent))

    # Gateway should return a simulated dry run result without touching mock_ex.orders
    assert result.success is True
    assert result.is_dry_run is True
    assert result.status == "FILLED"
    assert result.order_id.startswith("dry_run_")
    assert len(mock_ex.orders) == 0
    # Stop-loss order ID was populated in raw_response
    assert "stop_loss_order_id" in result.raw_response
    assert gateway.get_active_stop_loss("龙虾/USDT") == result.raw_response["stop_loss_order_id"]


def test_order_gateway_close_only_mode(monkeypatch):
    monkeypatch.setattr("core.gateway.order_gateway.is_live_trading_allowed", lambda: True)
    monkeypatch.setattr("core.gateway.order_gateway.CLOSE_ONLY_MODE", True)
    mock_ex = MockExchange()
    gateway = OrderGateway(exchange=mock_ex)

    open_intent = TradeIntent(
        intent_type=IntentType.OPEN_LONG,
        symbol="龙虾/USDT",
        side=Side.LONG,
        price=0.015,
        amount_usdt=30.0,
    )
    result = asyncio.run(gateway.execute_intent(open_intent))
    assert result.success is False
    assert result.status == "REJECTED"
    assert "CLOSE_ONLY_MODE" in result.message
    assert len(mock_ex.orders) == 0


def test_order_gateway_max_notional_cap(monkeypatch):
    monkeypatch.setattr("core.gateway.order_gateway.is_live_trading_allowed", lambda: True)
    monkeypatch.setattr("core.gateway.order_gateway.CLOSE_ONLY_MODE", False)
    mock_ex = MockExchange()
    gateway = OrderGateway(exchange=mock_ex, max_order_usdt=100.0)

    # Exceed max notional cap: 150 USDT > 100 USDT
    intent = TradeIntent(
        intent_type=IntentType.OPEN_LONG,
        symbol="龙虾/USDT",
        side=Side.LONG,
        price=0.015,
        amount_usdt=150.0,
    )
    result = asyncio.run(gateway.execute_intent(intent))
    assert result.success is False
    assert "EXCEEDS_MAX_ORDER_USDT" in result.message
    assert len(mock_ex.orders) == 0


def test_order_gateway_setup_symbol_margin_dry_run_and_live(monkeypatch):
    # 1. Dry run
    monkeypatch.setattr("core.gateway.order_gateway.is_live_trading_allowed", lambda: False)
    mock_ex = MockExchange()
    gateway = OrderGateway(exchange=mock_ex)

    ok = asyncio.run(gateway.setup_symbol_margin("龙虾/USDT", leverage=5, margin_type="ISOLATED"))
    assert ok is True
    assert "龙虾/USDT" in gateway._symbol_margins
    assert gateway._symbol_margins["龙虾/USDT"]["is_dry_run"] is True
    assert len(mock_ex.leverage_set) == 0

    # 2. Live mode
    monkeypatch.setattr("core.gateway.order_gateway.is_live_trading_allowed", lambda: True)
    ok_live = asyncio.run(gateway.setup_symbol_margin("1000PEPE/USDT", leverage=5, margin_type="ISOLATED"))
    assert ok_live is True
    assert mock_ex.leverage_set.get("1000PEPE/USDT:USDT") == 5 or mock_ex.leverage_set.get("1000PEPE/USDT") == 5
    assert mock_ex.margin_type_set.get("1000PEPE/USDT:USDT") == "ISOLATED" or mock_ex.margin_type_set.get("1000PEPE/USDT") == "ISOLATED"
    assert gateway._symbol_margins["1000PEPE/USDT"]["is_dry_run"] is False


def test_order_gateway_slippage_protection(monkeypatch):
    monkeypatch.setattr("core.gateway.order_gateway.is_live_trading_allowed", lambda: True)
    monkeypatch.setattr("core.gateway.order_gateway.CLOSE_ONLY_MODE", False)
    mock_ex = MockExchange()
    gateway = OrderGateway(exchange=mock_ex, max_order_usdt=100.0, slippage_tolerance_pct=0.005)  # 0.5% max

    intent = TradeIntent(
        intent_type=IntentType.OPEN_LONG,
        symbol="龙虾/USDT",
        side=Side.LONG,
        price=100.0,
        amount_usdt=50.0,
    )

    # 1. Excessive slippage (101.0 vs 100.0 -> 1.0% > 0.5%) -> BLOCKED
    res_slippage = asyncio.run(gateway.execute_intent(intent, current_price=101.0))
    assert res_slippage.success is False
    assert "EXCEEDS_MAX_ORDER_USDT" not in res_slippage.message
    assert "EXCESSIVE_SLIPPAGE" in res_slippage.message
    assert len(mock_ex.orders) == 0

    # 2. Acceptable slippage (100.2 vs 100.0 -> 0.2% <= 0.5%) -> ACCEPTED
    res_ok = asyncio.run(gateway.execute_intent(intent, current_price=100.2))
    assert res_ok.success is True
    assert len(mock_ex.orders) >= 1


def test_order_gateway_open_auto_places_stop_market(monkeypatch):
    monkeypatch.setattr("core.gateway.order_gateway.is_live_trading_allowed", lambda: True)
    monkeypatch.setattr("core.gateway.order_gateway.CLOSE_ONLY_MODE", False)
    monkeypatch.setattr("core.services.exits.hard_stop_service.POSITION_HARD_STOPS_ENABLED", True)
    mock_ex = MockExchange()
    gateway = OrderGateway(exchange=mock_ex, max_order_usdt=100.0)

    intent = TradeIntent(
        intent_type=IntentType.OPEN_LONG,
        symbol="龙虾/USDT",
        side=Side.LONG,
        price=0.015,
        amount_usdt=30.0,
        suggested_sl_price=0.0142,
    )

    result = asyncio.run(gateway.execute_intent(intent))
    assert result.success is True
    # Two orders should be placed: 1. MARKET BUY, 2. STOP_MARKET SELL
    assert len(mock_ex.orders) == 2
    entry_order = mock_ex.orders[0]
    sl_order = mock_ex.orders[1]

    assert entry_order["type"].upper() == "MARKET"
    assert entry_order["side"].upper() == "BUY"

    assert sl_order["type"].upper() == "STOP_MARKET"
    assert sl_order["side"].upper() == "SELL"
    assert sl_order["params"]["stopPrice"] == 0.0142
    assert sl_order["params"]["reduceOnly"] is True
    assert sl_order["params"]["workingType"] == "MARK_PRICE"

    assert gateway.get_active_stop_loss("龙虾/USDT") == sl_order["id"]


def test_order_gateway_close_all_cleans_stop_market(monkeypatch):
    monkeypatch.setattr("core.gateway.order_gateway.is_live_trading_allowed", lambda: True)
    monkeypatch.setattr("core.gateway.order_gateway.CLOSE_ONLY_MODE", False)
    mock_ex = MockExchange()
    gateway = OrderGateway(exchange=mock_ex)
    gateway._active_stop_losses["龙虾/USDT"] = "sl_order_999"

    pos = PositionSnapshot(
        symbol="龙虾/USDT",
        side=Side.LONG,
        entry_price=0.015,
        qty=1000.0,
        stop_loss_price=0.0142,
    )
    close_intent = TradeIntent(
        intent_type=IntentType.CLOSE_ALL,
        symbol="龙虾/USDT",
        price=0.016,
        reason="Exit signal",
    )

    result = asyncio.run(gateway.execute_intent(close_intent, position=pos))
    assert result.success is True
    # Stop-loss order should be canceled
    canceled_symbols = [s for _, s in mock_ex.canceled]
    assert "龙虾/USDT" in canceled_symbols or "龙虾/USDT:USDT" in canceled_symbols
    assert gateway.get_active_stop_loss("龙虾/USDT") is None
    # Close order placed
    assert len(mock_ex.orders) == 1
    assert mock_ex.orders[0]["side"].upper() == "SELL"
    assert mock_ex.orders[0]["amount"] == 1000.0


def test_order_gateway_emergency_close_bypasses_slippage_guard(monkeypatch):
    monkeypatch.setattr("core.gateway.order_gateway.is_live_trading_allowed", lambda: True)
    monkeypatch.setattr("core.gateway.order_gateway.CLOSE_ONLY_MODE", False)
    mock_ex = MockExchange()
    gateway = OrderGateway(exchange=mock_ex, slippage_tolerance_pct=0.005)
    position = PositionSnapshot(
        symbol="龙虾/USDT",
        side=Side.LONG,
        entry_price=100.0,
        qty=1.0,
    )

    ordinary_close = TradeIntent(
        intent_type=IntentType.CLOSE_ALL,
        symbol="龙虾/USDT",
        side=Side.LONG,
        price=100.0,
        reason="ORDINARY_EXIT",
    )
    ordinary_result = asyncio.run(
        gateway.execute_intent(ordinary_close, position=position, current_price=101.0)
    )
    assert ordinary_result.success is False
    assert "EXCESSIVE_SLIPPAGE" in ordinary_result.message
    assert mock_ex.orders == []

    emergency_close = TradeIntent(
        intent_type=IntentType.CLOSE_ALL,
        symbol="龙虾/USDT",
        side=Side.LONG,
        price=100.0,
        reason="EXIT_BY_EXTREME_WATERFALL",
    )
    emergency_result = asyncio.run(
        gateway.execute_intent(emergency_close, position=position, current_price=101.0)
    )

    assert emergency_result.success is True
    assert len(mock_ex.orders) == 1
    assert mock_ex.orders[0]["type"].upper() == "MARKET"
    assert mock_ex.orders[0]["params"]["reduceOnly"] is True
    assert mock_ex.orders[0]["params"]["reason"] == "EXIT_BY_EXTREME_WATERFALL"


def test_order_gateway_closed_without_fill_evidence_is_unknown(monkeypatch):
    monkeypatch.setattr("core.gateway.order_gateway.is_live_trading_allowed", lambda: True)
    monkeypatch.setattr("core.gateway.order_gateway.CLOSE_ONLY_MODE", False)
    mock_ex = MockExchange()
    mock_ex.report_market_fill = False
    gateway = OrderGateway(exchange=mock_ex)
    position = PositionSnapshot(
        symbol="龙虾/USDT",
        side=Side.LONG,
        entry_price=100.0,
        qty=1.0,
    )
    intent = TradeIntent(
        intent_type=IntentType.CLOSE_ALL,
        symbol="龙虾/USDT",
        side=Side.LONG,
        price=100.0,
        reason="ORDINARY_EXIT",
    )

    result = asyncio.run(gateway.execute_intent(intent, position=position))

    assert result.success is False
    assert result.status == "UNKNOWN"
    assert result.filled_qty == 0.0


def test_order_gateway_partial_close_adjusts_stop_market(monkeypatch):
    monkeypatch.setattr("core.gateway.order_gateway.is_live_trading_allowed", lambda: True)
    monkeypatch.setattr("core.gateway.order_gateway.CLOSE_ONLY_MODE", False)
    mock_ex = MockExchange()
    gateway = OrderGateway(exchange=mock_ex)
    gateway._active_stop_losses["龙虾/USDT"] = "sl_order_initial"

    pos = PositionSnapshot(
        symbol="龙虾/USDT",
        side=Side.LONG,
        entry_price=0.015,
        qty=1000.0,
        stop_loss_price=0.0142,
    )
    partial_intent = TradeIntent(
        intent_type=IntentType.CLOSE_PARTIAL,
        symbol="龙虾/USDT",
        price=0.016,
        close_ratio=0.5,
        suggested_sl_price=0.0145,
        reason="Take 50% profit",
    )

    result = asyncio.run(gateway.execute_intent(partial_intent, position=pos))
    assert result.success is True
    # Old stop loss canceled
    canceled_symbols = [s for _, s in mock_ex.canceled]
    assert "龙虾/USDT" in canceled_symbols or "龙虾/USDT:USDT" in canceled_symbols
    # New adjusted stop loss placed for remaining 500 qty
    assert len(mock_ex.orders) == 2
    partial_fill = mock_ex.orders[0]
    adjusted_sl = mock_ex.orders[1]
    assert partial_fill["amount"] == 500.0
    assert adjusted_sl["type"].upper() == "STOP_MARKET"
    assert adjusted_sl["amount"] == 500.0
    assert adjusted_sl["params"]["stopPrice"] == 0.0145


def test_reconciliation_dry_run_sl_triggered(monkeypatch):
    monkeypatch.setattr("core.gateway.order_gateway.is_live_trading_allowed", lambda: False)
    monkeypatch.setattr("core.services.exits.hard_stop_service.POSITION_HARD_STOPS_ENABLED", True)
    from core.models.trading_types import PositionStateMachine, PositionStatus

    gateway = OrderGateway()
    gateway._active_stop_losses["龙虾/USDT"] = "dry_sl_123"
    sm = PositionStateMachine(symbol="龙虾/USDT", cooldown_bars_config=2)
    entry_bar_ms = int(time.time() * 1000) // 60_000 * 60_000

    # 1. State machine has open long at 100.0 with SL at 95.0
    sm.on_entry(
        side=Side.LONG, entry_price=100.0, qty=10.0, stop_loss_price=95.0,
        extra={"entry_candle_open_time_ms": entry_bar_ms},
    )
    assert sm.status == PositionStatus.OPEN

    # 2. Market price drops to 94.5 (SL breached)
    res = asyncio.run(gateway.reconcile_position(
        "龙虾/USDT", sm, current_quote=94.5,
        current_candle_open_time_ms=entry_bar_ms + 60_000,
    ))
    assert res["reconciled"] is True
    assert res["event"] == "STOP_LOSS_TRIGGERED"
    assert res["realized_pnl"] < 0
    # State machine should enter COOLDOWN and increment consecutive losses
    assert sm.status == PositionStatus.COOLDOWN
    assert sm.consecutive_losses == 1
    assert sm.last_closed_reason == "STOP_LOSS"
    assert gateway.get_active_stop_loss("龙虾/USDT") is None


def test_reconciliation_profit_lock_stop_uses_short_reentry_cooldown(monkeypatch):
    monkeypatch.setattr("core.gateway.order_gateway.is_live_trading_allowed", lambda: False)
    monkeypatch.setattr("core.services.exits.hard_stop_service.POSITION_HARD_STOPS_ENABLED", True)
    from core.models.trading_types import PositionStateMachine, PositionStatus

    gateway = OrderGateway()
    sm = PositionStateMachine(symbol="龙虾/USDT", cooldown_bars_config=2)
    entry_bar_ms = int(time.time() * 1000) // 60_000 * 60_000
    sm.on_entry(
        side=Side.SHORT, entry_price=100.0, qty=10.0, stop_loss_price=95.0,
        extra={"entry_candle_open_time_ms": entry_bar_ms},
    )

    result = asyncio.run(
        gateway.reconcile_position(
            "龙虾/USDT", sm, current_quote=96.0,
            current_candle_open_time_ms=entry_bar_ms + 60_000,
        )
    )

    assert result["realized_pnl"] > 0
    assert result["reason"] == "PROFIT_LOCK_STOP"
    assert sm.last_closed_reason == "PROFIT_LOCK_STOP"
    assert sm.cooldown_remaining_bars == 2
    allowed, _ = sm.can_open(Side.SHORT)
    assert allowed is False
    sm.on_bar_closed()
    sm.on_bar_closed()
    sm.last_close_ts = 0.0
    allowed, _ = sm.can_open(Side.SHORT)
    assert allowed is True


def test_reconciliation_dry_run_circuit_breaker(monkeypatch):
    monkeypatch.setattr("core.gateway.order_gateway.is_live_trading_allowed", lambda: False)
    monkeypatch.setattr("core.services.exits.hard_stop_service.POSITION_HARD_STOPS_ENABLED", True)
    from core.models.trading_types import PositionStateMachine, PositionStatus

    gateway = OrderGateway()
    sm = PositionStateMachine(symbol="龙虾/USDT", cooldown_bars_config=2, max_consecutive_losses=3)
    entry_bar_ms = int(time.time() * 1000) // 60_000 * 60_000

    # Trigger 3 consecutive stop losses
    for i in range(3):
        sm.reset_circuit_breaker() if i == 0 else None
        sm.status = PositionStatus.NONE
        sm.on_entry(
            side=Side.LONG, entry_price=100.0, qty=10.0, stop_loss_price=95.0,
            extra={"entry_candle_open_time_ms": entry_bar_ms},
        )
        asyncio.run(gateway.reconcile_position(
            "龙虾/USDT", sm, current_quote=94.0,
            current_candle_open_time_ms=entry_bar_ms + 60_000,
        ))

    assert sm.consecutive_losses == 3
    assert sm.status == PositionStatus.CIRCUIT_BREAKER
    can_open, reason = sm.can_open(Side.LONG)
    assert can_open is False
    assert "CIRCUIT_BREAKER" in reason


def test_dry_run_hard_stop_respects_switch_and_same_candle_lock(monkeypatch):
    monkeypatch.setattr("core.gateway.order_gateway.is_live_trading_allowed", lambda: False)
    monkeypatch.setattr("core.services.exits.hard_stop_service.POSITION_HARD_STOPS_ENABLED", False)
    gateway = OrderGateway()
    sm = PositionStateMachine(symbol="龙虾/USDT", cooldown_bars_config=0)
    entry_bar_ms = int(time.time() * 1000) // 60_000 * 60_000
    sm.on_entry(
        side=Side.LONG,
        entry_price=100.0,
        qty=1.0,
        stop_loss_price=99.0,
        extra={"entry_candle_open_time_ms": entry_bar_ms},
    )

    disabled = asyncio.run(gateway.reconcile_position(
        "龙虾/USDT", sm, current_quote=98.0,
        current_candle_open_time_ms=entry_bar_ms + 60_000,
    ))
    assert disabled["reconciled"] is False
    assert sm.status == PositionStatus.OPEN

    monkeypatch.setattr("core.services.exits.hard_stop_service.POSITION_HARD_STOPS_ENABLED", True)
    same_bar = asyncio.run(gateway.reconcile_position(
        "龙虾/USDT", sm, current_quote=98.0,
        current_candle_open_time_ms=entry_bar_ms,
    ))
    assert same_bar["reconciled"] is False
    assert sm.status == PositionStatus.OPEN

    next_bar = asyncio.run(gateway.reconcile_position(
        "龙虾/USDT", sm, current_quote=98.0,
        current_candle_open_time_ms=entry_bar_ms + 60_000,
    ))
    assert next_bar["reconciled"] is True


def test_reconciliation_live_external_close_sync(monkeypatch):
    monkeypatch.setattr("core.gateway.order_gateway.is_live_trading_allowed", lambda: True)
    from core.models.trading_types import PositionStateMachine, PositionStatus

    mock_ex = MockExchange()
    # Exchange has 0 open positions (closed externally or by STOP_MARKET)
    mock_ex.mock_positions = []
    mock_ex.mock_orders_dict["live_sl_999"] = {
        "id": "live_sl_999",
        "symbol": "龙虾/USDT",
        "status": "filled",
        "average": 94.8,
    }

    gateway = OrderGateway(exchange=mock_ex)
    gateway._active_stop_losses["龙虾/USDT"] = "live_sl_999"
    sm = PositionStateMachine(symbol="龙虾/USDT", cooldown_bars_config=2)
    sm.on_entry(side=Side.LONG, entry_price=100.0, qty=10.0, stop_loss_price=95.0)

    # Reconcile detects exchange position is gone
    res = asyncio.run(gateway.reconcile_position("龙虾/USDT", sm, current_quote=94.8))
    assert res["reconciled"] is True
    assert res["event"] == "EXTERNAL_OR_SL_CLOSED"
    assert sm.status == PositionStatus.COOLDOWN
    assert sm.consecutive_losses == 1
    assert gateway.get_active_stop_loss("龙虾/USDT") is None


def test_reconciliation_live_in_sync_mark_price_update(monkeypatch):
    monkeypatch.setattr("core.gateway.order_gateway.is_live_trading_allowed", lambda: True)
    from core.models.trading_types import PositionStateMachine, PositionStatus

    mock_ex = MockExchange()
    mock_ex.mock_positions = [{
        "symbol": "龙虾/USDT",
        "contracts": 10.0,
        "markPrice": 105.0,
    }]

    gateway = OrderGateway(exchange=mock_ex)
    sm = PositionStateMachine(symbol="龙虾/USDT")
    sm.on_entry(side=Side.LONG, entry_price=100.0, qty=10.0, stop_loss_price=95.0)

    res = asyncio.run(gateway.reconcile_position("龙虾/USDT", sm, current_quote=105.0))
    assert res["reconciled"] is False
    assert res["event"] == "LIVE_IN_SYNC"
    assert sm.current_position.mark_price == 105.0
    assert sm.current_position.unrealized_pnl == 50.0  # (105 - 100) * 10

