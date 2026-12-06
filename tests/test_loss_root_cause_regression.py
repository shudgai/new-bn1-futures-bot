"""Regression tests for 2026-11-25 live loss root causes."""

import math
import time
import pandas as pd

from core.models.trading_types import PositionSnapshot, Side
from core.services.exits.abnormal_candle_exit import live_adverse_waterfall_evidence
from core.strategies.kc_ma_oi_meme_strategy import KCMaOIStrategy, StrategyConfig, StrategyInput


def test_low_atr_two_tick_noise_does_not_trigger_live_waterfall():
    """Reproduce 06:02:18 龙虾/USDT: body=0.00002 (0.128%), atr=1.2857e-05 must NOT exit."""
    now_sec = math.floor(time.time() / 60) * 60
    frame = pd.DataFrame([
        dict(
            timestamp=(now_sec - 60) * 1000,
            open=0.01557, high=0.01558, low=0.01556, close=0.01557,
            atr=1.2857142857143325e-05, kc_middle=0.01556, kc_upper=0.01560, kc_lower=0.01552,
            is_closed=True,
        ),
        dict(
            timestamp=now_sec * 1000,
            open=0.01557, high=0.01557, low=0.01555, close=0.01555,
            atr=1.2857142857143325e-05, kc_middle=0.01556, kc_upper=0.01560, kc_lower=0.01552,
            is_closed=False,
        ),
    ])
    frame.attrs.update(timeframe_ms=60_000, snapshot_ms=(now_sec + 10) * 1000)
    pos = {
        "symbol": "龙虾/USDT",
        "side": "LONG",
        "entry_price": 0.01557156,
        "qty": 45715.35,
        "open_timestamp": now_sec - 120,
    }
    assert live_adverse_waterfall_evidence(pos, frame, 0.01555, now_ms=(now_sec + 15) * 1000) is None


def test_bounded_stop_loss_prevents_ultra_narrow_and_oversized_stops():
    """Ensure SL distance stays within [0.8%, 2.0%] across low-ATR and high-ATR regimes."""
    strategy = KCMaOIStrategy(StrategyConfig(hard_stop_loss_pct=0.02))
    price = 0.01500

    # Low ATR (0.09%): 3*ATR = 0.27% would be way too tight; floor at 0.8%
    sl_low_long = strategy._bounded_stop_loss_price(Side.LONG, price, atr=0.000014, kc_mid=0.01498)
    assert math.isclose(sl_low_long, price * (1.0 - 0.008), rel_tol=1e-6)

    sl_low_short = strategy._bounded_stop_loss_price(Side.SHORT, price, atr=0.000014, kc_mid=0.01502)
    assert math.isclose(sl_low_short, price * (1.0 + 0.008), rel_tol=1e-6)

    # High ATR (1.0%): 3*ATR = 3.0% would cause -21U loss; cap at 2.0%
    sl_high_long = strategy._bounded_stop_loss_price(Side.LONG, price, atr=0.00015, kc_mid=0.01490)
    assert math.isclose(sl_high_long, price * (1.0 - 0.02), rel_tol=1e-6)

    sl_high_short = strategy._bounded_stop_loss_price(Side.SHORT, price, atr=0.00015, kc_mid=0.01510)
    assert math.isclose(sl_high_short, price * (1.0 + 0.02), rel_tol=1e-6)


def test_strategy_p1_does_not_exit_on_two_tick_low_atr_or_half_pct_margin_noise():
    """Reproduce 21:08:43 LONG: 2-tick drop (0.128%) and 0.5% pullback must NOT trigger P1 exit."""
    strategy = KCMaOIStrategy()
    rows = []
    base = 0.01555
    for i in range(30):
        c = base + (0.00001 if i % 2 == 0 else 0.0)
        rows.append({
            "timestamp": (1795640000 + i * 60) * 1000,
            "open": c - 0.000005,
            "high": c + 0.000005,
            "low": c - 0.000010,
            "close": c,
            "volume": 1000.0,
        })
    df = pd.DataFrame(rows)
    pos = PositionSnapshot(
        symbol="龙虾/USDT",
        side=Side.LONG,
        entry_price=0.01555,
        qty=45000.0,
        leverage=5,
        bars_held=2,
        extra={"account_balance": 140.0, "entry_atr": 0.000012},
    )
    # 0.128% drop across midline
    inp_small = StrategyInput(
        symbol="龙虾/USDT",
        df=df,
        live_quote=0.01553,
        live_bar_open=0.01555,
        current_position=pos,
    )
    intent = strategy.evaluate(inp_small)
    assert not intent.is_close or "WATERFALL" not in intent.reason

    # 0.5% pullback (margin loss ~2.5% at 5x) must NOT trigger P1 (threshold raised to 10%)
    inp_half_pct = StrategyInput(
        symbol="龙虾/USDT",
        df=df,
        live_quote=0.01547,
        live_bar_open=0.01550,
        current_position=pos,
    )
    intent_half = strategy.evaluate(inp_half_pct)
    assert "P1秒級暴力反向插針熔斷" not in intent_half.reason


def test_timely_live_breakout_entry_without_waiting_bar_close():
    """Live forming bar breaking above KC middle & MA15 must authorize entry immediately."""
    from core.services.paper_dual_trend_policy import paper_entry_problem

    rows = []
    base = 100.0
    for i in range(25):
        # Prior closed bars slightly below midline/MA15, steady trend (not tangled chop)
        c = base - 0.15 + i * 0.005
        rows.append({
            "timestamp": 1700000000000 + i * 60000,
            "open": c - 0.01,
            "high": c + 0.02,
            "low": c - 0.02,
            "close": c,
            "ma3": c,
            "ma5": c - 0.005,
            "ma15": c + 0.01,
            "kc_middle": c + 0.01,
            "kc_upper": c + 0.50,
            "kc_lower": c - 0.50,
            "atr": 0.05,
            "is_closed": True,
        })
    rows[-1].update(close=100.02, high=100.04)
    # Live forming bar breaks out strongly above kc_middle & ma15
    rows.append({
        "timestamp": 1700000000000 + 25 * 60000,
        "open": 99.96,
        "high": 100.12,
        "low": 99.95,
        "close": 100.10,
        "ma3": 100.02,
        "ma5": 100.00,
        "ma15": 99.98,
        "kc_middle": 99.98,
        "kc_upper": 100.50,
        "kc_lower": 99.50,
        "atr": 0.05,
        "is_closed": False,
    })
    df = pd.DataFrame(rows)
    df.attrs["timeframe_ms"] = 60_000
    assert paper_entry_problem(df, "LONG", quote=100.10) is None


def test_htf_unchanged_blocks_1m_pivot_exit(monkeypatch, tmp_path):
    """When 5m/15m HTF trend is still BULLISH, 1m TRUE_PIVOT exit must be blocked."""
    import asyncio
    from types import SimpleNamespace
    from core.models.paper_account_tracker import PaperAccountTracker
    from core.models.trading_types import IntentType, PositionStateMachine, PositionStatus, TradeIntent
    from core.paper_account import PaperAccount
    from core.services.symbol_runner import _run_step4_dry_run_pipeline

    monkeypatch.setattr("core.gateway.order_gateway.is_live_trading_allowed", lambda: False)

    rows = []
    for i in range(30):
        c = 100.0 + i * 0.05
        rows.append({
            "timestamp": 1700000000000 + i * 60000,
            "open": c - 0.02,
            "high": c + 0.03,
            "low": c - 0.03,
            "close": c,
            "volume": 1000.0,
            "kc_middle": c - 0.01,
            "kc_upper": c + 0.50,
            "kc_lower": c - 0.50,
            "ma5": c,
            "ma15": c - 0.05,
            "atr": 0.05,
            "is_closed": i < 29,
        })
    frame = pd.DataFrame(rows)
    frame.attrs["timeframe_ms"] = 60_000
    # 5m & 15m both still BULLISH (mid > prev_mid and ma5 > ma15)
    htf_bull = {
        "prev_mid": 99.5, "mid": 100.0,
        "prev_lower": 99.0, "lower": 99.5,
        "prev_upper": 100.0, "upper": 100.5,
        "ma5": 100.2, "ma15": 99.8,
        "prev_close": 99.9, "close": 100.1, "open": 99.9,
    }
    frame.attrs["htf_trend_summary"] = {"5m": dict(htf_bull), "15m": dict(htf_bull)}

    sm = PositionStateMachine(symbol="龙虾/USDT", cooldown_bars_config=0)
    sm.on_entry(side=Side.LONG, entry_price=100.0, qty=10.0, leverage=5, margin=200.0, stop_loss_price=98.0)

    account = object.__new__(PaperAccount)
    account.balance = 1000.0
    account.positions = {"龙虾/USDT": sm.current_position.to_dict()}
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

    # Force strategy to emit a 1m TRUE_PIVOT_MIDLINE_REVERSAL close intent
    monkeypatch.setattr(
        "core.strategies.kc_ma_oi_meme_strategy.KCMaOIStrategy.evaluate",
        lambda self, strategy_input=None, **kw: TradeIntent(
            intent_type=IntentType.CLOSE_ALL,
            symbol="龙虾/USDT",
            side=Side.LONG,
            price=101.4,
            close_ratio=1.0,
            reason="TRUE_PIVOT_MIDLINE_REVERSAL 真峰頂確認，立即平多並評估反手",
        ),
    )

    asyncio.run(_run_step4_dry_run_pipeline(engine, "龙虾/USDT", frame, 101.4))
    assert sm.status == PositionStatus.OPEN
    assert sm.current_position is not None
