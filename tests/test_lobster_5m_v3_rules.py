from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace

import pandas as pd
import pytest

from core.models.trading_types import IntentType, PositionStateMachine, Side, TradeIntent


def _df(rows: list[dict], timeframe_ms: int) -> pd.DataFrame:
    frame = pd.DataFrame(rows)
    frame.attrs.update({"timeframe_ms": timeframe_ms, "is_closed_only": True, "trusted_closed": True})
    return frame


def _bar_1m(ts: int, op: float, hi: float, lo: float, cl: float, *, vol: float = 100.0, atr: float = 1.0, ma5: float = 100.0, ma15: float = 100.0) -> dict:
    return {
        "timestamp": ts,
        "open": op,
        "high": hi,
        "low": lo,
        "close": cl,
        "volume": vol,
        "atr": atr,
        "ma5": ma5,
        "ma15": ma15,
        "kc_middle": 100.0,
        "kc_upper": 103.0,
        "kc_lower": 97.0,
        "is_closed": True,
    }


def _align_entry_mas(frame: pd.DataFrame, side: str) -> None:
    count = len(frame)
    if side == "LONG":
        frame["ma5"] = [100.05 + index * 0.05 for index in range(count)]
        frame["ma15"] = 100.0
    else:
        frame["ma5"] = [99.95 - index * 0.05 for index in range(count)]
        frame["ma15"] = 100.0


def _bars_5m(ts_base: int, mids: list[float], *, close_offset: float = 0.2, atr: float = 1.0) -> pd.DataFrame:
    rows = []
    for idx, mid in enumerate(mids):
        close = mid + close_offset
        rows.append({
            "timestamp": ts_base + idx * 300_000,
            "open": mid,
            "high": mid + 2.0,
            "low": mid - 2.0,
            "close": close,
            "kc_middle": mid,
            "kc_upper": mid + 2.0,
            "kc_lower": mid - 2.0,
            "atr": atr,
            "is_closed": True,
        })
    return _df(rows, 300_000)


def _bars_15m_neutral(ts_base: int, mid: float = 100.0, atr: float = 1.0) -> pd.DataFrame:
    return _df([
        {
            "timestamp": ts_base - 900_000,
            "open": mid, "high": mid + 2.0, "low": mid - 2.0, "close": mid,
            "kc_middle": mid, "kc_upper": mid + 2.0, "kc_lower": mid - 2.0,
            "atr": atr, "is_closed": True,
        },
        {
            "timestamp": ts_base,
            "open": mid, "high": mid + 2.0, "low": mid - 2.0, "close": mid,
            "kc_middle": mid, "kc_upper": mid + 2.0, "kc_lower": mid - 2.0,
            "atr": atr, "is_closed": True,
        },
    ], 900_000)


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_relaxed_track2_midline_retest_allows_near_midline_pullback(side, monkeypatch):
    import core.config
    from core.services.lobster_5m_policy import evaluate_lobster_5m_dual_track_entry

    monkeypatch.setattr(core.config, "PORT", 8006)
    now_ms = int(time.time() * 1000)
    t0 = (now_ms // 60_000) * 60_000 - 120_000
    t5 = (t0 // 300_000) * 300_000

    if side == "LONG":
        # 5m mid = 100.0, 5m atr = 1.0 -> near tolerance is <= 100.15; low = 100.10 touches near zone without breaking mid
        mids_5m = [99.6, 99.8, 100.0]
        frame_1m = _df([
            _bar_1m(t0, 100.2, 100.8, 100.1, 100.6),
            _bar_1m(t0 + 60_000, 100.9, 101.0, 100.10, 100.45),  # red candle near mid closing above 100.0
        ], 60_000)
        quote = 100.46
    else:
        mids_5m = [100.4, 100.2, 100.0]
        frame_1m = _df([
            _bar_1m(t0, 99.8, 99.9, 99.2, 99.4),
            _bar_1m(t0 + 60_000, 99.0, 100.0, 98.9, 99.45),  # green candle near mid closing below 100.0
        ], 60_000)
        quote = 99.46

    _align_entry_mas(frame_1m, side)
    res_side, reason, det = evaluate_lobster_5m_dual_track_entry(
        frame_1m,
        _bars_5m(t5 - 600_000, mids_5m, close_offset=0.2 if side == "LONG" else -0.2),
        _bars_15m_neutral(t5),
        quote,
        quote_timestamp=now_ms,
    )
    assert res_side == side
    assert reason == f"LOBSTER_TRACK_MIDLINE_RETEST_{side}"
    assert det["entry_track"] == "MIDLINE_RETEST"


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_relaxed_track3_shrinking_pullback_ignores_prior_to_prev_side(side, monkeypatch):
    import core.config
    from core.services.lobster_5m_policy import evaluate_lobster_5m_dual_track_entry

    monkeypatch.setattr(core.config, "PORT", 8006)
    now_ms = int(time.time() * 1000)
    t0 = (now_ms // 60_000) * 60_000 - 180_000
    t5 = (t0 // 300_000) * 300_000

    if side == "LONG":
        mids_5m = [99.6, 99.8, 100.0]
        # Older bar ALREADY closed above mid (100.5 > 100.0) - relaxed rule must still pass!
        frame_1m = _df([
            _bar_1m(t0, 100.2, 100.6, 100.1, 100.5, vol=120.0),
            _bar_1m(t0 + 60_000, 100.5, 101.6, 100.4, 101.5, vol=200.0, atr=0.5),
            _bar_1m(t0 + 120_000, 101.5, 101.55, 101.2, 101.25, vol=80.0, atr=0.5),  # red body=0.25 < 1.0/3, lower vol
        ], 60_000)
        expected_track = "SHRINKING_PULLBACK"
        quote = 101.3
        atr_5m = 2.0
    else:
        mids_5m = [100.4, 100.2, 100.0]
        frame_1m = _df([
            _bar_1m(t0, 99.8, 99.9, 99.4, 99.5, vol=120.0),
            _bar_1m(t0 + 60_000, 99.5, 99.6, 98.4, 98.5, vol=200.0, atr=0.5),
            _bar_1m(t0 + 120_000, 98.5, 98.8, 98.45, 98.75, vol=80.0, atr=0.5),  # green body=0.25 < 1.0/3, lower vol
        ], 60_000)
        expected_track = "SHRINKING_BOUNCE"
        quote = 98.7
        atr_5m = 2.0

    _align_entry_mas(frame_1m, side)
    res_side, reason, det = evaluate_lobster_5m_dual_track_entry(
        frame_1m,
        _bars_5m(
            t5 - 600_000, mids_5m,
            close_offset=0.2 if side == "LONG" else -0.2, atr=atr_5m,
        ),
        _bars_15m_neutral(t5),
        quote,
        quote_timestamp=now_ms,
    )
    assert res_side == side
    assert reason == f"LOBSTER_TRACK_{expected_track}_{side}"
    assert det["entry_track"] == expected_track


def test_ma5_below_ma15_blocks_long_even_above_5m_midline(monkeypatch):
    import core.config
    from core.services.lobster_5m_policy import evaluate_lobster_5m_dual_track_entry

    monkeypatch.setattr(core.config, "PORT", 8006)
    now_ms = int(time.time() * 1000)
    t0 = (now_ms // 60_000) * 60_000 - 120_000
    t5 = (t0 // 300_000) * 300_000
    frame_1m = _df([
        _bar_1m(t0, 100.2, 100.9, 100.1, 100.8, ma5=100.1, ma15=100.0),
        _bar_1m(t0 + 60_000, 101.0, 101.1, 100.05, 100.55, ma5=99.9, ma15=100.0),
    ], 60_000)
    frame_5m = _bars_5m(t5 - 600_000, [99.6, 99.8, 100.0])

    side, reason, _ = evaluate_lobster_5m_dual_track_entry(
        frame_1m, frame_5m, _bars_15m_neutral(t5), 100.54,
        quote_timestamp=now_ms,
    )

    assert side is None
    assert reason == "BLOCKED_LOBSTER_1M_MA_ALIGNMENT"


@pytest.mark.parametrize(
    "close,atr_5m,expected_band",
    [
        (101.5, 1.0, False),
        (102.1, 2.0, True),
    ],
)
def test_long_entry_is_blocked_when_5m_channel_is_overextended(
    close, atr_5m, expected_band, monkeypatch,
):
    import core.config
    from core.services.lobster_5m_policy import evaluate_lobster_5m_dual_track_entry

    monkeypatch.setattr(core.config, "PORT", 8006)
    now_ms = int(time.time() * 1000)
    t0 = (now_ms // 60_000) * 60_000 - 120_000
    t5 = (t0 // 300_000) * 300_000
    frame_1m = _df([
        _bar_1m(t0, 99.7, 99.9, 99.5, 99.8, ma5=100.05, ma15=100.0),
        _bar_1m(t0 + 60_000, 100.0, close + 0.2, 99.9, close, ma5=100.1, ma15=100.0),
    ], 60_000)
    frame_5m = _bars_5m(
        t5 - 600_000, [99.6, 99.8, 100.0], atr=atr_5m,
    )

    side, reason, details = evaluate_lobster_5m_dual_track_entry(
        frame_1m, frame_5m, _bars_15m_neutral(t5), close,
        quote_timestamp=now_ms,
    )

    assert side is None
    assert reason == "BLOCKED_LOBSTER_5M_ENTRY_OVEREXTENDED"
    assert details["beyond_entry_band"] is expected_band


@pytest.mark.parametrize("side,breaks,should_close", [
    ("LONG", [(100.1, 99.4), (99.4, 99.1)], True),
    ("LONG", [(99.6, 99.4), (99.4, 99.5)], True),   # 2nd bar small bounce but entire body still strictly < mid 100.0
    ("LONG", [(100.2, 99.6), (99.6, 100.1)], False),  # 2nd bar closed back above mid -> no break
    ("SHORT", [(99.9, 100.6), (100.6, 100.9)], True),
    ("SHORT", [(100.4, 100.6), (100.6, 100.5)], True),  # entire body strictly > mid 100.0
    ("SHORT", [(99.8, 100.4), (100.4, 99.9)], False),
])
def test_consecutive_2bar_1m_body_break_exit_symmetric(side, breaks, should_close, monkeypatch):
    import core.config
    from core.services.lobster_5m_policy import lobster_close_authority_problem
    from core.services.symbol_runner import _lobster_5m_position_policy_intent

    monkeypatch.setattr(core.config, "PORT", 8006)
    t5 = (1_800_000_000_000 // 300_000) * 300_000
    entry_ts = t5 + 60_000
    # 5m midline slope stays aligned with position (doesn't reverse yet!), testing the OR branch
    mids_5m = [99.0, 99.5, 100.0] if side == "LONG" else [101.0, 100.5, 100.0]
    frame_5m = _bars_5m(t5 - 600_000, mids_5m, close_offset=0.2 if side == "LONG" else -0.2)
    frame_1m = _df([
        _bar_1m(entry_ts, 100.0, 100.5, 99.5, 100.1 if side == "LONG" else 99.9),
        _bar_1m(entry_ts + 60_000, breaks[0][0], max(breaks[0]) + 0.1, min(breaks[0]) - 0.1, breaks[0][1]),
        _bar_1m(entry_ts + 120_000, breaks[1][0], max(breaks[1]) + 0.1, min(breaks[1]) - 0.1, breaks[1][1]),
    ], 60_000)
    frame_1m.attrs["df_5m"] = frame_5m

    pos = SimpleNamespace(
        is_active=True, side=Side(side), entry_price=100.0, qty=1.0,
        open_timestamp_ms=entry_ts, stop_loss_price=0.0, extra={"initial_sl": 0.0},
    )
    active, intent = _lobster_5m_position_policy_intent(
        SimpleNamespace(), "LOBSTER/USDT", pos, frame_1m, breaks[1][1],
        TradeIntent(IntentType.NONE, symbol="LOBSTER/USDT"), False,
    )
    assert active is True
    assert intent.is_close is should_close
    if should_close:
        assert intent.reason == "EXIT_BY_HTF_5M_MIDLINE_2BAR_BREAK"
        assert lobster_close_authority_problem(
            "LOBSTER/USDT", side, "EXIT_BY_HTF_5M_MIDLINE_2BAR_BREAK",
            frame_1m, frame_5m, position=pos,
        ) is None
    else:
        assert lobster_close_authority_problem(
            "LOBSTER/USDT", side, "EXIT_BY_HTF_5M_MIDLINE_2BAR_BREAK",
            frame_1m, frame_5m, position=pos,
        ) == "BLOCKED_LOBSTER_2BAR_MIDLINE_BREAK_UNCONFIRMED"


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_peak_profit_lock_requires_meaningful_profit_threshold(side, monkeypatch):
    import core.config
    from core.services.lobster_5m_policy import evaluate_lobster_independent_exit_risk

    monkeypatch.setattr(core.config, "PORT", 8006)
    t5 = (1_800_000_000_000 // 300_000) * 300_000
    frame_5m = _df([{
        "timestamp": t5, "open": 100.0, "high": 102.0, "low": 98.0, "close": 100.0,
        "kc_middle": 100.0, "kc_upper": 101.0, "kc_lower": 99.0, "atr": 1.0, "is_closed": True,
    }], 300_000)

    if side == "LONG":
        # Shooting star outside kc_upper + 0.5*ATR = 101.5 -> close=101.7
        frame_1m = _df([
            _bar_1m(t5, 101.3, 102.2, 101.2, 102.1),
            _bar_1m(t5 + 60_000, 102.1, 102.8, 101.6, 101.65),
        ], 60_000)
        # Entry at 101.5 => only 0.2 ATR profit (< 0.5 ATR threshold): MUST NOT trigger lock
        tiny_pos = {"side": "LONG", "entry_price": 101.5, "qty": 1.0, "leverage": 5.0, "extra": {"entry_atr": 2.0}}
        good_pos = {"side": "LONG", "entry_price": 100.0, "qty": 1.0, "leverage": 5.0, "extra": {"entry_atr": 2.0}}
    else:
        frame_1m = _df([
            _bar_1m(t5, 98.7, 98.8, 97.8, 97.9),
            _bar_1m(t5 + 60_000, 97.9, 98.4, 97.2, 98.35),
        ], 60_000)
        tiny_pos = {"side": "SHORT", "entry_price": 98.5, "qty": 1.0, "leverage": 5.0, "extra": {"entry_atr": 2.0}}
        good_pos = {"side": "SHORT", "entry_price": 100.0, "qty": 1.0, "leverage": 5.0, "extra": {"entry_atr": 2.0}}

    r_tiny, err_tiny, _ = evaluate_lobster_independent_exit_risk(tiny_pos, frame_1m, frame_5m, 100.0)
    assert err_tiny is None
    assert r_tiny is None

    r_good, err_good, _ = evaluate_lobster_independent_exit_risk(good_pos, frame_1m, frame_5m, 100.0)
    assert err_good is None
    assert r_good == "EXIT_BY_LOBSTER_PEAK_PROFIT_LOCK"


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_profit_lock_never_expires_after_10_bars_until_5m_midline_retest(side, monkeypatch):
    import core.config
    from core.services.post_exit_reentry_guard import evaluate_post_exit_5m_reentry_gate, post_exit_reentry_problem

    monkeypatch.setattr(core.config, "PORT", 8006)
    exit_ts = (1_800_000_000_000 // 300_000) * 300_000
    # Build 15 post-exit 1m bars that NEVER retested kc_middle (100.0)
    no_retest_rows = []
    for i in range(16):
        ts = exit_ts + i * 60_000
        if side == "LONG":
            no_retest_rows.append(_bar_1m(ts, 102.0, 102.5, 101.8, 102.2))
        else:
            no_retest_rows.append(_bar_1m(ts, 98.0, 98.2, 97.5, 97.8))
    frame_no_retest = _df(no_retest_rows, 60_000)
    frame_5m = _bars_5m(exit_ts - 300_000, [100.0, 100.0], close_offset=0.5 if side == "LONG" else -0.5)
    frame_no_retest.attrs["df_5m"] = frame_5m

    trade = {"symbol": "LOBSTER/USDT", "side": side, "action": "CLOSE_ALL", "reason": "EXIT_BY_LOBSTER_PEAK_PROFIT_LOCK", "timestamp_ms": exit_ts}
    account = SimpleNamespace(positions={}, trades=[trade], last_closed_trades={"LOBSTER/USDT": trade})
    sm = SimpleNamespace(
        last_closed_side=Side(side), last_exit_candle_ts=exit_ts,
        last_closed_timestamp_ms=exit_ts, last_exit_5m_bar_ms=exit_ts,
        last_closed_reason="EXIT_BY_LOBSTER_PEAK_PROFIT_LOCK",
    )
    quote = 102.3 if side == "LONG" else 97.7

    assert post_exit_reentry_problem(
        account, "LOBSTER/USDT", side, frame_no_retest, quote,
    ) == "BLOCKED_LOBSTER_PROFIT_LOCK_REENTRY_REQUIRES_5M_RETEST"

    allowed, reason, _ = evaluate_post_exit_5m_reentry_gate(
        state_machine=sm, target_side=side, symbol="LOBSTER/USDT", quote=quote,
        frame_1m=frame_no_retest, frame_5m=frame_5m,
        current_1m_bar_ms=exit_ts + 16 * 60_000, signal_bar_ms=exit_ts + 15 * 60_000,
    )
    assert not allowed
    assert reason == "BLOCKED_LOBSTER_PROFIT_LOCK_REENTRY_REQUIRES_5M_RETEST"

    # Now bar +5 genuinely touched/retested mid_5m=100.0 and reclaimed right side!
    retest_rows = list(no_retest_rows)
    if side == "LONG":
        retest_rows[5] = _bar_1m(exit_ts + 5 * 60_000, 100.4, 100.6, 99.9, 100.5)
    else:
        retest_rows[5] = _bar_1m(exit_ts + 5 * 60_000, 99.6, 100.1, 99.4, 99.5)
    frame_retested = _df(retest_rows, 60_000)
    frame_retested.attrs["df_5m"] = frame_5m

    assert post_exit_reentry_problem(
        account, "LOBSTER/USDT", side, frame_retested, quote,
    ) is None
    allowed2, reason2, _ = evaluate_post_exit_5m_reentry_gate(
        state_machine=sm, target_side=side, symbol="LOBSTER/USDT", quote=quote,
        frame_1m=frame_retested, frame_5m=frame_5m,
        current_1m_bar_ms=exit_ts + 16 * 60_000, signal_bar_ms=exit_ts + 15 * 60_000,
    )
    assert allowed2 and reason2 == "PERMIT_POST_EXIT_SAME_SIDE_REENTRY"


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_post_sl_2bar_1m_cooldown_does_not_wait_for_5m_close(side, monkeypatch):
    import core.config
    from core.services.post_exit_reentry_guard import evaluate_post_exit_5m_reentry_gate, post_exit_reentry_problem

    monkeypatch.setattr(core.config, "PORT", 8006)
    exit_ts = (1_800_000_000_000 // 300_000) * 300_000
    mids_5m = [99.6, 99.8, 100.0] if side == "LONG" else [100.4, 100.2, 100.0]
    # Note latest closed 5m candle timestamp == exit_ts (same 5m window, no new 5m close yet!)
    frame_5m = _bars_5m(exit_ts - 600_000, mids_5m, close_offset=0.2 if side == "LONG" else -0.2)

    bar_rows_1 = [
        _bar_1m(exit_ts, 100.0, 100.5, 99.5, 100.2 if side == "LONG" else 99.8),
        _bar_1m(exit_ts + 60_000, 100.2, 100.6, 99.9, 100.4 if side == "LONG" else 99.6),
    ]
    frame_1bar = _df(bar_rows_1, 60_000)
    frame_1bar.attrs["df_5m"] = frame_5m

    trade = {"symbol": "LOBSTER/USDT", "side": side, "action": "CLOSE_ALL", "reason": "EXIT_BY_LOBSTER_ENTRY_CANDLE_HARD_STOP", "timestamp_ms": exit_ts}
    account = SimpleNamespace(positions={}, trades=[trade], last_closed_trades={"LOBSTER/USDT": trade})
    sm = SimpleNamespace(
        last_closed_side=Side(side), last_exit_candle_ts=exit_ts,
        last_closed_timestamp_ms=exit_ts, last_exit_5m_bar_ms=exit_ts,
        last_closed_reason="EXIT_BY_LOBSTER_ENTRY_CANDLE_HARD_STOP",
    )
    quote = 100.5 if side == "LONG" else 99.5

    # Only 1 closed 1m bar post-exit -> MUST stay blocked
    assert post_exit_reentry_problem(
        account, "LOBSTER/USDT", side, frame_1bar, quote,
    ) == "BLOCKED_LOBSTER_RISK_EXIT_REENTRY_COOLDOWN"
    allowed_1, reason_1, _ = evaluate_post_exit_5m_reentry_gate(
        state_machine=sm, target_side=side, symbol="LOBSTER/USDT", quote=quote,
        frame_1m=frame_1bar, frame_5m=frame_5m,
        current_1m_bar_ms=exit_ts + 120_000, signal_bar_ms=exit_ts + 60_000,
    )
    assert not allowed_1 and reason_1 == "BLOCKED_LOBSTER_RISK_EXIT_REENTRY_COOLDOWN"

    # 2nd closed 1m bar completes -> MUST unlock even though no new 5m bar has closed!
    bar_rows_2 = bar_rows_1 + [
        _bar_1m(exit_ts + 120_000, 100.3, 100.7, 100.1, 100.5 if side == "LONG" else 99.5),
    ]
    frame_2bars = _df(bar_rows_2, 60_000)
    frame_2bars.attrs["df_5m"] = frame_5m

    assert post_exit_reentry_problem(account, "LOBSTER/USDT", side, frame_2bars, quote) is None
    allowed_2, reason_2, _ = evaluate_post_exit_5m_reentry_gate(
        state_machine=sm, target_side=side, symbol="LOBSTER/USDT", quote=quote,
        frame_1m=frame_2bars, frame_5m=frame_5m,
        current_1m_bar_ms=exit_ts + 180_000, signal_bar_ms=exit_ts + 120_000,
    )
    assert allowed_2 and reason_2 == "PERMIT_POST_EXIT_SAME_SIDE_REENTRY"


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_engulf_midline_stop_requires_full_engulfing_not_half(side, monkeypatch):
    import core.config
    from core.services.lobster_5m_policy import evaluate_lobster_independent_exit_risk

    monkeypatch.setattr(core.config, "PORT", 8006)
    t5 = (1_800_000_000_000 // 300_000) * 300_000
    frame_5m = _bars_5m(t5, [100.0])
    pos = {
        "side": side, "entry_price": 100.5 if side == "LONG" else 99.5,
        "qty": 1.0, "leverage": 5.0,
        "extra": {
            "entry_atr": 5.0,
            "lobster_entry_candle_color": "GREEN" if side == "LONG" else "RED",
            "lobster_entry_candle_open": 100.0,
            "lobster_entry_candle_close": 101.0 if side == "LONG" else 99.0,  # stored_body = 1.0
        },
    }
    if side == "LONG":
        half_frame = _df([_bar_1m(t5, 100.2, 100.3, 99.5, 99.6)], 60_000)  # body=0.6 < 1.0
        full_frame = _df([_bar_1m(t5, 100.6, 100.7, 99.4, 99.5)], 60_000)  # body=1.1 >= 1.0 & < 100.0
        q_half, q_full = 99.6, 99.5
    else:
        half_frame = _df([_bar_1m(t5, 99.8, 100.5, 99.7, 100.4)], 60_000)  # body=0.6 < 1.0
        full_frame = _df([_bar_1m(t5, 99.4, 100.6, 99.3, 100.5)], 60_000)  # body=1.1 >= 1.0 & > 100.0
        q_half, q_full = 100.4, 100.5

    r_half, err_h, _ = evaluate_lobster_independent_exit_risk(pos, half_frame, frame_5m, q_half)
    assert err_h is None and r_half is None

    r_full, err_f, _ = evaluate_lobster_independent_exit_risk(pos, full_frame, frame_5m, q_full)
    assert err_f is None and r_full == "EXIT_BY_LOBSTER_ENTRY_ENGULF_MIDLINE_STOP"


@pytest.mark.parametrize("close_side", ["LONG", "SHORT"])
def test_same_round_trend_reversal_allows_immediate_flip_without_waiting(close_side, monkeypatch):
    import core.config
    from core.services.post_exit_reentry_guard import evaluate_post_exit_5m_reentry_gate, post_exit_reentry_problem

    monkeypatch.setattr(core.config, "PORT", 8006)
    now_ms = int(time.time() * 1000)
    t_cur = (now_ms // 60_000) * 60_000
    t_5m = (t_cur // 300_000) * 300_000
    target_side = "SHORT" if close_side == "LONG" else "LONG"

    if close_side == "LONG":
        mids_5m = [100.0, 100.0, 99.8]
        frame_5m = _bars_5m(t_5m - 600_000, mids_5m, close_offset=-0.4)
        frame_1m = _df([
            _bar_1m(t_cur - 120_000, 100.2, 100.3, 99.5, 99.6, ma5=102.0, ma15=100.0),
            _bar_1m(t_cur - 60_000, 100.1, 100.2, 99.2, 99.3, vol=150.0, atr=1.0, ma5=102.0, ma15=100.0),
        ], 60_000)
        quote = 99.2
    else:
        mids_5m = [100.0, 100.0, 100.2]
        frame_5m = _bars_5m(t_5m - 600_000, mids_5m, close_offset=0.4)
        frame_1m = _df([
            _bar_1m(t_cur - 120_000, 99.8, 100.5, 99.7, 100.4, ma5=98.0, ma15=100.0),
            _bar_1m(t_cur - 60_000, 99.9, 100.8, 99.8, 100.7, vol=150.0, atr=1.0, ma5=98.0, ma15=100.0),
        ], 60_000)
        quote = 100.8

    frame_1m.attrs["df_5m"] = frame_5m
    frame_1m.attrs["df_15m"] = _bars_15m_neutral(t_5m)
    frame_1m.attrs["lobster_dual_track_entry"] = {
        "valid": True,
        "side": target_side,
        "entry_track": "BREAKDOWN" if target_side == "SHORT" else "BREAKOUT",
        "candle_bar_id": t_cur - 60_000,
        "kc_middle": 99.8 if target_side == "SHORT" else 100.2,
        "kc_upper": 102.0,
        "kc_lower": 98.0,
    }

    trade = {
        "symbol": "LOBSTER/USDT",
        "side": close_side,
        "action": "CLOSE_ALL",
        "reason": "EXIT_BY_HTF_5M_MIDLINE_2BAR_BREAK",
        "timestamp_ms": t_cur - 60_000,
    }
    account = SimpleNamespace(positions={}, trades=[trade], last_closed_trades={"LOBSTER/USDT": trade})
    sm = SimpleNamespace(
        last_closed_side=Side(close_side),
        last_exit_candle_ts=t_cur - 60_000,
        last_closed_timestamp_ms=t_cur - 60_000,
        last_exit_5m_bar_ms=t_5m,
        last_closed_reason="EXIT_BY_HTF_5M_MIDLINE_2BAR_BREAK",
    )

    assert post_exit_reentry_problem(account, "LOBSTER/USDT", target_side, frame_1m, quote) is None
    allowed, reason, details = evaluate_post_exit_5m_reentry_gate(
        state_machine=sm,
        target_side=target_side,
        symbol="LOBSTER/USDT",
        quote=quote,
        frame_1m=frame_1m,
        frame_5m=frame_5m,
        frame_15m=frame_1m.attrs["df_15m"],
        current_1m_bar_ms=t_cur - 60_000,
        signal_bar_ms=t_cur - 60_000,
    )
    assert allowed and reason == "PERMIT_LOBSTER_5M_REVERSAL_FLIP"
    assert details["immediate_flip"] is True


def test_qwen_prompt_and_ai_advisor_4_fields_and_compound_reversal():
    from core.ai_advisor import LocalAIAdvisor, get_qwen_trading_engine_prompt

    prompt = get_qwen_trading_engine_prompt()
    for token in (
        "cycle_status",
        "candle_position",
        "risk_check",
        "action",
        "CLOSE_LONG_AND_OPEN_SHORT",
        "CLOSE_SHORT_AND_OPEN_LONG",
        "EXIT_BY_HTF_5M_MIDLINE_2BAR_BREAK",
    ):
        assert token in prompt

    advisor = LocalAIAdvisor(
        url="http://localhost:1234",
        enabled=True,
        request_fn=lambda _payload: {
            "choices": [{
                "message": {
                    "content": json.dumps({
                        "cycle_status": "5M中軌=DOWN；15M濾網=NEUTRAL",
                        "candle_position": "連兩根1M實體跌破5M中軌",
                        "risk_check": "持多轉空，無冷卻阻擋",
                        "action": "CLOSE_LONG_AND_OPEN_SHORT",
                        "summary": "趨勢反轉直接反手",
                    }),
                },
            }],
        },
    )
    frame = _df([_bar_1m(1_800_000_000_000, 100.5, 100.6, 99.4, 99.5)], 60_000)
    res = asyncio.run(advisor.evaluate_trading_decision(
        symbol="LOBSTER/USDT",
        timeframe="5m",
        macro_trend="DOWNTREND",
        position_status="LONG",
        entry_price=100.2,
        current_price=99.5,
        holding_hours=0.1,
        highest_profit_margin=0.0,
        current_ma3=99.6,
        current_ma15=100.1,
        ma3_slope=-0.1,
        frame_1m=frame,
    ))
    assert res["action"] == "CLOSE_LONG_AND_OPEN_SHORT"
    assert res["cycle_status"] == "5M中軌=DOWN；15M濾網=NEUTRAL"
    assert res["candle_position"] == "連兩根1M實體跌破5M中軌"
    assert res["risk_check"] == "持多轉空，無冷卻阻擋"
    assert res["reason"] == "趨勢反轉直接反手"
