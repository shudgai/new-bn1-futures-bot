"""純大週期 (HTF-Only) 開倉與平倉驗證測試。

驗證目標：
1. 小週期 (1m/3m) 訊號不可單獨觸發開倉，大週期資料缺失或處於 CHOP/FLAT 無轉向時嚴格禁止開倉。
2. 大週期 (5m/15m) 趨勢開始或確立時，即使 1m 小週期未對齊也能順利開倉 (HTF_ONLY_ENTRY)。
3. 持倉期間，小週期訊號不可觸發一般平倉；大週期結束 (FLAT / 反轉 / 三態反轉) 立即平倉。
4. htf_regime_gate 在 UNKNOWN 時嚴格 Fail-Closed。
"""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from core.gates.htf_regime_gate import evaluate_htf_regime_entry_gate
from core.gates.htf_trend_lock import evaluate_htf_only_entry, summarize_htf_frames
from core.models.paper_account_tracker import PaperAccountTracker
from core.models.trading_types import IntentType, PositionStateMachine, PositionStatus, Side, TradeIntent
from core.paper_account import PaperAccount
from core.services.symbol_runner import _run_step4_dry_run_pipeline


def _make_1m_df(bars: int = 30, *, chop_1m: bool = True) -> pd.DataFrame:
    now_ms = int(time.time() // 60 * 60 * 1000)
    rows = []
    for i in range(bars):
        ts = now_ms - (bars - 1 - i) * 60_000
        # 1m 故意做平/小震盪，確保不依賴 1m 三線對齊
        c = 100.0 + (0.02 if (chop_1m and i % 2 == 0) else -0.02 if chop_1m else 0.1 * i)
        o = c - 0.01 if not chop_1m else (c + 0.03 if i % 2 == 1 else c - 0.03)
        rows.append({
            "timestamp": ts,
            "open": o,
            "high": max(o, c) + 0.05,
            "low": min(o, c) - 0.05,
            "close": c,
            "volume": 1000.0,
            "ma3": c,
            "ma5": 100.0,
            "ma15": 100.0,
            "kc_middle": 100.0,
            "kc_upper": 101.0,
            "kc_lower": 99.0,
            "atr": 0.2,
            "is_closed": i < bars - 1,
        })
    df = pd.DataFrame(rows)
    df.attrs["timeframe_ms"] = 60_000
    return df


def _make_htf_df(tf_ms: int, mode: str, bars: int = 20) -> pd.DataFrame:
    now_ms = int(time.time() // (tf_ms // 1000) * (tf_ms // 1000) * 1000)
    rows = []
    for i in range(bars):
        ts = now_ms - (bars - 1 - i) * tf_ms
        if mode == "BULLISH":
            base = 98.0 + i * 0.25
            ema40 = 96.5 + i * 0.05
            ma15 = 97.5 + i * 0.18
            ma5 = base - 0.05
            kc_mid = 97.8 + i * 0.20
            kc_up = kc_mid + 2.0 + i * 0.02
            kc_lo = kc_mid - 2.0 + i * 0.02
        elif mode == "BEARISH":
            base = 105.0 - i * 0.25
            ema40 = 106.5 - i * 0.05
            ma15 = 105.5 - i * 0.18
            ma5 = base + 0.05
            kc_mid = 105.2 - i * 0.20
            kc_up = kc_mid + 2.0 - i * 0.02
            kc_lo = kc_mid - 2.0 - i * 0.02
        else:  # CHOP / FLAT
            base = 100.0
            ema40 = 100.0
            ma15 = 100.0
            ma5 = 100.0
            kc_mid = 100.0
            kc_up = 101.5
            kc_lo = 98.5
        rows.append({
            "timestamp": ts,
            "open": base - 0.05 if mode == "BULLISH" else base + 0.05,
            "high": base + 0.2,
            "low": base - 0.2,
            "close": base,
            "volume": 5000.0,
            "ma5": ma5,
            "ma15": ma15,
            "ema40": ema40,
            "kc_middle": kc_mid,
            "kc_upper": kc_up,
            "kc_lower": kc_lo,
            "atr": 0.4,
            "is_closed": i < bars - 1,
        })
    df = pd.DataFrame(rows)
    df.attrs["timeframe_ms"] = tf_ms
    return df


def _make_5m_true_peak_df() -> pd.DataFrame:
    last_open = int(time.time() // 300) * 300_000 - 300_000
    bars = [
        (99.5, 100.0, 99.0, 99.8),
        (100.0, 102.0, 99.8, 101.0),
        (100.8, 101.5, 100.2, 100.4),
        (101.2, 101.4, 99.8, 100.0),
    ]
    rows = []
    for index, (opened, high, low, close) in enumerate(bars):
        rows.append({
            "timestamp": last_open - (len(bars) - 1 - index) * 300_000,
            "open": opened,
            "high": high,
            "low": low,
            "close": close,
            "volume": 5000.0,
            "ma5": 100.5 if index in (2, 3) else 100.0,
            "ma15": 100.0,
            "kc_middle": 100.0,
            "kc_upper": 101.0,
            "kc_lower": 99.0,
            "atr": 0.4,
            "is_closed": True,
        })
    frame = pd.DataFrame(rows)
    frame.attrs["timeframe_ms"] = 300_000
    return frame


def _make_engine(tmp_path, sm: PositionStateMachine) -> SimpleNamespace:
    account = object.__new__(PaperAccount)
    account.balance = 1000.0
    account.available_balance = 1000.0
    account.positions = {}
    account.position_meta = {}
    account._step4_entry_in_progress = set()
    account._step4_close_in_progress = set()
    account._paper_cross_entry_locks = {}
    account._macro_trend_frame_5m = {}
    account._macro_trend_frame_15m = {}

    return SimpleNamespace(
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


def test_htf_regime_gate_fail_closed_on_unknown():
    allowed, reason, _ = evaluate_htf_regime_entry_gate(
        side="LONG", df_15m=None, df_5m=None, df_1m=None, current_price=100.0,
    )
    assert allowed is False
    assert "大週期資料不足" in reason


def test_ltf_only_cannot_open_when_htf_chop_or_missing(monkeypatch, tmp_path):
    monkeypatch.setattr("core.gateway.order_gateway.is_live_trading_allowed", lambda: False)
    # 即使 1m strategy 想開多（含 TRUE_PIVOT_FLIP），大週期為 CHOP 時也絕不允許開倉
    monkeypatch.setattr(
        "core.strategies.kc_ma_oi_meme_strategy.KCMaOIStrategy.evaluate",
        lambda self, strategy_input=None, **kw: TradeIntent(
            intent_type=IntentType.OPEN_LONG,
            symbol="龙虾/USDT",
            side=Side.LONG,
            price=100.0,
            amount_usdt=100.0,
            reason="TRUE_PIVOT_FLIP_LONG",
        ),
    )

    sm = PositionStateMachine(symbol="龙虾/USDT", cooldown_bars_config=0)
    engine = _make_engine(tmp_path, sm)

    df_1m = _make_1m_df(chop_1m=False)
    df_5m = _make_htf_df(300_000, "CHOP")
    df_15m = _make_htf_df(900_000, "CHOP")
    df_1m.attrs["df_5m"] = df_5m
    df_1m.attrs["df_15m"] = df_15m
    df_1m.attrs["htf_trend_summary"] = summarize_htf_frames(df_5m, df_15m)

    asyncio.run(_run_step4_dry_run_pipeline(engine, "龙虾/USDT", df_1m, 100.0))
    assert sm.status == PositionStatus.NONE
    assert sm.current_position is None


def test_htf_cycle_start_opens_even_when_1m_is_choppy(monkeypatch, tmp_path):
    monkeypatch.setattr("core.gateway.order_gateway.is_live_trading_allowed", lambda: False)
    # 1m 策略回傳 NONE，且 1m K 線是震盪的
    monkeypatch.setattr(
        "core.strategies.kc_ma_oi_meme_strategy.KCMaOIStrategy.evaluate",
        lambda self, strategy_input=None, **kw: TradeIntent(IntentType.NONE, symbol="龙虾/USDT"),
    )

    sm = PositionStateMachine(symbol="龙虾/USDT", cooldown_bars_config=0)
    engine = _make_engine(tmp_path, sm)

    df_1m = _make_1m_df(chop_1m=True)
    df_5m = _make_htf_df(300_000, "BULLISH")
    df_15m = _make_htf_df(900_000, "BULLISH")
    df_1m.attrs["df_5m"] = df_5m
    df_1m.attrs["df_15m"] = df_15m
    df_1m.attrs["htf_trend_summary"] = summarize_htf_frames(df_5m, df_15m)
    quote = float(df_15m.iloc[-2]["close"])

    # 先確認 evaluate_htf_only_entry 授權 LONG
    side, reason, _ = evaluate_htf_only_entry(
        df_1m, frame_5m=df_5m, frame_15m=df_15m, quote=quote, symbol="龙虾/USDT",
    )
    assert side == "LONG", f"Expected LONG, got {side} ({reason})"

    asyncio.run(_run_step4_dry_run_pipeline(engine, "龙虾/USDT", df_1m, quote))
    assert sm.status == PositionStatus.OPEN
    assert sm.current_position is not None
    assert sm.current_position.side == Side.LONG
    assert sm.current_position.extra.get("entry_reason", "").startswith("HTF_ONLY_LONG:")


@pytest.mark.parametrize(
    ("mode", "expected_side", "trigger_tag"),
    [
        ("BULLISH", "LONG", "HTF_REGIME_BULLISH_5M_ALIGNED"),
        ("BEARISH", "SHORT", "HTF_REGIME_BEARISH_5M_ALIGNED"),
    ],
)
def test_htf_regime_directional_fallback_opens_when_five_line_trend_is_early(
    monkeypatch, tmp_path, mode, expected_side, trigger_tag,
):
    monkeypatch.setattr("core.gateway.order_gateway.is_live_trading_allowed", lambda: False)
    monkeypatch.setattr(
        "core.strategies.kc_ma_oi_meme_strategy.KCMaOIStrategy.evaluate",
        lambda self, strategy_input=None, **kw: TradeIntent(IntentType.NONE, symbol="龙虾/USDT"),
    )

    sm = PositionStateMachine(symbol="龙虾/USDT", cooldown_bars_config=0)
    engine = _make_engine(tmp_path, sm)
    df_1m = _make_1m_df(chop_1m=True)
    df_5m = _make_htf_df(300_000, mode)
    df_15m = _make_htf_df(900_000, mode)
    if expected_side == "SHORT":
        live_index = df_1m.index[-1]
        df_1m.at[live_index, "open"] = 101.0
        df_1m.at[live_index, "high"] = 101.01

    # The 15m regime is directional, while an early MA/KC turn leaves the
    # five-line classifier mixed. The 5m midline and close still align.
    turn = -0.01 if expected_side == "LONG" else 0.01
    for frame, columns in (
        (df_5m, ("ma5",)),
        (df_15m, ("ma5", "kc_middle")),
    ):
        for column in columns:
            frame.iloc[-2, frame.columns.get_loc(column)] = (
                float(frame.iloc[-3][column]) + turn
            )

    df_1m.attrs["df_5m"] = df_5m
    df_1m.attrs["df_15m"] = df_15m
    df_1m.attrs["htf_trend_summary"] = summarize_htf_frames(df_5m, df_15m)
    quote = float(df_15m.iloc[-2]["close"])

    side, reason, details = evaluate_htf_only_entry(
        df_1m,
        frame_5m=df_5m,
        frame_15m=df_15m,
        quote=quote,
        symbol="龙虾/USDT",
    )
    assert side == expected_side, f"Expected HTF early-turn {expected_side}, got {side} ({reason})"
    assert details["trigger_tag"] == trigger_tag
    assert details["15m"]["regime_directional_fallback"] is True

    asyncio.run(_run_step4_dry_run_pipeline(engine, "龙虾/USDT", df_1m, quote))
    assert sm.status == PositionStatus.OPEN
    assert sm.current_position is not None
    assert sm.current_position.side == Side(expected_side)


def test_htf_flat_holds_until_5m_true_peak_and_ltf_cannot_close(monkeypatch, tmp_path):
    monkeypatch.setattr("core.gateway.order_gateway.is_live_trading_allowed", lambda: False)
    monkeypatch.setattr(
        "core.services.symbol_runner._heal_stale_step4_position",
        lambda *_args, **_kwargs: False,
    )
    # 1m 策略想平倉，但大週期仍為 BULLISH -> 不應平倉
    monkeypatch.setattr(
        "core.strategies.kc_ma_oi_meme_strategy.KCMaOIStrategy.evaluate",
        lambda self, strategy_input=None, **kw: TradeIntent(
            intent_type=IntentType.CLOSE_ALL,
            symbol="龙虾/USDT",
            side=Side.LONG,
            price=102.0,
            reason="LTF_1M_EXIT_NOISE",
        ),
    )

    sm = PositionStateMachine(symbol="龙虾/USDT", cooldown_bars_config=0)
    sm.on_entry(
        side=Side.LONG,
        entry_price=100.0,
        qty=10.0,
        leverage=5,
        margin=200.0,
        stop_loss_price=97.0,
        timestamp_ms=1_700_000_000_000,
    )
    engine = _make_engine(tmp_path, sm)

    df_1m = _make_1m_df(chop_1m=True)
    df_5m_bull = _make_htf_df(300_000, "BULLISH")
    df_15m_bull = _make_htf_df(900_000, "BULLISH")
    df_1m.attrs["df_5m"] = df_5m_bull
    df_1m.attrs["df_15m"] = df_15m_bull
    df_1m.attrs["htf_trend_summary"] = summarize_htf_frames(df_5m_bull, df_15m_bull)

    asyncio.run(_run_step4_dry_run_pipeline(engine, "龙虾/USDT", df_1m, 102.0))
    assert sm.status == PositionStatus.OPEN

    # FLAT alone is not a close authority without a 5m true peak.
    df_5m_flat = _make_htf_df(300_000, "CHOP")
    df_15m_flat = _make_htf_df(900_000, "CHOP")
    df_1m.attrs["df_5m"] = df_5m_flat
    df_1m.attrs["df_15m"] = df_15m_flat
    df_1m.attrs["htf_trend_summary"] = summarize_htf_frames(df_5m_flat, df_15m_flat)

    asyncio.run(_run_step4_dry_run_pipeline(engine, "龙虾/USDT", df_1m, 102.0))
    assert sm.status == PositionStatus.OPEN
    assert sm.current_position is not None

    # A post-entry 5m true peak authorizes the close even before the 15m trend turns.
    df_5m_peak = _make_5m_true_peak_df()
    df_1m.attrs["df_5m"] = df_5m_peak
    df_1m.attrs["htf_trend_summary"] = summarize_htf_frames(df_5m_peak, df_15m_flat)
    asyncio.run(_run_step4_dry_run_pipeline(engine, "龙虾/USDT", df_1m, 102.0))
    assert sm.status == PositionStatus.NONE
    assert sm.current_position is None


def test_wrong_direction_same_bar_tick_hard_stop(monkeypatch, tmp_path):
    """開倉後同根 K 線立即反向大跌達 -2.5% ROE 時，TICK_HARD_STOP 不得被 same_entry_bar 阻擋。"""
    monkeypatch.setattr("core.gateway.order_gateway.is_live_trading_allowed", lambda: False)
    df_1m = _make_1m_df(chop_1m=True)
    df_5m = _make_htf_df(300_000, "BULLISH")
    df_15m = _make_htf_df(900_000, "BULLISH")
    df_1m.attrs["df_5m"] = df_5m
    df_1m.attrs["df_15m"] = df_15m
    df_1m.attrs["htf_trend_summary"] = summarize_htf_frames(df_5m, df_15m)

    sm = PositionStateMachine(symbol="龙虾/USDT", cooldown_bars_config=0)
    current_bar_ms = int(df_1m.iloc[-1]["timestamp"])
    position_id = "tick-hard-stop-position"
    sm.on_entry(
        side=Side.LONG,
        entry_price=100.0,
        qty=10.0,
        leverage=5,
        margin=200.0,
        stop_loss_price=97.0,
        timestamp_ms=current_bar_ms + 1000,
        extra={"entry_candle_open_time_ms": current_bar_ms, "position_id": position_id},
    )
    engine = _make_engine(tmp_path, sm)
    engine.account.positions["龙虾/USDT"] = {
        "symbol": "龙虾/USDT",
        "side": "LONG",
        "entry_price": 100.0,
        "qty": 10.0,
        "margin": 200.0,
        "position_id": position_id,
    }
    engine.account.position_meta["龙虾/USDT"] = {"position_id": position_id}

    # 5x 槓桿下，價格跌 0.6% (100 -> 99.4) 即超過 -2.5% 淨 ROE
    asyncio.run(_run_step4_dry_run_pipeline(engine, "龙虾/USDT", df_1m, 99.4))
    assert sm.status == PositionStatus.NONE
    assert sm.current_position is None
    assert engine.account.positions == {}
    assert engine.account.position_meta == {}
    assert engine._paper_tracker.get_closed_position_record(position_id) is not None


def test_stale_account_position_self_heals_from_confirmed_close_ledger(tmp_path):
    from core.services.symbol_runner import _heal_stale_step4_account_position

    sm = PositionStateMachine(symbol="龙虾/USDT", cooldown_bars_config=0)
    engine = _make_engine(tmp_path, sm)
    position_id = "confirmed-closed-short"
    engine.account.positions["龙虾/USDT"] = {
        "symbol": "龙虾/USDT",
        "side": "SHORT",
        "entry_price": 100.0,
        "qty": 2.0,
        "margin": 40.0,
        "position_id": position_id,
    }
    engine.account.position_meta["龙虾/USDT"] = {"position_id": position_id}
    engine._paper_tracker.on_realized_pnl(
        symbol="龙虾/USDT",
        side="SHORT",
        entry_price=100.0,
        exit_price=99.0,
        qty=2.0,
        realized_pnl=2.0,
        reason="TICK_HARD_STOP_ROE",
        extra={"action": "CLOSE_ALL"},
        position_id=position_id,
    )

    assert _heal_stale_step4_account_position(
        sm, engine._paper_tracker, engine, "龙虾/USDT", persist=False,
    ) is True
    assert engine.account.positions == {}
    assert engine.account.position_meta == {}


def test_htf_wrong_direction_stop_on_5m_break_or_chop():
    from core.services.exits.htf_cycle_exit_gate import evaluate_htf_wrong_direction_stop
    from core.services.exits.tick_hard_stop import compute_stop_structure_price

    # 1. compute_stop_structure_price 不得回傳高於開倉價的多單防守位
    sl_long = compute_stop_structure_price("LONG", current_price=100.0, df_1m=None, kc_middle=102.0)
    assert sl_long < 100.0

    # 2. 獲利中不誤砍
    df_1m = _make_1m_df(chop_1m=True)
    df_5m_bear = _make_htf_df(300_000, "BEARISH")
    df_15m_bull = _make_htf_df(900_000, "BULLISH")
    pos = {"symbol": "龙虾/USDT", "side": "LONG", "entry_price": 100.0, "leverage": 5.0}
    ok_win, _, _ = evaluate_htf_wrong_direction_stop(
        pos, df_1m, current_quote=101.0, leverage=5.0, frame_5m=df_5m_bear, frame_15m=df_15m_bull,
    )
    assert ok_win is False

    # 3. 虧損 -0.6% ROE 且 5m 破位反向 -> 立即停損
    # 5x 槓桿下，100 -> 99.95 gross=-0.05%, 含雙邊手續費 0.08% -> net_roe = (-0.13%)*5 = -0.65% <= -0.5%
    ok_loss, reason_loss, _ = evaluate_htf_wrong_direction_stop(
        pos, df_1m, current_quote=99.95, leverage=5.0, frame_5m=df_5m_bear, frame_15m=df_15m_bull,
    )
    assert ok_loss is True
    assert reason_loss == "EXIT_BY_HTF_WRONG_DIRECTION_SL"
