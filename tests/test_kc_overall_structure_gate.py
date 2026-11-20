import asyncio

import pandas as pd
import pytest

from core.gates import kc_overall_structure_gate
from core.gates.kc_overall_structure_gate import (
    LONG_SLOPE_LOOKBACK,
    check_kc_overall_structure,
    kc_midline_slope_evidence,
)
from core.services.entry_contract import automatic_entry_kc_structure_problem


def _frame(direction="UP", *, live_row=False):
    rows = []
    for index in range(15):
        sign = -1 if direction == "DOWN" else 1
        upper = 110.0 + sign * index
        middle = 100.0 + sign * index * 0.6
        lower = 90.0 + sign * index * 0.4
        if direction == "BOX":
            upper, middle, lower = 110.0, 100.0, 90.0
        elif direction == "MISALIGNED":
            lower = 90.0 - index * 0.4
        rows.append({
            "timestamp": 60_000 * (index + 1),
            "kc_upper": upper,
            "kc_middle": middle,
            "kc_lower": lower,
            "atr": 1.0,
            "is_closed": True,
        })
    if live_row:
        rows.append({
            "timestamp": 60_000 * (len(rows) + 1),
            "kc_upper": 150.0,
            "kc_middle": 140.0,
            "kc_lower": 130.0,
            "atr": 1.0,
            "is_closed": False,
        })
    frame = pd.DataFrame(rows)
    frame.attrs["timeframe_ms"] = 60_000
    return frame


@pytest.mark.parametrize(
    ("direction", "expected"),
    [
        ("UP", "UP_ALIGNED"),
        ("DOWN", "DOWN_ALIGNED"),
        ("BOX", "CHOP_BOX"),
        ("MISALIGNED", "CHOP_BOX"),
    ],
)
def test_check_kc_overall_structure_classifies_direction_and_box(direction, expected):
    assert check_kc_overall_structure(_frame(direction)) == expected


def test_check_kc_overall_structure_ignores_live_candle():
    assert check_kc_overall_structure(_frame("DOWN", live_row=True)) == "DOWN_ALIGNED"


def test_midline_slope_evidence_uses_configured_long_lookback():
    assert LONG_SLOPE_LOOKBACK == 15
    evidence = kc_midline_slope_evidence(_frame("UP"))

    assert evidence == {"short_slope": pytest.approx(1.2), "long_slope": pytest.approx(8.4)}


@pytest.mark.parametrize(
    "frame",
    [
        pd.DataFrame(),
        pd.DataFrame([{"kc_upper": 1.0} for _ in range(8)]),
    ],
)
def test_check_kc_overall_structure_fails_closed_on_insufficient_data(frame):
    assert check_kc_overall_structure(frame) == "CHOP_BOX"


def test_automatic_entry_gate_logs_and_blocks_box_structure(monkeypatch, caplog):
    monkeypatch.setattr(
        kc_overall_structure_gate,
        "check_kc_overall_structure",
        lambda _frame: "CHOP_BOX",
    )

    problem = automatic_entry_kc_structure_problem(
        "SHORT", _frame(), {}, "AUTOMATIC_ENTRY",
    )

    assert problem == "BLOCKED_KC_OVERALL_STRUCTURE:CHOP_BOX"
    assert "[攔截開單] KC 整體處於水平箱體或三軌未同步，放棄進場" in caplog.text


def test_automatic_entry_gate_does_not_block_manual_orders(monkeypatch):
    monkeypatch.setattr(
        kc_overall_structure_gate,
        "check_kc_overall_structure",
        lambda _frame: "CHOP_BOX",
    )

    assert automatic_entry_kc_structure_problem(
        "LONG", _frame(), {"manual_entry": True}, "MANUAL",
    ) is None


def test_wait_entry_authority_does_not_inherit_kc_strategy_gate(monkeypatch):
    monkeypatch.setattr(
        kc_overall_structure_gate,
        "check_kc_overall_structure",
        lambda _frame: "CHOP_BOX",
    )

    assert automatic_entry_kc_structure_problem(
        "LONG", _frame(), {"entry_authority": "WAIT"}, "AUTOMATIC_ENTRY",
    ) is None


@pytest.mark.parametrize(("side", "direction"), [("LONG", "UP"), ("SHORT", "DOWN")])
def test_automatic_entry_gate_accepts_aligned_bands_and_both_slopes(side, direction):
    assert automatic_entry_kc_structure_problem(
        side, _frame(direction), {}, "AUTOMATIC_ENTRY",
    ) is None


@pytest.mark.parametrize(
    ("side", "structure", "slopes"),
    [
        ("SHORT", "DOWN_ALIGNED", {"short_slope": -1.0, "long_slope": 2.0}),
        ("LONG", "UP_ALIGNED", {"short_slope": 1.0, "long_slope": -2.0}),
    ],
)
def test_automatic_entry_requires_both_midline_slopes_to_match(
    monkeypatch, side, structure, slopes,
):
    monkeypatch.setattr(
        kc_overall_structure_gate,
        "check_kc_overall_structure",
        lambda _frame: structure,
    )
    monkeypatch.setattr(
        kc_overall_structure_gate,
        "kc_midline_slope_evidence",
        lambda _frame: slopes,
    )

    problem = automatic_entry_kc_structure_problem(
        side, _frame("DOWN" if side == "SHORT" else "UP"), {},
        "AUTOMATIC_ENTRY",
    )

    assert problem == "BLOCKED_KC_OVERALL_STRUCTURE:MIDLINE_SLOPE_MISMATCH"


def test_execution_manager_rejects_box_before_submitting_order():
    from core.services.execution_manager import ExecutionManager

    submitted = []

    class Account:
        positions = {}
        position_meta = {}

        async def open_position(self, **kwargs):
            submitted.append(kwargs)
            return True

    opened = asyncio.run(ExecutionManager.open_position(
        Account(),
        "LOBSTER/USDT",
        "LONG",
        100.0,
        "AUTOMATIC_ENTRY",
        meta={"raw_df": _frame("BOX")},
    ))

    assert not opened
    assert submitted == []
    assert ExecutionManager._last_open_error["LOBSTER/USDT"] == (
        "BLOCKED_KC_OVERALL_STRUCTURE:CHOP_BOX"
    )


def test_evaluate_entry_signal_allows_short_when_kc_upper_expands():
    from core.gates.kc_overall_structure_gate import evaluate_entry_signal
    import time
    now_ms = 1_732_000_500_000.0
    now_s = now_ms / 1000.0
    rows = []
    # 20 bars of downward trend
    for idx in range(20):
        t = now_ms - (19 - idx) * 60_000
        # middle is falling
        mid = 0.01450 - idx * 0.00001
        atr = 0.00002 + idx * 0.000001  # ATR is expanding!
        # upper = mid + 2*atr. With expanding ATR, upper is expanding upwards!
        upper = mid + 2.0 * atr
        lower = mid - 2.0 * atr
        close = mid - 0.000005
        open_ = close + 0.000003
        rows.append({
            "timestamp": t,
            "open": open_,
            "high": open_ + 0.000002,
            "low": close - 0.000002,
            "close": close,
            "kc_middle": mid,
            "kc_upper": upper,
            "kc_lower": lower,
            "atr": atr,
            "ma5": mid - 0.000004,
            "ma15": mid + 0.000002,
            "is_closed": True if idx < 19 else False,
        })
    df_1m = pd.DataFrame(rows)
    df_1m.attrs["timeframe_ms"] = 60_000
    df_1m.attrs["snapshot_ms"] = now_ms

    # HTF 15m frame
    htf_rows = []
    for hidx in range(10):
        ht = now_ms - (9 - hidx) * 900_000
        hmid = 0.01460 - hidx * 0.00002
        htf_rows.append({
            "timestamp": ht,
            "open": hmid + 0.00001,
            "high": hmid + 0.00002,
            "low": hmid - 0.00002,
            "close": hmid - 0.00001,
            "kc_middle": hmid,
            "kc_upper": hmid + 0.00004,
            "kc_lower": hmid - 0.00004,
            "atr": 0.00002,
            "is_closed": True if hidx < 9 else False,
        })
    df_15m = pd.DataFrame(htf_rows)
    df_15m.attrs["timeframe_ms"] = 900_000
    df_15m.attrs["snapshot_ms"] = now_ms

    curr_quote = rows[-1]["close"] - 0.000001
    res = evaluate_entry_signal(
        "SHORT",
        df_1m,
        df_15m,
        curr_quote,
        symbol="龙虾/USDT",
        now=now_s,
    )
    # Must NOT be blocked by BLOCKED_ENTRY_KC_BANDS_NOT_FALLING
    assert res.get("reason") != "BLOCKED_ENTRY_KC_BANDS_NOT_FALLING"
    assert res.get("allowed") is True

