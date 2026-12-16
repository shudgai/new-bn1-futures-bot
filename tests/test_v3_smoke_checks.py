"""V3 上線前冒煙檢查：硬止損最高優先權、50% 分批止盈精度防呆、18 根停滯出場、0.55% 盤整硬過濾與重啟對帳。"""

import pandas as pd

from core.services.entry_firewall import check_narrow_kc_width
from core.services.exits.lobster_three_layer_exit import evaluate_lobster_tick_emergency_exit
from core.services.pending_reversal_gate import STATE_FLAT, STATE_IN_POSITION, sync_symbol_state_on_startup


def test_smoke_1_hard_sl_highest_priority():
    """冒煙 1：保底硬止損 (-8% ROE) 擁最高優先權，不受任何濾網阻擋且帶 reduceOnly=True。"""
    df1 = pd.DataFrame({
        "timestamp": [1_700_000_000_000, 1_700_000_060_000],
        "open": [1.000, 0.985], "high": [1.000, 0.986], "low": [0.980, 0.980], "close": [0.985, 0.982],
        "kc_middle": [0.995, 0.994], "kc_upper": [1.005, 1.004], "kc_lower": [0.985, 0.984],
        "atr": [0.002, 0.002], "is_closed": [True, False],
    })
    pos = {"side": "LONG", "entry_price": 1.000, "qty": 100.0, "leverage": 5.0, "extra": {}}
    ev = evaluate_lobster_tick_emergency_exit(pos, df1, None, 0.982)
    assert ev is not None and ev["reason"] == "EXIT_HARD_SL_ROE_8PCT" and ev["reduceOnly"] is True


def test_smoke_2_partial_tp_50pct_and_dust_guard():
    """冒煙 2：觸及 1M KC 外軌且 ROE >= +2.5% 先平 50% 並移保本 +0.8%；剩餘 < 5 USDT 則直接全平防碎倉。"""
    df1 = pd.DataFrame({
        "timestamp": [1_700_000_000_000, 1_700_000_060_000],
        "open": [1.000, 1.004], "high": [1.006, 1.008], "low": [0.999, 1.003], "close": [1.006, 1.007],
        "kc_middle": [1.000, 1.001], "kc_upper": [1.005, 1.006], "kc_lower": [0.995, 0.996],
        "atr": [0.002, 0.002], "is_closed": [True, False],
    })
    # 大倉位 (qty=500 -> 50% 剩餘 250 USDT >= 5 USDT) -> close_ratio = 0.5
    pos_big = {"side": "LONG", "entry_price": 1.000, "qty": 500.0, "leverage": 5.0, "extra": {}}
    ev_big = evaluate_lobster_tick_emergency_exit(pos_big, df1, None, 1.007)
    assert ev_big is not None and ev_big["reason"] == "EXIT_V3_PARTIAL_TP_50PCT" and ev_big["close_ratio"] == 0.5
    assert pos_big["extra"]["highest_lock_floor_roe"] >= 0.8

    # 小倉位 (qty=8 -> 50% 剩餘 4.03 USDT < 5 USDT) -> 直接全平 close_ratio = 1.0
    pos_small = {"side": "LONG", "entry_price": 1.000, "qty": 8.0, "leverage": 5.0, "extra": {}}
    ev_sm = evaluate_lobster_tick_emergency_exit(pos_small, df1, None, 1.007)
    assert ev_sm is not None and ev_sm["reason"] == "EXIT_V3_PARTIAL_TP_50PCT" and ev_sm["close_ratio"] == 1.0


def test_smoke_3_stagnation_exit_18_bars():
    """冒煙 3：持倉滿 18 根 1M K 線仍無動能 (|ROE| < 1.0%) -> 觸發 EXIT_V3_STAGNATION_EXIT。"""
    t0 = 1_700_000_000_000
    df1 = pd.DataFrame({
        "timestamp": [t0 + 17 * 60_000, t0 + 18 * 60_000],
        "open": [1.000, 1.0005], "high": [1.001, 1.001], "low": [0.999, 0.9995], "close": [1.0005, 1.0005],
        "kc_middle": [1.000, 1.000], "kc_upper": [1.010, 1.010], "kc_lower": [0.990, 0.990],
        "atr": [0.002, 0.002], "is_closed": [True, False],
    })
    pos = {"side": "LONG", "entry_price": 1.000, "qty": 100.0, "leverage": 5.0, "entry_kline_open_time": t0, "extra": {}}
    ev = evaluate_lobster_tick_emergency_exit(pos, df1, None, 1.0005)
    assert ev is not None and ev["reason"] == "EXIT_V3_STAGNATION_EXIT"


def test_smoke_4_consolidation_055_hard_block_and_startup_sync():
    """冒煙 4：0.55% 盤整硬過濾生效，且重啟倉位同步杜絕無持倉/持倉監控矛盾。"""
    ok_blk, code_blk, _, _ = check_narrow_kc_width(1.0025, 0.9975, 1.0000)  # 0.50% < 0.55%
    assert ok_blk is False and code_blk == "BLOCK_NARROW_KC_WIDTH"
    ok_pass, _, _, _ = check_narrow_kc_width(1.0030, 0.9970, 1.0000)  # 0.60% >= 0.55%
    assert ok_pass is True

    assert sync_symbol_state_on_startup("龙虾/USDT", 100.0) == STATE_IN_POSITION
    assert sync_symbol_state_on_startup("龙虾/USDT", 0.0) == STATE_FLAT
