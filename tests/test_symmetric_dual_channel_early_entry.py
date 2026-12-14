"""10-case symmetric LONG/SHORT pytest suite for dual-channel early entry."""

import pandas as pd
import pytest

from core.services.entry_firewall import evaluate_symmetric_dual_channel_early_entry


def _df(rows: list[dict]) -> pd.DataFrame:
    return pd.DataFrame(rows)


def _bars_1m(side: str, *, close: float, ema5: float, ema5_prev: float, mid: float, mid_prev: float) -> pd.DataFrame:
    return _df([
        {"open": mid_prev, "close": mid_prev, "ema5": ema5_prev, "kc_middle": mid_prev, "kc_upper": mid_prev + 0.015, "kc_lower": mid_prev - 0.015, "atr": 0.004, "is_closed": True},
        {"open": mid_prev, "close": mid_prev, "ema5": ema5_prev, "kc_middle": mid_prev, "kc_upper": mid_prev + 0.015, "kc_lower": mid_prev - 0.015, "atr": 0.004, "is_closed": True},
        {"open": close - 0.001 if side == "LONG" else close + 0.001, "close": close, "ema5": ema5, "kc_middle": mid, "kc_upper": mid + 0.015, "kc_lower": mid - 0.015, "atr": 0.004, "is_closed": True},
    ])


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_channel_a_early_ignition_with_converging_htf(side):
    if side == "LONG":
        df_1m = _bars_1m(side, close=1.005, ema5=1.003, ema5_prev=1.001, mid=1.000, mid_prev=0.999)
        # HTF still slightly down, but slope converging: -0.005 -> -0.002 -> allowed!
        df_5m = _df([{"kc_middle": 1.020}, {"kc_middle": 1.015}, {"kc_middle": 1.013}])
        quote = 1.005
    else:
        df_1m = _bars_1m(side, close=0.995, ema5=0.997, ema5_prev=0.999, mid=1.000, mid_prev=1.001)
        # HTF still slightly up, but slope converging: +0.005 -> +0.002 -> allowed!
        df_5m = _df([{"kc_middle": 0.980}, {"kc_middle": 0.985}, {"kc_middle": 0.987}])
        quote = 0.995
    ok, code, _, det = evaluate_symmetric_dual_channel_early_entry(side, df_1m, df_5m, quote)
    assert ok is True and code == f"PERMIT_EARLY_CHANNEL_A_{side}" and det["channel"] == "A"


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_channel_b_buffer_8pct_center_and_no_intrabar_rush(side):
    # 止血版：±8% 盤整禁開、通道 B 恢復防毛刺緩衝 (0.15*ATR / 0.0008)、關閉盤中未收線搶進
    df_5m = _df([{"kc_middle": 1.010}, {"kc_middle": 1.005}, {"kc_middle": 1.000}]) if side == "LONG" else _df([{"kc_middle": 0.990}, {"kc_middle": 0.995}, {"kc_middle": 1.000}])
    # 1. 僅微幅超出棕色線 0.0002 (< 0.0008 緩衝) -> 不得觸發通道 B，落入 ±8% 盤整攔截
    barely_px = 1.0002 if side == "LONG" else 0.9998
    df_1m_barely = _bars_1m(side, close=barely_px, ema5=1.0001 if side == "LONG" else 0.9999, ema5_prev=0.9999 if side == "LONG" else 1.0001, mid=1.000, mid_prev=1.0001 if side == "LONG" else 0.9999)
    df_1m_barely.loc[1, "close"] = 0.9995 if side == "LONG" else 1.0005
    ok_b1, code_b1, _, _ = evaluate_symmetric_dual_channel_early_entry(side, df_1m_barely, df_5m, barely_px)
    assert ok_b1 is False and code_b1 == "BLOCK_EMA5_IN_KC_CENTER_8PCT"

    # 2. 有效突破棕色線超過緩衝 (0.0020 > 0.0008) -> 通道 B 放行
    strong_px = 1.0020 if side == "LONG" else 0.9980
    df_1m_strong = _bars_1m(side, close=strong_px, ema5=1.0010 if side == "LONG" else 0.9990, ema5_prev=0.9995 if side == "LONG" else 1.0005, mid=1.000, mid_prev=1.0001 if side == "LONG" else 0.9999)
    df_1m_strong.loc[1, "close"] = 0.9995 if side == "LONG" else 1.0005
    ok_b2, code_b2, _, det_b2 = evaluate_symmetric_dual_channel_early_entry(side, df_1m_strong, df_5m, strong_px)
    assert ok_b2 is True and code_b2 == f"PERMIT_EARLY_CHANNEL_B_{side}" and det_b2["ch_b_buf"] >= 0.0008

    # 3. 盤中未收線（已收線收盤仍在 EMA5 錯誤側）-> 關閉盤中搶進，攔截
    df_1m_pre = _bars_1m(side, close=0.9995 if side == "LONG" else 1.0005, ema5=0.9998 if side == "LONG" else 1.0002, ema5_prev=0.9997 if side == "LONG" else 1.0003, mid=1.000, mid_prev=1.0001 if side == "LONG" else 0.9999)
    ib_quote = 1.0030 if side == "LONG" else 0.9970
    ok_ib, code_ib, _, _ = evaluate_symmetric_dual_channel_early_entry(side, df_1m_pre, df_5m, ib_quote)
    expected_ema_blk = "BLOCK_LONG_PRICE_BELOW_EMA5" if side == "LONG" else "BLOCK_SHORT_PRICE_ABOVE_EMA5"
    assert ok_ib is False and code_ib == expected_ema_blk


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_5pct_center_block_and_cooldown_same_bar_guards(side):
    df_1m = _bars_1m(side, close=1.005 if side == "LONG" else 0.995, ema5=1.003 if side == "LONG" else 0.997, ema5_prev=1.001 if side == "LONG" else 0.999, mid=1.000, mid_prev=0.999 if side == "LONG" else 1.001)
    df_5m = _df([{"kc_middle": 1.000}, {"kc_middle": 1.000}, {"kc_middle": 1.000}])

    # Same bar blocked
    ok_sb, code_sb, _, _ = evaluate_symmetric_dual_channel_early_entry(side, df_1m, df_5m, 1.005 if side == "LONG" else 0.995, current_bar_ts=1000, last_exit_bar_ts=1000)
    assert ok_sb is False and code_sb == "BLOCKED_SAME_BAR_REENTRY"

    # Timestamp cooldown blocked before expiry, unlocked at expiry
    ok_cd, code_cd, _, _ = evaluate_symmetric_dual_channel_early_entry(side, df_1m, df_5m, 1.005 if side == "LONG" else 0.995, cooldown_until_ts=2000.0, now_ts=1950.0)
    assert ok_cd is False and code_cd == "BLOCKED_COOLDOWN_UNTIL_TS"

    ok_un, _, _, _ = evaluate_symmetric_dual_channel_early_entry(side, df_1m, df_5m, 1.005 if side == "LONG" else 0.995, cooldown_until_ts=2000.0, now_ts=2000.0)
    assert ok_un is True


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_invalid_htf_fallback_allows_1m_channel_a(side):
    df_1m = _bars_1m(side, close=1.005 if side == "LONG" else 0.995, ema5=1.003 if side == "LONG" else 0.997, ema5_prev=1.001 if side == "LONG" else 0.999, mid=1.000, mid_prev=0.999 if side == "LONG" else 1.001)
    df_5m_nan = _df([{"kc_middle": float("nan")}, {"kc_middle": 0.0}, {"kc_middle": float("nan")}])
    ok, code, _, det = evaluate_symmetric_dual_channel_early_entry(side, df_1m, df_5m_nan, 1.005 if side == "LONG" else 0.995)
    assert ok is True and code == f"PERMIT_EARLY_CHANNEL_A_{side}" and det["htf_fallback"] is True


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_channel_b_relay_flat_1m_mid_and_extreme_blowoff_filter(side):
    """通道 B 突破棕色線接力：允許 1M 中軌剛轉平且豁免 1M 外軌微幅超出，但過濾極端天地針。"""
    s = 1.0 if side == "LONG" else -1.0
    df1 = pd.DataFrame({
        "open": [100.0, 100.0, 100.0 + 0.05 * s],
        "high": [100.2, 100.2, 100.0 + 0.45 * s if s > 0 else 100.05],
        "low": [99.8, 99.8, 99.95 if s > 0 else 100.0 - 0.45 * s],
        "close": [100.0, 100.0 + 0.05 * s, 100.0 + 0.38 * s],
        "kc_middle": [100.0, 100.0, 100.0],
        "kc_upper": [100.3, 100.3, 100.3],
        "kc_lower": [99.7, 99.7, 99.7],
        "ema5": [100.0, 100.05 if s > 0 else 99.95, 100.0 + 0.25 * s],
        "atr": [0.3, 0.3, 0.3],
    })
    df5 = pd.DataFrame({
        "kc_middle": [100.0 + 0.3 * s, 100.0 + 0.2 * s, 100.0 + 0.1 * s],
    })
    ok, code, _, meta = evaluate_symmetric_dual_channel_early_entry(side, df1, df5, float(df1["close"].iloc[-1]))
    assert ok is True
    assert code == f"PERMIT_EARLY_CHANNEL_B_{side}"
    assert meta.get("relay_exempt_1m_band") is True

    df1_blowoff = df1.copy()
    df1_blowoff.loc[2, "open"] = 100.0
    df1_blowoff.loc[2, "close"] = 100.0 + 1.0 * s
    ok2, code2, _, _ = evaluate_symmetric_dual_channel_early_entry(side, df1_blowoff, df5, float(df1_blowoff["close"].iloc[-1]))
    assert code2 != f"PERMIT_EARLY_CHANNEL_B_{side}"


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_ema5_position_guard_tick_tol_wick_and_nan_fallback(side):
    """多空對稱 EMA5 位置硬性確認：收盤不合格攔截、即時價大幅破線攔截、tick_tol 內微回踩放行、影線回踩收盤合格放行、NaN 降級放行。"""
    s = 1.0 if side == "LONG" else -1.0
    expected_block = "BLOCK_LONG_PRICE_BELOW_EMA5" if side == "LONG" else "BLOCK_SHORT_PRICE_ABOVE_EMA5"
    df5 = pd.DataFrame({"kc_middle": [100.0 + 0.3 * s, 100.0 + 0.2 * s, 100.0 + 0.1 * s]})
    base_df1 = pd.DataFrame({
        "open": [100.0, 100.0, 100.0 + 0.10 * s],
        "high": [100.2, 100.2, 100.55 if s > 0 else 100.30],  # SHORT 含上影線穿過 ema5
        "low": [99.8, 99.8, 99.70 if s > 0 else 99.45],      # LONG 含下影線穿過 ema5
        "close": [100.0, 100.0 + 0.05 * s, 100.0 + 0.38 * s],
        "kc_middle": [100.0, 100.0, 100.0],
        "kc_upper": [100.4, 100.4, 100.4],
        "kc_lower": [99.6, 99.6, 99.6],
        "ema5": [100.0, 100.05 if s > 0 else 99.95, 100.0 + 0.25 * s],
        "atr": [0.3, 0.3, 0.3],
    })
    ema5_val = float(base_df1["ema5"].iloc[-1])
    # tick_tol = max(0.10 * 0.3, 0.0005 * ~100) = ~0.05

    # 1. 影線回踩穿過 EMA5 但收盤合格且即時價合格 -> 放行
    ok, code, _, _ = evaluate_symmetric_dual_channel_early_entry(side, base_df1, df5, float(base_df1["close"].iloc[-1]))
    assert ok is True and code == f"PERMIT_EARLY_CHANNEL_B_{side}"

    # 2. 即時報價微回踩在 tick_tol (0.05) 內 -> 放行
    quote_within_tol = ema5_val - 0.03 * s
    ok2, code2, _, _ = evaluate_symmetric_dual_channel_early_entry(side, base_df1, df5, quote_within_tol)
    assert ok2 is True and code2 == f"PERMIT_EARLY_CHANNEL_B_{side}"

    # 3. 即時報價大幅破 EMA5 超出 tick_tol -> 攔截
    quote_broken = ema5_val - 0.12 * s
    ok3, code3, _, _ = evaluate_symmetric_dual_channel_early_entry(side, base_df1, df5, quote_broken)
    assert ok3 is False and code3 == expected_block

    # 4. 已收線收盤價在 EMA5 錯誤側（且未達盤中強勢突破 ema5 ± tick_tol）-> 攔截
    df1_bad_close = base_df1.copy()
    df1_bad_close.loc[2, "close"] = ema5_val - 0.02 * s
    ok4, code4, _, _ = evaluate_symmetric_dual_channel_early_entry(side, df1_bad_close, df5, ema5_val + 0.02 * s)
    assert ok4 is False and code4 == expected_block

    # 5. EMA5 為 NaN -> 安全降級跳過此檢查（不誤擋）
    df1_nan_ema5 = base_df1.copy()
    df1_nan_ema5.loc[2, "ema5"] = float("nan")
    ok5, code5, _, _ = evaluate_symmetric_dual_channel_early_entry(side, df1_nan_ema5, df5, float(base_df1["close"].iloc[-1]))
    assert ok5 is True and code5 == f"PERMIT_EARLY_CHANNEL_B_{side}"


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_safety_hardenings_non_flat_cost_floor_and_counter_15m(side):
    """淨空倉硬鎖、極端低波動成本底線、逆 15M 大趨勢縮短橫盤超時至 4 根。"""
    s = 1.0 if side == "LONG" else -1.0
    df1 = pd.DataFrame({
        "open": [100.0, 100.0, 100.0 + 0.05 * s],
        "high": [100.2, 100.2, 100.50 if s > 0 else 100.05],
        "low": [99.8, 99.8, 99.95 if s > 0 else 99.50],
        "close": [100.0, 100.0 + 0.05 * s, 100.0 + 0.38 * s],
        "kc_middle": [100.0, 100.0, 100.0],
        "kc_upper": [100.4, 100.4, 100.4],
        "kc_lower": [99.6, 99.6, 99.6],
        "ema5": [100.0, 100.05 if s > 0 else 99.95, 100.0 + 0.25 * s],
        "atr": [0.3, 0.3, 0.3],
    })
    df5 = pd.DataFrame({"kc_middle": [100.0 + 0.3 * s, 100.0 + 0.2 * s, 100.0 + 0.1 * s]})
    df15_counter = pd.DataFrame({"kc_middle": [100.0, 100.0 - 0.2 * s]})

    # 1. 淨空倉硬鎖
    ok_pos, code_pos, _, _ = evaluate_symmetric_dual_channel_early_entry(
        side, df1, df5, float(df1["close"].iloc[-1]), position_amt=10.0,
    )
    assert ok_pos is False and code_pos == "BLOCKED_NON_FLAT_POSITION_LOCK"

    ok_pend, code_pend, _, _ = evaluate_symmetric_dual_channel_early_entry(
        side, df1, df5, float(df1["close"].iloc[-1]), has_pending_exit=True,
    )
    assert ok_pend is False and code_pend == "BLOCKED_NON_FLAT_POSITION_LOCK"

    # 2. 極端低波動成本底線
    df1_narrow = df1.copy()
    df1_narrow["kc_upper"] = 100.01
    df1_narrow["kc_lower"] = 99.99
    ok_low, code_low, _, _ = evaluate_symmetric_dual_channel_early_entry(
        side, df1_narrow, df5, float(df1["close"].iloc[-1]), fee_rate=0.0005,
    )
    assert ok_low is False and code_low == "BLOCKED_EXTREME_LOW_VOL_COST_FLOOR"

    # 3. 逆 15M 大趨勢標記 counter_15m_trend=True 且 stagnant_bar_limit=4
    ok_15, code_15, _, meta_15 = evaluate_symmetric_dual_channel_early_entry(
        side, df1, df5, float(df1["close"].iloc[-1]), closed_15m=df15_counter,
    )
    assert ok_15 is True and code_15 == f"PERMIT_EARLY_CHANNEL_B_{side}"
    assert meta_15["counter_15m_trend"] is True
    assert meta_15["stagnant_bar_limit"] == 4


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_ema5_flat_slope_asymmetric_channel_a_vs_channel_b(side):
    """多空對稱 EMA5 走平門檻：通道 A 走平攔截、通道 B 減半門檻放行、拉出有效斜率自動解鎖。"""
    s = 1.0 if side == "LONG" else -1.0
    expected_flat = "BLOCK_LONG_EMA5_FLAT" if side == "LONG" else "BLOCK_SHORT_EMA5_FLAT"
    # atr=0.3 -> base_min = max(0.015*0.3=0.0045, 0.00008*100=0.008) = 0.008; channel B min = 0.004
    # 1. 通道 A：EMA5 變化僅 0.005 (< 0.008) 且實體 0.05 (< 0.18) -> 攔截 BLOCK_*_EMA5_FLAT
    df5_a = pd.DataFrame({"kc_middle": [105.0, 105.0, 105.0] if s > 0 else [95.0, 95.0, 95.0]})
    df1_a_flat = pd.DataFrame({
        "open": [100.0, 100.0, 100.0 + 0.25 * s],
        "close": [100.0, 100.0 + 0.05 * s, 100.0 + 0.30 * s],
        "kc_middle": [100.0, 100.0, 100.0 + 0.05 * s],
        "kc_upper": [100.5, 100.5, 100.5],
        "kc_lower": [99.5, 99.5, 99.5],
        "ema5": [100.0, 100.0 + 0.193 * s, 100.0 + 0.200 * s],  # delta = 0.007 (< 0.010, > 0.005)
        "atr": [0.3, 0.3, 0.3],
    })
    ok_a1, code_a1, _, _ = evaluate_symmetric_dual_channel_early_entry(side, df1_a_flat, df5_a, float(df1_a_flat["close"].iloc[-1]))
    assert ok_a1 is False and code_a1 == expected_flat

    # 2. 通道 B（突破棕色線）：同樣 delta = 0.010 (> 0.0075 減半門檻) -> 立刻放行！
    df5_b = pd.DataFrame({"kc_middle": [100.0 + 0.3 * s, 100.0 + 0.2 * s, 100.0 + 0.1 * s]})
    ok_b, code_b, _, meta_b = evaluate_symmetric_dual_channel_early_entry(side, df1_a_flat, df5_b, float(df1_a_flat["close"].iloc[-1]))
    assert ok_b is True and code_b == f"PERMIT_EARLY_CHANNEL_B_{side}" and meta_b["relay_exempt_1m_band"] is True

    # 3. 通道 A 走平結束，拉出有效斜率 delta = 0.05 (> 0.015) -> 自動解鎖放行！
    df1_a_unlock = df1_a_flat.copy()
    df1_a_unlock.loc[1, "ema5"] = 100.0 + 0.15 * s
    df1_a_unlock.loc[2, "ema5"] = 100.0 + 0.20 * s  # delta = 0.05 > 0.015
    ok_a2, code_a2, _, _ = evaluate_symmetric_dual_channel_early_entry(side, df1_a_unlock, df5_a, float(df1_a_unlock["close"].iloc[-1]))
    assert ok_a2 is True and code_a2 == f"PERMIT_EARLY_CHANNEL_A_{side}"


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_ema5_momentum_exemption_and_channel_b_2bar_freshness(side):
    """死魚走平攔截、轉向第 1 根強力實體 (>0.6 ATR) 豁免秒開、突破超過 2 根後通道 B 不再追高追低。"""
    s = 1.0 if side == "LONG" else -1.0
    expected_flat = "BLOCK_LONG_EMA5_FLAT" if side == "LONG" else "BLOCK_SHORT_EMA5_FLAT"
    # atr=0.3 -> base_min = max(0.015*0.3=0.0045, 0.00008*100=0.008) = 0.008
    df5_a = pd.DataFrame({"kc_middle": [105.0, 105.0, 105.0] if s > 0 else [95.0, 95.0, 95.0]})

    # 1. 死魚走平（ema5_delta=0.003 < 0.008 且實體 0.05 < 0.6*0.3=0.18）-> 攔截
    df1_flat = pd.DataFrame({
        "open": [100.0, 100.0, 100.0 + 0.25 * s],
        "close": [100.0, 100.0 + 0.10 * s, 100.0 + 0.30 * s],  # body = 0.05
        "kc_middle": [100.0, 100.0, 100.0 + 0.05 * s],
        "kc_upper": [100.5, 100.5, 100.5],
        "kc_lower": [99.5, 99.5, 99.5],
        "ema5": [100.0, 100.0 + 0.197 * s, 100.0 + 0.200 * s],  # delta = 0.003 < 0.008
        "atr": [0.3, 0.3, 0.3],
    })
    ok1, code1, _, _ = evaluate_symmetric_dual_channel_early_entry(side, df1_flat, df5_a, float(df1_flat["close"].iloc[-1]))
    assert ok1 is False and code1 == expected_flat

    # 2. 轉向第 1 根強力同向實體（body = 0.25 > 0.18）且 ema5_delta 同向 -> 豁免走平門檻直接放行！
    df1_strong = df1_flat.copy()
    df1_strong.loc[2, "open"] = 100.0 + 0.05 * s  # body = 0.25 > 0.6 * 0.3
    ok2, code2, _, _ = evaluate_symmetric_dual_channel_early_entry(side, df1_strong, df5_a, float(df1_strong["close"].iloc[-1]))
    assert ok2 is True and code2 == f"PERMIT_EARLY_CHANNEL_A_{side}"

    # 3. 價格已在棕色線同側運行超過 2 根（closes[-3], [-2], [-1] 全在棕色線外）-> 通道 B 不得再觸發，改由通道 A 處理
    df5_stale = pd.DataFrame({"kc_middle": [100.0 + 0.10 * s, 100.0 + 0.10 * s, 100.0 + 0.10 * s]})
    df1_stale = pd.DataFrame({
        "open": [100.0 + 0.20 * s, 100.0 + 0.25 * s, 100.0 + 0.30 * s],
        "close": [100.0 + 0.25 * s, 100.0 + 0.30 * s, 100.0 + 0.40 * s],
        "kc_middle": [100.0, 100.0 + 0.02 * s, 100.0 + 0.05 * s],
        "kc_upper": [100.5, 100.5, 100.5],
        "kc_lower": [99.5, 99.5, 99.5],
        "ema5": [100.0 + 0.15 * s, 100.0 + 0.20 * s, 100.0 + 0.25 * s],
        "atr": [0.3, 0.3, 0.3],
    })
    ok3, code3, _, meta3 = evaluate_symmetric_dual_channel_early_entry(side, df1_stale, df5_stale, float(df1_stale["close"].iloc[-1]))
    assert ok3 is True and code3 == f"PERMIT_EARLY_CHANNEL_A_{side}" and meta3.get("channel") == "A"


def test_consecutive_loss_and_whipsaw_cooldown_lifecycle():
    """單筆虧損觸發 90 秒短冷卻 (COOLDOWN_AFTER_LOSS)、連虧 2 筆升級 240 秒長冷卻、獲利單歸零。"""
    from core.services.entry_firewall import record_trade_exit_outcome, check_consecutive_loss_cooldown, check_loss_cooldown_reason
    sym = "TEST_COOLDOWN/USDT"
    record_trade_exit_outcome(sym, "LONG", +1.0, now_ts=1000.0)
    assert check_consecutive_loss_cooldown(sym, now_ts=1001.0)[0] is False

    # 第 1 筆虧損 -> 觸發 90s 短冷卻 COOLDOWN_AFTER_LOSS
    record_trade_exit_outcome(sym, "LONG", -2.0, now_ts=1100.0)
    a1, r1, reason1 = check_loss_cooldown_reason(sym, now_ts=1110.0)
    assert a1 is True and r1 == 80.0 and reason1 == "COOLDOWN_AFTER_LOSS"

    # 第 2 筆連虧（反向 SHORT 雙巴）-> 升級 240s 長冷卻 COOLDOWN_CONSECUTIVE_LOSS
    st = record_trade_exit_outcome(sym, "SHORT", -1.5, now_ts=1200.0)
    active, rem, reason2 = check_loss_cooldown_reason(sym, now_ts=1250.0)
    assert active is True and rem == 190.0 and reason2 == "COOLDOWN_CONSECUTIVE_LOSS"

    # 帶入 evaluate_symmetric_dual_channel_early_entry -> COOLDOWN_CONSECUTIVE_LOSS
    df_1m = _bars_1m("LONG", close=1.005, ema5=1.003, ema5_prev=1.001, mid=1.000, mid_prev=0.999)
    df_5m = _df([{"kc_middle": 1.000}, {"kc_middle": 1.000}, {"kc_middle": 1.000}])
    ok, code, _, _ = evaluate_symmetric_dual_channel_early_entry(
        "LONG", df_1m, df_5m, 1.005, now_ts=1250.0, consecutive_loss_cooldown_until_ts=st["cooldown_until_ts"],
    )
    assert ok is False and code == "COOLDOWN_CONSECUTIVE_LOSS"

    # 獲利單歸零
    record_trade_exit_outcome(sym, "LONG", +3.0, now_ts=2200.0)
    assert check_consecutive_loss_cooldown(sym, now_ts=2201.0)[0] is False


@pytest.mark.parametrize("loss_side,rev_side", [("SHORT", "LONG"), ("LONG", "SHORT")])
def test_cooldown_early_unlock_on_opposite_channel_b_breakout(loss_side, rev_side):
    """冷卻期內：同方向仍攔截，但反向通道 B 強勢突破棕色線時立即提前解除冷卻並放行開倉。"""
    from core.services.entry_firewall import record_trade_exit_outcome, check_loss_cooldown_reason
    s = 1.0 if rev_side == "LONG" else -1.0
    sym = f"TEST_EARLY_UNLOCK_{rev_side}/USDT"
    record_trade_exit_outcome(sym, loss_side, -2.0, now_ts=3000.0)
    record_trade_exit_outcome(sym, loss_side, -2.0, now_ts=3010.0)
    assert check_loss_cooldown_reason(sym, now_ts=3020.0)[0] is True

    # 反向通道 B 突破棕色線 -> 立即提前解除冷卻並放行
    df1_rev = pd.DataFrame({
        "open": [100.0, 100.0, 100.0 + 0.05 * s],
        "close": [100.0, 100.0, 100.0 + 0.35 * s],
        "kc_middle": [100.0, 100.0, 100.0],
        "kc_upper": [100.4, 100.4, 100.4],
        "kc_lower": [99.6, 99.6, 99.6],
        "ema5": [100.0, 100.0 + 0.05 * s, 100.0 + 0.20 * s],
        "atr": [0.3, 0.3, 0.3],
    })
    df5_rev = pd.DataFrame({"kc_middle": [100.0 + 0.1 * s, 100.0 + 0.1 * s, 100.0 + 0.1 * s]})
    ok, code, _, meta = evaluate_symmetric_dual_channel_early_entry(
        rev_side, df1_rev, df5_rev, float(df1_rev["close"].iloc[-1]), symbol=sym, now_ts=3020.0,
    )
    assert ok is True and code == f"PERMIT_EARLY_CHANNEL_B_{rev_side}"
    assert meta.get("cooldown_early_unlocked") is True
    # 冷卻狀態已歸零
    assert check_loss_cooldown_reason(sym, now_ts=3021.0)[0] is False


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_channel_b_extreme_band_block_and_channel_a_5m_flat_slope(side):
    """通道 B 衝出 1M 外軌 > 0.35 ATR 禁追地板/天花板；通道 A 5M 棕色線走平禁偷跑。"""
    s = 1.0 if side == "LONG" else -1.0
    # 1. 通道 B 剛破棕色線但收盤已衝出 1M 外軌 > 0.35 ATR -> BLOCK_CHANNEL_B_AT_EXTREME_BAND
    df1_ext = pd.DataFrame({
        "open": [100.0, 100.0, 100.0 + 0.10 * s],
        "close": [100.0, 100.0, 100.0 + 0.55 * s],  # 外軌在 100 ± 0.40，超出 0.15 > 0.35 * 0.30 (0.105)
        "kc_middle": [100.0, 100.0, 100.0],
        "kc_upper": [100.4, 100.4, 100.4],
        "kc_lower": [99.6, 99.6, 99.6],
        "ema5": [100.0, 100.0 + 0.05 * s, 100.0 + 0.20 * s],
        "atr": [0.3, 0.3, 0.3],
    })
    df5_b = pd.DataFrame({"kc_middle": [100.0 + 0.1 * s, 100.0 + 0.1 * s, 100.0 + 0.1 * s]})
    ok_ext, code_ext, _, _ = evaluate_symmetric_dual_channel_early_entry(side, df1_ext, df5_b, float(df1_ext["close"].iloc[-1]))
    assert ok_ext is False and code_ext == "BLOCK_CHANNEL_B_AT_EXTREME_BAND"

    # 2. 通道 A：5M 棕色線走平（|s_curr| = 0 <= 0.01 * atr_5m）-> 攔截 BLOCKED_HTF_STRONG_OPPOSING_*
    df1_a = pd.DataFrame({
        "open": [100.0, 100.0, 100.0 + 0.10 * s],
        "close": [100.0, 100.0 + 0.10 * s, 100.0 + 0.30 * s],
        "kc_middle": [100.0, 100.0, 100.0 + 0.05 * s],
        "kc_upper": [100.5, 100.5, 100.5],
        "kc_lower": [99.5, 99.5, 99.5],
        "ema5": [100.0, 100.0 + 0.15 * s, 100.0 + 0.22 * s],
        "atr": [0.3, 0.3, 0.3],
    })
    df5_flat = pd.DataFrame({"kc_middle": [105.0, 105.0, 105.0] if s > 0 else [95.0, 95.0, 95.0], "atr": [0.5, 0.5, 0.5]})
    ok_f, code_f, _, _ = evaluate_symmetric_dual_channel_early_entry(side, df1_a, df5_flat, float(df1_a["close"].iloc[-1]))
    assert ok_f is False and code_f == f"BLOCKED_HTF_STRONG_OPPOSING_{side}"
