import asyncio
import time
from types import SimpleNamespace

import pandas as pd
import pytest

from core.gateway.order_gateway import OrderGateway
from core.models.paper_account_tracker import PaperAccountTracker
from core.models.trading_types import (
    IntentType,
    PositionSnapshot,
    PositionStateMachine,
    PositionStatus,
    Side,
    TradeIntent,
)
from core.paper_account import PaperAccount
from core.services.exits.black_swan_protection import check_black_swan_protection
from core.services.exits.staged_profit_lock import evaluate_net_roi_staged_profit_lock
from core.services.paper_dual_trend_policy import (
    align_1m_candle_ts_sec,
    is_entry_candle_locked,
    paper_exit_reason,
)
from core.services.symbol_runner import _run_step4_dry_run_pipeline
from core.services.trade_execution_guard import TradeExecutionGuard


def _make_1m_df(count: int = 30, base: float = 100.0, end_open_sec: int = 1_700_001_800) -> pd.DataFrame:
    start_sec = end_open_sec - (count - 1) * 60
    rows = []
    for i in range(count):
        c = base + i * 0.05
        rows.append({
            "timestamp": (start_sec + i * 60) * 1000,
            "open": c - 0.02,
            "high": c + 0.03,
            "low": c - 0.03,
            "close": c,
            "volume": 1000.0,
            "kc_middle": c - 0.01,
            "kc_upper": c + 0.5,
            "kc_lower": c - 0.5,
            "ma3": c,
            "ma5": c,
            "ma15": c - 0.05,
            "atr": 0.05,
            "is_closed": i < count - 1,
        })
    df = pd.DataFrame(rows)
    df.attrs["timeframe_ms"] = 60_000
    return df


def _make_live_tick_exit_engine(tmp_path, sm):
    class FakeGateway:
        def __init__(self):
            self.intents = []

        async def execute_intent(self, intent, position=None, current_price=None):
            self.intents.append(intent)
            return SimpleNamespace(success=True, message="FILLED")

    gateway = FakeGateway()
    engine = SimpleNamespace(
        account=SimpleNamespace(positions={}, position_meta={}),
        persist_state=False,
        _step4_state_machines={"龙虾/USDT": sm},
        _paper_tracker=PaperAccountTracker(
            log_file_path=str(tmp_path / "paper_trades.jsonl"),
            auto_resume=False,
        ),
        _step4_order_gateway=gateway,
    )
    return engine, gateway


def test_step4_live_quote_hard_stop_closes_without_waiting_for_htf_cycle_end(tmp_path):
    from core.services.symbol_runner import execute_step4_live_waterfall_exit

    sm = PositionStateMachine(symbol="龙虾/USDT", cooldown_bars_config=0)
    sm.on_entry(
        side=Side.LONG,
        entry_price=100.0,
        qty=1.0,
        leverage=5.0,
        timestamp_ms=int(time.time() * 1000) - 60_000,
        extra={"position_id": "step4-live-hard-stop"},
    )
    engine, gateway = _make_live_tick_exit_engine(tmp_path, sm)
    quote_ms = int(time.time() * 1000)

    closed = asyncio.run(
        execute_step4_live_waterfall_exit(
            engine, "龙虾/USDT", 99.4, quote_ms,
        )
    )

    assert closed is True
    assert len(gateway.intents) == 1
    assert gateway.intents[0].reason == "TICK_HARD_STOP_ROE"
    assert sm.current_position is None
    assert sm.status == PositionStatus.NONE
    assert len(engine._paper_tracker.trade_history) == 2
    close_record = engine._paper_tracker.trade_history[-1]
    assert close_record.record_type == "CLOSE"
    assert close_record.reason == "TICK_HARD_STOP_ROE"


def test_step4_live_quote_updates_peak_but_net_loss_exit_waits_for_htf(tmp_path):
    from core.services.symbol_runner import execute_step4_live_waterfall_exit

    sm = PositionStateMachine(symbol="龙虾/USDT", cooldown_bars_config=0)
    sm.on_entry(
        side=Side.LONG,
        entry_price=100.0,
        qty=1.0,
        leverage=5.0,
        timestamp_ms=int(time.time() * 1000) - 60_000,
        extra={"position_id": "step4-live-breakeven"},
    )
    engine, gateway = _make_live_tick_exit_engine(tmp_path, sm)
    now_ms = int(time.time() * 1000)

    held = asyncio.run(
        execute_step4_live_waterfall_exit(engine, "龙虾/USDT", 100.5, now_ms)
    )
    assert held is False
    assert sm.current_position.extra["peak_net_roe"] >= 2.0

    closed = asyncio.run(
        execute_step4_live_waterfall_exit(engine, "龙虾/USDT", 100.0, now_ms + 1)
    )

    assert closed is False
    assert gateway.intents == []
    assert sm.current_position is not None
    assert sm.status == PositionStatus.OPEN


@pytest.mark.parametrize(
    ("missing_live_middle", "stale_frame_snapshot"),
    [(False, False), (True, True)],
)
def test_step4_live_waterfall_keeps_priority_over_tick_stop(
    tmp_path, missing_live_middle, stale_frame_snapshot,
):
    from core.services.symbol_runner import execute_step4_live_waterfall_exit

    now_ms = int(time.time() * 1000)
    bar_ms = now_ms // 60_000 * 60_000
    frame = pd.DataFrame([
        {
            "timestamp": bar_ms - 60_000,
            "open": 100.0, "high": 100.1, "low": 99.9, "close": 100.0,
            "atr": 0.1, "kc_middle": 99.5, "kc_upper": 101.0, "kc_lower": 99.0,
            "is_closed": True,
        },
        {
            "timestamp": bar_ms,
            "open": 100.0, "high": 100.1, "low": 99.0, "close": 99.0,
            "atr": 0.1, "kc_middle": 99.5, "kc_upper": 101.0, "kc_lower": 99.0,
            "is_closed": False,
        },
    ])
    if missing_live_middle:
        frame.at[1, "kc_middle"] = None
    snapshot_ms = now_ms - 300_000 if stale_frame_snapshot else now_ms
    frame.attrs.update(timeframe_ms=60_000, snapshot_ms=snapshot_ms)
    sm = PositionStateMachine(symbol="龙虾/USDT", cooldown_bars_config=0)
    sm.on_entry(
        side=Side.LONG,
        entry_price=100.0,
        qty=1.0,
        leverage=5.0,
        timestamp_ms=bar_ms - 120_000,
        extra={"position_id": "step4-live-waterfall"},
    )
    engine, gateway = _make_live_tick_exit_engine(tmp_path, sm)
    engine._channel_exit_frames = {"龙虾/USDT": frame}

    closed = asyncio.run(
        execute_step4_live_waterfall_exit(engine, "龙虾/USDT", 98.5, now_ms)
    )

    assert closed is True
    assert [intent.reason for intent in gateway.intents] == ["EXIT_BY_EXTREME_WATERFALL"]
    assert engine._paper_tracker.trade_history[-1].extra["live_waterfall"] is True


def test_hard_stops_disabled_no_sl_order_and_no_reconcile_sl(monkeypatch):
    monkeypatch.setattr("core.gateway.order_gateway.is_live_trading_allowed", lambda: False)
    monkeypatch.setattr("core.services.exits.hard_stop_service.POSITION_HARD_STOPS_ENABLED", False)

    gateway = OrderGateway(exchange=None)
    intent = TradeIntent(
        intent_type=IntentType.OPEN_LONG,
        symbol="龙虾/USDT",
        side=Side.LONG,
        price=100.0,
        amount_usdt=100.0,
        suggested_sl_price=98.0,
        reason="NO_HARD_SL_TEST",
    )
    res = asyncio.run(gateway.execute_intent(intent, position=None, current_price=100.0))
    assert res.success is True
    assert "stop_loss_order_id" not in res.raw_response

    sm = PositionStateMachine(symbol="龙虾/USDT", cooldown_bars_config=0)
    sm.on_entry(
        side=Side.LONG,
        entry_price=100.0,
        qty=1.0,
        leverage=5,
        margin=20.0,
        stop_loss_price=98.0,
        timestamp_ms=1_700_001_000_000,
    )
    rec = asyncio.run(gateway.reconcile_position(
        symbol="龙虾/USDT",
        state_machine=sm,
        current_quote=94.0,
        current_candle_open_time_ms=1_700_001_800_000,
    ))
    assert rec is not None
    assert rec.get("reconciled") is False
    assert sm.status == PositionStatus.OPEN


def test_step4_entry_writes_none_stop_loss_when_hard_stops_disabled(monkeypatch, tmp_path):
    monkeypatch.setattr("core.gateway.order_gateway.is_live_trading_allowed", lambda: False)
    monkeypatch.setattr("core.services.exits.hard_stop_service.POSITION_HARD_STOPS_ENABLED", False)
    monkeypatch.setattr(
        "core.gates.htf_trend_lock.evaluate_htf_only_entry",
        lambda *_args, **_kwargs: ("LONG", "TEST_HTF_ENTRY", {}),
    )
    monkeypatch.setattr(
        "core.gates.htf_regime_gate.evaluate_htf_regime_entry_gate",
        lambda **_kwargs: (True, "TEST_REGIME_ALLOWED", {}),
    )

    import time
    now_min_sec = (int(time.time()) // 60) * 60
    df = _make_1m_df(count=30, end_open_sec=now_min_sec)
    df.attrs["entry_finality_verified"] = True
    df.attrs["htf_trend_summary"] = {
        "5m": {"trend": "BULLISH", "mid": 101.0, "kc_mid_slope": 0.01, "ma5_slope": 0.01, "ma15_slope": 0.01, "kc_upper_slope": 0.01, "kc_lower_slope": 0.01},
        "15m": {"trend": "BULLISH", "kc_mid_slope": 0.01, "ma5_slope": 0.01, "ma15_slope": 0.01, "kc_upper_slope": 0.01, "kc_lower_slope": 0.01},
    }

    monkeypatch.setattr(
        "core.services.paper_dual_trend_policy.paper_core_three_line_signal",
        lambda frame: {
            "target_side": "LONG",
            "direction": "BULLISH",
            "slopes": {},
            "closed_bar": {"timestamp": (now_min_sec - 60) * 1000},
            "reason": "CORE_THREE_LINE_LONG_CONFIRMED",
        },
    )
    monkeypatch.setattr(
        "core.services.paper_dual_trend_policy.paper_entry_problem",
        lambda frame, side, **kw: None,
    )
    monkeypatch.setattr(
        "core.gates.htf_trend_lock.validate_htf_entry_trend",
        lambda frame, side, **kwargs: (True, "OK", {}),
    )
    monkeypatch.setattr(
        "core.strategies.kc_ma_oi_meme_strategy.KCMaOIStrategy.evaluate",
        lambda self, strategy_input=None, **kw: TradeIntent(
            intent_type=IntentType.OPEN_LONG,
            symbol="龙虾/USDT",
            side=Side.LONG,
            price=101.45,
            amount_usdt=100.0,
            suggested_sl_price=0.0,
            reason="TEST_LONG_ENTRY",
        ),
    )

    sm = PositionStateMachine(symbol="龙虾/USDT", cooldown_bars_config=0)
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

    asyncio.run(_run_step4_dry_run_pipeline(engine, "龙虾/USDT", df, 101.45))
    assert sm.status == PositionStatus.OPEN
    assert sm.current_position is not None
    assert sm.current_position.stop_loss_price is None
    assert sm.current_position.extra.get("entry_candle_open_ts") == align_1m_candle_ts_sec(now_min_sec)


def test_is_entry_candle_locked_dual_condition():
    entry_bar_sec = 1_700_001_800  # 1700001800..1700001860
    pos = PositionSnapshot(
        symbol="龙虾/USDT",
        side=Side.LONG,
        status=PositionStatus.OPEN,
        entry_price=100.0,
        qty=1.0,
        open_timestamp_ms=(entry_bar_sec + 15) * 1000,
        extra={"entry_candle_open_ts": entry_bar_sec},
    )

    # (1) Same 1m bar -> locked
    df_same = _make_1m_df(count=30, end_open_sec=entry_bar_sec)
    assert is_entry_candle_locked(pos, df_same, now_ms=(entry_bar_sec + 30) * 1000) is True

    # (2) Next 1m bar exists, but latest closed bar is BEFORE entry_ts (e.g. closed bar open=entry_bar_sec-60, close=entry_bar_sec <= entry_bar_sec+15) -> locked
    df_next_stale_closed = _make_1m_df(count=30, end_open_sec=entry_bar_sec + 60)
    # Mark second-to-last bar (entry_bar_sec) as NOT closed so last closed is entry_bar_sec - 60
    df_next_stale_closed.at[df_next_stale_closed.index[-2], "is_closed"] = False
    assert is_entry_candle_locked(pos, df_next_stale_closed, now_ms=(entry_bar_sec + 70) * 1000) is True

    # (3) Next 1m bar AND latest closed bar closed strictly after entry_ts -> unlocked
    df_next_closed = _make_1m_df(count=30, end_open_sec=entry_bar_sec + 60)
    assert is_entry_candle_locked(pos, df_next_closed, now_ms=(entry_bar_sec + 70) * 1000) is False


def test_black_swan_same_bar_only_allows_extreme_single_candle():
    df = _make_1m_df(count=30)
    # Force 3 consecutive bars outside lower KC without a single-candle crash
    last_open = float(df["open"].iloc[-1])
    for idx in df.index[-3:]:
        df.at[idx, "kc_lower"] = last_open + 0.10
        df.at[idx, "close"] = last_open - 0.02
    res_blocked = check_black_swan_protection(
        position_side="LONG",
        entry_price=last_open,
        current_price=last_open - 0.02,
        df=df,
        leverage=5,
        single_candle_only=True,
    )
    assert res_blocked["triggered"] is False

    # Now make the live candle drop > 3x ATR & > 0.8% -> EXTREME_SINGLE_CANDLE triggers
    res_triggered = check_black_swan_protection(
        position_side="LONG",
        entry_price=last_open,
        current_price=last_open - 1.5,
        df=df,
        leverage=5,
        single_candle_only=True,
    )
    assert res_triggered["triggered"] is True
    assert res_triggered["trigger_type"] == "EXTREME_SINGLE_CANDLE"


def test_net_roi_lock_curve_on_initial_margin():
    pos = {
        "side": "LONG",
        "entry_price": 100.0,
        "qty": 10.0,
        "leverage": 5,
        "margin": 200.0,
        "extra": {
            "initial_margin": 200.0,
            "entry_fee": 0.5,
            "peak_net_roi": 0.0,
            "locked_roi_floor": 0.0,
        },
    }
    # At price 101.5, net ROE is about 6.95%; the live floor is peak minus 3pp.
    hit1, reason1, state1 = evaluate_net_roi_staged_profit_lock(pos, current_price=101.5, side="LONG")
    assert hit1 is False
    assert reason1 is None
    assert 5.0 <= state1["peak_net_roi"] < 10.0
    assert state1["locked_roi_floor"] == pytest.approx(state1["peak_net_roi"] - 3.0)

    # At price 102.6 -> gross_pnl = 26.0 -> ~12.49% Net ROI -> floor = peak - 3.0%
    hit2, _, state2 = evaluate_net_roi_staged_profit_lock(pos, current_price=102.6, side="LONG")
    assert hit2 is False
    assert state2["peak_net_roi"] >= 10.0
    assert abs(state2["locked_roi_floor"] - (state2["peak_net_roi"] - 3.0)) < 1e-6

    # Pullback below locked floor triggers exit
    hit3, reason3, _ = evaluate_net_roi_staged_profit_lock(pos, current_price=101.8, side="LONG")
    assert hit3 is True
    assert reason3 == "EXIT_BY_NET_ROI_STAGED_PROFIT_LOCK"


def test_trade_execution_guard_waterfall_opposite_reversal():
    guard = TradeExecutionGuard(cooldown_seconds=300.0)
    guard.record_close("LONG")

    ok_same, reason_same = guard.can_open("LONG", 0.0, allow_opposite_waterfall_reversal=True)
    assert ok_same is False
    assert "COOLDOWN_LOCK" in reason_same

    ok_opp_no_flag, reason_opp_no_flag = guard.can_open("SHORT", 0.0, allow_opposite_waterfall_reversal=False)
    assert ok_opp_no_flag is False
    assert "COOLDOWN_LOCK" in reason_opp_no_flag

    ok_opp_flag, _ = guard.can_open("SHORT", 0.0, allow_opposite_waterfall_reversal=True)
    assert ok_opp_flag is True


def test_priority4_normal_pullback_protection_on_15m_aligned():
    df = _make_1m_df(count=30)
    df.attrs["htf_trend_summary"] = {
        "15m": {
            "trend": "BULLISH",
            "kc_mid_slope": 0.01,
            "ma5_slope": 0.01,
            "ma15_slope": 0.01,
            "kc_upper_slope": 0.01,
            "kc_lower_slope": 0.01,
        },
        "5m": {
            "trend": "BULLISH",
            "kc_mid_slope": 0.01,
            "ma5_slope": 0.01,
            "ma15_slope": 0.01,
            "kc_upper_slope": 0.01,
            "kc_lower_slope": 0.01,
        },
    }
    # Create a 3-point peak in closed bars, but keep latest closed candle body strictly above kc_middle & ma15
    i3, i2, i1 = df.index[-4], df.index[-3], df.index[-2]
    df.at[i3, "high"] = 101.40
    df.at[i2, "high"] = 101.60
    df.at[i1, "high"] = 101.45
    df.at[i1, "open"] = 101.42
    df.at[i1, "close"] = 101.36
    df.at[i1, "kc_middle"] = 101.20
    df.at[i1, "ma15"] = 101.15

    pos = {
        "symbol": "龙虾/USDT",
        "side": "LONG",
        "entry_price": 100.0,
        "qty": 1.0,
        "leverage": 5,
        "margin": 20.0,
        "open_timestamp_ms": 1_700_000_000_000,
    }
    reason = paper_exit_reason(pos, df, quote=101.36)
    assert reason is None


def test_short_held_when_htf_bearish_despite_1m_rebound_exit_signal(monkeypatch, tmp_path):
    """Reproduce 0.01477 SHORT + 1m rebound green candle: must hold while HTF remains BEARISH."""
    monkeypatch.setattr("core.gateway.order_gateway.is_live_trading_allowed", lambda: False)
    monkeypatch.setattr("core.services.exits.hard_stop_service.POSITION_HARD_STOPS_ENABLED", False)
    monkeypatch.setattr(
        "core.services.symbol_runner._heal_stale_step4_position",
        lambda *_args, **_kwargs: False,
    )

    import time
    now_min_sec = (int(time.time()) // 60) * 60
    start_sec = now_min_sec - 29 * 60
    rows = []
    for i in range(30):
        c = 0.01490 - i * 0.000005
        rows.append({
            "timestamp": (start_sec + i * 60) * 1000,
            "open": c + 0.000005,
            "high": c + 0.000010,
            "low": c - 0.000005,
            "close": c,
            "volume": 1000.0,
            "kc_middle": c + 0.000005,
            "kc_upper": c + 0.000060,
            "kc_lower": c - 0.000050,
            "ma3": c,
            "ma5": c,
            "ma15": c + 0.000010,
            "atr": 0.000020,
            "is_closed": i < 29,
        })
    df = pd.DataFrame(rows)
    df.attrs["timeframe_ms"] = 60_000
    df.attrs["entry_finality_verified"] = True
    # 15m and 5m still strictly BEARISH (all 5 lines pointing down)
    bearish_snap = {
        "mid": 0.01480,
        "prev_mid": 0.01482,
        "upper": 0.01490,
        "prev_upper": 0.01492,
        "lower": 0.01470,
        "prev_lower": 0.01472,
        "ma5": 0.01478,
        "prev_ma5": 0.01480,
        "ma15": 0.01482,
        "prev_ma15": 0.01484,
    }
    df.attrs["htf_trend_summary"] = {
        "15m": dict(bearish_snap),
        "5m": dict(bearish_snap),
    }

    # Mock strategy returning the 1m noise exit ("破線轉虧無條件離場：雙防線轉向且漲破開倉均價")
    monkeypatch.setattr(
        "core.strategies.kc_ma_oi_meme_strategy.KCMaOIStrategy.evaluate",
        lambda self, strategy_input=None, **kw: TradeIntent(
            intent_type=IntentType.CLOSE_ALL,
            symbol="龙虾/USDT",
            side=Side.SHORT,
            price=0.01478,
            close_ratio=1.0,
            reason="破線轉虧無條件離場：雙防線轉向且漲破開倉均價",
        ),
    )

    sm = PositionStateMachine(symbol="龙虾/USDT", cooldown_bars_config=0)
    entry_ts_ms = (now_min_sec - 120) * 1000
    sm.on_entry(
        side=Side.SHORT,
        entry_price=0.01477,
        qty=47687.88,
        leverage=5,
        margin=140.87,
        stop_loss_price=None,
        timestamp_ms=entry_ts_ms,
        extra={"entry_candle_open_ts": now_min_sec - 120, "initial_margin": 140.87, "entry_fee": 0.35},
    )

    account = object.__new__(PaperAccount)
    account.balance = 143.75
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

    asyncio.run(_run_step4_dry_run_pipeline(engine, "龙虾/USDT", df, 0.01478))
    assert sm.status == PositionStatus.OPEN
    assert sm.current_position is not None
    assert sm.current_position.side == Side.SHORT
