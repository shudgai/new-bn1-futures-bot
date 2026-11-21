"""Unit tests for MarketDerivativeService (Funding Rate and Open Interest metrics)."""

import asyncio
import pytest
from core.services.market_derivative_service import MarketDerivativeService


class FakeDerivativeExchange:
    def __init__(self, fr=0.00015, oi_hist=None, oi_single=500000.0):
        self.fr = fr
        self.oi_hist = oi_hist or [
            {"openInterestAmount": 100000.0, "timestamp": 1000},
            {"openInterestAmount": 105000.0, "timestamp": 2000},
        ]
        self.oi_single = oi_single
        self.fetch_fr_calls = 0
        self.fetch_oi_hist_calls = 0

    async def fetch_funding_rate(self, symbol):
        self.fetch_fr_calls += 1
        return {"fundingRate": self.fr, "fundingTimestamp": 1234567890}

    async def fetch_open_interest_history(self, symbol, timeframe="5m", limit=3):
        self.fetch_oi_hist_calls += 1
        return list(self.oi_hist)

    async def fetch_open_interest(self, symbol):
        return {"openInterestAmount": self.oi_single}


def test_market_derivative_service_fetch_and_cache():
    svc = MarketDerivativeService(cache_ttl_seconds=5.0)
    mock_ex = FakeDerivativeExchange(fr=0.0002, oi_hist=[
        {"openInterestAmount": 100.0, "timestamp": 1},
        {"openInterestAmount": 110.0, "timestamp": 2},
    ])

    # 1. First fetch
    fr, oi_chg, curr_oi = asyncio.run(svc.get_metrics(mock_ex, "龙虾/USDT"))
    assert fr == 0.0002
    assert oi_chg == pytest.approx(0.10)  # (110 - 100) / 100 = +10%
    assert curr_oi == 110.0
    assert mock_ex.fetch_fr_calls == 1
    assert mock_ex.fetch_oi_hist_calls == 1

    # 2. Second fetch within TTL (should hit cache)
    fr2, oi_chg2, curr_oi2 = asyncio.run(svc.get_metrics(mock_ex, "龙虾/USDT"))
    assert fr2 == fr
    assert oi_chg2 == oi_chg
    assert curr_oi2 == curr_oi
    assert mock_ex.fetch_fr_calls == 1  # No additional network calls
    assert mock_ex.fetch_oi_hist_calls == 1


def test_market_derivative_service_fallback_to_single_oi():
    class SingleOiExchange:
        def __init__(self):
            self.calls = 0

        async def fetch_funding_rate(self, symbol):
            return {"fundingRate": -0.0001}

        async def fetch_open_interest(self, symbol):
            self.calls += 1
            return {"openInterestAmount": 200000.0}

    svc = MarketDerivativeService(cache_ttl_seconds=1.0)
    mock_ex = SingleOiExchange()

    fr, oi_chg, curr_oi = asyncio.run(svc.get_metrics(mock_ex, "1000PEPE/USDT"))
    assert fr == -0.0001
    assert curr_oi == 200000.0
