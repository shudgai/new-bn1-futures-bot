import pandas as pd
import pytest

from core.services.exits.ws_spike_circuit_breaker import spike_circuit_evidence


def _frame(side):
    return pd.DataFrame([{
        "timestamp": 60_000, "is_closed": True,
        "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0,
        "kc_upper": 105.0, "kc_lower": 95.0,
    }])


@pytest.mark.parametrize(
    "side,price",
    [("SHORT", 105.42), ("LONG", 94.62)],
)
def test_symmetric_kc_spike_break(side, price):
    pos = {"side": side, "entry_price": 100.0, "qty": 1.0,
           "account_balance": 200.0}
    result = spike_circuit_evidence(pos, _frame(side), price, 120_000)
    assert result is not None
    assert result["cause"] == "KC_BAND_BREAK"
    assert result["bar_ms"] == 120_000


@pytest.mark.parametrize(
    "side,price",
    [("SHORT", 101.2), ("LONG", 98.8)],
)
def test_symmetric_1m_move_spike(side, price):
    pos = {"side": side, "entry_price": 100.0, "qty": 1.0,
           "account_balance": 200.0}
    result = spike_circuit_evidence(pos, _frame(side), price, 120_000)
    assert result is not None
    assert result["cause"] == "ONE_MINUTE_MOVE"


def test_no_circuit_when_below_all_thresholds():
    pos = {"side": "LONG", "entry_price": 100.0, "qty": 1.0,
           "account_balance": 200.0}
    assert spike_circuit_evidence(pos, _frame("LONG"), 99.5, 120_000) is None
