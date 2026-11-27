"""Tests for the Black Swan physical circuit-breaker layer and cooldown freeze."""

import asyncio
import math
from types import SimpleNamespace

import pandas as pd

from core.gateway.order_gateway import OrderGateway
from core.models.paper_account_tracker import PaperAccountTracker
from core.models.trading_types import IntentType, PositionSnapshot, PositionStateMachine, PositionStatus, Side, TradeIntent
from core.paper_account import PaperAccount
from core.services.exits.black_swan_protection import (
    check_black_swan_protection,
    is_black_swan_cooldown_active,
)
from core.services.symbol_runner import _run_step4_dry_run_pipeline
from core.strategies.kc_ma_oi_meme_strategy import KCMaOIStrategy, StrategyInput


def _make_df(rows):
    df = pd.DataFrame(rows)
    df.attrs["timeframe_ms"] = 60_000
    return df


def test_black_swan_single_candle_3x_atr_and_low_atr_noise_guard():
    # Low-ATR 2-tick noise (0.128%) must NOT trigger black swan
    df_noise = _make_df([
        dict(timestamp=1700000000000, open=0.01557, high=0.01558, low=0.01556, close=0.01557, atr=1.2e-5, kc_lower=0.01552, kc_upper=0.01560),
        dict(timestamp=1700000060000, open=0.01557, high=0.01557, low=0.01555, close=0.01555, atr=1.2e-5, kc_lower=0.01552, kc_upper=0.01560),
    ])
    res_noise = check_black_swan_protection("LONG", 0.01557, 0.01555, df_noise, leverage=5)
    assert res_noise["triggered"] is False

    # 1.5% sudden single-candle drop (> 3.0 * ATR and >= 1.2%) triggers LONG force close
    df_crash = _make_df([
        dict(timestamp=1700000000000, open=100.0, high=100.2, low=99.8, close=100.0, atr=0.4, kc_lower=99.0, kc_upper=101.0),
        dict(timestamp=1700000060000, open=100.0, high=100.0, low=98.5, close=98.5, atr=0.4, kc_lower=99.0, kc_upper=101.0),
    ])
    res_crash = check_black_swan_protection("LONG", 100.0, 98.5, df_crash, leverage=5)
    assert res_crash["triggered"] is True
    assert res_crash["action"] == "FORCE_CLOSE_LONG"
    assert res_crash["cooldown_sec"] == 300


def test_black_swan_roe_hard_stop_and_three_bars_outside_kc():
    df_roe = _make_df([
        dict(timestamp=1700000000000, open=98.2, high=98.4, low=98.0, close=98.1, atr=0.5, kc_lower=97.0, kc_upper=101.0),
    ])
    # 5x leverage, -2.0% spot adverse move => -10% ROE
    res_long = check_black_swan_protection("LONG", 100.0, 98.0, df_roe, leverage=5)
    assert res_long["triggered"] is True
    assert res_long["action"] == "FORCE_CLOSE_LONG"

    res_short = check_black_swan_protection("SHORT", 100.0, 102.0, df_roe, leverage=5)
    assert res_short["triggered"] is True
    assert res_short["action"] == "FORCE_CLOSE_SHORT"

    # 3 consecutive bars closing below KC lower (LONG)
    df_3bar_down = _make_df([
        dict(timestamp=1700000000000, open=99.2, high=99.3, low=98.7, close=98.8, atr=0.5, kc_lower=99.0, kc_upper=101.0),
        dict(timestamp=1700000060000, open=98.8, high=98.9, low=98.5, close=98.6, atr=0.5, kc_lower=99.0, kc_upper=101.0),
        dict(timestamp=1700000120000, open=98.6, high=98.7, low=98.3, close=98.4, atr=0.5, kc_lower=99.0, kc_upper=101.0),
    ])
    res_3bar = check_black_swan_protection("LONG", 99.0, 98.4, df_3bar_down, leverage=5)
    assert res_3bar["triggered"] is True
    assert res_3bar["action"] == "FORCE_CLOSE_LONG"


def test_same_candle_mode_allows_only_extreme_live_bar_move():
    df_roe_only = _make_df([
        dict(timestamp=1700000000000, open=98.0, high=98.1, low=97.9, close=98.0,
             atr=0.5, kc_lower=97.0, kc_upper=101.0, is_closed=False),
    ])
    roe_only = check_black_swan_protection(
        "LONG", 100.0, 98.0, df_roe_only, leverage=5, single_candle_only=True,
    )
    assert roe_only["triggered"] is False

    df_extreme = _make_df([
        dict(timestamp=1700000000000, open=100.0, high=100.1, low=98.5, close=98.5,
             atr=0.4, kc_lower=99.0, kc_upper=101.0, is_closed=False),
    ])
    extreme = check_black_swan_protection(
        "LONG", 100.0, 98.5, df_extreme, leverage=5, single_candle_only=True,
    )
    assert extreme["triggered"] is True
    assert extreme["trigger_type"] == "EXTREME_SINGLE_CANDLE"

    df_closed = df_extreme.copy()
    df_closed.at[df_closed.index[-1], "is_closed"] = True
    closed_bar = check_black_swan_protection(
        "LONG", 100.0, 98.5, df_closed, leverage=5, single_candle_only=True,
    )
    assert closed_bar["triggered"] is False


def test_black_swan_overrides_htf_veto_and_freezes_new_entries(monkeypatch, tmp_path):
    monkeypatch.setattr("core.gateway.order_gateway.is_live_trading_allowed", lambda: False)

    rows = []
    for i in range(29):
        c = 100.0 + i * 0.02
        rows.append({
            "timestamp": 1700000000000 + i * 60000,
            "open": c - 0.01, "high": c + 0.05, "low": c - 0.05, "close": c,
            "volume": 1000.0, "kc_middle": c, "kc_upper": c + 0.8, "kc_lower": c - 0.8,
            "ma5": c, "ma15": c - 0.02, "atr": 0.2, "is_closed": True,
        })
    # Sudden black swan flash crash on current bar (-2.2% below entry)
    rows.append({
        "timestamp": 1700000000000 + 29 * 60000,
        "open": 100.5, "high": 100.5, "low": 97.8, "close": 97.8,
        "volume": 5000.0, "kc_middle": 100.4, "kc_upper": 101.2, "kc_lower": 99.6,
        "ma5": 100.2, "ma15": 100.3, "atr": 0.2, "is_closed": False,
    })
    frame = _make_df(rows)
    htf_bull = {
        "prev_mid": 99.5, "mid": 100.0,
        "prev_lower": 99.0, "lower": 99.5,
        "prev_upper": 100.0, "upper": 100.5,
        "ma5": 100.2, "ma15": 99.8,
        "prev_close": 99.9, "close": 100.1, "open": 99.9,
    }
    frame.attrs["htf_trend_summary"] = {"5m": dict(htf_bull), "15m": dict(htf_bull)}

    sm = PositionStateMachine(symbol="龙虾/USDT", cooldown_bars_config=0)
    sm.on_entry(
        side=Side.LONG, entry_price=100.0, qty=10.0, leverage=5,
        margin=200.0, stop_loss_price=97.0,
        extra={"entry_candle_open_time_ms": int(frame.iloc[-1]["timestamp"])},
    )

    account = object.__new__(PaperAccount)
    account.balance = 1000.0
    account.positions = {}
    account._step4_entry_in_progress = set()
    account._step4_close_in_progress = set()
    account._paper_cross_entry_locks = {}

    engine = SimpleNamespace(
        account=account,
        persist_state=False,
        funding_rates={},
        open_interest_changes={},
        execution_exchange=None,
        _step4_state_machines={"龙虾/USDT": sm},
        _paper_tracker=PaperAccountTracker(
            log_file_path=str(tmp_path / "paper_trades.jsonl"),
            auto_resume=False,
        ),
    )

    # 1. Even with 5m/15m BULLISH HTF lock, black swan MUST force close immediately
    asyncio.run(_run_step4_dry_run_pipeline(engine, "龙虾/USDT", frame, 97.8))
    assert sm.status == PositionStatus.NONE
    assert sm.current_position is None
    assert "BLACK_SWAN_CIRCUIT_BREAKER" in sm.last_closed_reason

    # 2. Cooldown freeze (300s) is active and blocks subsequent OPEN intents
    frozen, rem = is_black_swan_cooldown_active(sm, account, "龙虾/USDT")
    assert frozen is True
    assert rem > 250

    monkeypatch.setattr(
        "core.strategies.kc_ma_oi_meme_strategy.KCMaOIStrategy.evaluate",
        lambda self, strategy_input=None, **kw: TradeIntent(
            intent_type=IntentType.OPEN_LONG,
            symbol="龙虾/USDT",
            side=Side.LONG,
            price=98.0,
            amount_usdt=100.0,
            suggested_sl_price=96.0,
            reason="REBOUND_OPEN",
        ),
    )
    asyncio.run(_run_step4_dry_run_pipeline(engine, "龙虾/USDT", frame, 98.0))
    assert sm.status == PositionStatus.NONE


def test_order_gateway_places_fallback_2_2_pct_stop_loss(monkeypatch):
    monkeypatch.setattr("core.gateway.order_gateway.is_live_trading_allowed", lambda: False)
    monkeypatch.setattr("core.services.exits.hard_stop_service.POSITION_HARD_STOPS_ENABLED", True)
    gateway = OrderGateway(exchange=None)
    intent = TradeIntent(
        intent_type=IntentType.OPEN_LONG,
        symbol="龙虾/USDT",
        side=Side.LONG,
        price=100.0,
        amount_usdt=100.0,
        suggested_sl_price=0.0,
        reason="FALLBACK_SL_TEST",
    )
    res = asyncio.run(gateway.execute_intent(intent, position=None, current_price=100.0))
    assert res.success is True
    assert "stop_loss_order_id" in res.raw_response
    assert math.isclose(res.raw_response["stop_price"], 97.8, rel_tol=1e-6)


def test_dual_line_waterfall_requires_both_kc_mid_and_ma15_and_real_drop():
    """Waterfall/surge must break BOTH KC middle and MA15 AND drop/surge > 0.4% (or > 50% KC width)."""
    strategy = KCMaOIStrategy()
    rows = []
    # Build 30 bars trending up so ma15 < kc_mid (or vice versa)
    for i in range(30):
        c = 100.0 + i * 0.05
        rows.append({
            "timestamp": (1700000000 + i * 60) * 1000,
            "open": c - 0.02, "high": c + 0.03, "low": c - 0.03, "close": c, "volume": 1000.0,
        })
    df = pd.DataFrame(rows)
    enriched = strategy.calculate_indicators(df)
    last_kc_mid = float(enriched.iloc[-1]["kc_middle"])
    last_ma15 = float(enriched.iloc[-1]["ma15"])

    pos_long = PositionSnapshot(
        symbol="龙虾/USDT", side=Side.LONG, entry_price=101.4, qty=10.0,
        leverage=5, bars_held=2, extra={"account_balance": 1000.0, "entry_atr": 0.1},
    )
    # 1. Small drop (< 0.4% and < 50% KC width) even if below midline must NOT trigger waterfall
    small_drop_quote = min(last_kc_mid, last_ma15) - 0.05
    inp_small = StrategyInput(
        symbol="龙虾/USDT", df=df, live_quote=small_drop_quote,
        live_bar_open=small_drop_quote + 0.25, current_position=pos_long,
    )
    intent_small = strategy.evaluate(inp_small)
    assert "EXIT_BY_EXTREME_WATERFALL" not in intent_small.reason

    # 2. Real drop (> 2.0 * ATR, > 0.4%, below BOTH KC middle & MA15, with MA5 turning down) MUST trigger waterfall
    real_drop_quote = min(last_kc_mid, last_ma15) - 0.60
    df_real = df.copy()
    df_real.at[df_real.index[-1], "close"] = real_drop_quote
    inp_real = StrategyInput(
        symbol="龙虾/USDT", df=df_real, live_quote=real_drop_quote,
        live_bar_open=max(last_kc_mid, last_ma15) + 0.20, current_position=pos_long,
    )
    intent_real = strategy.evaluate(inp_real)
    assert intent_real.is_close
    assert "EXIT_BY_EXTREME_WATERFALL" in intent_real.reason
    dec = intent_real.indicators["decision_json"]
    assert dec["is_waterfall_or_surge"] is True
    assert dec["price_vs_dual_lines"] == "BELOW_BOTH"


def test_order_gateway_price_sanity_rejects_notional_and_recovers_trade_price(monkeypatch):
    """Reject absurd parsed prices (>20% off ref_price) and recover via fetch_my_trades."""
    monkeypatch.setattr("core.gateway.order_gateway.is_live_trading_allowed", lambda: True)

    class FakeExchange:
        async def create_order(self, market_sym, ccxt_type, ccxt_side, qty, price, params):
            return {
                "id": "ORD_123",
                "status": "closed",
                "amount": qty,
                "price": 100.32,  # polluted notional-like price (>20% off 0.01557)
                "info": {},
            }

        async def fetch_my_trades(self, market_sym, limit=5):
            return [{"order": "ORD_123", "price": 0.01558}]

    gateway = OrderGateway(exchange=FakeExchange())
    res = asyncio.run(gateway.place_order("龙虾/USDT", "BUY", "MARKET", 6400.0, price=0.01557))
    assert res.success is True
    assert math.isclose(res.price, 0.01558, rel_tol=1e-6)
