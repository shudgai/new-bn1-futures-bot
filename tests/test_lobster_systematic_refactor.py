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
