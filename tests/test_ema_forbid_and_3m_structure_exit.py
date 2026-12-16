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

    # 2. 向上／向下乖離過大 (> 2.5 ATR)
    df3_up = pd.DataFrame({"close": [1.000, 1.006], "ema7": [1.001, 1.003], "kc_middle": [0.998, 0.999]})
    df5_up = pd.DataFrame({"close": [1.000, 1.004], "ema7": [1.000, 1.002], "ema10": [0.999, 1.001]})
    ok_lu, c_lu, _, _ = check_ema_forbid_entry_rules("LONG", 1.006, df3_up, df5_up, 0.001)  # 1.006 - 1.003 = 3 ATR > 2.5 ATR
    assert ok_lu is False and c_lu == "LONG_BLOCKED_EMA_EXTENDED_UP"

    df3_dn = pd.DataFrame({"close": [1.000, 0.994], "ema7": [0.999, 0.997], "kc_middle": [1.002, 1.001]})
    df5_dn = pd.DataFrame({"close": [1.000, 0.996], "ema7": [1.000, 0.998], "ema10": [1.001, 0.999]})
    ok_sd, c_sd, _, _ = check_ema_forbid_entry_rules("SHORT", 0.994, df3_dn, df5_dn, 0.001)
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


def test_3m_waterfall_short_early_lock_bounce_and_long_breakdown():
    """驗證 3M 級別大瀑布：空單急跌加速鎖利與反彈平空、多單急跌破位加速認錯、1M 雜訊不誤觸發。"""
    from core.services.exits.lobster_three_layer_exit import _evaluate_waterfall_flash_crash_exit

    df3_wf = pd.DataFrame({
        "open": [1.000, 1.000],
        "close": [1.000, 0.980],
        "kc_middle": [0.996, 0.994],  # 轉下
        "ema7": [0.995, 0.988],
        "atr": [0.005, 0.005],        # 2.2 * ATR = 0.011; drop = 0.020 (2.0% >= 1.8%)
        "is_closed": [True, True],
    })
    df5_wf = pd.DataFrame({"close": [0.995, 0.990], "ema7": [0.994, 0.989], "ema10": [0.996, 0.992], "is_closed": [True, True]})

    # 1. 空單急跌：浮盈 +4.0% (<5% 常規門檻) -> 提前啟動加速鎖利，拉緊底線至 4.0*0.65 = 2.60%
    ex_s = {}
    assert _evaluate_waterfall_flash_crash_exit("SHORT", 0.980, df3_wf, df5_wf, 4.0, ex_s) is None
    assert ex_s.get("short_waterfall_lock_active") is True and ex_s.get("highest_lock_floor_roe") == 2.6

    # 2. 空單急跌後回撤觸及拉緊鎖利線 (2.5% <= 2.6%) -> SHORT_TRAIL_LOCK_EXIT
    ev_trail = _evaluate_waterfall_flash_crash_exit("SHORT", 0.984, df3_wf, df5_wf, 2.5, ex_s)
    assert ev_trail is not None and ev_trail["reason"] == "SHORT_TRAIL_LOCK_EXIT"

    # 3. 空單急跌後快速反彈站回 3M/5M EMA7 之上 (0.992 > 0.988 & 0.989) -> SHORT_WATERFALL_PROFIT_LOCK
    ex_s2 = {"short_waterfall_lock_active": True, "highest_lock_floor_roe": 2.0}
    ev_bounce = _evaluate_waterfall_flash_crash_exit("SHORT", 0.992, df3_wf, df5_wf, 3.0, ex_s2)
    assert ev_bounce is not None and ev_bounce["reason"] == "SHORT_WATERFALL_PROFIT_LOCK"

    # 4. 多單遇急跌大瀑布且跌破 3M 中軌與 3M/5M 均線群 -> LONG_WATERFALL_BREAKDOWN_EXIT
    ex_l = {}
    ev_long = _evaluate_waterfall_flash_crash_exit("LONG", 0.980, df3_wf, df5_wf, -5.0, ex_l)
    assert ev_long is not None and ev_long["reason"] == "LONG_WATERFALL_BREAKDOWN_EXIT"

    # 5. 一般小幅波動 (drop 0.3% < 1.8% 且 < 2.2 ATR) -> 不誤觸發大瀑布
    ex_l2 = {}
    assert _evaluate_waterfall_flash_crash_exit("LONG", 0.997, df3_wf, df5_wf, -1.0, ex_l2) is None


def test_true_peak_valley_pivot_exit_and_pullback_hold():
    """驗證中繼換手不誤平（未破 MA5 與前低續抱）＋ 峰值>=3.5% 且破 MA5 與前低/前高才觸發真峰谷平倉（多空 100% 對稱）。"""
    from core.services.exits.lobster_three_layer_exit import _evaluate_true_peak_valley_pivot_exit

    # 中繼換手假峰頂（未跌破中間棒低點 l1=1.001）-> 絕不整筆平多
    df1_fake_peak = pd.DataFrame({
        "open": [1.000, 1.002, 1.007],
        "high": [1.004, 1.010, 1.008],
        "low": [0.999, 1.001, 1.003],
        "close": [1.002, 1.008, 1.004],
    })
    assert _evaluate_true_peak_valley_pivot_exit("LONG", df1_fake_peak, peak_net_roi_pct=4.0, extra={}) is None

    # 真峰頂結構確認（跌破 MA5 且跌破中間棒低點 l1=1.003）-> 峰值 >= 3.5% 立刻平多
    df1_true_peak = pd.DataFrame({
        "open": [1.000, 1.004, 1.007],
        "high": [1.004, 1.010, 1.008],
        "low": [0.999, 1.003, 0.999],
        "close": [1.004, 1.008, 1.000],
    })
    assert _evaluate_true_peak_valley_pivot_exit("LONG", df1_true_peak, peak_net_roi_pct=2.5, extra={}) is None
    ev_l = _evaluate_true_peak_valley_pivot_exit("LONG", df1_true_peak, peak_net_roi_pct=4.0, extra={})
    assert ev_l is not None and ev_l["reason"] == "EXIT_TRUE_PEAK_PIVOT_LONG"

    # 空單真谷底對稱（突破 MA5 且突破中間棒高點 h1=0.997）-> 峰值 >= 3.5% 立刻平空
    df1_true_valley = pd.DataFrame({
        "open": [1.000, 0.996, 0.993],
        "high": [1.001, 0.997, 1.001],
        "low": [0.996, 0.990, 0.992],
        "close": [0.996, 0.992, 1.000],
    })
    assert _evaluate_true_peak_valley_pivot_exit("SHORT", df1_true_valley, peak_net_roi_pct=2.5, extra={}) is None
    ev_s = _evaluate_true_peak_valley_pivot_exit("SHORT", df1_true_valley, peak_net_roi_pct=4.0, extra={})
    assert ev_s is not None and ev_s["reason"] == "EXIT_TRUE_VALLEY_PIVOT_SHORT"
