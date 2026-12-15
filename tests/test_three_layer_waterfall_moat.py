"""10-scenario symmetric tests (A-J) for 3-layer exit priority (Waterfall + -8% Hard SL -> 3%+ Lock -> 3M EMA3 Moat) + 1.8 ATR chase guard."""

import pandas as pd
import pytest

from core.services.entry_firewall import (
    _EMERGENCY_SL_COOLDOWN,
    check_emergency_sl_cooldown,
    check_overextended_from_mid,
    record_emergency_sl_cooldown,
)
from core.services.exits.lobster_three_layer_exit import (
    evaluate_lobster_tick_emergency_exit,
)


def _df(rows):
    return pd.DataFrame(rows)


def test_scenario_a_short_3m_ema3_moat_holds_1m_bounce():
    """場景 A (07:45 復現): 做空後 3M EMA3 在高位向下、1M 弱勢反彈過 1M 中軌但未碰 3M EMA3 -> 必須續抱不平倉。"""
    pos = {"side": "SHORT", "entry_price": 1.000, "qty": 100.0, "leverage": 5.0, "position_uid": "sc_a", "extra": {}}
    df_1m = _df([
        {"timestamp": 1_700_000_000_000, "open": 0.996, "close": 0.996, "kc_middle": 0.996, "atr": 0.001, "is_closed": True},
        {"timestamp": 1_700_000_060_000, "open": 0.996, "close": 0.997, "kc_middle": 0.9962, "atr": 0.001, "is_closed": True},
    ])
    df_3m = _df([
        {"ema3": 1.002, "close": 1.000, "is_closed": True},
        {"ema3": 1.000, "close": 0.998, "is_closed": True},
    ])
    ev = evaluate_lobster_tick_emergency_exit(pos, df_1m, df_3m, 0.997)
    assert ev is None
    assert pos["extra"].get("htf_hold_status") == "HOLD_3M_EMA3_MOAT_INTACT"


def test_scenario_b_long_3m_ema3_moat_holds_1m_pullback():
    """場景 B (多頭對稱): 做多後 3M EMA3 在低位向上、1M 回檔破 1M 中軌但未碰 3M EMA3 -> 必須續抱不平倉。"""
    pos = {"side": "LONG", "entry_price": 1.000, "qty": 100.0, "leverage": 5.0, "position_uid": "sc_b", "extra": {}}
    df_1m = _df([
        {"timestamp": 1_700_000_000_000, "open": 1.004, "close": 1.004, "kc_middle": 1.004, "atr": 0.001, "is_closed": True},
        {"timestamp": 1_700_000_060_000, "open": 1.004, "close": 1.003, "kc_middle": 1.0038, "atr": 0.001, "is_closed": True},
    ])
    df_3m = _df([
        {"ema3": 0.998, "close": 1.000, "is_closed": True},
        {"ema3": 1.000, "close": 1.002, "is_closed": True},
    ])
    ev = evaluate_lobster_tick_emergency_exit(pos, df_1m, df_3m, 1.003)
    assert ev is None
    assert pos["extra"].get("htf_hold_status") == "HOLD_3M_EMA3_MOAT_INTACT"


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_scenario_c_d_e_f_g_h_i_j_symmetric(side):
    s = 1.0 if side == "LONG" else -1.0

    # 場景 C: 浮盈 6% 時出現單根反向 1.6 * 1M_ATR 大瀑布 -> 不等鎖利線、不等收線，盤中立刻市價平倉
    pos_c = {
        "side": side, "entry_price": 1.000, "qty": 100.0, "leverage": 5.0,
        "position_uid": f"c_{side}", "entry_kline_open_time": 1_700_000_000_000,
        "extra": {"_peak_roi_pos_key": f"c_{side}", "peak_net_roi_pct": 6.0},
    }
    df_1m_c = _df([
        {"timestamp": 1_700_000_000_000, "open": 1.000, "close": 1.000 + 0.015 * s, "kc_middle": 1.000, "atr": 0.001, "is_closed": True},
        {"timestamp": 1_700_000_060_000, "open": 1.000 + 0.015 * s, "close": 1.000 + 0.0134 * s, "kc_middle": 1.000, "atr": 0.001, "is_closed": False},
    ])
    ev_c = evaluate_lobster_tick_emergency_exit(pos_c, df_1m_c, None, 1.000 + 0.0134 * s)
    assert ev_c is not None and ev_c["reason"] == f"EXIT_INTRABAR_WATERFALL_{side}" and ev_c["reduceOnly"] is True

    # 場景 J: 發單防重入與 reduceOnly -> 連續第二個 tick 因 exit_in_flight=True 被擋下
    assert pos_c["extra"].get("exit_in_flight") is True
    assert evaluate_lobster_tick_emergency_exit(pos_c, df_1m_c, None, 1.000 + 0.0130 * s) is None

    # 場景 D: 連續兩根反向各 1.1 * 1M_ATR (合計 2.2 * 1M_ATR) -> 盤中立刻市價平倉
    pos_d = {
        "side": side, "entry_price": 1.000, "qty": 100.0, "leverage": 5.0,
        "position_uid": f"d_{side}", "entry_kline_open_time": 1_700_000_000_000, "extra": {},
    }
    df_1m_d = _df([
        {"timestamp": 1_700_000_060_000, "open": 1.000, "close": 1.000 - 0.0011 * s, "kc_middle": 1.000, "atr": 0.001, "is_closed": True},
        {"timestamp": 1_700_000_120_000, "open": 1.000 - 0.0011 * s, "close": 1.000 - 0.0022 * s, "kc_middle": 1.000, "atr": 0.001, "is_closed": False},
    ])
    ev_d = evaluate_lobster_tick_emergency_exit(pos_d, df_1m_d, None, 1.000 - 0.0022 * s)
    assert ev_d is not None and ev_d["reason"] == f"EXIT_INTRABAR_WATERFALL_{side}"

    # 場景 E: 無利潤 (ROE -1%) 遇單根反向 1.6 * 1M_ATR 大瀑布 -> 不看 3M EMA3 護城河立刻止損
    pos_e = {
        "side": side, "entry_price": 1.000, "qty": 100.0, "leverage": 5.0,
        "position_uid": f"e_{side}", "entry_kline_open_time": 1_700_000_000_000, "extra": {},
    }
    df_1m_e = _df([
        {"timestamp": 1_700_000_000_000, "open": 1.000, "close": 1.000, "kc_middle": 1.000, "atr": 0.001, "is_closed": True},
        {"timestamp": 1_700_000_060_000, "open": 1.000, "close": 1.000 - 0.0016 * s, "kc_middle": 1.000, "atr": 0.001, "is_closed": False},
    ])
    ev_e = evaluate_lobster_tick_emergency_exit(pos_e, df_1m_e, None, 1.000 - 0.0016 * s)
    assert ev_e is not None and ev_e["reason"] == f"EXIT_INTRABAR_WATERFALL_{side}" and ev_e["trigger_emergency_cooldown"] is True

    # 場景 F: 開倉當根 K 棒防誤殺 (K 棒開盤前已走 2.0 ATR，成交後僅逆勢 0.3 ATR) -> 必須續抱！
    pos_f = {
        "side": side, "entry_price": 1.000, "qty": 100.0, "leverage": 5.0,
        "position_uid": f"f_{side}", "entry_kline_open_time": 1_700_000_060_000, "extra": {},
    }
    df_1m_f = _df([
        {"timestamp": 1_700_000_000_000, "open": 1.000, "close": 1.000, "kc_middle": 1.000, "atr": 0.001, "is_closed": True},
        {"timestamp": 1_700_000_060_000, "open": 1.000 + 0.0020 * s, "close": 1.000 - 0.0003 * s, "kc_middle": 1.000, "atr": 0.001, "is_closed": False},
    ])
    assert evaluate_lobster_tick_emergency_exit(pos_f, df_1m_f, None, 1.000 - 0.0003 * s) is None

    # 場景 G: 緩跌/緩漲硬止損 (無單根大瀑布但 ROE <= -8.0%) -> EXIT_HARD_SL_ROE_8PCT
    pos_g = {
        "side": side, "entry_price": 1.000, "qty": 100.0, "leverage": 5.0,
        "position_uid": f"g_{side}", "entry_kline_open_time": 1_700_000_000_000, "extra": {},
    }
    df_1m_g = _df([
        {"timestamp": 1_700_000_000_000, "open": 1.000, "close": 1.000 - 0.015 * s, "kc_middle": 1.000, "atr": 0.005, "is_closed": True},
        {"timestamp": 1_700_000_060_000, "open": 1.000 - 0.015 * s, "close": 1.000 - 0.017 * s, "kc_middle": 1.000, "atr": 0.005, "is_closed": False},
    ])
    ev_g = evaluate_lobster_tick_emergency_exit(pos_g, df_1m_g, None, 1.000 - 0.017 * s)
    assert ev_g is not None and ev_g["reason"] == "EXIT_HARD_SL_ROE_8PCT"

    # 場景 H: 緊急止損後 10 分鐘同向冷卻鎖 (1 分鐘內同向被擋，回測 1M 中軌解除)
    sym = f"SC_H_{side}"
    _EMERGENCY_SL_COOLDOWN.pop(sym, None)
    record_emergency_sl_cooldown(sym, side, now_ts=1000.0)
    blk, code_h, _ = check_emergency_sl_cooldown(sym, side, current_price=1.000 + 0.002 * s, mid_1m=1.000, now_ts=1060.0)
    assert blk is True and code_h == "BLOCKED_EMERGENCY_SL_COOLDOWN_10M"
    blk2, _, _ = check_emergency_sl_cooldown(sym, side, current_price=1.000, mid_1m=1.000, now_ts=1060.0)
    assert blk2 is False

    # 場景 I: 追單攔截 (距 1M 中軌超過 1.8 * 1M_ATR)
    ok_i, code_i, _, _ = check_overextended_from_mid(side, 1.000 + 0.002 * s, 1.000, 0.001)
    assert ok_i is False and code_i == f"BLOCKED_OVEREXTENDED_FROM_MID_{side}"
