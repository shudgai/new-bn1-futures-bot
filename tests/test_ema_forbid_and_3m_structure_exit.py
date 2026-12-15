"""單元測試：EMA 禁開倉規則（多空對稱）＋ 取消 1M 出口／固定硬止損 ＋ 純 3M 結構破壞平倉 ＋ 移動鎖利保留。"""

import pandas as pd

from core.services.entry_firewall import check_ema_forbid_entry_rules
from core.services.exits.lobster_three_layer_exit import (
    evaluate_lobster_three_layer_exit,
    evaluate_lobster_tick_emergency_exit,
)


def test_ema_forbid_entry_rules_symmetric():
    """驗證 7 種 EMA 禁開倉情境（多空 100% 鏡像對稱）。"""
    # 1. 均線糾纏貼近 3M KC 中軌 -> BLOCKED_EMA_NEAR_KC_MID
    df3_flat = pd.DataFrame({"close": [1.000, 1.000], "ema7": [1.0000, 1.0001], "kc_middle": [1.0000, 1.0000]})
    df5_flat = pd.DataFrame({"close": [1.000, 1.000], "ema7": [1.0000, 1.0002], "ema10": [1.0000, 1.0000]})
    ok_f, c_f, _, _ = check_ema_forbid_entry_rules("LONG", 1.0001, df3_flat, df5_flat, 0.001)
    assert ok_f is False and c_f == "BLOCKED_EMA_NEAR_KC_MID"

    # 2. 向上／向下乖離過大 (> 1.5 ATR)
    df3_up = pd.DataFrame({"close": [1.000, 1.005], "ema7": [1.001, 1.003], "kc_middle": [0.998, 0.999]})
    df5_up = pd.DataFrame({"close": [1.000, 1.004], "ema7": [1.000, 1.002], "ema10": [0.999, 1.001]})
    ok_lu, c_lu, _, _ = check_ema_forbid_entry_rules("LONG", 1.005, df3_up, df5_up, 0.001)  # 1.005 - 1.001 = 4 ATR > 1.5 ATR
    assert ok_lu is False and c_lu == "LONG_BLOCKED_EMA_EXTENDED_UP"

    df3_dn = pd.DataFrame({"close": [1.000, 0.995], "ema7": [0.999, 0.997], "kc_middle": [1.002, 1.001]})
    df5_dn = pd.DataFrame({"close": [1.000, 0.996], "ema7": [1.000, 0.998], "ema10": [1.001, 0.999]})
    ok_sd, c_sd, _, _ = check_ema_forbid_entry_rules("SHORT", 0.995, df3_dn, df5_dn, 0.001)
    assert ok_sd is False and c_sd == "SHORT_BLOCKED_EMA_EXTENDED_DOWN"

    # 3. 均線空頭壓制禁多 / 多頭支撐禁空
    ok_bp, c_bp, _, _ = check_ema_forbid_entry_rules("LONG", 0.998, df3_dn, df5_dn, 0.010)
    assert ok_bp is False and c_bp == "LONG_BLOCKED_EMA_BEARISH_PRESSURE"

    ok_bs, c_bs, _, _ = check_ema_forbid_entry_rules("SHORT", 1.002, df3_up, df5_up, 0.010)
    assert ok_bs is False and c_bs == "SHORT_BLOCKED_EMA_BULLISH_SUPPORT"

    # 4. 3M EMA7 剛下穿禁多 / 剛上穿禁空
    df3_xdn = pd.DataFrame({"close": [1.002, 1.000], "ema7": [1.002, 1.0005], "kc_middle": [0.998, 0.998]})
    df5_x = pd.DataFrame({"close": [1.001, 1.001], "ema7": [1.001, 1.001], "ema10": [0.999, 0.9995]})
    ok_xd, c_xd, _, _ = check_ema_forbid_entry_rules("LONG", 1.0012, df3_xdn, df5_x, 0.010)
    assert ok_xd is False and c_xd == "LONG_BLOCKED_EMA_CROSS_DOWN"

    df3_xup = pd.DataFrame({"close": [0.998, 1.000], "ema7": [0.998, 0.9995], "kc_middle": [1.002, 1.002]})
    df5_x2 = pd.DataFrame({"close": [0.999, 0.999], "ema7": [0.999, 0.999], "ema10": [1.001, 1.0005]})
    ok_xu, c_xu, _, _ = check_ema_forbid_entry_rules("SHORT", 0.9988, df3_xup, df5_x2, 0.010)
    assert ok_xu is False and c_xu == "SHORT_BLOCKED_EMA_CROSS_UP"


def test_no_1m_waterfall_no_fixed_hard_sl_and_3m_structure_break_exit():
    """驗證 1M 大瀑布與 -8% 固定硬止損已關閉，僅由 3M 領先結構破壞平倉與移動鎖利觸發。"""
    # 1. -9% ROE 且 1M 大跌，但未提供 3M 結構破壞 -> 必須續抱（不因 1M 出口或固定 -8% 止損平倉）
    df1_drop = pd.DataFrame({
        "timestamp": [1_700_000_000_000, 1_700_000_060_000],
        "open": [1.000, 1.000],
        "high": [1.000, 1.000],
        "low": [0.980, 0.980],
        "close": [0.982, 0.980],
        "kc_middle": [0.995, 0.994],
        "atr": [0.002, 0.002],
        "is_closed": [True, False],
    })
    pos_l = {"side": "LONG", "entry_price": 1.000, "leverage": 5.0, "extra": {}}
    ev_hold = evaluate_lobster_tick_emergency_exit(pos_l, df1_drop, None, 0.980)
    assert ev_hold is None
    assert "3M/5M 結構破壞監控中 ＋ 移動鎖利" in pos_l["extra"]["net_roi_profit_lock_state"]["rule"]

    # 2. 3M KC 中軌由升轉降 ＋ 連續 2 根 3M 收在 3M KC 中軌下方 -> EXIT_3M_STRUCTURE_BREAK_LONG
    df3_break_l = pd.DataFrame({
        "timestamp": [1_700_000_000_000, 1_700_000_180_000],
        "close": [0.998, 0.995],
        "kc_middle": [1.000, 0.999],
        "ema7": [0.999, 0.996],
        "is_closed": [True, True],
    })
    reason_l, _, _ = evaluate_lobster_three_layer_exit(df1_drop, pos_l, 0.995, frame_3m=df3_break_l)
    assert reason_l == "EXIT_3M_STRUCTURE_BREAK_LONG"

    # 3. 做空對稱：3M KC 中軌由降轉升 ＋ 連續 2 根 3M 收在 3M KC 中軌上方 -> EXIT_3M_STRUCTURE_BREAK_SHORT
    pos_s = {"side": "SHORT", "entry_price": 1.000, "leverage": 5.0, "extra": {}}
    df3_break_s = pd.DataFrame({
        "timestamp": [1_700_000_000_000, 1_700_000_180_000],
        "close": [1.002, 1.005],
        "kc_middle": [1.000, 1.001],
        "ema7": [1.001, 1.004],
        "is_closed": [True, True],
    })
    reason_s, _, _ = evaluate_lobster_three_layer_exit(df1_drop, pos_s, 1.005, frame_3m=df3_break_s)
    assert reason_s == "EXIT_3M_STRUCTURE_BREAK_SHORT"
