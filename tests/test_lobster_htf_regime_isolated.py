"""Lobster-only HTF transition and same-bar safety regressions.

These tests use synthetic, trusted closed candles and pure state helpers only.
They do not instantiate accounts, read account ledgers, or call exchange APIs.
"""
from types import SimpleNamespace
import time

import pandas as pd

from core.gates.htf_regime_gate import (
    classify_htf_three_state,
    evaluate_htf_regime_entry_gate,
)
from core.services.symbol_runner import (
    _clear_lobster_entry_progress,
    _lobster_same_bar_exit_lock,
)
from core.services.exits.authorized_position_exit import htf_cycle_exit_block_reason


def _frame(rows, timeframe_ms, *, ema20=True):
    values = []
    for stamp, close, middle, slope_anchor, kc_middle in rows:
        row = {
            "timestamp": stamp,
            "open": close,
            "high": close + 0.1,
            "low": close - 0.1,
            "close": close,
            "kc_middle": kc_middle,
            "kc_upper": kc_middle + 2.0,
            "kc_lower": kc_middle - 2.0,
            "ma5": kc_middle,
            "ma15": kc_middle,
            "atr": 1.0,
        }
        if ema20:
            row["ema20"] = middle
        values.append(row)
    frame = pd.DataFrame(values)
    frame.attrs.update(is_closed_only=True, timeframe_ms=timeframe_ms)
    return frame


def _snapshot(*, close15, ema15_prev, ema15, kc15_prev, kc15,
              close5, kc5_prev, kc5, ema20=True):
    frame15 = _frame(
        [
            (900_000, close15 - 0.1, ema15_prev, 0.0, kc15_prev),
            (1_800_000, close15, ema15, 0.0, kc15),
        ],
        900_000,
        ema20=ema20,
    )
    frame5 = _frame(
        [
            (300_000, close5 - 0.1, 0.0, 0.0, kc5_prev),
            (600_000, close5, 0.0, 0.0, kc5),
        ],
        300_000,
        ema20=False,
    )
    return frame15, frame5


def _state(snapshot, symbol="龙虾/USDT"):
    frame15, frame5 = snapshot
    return classify_htf_three_state(frame15, frame5, symbol=symbol)[0]


def test_lobster_regime_follows_native_5m_direction_without_transition_gate():
    short = _snapshot(
        close15=8.0, ema15_prev=11.0, ema15=10.0,
        kc15_prev=11.0, kc15=10.0,
        close5=9.0, kc5_prev=11.0, kc5=10.0,
    )
    neutral = _snapshot(
        close15=10.5, ema15_prev=11.0, ema15=10.0,
        kc15_prev=11.0, kc15=10.0,
        close5=9.0, kc5_prev=11.0, kc5=10.0,
    )
    long = _snapshot(
        close15=12.0, ema15_prev=10.0, ema15=10.5,
        kc15_prev=10.0, kc15=10.5,
        close5=11.0, kc5_prev=10.0, kc5=10.5,
    )
    assert [_state(short), _state(neutral), _state(long)] == [
        "BEARISH", "BEARISH", "BULLISH",
    ]


def test_lobster_15m_wick_does_not_override_native_5m_direction():
    frame15, frame5 = _snapshot(
        close15=9.5, ema15_prev=10.5, ema15=10.0,
        kc15_prev=10.5, kc15=10.0,
        close5=9.0, kc5_prev=10.5, kc5=10.0,
    )
    frame15.loc[frame15.index[-1], "high"] = 10.2
    assert classify_htf_three_state(
        frame15, frame5, symbol="龙虾/USDT",
    )[0] == "BEARISH"


def test_lobster_regime_ignores_15m_neutral_transition():
    long = _snapshot(
        close15=12.0, ema15_prev=10.0, ema15=11.0,
        kc15_prev=10.0, kc15=11.0,
        close5=12.0, kc5_prev=10.0, kc5=11.0,
    )
    neutral = _snapshot(
        close15=10.5, ema15_prev=11.0, ema15=11.0,
        kc15_prev=11.0, kc15=11.0,
        close5=12.0, kc5_prev=10.0, kc5=11.0,
    )
    short = _snapshot(
        close15=8.0, ema15_prev=11.0, ema15=10.5,
        kc15_prev=11.0, kc15=10.5,
        close5=9.0, kc5_prev=11.0, kc5=10.5,
    )
    assert [_state(long), _state(neutral), _state(short)] == [
        "BULLISH", "BULLISH", "BEARISH",
    ]


def test_same_one_minute_exit_bar_blocks_lobster_reversal_only():
    state = SimpleNamespace(last_exit_candle_ts=1_740_000_000_000)
    assert _lobster_same_bar_exit_lock("龙虾/USDT", state, 1_740_000_000_000)
    assert not _lobster_same_bar_exit_lock("龙虾/USDT", state, 1_740_000_060_000)
    assert not _lobster_same_bar_exit_lock("CAP/USDT", state, 1_740_000_000_000)


def test_missing_ema20_falls_back_to_closed_kc_direction():
    bullish = _snapshot(
        close15=12.0, ema15_prev=0.0, ema15=0.0,
        kc15_prev=10.0, kc15=11.0,
        close5=12.0, kc5_prev=10.0, kc5=11.0,
        ema20=False,
    )
    bearish = _snapshot(
        close15=8.0, ema15_prev=0.0, ema15=0.0,
        kc15_prev=11.0, kc15=10.0,
        close5=8.0, kc5_prev=11.0, kc5=10.0,
        ema20=False,
    )
    assert _state(bullish) == "BULLISH"
    assert _state(bearish) == "BEARISH"


def test_lobster_direction_ignores_ambiguous_15m_scalars():
    frame15, frame5 = _snapshot(
        close15=12.0, ema15_prev=10.0, ema15=10.5,
        kc15_prev=10.0, kc15=10.5,
        close5=11.0, kc5_prev=10.0, kc5=10.5,
    )
    frame15 = pd.concat(
        [frame15, frame15[["close"]].rename(columns={"close": "close"})],
        axis=1,
    )
    state, _, details = classify_htf_three_state(
        frame15, frame5, symbol="龙虾/USDT",
    )
    assert state == "BULLISH"
    assert details["direction"] == "UP"


def test_lobster_entry_gate_only_allows_native_5m_regime_side(monkeypatch):
    from core.indicators.dual_timeframe_provider import DualTimeframeProvider

    monkeypatch.setattr(
        DualTimeframeProvider,
        "get_15m_trend",
        classmethod(lambda cls, frame: {
            "15m_big_trend": "RANGE",
            "15m_kc_trend": "RANGE",
        }),
    )
    bullish = _snapshot(
        close15=12.0, ema15_prev=10.0, ema15=10.5,
        kc15_prev=10.0, kc15=10.5,
        close5=11.0, kc5_prev=10.0, kc5=10.5,
    )
    frame15, frame5 = bullish
    start5 = int(frame5.iloc[0]["timestamp"])
    frame5 = _frame(
        [
            (start5, 10.5, 0.0, 0.0, 10.5),
            (start5 + 300_000, 10.0, 0.0, 0.0, 10.0),
            (start5 + 600_000, 10.5, 0.0, 0.0, 10.5),
        ],
        300_000,
        ema20=False,
    )
    quote = 11.2
    quote_ts = time.time()
    bar_ts = int(quote_ts * 1000 // 60_000) * 60_000 - 60_000
    frame1 = pd.DataFrame([
        {"timestamp": bar_ts - 60_000, "open": 11.0, "high": 11.1,
         "low": 10.9, "close": 11.0, "ma5": 10.9,
         "kc_upper": 11.0, "kc_lower": 9.0, "atr": 0.2,
         "is_closed": True},
        {"timestamp": bar_ts, "open": 11.0, "high": 11.1,
         "low": 10.9, "close": 11.0, "ma5": 11.0,
         "kc_upper": 11.0, "kc_lower": 9.0, "atr": 0.2,
         "is_closed": True},
    ])
    frame1.attrs.update(timeframe_ms=60_000, snapshot_ms=quote_ts * 1000)
    allowed, _, _ = evaluate_htf_regime_entry_gate(
        "LONG", frame15, frame5, frame1, quote, "龙虾/USDT",
        current_price_timestamp=quote_ts,
    )
    blocked, reason, _ = evaluate_htf_regime_entry_gate(
        "SHORT", frame15, frame5, frame1, quote, "龙虾/USDT",
        current_price_timestamp=quote_ts,
    )
    assert allowed
    assert not blocked
    assert reason == "BLOCKED_LOBSTER_5M_KC_DIRECTION_MISMATCH"

    neutral = _snapshot(
        close15=10.5, ema15_prev=11.0, ema15=10.0,
        kc15_prev=11.0, kc15=10.0,
        close5=9.0, kc5_prev=10.0, kc5=10.0,
    )
    frame15, frame5 = neutral
    start5 = int(frame5.iloc[0]["timestamp"])
    neutral = (
        frame15,
        _frame(
            [
                (start5, 10.0, 0.0, 0.0, 10.0),
                (start5 + 300_000, 10.0, 0.0, 0.0, 10.0),
                (start5 + 600_000, 10.0, 0.0, 0.0, 10.0),
            ],
            300_000,
            ema20=False,
        ),
    )
    blocked, reason, _ = evaluate_htf_regime_entry_gate(
        "LONG", *neutral, symbol="龙虾/USDT",
    )
    assert not blocked
    assert reason == "BLOCKED_LOBSTER_5M_KC_STATE_FLAT"


def test_flat_native_5m_state_allows_lobster_close_evaluation():
    frame15, frame5 = _snapshot(
        close15=10.5, ema15_prev=11.0, ema15=10.0,
        kc15_prev=11.0, kc15=10.0,
        close5=9.0, kc5_prev=10.0, kc5=10.0,
    )
    frame1 = pd.DataFrame([{"timestamp": 60_000, "open": 1.0, "close": 1.0}])
    frame1.attrs.update(df_15m=frame15, df_5m=frame5, timeframe_ms=60_000)
    short_position = {"symbol": "龙虾/USDT", "side": "SHORT"}
    assert htf_cycle_exit_block_reason(short_position, frame1) is None


def test_entry_progress_cleanup_is_scoped_to_lobster():
    engine = SimpleNamespace(
        _step4_entry_in_progress={"龙虾/USDT", "CAP/USDT"},
        account=SimpleNamespace(
            _paper_entry_in_progress={"龙虾/USDT", "1000PEPE/USDT"},
        ),
    )
    _clear_lobster_entry_progress(engine, "龙虾/USDT")
    assert engine._step4_entry_in_progress == {"CAP/USDT"}
    assert engine.account._paper_entry_in_progress == {"1000PEPE/USDT"}


def test_other_symbols_keep_legacy_ema15_ema40_classifier():
    frame15 = pd.DataFrame([
        {"timestamp": 900_000, "close": 9.0, "ma15": 10.0, "ema40": 11.0,
         "kc_middle": 10.0, "kc_upper": 12.0, "kc_lower": 8.0, "atr": 1.0},
        {"timestamp": 1_800_000, "close": 9.5, "ma15": 9.9, "ema40": 10.9,
         "kc_middle": 9.9, "kc_upper": 11.9, "kc_lower": 7.9, "atr": 1.0},
    ])
    frame15.attrs.update(is_closed_only=True, timeframe_ms=900_000)
    assert classify_htf_three_state(frame15, symbol="CAP/USDT")[0] == "BEARISH"


def test_lobster_5m_kc_down_allows_short_even_when_15m_ema20_still_up():
    frame15, frame5 = _snapshot(
        close15=12.0, ema15_prev=10.0, ema15=11.0,
        kc15_prev=10.0, kc15=11.0,
        close5=9.5, kc5_prev=10.5, kc5=10.0,
    )
    state, reason, _ = classify_htf_three_state(frame15, frame5, symbol="龙虾/USDT")
    assert state == "BEARISH"
    assert reason == "LOBSTER_5M_KC_STATE_DOWN"
    state_alias, _, _ = classify_htf_three_state(frame15, frame5, symbol="LOBSTER/USDT")
    assert state_alias == "BEARISH"


def test_lobster_5m_kc_up_allows_long_even_when_15m_ema20_still_down():
    frame15, frame5 = _snapshot(
        close15=9.0, ema15_prev=11.0, ema15=10.0,
        kc15_prev=11.0, kc15=10.0,
        close5=10.5, kc5_prev=9.5, kc5=10.0,
    )
    state, reason, _ = classify_htf_three_state(frame15, frame5, symbol="龙虾/USDT")
    assert state == "BULLISH"
    assert reason == "LOBSTER_5M_KC_STATE_UP"
