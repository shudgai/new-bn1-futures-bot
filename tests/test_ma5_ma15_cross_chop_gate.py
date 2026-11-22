import logging

import pandas as pd
import pytest

from core.gates.pipeline import EntryGatePipeline, ma5_ma15_cross_chop_problem
from core.services.entry_contract import evaluate_entry_contract
from core.services.entry_firewall import EntryFirewall
from core.services.strategies.unified_entry_strategy import UnifiedEntryStrategy


CROSS_BLOCK = "BLOCKED_MA5_MA15_CROSS_CHOP"
GAP_BLOCK = "BLOCKED_MA5_MA15_GAP_TOO_NARROW"


def frame_with_spreads(spreads, *, atr=0.1, live=False, pad_to_lookback=True):
    rows = []
    closed_spreads = spreads[:-1] if live else spreads
    if pad_to_lookback and len(closed_spreads) < 12:
        closed_spreads = [closed_spreads[0]] * (12 - len(closed_spreads)) + list(closed_spreads)
    for index, spread in enumerate(closed_spreads):
        middle = 100.0 + index * 0.02
        rows.append({
            "timestamp": (index + 1) * 60_000,
            "is_closed": True,
            "open": 100.0,
            "high": 101.0,
            "low": 99.0,
            "close": 100.0,
            "atr": atr,
            "ma5": 100.0 + spread,
            "ma15": 100.0,
            "kc_upper": middle + 1.0 + index * 0.01,
            "kc_middle": middle,
            "kc_lower": middle - 1.0 - index * 0.01,
        })
    if live:
        rows.append({
            "timestamp": (len(rows) + 1) * 60_000,
            "is_closed": False,
            "open": 100.0,
            "high": 101.0,
            "low": 99.0,
            "close": 100.0,
            "atr": atr,
            "ma5": 100.0 + spreads[-1],
            "ma15": 100.0,
            "kc_upper": 102.0,
            "kc_middle": 102.0,
            "kc_lower": 100.0,
        })
    result = pd.DataFrame(rows)
    result.attrs["timeframe_ms"] = 60_000
    return result


def test_chop_guard_blocks_two_ma_crosses_in_the_12_bar_window():
    frame = frame_with_spreads([0.5, 0.5, 0.5, -0.5, 0.5, 0.13])

    assert ma5_ma15_cross_chop_problem(frame, 100.0) == CROSS_BLOCK


def test_chop_guard_allows_crosses_outside_the_12_bar_window():
    frame = frame_with_spreads([0.5, -0.5, 0.5] + [0.5] * 11)

    assert ma5_ma15_cross_chop_problem(frame, 100.0) is None


def test_chop_guard_does_not_count_an_unclosed_live_cross():
    frame = frame_with_spreads(
        [0.5, 0.5, 0.5, 0.5, 0.5, 0.5, -0.5],
        atr=0.1,
        live=True,
    )

    assert ma5_ma15_cross_chop_problem(frame, 98.0) is None


def test_chop_guard_uses_latest_closed_ma_gap():
    frame = frame_with_spreads([0.5] * 10 + [0.11, 0.5], live=True)

    # 最新已收線乖離小於 0.15%，仍屬均線粘合盤整。
    assert ma5_ma15_cross_chop_problem(frame, 100.0) == GAP_BLOCK
    assert ma5_ma15_cross_chop_problem(frame, 100.2) == GAP_BLOCK


def test_breakout_does_not_override_the_shared_tight_gap_lock():
    frame = frame_with_spreads([0.0] * 7, atr=0.1, live=True)
    frame.loc[:, 'kc_upper'] = 100.25
    frame.loc[:, 'kc_lower'] = 99.75
    frame.loc[:, 'kc_middle'] = 100.0
    assert ma5_ma15_cross_chop_problem(
        frame, 100.26, symbol='CAP/USDT', side='LONG',
    ) == GAP_BLOCK
    assert ma5_ma15_cross_chop_problem(
        frame, 100.26, symbol='BTC/USDT', side='LONG',
    ) == GAP_BLOCK


def test_chop_guard_fails_closed_without_twelve_closed_one_minute_bars():
    frame = frame_with_spreads([0.5] * 5, pad_to_lookback=False)

    assert ma5_ma15_cross_chop_problem(frame, 100.0) == "BLOCKED_INVALID_CONSOLIDATION_HISTORY"


@pytest.mark.parametrize(
    ("spread", "expected"),
    [
        (0.119, GAP_BLOCK),
        (0.12, GAP_BLOCK),
        (0.121, GAP_BLOCK),
    ],
)
def test_chop_guard_applies_point_twelve_percent_live_gap_threshold(
    spread, expected,
):
    frame = frame_with_spreads([spread] * 6)

    assert ma5_ma15_cross_chop_problem(frame, 100.0) == expected


@pytest.mark.parametrize(
    ("spread", "expected"),
    [
        (0.149, CROSS_BLOCK),
        (0.15, None),
        (0.151, None),
    ],
)
def test_ma_cross_veto_is_independent_of_gap_recovery(spread, expected):
    frame = frame_with_spreads([0.5] * 9 + [-0.5, 0.5, spread])

    assert ma5_ma15_cross_chop_problem(frame, 100.0) == expected


@pytest.mark.parametrize("spread", [0.15, 0.151, 0.20])
def test_ma_spread_at_or_above_point_fifteen_percent_unlocks_old_crosses(spread):
    frame = frame_with_spreads([0.5] * 9 + [-0.5, 0.5, spread])

    assert ma5_ma15_cross_chop_problem(frame, 100.0) is None


@pytest.mark.parametrize(
    ("side", "previous", "current", "expected"),
    [
        ("LONG", (100.0, 100.0), (100.4, 100.2), None),
        ("LONG", (100.0, 100.0), (100.4, 100.0), None),
        ("LONG", (100.0, 100.0), (100.4, 99.9), None),
        ("SHORT", (100.0, 100.0), (99.6, 99.8), None),
        ("SHORT", (100.0, 100.0), (99.6, 100.0), None),
        ("SHORT", (100.0, 100.0), (99.6, 100.1), None),
    ],
)
def test_consolidation_gate_does_not_infer_chop_from_ma_slope_alignment(
    side, previous, current, expected,
):
    frame = frame_with_spreads([0.5] * 6)
    frame.loc[frame.index[-2], ["ma5", "ma15"]] = previous
    frame.loc[frame.index[-1], ["ma5", "ma15"]] = current

    assert ma5_ma15_cross_chop_problem(
        frame, 100.0, side=side,
    ) == expected


def test_chop_guard_logs_metrics_and_decision(caplog):
    frame = frame_with_spreads([0.5] * 6)
    caplog.set_level(logging.INFO, logger="EntryChopCheck")

    assert ma5_ma15_cross_chop_problem(
        frame, 100.0, symbol="CAP/USDT", log_result=True,
    ) is None

    assert (
        "[ChopCheck] Cross12=0/2 -> Status: PASSED symbol=CAP/USDT"
    ) in caplog.text


def test_pipeline_rejects_chop_before_candidate_fast_lanes():
    frame = frame_with_spreads(
        [0.5, 0.5, 0.5, -0.5, 0.5, 0.13],
        atr=0.1,
    )
    diagnostics = {}

    decision = EntryGatePipeline().authorize(
        {
            "type": "AUTHORIZED_BY_MIDLINE_BREAK_LONG",
            "side": "LONG",
        },
        frame,
        100.0,
        symbol="CAP/USDT",
        requested_side="LONG",
        diagnostics=diagnostics,
    )

    assert decision is None
    assert ma5_ma15_cross_chop_problem(frame, 100.0) == CROSS_BLOCK


def test_entry_contract_rejects_chop_before_midline_and_flip_exceptions():
    frame = frame_with_spreads(
        [0.5, 0.5, 0.5, -0.5, 0.5, 0.13],
        atr=0.1,
    )
    diagnostics = {}

    decision = evaluate_entry_contract(
        frame,
        100.0,
        code="AUTHORIZED_BY_MIDLINE_BREAK_LONG",
        symbol="CAP/USDT",
        diagnostics=diagnostics,
    )

    assert decision is None
    assert diagnostics["reason"] == CROSS_BLOCK


def test_pipeline_consolidation_does_not_infer_chop_from_ma_slope():
    frame = frame_with_spreads([0.5] * 6)
    frame.loc[frame.index[-2], ["ma5", "ma15"]] = [100.0, 100.0]
    frame.loc[frame.index[-1], ["ma5", "ma15"]] = [100.4, 99.9]
    frame.attrs["entry_finality_verified"] = True

    assert EntryGatePipeline.chop_lockout_problem(
        frame, 100.0, symbol="CAP/USDT",
    ) is None


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_account_entry_firewall_rejects_chop_on_fresh_quote(side):
    frame = frame_with_spreads(
        [0.5, 0.5, 0.5, -0.5, 0.5, 0.13],
        atr=0.1,
    )
    frame.attrs["entry_finality_verified"] = True

    with pytest.raises(ValueError, match=CROSS_BLOCK):
        EntryFirewall.verify_can_open(
            frame, side, "TRIGGER_A_KC_BREAKOUT", symbol="CAP/USDT",
        )


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_unified_entry_strategy_does_not_bypass_chop_gate(side):
    frame = frame_with_spreads(
        [0.5, 0.5, 0.5, -0.5, 0.5, 0.13],
        atr=0.1,
    )

    passed, reason, decision = UnifiedEntryStrategy().evaluate_entry(
        frame, 100.0, side, symbol="CAP/USDT",
    )

    assert not passed
    assert decision["action"] == "WAIT"
    assert ma5_ma15_cross_chop_problem(frame, 100.0) == CROSS_BLOCK
