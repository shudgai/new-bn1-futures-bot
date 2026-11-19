"""Unit tests for Early Base Breakout (低點起漲 / 高點起跌) 判定模組。"""

import math
import pandas as pd
import pytest

from core.services.early_base_breakout import (
    EARLY_BASE_LONG,
    EARLY_BASE_SHORT,
    evaluate_early_base_breakout,
)


def _make_sample_df(
    side: str = "LONG",
    body_mult: float = 0.35,
    room_pct: float = 0.48,
    is_flat: bool = True,
    ma_expanding: bool = True,
    mid_dist_atr: float = 0.08,
    body_vs_avg: float = 1.5,
    macro_trend: str = "NEUTRAL",
    num_bars: int = 25,
) -> pd.DataFrame:
    """構造合成 K 線資料以精準測試各項條件。"""
    atr = 1.0
    kc_mid = 100.0
    kc_width = 10.0  # kc_upper = 105.0, kc_lower = 95.0
    kc_upper = kc_mid + kc_width / 2.0
    kc_lower = kc_mid - kc_width / 2.0

    kc_mid_prev = kc_mid if is_flat else (kc_mid - 0.5 if side == "LONG" else kc_mid + 0.5)

    bars = []
    base_time = 1700000000000

    # 前 5 根歷史棒，設定實體為 0.15 (小實體震盪)
    prev_body = (body_mult * atr) / body_vs_avg
    for i in range(num_bars - 1):
        t = base_time + i * 60000
        o = 99.8 + (i * 0.02)
        c = o + (prev_body if i % 2 == 0 else -prev_body)
        h = max(o, c) + 0.05
        l = min(o, c) - 0.05
        bars.append({
            "timestamp": t,
            "open": o,
            "high": h,
            "low": l,
            "close": c,
            "atr": atr,
            "ma5": 99.9,
            "ma15": 99.85,
            "kc_middle": kc_mid_prev,
            "kc_upper": kc_upper,
            "kc_lower": kc_lower,
            "volume": 1000.0,
            "is_closed": True,
        })

    # 最新一根收盤棒 (第 num_bars 根)
    t_last = base_time + (num_bars - 1) * 60000
    if side == "LONG":
        c_last = kc_upper - (room_pct * kc_width)
        o_last = c_last - (body_mult * atr)
        h_last = c_last + 0.05
        l_last = o_last - 0.05
        # 確保價格站上中軌至少 mid_dist_atr
        if c_last - kc_mid < mid_dist_atr * atr:
            c_last = kc_mid + mid_dist_atr * atr
            o_last = c_last - (body_mult * atr)

        ma5_prev = 100.0
        ma15_prev = 99.9  # prev spread = 0.10
        if ma_expanding:
            ma5_curr = 100.30
            ma15_curr = 100.0  # curr spread = 0.30 (> 0.10, expanding and >= 0.25 ATR)
        else:
            ma5_curr = 100.05
            ma15_curr = 100.0  # curr spread = 0.05 (shrinking)
    else:
        c_last = kc_lower + (room_pct * kc_width)
        o_last = c_last + (body_mult * atr)
        h_last = o_last + 0.05
        l_last = c_last - 0.05
        if kc_mid - c_last < mid_dist_atr * atr:
            c_last = kc_mid - mid_dist_atr * atr
            o_last = c_last + (body_mult * atr)

        ma5_prev = 100.0
        ma15_prev = 100.1  # prev spread = 0.10
        if ma_expanding:
            ma5_curr = 99.70
            ma15_curr = 100.0  # curr spread = 0.30 (> 0.10, expanding and >= 0.25 ATR)
        else:
            ma5_curr = 99.95
            ma15_curr = 100.0  # curr spread = 0.05 (shrinking)
            ma15_curr = 100.0  # curr spread = 0.05 (shrinking)

    bars.append({
        "timestamp": t_last,
        "open": o_last,
        "high": h_last,
        "low": l_last,
        "close": c_last,
        "atr": atr,
        "ma5": ma5_curr,
        "ma15": ma15_curr,
        "kc_middle": kc_mid,
        "kc_upper": kc_upper,
        "kc_lower": kc_lower,
        "volume": 1500.0,
        "is_closed": True,
    })

    # 將倒數第二根的 ma5, ma15 與 kc_middle 設定好
    bars[-2]["ma5"] = ma5_prev
    bars[-2]["ma15"] = ma15_prev
    bars[-2]["kc_middle"] = kc_mid_prev

    df = pd.DataFrame(bars)
    df.attrs["macro_trend"] = macro_trend
    df.attrs["timeframe_ms"] = 60_000
    df.attrs["snapshot_ms"] = t_last + 60_000
    return df


def test_early_base_long_success():
    df = _make_sample_df(side="LONG", body_mult=0.30, room_pct=0.48, mid_dist_atr=0.10)
    res = evaluate_early_base_breakout(df, "LONG")
    assert res["authorized"] is True
    assert res["trigger"] == EARLY_BASE_LONG
    assert res["reason"] == "AUTHORIZED_EARLY_BASE_LONG"
    assert res["details"]["side"] == "LONG"
    assert res["details"]["room_pct"] >= 0.45


def test_early_base_short_success():
    df = _make_sample_df(side="SHORT", body_mult=0.30, room_pct=0.48, mid_dist_atr=0.10)
    res = evaluate_early_base_breakout(df, "SHORT")
    assert res["authorized"] is True
    assert res["trigger"] == EARLY_BASE_SHORT
    assert res["reason"] == "AUTHORIZED_EARLY_BASE_SHORT"
    assert res["details"]["side"] == "SHORT"
    assert res["details"]["room_pct"] >= 0.45


def test_veto_on_macro_conflict():
    # 多單遇宏觀 BEARISH 一票否決
    df_long = _make_sample_df(side="LONG", macro_trend="BEARISH")
    res_long = evaluate_early_base_breakout(df_long, "LONG")
    assert res_long["authorized"] is False
    assert res_long["reason"] == "BLOCKED_LONG_MACRO_TREND_CONFLICT"

    # 空單遇宏觀 BULLISH 一票否決
    df_short = _make_sample_df(side="SHORT", macro_trend="BULLISH")
    res_short = evaluate_early_base_breakout(df_short, "SHORT")
    assert res_short["authorized"] is False
    assert res_short["reason"] == "BLOCKED_SHORT_MACRO_TREND_CONFLICT"


def test_veto_on_insufficient_body_atr():
    # 實體小於 0.20 ATR
    df = _make_sample_df(side="LONG", body_mult=0.15)
    res = evaluate_early_base_breakout(df, "LONG")
    assert res["authorized"] is False
    assert res["reason"] == "VETO_LONG_CANDLE_BODY_INSUFFICIENT"


def test_veto_on_wrong_candle_color():
    df = _make_sample_df(side="LONG")
    # 把最新收盤棒改成陰線
    df.iloc[-1, df.columns.get_loc("close")] = df.iloc[-1]["open"] - 0.2
    res = evaluate_early_base_breakout(df, "LONG")
    assert res["authorized"] is False
    assert res["reason"] == "VETO_LONG_NOT_BULLISH_CANDLE"


def test_veto_on_ma5_not_expanding():
    df = _make_sample_df(side="LONG", ma_expanding=False)
    res = evaluate_early_base_breakout(df, "LONG")
    assert res["authorized"] is False
    assert res["reason"] == "VETO_LONG_MA5_MA15_SPREAD_NOT_EXPANDING"


def test_veto_on_midline_distance_too_small():
    # 站上中軌但未達 0.05 ATR
    df = _make_sample_df(side="LONG", mid_dist_atr=0.02)
    # 強制將 close 設為 kc_middle + 0.02 ATR
    kc_mid = df.iloc[-1]["kc_middle"]
    atr = df.iloc[-1]["atr"]
    df.iloc[-1, df.columns.get_loc("close")] = kc_mid + 0.02 * atr
    df.iloc[-1, df.columns.get_loc("open")] = kc_mid - 0.25 * atr
    res = evaluate_early_base_breakout(df, "LONG")
    assert res["authorized"] is False
    assert res["reason"] == "VETO_LONG_CLOSE_NOT_ABOVE_KC_MIDDLE_005_ATR"


def test_veto_on_insufficient_channel_room():
    # 距離目標外軌空間不足 45% (例如只剩 30% 空間，即已漲了 70%)
    df = _make_sample_df(side="LONG", room_pct=0.30)
    res = evaluate_early_base_breakout(df, "LONG")
    assert res["authorized"] is False
    assert res["reason"] == "BLOCKED_LONG_INSUFFICIENT_ROOM_TO_KC_UPPER"


def test_veto_on_body_not_exceeding_prev_5_avg():
    # 當前實體小於前 5 根平均實體
    df = _make_sample_df(side="LONG", body_vs_avg=0.8)
    res = evaluate_early_base_breakout(df, "LONG")
    assert res["authorized"] is False
    assert res["reason"] == "VETO_CANDLE_BODY_NOT_LARGER_THAN_PREV_5_AVG"


def test_veto_on_insufficient_closed_bars():
    df = _make_sample_df(side="LONG", num_bars=4)
    res = evaluate_early_base_breakout(df, "LONG")
    assert res["authorized"] is False
    assert res["reason"] == "WAIT_INSUFFICIENT_CLOSED_BARS"


def test_master_gate_funnel_integration():
    from unittest.mock import patch
    from core.gates.master_gate_funnel import MasterGateFunnel, market_snapshot_from_frame
    df = _make_sample_df(side="LONG", body_mult=0.30, room_pct=0.46, mid_dist_atr=0.40)
    symbol = "1000PEPEUSDT"
    quote = df.iloc[-1]["close"]
    t_snapshot = (df.iloc[-1]["timestamp"] + 60_000) / 1000.0

    with patch("core.gates.master_gate_funnel.time.time", return_value=t_snapshot):
        snapshot = market_snapshot_from_frame(df, symbol, quote)

        # 1. 未帶 allow_early_base_breakout 時，KC flat 會被攔截
        decision_blocked = MasterGateFunnel.evaluate_open_long(snapshot, allow_early_base_breakout=False)
        assert decision_blocked.can_execute is False

        # 2. 帶 allow_early_base_breakout=True 時，順利放行並授權 EARLY_BASE_LONG
        decision_pass = MasterGateFunnel.evaluate_open_long(snapshot, allow_early_base_breakout=True)
        assert decision_pass.can_execute is True
        assert decision_pass.details.get("trigger") == "EARLY_BASE_LONG"


def test_central_entry_gate_integration():
    from unittest.mock import patch
    from core.gates.central_entry_gate import CentralEntryGate
    from core.services.entry_methods import evaluate_entry_method
    df = _make_sample_df(side="LONG", body_mult=0.30, room_pct=0.46, mid_dist_atr=0.40)
    symbol = "1000PEPEUSDT"
    quote = df.iloc[-1]["close"]
    t_snapshot = (df.iloc[-1]["timestamp"] + 60_000) / 1000.0

    with patch("core.services.entry_methods.time.time", return_value=t_snapshot), \
         patch("core.gates.master_gate_funnel.time.time", return_value=t_snapshot), \
         patch("core.gates.central_entry_gate.time.time", return_value=t_snapshot):
        sig = evaluate_entry_method(df, quote=quote, symbol=symbol, expected_method="EARLY_BASE_BREAKOUT")
        assert sig is not None
        assert sig["side"] == "LONG"
        assert sig["trigger"] == "EARLY_BASE_LONG"

        context = {
            "entry_method_authority": sig["method"],
            "entry_method_signal": sig,
            "entry_method_event_id": sig["event_id"],
            "entry_method_bar_id": sig["confirmation_bar_id"],
        }
        df.attrs["entry_method_context"] = context

        # 驗證 CentralEntryGate 順利通過審查
        res = CentralEntryGate.verify_and_authorize(
            symbol=symbol,
            side="LONG",
            price=quote,
            klines_or_snapshot=df,
            source="UNIFIED_PIPELINE",
        )
        assert res.passed is True

