"""Regression tests for HTF-only holding/exit, strict cooldown & wave re-entry cap,
take_profit_reason recording, and ENABLE_FIVE_LINE_FILTER toggle.
"""

import pandas as pd
import pytest

from core import config as core_config
from core.gates import breakout_continuation_entry_gate as bceg
from core.gates.p3_midline_exit_gate import p3_midline_exit_evidence


def _make_htf_df(direction: str, bars: int = 20) -> pd.DataFrame:
    rows = []
    for i in range(bars):
        base = 100.0 + i * 0.5 if direction == "UP" else 120.0 - i * 0.5
        rows.append(
            {
                "timestamp": 1_700_000_000_000 + i * 300_000,
                "open": base - 0.1,
                "high": base + 0.5,
                "low": base - 0.5,
                "close": base + (0.2 if direction == "UP" else -0.2),
                "kc_middle": base,
                "kc_upper": base + 2.0,
                "kc_lower": base - 2.0,
                "ma5": base + (0.1 if direction == "UP" else -0.1),
                "ma15": base - (0.1 if direction == "UP" else -0.1),
                "atr": 1.0,
                "is_closed": i < bars - 1,
            }
        )
    return pd.DataFrame(rows)


def test_p3_midline_exit_ignores_1m_and_uses_htf_only():
    # 1m dataframe has bullish candles (would fail old 1m bearish P3 check),
    # while 5m and 15m have reversed DOWN.
    df_1m = pd.DataFrame(
        [
            {
                "timestamp": 1_700_000_000_000 + i * 60_000,
                "open": 100.0,
                "high": 102.0,
                "low": 99.5,
                "close": 101.5,
                "kc_middle": 100.0,
                "kc_upper": 103.0,
                "kc_lower": 97.0,
                "ma5": 101.0,
                "atr": 1.0,
                "is_closed": i < 4,
            }
            for i in range(5)
        ]
    )
    df_1m.attrs["timeframe_ms"] = 60_000
    df_5m = _make_htf_df("DOWN")
    df_15m = _make_htf_df("DOWN")

    evidence = p3_midline_exit_evidence(df_1m, "LONG", frame_5m=df_5m, frame_15m=df_15m)
    assert evidence is not None
    assert evidence.get("htf_only_p3") is True


def test_p3_midline_exit_holds_when_htf_still_aligned_even_if_1m_drops():
    df_1m = pd.DataFrame(
        [
            {
                "timestamp": 1_700_000_000_000 + i * 60_000,
                "open": 102.0,
                "high": 102.5,
                "low": 98.0,
                "close": 98.5,
                "kc_middle": 100.0,
                "kc_upper": 103.0,
                "kc_lower": 97.0,
                "ma5": 99.0,
                "atr": 1.0,
                "is_closed": i < 4,
            }
            for i in range(5)
        ]
    )
    df_1m.attrs["timeframe_ms"] = 60_000
    df_5m = _make_htf_df("UP")
    df_15m = _make_htf_df("UP")

    evidence = p3_midline_exit_evidence(df_1m, "LONG", frame_5m=df_5m, frame_15m=df_15m)
    assert evidence is None


def test_five_line_filter_toggle_blocks_when_disabled(monkeypatch):
    klines = []
    kc_upper, kc_lower, kc_basis, ma5_s, ma15_s = [], [], [], [], []
    for i in range(18):
        base = 100.0 + i * 0.2
        is_prev = i == 16
        is_curr = i == 17
        klines.append(
            {
                "timestamp": 1_700_000_000_000 + i * 60_000,
                "open": base + (0.2 if is_prev else -0.1),
                "high": base + 0.5,
                "low": base - 0.5,
                "close": base + (-0.1 if is_prev else 0.3 if is_curr else 0.1),
                "volume": 1000.0,
                "is_closed": True,
                "atr": 1.0,
            }
        )
        kc_basis.append(base - 0.5)
        kc_upper.append(base + 2.0)
        kc_lower.append(base - 2.0)
        ma5_s.append(base + 0.1)
        ma15_s.append(base - 0.2)

    monkeypatch.setattr(core_config, "ENABLE_FIVE_LINE_FILTER", False)
    res_off = bceg.BreakoutContinuationEntryGate.evaluate(
        klines, kc_upper, kc_lower, kc_basis, ma5_series=ma5_s, ma15_series=ma15_s,
    )
    assert res_off is None

    monkeypatch.setattr(core_config, "ENABLE_FIVE_LINE_FILTER", True)
    res_on = bceg.BreakoutContinuationEntryGate.evaluate(
        klines, kc_upper, kc_lower, kc_basis, ma5_series=ma5_s, ma15_series=ma15_s,
    )
    assert res_on is not None and res_on.get("action") == "OPEN_LONG"
    assert "五線" in str(res_on.get("reason", ""))
