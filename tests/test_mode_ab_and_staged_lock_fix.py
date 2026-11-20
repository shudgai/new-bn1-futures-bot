import math
import pandas as pd
import pytest
from core.services.mtf_kc_state_machine import (
    check_1m_volume_breakout_or_rebound,
    mtf_entry_midline_problem,
    evaluate_mtf_entry,
)
from core.services.exits.staged_profit_lock import (
    update_staged_profit_lock_state,
    calculate_staged_net_pnl_and_roe,
)
from core.config import TAKER_FEE_RATE, SLIPPAGE_PCT


def _make_1m_df_with_volume(
    bars_count=25,
    c1_open=100.0,
    c1_close=101.0,
    c2_open=99.0,
    c2_close=100.0,
    vol_ratio=1.5,
    kc_mid=99.0,
    ma5=100.5,
    ma15=99.5,
):
    rows = []
    base_time = 1700000000000
    for i in range(bars_count):
        t = base_time + i * 60000
        vol = 100.0
        if i == bars_count - 1:  # Live bar
            o, c = c1_close, c1_close + 0.1
            is_c = False
        elif i == bars_count - 2:  # c1: latest closed bar
            o, c = c1_open, c1_close
            vol = 100.0 * vol_ratio
            is_c = True
        elif i == bars_count - 3:  # c2: previous closed bar
            o, c = c2_open, c2_close
            is_c = True
        else:
            o, c = 98.0, 98.5
            is_c = True
        rows.append({
            "timestamp": t,
            "open": o,
            "high": max(o, c) + 0.2,
            "low": min(o, c) - 0.2,
            "close": c,
            "volume": vol,
            "kc_middle": kc_mid + i * 0.05,
            "kc_upper": kc_mid + i * 0.05 + 2.0,
            "kc_lower": kc_mid + i * 0.05 - 2.0,
            "ma5": ma5,
            "ma15": ma15,
            "atr": 1.0,
            "is_closed": is_c,
        })
    df = pd.DataFrame(rows)
    df.attrs["entry_finality_verified"] = True
    return df


def test_mode_b_volume_breakout_exemption_long():
    # 2 consecutive green bars, body = 1.0 <= 1.2 * atr, vol = 1.5 * vol_ma20, stands above mid/ma5/ma15
    df_1m = _make_1m_df_with_volume(
        c1_open=100.0, c1_close=101.0,
        c2_open=99.0, c2_close=100.0,
        vol_ratio=1.5,
        kc_mid=99.0, ma5=100.5, ma15=99.5,
    )
    # 模擬 15M 處於下行狀態
    df_15m = pd.DataFrame([
        {"timestamp": 1700000000000 + i * 900000, "open": 105.0 - i, "close": 104.0 - i,
         "high": 106.0 - i, "low": 103.0 - i, "kc_middle": 105.0 - i, "kc_upper": 107.0 - i,
         "kc_lower": 103.0 - i, "atr": 1.5, "is_closed": True}
        for i in range(10)
    ])
    df_15m.iloc[-1, df_15m.columns.get_loc("is_closed")] = False

    is_exempt, reason = check_1m_volume_breakout_or_rebound(
        df_1m, df_15m, "LONG", quote=101.2
    )
    assert is_exempt is True
    assert "EXEMPT_15M_BLOCK_BY_1M_VOLUME_BREAKOUT_LONG" in reason

    # 驗證 mtf_entry_midline_problem 不會阻擋
    prob = mtf_entry_midline_problem(df_1m, df_15m, "LONG", quote=101.2)
    assert prob is None


def test_mode_a_pullback_rebound_long():
    # 15M 非下行（中軌向上）
    df_15m = pd.DataFrame([
        {"timestamp": 1700000000000 + i * 900000, "open": 100.0 + i * 0.1, "close": 100.2 + i * 0.1,
         "high": 101.0 + i * 0.1, "low": 99.5 + i * 0.1, "kc_middle": 100.0 + i * 0.1,
         "kc_upper": 102.0 + i * 0.1, "kc_lower": 98.0 + i * 0.1, "atr": 1.0, "is_closed": True}
        for i in range(10)
    ])
    df_15m.iloc[-1, df_15m.columns.get_loc("is_closed")] = False

    # 1M 回踩站穩收綠 K (單根綠 K 站上 KC 中軌/MA15)
    df_1m = _make_1m_df_with_volume(
        c1_open=100.0, c1_close=101.2,
        c2_open=100.5, c2_close=99.8,  # 前一根是回踩紅 K
        vol_ratio=1.0,
        kc_mid=98.0, ma5=100.5, ma15=100.0,
    )

    is_exempt, reason = check_1m_volume_breakout_or_rebound(
        df_1m, df_15m, "LONG", quote=101.3
    )
    assert is_exempt is True
    assert "ALLOW_LONG_BY_15M_NON_DOWNTREND_PULLBACK_REBOUND" in reason

    prob = mtf_entry_midline_problem(df_1m, df_15m, "LONG", quote=100.7)
    assert prob is None


def test_staged_profit_lock_actual_margin_calculation():
    # 模擬 5 倍槓桿，龍蝦幣 52029 顆，開倉價 0.0140914，保證金 146.63 USDT
    entry_p = 0.014091409
    qty = 52029.3664
    leverage = 5
    margin = (entry_p * qty) / leverage  # 146.6334

    pos = {
        "symbol": "龙虾/USDT",
        "side": "LONG",
        "entry_price": entry_p,
        "qty": qty,
        "margin": margin,
        "leverage": leverage,
        "highest_price": 0.01440,
    }

    # 最新價格使浮盈達 10.4% ROE
    curr_p = 0.01438
    state = update_staged_profit_lock_state(pos, curr_p, "LONG")
    assert state["stage"] == 1
    assert state["armed"] is True

    locked_roi_pct = state["lock_floor_roe_pct"]
    assert locked_roi_pct > 0

    # 驗證 locked_profit_usdt = margin * (locked_roi_pct / 100.0)，保留兩位小數
    expected_usdt = round(margin * (locked_roi_pct / 100.0), 2)
    assert pos["locked_profit_usdt"] == expected_usdt
    assert expected_usdt > 5.0  # 不是 0.0001 單幣差價！

    # 驗證觸發價位 (breakeven_price / trigger_price) 高於開倉價
    assert pos["breakeven_price"] is not None
    assert pos["breakeven_price"] > entry_p
    # 且觸發價位小於當前浮盈價，保證利潤鎖定在安全底線
    assert pos["breakeven_price"] < curr_p
