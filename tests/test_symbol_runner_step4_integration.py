"""Unit tests for Step 4 symbol_runner dry-run integration."""

import asyncio
import time
import pandas as pd
import pytest
from types import SimpleNamespace
from core.gates.htf_trend_lock import summarize_htf_frames
from core.models.trading_types import IntentType, PositionStatus, Side, TradeIntent
from core.services.symbol_runner import _run_step4_dry_run_pipeline


class FakeEngine:
    def __init__(self):
        self.account = SimpleNamespace(log=lambda *_args, **_kwargs: None)
        self.funding_rates = {}
        self.open_interest_changes = {}
        self.execution_exchange = None
        self.persist_state = False
        self._channel_entry_quote_times = {
            "龙虾/USDT": int(time.time() * 1000),
        }


@pytest.fixture(autouse=True)
def isolate_paper_trade_log(monkeypatch, tmp_path):
    import core.models.paper_account_tracker as paper_tracker

    monkeypatch.setattr(
        paper_tracker,
        "resolve_log_file_path",
        lambda _path: str(tmp_path / "paper_trades.jsonl"),
    )


def _patch_confirmed_long_trigger(monkeypatch):
    monkeypatch.setattr(
        "core.strategies.kc_ma_oi_meme_strategy.KCMaOIStrategy.evaluate",
        lambda self, strategy_input=None, **kw: TradeIntent(
            IntentType.OPEN_LONG,
            symbol="龙虾/USDT",
            side=Side.LONG,
            price=100.0,
            amount_usdt=100.0,
            reason="1m confirmed long trigger",
        ),
    )


def _make_bullish_htf_frame(tf_ms: int, as_of_ms: int) -> pd.DataFrame:
    current_open = as_of_ms // tf_ms * tf_ms
    rows = []
    for i in range(20):
        kc_middle = 98.5 + i * 0.08
        close = kc_middle + 0.2
        ma15 = close - 0.1
        rows.append({
            "timestamp": current_open - (20 - i) * tf_ms,
            "open": close - 0.15,
            "high": close + 0.05,
            "low": close - 0.20,
            "close": close,
            "volume": 5000.0,
            "ma5": ma15 + 0.1,
            "ma15": ma15,
            "ema20": kc_middle,
            "ema40": ma15 - 1.0,
            "kc_middle": kc_middle,
            "kc_upper": kc_middle + 2.0,
            "kc_lower": kc_middle - 2.0,
            "atr": 0.4,
            "is_closed": True,
        })
    frame = pd.DataFrame(rows)
    frame.attrs["timeframe_ms"] = tf_ms
    return frame


def _make_bullish_frame(n: int = 50) -> pd.DataFrame:
    rows = []
    base_price = 100.0
    end_open_sec = int(time.time() // 60) * 60
    start_sec = end_open_sec - (n - 1) * 60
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
            "timestamp": (start_sec + i * 60) * 1000,
            "open": o,
            "high": h,
            "low": l,
            "close": c,
            "volume": 1000.0,
            "is_closed": i < n - 1,
        })
    df = pd.DataFrame(rows)
    live_open = float(df.iloc[-1]["open"])
    df.loc[df.index[-1], "close"] = live_open + 0.01
    df.loc[df.index[-1], "high"] = live_open + 0.02
    df.loc[df.index[-1], "low"] = live_open - 0.02
    df["ma3"] = df["close"].rolling(3, min_periods=1).mean()
    df["ma5"] = df["close"].rolling(5, min_periods=1).mean()
    df["ma15"] = df["close"].rolling(15, min_periods=1).mean()
    df["kc_middle"] = df["close"] - 0.08
    df["kc_upper"] = df["kc_middle"] + 0.50
    df["kc_lower"] = df["kc_middle"] - 0.50
    # Keep the entry quote within the authorized 1 ATR MA5 distance.
    df["atr"] = 0.15
    df.attrs["entry_finality_verified"] = True
    df.attrs["timeframe_ms"] = 60000
    df.attrs["snapshot_ms"] = time.time() * 1000
    as_of_ms = int(df.iloc[-1]["timestamp"])
    df_5m = _make_bullish_htf_frame(300_000, as_of_ms)
    df_15m = _make_bullish_htf_frame(900_000, as_of_ms)
    df.attrs["df_5m"] = df_5m
    df.attrs["df_15m"] = df_15m
    df.attrs["htf_trend_summary"] = summarize_htf_frames(df_5m, df_15m)
    return df


def test_fixture_has_completed_higher_timeframes_before_live_bar():
    frame = _make_bullish_frame()
    live_timestamp = int(frame.iloc[-1]["timestamp"])
    for label, tf_ms in (("5m", 300_000), ("15m", 900_000)):
        higher = frame.attrs[f"df_{label}"]
        assert frame.attrs["htf_trend_summary"][label] is not None
        assert higher["is_closed"].all()
        assert int(higher.iloc[-1]["timestamp"]) + tf_ms <= live_timestamp


def test_step4_pipeline_open_dry_run(monkeypatch):
    # Ensure DRY_RUN is active
    monkeypatch.setattr("core.gateway.order_gateway.is_live_trading_allowed", lambda: False)
    _patch_confirmed_long_trigger(monkeypatch)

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
    assert sm.current_position.extra.get("stop_loss_order_id") is None


def test_5m_state_machine_opens_when_one_minute_strategy_has_no_signal(monkeypatch):
    monkeypatch.setattr("core.gateway.order_gateway.is_live_trading_allowed", lambda: False)
    monkeypatch.setattr(
        "core.gates.htf_trend_lock.evaluate_htf_only_entry",
        lambda *_args, **_kwargs: (None, "NO_HTF_SETUP", {}),
    )
    monkeypatch.setattr(
        "core.strategies.kc_ma_oi_meme_strategy.KCMaOIStrategy.evaluate",
        lambda self, strategy_input=None, **kw: TradeIntent(
            IntentType.NONE,
            symbol="龙虾/USDT",
            reason="1m MA5/KC/MA15 momentum is not confirmed",
        ),
    )
    engine = FakeEngine()
    frame = _make_bullish_frame(50)
    quote = float(frame.iloc[-1]["close"])
    asyncio.run(_run_step4_dry_run_pipeline(engine, "龙虾/USDT", frame, quote))

    sm = engine._step4_state_machines["龙虾/USDT"]
    assert sm.status == PositionStatus.OPEN
    assert sm.current_position is not None
    assert sm.current_position.side == Side.LONG
    assert (
        sm.last_lobster_5m_decision_bar_ms
        == int(frame.attrs["df_5m"].iloc[-1]["timestamp"])
    )


def test_concurrent_step4_open_intents_create_only_one_position(monkeypatch):
    monkeypatch.setattr("core.gateway.order_gateway.is_live_trading_allowed", lambda: False)
    _patch_confirmed_long_trigger(monkeypatch)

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


def test_step5_pipeline_does_not_create_hard_stop(monkeypatch):
    monkeypatch.setattr("core.gateway.order_gateway.is_live_trading_allowed", lambda: False)
    _patch_confirmed_long_trigger(monkeypatch)

    engine = FakeEngine()
    symbol = "龙虾/USDT"
    frame = _make_bullish_frame(50)
    quote = float(frame.iloc[-1]["close"])

    # 1. Open long without a native stop order.
    asyncio.run(_run_step4_dry_run_pipeline(engine, symbol, frame, quote))
    gateway = engine._step4_order_gateway
    sm = engine._step4_state_machines[symbol]

    sl_order_id = gateway.get_active_stop_loss(symbol)
    assert sl_order_id is None
    assert sm.current_position.extra.get("stop_loss_order_id") is None

    # No hard stop exists to cancel on close.
    assert gateway.get_active_stop_loss(symbol) is None


def test_step4_pipeline_funding_rate_not_blocking_entry(monkeypatch):
    """Verify that funding rate overheat does NOT block entry under streamlined rules."""
    monkeypatch.setattr("core.gateway.order_gateway.is_live_trading_allowed", lambda: False)
    _patch_confirmed_long_trigger(monkeypatch)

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
    _patch_confirmed_long_trigger(monkeypatch)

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
