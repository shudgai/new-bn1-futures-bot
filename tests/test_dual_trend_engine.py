"""Tests for Dual-Trend Trading Decision Engine (15m/5m/3m)."""

import pandas as pd
from core.services.dual_trend_engine import evaluate_dual_trend_decision


def _bars(closes, highs=None, lows=None):
    n = len(closes)
    return pd.DataFrame({
        "timestamp": [1795850000000 + i * 180000 for i in range(n)],
        "open": closes,
        "high": highs if highs is not None else [c * 1.001 for c in closes],
        "low": lows if lows is not None else [c * 0.999 for c in closes],
        "close": closes,
        "is_closed": [True] * n,
    })


def test_flat_only_allows_open_or_hold():
    res = evaluate_dual_trend_decision(position_side="FLAT", current_price=0.0, data_stale=True)
    assert res["decision"]["action"] == "HOLD"


def test_hard_stop_loss_1_2_pct():
    res = evaluate_dual_trend_decision(
        position_side="LONG",
        entry_price=100.0,
        current_price=98.7,
        df_15m=_bars([100.0] * 20),
        df_5m=_bars([100.0] * 20),
        df_3m=_bars([100.0] * 20),
    )
    assert res["decision"]["action"] == "CLOSE_LONG"
    assert res["decision"]["exit_reason"] == "stop_loss"


def test_5m_breakdown_plus_3m_two_bars_triggers_trend_reversal():
    df_15m = _bars([100.0 + i * 0.1 for i in range(20)])
    # 5m drops sharply below EMA13/MA15 and KC_mid turns down
    df_5m = _bars([102.0] * 18 + [101.0, 99.0])
    # 3m last 2 bars below MA5
    df_3m = _bars([101.0] * 18 + [99.5, 99.0])
    res = evaluate_dual_trend_decision(
        position_side="LONG",
        entry_price=100.0,
        current_price=99.5,
        df_15m=df_15m,
        df_5m=df_5m,
        df_3m=df_3m,
    )
    assert res["decision"]["action"] == "CLOSE_LONG"
    assert res["decision"]["exit_reason"] == "trend_reversal"


def test_time_stop_after_6_5m_bars_flat():
    df_15m = _bars([100.0] * 20)
    df_5m = _bars([100.0] * 20)
    df_3m = _bars([100.0] * 19 + [99.5])
    res = evaluate_dual_trend_decision(
        position_side="LONG",
        entry_price=100.0,
        current_price=99.9,
        peak_favorable_pct=0.2,
        held_5m_bars=7,
        df_15m=df_15m,
        df_5m=df_5m,
        df_3m=df_3m,
    )
    assert res["decision"]["action"] == "CLOSE_LONG"
    assert res["decision"]["exit_reason"] == "time_stop"


def test_half_position_add_when_floating_profit():
    df_15m = _bars([100.0 + i * 0.2 for i in range(20)])
    df_5m = _bars([100.0 + i * 0.2 for i in range(20)])
    df_3m = _bars([100.0 + i * 0.2 for i in range(19)] + [104.5])
    res = evaluate_dual_trend_decision(
        position_side="LONG",
        position_size_ratio=0.5,
        entry_price=100.0,
        current_price=104.5,
        df_15m=df_15m,
        df_5m=df_5m,
        df_3m=df_3m,
    )
    assert res["decision"]["action"] == "ADD_LONG"
    assert res["decision"]["position_size_ratio"] == 1.0


def test_stage_b_golden_window_opens_short_immediately():
    df_15m = _bars([100.0 - i * 0.1 for i in range(20)])
    df_5m = _bars([102.0] * 18 + [100.0, 98.0])
    df_3m = _bars([102.0] * 18 + [100.0, 98.0])
    res = evaluate_dual_trend_decision(
        position_side="FLAT",
        current_price=98.0,
        last_exit_reason="trend_reversal",
        bars_since_exit_3m=2,
        consecutive_losses=0,
        df_15m=df_15m,
        df_5m=df_5m,
        df_3m=df_3m,
    )
    assert res["decision"]["action"] == "OPEN_SHORT"
    assert res["decision"]["re_entry_count_in_wave"] == 0


def test_stage_c_wave_limit_2_blocks_third_reentry():
    df_15m = _bars([100.0 + i * 0.2 for i in range(20)])
    df_5m = _bars([100.0 + i * 0.2 for i in range(20)])
    df_3m = _bars([100.0 + i * 0.2 for i in range(20)])
    res = evaluate_dual_trend_decision(
        position_side="FLAT",
        current_price=103.8,
        last_exit_reason="take_profit",
        re_entry_count_in_wave=2,
        df_15m=df_15m,
        df_5m=df_5m,
        df_3m=df_3m,
    )
    assert res["decision"]["action"] == "HOLD"
