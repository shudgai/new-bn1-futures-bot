import asyncio
from types import SimpleNamespace

import pandas as pd

from core.gates.htf_trend_lock import (
    classify_htf_discipline_state,
    htf_cycle_ended_evidence,
    htf_cycle_start_evidence,
    htf_direction,
    validate_htf_entry_trend,
)
from core.gates.unified_pipeline_gates import ExitGate
from core.models.paper_account_tracker import PaperAccountTracker
from core.models.trading_types import (
    IntentType,
    PositionStateMachine,
    PositionStatus,
    Side,
    TradeIntent,
)
from core.paper_account import PaperAccount
from core.services import mtf_kc_state_machine as mtf
from core.services.execution_manager import ExecutionManager
from core.services.paper_dual_trend_policy import (
    paper_entry_problem,
    paper_exit_reason,
    update_wave_direction,
)
from core.services.symbol_runner import _run_step4_dry_run_pipeline


def _make_1m_df(count: int = 30, base: float = 100.0, offset_bars: int = 0) -> pd.DataFrame:
    import time
    start_ms = (int(time.time() // 60) - count + offset_bars) * 60_000
    rows = []
    for i in range(count):
        c = base + i * 0.05
        rows.append({
            "timestamp": start_ms + i * 60_000,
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


def _htf_snapshot(direction: str) -> dict:
    if direction == "BULLISH":
        lines = {
            "upper": (100.3, 100.2, 100.3, 100.4),
            "mid": (99.8, 99.7, 99.8, 99.9),
            "lower": (99.3, 99.2, 99.3, 99.4),
            "ma5": (100.1, 100.0, 100.1, 100.2),
            "ma15": (99.9, 99.8, 99.9, 100.0),
        }
    elif direction == "BEARISH":
        lines = {
            "upper": (100.0, 100.1, 100.0, 99.9),
            "mid": (99.5, 99.6, 99.5, 99.4),
            "lower": (99.0, 99.1, 99.0, 98.9),
            "ma5": (100.1, 100.2, 100.1, 100.0),
            "ma15": (100.3, 100.4, 100.3, 100.2),
        }
    elif direction == "TURN_DOWN":
        lines = {
            "upper": (100.0, 100.1, 100.2, 100.1),
            "mid": (99.5, 99.6, 99.7, 99.6),
            "lower": (99.0, 99.1, 99.2, 99.1),
            "ma5": (100.1, 100.2, 100.3, 100.2),
            "ma15": (100.3, 100.4, 100.5, 100.4),
        }
    elif direction == "BULLISH_CONTINUED":
        lines = {
            "upper": (100.0, 100.1, 100.2, 100.3),
            "mid": (99.5, 99.6, 99.7, 99.8),
            "lower": (99.0, 99.1, 99.2, 99.3),
            "ma5": (100.1, 100.2, 100.3, 100.4),
            "ma15": (99.9, 100.0, 100.1, 100.2),
        }
    else:
        lines = {
            "upper": (100.5, 100.5, 100.5, 100.5),
            "mid": (100.0, 100.0, 100.0, 100.0),
            "lower": (99.5, 99.5, 99.5, 99.5),
            "ma5": (100.1, 100.1, 100.1, 100.1),
            "ma15": (99.9, 99.9, 99.9, 99.9),
        }
    result = {
        "prev_close": 99.9,
        "close": 100.1,
        "open": 99.9,
    }
    for key, values in lines.items():
        alias = key
        result[f"prev3_{alias}"] = values[0]
        result[f"prev2_{alias}"] = values[1]
        result[f"prev_{alias}"] = values[2]
        result[alias] = values[3]
    return result


def _set_macro_location(df: pd.DataFrame, side: str) -> pd.DataFrame:
    row_index = df.index[-2]
    values = (
        {
            "open": 99.4, "high": 99.55, "low": 99.35, "close": 99.5,
            "kc_upper": 101.0, "kc_middle": 100.0, "kc_lower": 99.0,
            "ma5": 99.4, "ma15": 99.2, "atr": 1.0,
        }
        if side == "LONG"
        else {
            "open": 100.6, "high": 100.65, "low": 100.45, "close": 100.5,
            "kc_upper": 101.0, "kc_middle": 100.0, "kc_lower": 99.0,
            "ma5": 100.6, "ma15": 100.8, "atr": 1.0,
        }
    )
    for column, value in values.items():
        df.at[row_index, column] = value
    return df


def _set_core_short_entry(df: pd.DataFrame) -> pd.DataFrame:
    row_index = df.index[-2]
    values = {
        "open": 100.7, "high": 100.72, "low": 100.42, "close": 100.5,
        "kc_upper": 101.0, "kc_middle": 100.6, "kc_lower": 99.0,
        "ma3": 100.55, "ma5": 100.65, "ma15": 100.7, "atr": 1.0,
    }
    for column, value in values.items():
        df.at[row_index, column] = value
    return df


def test_htf_cycle_exits_only_after_all_five_lines_reverse():
    df = _make_1m_df()

    # Still bullish -> no cycle-end exit for LONG
    df.attrs["htf_trend_summary"] = {
        "5m": _htf_snapshot("BULLISH"),
        "15m": _htf_snapshot("BULLISH"),
    }
    assert htf_direction(df) == "UPTREND"
    assert htf_cycle_ended_evidence(df, "LONG") is None
    assert paper_exit_reason({"side": "LONG", "entry_price": 100.0}, df, 101.0) is None

    # State B: HTF turns FLAT (oscillation/invalidated) -> close position and wait in cash.
    df.attrs["htf_trend_summary"] = {
        "5m": _htf_snapshot("FLAT"),
        "15m": _htf_snapshot("FLAT"),
    }
    assert htf_direction(df) == "FLAT"
    flat_ev = htf_cycle_ended_evidence(df, "LONG")
    assert flat_ev is not None
    assert flat_ev["htf_state"] == "STATE_B_FLAT_EXIT"
    assert paper_exit_reason({"side": "LONG", "entry_price": 100.0}, df, 101.0) == "EXIT_BY_HTF_CYCLE_END"

    # A single closed 15m candle where all five lines turn down exits LONG.
    df.attrs["htf_trend_summary"] = {
        "5m": _htf_snapshot("TURN_DOWN"),
        "15m": _htf_snapshot("TURN_DOWN"),
    }
    assert htf_cycle_ended_evidence(df, "LONG") is not None
    assert paper_exit_reason({"side": "LONG", "entry_price": 100.0}, df, 101.0) == "EXIT_BY_HTF_CYCLE_END"

    # ExitGate.evaluate also immediately exits when HTF cycle ends
    should_exit, reason, _ = ExitGate.evaluate(
        pos={"side": "LONG", "entry_price": 100.0, "symbol": "龙虾/USDT"},
        market_data={"raw_df": df, "current_price": 101.0, "symbol": "龙虾/USDT"},
    )
    assert should_exit is True
    assert reason == "EXIT_BY_HTF_CYCLE_END"

    # SHORT position exits when 15m turns FLAT or BULLISH
    assert htf_cycle_ended_evidence(df, "SHORT") is None
    df.attrs["htf_trend_summary"] = {
        "5m": _htf_snapshot("BULLISH"),
        "15m": _htf_snapshot("BULLISH"),
    }
    assert htf_cycle_ended_evidence(df, "SHORT") is not None


def test_paper_entry_uses_core_three_lines_while_htf_validator_remains_separate():
    df = _set_macro_location(_make_1m_df(), "LONG")

    # Pure FLAT on both 5m and 15m -> must NOT enter LONG or SHORT
    df.attrs["htf_trend_summary"] = {
        "5m": _htf_snapshot("FLAT"),
        "15m": _htf_snapshot("FLAT"),
    }
    ok_long, reason_long, _ = validate_htf_entry_trend(df, "LONG")
    ok_short, reason_short, _ = validate_htf_entry_trend(df, "SHORT")
    assert ok_long is False
    assert ok_short is False
    assert reason_long == "BLOCKED_HTF_NO_ALIGNED_TREND_OR_TURN"
    assert paper_entry_problem(df, "LONG", quote=101.4).startswith("BLOCKED_CORE_THREE_LINE_")
    assert paper_entry_problem(df, "SHORT", quote=101.4).startswith("BLOCKED_CORE_THREE_LINE_")

    # Confirmed reversal to BEARISH -> SHORT is permitted, LONG is blocked
    df = _set_macro_location(df, "SHORT")
    df.attrs["htf_trend_summary"] = {
        "5m": _htf_snapshot("BEARISH"),
        "15m": _htf_snapshot("BEARISH"),
    }
    ok_short_rev, _, _ = validate_htf_entry_trend(df, "SHORT")
    ok_long_rev, _, _ = validate_htf_entry_trend(df, "LONG")
    assert ok_short_rev is True
    assert ok_long_rev is False
    assert htf_cycle_start_evidence(df, "SHORT") is not None

    # An aligned HTF state (BULLISH_CONTINUED) is permitted; HTF uses state, LTF uses trigger.
    df = _set_macro_location(df, "LONG")
    df.attrs["htf_trend_summary"] = {
        "5m": _htf_snapshot("BULLISH_CONTINUED"),
        "15m": _htf_snapshot("BULLISH_CONTINUED"),
    }
    ok_continued, reason_continued, _ = validate_htf_entry_trend(df, "LONG")
    assert ok_continued is True
    assert reason_continued == "PERMIT_HTF_TREND_OR_TURN"

    # A valid cycle signal still fails the mandatory macro-candle location veto.
    df = _set_macro_location(df, "SHORT")
    bad_location_idx = df.index[-2]
    df.at[bad_location_idx, "open"] = 100.6
    df.at[bad_location_idx, "high"] = 100.65
    df.at[bad_location_idx, "low"] = 100.1
    df.at[bad_location_idx, "close"] = 100.2
    df.attrs["htf_trend_summary"] = {
        "5m": _htf_snapshot("BEARISH"),
        "15m": _htf_snapshot("BEARISH"),
    }
    ok_bad_location, reason_bad_location, _ = validate_htf_entry_trend(df, "SHORT")
    assert ok_bad_location is False
    assert reason_bad_location.startswith("BLOCKED_MACRO_CANDLE_STRUCTURE:")


def test_step4_closes_on_five_line_reversal_and_waits_for_new_cycle(monkeypatch, tmp_path):
    monkeypatch.setattr("core.gateway.order_gateway.is_live_trading_allowed", lambda: False)

    df = _make_1m_df()
    df.attrs["htf_trend_summary"] = {
        "5m": _htf_snapshot("TURN_DOWN"),
        "15m": _htf_snapshot("TURN_DOWN"),
    }

    import time
    entry_ts_ms = (time.time() - 120.0) * 1000.0
    sm = PositionStateMachine(symbol="龙虾/USDT", cooldown_bars_config=0)
    sm.wave_trend_direction = "UPTREND"
    sm.wave_trade_count = 2
    sm.on_entry(
        side=Side.LONG,
        entry_price=100.0,
        qty=10.0,
        leverage=5,
        margin=200.0,
        stop_loss_price=98.0,
        timestamp_ms=entry_ts_ms,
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

    # One closed macro bar with all five lines down closes LONG.
    asyncio.run(_run_step4_dry_run_pipeline(engine, "龙虾/USDT", df, 101.4))
    assert sm.status == PositionStatus.NONE
    assert sm.current_position is None

    # Same 1m candle cannot immediately reverse after the HTF exit.
    df_bear = _set_core_short_entry(_make_1m_df(offset_bars=5))
    df_bear.attrs["htf_trend_summary"] = {
        "5m": _htf_snapshot("BEARISH"),
        "15m": _htf_snapshot("BEARISH"),
    }
    monkeypatch.setattr(
        "core.strategies.kc_ma_oi_meme_strategy.KCMaOIStrategy.evaluate",
        lambda self, strategy_input=None, **kw: TradeIntent(
            intent_type=IntentType.OPEN_SHORT,
            symbol="龙虾/USDT",
            side=Side.SHORT,
            price=100.5,
            amount_usdt=100.0,
            suggested_sl_price=103.0,
            reason="HTF_REVERSAL_OPEN_SHORT",
        ),
    )
    monkeypatch.setattr("core.services.paper_entry_guard.paper_entry_precondition", lambda *_a, **_kw: (True, "OK"))
    monkeypatch.setattr("core.services.paper_entry_guard.paper_short_entry_problem", lambda *_a, **_kw: None)
    monkeypatch.setattr("core.services.ma5_entry_slope.quote_adjusted_entry_mas", lambda *_a, **_kw: (101.1, 101.2, 101.3))
    monkeypatch.setattr(
        "core.services.paper_dual_trend_policy.paper_entry_problem",
        lambda *_a, **_kw: None,
    )
    assert validate_htf_entry_trend(df_bear, "SHORT")[0] is True

    asyncio.run(_run_step4_dry_run_pipeline(engine, "龙虾/USDT", df_bear, 100.5))
    assert sm.status == PositionStatus.NONE
    assert sm.wave_trend_direction == "DOWNTREND"

    # The same close minute remains locked; a later minute may use the closed
    # core-three-line signal without requiring a new five-line HTF cycle.
    from core.services.trade_execution_guard import get_symbol_exec_guard
    import time

    guard = get_symbol_exec_guard(engine, "龙虾/USDT")
    guard.last_close_ts = time.time() - 61.0
    sm.last_closed_timestamp_ms = (time.time() - 180.0) * 1000.0
    asyncio.run(_run_step4_dry_run_pipeline(engine, "龙虾/USDT", df_bear, 100.5))
    assert sm.wave_trend_direction == "DOWNTREND"
    assert sm.status == PositionStatus.OPEN
    assert sm.current_position is not None
    assert sm.current_position.side == Side.SHORT
    assert sm.current_position.extra["entry_reason"].startswith(
        "CORE_THREE_LINE_SHORT_CONFIRMED"
    )


def test_mtf_pipeline_closes_managed_position_on_five_line_reversal(monkeypatch):
    symbol = "龙虾/USDT"
    df_1m = _make_1m_df()
    df_1m.attrs["htf_trend_summary"] = {
        "5m": _htf_snapshot("TURN_DOWN"),
        "15m": _htf_snapshot("TURN_DOWN"),
    }
    position = {
        "side": "LONG",
        "entry_price": 100.0,
        "amount": 1.0,
        "open_timestamp": 1_700_000_000_000,
        "entry_method_authority": mtf.MTF_KC_STATE_MACHINE,
    }
    account = SimpleNamespace(
        positions={symbol: position},
        position_meta={symbol: {"mtf_kc_state_machine": True}},
        entry_filter_last={},
        last_closed_at={},
        save_state=lambda **_kw: None,
    )
    closed_calls = []

    async def fake_close(acc, sym, price, reason, meta=None):
        closed_calls.append((sym, price, reason))
        acc.positions.pop(sym, None)
        return True

    monkeypatch.setattr(
        "core.services.exits.abnormal_candle_exit.live_adverse_waterfall_evidence",
        lambda *_args: None,
    )
    monkeypatch.setattr(ExecutionManager, "close_position", staticmethod(fake_close))

    result = asyncio.run(
        ExecutionManager._process_mtf_kc_state_machine(
            symbol=symbol,
            account=account,
            engine_or_account=account,
            frame_1m=df_1m,
            frame_5m=None,
            frame_15m=None,
            quote=101.4,
            position=position,
        )
    )
    assert result["status"] == "EXIT_EXECUTED"
    assert result["reason"] == "MTF_KC_STATE_MACHINE_DOWNTREND_REVERSAL_EXIT"
    assert len(closed_calls) == 1


def test_step4_same_entry_bar_blocks_htf_exit_and_initial_stop(monkeypatch, tmp_path):
    monkeypatch.setattr("core.gateway.order_gateway.is_live_trading_allowed", lambda: False)
    monkeypatch.setattr("core.services.exits.hard_stop_service.POSITION_HARD_STOPS_ENABLED", False)

    df = _make_1m_df()
    entry_bar_ms = int(df.iloc[-1]["timestamp"])
    df.at[df.index[-1], "open"] = 99.5
    df.at[df.index[-1], "close"] = 99.5
    df.at[df.index[-1], "low"] = 99.4
    df.at[df.index[-1], "high"] = 99.6
    df.attrs["htf_trend_summary"] = {
        "5m": _htf_snapshot("TURN_DOWN"),
        "15m": _htf_snapshot("TURN_DOWN"),
    }

    sm = PositionStateMachine(symbol="龙虾/USDT", cooldown_bars_config=0)
    sm.on_entry(
        side=Side.LONG,
        entry_price=100.0,
        qty=1.0,
        leverage=5.0,
        margin=20.0,
        stop_loss_price=99.8,
        timestamp_ms=entry_bar_ms + 10_000,
        extra={"entry_candle_open_time_ms": entry_bar_ms, "position_id": "same-bar-position"},
    )
    account = object.__new__(PaperAccount)
    account.balance = 100.0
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

    # Quote is below the initial stop and HTF has reversed, but the live candle
    # is still the entry candle and its own move is not a black-swan event.
    asyncio.run(_run_step4_dry_run_pipeline(engine, "龙虾/USDT", df, 99.5))
    assert sm.status == PositionStatus.OPEN
    assert sm.current_position is not None
    assert sm.current_position.extra["position_id"] == "same-bar-position"

    df.at[df.index[-1], "timestamp"] = entry_bar_ms + 60_000
    df.attrs["htf_trend_summary"] = {
        "5m": _htf_snapshot("BULLISH"),
        "15m": _htf_snapshot("BULLISH"),
    }
    monkeypatch.setattr(
        "core.strategies.kc_ma_oi_meme_strategy.KCMaOIStrategy.evaluate",
        lambda self, strategy_input=None, **kw: TradeIntent(
            intent_type=IntentType.CLOSE_ALL,
            symbol="龙虾/USDT",
            side=Side.LONG,
            price=99.5,
            reason="STOP_LOSS_INITIAL_PRICE",
        ),
    )
    asyncio.run(_run_step4_dry_run_pipeline(engine, "龙蝦/USDT", df, 99.5))
    assert sm.status == PositionStatus.OPEN
    assert sm.current_position is not None


def test_wave_trade_count_resets_only_when_htf_direction_changes():
    df = _make_1m_df()
    df.attrs["htf_trend_summary"] = {
        "5m": _htf_snapshot("BULLISH"),
        "15m": _htf_snapshot("BULLISH"),
    }
    sm = PositionStateMachine(symbol="龙虾/USDT", cooldown_bars_config=0)
    sm.wave_trade_count = 2
    sm.wave_trend_direction = "UPTREND"

    # 1m values can fluctuate while the completed HTF direction remains up.
    df.loc[df.index[-2], ["ma5", "ma15", "kc_middle"]] = [100.0, 100.2, 99.9]
    assert update_wave_direction(sm, "UPTREND") is False
    assert sm.wave_trade_count == 2

    assert update_wave_direction(sm, "DOWNTREND") is True
    assert sm.wave_trade_count == 0
    assert sm.wave_trend_direction == "DOWNTREND"


def test_four_state_htf_discipline_classifier_and_state_a_hold():
    df = _make_1m_df()

    # State A: holding LONG while HTF is UPTREND -> strictly hold, ignore LTF pullback/staged lock
    df.attrs["htf_trend_summary"] = {
        "5m": _htf_snapshot("BULLISH_CONTINUED"),
        "15m": _htf_snapshot("BULLISH_CONTINUED"),
    }
    state_a = classify_htf_discipline_state(df, position_side="LONG")
    assert state_a["state"] == "STATE_A"
    assert state_a["action"] == "續抱"
    assert paper_exit_reason({"side": "LONG", "entry_price": 100.0, "leverage": 5}, df, 104.0) is None
    should_exit, reason, meta = ExitGate.evaluate(
        pos={"side": "LONG", "entry_price": 100.0, "symbol": "龙虾/USDT"},
        market_data={"raw_df": df, "current_price": 104.0, "symbol": "龙虾/USDT"},
    )
    assert should_exit is False
    assert meta.get("htf_state") == "STATE_A_HOLD"

    # State B: holding LONG while HTF is FLAT -> close to cash
    df.attrs["htf_trend_summary"] = {
        "5m": _htf_snapshot("FLAT"),
        "15m": _htf_snapshot("FLAT"),
    }
    state_b = classify_htf_discipline_state(df, position_side="LONG")
    assert state_b["state"] == "STATE_B"
    assert state_b["action"] == "先平倉轉為空手觀望"

    # State C: holding LONG while HTF reverses to DOWNTREND -> close and reverse
    df.attrs["htf_trend_summary"] = {
        "5m": _htf_snapshot("BEARISH"),
        "15m": _htf_snapshot("BEARISH"),
    }
    state_c = classify_htf_discipline_state(df, position_side="LONG")
    assert state_c["state"] == "STATE_C"
    assert state_c["action"] == "平倉反手"

    # State D: flat + fresh cycle -> new entry; flat + deep continued trend -> stay flat
    state_d_open = classify_htf_discipline_state(df, position_side=None)
    assert state_d_open["state"] == "STATE_D"
    assert state_d_open["action"] == "新開倉"
    assert state_d_open["target_side"] == "SHORT"

    df.attrs["htf_trend_summary"] = {
        "5m": _htf_snapshot("BULLISH_CONTINUED"),
        "15m": _htf_snapshot("BULLISH_CONTINUED"),
    }
    state_d_wait = classify_htf_discipline_state(df, position_side=None)
    assert state_d_wait["state"] == "STATE_D"
    assert state_d_wait["action"] == "空手觀望"
