import asyncio
import time
from types import SimpleNamespace

import pandas as pd
import pytest

from core.services.entry_contract import entry_candle_color_problem


def _live_frame(opening, close, *, is_closed=False):
    now_ms = time.time() * 1000
    timestamp = int(now_ms // 60_000) * 60_000
    frame = pd.DataFrame([{
        "timestamp": timestamp,
        "is_closed": is_closed,
        "open": opening,
        "high": max(opening, close),
        "low": min(opening, close),
        "close": close,
    }])
    frame.attrs.update({
        "entry_finality_verified": True,
        "timeframe_ms": 60_000,
        "snapshot_ms": now_ms,
    })
    return frame


@pytest.mark.parametrize(
    ("side", "opening", "quote", "expected"),
    [
        ("LONG", 100.0, 99.0, "BLOCKED_LONG_ON_BEARISH_CANDLE"),
        ("SHORT", 100.0, 101.0, "BLOCKED_SHORT_ON_BULLISH_CANDLE"),
        ("LONG", 100.0, 101.0, None),
        ("SHORT", 100.0, 99.0, None),
    ],
)
def test_live_quote_candle_color_is_directional(side, opening, quote, expected):
    frame = _live_frame(opening, quote)

    assert entry_candle_color_problem(frame, quote, side) == expected


def test_candle_color_gate_rejects_closed_or_stale_live_data():
    closed_frame = _live_frame(100.0, 101.0, is_closed=True)
    assert entry_candle_color_problem(
        closed_frame, 101.0, "LONG",
    ) == "BLOCKED_ACTIVE_LIVE_CANDLE_UNAVAILABLE"

    stale_frame = _live_frame(100.0, 101.0)
    stale_frame.attrs["snapshot_ms"] -= 181_000
    assert entry_candle_color_problem(
        stale_frame, 101.0, "LONG",
    ) == "BLOCKED_ACTIVE_LIVE_CANDLE_UNAVAILABLE"


@pytest.mark.parametrize(
    ("side", "opening", "live_close", "quote", "expected"),
    [
        ("SHORT", 100.0, 101.0, 99.0, "BLOCKED_SHORT_ON_BULLISH_CANDLE"),
        ("LONG", 100.0, 99.0, 101.0, "BLOCKED_LONG_ON_BEARISH_CANDLE"),
    ],
)
def test_quote_cannot_override_opposite_color_in_live_ohlc(
    side, opening, live_close, quote, expected,
):
    frame = _live_frame(opening, live_close)

    assert entry_candle_color_problem(frame, quote, side) == expected


def test_final_mtf_revalidation_does_not_skip_live_candle_color():
    from core.services.entry_methods import revalidate_entry_method

    allowed, reason = revalidate_entry_method(
        _live_frame(100.0, 99.0),
        symbol="TEST/USDT",
        side="LONG",
        quote=99.0,
        context={"entry_method_authority": "MTF_KC_STATE_MACHINE"},
        final_submission=True,
    )

    assert allowed is False
    assert reason == "BLOCKED_LONG_ON_BEARISH_CANDLE"


def test_execution_manager_rejects_red_live_candle_before_pivot_authority(monkeypatch):
    from core.services.execution_manager import ExecutionManager

    symbol = "LIVE-COLOR-TEST/USDT"
    monkeypatch.setattr(ExecutionManager, "_last_open_error", {})
    account = SimpleNamespace(
        positions={},
        position_meta={},
        _channel_exit_frames={symbol: _live_frame(100.0, 99.0)},
    )

    opened = asyncio.run(ExecutionManager.open_position(
        account, symbol, "LONG", 99.0, "OPEN_LONG",
        meta={"entry_method_authority": "MTF_KC_STATE_MACHINE"},
    ))

    assert opened is False
    assert ExecutionManager._last_open_error[symbol] == (
        "BLOCKED_LONG_ON_BEARISH_CANDLE"
    )


def test_candle_color_gate_tolerates_minor_exchange_clock_skew():
    frame = _live_frame(100.0, 101.0)
    frame.attrs["snapshot_ms"] = time.time() * 1000 + 250.0
    assert entry_candle_color_problem(frame, 101.0, "LONG") is None


def test_long_doji_is_blocked_even_with_bullish_mtf_location(monkeypatch):
    import core.config
    monkeypatch.setattr(core.config, "PORT", 8006)
    now_ms = time.time() * 1000
    live_ts = int(now_ms // 60_000) * 60_000
    frame = pd.DataFrame([
        {
            "timestamp": live_ts - 60_000, "is_closed": True,
            "open": 104.0, "high": 104.2, "low": 103.8, "close": 104.0,
            "atr": 1.0, "ma5": 103.0, "kc_middle": 102.5,
        },
        {
            "timestamp": live_ts, "is_closed": False,
            "open": 104.0, "high": 104.1, "low": 103.9, "close": 104.0,
            "atr": 1.0, "ma5": 103.0, "kc_middle": 102.5,
        },
    ])
    frame.attrs.update({
        "entry_finality_verified": True,
        "timeframe_ms": 60_000,
        "snapshot_ms": now_ms,
        "htf_trend_summary": {
            "5m": {"prev_mid": 100.0, "mid": 101.0},
            "15m": {"prev_mid": 99.0, "mid": 100.0},
        },
    })
    assert entry_candle_color_problem(frame, 104.0, "LONG", symbol="龙虾/USDT") == (
        "BLOCKED_LONG_ON_DOJI_CANDLE"
    )

    frame.attrs["htf_trend_summary"]["15m"]["mid"] = 99.0
    assert entry_candle_color_problem(
        frame, 104.0, "LONG", symbol="龙虾/USDT",
    ) == "BLOCKED_LONG_ON_DOJI_CANDLE"


def test_bullish_mtf_doji_bypass_does_not_allow_bearish_live_candle():
    now_ms = time.time() * 1000
    live_ts = int(now_ms // 60_000) * 60_000
    frame = pd.DataFrame([
        {
            "timestamp": live_ts - 60_000, "is_closed": True,
            "open": 103.0, "high": 104.0, "low": 102.0, "close": 103.5,
            "ma5": 103.0, "kc_middle": 102.5,
        },
        {
            "timestamp": live_ts, "is_closed": False,
            "open": 105.0, "high": 105.0, "low": 104.0, "close": 104.0,
            "ma5": 103.0, "kc_middle": 102.5,
        },
    ])
    frame.attrs.update({
        "entry_finality_verified": True,
        "timeframe_ms": 60_000,
        "snapshot_ms": now_ms,
        "htf_trend_summary": {
            "5m": {"prev_mid": 100.0, "mid": 101.0},
            "15m": {"prev_mid": 99.0, "mid": 100.0},
        },
    })
    assert entry_candle_color_problem(
        frame, 104.0, "LONG",
    ) == "BLOCKED_LONG_ON_BEARISH_CANDLE"


def test_verify_runner_1m_entry_finality_marks_valid_snapshot_and_rejects_invalid():
    from core.services.market_data_service import frame_from_ohlcv_snapshot
    from core.services.symbol_runner import _verify_runner_1m_entry_finality
    from core.services.technical_indicators import compute_technical_indicators

    now_ms = time.time() * 1000.0
    current_bar_ms = int(now_ms // 60_000) * 60_000
    rows = [
        [current_bar_ms - (24 - i) * 60_000, 100.0, 101.0, 99.0, 100.5, 1000.0]
        for i in range(25)
    ]
    frame = frame_from_ohlcv_snapshot(rows, "1m", keep_live=True, snapshot_ms=now_ms)
    frame = compute_technical_indicators(
        frame.copy(),
        atr_period=14,
        atr_multiplier=3.0,
        adx_period=14,
        keltner_atr_multiplier=1.5,
    )
    assert "entry_finality_verified" not in frame.attrs
    assert _verify_runner_1m_entry_finality(frame) is True
    assert frame.attrs["entry_finality_verified"] is True
    frame.loc[frame.index[-1], "high"] = 100.6
    frame.loc[frame.index[-1], "low"] = 100.0
    assert entry_candle_color_problem(frame, 100.5, "LONG") is None

    # Explicit False must never be overwritten.
    explicit_false = frame.copy()
    explicit_false.attrs = dict(frame.attrs)
    explicit_false.attrs["entry_finality_verified"] = False
    assert _verify_runner_1m_entry_finality(explicit_false) is False
    assert explicit_false.attrs["entry_finality_verified"] is False

    # Missing live bar (all closed) must fail closed.
    closed_only = frame_from_ohlcv_snapshot(
        rows[:-1], "1m", keep_live=True, snapshot_ms=now_ms,
    )
    assert _verify_runner_1m_entry_finality(closed_only) is False
    assert closed_only.attrs["entry_finality_verified"] is False


def test_process_single_symbol_runner_verifies_1m_snapshot_and_opens(monkeypatch, tmp_path):
    from core.models.paper_account_tracker import PaperAccountTracker
    from core.models.trading_types import PositionStateMachine, PositionStatus, Side
    from core.paper_account import PaperAccount
    from core.services.market_data_service import frame_from_ohlcv_snapshot
    from core.services.symbol_runner import process_single_symbol_runner
    from core.services.technical_indicators import compute_technical_indicators
    from core.strategy import SuperTrendKeltnerStrategy

    monkeypatch.setattr("core.gateway.order_gateway.is_live_trading_allowed", lambda: False)
    monkeypatch.setattr("core.config.ENTRY_SUBMISSION_ENABLED", True)
    monkeypatch.setattr("core.config.PAPER_TRADING", True)
    monkeypatch.setattr(
        "core.services.execution_manager.ExecutionManager.process_symbol_pipeline",
        lambda **_kw: asyncio.sleep(0),
    )

    now_ms = time.time() * 1000.0
    bar_1m = int(now_ms // 60_000) * 60_000
    rows_1m = []
    for i in range(40):
        c = 100.0 + 0.05 * i
        o = c - 0.02
        rows_1m.append([bar_1m - (39 - i) * 60_000, o, c + 0.20, o - 0.20, c, 1000.0])
    # Make the last fully closed bar pass the active 8006 BodyATR/BodyRatio gates.
    closed_index = -2
    closed_close = rows_1m[closed_index][4]
    rows_1m[closed_index][1] = closed_close - 0.25
    rows_1m[closed_index][2] = closed_close + 0.15
    rows_1m[closed_index][3] = closed_close - 0.40
    # Live forming candle is green and within 1 ATR of closed MA5
    live_open = rows_1m[-1][1]
    quote = live_open + 0.05
    rows_1m[-1][4] = quote
    rows_1m[-1][2] = max(rows_1m[-1][2], quote)

    bar_5m = int(now_ms // 300_000) * 300_000 - 300_000
    rows_5m = [
        [bar_5m - (29 - i) * 300_000, 100.4 + 0.06 * i, 100.7 + 0.06 * i, 100.3 + 0.06 * i, 100.6 + 0.06 * i, 5000.0]
        for i in range(30)
    ]
    bar_15m = int(now_ms // 900_000) * 900_000 - 900_000
    rows_15m = [
        [bar_15m - (29 - i) * 900_000, 90.0 + 0.4 * i, 96.0 + 0.4 * i, 85.0 + 0.4 * i, 90.4 + 0.4 * i, 10000.0]
        for i in range(30)
    ]

    async def fake_fetch_klines(symbol, timeframe="1m", limit=150, keep_live=True):
        if timeframe == "1m":
            return frame_from_ohlcv_snapshot(rows_1m, "1m", keep_live=keep_live, snapshot_ms=now_ms)
        if timeframe == "5m":
            return frame_from_ohlcv_snapshot(rows_5m, "5m", keep_live=False, snapshot_ms=now_ms)
        return frame_from_ohlcv_snapshot(rows_15m, "15m", keep_live=False, snapshot_ms=now_ms)

    sm = PositionStateMachine(symbol="龙虾/USDT", cooldown_bars_config=0)
    account = object.__new__(PaperAccount)
    account.balance = 1000.0
    account.available_balance = 1000.0
    account.realized_pnl = 0.0
    account.logs = []
    account.positions = {}
    account.position_meta = {}
    account.pending_limit_orders = {}
    account.trades = []
    account.last_closed_at = {}
    account.last_closed_side = {}
    account.channel_profit_reentries = {}
    account.daily_date = "2026-12-06"
    account.daily_start_balance = 1000.0
    account.daily_start_realized_pnl = 0.0
    account.daily_halt_logged = False
    account.pullback_outcome_stats = {}
    account.entry_filter_stats = {}
    account.entry_filter_last = {}
    account.breakout_qualification = {}
    account.pending_next_bar_wick = {}
    account.last_consumed_breakout_signal_id = {}
    account.failed_breakout_revalidation = {}
    account.d0_in_flight_state = {}
    account.d0_consumed_state = {}
    account.d0_failed_state = {}
    account.d0_quarantine_state = {}
    account.shadow_parameter_stats = {}
    account.shadow_parameter_last = {}
    account.accounting_version = 2
    account.takeover_shadow_events = []
    account.manual_review = False
    account.reconciliation_required = False
    account.manual_review_reason = ""
    account._step4_entry_in_progress = set()
    account._step4_close_in_progress = set()
    account._paper_cross_entry_locks = {}
    account._macro_trend_frame_5m = {}
    account._macro_trend_frame_15m = {}

    engine = SimpleNamespace(
        account=account,
        strategy=SuperTrendKeltnerStrategy(),
        fetch_klines=fake_fetch_klines,
        tickers={"龙虾/USDT": quote},
        _channel_entry_quote_times={"龙虾/USDT": time.time() + 0.25},
        persist_state=False,
        funding_rates={"龙虾/USDT": {"fundingRate": 0.0}},
        open_interest_changes={"龙虾/USDT": 0.0},
        execution_exchange=None,
        _step4_state_machines={"龙虾/USDT": sm},
        _paper_tracker=PaperAccountTracker(
            log_file_path=str(tmp_path / "paper_trades.jsonl"),
            auto_resume=False,
        ),
        wait_entry_authority=None,
    )
    monkeypatch.setattr(
        "core.services.symbol_runner.compute_indicators",
        compute_technical_indicators,
        raising=False,
    )

    asyncio.run(process_single_symbol_runner(engine, "龙虾/USDT", time.time(), 0, False))

    assert sm.status == PositionStatus.OPEN
    assert sm.current_position is not None
    assert sm.current_position.side == Side.LONG
