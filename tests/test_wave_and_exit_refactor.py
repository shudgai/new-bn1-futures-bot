import time
import pytest
import pandas as pd
from core.models.trading_types import PositionStateMachine, PositionStatus, Side, PositionSnapshot, IntentType
from core.strategies.kc_ma_oi_meme_strategy import KCMaOiMemeStrategy, StrategyInput

def test_state_machine_initialization_and_serialization():
    sm = PositionStateMachine(symbol="龙虾/USDT")
    assert sm.wave_trade_count == 0
    assert sm.wave_trend_direction is None
    assert sm.last_exit_price == 0.0
    assert sm.last_exit_reason == ""
    assert sm.last_close_ts == 0.0

    d = sm.to_dict()
    assert "wave_trade_count" in d
    assert "last_exit_price" in d
    assert "last_exit_reason" in d

    sm_restored = PositionStateMachine.from_dict(d)
    assert sm_restored.wave_trade_count == 0
    assert sm_restored.last_exit_reason == ""

def test_take_profit_momentum_exhausted():
    strat = KCMaOiMemeStrategy()
    rows = []
    for i in range(25):
        c = 100.0 + i * 0.1
        rows.append({
            "timestamp": (1700000000 + i * 60) * 1000,
            "open": c - 0.05, "high": c + 0.1, "low": c - 0.1, "close": c,
            "volume": 1000.0,
        })
    # Add a top candle then exhaustion candle (close < ma5 and ma5 downward)
    c_last = 102.5
    rows.append({
        "timestamp": (1700000000 + 25 * 60) * 1000,
        "open": 102.6, "high": 102.7, "low": 101.8, "close": 101.9,
        "volume": 1000.0,
    })
    df = pd.DataFrame(rows)
    pos = PositionSnapshot(
        symbol="龙虾/USDT",
        side=Side.LONG,
        entry_price=100.0,
        qty=100.0,
        bars_held=5,
        extra={"entry_atr": 0.5, "account_balance": 1000.0},
    )
    inp = StrategyInput(
        symbol="龙虾/USDT",
        df=df,
        current_position=pos,
        live_quote=101.9,
        live_bar_open=102.6,
    )
    intent = strat.evaluate(inp)
    assert intent.is_close is True
    assert "TAKE_PROFIT" in intent.reason

def test_stop_loss_single_candle_midline_drop():
    strat = KCMaOiMemeStrategy()
    rows = []
    for i in range(25):
        c = 100.0 + i * 0.05
        rows.append({
            "timestamp": (1700000000 + i * 60) * 1000,
            "open": c - 0.02, "high": c + 0.05, "low": c - 0.05, "close": c,
            "volume": 1000.0,
        })
    # Single candle sharp drop piercing KC mid
    rows.append({
        "timestamp": (1700000000 + 25 * 60) * 1000,
        "open": 101.3, "high": 101.3, "low": 99.5, "close": 99.6,
        "volume": 2000.0,
    })
    df = pd.DataFrame(rows)
    pos = PositionSnapshot(
        symbol="龙虾/USDT",
        side=Side.LONG,
        entry_price=101.2,
        qty=100.0,
        bars_held=2,
        extra={"entry_atr": 0.5, "account_balance": 1000.0},
    )
    inp = StrategyInput(
        symbol="龙虾/USDT",
        df=df,
        current_position=pos,
        live_quote=99.6,
        live_bar_open=101.3,
    )
    intent = strat.evaluate(inp)
    assert intent.is_close is True
    assert "STOP_LOSS" in intent.reason or "WATERFALL" in intent.reason
