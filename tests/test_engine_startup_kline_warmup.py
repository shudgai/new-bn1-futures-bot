import asyncio
import pytest

import core.engine as engine_module
from core.engine import TradingEngine
from core.services.market_data_service import frame_from_ohlcv_snapshot
from core.symbol_aliases import to_binance_usdm_symbol


_INTERVAL_MS = {"1m": 60_000, "3m": 180_000, "5m": 300_000}


class _Account:
    def __init__(self):
        self.positions = {}
        self.logs = []

    def log(self, message, level):
        self.logs.append((message, level))


def _engine():
    instance = object.__new__(TradingEngine)
    instance.account = _Account()
    instance.exchange = object()
    instance._startup_kline_cache = {}
    instance._wild_swing_kline_cache = {}
    instance._wild_swing_kline_updated_at = {}
    instance._wild_swing_kline_fallback_logged = set()
    return instance


def _ohlcv_frame(timeframe, now_ms, closed_count):
    interval = _INTERVAL_MS[timeframe]
    current_open = int(now_ms // interval) * interval
    rows = []
    for index in range(closed_count):
        stamp = current_open - (closed_count - index) * interval
        opening = 100.0 + index * 0.1
        rows.append([
            stamp, opening, opening + 0.5, opening - 0.5,
            opening + 0.2, 10.0,
        ])
    live_open = 100.0 + closed_count * 0.1
    rows.append([
        current_open, live_open, live_open + 0.3, live_open - 0.3,
        live_open + 0.1, 5.0,
    ])
    return frame_from_ohlcv_snapshot(
        rows, timeframe, keep_live=True, snapshot_ms=now_ms,
    )


def test_startup_warmup_fetches_and_serves_closed_history(monkeypatch):
    fixed_now_ms = 1_800_000_000_123
    monkeypatch.setattr(engine_module.time, "time", lambda: fixed_now_ms / 1000)
    monkeypatch.setattr(engine_module, "DEFAULT_SYMBOLS", ["龙虾/USDT"])
    calls = []

    async def fake_fetch(_exchange, symbol, *, timeframe, limit, keep_live):
        calls.append((symbol, timeframe, limit, keep_live))
        assert limit == 102
        assert keep_live is True
        return _ohlcv_frame(timeframe, fixed_now_ms, 100)

    monkeypatch.setattr(engine_module, "fetch_market_klines", fake_fetch)
    engine = _engine()

    asyncio.run(engine._warmup_startup_klines())

    assert len(calls) == 3
    cache_key = (to_binance_usdm_symbol("龙虾/USDT"), "5m")
    assert len(engine._startup_kline_cache[cache_key]["closed"]) == 100
    assert engine._startup_kline_cache[cache_key]["indicators"]["ema7"] > 0
    assert engine._startup_kline_cache[cache_key]["indicators"]["kc_middle"] > 0

    closed = asyncio.run(engine.fetch_klines(
        "龙虾/USDT", timeframe="5m", limit=50, keep_live=False,
    ))
    live = asyncio.run(engine.fetch_klines(
        "龙虾/USDT", timeframe="5m", limit=50, keep_live=True,
    ))
    assert len(closed) == 50
    assert closed["is_closed"].all()
    assert len(live) == 50
    assert not bool(live.iloc[-1]["is_closed"])
    assert len(calls) == 3


def test_startup_warmup_fails_closed_when_history_is_insufficient(monkeypatch):
    fixed_now_ms = 1_800_000_000_123
    monkeypatch.setattr(engine_module.time, "time", lambda: fixed_now_ms / 1000)
    monkeypatch.setattr(engine_module, "DEFAULT_SYMBOLS", ["龙虾/USDT"])

    async def fake_fetch(_exchange, _symbol, *, timeframe, limit, keep_live):
        return _ohlcv_frame(timeframe, fixed_now_ms, 20)

    monkeypatch.setattr(engine_module, "fetch_market_klines", fake_fetch)
    engine = _engine()

    with pytest.raises(RuntimeError, match="Startup K-line warmup failed"):
        asyncio.run(engine._warmup_startup_klines())

    assert engine._startup_kline_cache == {}
    assert any("STARTUP_KLINE_WARMUP_FAILED" in message for message, _ in engine.account.logs)
