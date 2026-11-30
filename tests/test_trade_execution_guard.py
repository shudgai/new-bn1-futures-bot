"""Unit tests for TradeExecutionGuard and Step 4 integration."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pandas as pd

from core.models.trading_types import IntentType, PositionStatus, Side, TradeIntent
from core.services.symbol_runner import _run_step4_dry_run_pipeline
from core.services.trade_execution_guard import TradeExecutionGuard, get_symbol_exec_guard


class _DummyEngine:
    def __init__(self):
        self.funding_rates = {}
        self.open_interest_changes = {}
        self.execution_exchange = None
        self.persist_state = False


def _make_bullish_frame(n: int = 50) -> pd.DataFrame:
    rows = []
    base_price = 100.0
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
            "timestamp": 1700000000000 + i * 60000,
            "open": o,
            "high": h,
            "low": l,
            "close": c,
            "volume": 1000.0,
            "is_closed": True,
        })
    df = pd.DataFrame(rows)
    df.attrs["entry_finality_verified"] = True
    df.attrs["timeframe_ms"] = 60000
    return df


def test_can_open_blocks_existing_position():
    guard = TradeExecutionGuard(cooldown_seconds=120)
    ok, reason = guard.can_open("LONG", 10.0)
    assert ok is False
    assert "已有持倉" in reason


def test_can_open_blocks_within_15s_and_allows_after(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr("core.services.trade_execution_guard.time.time", lambda: now[0])

    guard = TradeExecutionGuard(cooldown_seconds=120)
    guard.record_open()

    now[0] = 1010.0
    ok, reason = guard.can_open("LONG", 0.0)
    assert ok is False
    assert "15 秒" in reason

    now[0] = 1016.0
    ok, reason = guard.can_open("LONG", 0.0)
    assert ok is True
    assert reason == "OK"


def test_can_open_same_side_cooldown_and_opposite_side_allowed(monkeypatch):
    now = [2000.0]
    monkeypatch.setattr("core.services.trade_execution_guard.time.time", lambda: now[0])

    guard = TradeExecutionGuard(cooldown_seconds=120)
    guard.record_close("SHORT")

    now[0] = 2030.0
    ok_same, reason_same = guard.can_open("SHORT", 0.0)
    assert ok_same is False
    assert "COOLDOWN_LOCK" in reason_same

    ok_opp, reason_opp = guard.can_open("LONG", 0.0)
    assert ok_opp is False
    assert "COOLDOWN_LOCK" in reason_opp

    now[0] = 2121.0
    ok_after, reason_after = guard.can_open("SHORT", 0.0)
    assert ok_after is True
    assert reason_after == "OK"

    ok_opp_after, reason_opp_after = guard.can_open("LONG", 0.0)
    assert ok_opp_after is True
    assert reason_opp_after == "OK"


def test_can_close_blocks_within_30s_unless_emergency(monkeypatch):
    now = [3000.0]
    monkeypatch.setattr("core.services.trade_execution_guard.time.time", lambda: now[0])

    guard = TradeExecutionGuard(cooldown_seconds=120)
    ok_empty, _ = guard.can_close(0.0)
    assert ok_empty is False

    guard.record_open()
    now[0] = 3015.0
    ok_normal, reason_normal = guard.can_close(100.0, is_emergency=False)
    assert ok_normal is False
    assert "30 秒" in reason_normal

    ok_emerg, reason_emerg = guard.can_close(100.0, is_emergency=True)
    assert ok_emerg is True
    assert reason_emerg == "OK"

    now[0] = 3031.0
    ok_after, reason_after = guard.can_close(100.0, is_emergency=False)
    assert ok_after is True
    assert reason_after == "OK"


def test_step4_pipeline_blocks_normal_close_within_30s_and_allows_after(tmp_path, monkeypatch):
    monkeypatch.setattr("core.gateway.order_gateway.is_live_trading_allowed", lambda: False)
    now = [5000.0]
    monkeypatch.setattr("core.services.trade_execution_guard.time.time", lambda: now[0])

    from core.models.paper_account_tracker import PaperAccountTracker

    engine = _DummyEngine()
    engine._paper_tracker = PaperAccountTracker(
        log_file_path=str(tmp_path / "paper_trades.jsonl"),
        auto_resume=False,
    )
    symbol = "TEST_HOLD_COIN/USDT"
    frame = _make_bullish_frame(50)
    frame["ma5"] = frame["close"] - 0.1
    frame["ma15"] = frame["close"] - 0.2
    bar_open = float(frame.iloc[-1]["open"])
    quote = bar_open + 0.50

    ma_state = [(quote, quote - 0.2, quote - 0.3)]
    monkeypatch.setattr(
        "core.services.ma5_entry_slope.quote_adjusted_entry_mas",
        lambda _f, _q: ma_state[0],
    )

    from core.strategies.kc_ma_oi_meme_strategy import KCMaOiMemeStrategy

    strategy = KCMaOiMemeStrategy()
    engine._step4_kc_strategy = strategy

    next_intent = [
        TradeIntent(
            intent_type=IntentType.OPEN_LONG,
            symbol=symbol,
            side=Side.LONG,
            price=quote,
            amount_usdt=100.0,
            reason="非盤整黃金交叉+實體綠K",
            suggested_sl_price=quote * 0.98,
        )
    ]
    monkeypatch.setattr(
        strategy,
        "evaluate",
        lambda strategy_input=None, **_kwargs: next_intent[0],
    )

    # 1. Open LONG via Step 4 pipeline
    asyncio.run(_run_step4_dry_run_pipeline(engine, symbol, frame, quote))
    sm = engine._step4_state_machines[symbol]
    assert sm.status == PositionStatus.OPEN

    # Force strategy to emit a normal CLOSE_ALL intent on next call
    next_intent[0] = TradeIntent(
        intent_type=IntentType.CLOSE_ALL,
        symbol=symbol,
        side=Side.LONG,
        price=quote,
        close_ratio=1.0,
        reason="TRUE_PIVOT_MIDLINE_REVERSAL 真峰頂確認，立即平多並評估反手",
    )

    # 2. Within 30s -> blocked by TradeExecutionGuard
    now[0] = 5015.0
    asyncio.run(_run_step4_dry_run_pipeline(engine, symbol, frame, quote))
    assert sm.status == PositionStatus.OPEN
    assert sm.current_position is not None

    # 3. After 30s (on a new 1m bar so SAME_CANDLE_LOCK_HOLD does not block) -> close succeeds and records last_closed_side
    now[0] = 5035.0
    frame_next = frame.copy()
    frame_next["timestamp"] = frame_next["timestamp"] + 60_000
    asyncio.run(_run_step4_dry_run_pipeline(engine, symbol, frame_next, quote))
    assert sm.status != PositionStatus.OPEN
    assert sm.current_position is None

    guard = get_symbol_exec_guard(engine, symbol)
    assert guard.last_closed_side == "LONG"

    # 4. Re-entry within 120s -> blocked by TradeExecutionGuard
    now[0] = 5096.0  # different 1m bar so POST_EXIT_SAME_BAR_BLOCK doesn't trigger
    frame_reentry = frame_next.copy()
    frame_reentry["timestamp"] = frame_reentry["timestamp"] + 60_000
    next_intent[0] = TradeIntent(
        intent_type=IntentType.OPEN_LONG,
        symbol=symbol,
        side=Side.LONG,
        price=quote,
        amount_usdt=100.0,
        reason="非盤整黃金交叉+實體綠K",
        suggested_sl_price=quote * 0.98,
    )
    asyncio.run(_run_step4_dry_run_pipeline(engine, symbol, frame_reentry, quote))
    assert sm.status != PositionStatus.OPEN

    # 5. Opposite-side entry after 120s cooldown -> allowed
    now[0] = 5160.0
    short_quote = quote + 0.50  # >= +0.4% bounce from last_exit_price for WAIT_PULLBACK
    frame_short = frame_reentry.copy()
    frame_short["timestamp"] = frame_short["timestamp"] + 60_000
    frame_short.iloc[-2, frame_short.columns.get_loc("open")] = short_quote + 0.30
    frame_short.iloc[-2, frame_short.columns.get_loc("close")] = short_quote - 0.05
    frame_short.iloc[-2, frame_short.columns.get_loc("low")] = short_quote - 0.10
    frame_short.iloc[-2, frame_short.columns.get_loc("ma5")] = short_quote + 0.10
    frame_short.iloc[-2, frame_short.columns.get_loc("ma15")] = short_quote + 0.05
    if "kc_middle" not in frame_short.columns:
        frame_short["kc_middle"] = short_quote + 0.08
        frame_short["kc_lower"] = short_quote - 1.0
        frame_short["kc_upper"] = short_quote + 1.2
        frame_short["ema20"] = short_quote + 0.08
    else:
        frame_short.iloc[-2:, frame_short.columns.get_loc("kc_middle")] = short_quote + 0.08
        frame_short.iloc[-2:, frame_short.columns.get_loc("kc_lower")] = short_quote - 1.0
        frame_short.iloc[-2:, frame_short.columns.get_loc("kc_upper")] = short_quote + 1.2
        if "ema20" in frame_short.columns:
            frame_short.iloc[-2:, frame_short.columns.get_loc("ema20")] = short_quote + 0.08
    frame_short.iloc[-1, frame_short.columns.get_loc("open")] = short_quote + 0.05
    frame_short.iloc[-1, frame_short.columns.get_loc("close")] = short_quote
    frame_short.iloc[-1, frame_short.columns.get_loc("low")] = short_quote - 0.10
    frame_short.iloc[-1, frame_short.columns.get_loc("ma5")] = short_quote + 0.20
    frame_short.iloc[-1, frame_short.columns.get_loc("ma15")] = short_quote + 0.30
    ma_state[0] = (short_quote, short_quote + 0.2, short_quote + 0.3)
    next_intent[0] = TradeIntent(
        intent_type=IntentType.OPEN_SHORT,
        symbol=symbol,
        side=Side.SHORT,
        price=short_quote,
        amount_usdt=100.0,
        reason="非盤整死亡交叉+實體紅K",
        suggested_sl_price=short_quote * 1.02,
    )
    asyncio.run(_run_step4_dry_run_pipeline(engine, symbol, frame_short, short_quote))
    assert sm.status == PositionStatus.OPEN
    assert sm.current_position.side == Side.SHORT


def test_all_historical_trades_does_not_emit_fake_close_for_open_record(tmp_path, monkeypatch):
    import json
    from services import api as api_module

    jsonl_path = tmp_path / "paper_trades.jsonl"
    open_ts = 1795568838646
    jsonl_path.write_text(
        json.dumps({
            "timestamp": open_ts,
            "symbol": "龙虾/USDT",
            "side": "LONG",
            "entry_price": 0.01477,
            "exit_price": 0.01477,
            "qty": 9952.6066,
            "realized_pnl": -0.0735,
            "reason": "OPEN_LONG",
            "record_type": "OPEN",
            "extra": {"entry_reason": "非盤整黃金交叉+實體綠K"},
        }) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(api_module, "_paper_account_tracker", lambda: SimpleNamespace(log_file_path=str(jsonl_path)))
    monkeypatch.setattr(api_module.engine.account, "trades", [])
    monkeypatch.setattr(api_module, "_step4_state_machines", lambda: {})

    records = api_module.all_historical_trades()
    assert len(records) == 1
    assert records[0]["id"] == open_ts
    assert records[0]["action"] == "OPEN_LONG"
    assert records[0]["status"] == "OPENED"
    assert records[0]["reason"] == "非盤整黃金交叉+實體綠K"

    # Now append a CLOSE record without open_timestamp_ms (e.g. from reconciliation SL)
    close_ts = open_ts + 214000
    with open(jsonl_path, "a", encoding="utf-8") as f:
        f.write(json.dumps({
            "timestamp": close_ts,
            "symbol": "龙虾/USDT",
            "side": "LONG",
            "entry_price": 0.01477,
            "exit_price": 0.01470,
            "qty": 9952.6066,
            "realized_pnl": -0.6966,
            "reason": "STOP_LOSS_TRIGGERED",
            "record_type": "CLOSE",
            "extra": {"source": "RECONCILIATION"},
        }) + "\n")

    records_after_close = api_module.all_historical_trades()
    assert len(records_after_close) == 2, f"Expected exactly 2 rows (1 CLOSE, 1 OPEN), got {len(records_after_close)}"
    assert records_after_close[0]["action"] == "CLOSE_LONG"
    assert records_after_close[0]["id"] == close_ts
    assert records_after_close[1]["action"] == "OPEN_LONG"
    assert records_after_close[1]["id"] == open_ts


def test_all_historical_trades_displays_paper_close_fee(tmp_path, monkeypatch):
    import json
    from services import api as api_module
    from core.models.paper_account_tracker import PaperAccountTracker

    log_path = tmp_path / "paper_trades.jsonl"
    tracker = PaperAccountTracker(
        initial_balance=100.0,
        log_file_path=str(log_path),
        auto_resume=False,
    )
    tracker.on_open(
        symbol="NEW/USDT",
        side="LONG",
        entry_price=100.0,
        qty=2.0,
        open_fee=0.1,
        reason="OPEN_LONG",
        position_id="new-position",
        trade_uid="new-position:OPEN",
    )
    close_record = tracker.on_realized_pnl(
        symbol="NEW/USDT",
        side="LONG",
        entry_price=100.0,
        exit_price=101.0,
        qty=2.0,
        realized_pnl=2.0,
        close_fee=0.08,
        reason="TEST_CLOSE",
        position_id="new-position",
        trade_uid="new-position:CLOSE",
    )
    assert close_record.close_fee == 0.08
    restored_tracker = PaperAccountTracker(
        initial_balance=100.0,
        log_file_path=str(log_path),
        auto_resume=True,
    )
    restored_close = restored_tracker.get_closed_position_record("new-position")
    assert restored_close.close_fee == 0.08

    # Older records did not serialize close_fee; recover it from gross vs net PnL.
    with open(log_path, "a", encoding="utf-8") as ledger:
        ledger.write(json.dumps({
            "timestamp": close_record.timestamp + 1,
            "symbol": "OLD/USDT",
            "side": "SHORT",
            "entry_price": 100.0,
            "exit_price": 99.0,
            "qty": 2.0,
            "realized_pnl": 1.92,
            "reason": "LEGACY_CLOSE",
            "record_type": "CLOSE",
            "extra": {},
        }) + "\n")

    monkeypatch.setattr(api_module, "_paper_account_tracker", lambda: tracker)
    monkeypatch.setattr(api_module, "_step4_state_machines", lambda: {})
    monkeypatch.setattr(api_module.engine.account, "trades", [])

    records = api_module.all_historical_trades()
    close_by_symbol = {
        row["symbol"]: row for row in records if row["status"] == "CLOSED"
    }
    assert close_by_symbol["NEW/USDT"]["fee"] == 0.08
    assert close_by_symbol["NEW/USDT"]["pnl"] == 1.92
    assert close_by_symbol["OLD/USDT"]["fee"] == 0.08


def test_true_pivot_midline_turn_closes_long_and_flips_short():
    from core.models.trading_types import PositionSnapshot
    from core.strategies.kc_ma_oi_meme_strategy import KCMaOIStrategy, StrategyInput

    strategy = KCMaOIStrategy()
    rows = []
    # Build 25 uptrend bars, then 5 flat top bars, then 2 breakdown bars turning KC mid & MA15 down
    for i in range(25):
        c = 100.0 + i * 0.15
        rows.append({
            "timestamp": 1700000000000 + i * 60000,
            "open": c - 0.08,
            "high": c + 0.05,
            "low": c - 0.10,
            "close": c,
            "volume": 1000.0,
            "is_closed": True,
        })
    top = rows[-1]["close"]
    for j in range(5):
        rows.append({
            "timestamp": 1700000000000 + (25 + j) * 60000,
            "open": top,
            "high": top + 0.05,
            "low": top - 0.05,
            "close": top - (0.02 if j % 2 else -0.01),
            "volume": 900.0,
            "is_closed": True,
        })
    # Two strong red bars breaking below KC middle & MA15
    for k in range(3):
        prev_c = rows[-1]["close"]
        c = prev_c - 0.45
        rows.append({
            "timestamp": 1700000000000 + (30 + k) * 60000,
            "open": prev_c,
            "high": prev_c + 0.02,
            "low": c - 0.05,
            "close": c,
            "volume": 2500.0,
            "is_closed": True,
        })
    df = pd.DataFrame(rows)
    import time
    pos = PositionSnapshot(
        symbol="龙虾/USDT",
        side=Side.LONG,
        status=PositionStatus.OPEN,
        entry_price=100.5,
        qty=100.0,
        open_timestamp_ms=int(time.time() * 1000) - 10 * 60000,
        bars_held=10,
    )
    close_intent = strategy.evaluate(StrategyInput(
        symbol="龙虾/USDT",
        df=df,
        close=float(df.iloc[-1]["close"]),
        live_quote=float(df.iloc[-1]["close"]),
        live_bar_open=float(df.iloc[-1]["open"]),
        current_position=pos,
    ))
    assert close_intent.intent_type == IntentType.CLOSE_ALL
    assert "TRUE_PIVOT_MIDLINE_REVERSAL" in close_intent.reason

    # Immediately flip SHORT on pivot_flip_side
    flip_intent = strategy.evaluate(StrategyInput(
        symbol="龙虾/USDT",
        df=df,
        close=float(df.iloc[-1]["close"]),
        live_quote=float(df.iloc[-1]["close"]),
        live_bar_open=float(df.iloc[-1]["open"]),
        current_position=None,
        amount_usdt=700.0,
        pivot_flip_side=Side.SHORT,
    ))
    assert flip_intent.intent_type == IntentType.OPEN_SHORT
    assert "TRUE_PIVOT_FLIP_SHORT" in flip_intent.reason


def test_paper_account_manual_open_does_not_fail_atr_or_leak_balance(tmp_path, monkeypatch):
    from core.paper_account import PaperAccount

    acc = PaperAccount()
    acc.balance = 150.0
    acc.initial_balance = 150.0
    acc.positions = {}
    acc.state_file = str(tmp_path / "pa.json")
    monkeypatch.setattr(acc, "save_state", lambda: None)
    # 1. Missing frame on non-manual entry must fail closed WITHOUT deducting balance
    ok_fail = asyncio.run(acc.open_position(
        symbol="龙虾/USDT",
        side="LONG",
        price=0.015,
        amount_usdt=50.0,
        sl=0.0,
        tp=0.0,
        reason="TEST_FAIL",
        atr=0.0,
        leverage=5,
        entry_context={"entry_mode": "CHANNEL_SWING"},
    ))
    assert ok_fail is False
    assert acc.balance == 150.0

    # 2. Manual entry with valid atr succeeds even if only entry_gate_frame is supplied
    frame = _make_bullish_frame(10)
    frame["atr"] = 0.0002
    ok_manual = asyncio.run(acc.open_position(
        symbol="龙虾/USDT",
        side="LONG",
        price=0.015,
        amount_usdt=50.0,
        sl=0.0,
        tp=0.0,
        reason="手動開倉_LONG",
        atr=0.0002,
        leverage=5,
        entry_context={
            "entry_mode": "CHANNEL_SWING",
            "manual_entry": True,
            "source": "MANUAL",
            "entry_gate_frame": frame,
        },
    ))
    assert ok_manual is True
    assert "龙虾/USDT" in acc.positions


def test_paper_entry_problem_allows_core_three_line_short_without_outer_band_touch():
    from core.services.paper_dual_trend_policy import paper_entry_problem

    rows = []
    for i in range(25):
        c = 100.0 - i * 0.10
        rows.append({
            "timestamp": 1700000000000 + i * 60000,
            "open": c + 0.04,
            "high": c + 0.08,
            "low": c - 0.02,
            "close": c,
            "ma3": c + 0.05,
            "ma5": c + 0.10,
            "ma15": c + 0.25,
            "kc_middle": c + 0.30,
            "kc_upper": c + 1.00,
            "kc_lower": c - 0.80,
            "atr": 0.40,
            "is_closed": True,
        })
    df = pd.DataFrame(rows)
    df.attrs["timeframe_ms"] = 60_000
    assert paper_entry_problem(df, "SHORT") is None


def test_step4_kc_midline_direction_unchanged_blocks_swing_reversal_exit(tmp_path, monkeypatch):
    """驗證：開倉後平踩不平倉，中軌方向不變時，普通擺盪轉向一律一票否決平倉 (HOLD)！"""
    monkeypatch.setattr("core.gateway.order_gateway.is_live_trading_allowed", lambda: False)
    now = [10000.0]
    monkeypatch.setattr("core.services.trade_execution_guard.time.time", lambda: now[0])

    from core.models.paper_account_tracker import PaperAccountTracker
    from core.paper_account import PaperAccount

    engine = _DummyEngine()
    engine.account = PaperAccount()
    engine._paper_tracker = PaperAccountTracker(
        log_file_path=str(tmp_path / "paper_trades.jsonl"),
        auto_resume=False,
    )
    symbol = "TEST_HOLD_COIN/USDT"
    frame = _make_bullish_frame(50)
    frame.attrs["timeframe_ms"] = 60_000
    frame["ma3"] = frame["close"] + 0.05
    frame["ma5"] = frame["close"] - 0.1
    frame["ma15"] = frame["close"] - 0.2
    frame["kc_middle"] = frame["close"] - 0.3
    frame["kc_upper"] = frame["close"] + 0.5
    frame["kc_lower"] = frame["close"] - 0.8
    frame["atr"] = 0.20
    bar_open = float(frame.iloc[-1]["open"])
    quote = bar_open + 0.50

    ma_state = [(quote, quote - 0.2, quote - 0.3)]
    monkeypatch.setattr(
        "core.services.ma5_entry_slope.quote_adjusted_entry_mas",
        lambda _f, _q: ma_state[0],
    )

    from core.strategies.kc_ma_oi_meme_strategy import KCMaOiMemeStrategy
    strategy = KCMaOiMemeStrategy()
    engine._step4_kc_strategy = strategy

    # 1. 建立 LONG 持倉
    open_intent = TradeIntent(
        intent_type=IntentType.OPEN_LONG,
        symbol=symbol,
        side=Side.LONG,
        price=quote,
        amount_usdt=100.0,
        reason="非盤整黃金交叉+實體綠K",
        suggested_sl_price=quote * 0.98,
    )
    monkeypatch.setattr(strategy, "evaluate", lambda *args, **kwargs: open_intent)
    asyncio.run(_run_step4_dry_run_pipeline(engine, symbol, frame, quote))
    sm = engine._step4_state_machines[symbol]
    assert sm.status == PositionStatus.OPEN

    # 2. 超過 30s 後，若策略發出一般擺盪轉向（如 CONFIRMED_SWING_REVERSAL），但 KC 中軌仍然向上
    now[0] = 10050.0
    swing_exit_intent = TradeIntent(
        intent_type=IntentType.CLOSE_ALL,
        symbol=symbol,
        side=Side.LONG,
        price=quote,
        close_ratio=1.0,
        reason="EXIT_BY_CONFIRMED_SWING_REVERSAL",
    )
    monkeypatch.setattr(strategy, "evaluate", lambda *args, **kwargs: swing_exit_intent)
    asyncio.run(_run_step4_dry_run_pipeline(engine, symbol, frame, quote))

    # 中軌方向未變，一票否決平倉，必須依然保持 OPEN 續抱！
    assert sm.status == PositionStatus.OPEN
    assert sm.current_position is not None
