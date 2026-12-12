from __future__ import annotations

import pandas as pd
import pytest


def _df(rows: list[dict], timeframe_ms: int) -> pd.DataFrame:
    frame = pd.DataFrame(rows)
    frame.attrs.update({"timeframe_ms": timeframe_ms, "is_closed_only": True, "trusted_closed": True})
    return frame


def _bar(ts: int, op: float, cl: float, mid: float, *, atr: float = 0.5, is_closed: bool = True) -> dict:
    return {
        "timestamp": ts,
        "open": op,
        "high": max(op, cl) + 0.1,
        "low": min(op, cl) - 0.1,
        "close": cl,
        "kc_middle": mid,
        "kc_upper": mid + 1.0,
        "kc_lower": mid - 1.0,
        "ma15": mid,
        "atr": atr,
        "is_closed": is_closed,
    }


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_early_start_entry_when_5m_flat_and_1m_3m_aligned(side, monkeypatch):
    import core.config
    from core.services.lobster_5m_policy import evaluate_lobster_3m1m_entry

    monkeypatch.setattr(core.config, "PORT", 8006)
    base = 1_800_000_000_000
    # 5m closes flat around 100.0 (slope ~ 0), while 3m & 1m already aligned
    t_end = base + 5 * 300_000
    quote_ts = t_end + 2_000
    frame_5m = _df([
        _bar(t_end - (30 - i) * 300_000, 100.0, (100.06 if i == 29 else 100.0) if side == "LONG" else (99.94 if i == 29 else 100.0), 100.0)
        for i in range(30)
    ], 300_000)
    if side == "LONG":
        frame_3m = _df([_bar(t_end - (30 - i) * 180_000, 100.0, 100.2, 100.0 + i * 0.01) for i in range(30)], 180_000)
        frame_1m = _df([_bar(t_end - (30 - i) * 60_000, 100.0, 100.3, 100.0 + i * 0.01) for i in range(30)], 60_000)
        quote = 100.3
    else:
        frame_3m = _df([_bar(t_end - (30 - i) * 180_000, 100.0, 99.8, 100.0 - i * 0.01) for i in range(30)], 180_000)
        frame_1m = _df([_bar(t_end - (30 - i) * 60_000, 100.0, 99.7, 100.0 - i * 0.01) for i in range(30)], 60_000)
        quote = 99.7

    res_side, reason, det = evaluate_lobster_3m1m_entry(
        frame_1m, frame_3m, quote, frame_5m=frame_5m, quote_timestamp=quote_ts,
    )
    assert res_side == side, reason
    assert reason == f"LOBSTER_TRACK_5M_EMA7_{side}"
    assert det["early_start_authorized"] is True


def test_outer_kc_peak_exit_requires_3pct_net_roe_and_reversal(monkeypatch):
    import core.config
    from core.services.lobster_5m_policy import lobster_outer_turn_exit_evidence, lobster_outer_turn_net_profit_evidence

    monkeypatch.setattr(core.config, "PORT", 8006)
    base = 1_800_000_000_000
    # Bar -2 broke above kc_upper (101.0), Bar -1 closed red back inside (< 101.0) & below prev body mid (100.75)
    frame_1m = _df([
        {**_bar(base, 100.0, 100.5, 100.0), "high": 100.6},
        {**_bar(base + 60_000, 100.5, 101.0, 100.0), "high": 101.3},
        {**_bar(base + 120_000, 100.9, 100.6, 100.0), "high": 100.95},
    ], 60_000)
    pos = {"side": "LONG", "entry_price": 100.0, "qty": 1.0, "leverage": 5.0, "open_timestamp_ms": base - 60_000}

    ev = lobster_outer_turn_exit_evidence(frame_1m, "LONG", pos)
    assert ev is not None
    # +0.2% price move * 5x = +1% gross (< 3% net ROE) -> blocked
    assert lobster_outer_turn_net_profit_evidence(pos, "LONG", 100.2) is None
    # +1.0% price move * 5x = +5% gross (> 3% net ROE) -> allowed
    assert lobster_outer_turn_net_profit_evidence(pos, "LONG", 101.0) is not None


def test_staleness_grace_window_and_no_future_leakage(monkeypatch):
    import core.config
    from core.services.lobster_5m_policy import evaluate_lobster_3m1m_entry

    monkeypatch.setattr(core.config, "PORT", 8006)
    base = 1_800_000_000_000
    t_end = base + 5 * 300_000
    frame_5m = _df([_bar(t_end - (30 - i) * 300_000, 100.0, 100.3 if i == 29 else 100.0, 100.0) for i in range(30)], 300_000)
    frame_3m = _df([_bar(t_end - (30 - i) * 180_000, 100.0, 100.2, 100.0 + i * 0.01) for i in range(30)], 180_000)
    # Include an unclosed future bar at the end; must be ignored (no future leakage)
    rows_1m = [_bar(t_end - (30 - i) * 60_000, 100.0, 100.3, 100.0 + i * 0.01) for i in range(30)]
    rows_1m.append(_bar(t_end, 100.3, 95.0, 95.0, is_closed=False))
    frame_1m = pd.DataFrame(rows_1m)
    frame_1m.attrs["timeframe_ms"] = 60_000

    # Snapshot is 5s after 1m bar close (within 15s grace window)
    quote_ts = t_end + 5_000
    res_side, reason, _ = evaluate_lobster_3m1m_entry(
        frame_1m, frame_3m, 100.3, frame_5m=frame_5m, quote_timestamp=quote_ts,
    )
    assert reason != "BLOCKED_LOBSTER_ENTRY_DATA_STALE"
    assert res_side == "LONG", reason


@pytest.mark.parametrize("side,quote,expected_ok,expected_code", [
    ("LONG", 100.6, True, "PERMIT_SYMMETRIC_PYRAMID_LONG"),
    ("LONG", 100.2, False, "BLOCKED_PYRAMID_INSUFFICIENT_LONG_STEP"),
    ("SHORT", 99.4, True, "PERMIT_SYMMETRIC_PYRAMID_SHORT"),
    ("SHORT", 99.8, False, "BLOCKED_PYRAMID_INSUFFICIENT_SHORT_STEP"),
])
def test_symmetric_pyramid_add_guards(side, quote, expected_ok, expected_code):
    from core.services.lobster_5m_policy import evaluate_lobster_symmetric_pyramid_add

    t0 = 1_800_000_000_000
    ok, code = evaluate_lobster_symmetric_pyramid_add(
        side,
        quote,
        1.0,
        current_layers=1,
        last_entry_price=100.0,
        last_entry_bar_ms=t0,
        current_bar_ms=t0 + 2 * 60_000,
        dir_3m="UP" if side == "LONG" else "DOWN",
        dir_1m="UP" if side == "LONG" else "DOWN",
    )
    assert ok is expected_ok
    assert code == expected_code

    # Max layers guard
    ok_max, code_max = evaluate_lobster_symmetric_pyramid_add(
        side, quote, 1.0, current_layers=3, last_entry_price=100.0,
        last_entry_bar_ms=t0, current_bar_ms=t0 + 2 * 60_000,
        dir_3m="UP" if side == "LONG" else "DOWN", dir_1m="UP" if side == "LONG" else "DOWN",
    )
    assert not ok_max and code_max == "BLOCKED_PYRAMID_MAX_LAYERS_REACHED"


@pytest.mark.parametrize("side,entry,px_15pct,px_10pct", [
    ("LONG", 100.0, 103.3, 102.0),
    ("SHORT", 100.0, 96.7, 98.0),
])
def test_trend_ladder_profit_lock_12_3_5_symmetric(side, entry, px_15pct, px_10pct):
    from core.services.lobster_5m_policy import (
        LOBSTER_LADDER_EXIT_REASON,
        evaluate_lobster_independent_exit_risk,
    )

    pos = {"side": side, "entry_price": entry, "qty": 1.0, "leverage": 5.0, "extra": {}}
    # 1. Reach ~16% net ROE -> activates & records peak >= 12%
    r1, err1, det1 = evaluate_lobster_independent_exit_risk(pos, None, None, px_15pct)
    assert r1 is None and err1 is None
    st = det1["state"]["net_roi_profit_lock_state"]
    assert st["profit_lock_active"] is True
    assert st["peak_net_roe"] >= 12.0

    # 2. Drawback >= 5% from peak -> triggers EXIT_BY_LOBSTER_LADDER_PROFIT_LOCK
    r2, err2, _ = evaluate_lobster_independent_exit_risk(pos, None, None, px_10pct)
    assert err2 is None
    assert r2 == LOBSTER_LADDER_EXIT_REASON


def _make_closed_bars(closes: list[float], *, spread: float = 0.002, base_ms: int = 1_700_000_000_000, step_ms: int = 60_000) -> list[dict]:
    bars = []
    for idx, c in enumerate(closes):
        prev_c = closes[idx - 1] if idx > 0 else c
        o = prev_c
        h = max(o, c) + spread * 0.2
        l = min(o, c) - spread * 0.2
        bars.append(
            {
                "open_time": base_ms + idx * step_ms,
                "open": o,
                "high": h,
                "low": l,
                "close": c,
                "kc_middle": c * 0.999,
                "kc_upper": c * 1.05,
                "kc_lower": c * 0.95,
                "is_closed": True,
            }
        )
    return bars


def test_early_entry_long_and_short_symmetric_triggers(monkeypatch):
    from core.services.lobster_5m_policy import evaluate_lobster_early_entry
    monkeypatch.setattr("core.services.lobster_5m_policy._lobster_structure_problem", lambda *a, **kw: None)

    base_1m = [1.015, 1.012, 1.008, 1.005, 1.002, 1.000, 0.998, 0.997, 0.998, 0.999, 1.000, 1.001, 1.000, 1.001, 1.000, 1.001, 1.002, 1.003, 1.004, 1.006]
    bars_1m_long = pd.DataFrame(_make_closed_bars(base_1m))
    bars_3m_long = pd.DataFrame(_make_closed_bars([1.000, 1.002, 1.005, 1.009], step_ms=180_000))
    side_l, reason_l, ev_l = evaluate_lobster_early_entry(bars_1m_long, bars_3m_long, 1.006)
    assert side_l == "LONG", reason_l
    assert reason_l == "EARLY_ENTRY_LONG_TRIGGERED"
    assert ev_l["size_ratio"] == 0.5

    base_1m_s = [0.995, 0.998, 1.002, 1.005, 1.008, 1.010, 1.012, 1.013, 1.012, 1.011, 1.010, 1.009, 1.010, 1.009, 1.010, 1.009, 1.008, 1.007, 1.006, 1.004]
    bars_1m_short = pd.DataFrame(_make_closed_bars(base_1m_s))
    bars_3m_short = pd.DataFrame(_make_closed_bars([1.010, 1.008, 1.005, 1.001], step_ms=180_000))
    side_s, reason_s, ev_s = evaluate_lobster_early_entry(bars_1m_short, bars_3m_short, 1.004)
    assert side_s == "SHORT", reason_s
    assert reason_s == "EARLY_ENTRY_SHORT_TRIGGERED"
    assert ev_s["size_ratio"] == 0.5

    # Position conflict: same-side active position blocks re-trigger
    side_dup, reason_dup, _ = evaluate_lobster_early_entry(
        bars_1m_long, bars_3m_long, 1.010, current_side="LONG",
    )
    assert side_dup is None
    assert reason_dup == "EARLY_ENTRY_SKIPPED_SAME_OR_ACTIVE_POSITION"


def test_early_entry_strict_stops_and_upgrade(monkeypatch):
    from core.services.lobster_5m_policy import (
        evaluate_lobster_early_entry_exit_risk,
        evaluate_lobster_early_entry_upgrade,
    )
    monkeypatch.setattr("core.services.lobster_5m_policy._lobster_structure_problem", lambda *a, **kw: None)

    pos_long = {
        "side": "LONG",
        "entry_price": 1.010,
        "extra": {
            "entry_mode": "EARLY_ENTRY",
            "early_entry_ignition_low": 1.005,
            "early_entry_ignition_high": 1.012,
            "early_entry_bar_ms": 1_700_000_000_000,
        },
    }
    bars_1m = _make_closed_bars([1.008, 1.010, 1.0105, 1.0105, 1.0105, 1.0108], base_ms=1_700_000_000_000)
    # 1. Structure fail
    r_struct, _ = evaluate_lobster_early_entry_exit_risk(pos_long, bars_1m, 1.004)
    assert r_struct == "EARLY_ENTRY_SL_STRUCTURE_FAIL"

    # 2. Time stop (4+ bars elapsed without profit)
    r_time, _ = evaluate_lobster_early_entry_exit_risk(pos_long, bars_1m, 1.0108)
    assert r_time == "EARLY_ENTRY_SL_TIME_EXPIRED"

    # 3. Upgrade to TREND_HOLD when 5M EMA7 confirms
    bars_5m = [
        {"open_time": 1_700_000_000_000, "close": 1.010, "ema7": 1.008, "is_closed": True},
        {"open_time": 1_700_000_300_000, "close": 1.015, "ema7": 1.012, "is_closed": True},
    ]
    up_bars_1m = _make_closed_bars([1.020, 1.018, 1.015, 1.012, 1.008, 1.009, 1.010, 1.0105, 1.0105, 1.0105, 1.0108], base_ms=1_700_000_000_000)
    ok_up, reason_up, up_details = evaluate_lobster_early_entry_upgrade(pos_long, pd.DataFrame(up_bars_1m), bars_5m, 1.011)
    assert ok_up is True
    assert reason_up == "EARLY_ENTRY_UPGRADED_TO_TREND_HOLD"
    assert up_details["entry_mode"] == "TREND_HOLD"
    assert up_details["add_size_ratio"] == 0.5


def test_early_entry_upgrade_defers_addon_on_extreme_and_blocks_stale(monkeypatch):
    from core.services.lobster_5m_policy import (
        evaluate_lobster_early_entry_exit_risk,
        evaluate_lobster_early_entry_upgrade,
    )

    pos_long = {
        "side": "LONG",
        "entry_price": 1.010,
        "extra": {
            "entry_mode": "EARLY_ENTRY",
            "early_entry_ignition_low": 1.005,
            "early_entry_ignition_high": 1.012,
            "early_entry_bar_ms": 1_700_000_000_000,
        },
    }
    bars_1m = _make_closed_bars([1.008, 1.010, 1.012, 1.014, 1.016, 1.018], base_ms=1_700_000_000_000)
    bars_5m = [
        {"open_time": 1_700_000_000_000, "close": 1.010, "ema7": 1.008, "is_closed": True},
        {"open_time": 1_700_000_300_000, "close": 1.018, "ema7": 1.014, "is_closed": True},
    ]

    # 1. Stale data blocks upgrade
    ok_stale, reason_stale, _ = evaluate_lobster_early_entry_upgrade(
        pos_long, bars_1m, bars_5m, 1.018, quote_timestamp=1_700_000_900_000,
    )
    assert ok_stale is False
    assert reason_stale == "EARLY_ENTRY_UPGRADE_BLOCKED_STALE_DATA"

    # 2. Extreme roof: upgrade status to TREND_HOLD only, defer addon (add_size_ratio=0.0)
    monkeypatch.setattr("core.services.lobster_5m_policy._lobster_structure_problem", lambda *a, **kw: "ROOF_CHASE")
    ok_roof, reason_roof, det_roof = evaluate_lobster_early_entry_upgrade(
        pos_long, bars_1m, bars_5m, 1.018, quote_timestamp=1_700_000_365_000,
    )
    assert ok_roof is True
    assert reason_roof == "EARLY_ENTRY_UPGRADED_TO_TREND_HOLD"
    assert det_roof["add_size_ratio"] == 0.0
    assert det_roof["addon_deferred_reason"] == "ROOF_CHASE"

    # 3. Reversal engulf kill on restored persisted position
    bars_rev = _make_closed_bars([1.008, 1.010, 1.012, 1.014, 1.016, 1.011], base_ms=1_700_000_000_000)
    r_rev, _ = evaluate_lobster_early_entry_exit_risk(pos_long, bars_rev, 1.011)
    assert r_rev == "EARLY_ENTRY_SL_REVERSAL_KILL"
