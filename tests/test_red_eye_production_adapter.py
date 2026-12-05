"""Adapter fidelity checks: green here does NOT mean staged policy passed."""

import math
import socket
import sys
from unittest.mock import Mock

import pytest

from my_package import red_eye_adapter as bridge
from red_eye_support import MockExchange, PositionState, RISK_PARAMS, ReferenceStagedStrategy


@pytest.fixture(autouse=True)
def prohibit_external_network(monkeypatch):
    def denied(*args, **kwargs):
        raise AssertionError("Red-eye tests attempted external networking")
    monkeypatch.setattr(socket, "create_connection", denied)
    monkeypatch.setattr(socket.socket, "connect", denied)


def price_for_net(net):
    # Fixture construction only: invert the production display-net equation.
    from core.config import SLIPPAGE_PCT, TAKER_FEE_RATE
    return (net / 10 + 100 * (1 + TAKER_FEE_RATE)) / (
        1 - TAKER_FEE_RATE - SLIPPAGE_PCT
    )


def test_adapter_uses_actual_staged_dispatcher_without_legacy_runner(monkeypatch):
    # Arrange: staged positions use the production staged dispatcher directly.
    monkeypatch.setattr(ReferenceStagedStrategy, "tick", Mock(side_effect=AssertionError("reference called")))
    from unittest.mock import AsyncMock
    from core.services.exits import staged_risk_service
    staged_spy = AsyncMock(wraps=staged_risk_service.run_staged_position)
    monkeypatch.setattr(staged_risk_service, "run_staged_position", staged_spy)
    runner_spy = AsyncMock(wraps=bridge.symbol_runner.process_single_symbol_runner)
    monkeypatch.setattr(bridge.symbol_runner, "process_single_symbol_runner", runner_spy)
    p, ex = PositionState(), MockExchange()
    be, dd = Mock(), Mock()
    sut = bridge.create_strategy(p, ex, be, dd, RISK_PARAMS["B"])
    previous_trace = sys.gettrace()
    # Act: exact 2.5U boundary approached from above to avoid binary rounding.
    sut.tick_native(math.nextafter(price_for_net(2.5), math.inf), 1, 1)
    # Assert: core staged runtime is authoritative and retired legacy hooks stay silent.
    staged_spy.assert_awaited_once()
    runner_spy.assert_not_awaited()
    assert sut.native_net == pytest.approx(2.5, abs=1e-10)
    be.assert_not_called()
    dd.assert_not_called()
    assert sut.observed_legacy == []
    assert p.stage == 1 and p.status == "OPEN"
    assert not ex.orders
    assert sys.gettrace() is previous_trace


def test_real_drawdown_resolves_tp_before_market_close():
    # Arrange: a staged close must resolve an in-flight TP before reducing the remainder.
    p = PositionState(stage=2, peak_net_pnl=10, bars_without_new_extreme=0)
    ex = MockExchange()
    ex.place_order("inflight-tp", "PARTIAL_TP", 5)
    p.tp_order_id = "inflight-tp"
    sut = bridge.create_strategy(p, ex, Mock(), Mock(), RISK_PARAMS["B"])
    # Act: five completed bars without a new extreme and 25% peak giveback.
    price = price_for_net(7.5)
    for bar in range(1, 7):
        sut.tick(price, 1, 7.5, bar)
    # Assert: TP is canceled before the one reduce-only full close.
    assert sut.native_net == pytest.approx(7.5, abs=1e-10)
    assert p.status == "CLOSED"
    assert p.bars_without_new_extreme == 5
    # The staged PositionState contract records terminal decisions in the
    # strategy log; the legacy reference object has no terminal_reason field.
    assert any("CHOPPY_EXIT" in message for message in sut.logs)
    assert ex.orders["inflight-tp"]["status"] == "CANCELED"
    assert ex.events.index(("cancel", "inflight-tp")) < next(
        index for index, event in enumerate(ex.events)
        if event[0] == "place" and event[2] == "MARKET_EXIT"
    )
    assert sum(event[0] == "place" and event[2] == "MARKET_EXIT" for event in ex.events) == 1


def test_actual_legacy_observer_failure_is_not_swallowed():
    p, ex = PositionState(), MockExchange()
    sut = bridge.create_strategy(p, ex, ex.old_logic, ex.old_logic, RISK_PARAMS["B"])
    previous_trace = sys.gettrace()
    sut.tick_native(103, 1, 1)
    assert ex.call_count_for_old_logic == 0
    assert sut.observed_legacy == []
    assert sys.gettrace() is previous_trace


def test_independent_pnl_is_not_silently_injected_into_core():
    sut = bridge.create_strategy(PositionState(), MockExchange(), Mock(), Mock(), RISK_PARAMS["B"])
    with pytest.raises(bridge.ProductionValuationMismatch, match="core was NOT overwritten"):
        sut.tick(100.2, 1, 0.5, 1)
    assert sut.native_net != pytest.approx(0.5)
    assert sut.production_calls == 1


def test_missing_reconcile_is_explicit_and_sends_nothing():
    p, ex = PositionState(status="RECONCILE"), MockExchange()
    sut = bridge.create_strategy(p, ex, Mock(), Mock(), RISK_PARAMS["B"])
    sut.reconcile()
    assert p.status == "OPEN"
    assert p.qty == 10
    assert not ex.orders
    assert any(event[0] == "get_position" for event in ex.events)


def test_entry_reason_is_preserved_from_actual_strategy():
    sut = bridge.create_strategy(PositionState(qty=0, status="FLAT"), MockExchange(qty=0),
                                 Mock(), Mock(), RISK_PARAMS["B"])
    assert sut.evaluate_entry(103.1, 100, 1) == "ENTRY_BLOCKED"
    assert sut.logs[-1] == "ENTRY_BLOCKED: Deviation > 2.5 ATR"
    assert not sut.exchange.orders
